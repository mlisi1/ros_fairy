"""ros2 fairy setup — one-time per-robot configuration wizard.

Engineer-facing: the one place where ROS jargon is acceptable. Idempotent;
re-running shows current values as defaults.

Runs as a normal user — no sudo needed up front. Only the final "commit"
step (writing /etc/ros-fairy, creating the ros-fairy group, installing the
watchdog service) needs root, so that step alone re-execs itself under
``sudo`` and prompts for a password only then. See :func:`_apply_via_sudo`.
"""

import argparse
import grp
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import yaml
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from fairy.subcommands import VerbExtension, _configure_logging, guarded_main
from fairy.utils import fsio, operators, paths, ros_env

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SLUG_RE = re.compile(r"^[a-z0-9_]+$")
SENSOR_TYPES = ["gps", "lidar", "camera", "imu", "sonar", "other"]
SERVICE_NAME = "ros-fairy-watchdog.service"
UNIT_DIR = Path("/etc/systemd/system")
SYSTEM_PYTHON = "/usr/bin/python3"
GROUP_NAME = operators.GROUP_NAME
MAX_ATTEMPTS = 3

# The single fix for every "watchdog harvested nothing" failure: run setup
# from a shell where ROS 2 is sourced and the robot is visible. Printed
# wherever that precondition isn't met.
SOURCE_RECIPE = (
    "Source ROS 2 in this shell and try again, e.g.:\n"
    "    source /opt/ros/<distro>/setup.bash\n"
    "    ros2 node list   # should list your robot's nodes\n"
    "    ros2 fairy setup\n"
    "Running setup directly as root instead (`sudo ros-fairy-setup` or "
    "`sudo ros2 fairy setup`)? Point it at your install and it will source "
    "ROS 2 itself: --ros-setup /opt/ros/<distro>/setup.bash")


class SetupAborted(Exception):
    pass


def _ask(console: Console, prompt: str, validate=None, default=None,
         reason: str = "that doesn't look right", **kwargs) -> str:
    for _ in range(MAX_ATTEMPTS):
        # str(): a value read from the YAML may be a number (serial 2031),
        # which Rich would hand back as is on Enter.
        if default not in (None, ""):
            kwargs["default"] = str(default)
        answer = str(Prompt.ask(prompt, console=console, **kwargs)).strip()
        if answer and (validate is None or validate(answer)):
            return answer
        console.print(f"[yellow]Sorry, {reason}.[/yellow]")
    raise SetupAborted(f"Gave up on '{prompt}' after {MAX_ATTEMPTS} attempts.")


def calibration_name(sensor_id: str, taken) -> str:
    """The name of a sensor's calibration entry: ``<sensor_id>_cal``, or
    ``_cal_2``, ``_cal_3``… when another entry already has it (a sensor
    renamed by hand keeps its entry's name)."""
    name, n = f"{sensor_id}_cal", 1
    while name in taken:
        n += 1
        name = f"{sensor_id}_cal_{n}"
    return name


def _existing_identity() -> dict:
    path = paths.robot_identity_path()
    if not path.is_file():
        return {}
    try:
        return yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError:
        return {}


_graph_cache: dict[str, list[str]] = {}


def _ros2_list(what: str) -> list[str]:
    """Visible nodes ("node") or topics ("topic").

    Read through ros-fairy's own one-participant snapshot (the one the
    watchdog uses), not `ros2 node list`/`ros2 topic list`: each of those adds
    a DDS participant and starts a ros2 daemon, and on a robot near
    CycloneDDS's 32-participants-per-host limit they can fail and make setup
    wrongly refuse. Taken once per run.
    """
    if not _graph_cache:
        from fairy.harvest import ros_snapshot
        try:
            snap = ros_snapshot.take(nodes_only=True)
        except ros_snapshot.SnapshotError:
            snap = {}
        _graph_cache["node"] = list(snap.get("nodes") or [])
        _graph_cache["topic"] = [t["name"] for t in snap.get("topics") or []]
    return list(_graph_cache.get(what, []))


def _live_topics(console: Console) -> list[str]:
    return _ros2_list("topic")


def ask_robot(console: Console, current: dict) -> dict:
    robot = current.get("robot") or {}
    owner = current.get("owner") or {}
    answers = {
        "name": _ask(console, "Robot name",
                     validate=lambda s: len(s) <= 40,
                     default=robot.get("name"),
                     reason="40 characters max"),
        "platform": _ask(console, "Platform (make and model)",
                         default=robot.get("platform")),
        "serial_number": _ask(console, "Serial number / asset tag",
                              default=robot.get("serial_number")),
    }
    org = _ask(console, "Owning organization",
               default=owner.get("organization"))
    email = _ask(console, "Contact email",
                 validate=lambda s: bool(EMAIL_RE.match(s)),
                 default=owner.get("contact_email"),
                 reason="that doesn't look like an email address")
    return {"robot": answers,
            "owner": {"organization": org, "contact_email": email,
                      **({"default_license": owner["default_license"]}
                         if owner.get("default_license") else {})}}


def ask_sensors(console: Console, current: dict) -> tuple[list, list]:
    sensors: list[dict] = []
    calibrations: list[dict] = []
    # Idempotent re-run: existing sensors are kept unless explicitly dropped,
    # so declining the add-loop can't silently wipe the configuration.
    existing = list(current.get("sensors") or [])
    if existing:
        names = ", ".join(s.get("sensor_id", "?") for s in existing)
        if Confirm.ask(f"Keep the {len(existing)} sensor(s) already "
                       f"configured ({names})?", default=True,
                       console=console):
            sensors = existing
            kept_refs = {s.get("calibration") for s in sensors}
            calibrations = [c for c in (current.get("calibrations") or [])
                            if c.get("name") in kept_refs]
    live = _live_topics(console)
    if live:
        console.print(f"[dim]Live topics seen: {', '.join(live[:12])}"
                      f"{' …' if len(live) > 12 else ''}[/dim]")
    while Confirm.ask("Add a sensor?", default=not sensors, console=console):
        seen = {s["sensor_id"] for s in sensors}
        sid = _ask(console, "Sensor id (lowercase slug, e.g. gps0)",
                   validate=lambda s, seen=seen: bool(SLUG_RE.match(s))
                   and s not in seen,
                   reason="lowercase letters/digits/underscore, and unique")
        stype = Prompt.ask("Type", choices=SENSOR_TYPES, console=console)
        make = _ask(console, "Make and model")
        topic = _ask(console, "Topic", validate=lambda s: s.startswith("/"),
                     reason="topics start with /")
        if live and topic not in live:
            if not Confirm.ask(f"{topic} isn't being published right now — "
                               f"use it anyway?", default=True,
                               console=console):
                continue
        frame = Prompt.ask("TF frame id (Enter to skip)", default="",
                           show_default=False, console=console).strip() or None
        sensor = {"sensor_id": sid, "type": stype, "make_model": make,
                  "topic": topic}
        if frame:
            sensor["frame_id"] = frame
        cal_path = Prompt.ask("Calibration file path (Enter to skip)",
                              default="", show_default=False,
                              console=console).strip()
        if cal_path:
            for _ in range(MAX_ATTEMPTS - 1):
                if Path(cal_path).is_file():
                    break
                console.print("[yellow]That file doesn't exist.[/yellow]")
                cal_path = Prompt.ask("Calibration file path (Enter to "
                                      "skip)", default="",
                                      show_default=False,
                                      console=console).strip()
                if not cal_path:
                    break
            if cal_path and Path(cal_path).is_file():
                cal_name = calibration_name(
                    sid, {c.get("name") for c in calibrations})
                # Absolute: the watchdog (root, cwd "/") reads it later.
                calibrations.append({
                    "name": cal_name,
                    "source_path": str(Path(cal_path).expanduser().resolve())})
                sensor["calibration"] = cal_name
        sensors.append(sensor)
    return sensors, calibrations


def ask_operators(console: Console) -> list[str]:
    """Other accounts that will record missions on this robot.

    The account running setup is added anyway (it's the one behind sudo);
    accounts already in the group are listed so nobody is asked twice.
    """
    me = operators.invoking_user()
    already = [m for m in operators.members() if m != me]
    if already:
        console.print(f"[dim]Already in the '{GROUP_NAME}' group: "
                      f"{', '.join(already)}[/dim]")
    prompt = ("Other accounts that will record missions (names separated by "
              "spaces, Enter for none)")
    for _ in range(MAX_ATTEMPTS):
        names = [n for n in operators.parse_names(
            Prompt.ask(prompt, default="", show_default=False,
                       console=console))
            if n != me and n not in already]
        unknown = [n for n in names if not operators.account_exists(n)]
        if not unknown:
            return names
        console.print(f"[yellow]Sorry, there's no account named "
                      f"{', '.join(unknown)} on this computer.[/yellow]")
    raise SetupAborted(f"Gave up on '{prompt}' after {MAX_ATTEMPTS} attempts.")


# Entries fairy keeps in its data directory: a folder holding only these
# (or nothing) can be taken over.
_DATA_ENTRIES = {"spool", "archive", "index.db", "index.db-wal",
                 "index.db-shm", "watchdog.state", "ros_processes.json",
                 "log"}


def has_missions(var_dir: Path) -> bool:
    """Whether ``var_dir`` holds missions: saved ones, or one in progress."""
    archive = var_dir / "archive"
    if archive.is_dir() and any(not p.name.startswith(".")
                                for p in archive.iterdir()):
        return True
    spool = var_dir / "spool"
    bags = spool / "bags"
    return (spool / "mission_context.json").exists() \
        or (spool / "harvest.json").exists() \
        or (bags.is_dir() and any(bags.iterdir()))


def current_var_dir(console: Console) -> Path | None:
    """The data directory in use, or None when paths.yaml is broken (setup
    then writes a good one over it)."""
    try:
        return paths.var_dir()
    except paths.PathsConfigError as exc:
        console.print(f"[yellow]{exc}[/yellow]")
        console.print("[dim]Setup will write it again with the folder you "
                      "choose.[/dim]")
        return None


def data_dir_problem(new: str, current: Path | None) -> str | None:
    """Why ``new`` can't become the data directory, or None.

    Moving existing missions is move_data's job; setup only chooses where
    they go while there are none (or keeps the current place). ``current``
    None: paths.yaml is broken, so no folder is known to hold missions."""
    if not os.path.isabs(new):
        return f"{new} isn't an absolute path (start it with /)"
    target = Path(os.path.normpath(new))
    if target == current:
        return None
    if target == paths.config_dir() or paths.config_dir() in target.parents:
        return f"{target} is inside the configuration folder"
    if current is not None and has_missions(current):
        return (f"missions are already kept in {current}. To move them, run "
                f"`ros2 fairy move_data {target}`")
    if target.is_dir():
        others = [p.name for p in target.iterdir()
                  if p.name not in _DATA_ENTRIES]
        if others:
            return (f"{target} already holds other things ({', '.join(others[:3])}"
                    f"{', …' if len(others) > 3 else ''}); choose an empty or "
                    f"new folder, e.g. {target / 'ros-fairy'}")
    elif target.exists():
        return f"{target} exists and isn't a folder"
    return None


def free_space(folder: Path) -> str:
    """Free space on the disk ``folder`` is (or would be) on, for people."""
    from fairy.ui.review import human_size
    probe = folder
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return f"{human_size(shutil.disk_usage(probe).free)} free"
    except OSError:
        return "free space unknown"


def ask_var_dir(console: Console, current: Path | None) -> Path:
    """Where recordings and saved missions are kept (Enter keeps it)."""
    prompt = "Where should recordings and saved missions be kept?"
    default = current or Path(paths.DEFAULT_VAR_DIR)
    for _ in range(MAX_ATTEMPTS):
        answer = Prompt.ask(prompt, default=str(default),
                            console=console).strip()
        problem = data_dir_problem(answer, current)
        if problem is None:
            return Path(os.path.normpath(answer))
        console.print(f"[yellow]Sorry, {problem}.[/yellow]")
    raise SetupAborted(f"Gave up on '{prompt}' after {MAX_ATTEMPTS} attempts.")


def review(console: Console, config: dict,
           operator_names: list[str] | None = None,
           var_dir: Path | None = None) -> bool:
    table = Table.grid(padding=(0, 2))
    table.add_column(style="bold")
    table.add_column()
    table.add_row("Robot", f"{config['robot']['name']} "
                           f"({config['robot']['platform']})")
    table.add_row("Serial", config["robot"]["serial_number"])
    table.add_row("Owner", f"{config['owner']['organization']} "
                           f"<{config['owner']['contact_email']}>")
    for sensor in config.get("sensors", []):
        cal = f", cal: {sensor['calibration']}" if sensor.get(
            "calibration") else ""
        table.add_row(f"Sensor {sensor['sensor_id']}",
                      f"{sensor['type']} — {sensor['make_model']} on "
                      f"{sensor['topic']}{cal}")
    table.add_row("Operators", ", ".join(
        [f"{operators.invoking_user()} (you)", *(operator_names or [])]))
    if var_dir is not None:
        table.add_row("Missions kept in", f"{var_dir} ({free_space(var_dir)})")
    console.print(Panel(table, title="Configuration review",
                        border_style="cyan"))
    return Confirm.ask("Write this configuration?", default=True,
                       console=console)


def write_identity(config: dict) -> None:
    """Write robot_identity.yaml atomically, keeping the previous one as
    robot_identity.yaml.bak."""
    config_dir = paths.config_dir()
    config_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    path = paths.robot_identity_path()
    if path.is_file():
        backup = path.with_name(path.name + ".bak")
        fsio.atomic_write_text(backup, path.read_text(errors="replace"),
                               mode=0o644)
    fsio.atomic_write_text(path, yaml.safe_dump(config, sort_keys=False,
                                                allow_unicode=True),
                           mode=0o644)


def write_paths_file(var_dir: Path) -> None:
    """Record where the data directory is, for every process to read
    (paths.var_dir); the default needs no file."""
    path = paths.paths_file()
    if var_dir == Path(paths.DEFAULT_VAR_DIR):
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        "# Where ROS F.A.I.R.y keeps recordings and saved missions. Written by\n"
        "# `ros2 fairy setup --var-dir` and `ros2 fairy move_data`; to move\n"
        "# missions that already exist, use move_data, not an edit here.\n"
        + yaml.safe_dump({"var_dir": str(var_dir)}))
    tmp.chmod(0o644)
    tmp.replace(path)


def create_dirs() -> None:
    """Create the ``ros-fairy`` group and the shared directories it owns."""
    try:
        gid = grp.getgrnam(GROUP_NAME).gr_gid
    except KeyError:
        try:
            subprocess.run(["groupadd", "--system", GROUP_NAME], check=False)
        except OSError:
            pass  # no groupadd: the folders stay the creator's group
        try:
            gid = grp.getgrnam(GROUP_NAME).gr_gid
        except KeyError:
            gid = -1
    for directory in (paths.var_dir(), paths.spool_dir(), paths.bags_dir(),
                      paths.archive_dir()):
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o2775)
        if gid >= 0:
            try:
                os.chown(directory, -1, gid)
            except PermissionError:
                pass
    # Fix files an earlier root-only run may have left group-unwritable.
    for f in (paths.index_db_path(),):
        if f.exists():
            try:
                f.chmod(0o664)
                if gid >= 0:
                    os.chown(f, -1, gid)
            except OSError:
                pass


def add_operators(console: Console, extra: list[str]) -> None:
    """Put the human behind sudo, and ``extra``, into the ros-fairy group.

    Without it every non-root account is locked out of the spool and the
    index, so mission_start fails on the first real mission. SUDO_USER
    survives `sudo su` (su without `-` keeps the environment) but not a
    login shell; then only ``extra`` is added.
    """
    me = os.environ.get("SUDO_USER", "")
    names = list(dict.fromkeys(
        ([me] if me and me != "root" else []) + list(extra)))
    if not names:
        console.print(f"[yellow]No operator accounts were added to the "
                      f"'{GROUP_NAME}' group, so only root can record "
                      f"missions. Add them with: {operators.ADD_HINT}"
                      "[/yellow]")
        return
    outcome = operators.add(names)
    added = [n for n in names if outcome[n] == operators.ADDED]
    for state, style, text in (
            (operators.ADDED, "green", "Added to the '{g}' group: {n}."),
            (operators.ALREADY, "dim", "Already in the '{g}' group: {n}."),
            (operators.NO_ACCOUNT, "yellow", "No such account, skipped: {n}."),
            (operators.FAILED, "red",
             "Couldn't add {n} (`usermod` failed). Try again later with: "
             "ros2 fairy add_operator {n}")):
        which = [n for n in names if outcome[n] == state]
        if which:
            console.print(f"[{style}]" + text.format(
                g=GROUP_NAME, n=", ".join(which)) + f"[/{style}]")
    if added:
        console.print(f"[dim]{operators.NEXT_LOGIN}[/dim]")


def write_watchdog_env(env: dict[str, str]) -> None:
    """Persist a previously-captured ROS environment for the watchdog service.

    Written as a systemd EnvironmentFile loaded by the unit's
    ``EnvironmentFile=``. Takes the environment rather than capturing it
    itself: it commonly runs as root (see :func:`_apply`), and root's own
    environment is not what should be captured — the caller must capture
    ``ros_env.capture()`` from whichever shell actually has ROS 2 sourced
    (normally the unprivileged operator's) and hand it in. Validation/abort
    of that source is the caller's job (:func:`_check_ros_visible`).

    The service runs as root, so search-path entries an ordinary user can
    write to (``~/.local/bin`` from the operator's PATH) are dropped: root
    would otherwise run whatever that user puts there.
    """
    safe, _ = ros_env.root_safe_env(env)
    ros_env.write_file(paths.watchdog_env_path(), safe)


def _ensure_ros_environment(console: Console, explicit: str | None) -> bool:
    """Make sure ROS 2 is sourced in this process, sourcing it ourselves if not.

    Called after the root check, so this runs as root already — the one
    thing it cannot do is *become* root, which is why ``sudo`` is still
    required up front. See :func:`fairy.utils.ros_env.source_setup_bash`
    for why this step exists at all.
    """
    if shutil.which("ros2") is not None and "ROS_DISTRO" in os.environ:
        return True  # already sourced — e.g. the old `sudo su` workflow

    if explicit:
        setup_bash = Path(explicit)
        if not setup_bash.is_file():
            console.print(f"[red]{setup_bash} doesn't exist.[/red]")
            return False
    else:
        candidates = ros_env.find_setup_bash()
        if len(candidates) > 1:
            names = ", ".join(c.parent.name for c in candidates)
            console.print(
                f"[red]Multiple ROS 2 installs found ({names}). Say which "
                "one with: --ros-setup /opt/ros/<distro>/setup.bash[/red]")
            return False
        if not candidates:
            console.print(
                "[red]Couldn't find a ROS 2 install to source (looked under "
                "/opt/ros/*/setup.bash).\n"
                "Point me at it with --ros-setup <path to setup.bash>, or "
                f"source ROS 2 yourself before running setup.\n{SOURCE_RECIPE}"
                "[/red]")
            return False
        setup_bash = candidates[0]

    console.print(f"[dim]Sourcing {setup_bash} …[/dim]")
    try:
        changed = ros_env.source_setup_bash(setup_bash)
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        console.print(f"[red]Couldn't source {setup_bash}: {exc}[/red]")
        return False
    os.environ.update(changed)
    if shutil.which("ros2") is None:
        console.print(f"[red]Sourced {setup_bash} but still can't find ros2 "
                      "on PATH — is this really a ROS 2 install?[/red]")
        return False
    return True


def _check_ros_visible(console: Console) -> bool:
    """Refuse to install a blind watchdog (issue #29 root cause).

    The service inherits exactly this shell's ROS environment. If ROS_DISTRO is
    unset (env stripped under sudo) or the robot graph isn't visible from here
    (wrong domain/RMW, or software not started), the service would harvest an
    empty graph at every mission — fail now with the one recipe that fixes it.
    """
    if "ROS_DISTRO" not in ros_env.capture():
        console.print(
            "[red]No ROS environment is available to capture for the "
            "background service (ROS_DISTRO is unset). The watchdog would "
            "record no software versions, ROS graph, or robot description.\n"
            f"{SOURCE_RECIPE}[/red]")
        return False
    if not _ros2_list("node"):
        # ROS is sourced: SOURCE_RECIPE, which says to source it, doesn't fit.
        console.print(
            "[red]ROS is sourced but no nodes are visible (`ros2 node list` is "
            "empty), so the watchdog would harvest an empty graph. Start the "
            "robot software and check that ROS_DOMAIN_ID / RMW_IMPLEMENTATION "
            "in this shell match it (`ros2 node list` should list the "
            "robot's nodes), then re-run.[/red]")
        containers = _ros_container_names()
        if len(containers) == 1:
            console.print(
                f"[yellow]ROS is running in container {containers[0]}: if "
                "that's the robot, take its DDS settings with "
                f"`--from-container {containers[0]}`.[/yellow]")
        elif containers:
            console.print(
                f"[yellow]ROS is running in containers {', '.join(containers)}"
                ": if one of them is the robot, take its DDS settings with "
                "`--from-container <name>`.[/yellow]")
        return False
    return True


def _ros_container_names() -> list[str]:
    from fairy.harvest import docker_info
    try:
        return [c["name"] for c in docker_info.ros_containers()]
    except docker_info.DockerUnavailable:
        return []


def interpreter_root_safe(python: str) -> bool:
    """Only root can change ``python``: the directory it sits in (and, for a
    symlink such as a venv's ``bin/python``, the one it points into)."""
    return all(ros_env.root_safe_dir(str(Path(p).parent))
               for p in (python, os.path.realpath(python)))


def service_import_location(python: str, env: dict[str, str]) -> str | None:
    """Where ``python`` would import fairy from as the watchdog service,
    or ``None`` if it can't import it at all.

    Reproduces what the unit sees: only the root-safe part of ``env`` (what
    :func:`write_watchdog_env` writes), no user site-packages, and ``/`` as
    the working directory, so this checkout isn't found by accident.
    """
    safe, _ = ros_env.root_safe_env(env)
    safe["PYTHONNOUSERSITE"] = "1"
    try:
        result = subprocess.run(
            [python, "-c", "import os, fairy; "
             "print(os.path.dirname(os.path.realpath(fairy.__file__)))"],
            env=safe, cwd="/", capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _choose_service_python(console: Console,
                           env: dict[str, str]) -> str | None:
    """The interpreter the watchdog unit will run, or ``None`` (and why).

    The one running setup comes first, so a robot whose ROS uses another
    Python than ``/usr/bin/python3`` still works. It must be root-owned,
    though: the service runs as root, so an interpreter in a home-directory
    venv would let that user's files run as root.
    """
    candidates = [sys.executable] if interpreter_root_safe(sys.executable) \
        else []
    if SYSTEM_PYTHON not in candidates and Path(SYSTEM_PYTHON).exists():
        candidates.append(SYSTEM_PYTHON)
    mine = str(Path(__file__).resolve().parents[1])
    for python in candidates:
        found = service_import_location(python, env)
        if found is None:
            continue
        if found != mine:
            console.print(
                f"[yellow]The watchdog service will run the fairy package "
                f"installed in {found}, not this one ({mine}). Keep them at "
                "the same version, or `ros2 fairy doctor` will warn that the "
                "watchdog runs different code.[/yellow]")
        return python
    console.print(
        "[red]The watchdog service runs as root and can only load the fairy "
        "package from directories that only root can change. This copy is in "
        f"{mine}, which the service can't use (a colcon workspace or a venv "
        "in a home directory, for example).\n"
        "Install it system-wide from the checkout with `./install.sh`, then "
        "run `ros2 fairy setup` again.[/red]")
    return None


def _service_main_pid() -> int | None:
    """The pid of the watchdog service's main process, or None."""
    try:
        result = subprocess.run(
            ["systemctl", "show", "-p", "MainPID", "--value", SERVICE_NAME],
            capture_output=True, text=True)
        pid = int(result.stdout.strip())
    except (OSError, ValueError):
        return None
    return pid or None


def _state_written_by(pid: int | None) -> bool:
    """Whether watchdog.state was written by the process ``pid``."""
    if pid is None:
        return False
    try:
        state = json.loads(paths.watchdog_state_path().read_text())
    except (OSError, ValueError):
        return False
    return isinstance(state, dict) and state.get("pid") == pid


def install_service(console: Console, env: dict[str, str],
                    python: str = SYSTEM_PYTHON) -> bool:
    if not interpreter_root_safe(python):
        console.print(f"[red]Won't install the watchdog service with {python}:"
                      " it runs as root, and that interpreter isn't in a "
                      "root-owned directory.[/red]")
        return False
    write_watchdog_env(env)
    unit_src = Path(__file__).resolve().parent.parent / "watchdog" / \
        SERVICE_NAME
    unit = unit_src.read_text().replace(
        f"ExecStart={SYSTEM_PYTHON} ", f"ExecStart={python} ")
    (UNIT_DIR / SERVICE_NAME).write_text(unit)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", SERVICE_NAME], check=True)
    # restart, not start: a running watchdog must pick up the new
    # environment, interpreter and data directory.
    subprocess.run(["systemctl", "restart", SERVICE_NAME], check=True)
    deadline = time.monotonic() + 10
    first_pid = None
    while True:
        active = subprocess.run(["systemctl", "is-active", SERVICE_NAME],
                                capture_output=True, text=True)
        state = active.stdout.strip()
        pid = _service_main_pid() if state == "active" else None
        first_pid = first_pid or pid
        # watchdog.state is left over from the previous watchdog on a re-run:
        # only one written by the process systemd just started counts.
        if pid is not None and _state_written_by(pid):
            return True
        if state == "failed":
            return False  # crashed on start — no point waiting out the timer
        if time.monotonic() >= deadline:
            # Still busy with what the spool holds (big bags) but up the
            # whole time: the same process, not one restarted after a crash.
            return pid is not None and pid == first_pid
        time.sleep(0.5)


def _collect(console: Console, operator_names: list[str] | None = None,
             var_dir: Path | None = None
             ) -> tuple[dict, list[str], Path] | None:
    """The unprivileged half: the interactive wizard. No root needed.

    Returns the robot configuration, the other operator accounts to add and
    the data directory (``operator_names`` / ``var_dir`` when given:
    --operator and --var-dir skip those questions).

    Reading /etc/ros-fairy/robot_identity.yaml to offer current values as
    defaults works without root too — :func:`write_identity` leaves it
    world-readable (0644).

    Raises SetupAborted when an answer was wrong too many times (or the
    data directory can't be chosen here).
    """
    override = os.environ.get(paths.VAR_DIR_ENV)
    if var_dir is None and override:
        # As for --var-dir: the folders would be made where the variable
        # says, whatever the answer.
        raise SetupAborted(
            f"{paths.VAR_DIR_ENV} is set in this shell ({override}) and would "
            "override where missions are kept. Unset it and try again (or "
            f"keep it with --var-dir {override}).")
    current = _existing_identity()
    if current:
        console.print("[dim]Existing configuration found — current values "
                      "are offered as defaults.[/dim]")
    config = ask_robot(console, current)
    sensors, calibrations = ask_sensors(console, current)
    if sensors:
        config["sensors"] = sensors
    if calibrations:
        config["calibrations"] = calibrations
    # Sections this wizard doesn't ask about (`recording:` — the topics
    # and storage mission_record uses — or anything hand-added) are kept,
    # not silently dropped by a re-run.
    for key, value in current.items():
        if key not in ("robot", "owner", "sensors", "calibrations"):
            config[key] = value
    if operator_names is None:
        operator_names = ask_operators(console)
    if var_dir is None:
        var_dir = ask_var_dir(console, current_var_dir(console))
    if not review(console, config, operator_names, var_dir):
        console.print("Nothing was written.")
        return None
    return config, operator_names, var_dir


def _unit_python() -> str | None:
    """The interpreter the installed watchdog unit runs, or None."""
    try:
        text = (UNIT_DIR / SERVICE_NAME).read_text()
    except OSError:
        return None
    return next((line.split("=", 1)[1].split()[0]
                 for line in text.splitlines()
                 if line.startswith("ExecStart=")), None)


def _service_active() -> bool:
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet",
                               SERVICE_NAME]).returncode == 0
    except OSError:
        return False


def _adopt_container_discovery(console: Console, name: str) -> bool:
    """--from-container: take the container's DDS discovery settings into
    this process, before ROS is checked and the environment captured (the
    rest, ROS itself and the overlays, still comes from this shell)."""
    from fairy.harvest import docker_info
    try:
        containers = docker_info.ros_containers()
    except docker_info.DockerUnavailable as exc:
        console.print(f"[red]Can't read the container's settings: {exc}."
                      "[/red]")
        return False
    container = next((c for c in containers if c["name"] == name), None)
    if container is None:
        running = ", ".join(c["name"] for c in containers) or "none"
        console.print(f"[red]No running container named {name} has ROS in "
                      f"its environment (running ROS containers: {running})."
                      "[/red]")
        return False
    if container.get("disagreeing"):
        from fairy.subcommands.doctor import _discovery_summary
        console.print(f"[red]{name}'s ROS processes don't all use the same "
                      "DDS settings: " + " / ".join(
                          _discovery_summary(s)
                          for s in container["disagreeing"])
                      + ". Give them the same settings first.[/red]")
        return False
    env = container["env"]
    for key in ros_env.SESSION_ADOPT_KEYS:
        if key in env:
            os.environ[key] = env[key]
        else:
            os.environ.pop(key, None)  # the container uses the default
    used = [f"{k}={env[k]}" for k in ros_env.SESSION_ADOPT_KEYS if k in env]
    seen = (" (as its ROS processes run)"
            if container.get("source") == "processes" else "")
    console.print(f"Using the DDS discovery settings of container {name}"
                  f"{seen}: {', '.join(used) or 'all defaults'}.")
    profiles = [k for k in ros_env.DDS_PROFILE_KEYS if k in env]
    if profiles:
        console.print(f"[yellow]{name} also uses a DDS profile "
                      f"({', '.join(f'{k}={env[k]}' for k in profiles)}): "
                      "that path is inside the container, so the recording "
                      "assistant keeps this shell's profile settings. Make "
                      "sure they match.[/yellow]")
    if container["network"] != "host":
        console.print(f"[yellow]{name} is on its own Docker network "
                      f"({container['network'] or 'default'}): the "
                      "recording assistant may not discover its nodes even "
                      "with the same settings.[/yellow]")
    return True


def _refresh_env(console: Console, env: dict[str, str], python: str) -> int:
    """setup --refresh-env, the unprivileged half: show what changes, update
    an open mission's session.env, then re-install the service with the new
    environment (through sudo) and report doctor's environment checks."""
    old = ros_env.read_file(paths.watchdog_env_path())
    new_safe, _ = ros_env.root_safe_env(env)
    differences = ros_env.service_differences(old, env)
    unit_python = _unit_python()
    if new_safe == old and unit_python == python and _service_active():
        console.print("[green]The recording assistant's ROS environment is "
                      "already up to date.[/green]")
        return 0
    console.print("Updating the recording assistant's ROS environment "
                  "(now → from this shell):")
    for line in differences or ["search paths only"]:
        console.print(f"  {line}")
    if unit_python and unit_python != python:
        console.print(f"  interpreter: {unit_python} → {python}")
    session = paths.session_env_path()
    if session.exists():
        # The open mission's recording settings, adopted by the watchdog at
        # harvest time (what mission_record would write).
        try:
            ros_env.write_file(session, env, mode=0o664)
            console.print("[dim]The open mission's ROS settings were updated "
                          "too.[/dim]")
        except OSError as exc:
            console.print(f"[yellow]Couldn't update the open mission's ROS "
                          f"settings ({exc}); the next mission_record will."
                          "[/yellow]")
    payload = {"refresh_env": True, "env": env, "python": python}
    if os.geteuid() == 0:
        code = 0 if _apply(console, payload) else 1
    else:
        console.print("[dim]Restarting the recording assistant needs root: "
                      "you may be asked for your password.[/dim]")
        code = _apply_via_sudo(console, payload)
    if code == 0:
        from fairy.subcommands import doctor
        for check in (doctor._check_service_env, doctor._check_service_python,
                      doctor._check_watchdog):
            result = check()
            detail = f" — {result['detail']}" if result["detail"] else ""
            console.print(f" {doctor._GLYPH[result['status']]} "
                          f"{result['title']}{detail}")
    return code


def _apply(console: Console, payload: dict) -> bool:
    """The privileged half: write /etc, create the group, install the service.

    Runs as root — either because the whole process already was (the
    old-style ``sudo ros-fairy-setup``/``sudo ros2 fairy setup``), or because
    :func:`_apply_via_sudo` re-exec'd just this step. Either way, ``payload``
    was built entirely by the unprivileged :func:`_collect` phase — this
    function does no interactive prompting and no ROS 2 access of its own,
    so it needs nothing beyond filesystem/systemd privileges.
    """
    if "edit" in payload:
        # The edit flags: only robot_identity.yaml.
        write_identity(payload["edit"])
        console.print(Panel(
            "Saved. Recordings from now on use it; saved missions keep the "
            "configuration they were recorded with.\nThe previous file is "
            f"{paths.robot_identity_path()}.bak.", border_style="green"))
        return True
    if payload.get("refresh_env"):
        # --refresh-env: only the environment, the interpreter and a restart.
        if install_service(console, payload["env"],
                           payload.get("python", SYSTEM_PYTHON)):
            console.print(Panel("The recording assistant restarted with the "
                                "new ROS environment.", border_style="green"))
            return True
        console.print("[red]The watchdog service didn't come up within 10 "
                      "seconds. Check: journalctl -u ros-fairy-watchdog[/red]")
        return False
    write_identity(payload["config"])
    if payload.get("var_dir"):
        write_paths_file(Path(payload["var_dir"]))
    create_dirs()
    add_operators(console, payload.get("operators", []))
    if install_service(console, payload["env"],
                       payload.get("python", SYSTEM_PYTHON)):
        console.print(Panel("Setup complete. ros-fairy is now watching for "
                            "recordings.", border_style="green"))
        return True
    console.print("[red]The watchdog service didn't come up within 10 "
                  "seconds. Check: journalctl -u ros-fairy-watchdog[/red]")
    return False


def _apply_via_sudo(console: Console, payload: dict) -> int:
    """Hand the collected config to a root re-exec of this same module.

    This is the one place a password prompt happens: sudo asks for it right
    here, at the point privilege is actually needed, instead of up front.
    The payload travels over the child's stdin (not a temp file, and not
    argv, which would leak it to ``ps``); sudo itself prompts on the
    terminal directly, so piping stdin doesn't interfere with that.

    sudo's default ``env_reset`` strips everything from the environment,
    including two things the child needs:

    - ``ROS_FAIRY_CONFIG_DIR``/``ROS_FAIRY_VAR_DIR``, if the caller relocated
      the install (``utils/paths.py``) — without them the privileged child
      would silently write to the *default* /etc, /var locations instead of
      the ones ``_collect`` just read from. ``--preserve-env`` names exactly
      these two, nothing else.
    - the ability to ``import fairy`` at all, for a colcon-workspace
      install where the package lives on ``PYTHONPATH`` (set by `source
      install/setup.bash`) rather than in the interpreter's default
      site-packages. Rather than preserving the *inherited* PYTHONPATH
      (which — per the same trust boundary ``ros_env.SESSION_ADOPT_KEYS``
      documents for session.env — would hand root's import machinery a
      loader path influenced by whatever the unprivileged shell happened to
      have), this computes the one correct directory from this *running,
      already-trusted* module's own resolved location and sets only that.
    """
    sudo = shutil.which("sudo")
    if sudo is None:
        console.print("[red]`sudo` isn't available here. Re-run this whole "
                      "command as root instead (e.g. `su -c 'ros2 fairy "
                      "setup'`).[/red]")
        return 1
    pkg_root = str(Path(__file__).resolve().parents[2])
    child_env = {**os.environ, "PYTHONPATH": pkg_root}
    result = subprocess.run(
        [sudo, "--preserve-env=ROS_FAIRY_CONFIG_DIR,ROS_FAIRY_VAR_DIR,PYTHONPATH",
         sys.executable, "-m", "fairy.subcommands.setup",
         "--apply-from-stdin"],
        input=json.dumps(payload).encode(), env=child_env)
    return result.returncode


def run(args, console: Console | None = None) -> int:
    _configure_logging(getattr(args, "debug", False))
    console = console or Console()

    if getattr(args, "apply_from_stdin", False):
        if os.geteuid() != 0:
            console.print("[red]--apply-from-stdin is internal; just run "
                          "`ros2 fairy setup`.[/red]")
            return 1
        try:
            payload = json.loads(sys.stdin.read())
        except json.JSONDecodeError as exc:
            console.print(f"[red]Couldn't read the staged configuration: "
                          f"{exc}[/red]")
            return 1
        return 0 if _apply(console, payload) else 1

    from fairy.subcommands import setup_edit
    editing = setup_edit.wanted(args)
    if editing or getattr(args, "show", False):
        clash = [flag for flag, attr in (
            ("--operator", "operator"), ("--var-dir", "var_dir"),
            ("--refresh-env", "refresh_env"),
            ("--from-container", "from_container"))
            if getattr(args, attr, None)]
        if editing and getattr(args, "show", False):
            clash.append("--show")
        if clash:
            what = ("the flags that change the configuration" if editing
                    else "--show")
            console.print(f"[red]{' and '.join(clash)} can't be combined "
                          f"with {what}; run them separately.[/red]")
            return 1
        if not editing:
            return setup_edit.show(console)
        return setup_edit.run(args, console)

    from_container = getattr(args, "from_container", None)
    refresh = getattr(args, "refresh_env", False)
    if refresh:
        clash = [flag for flag, attr in (("--operator", "operator"),
                                         ("--var-dir", "var_dir"))
                 if getattr(args, attr, None)]
        if clash:
            console.print(f"[red]--refresh-env only updates the ROS "
                          f"environment; run {' and '.join(clash)} without "
                          "it.[/red]")
            return 1
        if not paths.robot_identity_path().is_file() or \
                not (UNIT_DIR / SERVICE_NAME).is_file():
            console.print("[red]This robot isn't set up yet: run `ros2 fairy "
                          "setup` (without --refresh-env).[/red]")
            return 1
    if from_container and not _adopt_container_discovery(console,
                                                         from_container):
        return 1

    if os.geteuid() == 0:
        # Running as root directly (old-style `sudo ros-fairy-setup` /
        # `sudo ros2 fairy setup`) — ROS may not be sourced in *this* root
        # shell even if it was in the one `sudo` was run from.
        if not _ensure_ros_environment(console, getattr(args, "ros_setup", None)):
            return 1
    if not _check_ros_visible(console):
        return 1
    if refresh:
        env = ros_env.capture()
        python = _choose_service_python(console, env)
        if python is None:
            return 1
        return _refresh_env(console, env, python)
    if shutil.which("docker") is None:
        console.print("[yellow]Docker not found — container snapshots will "
                      "be skipped. That's fine if this robot doesn't use "
                      "containers.[/yellow]")

    env = ros_env.capture()
    python = _choose_service_python(console, env)
    if python is None:
        return 1

    wanted = getattr(args, "operator", None)
    if wanted:
        wanted = list(dict.fromkeys(wanted))
        unknown = [n for n in wanted if not operators.account_exists(n)]
        if unknown:
            console.print(f"[red]There's no account named {', '.join(unknown)}"
                          " on this computer (--operator).[/red]")
            return 1

    chosen = getattr(args, "var_dir", None)
    if chosen is not None:
        if os.environ.get(paths.VAR_DIR_ENV) and \
                Path(os.path.normpath(chosen)) != paths.var_dir():
            console.print(f"[red]{paths.VAR_DIR_ENV} is set in this shell "
                          f"({paths.var_dir()}) and would override "
                          "--var-dir here. Unset it and try again.[/red]")
            return 1
        problem = data_dir_problem(chosen, current_var_dir(console))
        if problem:
            console.print(f"[red]Can't keep missions there: {problem}.[/red]")
            return 1
        chosen = Path(os.path.normpath(chosen))

    try:
        collected = _collect(console, wanted, chosen)
    except SetupAborted as exc:
        console.print(f"[red]{exc}[/red]")
        console.print("Nothing was written.")
        return 1
    if collected is None:
        return 0  # declined at the review
    config, operator_names, var_dir = collected
    payload = {"config": config, "env": env, "python": python,
               "operators": operator_names, "var_dir": str(var_dir)}

    if os.geteuid() == 0:
        return 0 if _apply(console, payload) else 1

    console.print("[dim]Saving this needs root — it writes /etc/ros-fairy "
                  "and installs the watchdog service. You may be asked for "
                  "your password.[/dim]")
    return _apply_via_sudo(console, payload)


def _add_setup_arguments(parser) -> None:
    parser.add_argument(
        "--debug", action="store_true",
        help="verbose logging to stderr (for engineers)")
    parser.add_argument(
        "--ros-setup", metavar="PATH", default=None,
        help="only used when running setup directly as root: path to the "
             "ROS 2 setup.bash to source (auto-detected from "
             "/opt/ros/*/setup.bash when there's exactly one)")
    parser.add_argument(
        "--refresh-env", action="store_true",
        help="only re-capture the ROS environment from this shell (distro, "
             "overlays, ROS_DOMAIN_ID, RMW, DDS profile) for the recording "
             "assistant and restart it; no questions")
    parser.add_argument(
        "--from-container", metavar="NAME",
        help="take the DDS discovery settings (ROS_DOMAIN_ID, RMW, discovery "
             "range, static peers) from this running container instead of "
             "this shell, for a robot whose ROS runs in Docker; with or "
             "without --refresh-env")
    parser.add_argument(
        "--var-dir", metavar="DIR",
        help="where to keep recordings and saved missions (default "
             "/var/ros-fairy). Skips that question. To move missions that "
             "already exist, use `ros2 fairy move_data`")
    parser.add_argument(
        "--operator", action="append", metavar="USER",
        help="another account that will record missions; repeatable. "
             "Skips the question about other operators")
    edit = parser.add_argument_group(
        "change one part of the configuration",
        "Without the wizard: only what these name changes. The result is "
        "checked, shown as a diff and confirmed; the previous file is kept "
        "as robot_identity.yaml.bak. Repeatable, and combinable in one call. "
        "Saved missions keep the configuration they were recorded with.")
    edit.add_argument("--show", action="store_true",
                      help="print the current configuration and exit")
    edit.add_argument("--robot-name", metavar="NAME")
    edit.add_argument("--platform", metavar="TEXT",
                      help="make and model of the robot")
    edit.add_argument("--serial", metavar="TEXT",
                      help="serial number or asset tag")
    edit.add_argument("--organization", metavar="TEXT",
                      help="the owning organization")
    edit.add_argument("--contact-email", metavar="EMAIL")
    edit.add_argument("--license", metavar="URL_OR_SPDX",
                      help="default license of the missions, a URL or an "
                           "SPDX identifier such as CC-BY-4.0; \"\" removes "
                           "it")
    edit.add_argument(
        "--add-sensor", action="append", metavar="SPEC",
        help="add a sensor: id=ID,type=TYPE,model=MAKE_MODEL,topic=TOPIC"
             "[,frame=FRAME][,calibration=FILE]; quote values with commas "
             f"(model=\"A, B\"). TYPE is one of {', '.join(SENSOR_TYPES)}")
    edit.add_argument(
        "--set-sensor", action="append", nargs=2, metavar=("ID", "SPEC"),
        help="change a sensor: the same KEY=VALUE pairs (id renames it); an "
             "empty frame= or calibration= removes it")
    edit.add_argument("--remove-sensor", action="append", metavar="ID",
                      help="remove a sensor (and its calibration entry)")
    edit.add_argument(
        "--record-topics", metavar="TOPICS",
        help="what mission_record records, comma-separated "
             "(/fix,/scan), or `all`")
    edit.add_argument(
        "--storage", metavar="NAME",
        help="mission_record's storage (mcap, sqlite3), or `default` for "
             "rosbag2's")
    edit.add_argument(
        "--upload-to", metavar="DEST",
        help="where `export --upload` and `upload` copy bundles: an rclone "
             "destination such as lab-nas:fairy/heron (set the remote up "
             "with `rclone config`), or `none`")
    edit.add_argument("--yes", "-y", action="store_true",
                      help="write the change without asking")
    parser.add_argument(
        "--apply-from-stdin", action="store_true",
        help=argparse.SUPPRESS)  # internal: used by the root re-exec only


class SetupVerb(VerbExtension):
    """One-time robot setup: identity file, directories, watchdog service."""

    def add_arguments(self, parser, cli_name):
        _add_setup_arguments(parser)

    def main(self, *, args):
        return guarded_main(run, args)


def main(argv: list[str] | None = None) -> None:
    """``ros-fairy-setup`` — a standalone entry point, and the root re-exec target.

    Two uses:

    1. This module invoked as ``python3 -m fairy.subcommands.setup
       --apply-from-stdin`` — what :func:`_apply_via_sudo` runs under
       ``sudo`` to commit an already-collected configuration. This is the
       normal path: the recommended top-level command is just
       ``ros2 fairy setup``, no sudo needed up front.
    2. The ``ros-fairy-setup`` console script, for people who prefer running
       the *whole* wizard as root in one shot (old style). Unlike
       ``ros2 fairy setup``, it's a plain console script, not a ros2cli verb,
       so it works even before ROS 2 is sourced/on PATH: ``sudo ros2 fairy
       setup`` can fail before Python ever runs, because sudo's
       ``secure_path`` usually excludes ``/opt/ros/<distro>/bin`` — the shell
       can't resolve ``ros2`` at all unless ROS was sourced before ``sudo``
       stripped the environment. ``ros-fairy-setup`` sidesteps that; see
       ``_ensure_ros_environment``.
    """
    parser = argparse.ArgumentParser(
        prog="ros-fairy-setup", description=SetupVerb.__doc__)
    _add_setup_arguments(parser)
    args = parser.parse_args(argv)
    sys.exit(guarded_main(run, args))


if __name__ == "__main__":
    main()
