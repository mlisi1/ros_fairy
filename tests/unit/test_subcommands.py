import importlib.util
import io
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from rich.console import Console

from fairy.manifest import builder
from fairy.subcommands import delete as delete_verb
from fairy.subcommands import (
    doctor,
    export,
    list_missions,
    mission_abort,
    mission_close,
    mission_diff,
    mission_record,
    mission_start,
    mission_status,
    repair,
)
from fairy.subcommands import setup as setup_cmd
from fairy.utils import clock, fsio, paths
from tests.unit.test_archive import _spool


def _console():
    return Console(file=io.StringIO(), width=120, force_terminal=False)


ARGS = SimpleNamespace()


# --- mission_start -----------------------------------------------------------

def test_mission_start_writes_context(fairy_dirs):
    answers = {"operator_name": "Jane", "goal": "Map the creek",
               "location_name": "Marsh Creek", "environment": None,
               "notes": None}
    console = _console()
    with mock.patch.object(mission_start.briefing, "ask_briefing",
                           return_value=answers):
        assert mission_start.run(ARGS, console=console) == 0
    context = json.loads(paths.mission_context_path().read_text())
    assert context["identity"]["operator_name"] == "Jane"
    assert context["identity"]["mission_id"].startswith("m-")
    assert "mission_record" in console.file.getvalue()


def test_mission_start_snapshots_session_ros_env(fairy_dirs):
    """The recording shell's ROS env is handed to the watchdog (issue #29)."""
    from fairy.utils import ros_env
    answers = {"operator_name": "Jane", "goal": "g", "location_name": "L",
               "environment": None, "notes": None}
    with mock.patch.object(mission_start.briefing, "ask_briefing",
                           return_value=answers), \
            mock.patch.dict(os.environ,
                            {"ROS_DISTRO": "jazzy", "ROS_DOMAIN_ID": "9"}):
        assert mission_start.run(ARGS, console=_console()) == 0
    env = ros_env.read_file(paths.session_env_path())
    assert env.get("ROS_DISTRO") == "jazzy" and env.get("ROS_DOMAIN_ID") == "9"


def test_mission_record_snapshots_session_ros_env(fairy_dirs):
    _spool(fairy_dirs)
    from fairy.utils import ros_env
    with mock.patch.object(mission_record.shutil, "which",
                           return_value="/usr/bin/ros2"), \
            mock.patch.object(mission_record.clock, "is_synchronized",
                              return_value=True), \
            mock.patch.dict(os.environ, {"ROS_DISTRO": "jazzy",
                                         "ROS_DOMAIN_ID": "9"}), \
            mock.patch.object(mission_record.subprocess, "Popen") as popen:
        popen.return_value.wait.return_value = 0
        assert mission_record.run(ARGS, console=_console()) == 0
    env = ros_env.read_file(paths.session_env_path())
    assert env.get("ROS_DOMAIN_ID") == "9"


def test_recorder_gets_no_terminal_on_stdin():
    # From Jazzy on, a recorder with a terminal on stdin turns on keyboard
    # controls; as a background job (its own process group) that stops it
    # (SIGTTOU) before it records anything.
    with mock.patch.object(mission_record.subprocess, "Popen") as popen:
        mission_record._start(["ros2", "bag", "record", "--all"])
    assert popen.call_args.kwargs["stdin"] is mission_record.subprocess.DEVNULL


def test_mission_start_keeps_existing_when_declined(fairy_dirs):
    existing = builder.new_mission_context("Sam", "Old goal", "Old place")
    fsio.atomic_write_json(paths.mission_context_path(), existing)
    with mock.patch.object(mission_start.Confirm, "ask",
                           return_value=False):
        assert mission_start.run(ARGS, console=_console()) == 0
    context = json.loads(paths.mission_context_path().read_text())
    assert context["identity"]["operator_name"] == "Sam"


def _old_mission_with_foreign_bag():
    """An unfinished mission whose only recording was referenced in place."""
    fsio.atomic_write_json(paths.mission_context_path(),
                           builder.new_mission_context("Sam", "Old", "Lab"))
    harvest = builder.compose_harvest(
        None, None, None, None, None,
        {m: "ok" for m in builder.HARVEST_MODULES})
    harvest["bags"] = [{"path": "/home/op/bags/old_run", "source": "detected"}]
    fsio.atomic_write_json(paths.harvest_json_path(), harvest)


def test_mission_start_replace_drops_previous_harvest(fairy_dirs):
    """Replacing must not hand the old graph snapshot and bag list to the new
    mission (seen 2026-09-30: a mission archived a bag from the day before)."""
    _old_mission_with_foreign_bag()
    answers = {"operator_name": "Jane", "goal": "New", "location_name": "L",
               "environment": None, "notes": None}
    console = _console()
    with mock.patch.object(mission_start.Confirm, "ask", return_value=True), \
            mock.patch.object(mission_start.briefing, "ask_briefing",
                              return_value=answers):
        assert mission_start.run(ARGS, console=console) == 0
    assert not paths.harvest_json_path().exists()
    assert "/home/op/bags/old_run" in console.file.getvalue()
    context = json.loads(paths.mission_context_path().read_text())
    assert context["intent"]["goal"] == "New"


def test_mission_start_declined_keeps_previous_harvest(fairy_dirs):
    _old_mission_with_foreign_bag()
    with mock.patch.object(mission_start.Confirm, "ask", return_value=False):
        assert mission_start.run(ARGS, console=_console()) == 0
    assert paths.harvest_json_path().exists()


def test_mission_start_refuses_replace_with_spool_recordings(fairy_dirs):
    """Spool bags exist nowhere else: close the old mission first."""
    _spool(fairy_dirs)
    fsio.atomic_write_json(paths.mission_context_path(),
                           builder.new_mission_context("Sam", "Old", "Lab"))
    console = _console()
    with mock.patch.object(mission_start.Confirm, "ask") as ask:
        assert mission_start.run(ARGS, console=console) == 1
    ask.assert_not_called()
    assert "mission_close" in console.file.getvalue()
    assert paths.harvest_json_path().exists()


def test_mission_start_refuses_replace_while_recording(fairy_dirs):
    _old_mission_with_foreign_bag()
    fsio.atomic_write_json(paths.watchdog_state_path(),
                           {"state": "RECORDING", "pid": os.getpid()})
    console = _console()
    with mock.patch.object(mission_start.Confirm, "ask") as ask:
        assert mission_start.run(ARGS, console=console) == 1
    ask.assert_not_called()
    assert "recording is in progress" in console.file.getvalue()


# --- mission_abort -----------------------------------------------------------

def _abort(answers):
    """Run mission_abort with scripted confirmations; returns (rc, output,
    times asked). Questions are folded into the output (the prompt itself is
    mocked away) and whitespace is normalised against console wrapping."""
    console = _console()
    with mock.patch.object(mission_abort.Confirm, "ask",
                           side_effect=answers) as ask:
        rc = mission_abort.run(ARGS, console=console)
    text = console.file.getvalue() + " ".join(c.args[0]
                                              for c in ask.call_args_list)
    return rc, " ".join(text.split()), ask.call_count


def _open_mission():
    fsio.atomic_write_json(paths.mission_context_path(),
                           builder.new_mission_context("Sam", "Survey", "Lab"))


def test_mission_abort_nothing_open(fairy_dirs):
    rc, out, asked = _abort([])
    assert rc == 0 and asked == 0
    assert "no mission in progress" in out


def test_mission_abort_briefing_only_asks_once(fairy_dirs):
    _open_mission()
    rc, out, asked = _abort([True])
    assert rc == 0 and asked == 1
    assert "'Survey'" in out and "Mission aborted" in out
    assert not paths.mission_context_path().exists()


def test_mission_abort_declined_changes_nothing(fairy_dirs):
    _open_mission()
    rc, out, asked = _abort([False])
    assert rc == 0 and asked == 1
    assert paths.mission_context_path().exists()


def test_mission_abort_with_recording_asks_again(fairy_dirs):
    _spool(fairy_dirs)
    bag = paths.bags_dir() / "rosbag2_0"
    assert bag.is_dir()

    rc, out, asked = _abort([True, False])  # second thoughts at the bag list
    assert rc == 0 and asked == 2
    assert "rosbag2_0" in out and "deleted permanently" in out
    assert bag.is_dir() and paths.harvest_json_path().exists()

    rc, out, asked = _abort([True, True])
    assert rc == 0 and asked == 2
    assert not bag.exists()
    assert not paths.harvest_json_path().exists()
    assert not paths.mission_context_path().exists()


def test_mission_abort_leaves_foreign_recordings_on_disk(fairy_dirs, tmp_path):
    _old_mission_with_foreign_bag()  # references /home/op/bags/old_run
    foreign = tmp_path / "ops" / "mistake_run"
    foreign.mkdir(parents=True)
    harvest = json.loads(paths.harvest_json_path().read_text())
    harvest["bags"] = [{"path": str(foreign), "source": "detected"}]
    fsio.atomic_write_json(paths.harvest_json_path(), harvest)

    rc, out, asked = _abort([True, True])
    assert rc == 0 and asked == 2
    assert "stays on disk" in out
    assert foreign.is_dir()
    assert not paths.harvest_json_path().exists()


def test_mission_abort_refuses_while_recording(fairy_dirs):
    _open_mission()
    fsio.atomic_write_json(paths.watchdog_state_path(),
                           {"state": "RECORDING", "pid": os.getpid()})
    rc, out, asked = _abort([])
    assert rc == 1 and asked == 0
    assert "still in progress" in out
    assert paths.mission_context_path().exists()


# --- mission_record ----------------------------------------------------------

def test_mission_record_requires_ros2(fairy_dirs):
    console = _console()
    with mock.patch.object(mission_record.shutil, "which",
                           return_value=None):
        assert mission_record.run(ARGS, console=console) == 1
    assert "can't find ROS 2" in console.file.getvalue()


def test_clock_is_synchronized_parsing():
    def result(val):
        return SimpleNamespace(returncode=0, stdout=val + "\n")
    with mock.patch.object(clock.subprocess, "run", return_value=result("yes")):
        assert clock.is_synchronized() is True
    with mock.patch.object(clock.subprocess, "run", return_value=result("no")):
        assert clock.is_synchronized() is False
    with mock.patch.object(clock.subprocess, "run",
                           side_effect=FileNotFoundError):
        assert clock.is_synchronized() is None


def test_clock_warning_points_to_repair():
    # the bad-clock warning routes the operator to the recovery path (#27)
    assert "ros2 fairy repair" in clock.WARNING


def test_mission_record_aborts_on_unsynced_clock(fairy_dirs):
    _spool(fairy_dirs)  # a mission context, so the briefing prompt is skipped
    console = _console()
    with mock.patch.object(mission_record.shutil, "which",
                           return_value="/usr/bin/ros2"), \
         mock.patch.object(mission_record.clock, "is_synchronized",
                           return_value=False), \
         mock.patch("rich.prompt.Confirm.ask",
                    return_value=False) as ask, \
         mock.patch.object(mission_record.subprocess, "Popen") as popen:
        assert mission_record.run(ARGS, console=console) == 0
    ask.assert_called_once()          # the clock prompt
    popen.assert_not_called()         # recording never started
    # An aborted preflight must not leave a stale env handoff behind (#29 #4).
    assert not paths.session_env_path().exists()


def test_mission_record_declined_low_disk_exits_0(fairy_dirs):
    """Declining a question is not a failure: exit 0, like every other
    "no" (the clock and briefing questions, setup's review)."""
    _spool(fairy_dirs)
    with mock.patch.object(mission_record.shutil, "which",
                           return_value="/usr/bin/ros2"), \
         mock.patch.object(mission_record.shutil, "disk_usage",
                           return_value=SimpleNamespace(free=1)), \
         mock.patch("rich.prompt.Confirm.ask", return_value=False) as ask, \
         mock.patch.object(mission_record.subprocess, "Popen") as popen:
        assert mission_record.run(ARGS, console=_console()) == 0
    assert "Disk space" in ask.call_args[0][0]
    popen.assert_not_called()


def test_build_record_command_default(fairy_dirs):
    cmd = mission_record.build_record_command("/out")
    assert cmd == ["ros2", "bag", "record", "--all", "--output", "/out"]


def test_build_record_command_from_identity(fairy_dirs, identity_yaml):
    text = identity_yaml.read_text() + \
        "recording:\n  topics: [/fix, /depth]\n  storage: mcap\n"
    identity_yaml.write_text(text)
    cmd = mission_record.build_record_command("/out")
    assert cmd == ["ros2", "bag", "record", "/fix", "/depth",
                   "--storage", "mcap", "--output", "/out"]


# --- mission_close -----------------------------------------------------------

def test_mission_close_nothing_recorded(fairy_dirs):
    console = _console()
    assert mission_close.run(ARGS, console=console) == 1
    assert "no mission in progress" in console.file.getvalue()
    _open_mission()  # a briefing, no recording
    console = _console()
    assert mission_close.run(ARGS, console=console) == 1
    assert "nothing recorded" in console.file.getvalue()


def test_mission_close_blocks_while_recording(fairy_dirs):
    _spool(fairy_dirs)
    fsio.atomic_write_json(paths.watchdog_state_path(), {
        "pid": os.getpid(), "state": "RECORDING"})
    console = _console()
    assert mission_close.run(ARGS, console=console) == 1
    assert "still in progress" in console.file.getvalue()


def test_wait_for_finalising_returns_immediately_when_idle(fairy_dirs):
    with mock.patch.object(mission_close.wd, "read_state",
                           return_value={"state": "IDLE"}), \
            mock.patch.object(mission_close.time, "sleep") as sleep_mock:
        mission_close._wait_for_finalising(_console())
    sleep_mock.assert_not_called()


def test_wait_for_finalising_polls_until_state_changes(fairy_dirs):
    live = {"state": "FINALISING", "pid": os.getpid()}
    states = iter([live, live, {"state": "IDLE"}])
    with mock.patch.object(mission_close.wd, "read_state",
                           side_effect=lambda: next(states)), \
            mock.patch.object(mission_close.time, "sleep") as sleep_mock:
        assert mission_close._wait_for_finalising(_console()) is True
    assert sleep_mock.call_count == 2


def test_wait_for_finalising_stops_when_the_watchdog_is_dead(fairy_dirs):
    """S4: a watchdog that died in FINALISING left that state behind."""
    dead = {"state": "FINALISING", "pid": 0x7FFFFFFF}
    console = _console()
    with mock.patch.object(mission_close.wd, "read_state", return_value=dead), \
            mock.patch.object(mission_close.time, "sleep") as sleep_mock:
        assert mission_close._wait_for_finalising(console) is True
    sleep_mock.assert_not_called()
    assert "stopped while finishing" in console.file.getvalue()


def test_close_stops_when_the_capture_never_finishes(fairy_dirs):
    """S4: past the wait, close says so instead of saving without context."""
    _spool(fairy_dirs)
    live = {"state": "FINALISING", "pid": os.getpid()}
    clock = iter(range(0, 10_000, 100))
    console = _console()
    with mock.patch.object(mission_close.wd, "read_state", return_value=live), \
            mock.patch.object(mission_close.time, "sleep"), \
            mock.patch.object(mission_close.time, "monotonic",
                              side_effect=lambda: next(clock)), \
            mock.patch.object(mission_close.review, "confirm_save") as save:
        assert mission_close.run(ARGS, console=console) == 1
    save.assert_not_called()
    assert "Try again in a minute" in console.file.getvalue()


def test_mission_close_waits_for_finalising_instead_of_racing_it(fairy_dirs):
    """Regression (2026-09-10): a watchdog still FINALISING (a short
    recording whose harvest pipeline outlasted it) is not "RECORDING", so
    the old code raced ahead and wrongly reported nothing was recorded."""
    _spool(fairy_dirs)
    fsio.atomic_write_json(paths.watchdog_state_path(), {
        "pid": os.getpid(), "state": "FINALISING"})
    console = _console()
    with mock.patch.object(mission_close, "_wait_for_finalising") as wait_mock, \
            mock.patch.object(mission_close.review, "confirm_save",
                              return_value="discard"):
        assert mission_close.run(ARGS, console=console) == 0
    wait_mock.assert_called_once()
    out = console.file.getvalue()
    assert "still in progress" not in out
    assert "nothing recorded" not in out


def test_mission_close_save_flow(fairy_dirs):
    _spool(fairy_dirs)
    console = _console()
    with mock.patch.object(mission_close.review, "confirm_save",
                           return_value="save"):
        assert mission_close.run(ARGS, console=console) == 0
    out = console.file.getvalue()
    assert "Mission saved" in out
    archives = [p for p in paths.archive_dir().iterdir()
                if p.is_dir() and p.name != ".staging"]
    assert len(archives) == 1
    assert (archives[0] / "ro-crate-metadata.json").is_file()
    assert not paths.mission_context_path().exists()


def test_mission_close_yes_keeps_notes_without_asking(fairy_dirs):
    # On a terminal, --yes still mustn't stop at the notes question.
    _spool(fairy_dirs)
    with mock.patch.object(mission_close.sys.stdin, "isatty",
                           return_value=True), \
            mock.patch.object(mission_close.briefing, "ask_notes") as ask:
        assert mission_close.run(SimpleNamespace(yes=True),
                                 console=_console()) == 0
    ask.assert_not_called()


def test_mission_close_discard_flow(fairy_dirs):
    _spool(fairy_dirs)
    console = _console()
    with mock.patch.object(mission_close.review, "confirm_save",
                           return_value="discard"):
        assert mission_close.run(ARGS, console=console) == 0
    assert "discarded" in console.file.getvalue()
    assert not any(paths.bags_dir().iterdir())
    assert not paths.harvest_json_path().exists()


def test_mission_close_discard_clears_session_env(fairy_dirs):
    _spool(fairy_dirs)
    from fairy.utils import ros_env
    ros_env.write_file(paths.session_env_path(), {"ROS_DOMAIN_ID": "7"})
    with mock.patch.object(mission_close.review, "confirm_save",
                           return_value="discard"):
        assert mission_close.run(ARGS, console=_console()) == 0
    # A stale session.env would otherwise be adopted by the next, unrelated
    # harvest, re-introducing the drift this guards against (#29).
    assert not paths.session_env_path().exists()


def test_mission_close_keep_flow(fairy_dirs):
    _spool(fairy_dirs)
    console = _console()
    with mock.patch.object(mission_close.review, "confirm_save",
                           return_value="keep"):
        assert mission_close.run(ARGS, console=console) == 0
    assert "still in the spool" in console.file.getvalue()
    assert any(paths.bags_dir().iterdir())


def test_mission_close_gap_fill_briefing(fairy_dirs):
    _spool(fairy_dirs)
    paths.mission_context_path().unlink()
    answers = {"operator_name": "Sam", "goal": "Salvage run",
               "location_name": "Pier 4"}
    console = _console()
    with mock.patch.object(mission_close.briefing, "ask_missing",
                           return_value=answers), \
         mock.patch.object(mission_close.review, "confirm_save",
                           return_value="save"):
        assert mission_close.run(ARGS, console=console) == 0
    archives = [p for p in paths.archive_dir().iterdir()
                if p.is_dir() and p.name != ".staging"]
    record = json.loads(
        (archives[0] / "mission_record.json").read_text())
    assert record["identity"]["operator_name"] == "Sam"
    assert record["intent"]["location_name"] == "Pier 4"


def test_mission_close_salvages_unfinalised_bag(fairy_dirs):
    # bags exist but the watchdog never wrote harvest.json
    _spool(fairy_dirs)
    paths.harvest_json_path().unlink()
    console = _console()
    with mock.patch.object(mission_close.review, "confirm_save",
                           return_value="save"):
        assert mission_close.run(ARGS, console=console) == 0
    archives = [p for p in paths.archive_dir().iterdir()
                if p.is_dir() and p.name != ".staging"]
    record = json.loads((archives[0] / "mission_record.json").read_text())
    assert len(record["bags"]) == 1
    assert record["bags"][0]["message_count"] > 0
    # honest about the missing context
    assert "hasn't been set up" in console.file.getvalue()


# --- mission_status / list ----------------------------------------------------

def test_mission_status_json(fairy_dirs, capsys):
    args = SimpleNamespace(json=True)
    assert mission_status.run(args, console=_console()) == 0
    data = json.loads(capsys.readouterr().out)
    assert "assistant" in data
    assert data["watchdog_state"] is None


def test_list_no_index(fairy_dirs):
    console = _console()
    assert list_missions.run(SimpleNamespace(), console=console) == 0
    assert "No missions have been saved" in console.file.getvalue()


def test_list_shows_missions(fairy_dirs):
    harvest, context = _spool(fairy_dirs)
    record = builder.build(harvest, context)
    from fairy.archive import assembler
    assembler.assemble(record, harvest)

    # Wide enough that the added Mission ID column (fixed-width, no_wrap)
    # doesn't force the free-text columns to wrap across lines — a real
    # terminal narrow enough to do that would wrap them regardless of this
    # column, same as it always could with a long goal/location/operator.
    console = Console(file=io.StringIO(), width=160, force_terminal=False)
    args = SimpleNamespace(operator=None, location=None, since=None,
                           until=None, limit=20, path=False)
    assert list_missions.run(args, console=console) == 0
    out = console.file.getvalue()
    assert "Jane Doe" in out
    assert "Survey eelgrass beds" in out
    assert "10 minutes" in out
    assert record.identity.mission_id in out

    console = _console()
    args.operator = "nobody"
    assert list_missions.run(args, console=console) == 0
    assert "No missions found" in console.file.getvalue()

    console = _console()
    args.operator, args.search = None, "EELGRASS survey"
    assert list_missions.run(args, console=console) == 0
    assert record.identity.mission_id in console.file.getvalue()
    console = _console()
    args.search = "kelp"
    assert list_missions.run(args, console=console) == 0
    assert "No missions found" in console.file.getvalue()


def test_list_flags_incomplete_saves(fairy_dirs):
    harvest, context = _spool(fairy_dirs)
    from fairy.archive import assembler
    assembler.assemble(builder.build(harvest, context), harvest)
    (paths.archive_dir() / "2026-09-29_17-04-31_cut-off").mkdir()
    console = Console(file=io.StringIO(), width=160, force_terminal=False)
    args = SimpleNamespace(operator=None, location=None, since=None,
                           until=None, limit=20, path=False)
    assert list_missions.run(args, console=console) == 0
    assert "1 incomplete mission save not shown" in console.file.getvalue()


def test_list_divides_different_days_with_a_rule(fairy_dirs):
    import time
    # Day grouping is inherently local-time-dependent (that's the point —
    # "same day" means the operator's day); pin TZ so the test is
    # deterministic regardless of the host's own timezone.
    old_tz = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    try:
        _make_archive(fairy_dirs, created_at="2026-06-10T09:00:00+00:00")
        _make_archive(fairy_dirs, created_at="2026-06-10T14:00:00+00:00")
        _make_archive(fairy_dirs, created_at="2026-06-11T09:00:00+00:00")

        console = Console(file=io.StringIO(), width=160, force_terminal=False)
        args = SimpleNamespace(operator=None, location=None, since=None,
                               until=None, limit=20, path=False)
        assert list_missions.run(args, console=console) == 0
        out = console.file.getvalue()
        # oldest first: the two 06-10 rows with no rule between them (same
        # day), a rule (different day), then the 06-11 row
        assert out.count("├") == 1
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()


def test_list_prints_latest_last_and_all_lifts_limit(fairy_dirs):
    from fairy.archive import index
    for day in range(3):
        _make_archive(fairy_dirs, created_at=f"2026-06-1{day}T09:00:00+00:00")
    oldest, middle, newest = [r["mission_id"] for r in index.query()[0]][::-1]

    def render(**overrides):
        console = Console(file=io.StringIO(), width=160, force_terminal=False)
        args = SimpleNamespace(operator=None, location=None, since=None,
                               until=None, limit=20, path=False)
        vars(args).update(overrides)
        assert list_missions.run(args, console=console) == 0
        return console.file.getvalue()

    out = render()
    assert out.index(oldest) < out.index(middle) < out.index(newest)

    out = render(limit=2)  # keeps the latest two, still oldest first
    assert oldest not in out
    assert out.index(middle) < out.index(newest)
    assert "latest 2 of 3" in out and "--all" in out

    out = render(limit=2, all=True)
    assert all(m in out for m in (oldest, middle, newest))
    assert "Showing" not in out


def test_list_json(fairy_dirs, capsys):
    from fairy.archive import assembler
    harvest, context = _spool(fairy_dirs)
    assembler.assemble(builder.build(harvest, context), harvest)

    args = SimpleNamespace(operator=None, location=None, since=None,
                           until=None, limit=20, path=False, json=True)
    assert list_missions.run(args, console=_console()) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total"] == 1
    assert data["shown"] == 1
    assert data["missions"][0]["operator"] == "Jane Doe"
    assert data["missions"][0]["goal"] == "Survey eelgrass beds"


def _two_missions_one_exported(fairy_dirs):
    """Two indexed missions; the first has an export record."""
    from fairy.archive import index
    a = _indexed_mission(fairy_dirs, "a")
    b = _indexed_mission(fairy_dirs, "b")
    index.mark_exported(a, Path("/media/usb/a.tar.zst"), "tar.zst", "f00d")
    return a, b


def _indexed_mission(fairy_dirs, suffix: str) -> str:
    from fairy.archive import index
    if not paths.mission_context_path().exists():
        _spool(fairy_dirs)
    harvest, context = builder.load_spool()
    record = builder.build(harvest, context)
    record.identity.mission_id += suffix
    index.insert(record, paths.archive_dir() / suffix)
    return record.identity.mission_id


def test_list_exported_filters_and_marks(fairy_dirs, capsys):
    a, b = _two_missions_one_exported(fairy_dirs)
    args = SimpleNamespace(limit=20, json=True)

    def listed(**filters) -> dict:
        assert list_missions.run(SimpleNamespace(**vars(args), **filters),
                                 console=_console()) == 0
        data = json.loads(capsys.readouterr().out)
        return {m["mission_id"]: m["export"] for m in data["missions"]}

    every = listed()
    assert every[b] is None
    assert every[a]["bundle_path"] == "/media/usb/a.tar.zst"
    assert every[a]["format"] == "tar.zst" and every[a]["sha256"] == "f00d"
    assert every[a]["exported_at"]
    assert list(listed(exported=True)) == [a]
    assert list(listed(exported=False)) == [b]

    console = _console()
    assert list_missions.run(SimpleNamespace(limit=20), console=console) == 0
    lines = console.file.getvalue().splitlines()
    assert "Exp" in lines[1]
    row_of = {m: next(line for line in lines if m in line) for m in (a, b)}
    assert "✓" in row_of[a] and "✓" not in row_of[b]


def _three_dated_missions(fairy_dirs) -> list[str]:
    """Three missions on 10, 11 and 12 June, oldest first."""
    ids = []
    for day in (10, 11, 12):
        crate = _make_archive(fairy_dirs,
                              created_at=f"2026-06-{day}T09:00:00+00:00")
        ids.append(json.loads((crate / "mission_record.json").read_text())
                   ["identity"]["mission_id"])
    return ids


def test_list_reverse_picks_the_oldest(fairy_dirs, capsys):
    old, mid, new = _three_dated_missions(fairy_dirs)

    def listed(**kw):
        args = SimpleNamespace(json=True, limit=2, **kw)
        assert list_missions.run(args) == 0
        return [m["mission_id"]
                for m in json.loads(capsys.readouterr().out)["missions"]]
    assert listed() == [new, mid]
    assert listed(reverse=True) == [old, mid]
    assert listed(reverse=True, all=True) == [old, mid, new]


def test_list_reverse_prints_the_oldest_last(fairy_dirs):
    old, mid, new = _three_dated_missions(fairy_dirs)

    def printed(**kw) -> str:
        console = Console(file=io.StringIO(), width=200, force_terminal=False)
        assert list_missions.run(SimpleNamespace(**kw), console=console) == 0
        return console.file.getvalue()
    out = printed(all=True)
    assert out.index(old) < out.index(mid) < out.index(new)
    out = printed(all=True, reverse=True)
    assert out.index(new) < out.index(mid) < out.index(old)
    out = printed(limit=2, reverse=True)
    assert new not in out and out.index(mid) < out.index(old)
    assert "Showing the oldest 2 of 3 missions" in out


def test_list_exported_flags_parse(fairy_dirs):
    import argparse
    parser = argparse.ArgumentParser()
    list_missions.ListVerb().add_arguments(parser, "fairy")
    assert parser.parse_args([]).exported is None
    assert parser.parse_args(["--exported"]).exported is True
    assert parser.parse_args(["--not-exported"]).exported is False
    with pytest.raises(SystemExit):
        parser.parse_args(["--exported", "--not-exported"])


def test_list_forgotten_export_is_unmarked(fairy_dirs):
    from fairy.archive import index
    a, _b = _two_missions_one_exported(fairy_dirs)
    index.forget_export(a)
    assert index.query(exported=True) == ([], 0)


def test_list_reads_an_index_older_than_exports(fairy_dirs, monkeypatch):
    """A read-only account may meet an index no writer has upgraded: no
    exports table means nothing was exported, not an empty list."""
    import sqlite3

    from fairy.archive import index
    a, b = _two_missions_one_exported(fairy_dirs)
    con = sqlite3.connect(paths.index_db_path())
    con.execute("DROP TABLE exports")
    con.commit()
    con.close()

    def no_write():
        raise sqlite3.OperationalError("attempt to write a readonly database")
    monkeypatch.setattr(index, "_connect", no_write)
    rows, total = index.query()
    assert total == 2 and all(r["export"] is None for r in rows)
    assert index.query(exported=False)[1] == 2
    assert index.query(exported=True) == ([], 0)


def test_list_json_no_index(fairy_dirs, capsys):
    args = SimpleNamespace(json=True)
    assert list_missions.run(args, console=_console()) == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {"missions": [], "total": 0, "shown": 0}


def test_diff_json(fairy_dirs, capsys):
    from fairy.archive import assembler
    h1, c1 = _spool(fairy_dirs)
    assembler.assemble(builder.build(h1, c1), h1)
    h2, c2 = _spool(fairy_dirs)
    c2["intent"]["goal"] = "A different goal entirely"
    assembler.assemble(builder.build(h2, c2), h2)

    args = SimpleNamespace(mission_a="2", mission_b="1", json=True)
    assert mission_diff.run(args, console=_console()) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["mission_a"]["goal"] == "Survey eelgrass beds"   # older
    assert data["mission_b"]["goal"] == "A different goal entirely"  # newer
    goal_changes = data["changes"].get("mission_context", [])
    assert any(c["label"] == "Goal" for c in goal_changes)


# --- setup ---------------------------------------------------------------------

def test_run_as_normal_user_needs_no_root_until_apply(fairy_dirs):
    """The default flow: the wizard runs unprivileged; only the commit step
    (`_apply`, run via sudo) touches anything that needs root."""
    console = _console()
    config = {"robot": {"name": "X"}}
    with mock.patch.object(setup_cmd.os, "geteuid", return_value=1000), \
            mock.patch.object(setup_cmd, "_check_ros_visible",
                              return_value=True), \
            mock.patch.object(setup_cmd, "_choose_service_python",
                              return_value="/usr/bin/python3"), \
            mock.patch.object(setup_cmd.shutil, "which",
                              return_value="/usr/bin/docker"), \
            mock.patch.object(setup_cmd, "_collect",
                              return_value=(config, ["ben"],
                                            Path("/data/fairy"))), \
            mock.patch.object(setup_cmd.ros_env, "capture",
                              return_value={"ROS_DISTRO": "jazzy"}), \
            mock.patch.object(setup_cmd, "_apply_via_sudo",
                              return_value=0) as apply_sudo, \
            mock.patch.object(setup_cmd, "_apply") as apply_direct:
        assert setup_cmd.run(ARGS, console=console) == 0
    apply_direct.assert_not_called()
    apply_sudo.assert_called_once()
    payload = apply_sudo.call_args[0][1]
    assert payload == {"config": config, "env": {"ROS_DISTRO": "jazzy"},
                       "python": "/usr/bin/python3", "operators": ["ben"],
                       "var_dir": "/data/fairy"}
    assert "password" in console.file.getvalue().lower()


def test_run_as_root_applies_directly_no_sudo_reexec(fairy_dirs):
    console = _console()
    config = {"robot": {"name": "X"}}
    with mock.patch.object(setup_cmd.os, "geteuid", return_value=0), \
            mock.patch.object(setup_cmd, "_ensure_ros_environment",
                              return_value=True), \
            mock.patch.object(setup_cmd, "_check_ros_visible",
                              return_value=True), \
            mock.patch.object(setup_cmd, "_choose_service_python",
                              return_value="/usr/bin/python3"), \
            mock.patch.object(setup_cmd.shutil, "which",
                              return_value="/usr/bin/docker"), \
            mock.patch.object(setup_cmd, "_collect",
                              return_value=(config, [], Path("/x"))), \
            mock.patch.object(setup_cmd.ros_env, "capture",
                              return_value={"ROS_DISTRO": "jazzy"}), \
            mock.patch.object(setup_cmd, "_apply",
                              return_value=True) as apply_direct, \
            mock.patch.object(setup_cmd, "_apply_via_sudo") as apply_sudo:
        assert setup_cmd.run(ARGS, console=console) == 0
    apply_direct.assert_called_once()
    apply_sudo.assert_not_called()


def test_run_declined_review_writes_nothing(fairy_dirs):
    console = _console()
    with mock.patch.object(setup_cmd.os, "geteuid", return_value=1000), \
            mock.patch.object(setup_cmd, "_check_ros_visible",
                              return_value=True), \
            mock.patch.object(setup_cmd, "_choose_service_python",
                              return_value="/usr/bin/python3"), \
            mock.patch.object(setup_cmd.shutil, "which",
                              return_value="/usr/bin/docker"), \
            mock.patch.object(setup_cmd, "_collect", return_value=None), \
            mock.patch.object(setup_cmd, "_apply_via_sudo") as apply_sudo:
        assert setup_cmd.run(ARGS, console=console) == 0
    apply_sudo.assert_not_called()


def test_run_apply_from_stdin_requires_root(fairy_dirs):
    console = _console()
    args = SimpleNamespace(apply_from_stdin=True, debug=False)
    with mock.patch.object(setup_cmd.os, "geteuid", return_value=1000):
        assert setup_cmd.run(args, console=console) == 1
    assert "internal" in console.file.getvalue().lower()


def test_run_apply_from_stdin_applies_the_staged_payload(fairy_dirs, monkeypatch):
    console = _console()
    args = SimpleNamespace(apply_from_stdin=True, debug=False)
    payload = {"config": {"robot": {"name": "X"}},
               "env": {"ROS_DISTRO": "jazzy"}}
    monkeypatch.setattr(setup_cmd.sys, "stdin", io.StringIO(json.dumps(payload)))
    with mock.patch.object(setup_cmd.os, "geteuid", return_value=0), \
            mock.patch.object(setup_cmd, "_apply",
                              return_value=True) as apply_mock:
        assert setup_cmd.run(args, console=console) == 0
    apply_mock.assert_called_once_with(console, payload)


def test_apply_via_sudo_pipes_payload_over_stdin(fairy_dirs):
    console = _console()
    payload = {"config": {"a": 1}, "env": {"b": 2}}
    with mock.patch.object(setup_cmd.shutil, "which",
                           return_value="/usr/bin/sudo"), \
            mock.patch.object(setup_cmd.subprocess, "run") as run_mock:
        run_mock.return_value = SimpleNamespace(returncode=0)
        assert setup_cmd._apply_via_sudo(console, payload) == 0
    cmd, kwargs = run_mock.call_args[0][0], run_mock.call_args[1]
    assert cmd[0] == "/usr/bin/sudo"
    assert "--apply-from-stdin" in cmd
    assert json.loads(kwargs["input"]) == payload


def test_apply_via_sudo_preserves_dir_overrides_and_pythonpath(fairy_dirs):
    """sudo's env_reset must not silently drop a relocated install's
    ROS_FAIRY_CONFIG_DIR/VAR_DIR, nor break `import fairy` for a
    colcon-workspace install that relies on PYTHONPATH."""
    console = _console()
    with mock.patch.object(setup_cmd.shutil, "which",
                           return_value="/usr/bin/sudo"), \
            mock.patch.object(setup_cmd.subprocess, "run") as run_mock:
        run_mock.return_value = SimpleNamespace(returncode=0)
        setup_cmd._apply_via_sudo(console, {"config": {}, "env": {}})
    cmd, kwargs = run_mock.call_args[0][0], run_mock.call_args[1]
    preserve = next(a for a in cmd if a.startswith("--preserve-env="))
    assert "ROS_FAIRY_CONFIG_DIR" in preserve
    assert "ROS_FAIRY_VAR_DIR" in preserve
    assert "PYTHONPATH" in preserve
    # The PYTHONPATH handed to sudo's own process (for --preserve-env to
    # forward) must point at the directory containing the fairy package,
    # not whatever the unprivileged shell's PYTHONPATH happened to be.
    assert kwargs["env"]["PYTHONPATH"] == \
        str(Path(setup_cmd.__file__).resolve().parents[2])


def test_apply_via_sudo_missing_sudo_binary(fairy_dirs):
    console = _console()
    with mock.patch.object(setup_cmd.shutil, "which", return_value=None):
        assert setup_cmd._apply_via_sudo(console, {}) == 1
    assert "sudo" in console.file.getvalue().lower()


def test_apply_writes_identity_dirs_and_service_with_given_env(fairy_dirs):
    console = _console()
    payload = {"config": {"robot": {"name": "X"}},
               "env": {"ROS_DISTRO": "jazzy"}}
    with mock.patch.object(setup_cmd, "write_identity") as wi, \
            mock.patch.object(setup_cmd, "create_dirs") as cd, \
            mock.patch.object(setup_cmd, "install_service",
                              return_value=True) as inst, \
            mock.patch.dict(setup_cmd.os.environ, {}, clear=True):
        assert setup_cmd._apply(console, payload) is True
    wi.assert_called_once_with(payload["config"])
    cd.assert_called_once()
    inst.assert_called_once_with(console, payload["env"], "/usr/bin/python3")


def test_apply_reports_group_add_failure_instead_of_false_success(fairy_dirs):
    """A failed `usermod` must not be reported to the operator as success —
    they'd otherwise find out the hard way when mission_start denies them."""
    console = _console()
    payload = {"config": {"robot": {"name": "X"}}, "env": {},
               "operators": ["ben"]}
    with mock.patch.object(setup_cmd, "write_identity"), \
            mock.patch.object(setup_cmd, "create_dirs"), \
            mock.patch.object(setup_cmd, "install_service", return_value=True), \
            mock.patch.object(setup_cmd.operators, "add",
                              return_value={"jane": "failed",
                                            "ben": "added"}) as add, \
            mock.patch.dict(setup_cmd.os.environ, {"SUDO_USER": "jane"}):
        assert setup_cmd._apply(console, payload) is True
    add.assert_called_once_with(["jane", "ben"])
    out = console.file.getvalue()
    assert "Couldn't add jane" in out
    assert "ros2 fairy add_operator jane" in out
    assert "Added to the 'ros-fairy' group: ben." in out
    assert "next login" in out


def test_add_operators_with_nobody_to_add_says_how(fairy_dirs):
    console = _console()
    with mock.patch.dict(setup_cmd.os.environ, {}, clear=True), \
            mock.patch.object(setup_cmd.operators, "add") as add:
        setup_cmd.add_operators(console, [])
    add.assert_not_called()
    assert "ros2 fairy add_operator <user>" in \
        " ".join(console.file.getvalue().split())


def test_add_operators_skips_root_as_sudo_user(fairy_dirs):
    console = _console()
    with mock.patch.dict(setup_cmd.os.environ, {"SUDO_USER": "root"}), \
            mock.patch.object(setup_cmd.operators, "add",
                              return_value={"ben": "already"}) as add:
        setup_cmd.add_operators(console, ["ben"])
    add.assert_called_once_with(["ben"])
    assert "Already in the 'ros-fairy' group: ben." in console.file.getvalue()
    assert "next login" not in console.file.getvalue()


def test_ask_operators_validates_and_skips_known(fairy_dirs):
    console = _console()
    answers = iter(["ben nobody", "ben, cleo ana cleo"])
    with mock.patch.object(setup_cmd.operators, "invoking_user",
                           return_value="ana"), \
            mock.patch.object(setup_cmd.operators, "members",
                              return_value=["ana", "cleo"]), \
            mock.patch.object(setup_cmd.operators, "account_exists",
                              side_effect=lambda n: n != "nobody"), \
            mock.patch.object(setup_cmd.Prompt, "ask",
                              side_effect=lambda *a, **k: next(answers)):
        assert setup_cmd.ask_operators(console) == ["ben"]
    out = console.file.getvalue()
    assert "Already in the 'ros-fairy' group: cleo" in out
    assert "no account named nobody" in out


def test_run_rejects_unknown_operator_before_the_wizard(fairy_dirs):
    console = _console()
    args = SimpleNamespace(debug=False, operator=["nobody"])
    with mock.patch.object(setup_cmd.os, "geteuid", return_value=1000), \
            mock.patch.object(setup_cmd, "_check_ros_visible",
                              return_value=True), \
            mock.patch.object(setup_cmd, "_choose_service_python",
                              return_value="/usr/bin/python3"), \
            mock.patch.object(setup_cmd.operators, "account_exists",
                              return_value=False), \
            mock.patch.object(setup_cmd, "_collect") as collect:
        assert setup_cmd.run(args, console=console) == 1
    collect.assert_not_called()
    assert "no account named nobody" in console.file.getvalue()


def test_install_service_stops_polling_on_failed_unit(fairy_dirs):
    """A unit that crashes on start must be reported immediately, not after
    burning the full 10s timeout polling a service that's already dead."""
    console = _console()
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["systemctl", "is-active"]:
            return SimpleNamespace(returncode=3, stdout="failed\n")
        return SimpleNamespace(returncode=0, stdout="")

    with mock.patch.object(setup_cmd, "write_watchdog_env"), \
            mock.patch.object(setup_cmd, "UNIT_DIR", fairy_dirs["cfg"]), \
            mock.patch.object(setup_cmd.subprocess, "run",
                              side_effect=fake_run):
        assert setup_cmd.install_service(console, {}) is False
    is_active_calls = [c for c in calls if c[:2] == ["systemctl", "is-active"]]
    assert len(is_active_calls) == 1


def test_install_service_writes_the_chosen_interpreter(fairy_dirs):
    """The unit runs the interpreter setup chose, not always /usr/bin/python3."""
    def fake_run(cmd, **kwargs):
        return SimpleNamespace(returncode=0, stdout="failed\n")

    with mock.patch.object(setup_cmd, "write_watchdog_env"), \
            mock.patch.object(setup_cmd, "UNIT_DIR", fairy_dirs["cfg"]), \
            mock.patch.object(setup_cmd, "interpreter_root_safe",
                              return_value=True), \
            mock.patch.object(setup_cmd.subprocess, "run",
                              side_effect=fake_run):
        setup_cmd.install_service(_console(), {}, "/opt/py/bin/python3")
    unit = (fairy_dirs["cfg"] / setup_cmd.SERVICE_NAME).read_text()
    assert "ExecStart=/opt/py/bin/python3 -m fairy.watchdog.watchdog" \
        in unit
    assert "ExecStart=/usr/bin/python3" not in unit


def test_install_service_refuses_a_user_writable_interpreter(fairy_dirs):
    console = _console()
    with mock.patch.object(setup_cmd, "write_watchdog_env") as wenv, \
            mock.patch.object(setup_cmd, "UNIT_DIR", fairy_dirs["cfg"]):
        assert setup_cmd.install_service(
            console, {}, str(fairy_dirs["cfg"] / "python3")) is False
    wenv.assert_not_called()
    assert not (fairy_dirs["cfg"] / setup_cmd.SERVICE_NAME).exists()


def test_service_import_location_sees_only_what_the_service_sees(fairy_dirs):
    """A home-directory copy on PYTHONPATH (colcon workspace) is dropped, as
    the service drops it, so the check fails instead of the service."""
    user_dir = fairy_dirs["cfg"] / "ws"
    (user_dir / "fairy").mkdir(parents=True)
    (user_dir / "fairy" / "__init__.py").write_text("")
    env = {"PYTHONPATH": str(user_dir), "PATH": "/usr/bin:/bin"}
    # None, or a system-wide install when this machine has one.
    found = setup_cmd.service_import_location("/usr/bin/python3", env)
    assert found is None or not found.startswith(str(user_dir))


def test_service_import_location_reports_where_it_imports_from(fairy_dirs):
    def fake_run(cmd, **kwargs):
        assert kwargs["cwd"] == "/"
        assert kwargs["env"]["PYTHONNOUSERSITE"] == "1"
        return SimpleNamespace(returncode=0, stdout="/usr/lib/x/fairy\n")

    with mock.patch.object(setup_cmd.subprocess, "run", side_effect=fake_run):
        assert setup_cmd.service_import_location("/usr/bin/python3", {}) == \
            "/usr/lib/x/fairy"


def test_choose_service_python_refuses_when_nothing_can_import(fairy_dirs):
    console = _console()
    with mock.patch.object(setup_cmd, "service_import_location",
                           return_value=None):
        assert setup_cmd._choose_service_python(console, {}) is None
    assert "./install.sh" in console.file.getvalue()


def test_choose_service_python_skips_a_user_writable_interpreter(fairy_dirs):
    tried = []

    def fake_location(python, env):
        tried.append(python)
        return str(Path(setup_cmd.__file__).resolve().parents[1])

    with mock.patch.object(setup_cmd.sys, "executable",
                           "/home/u/venv/bin/python"), \
            mock.patch.object(setup_cmd, "interpreter_root_safe",
                              return_value=False), \
            mock.patch.object(setup_cmd, "service_import_location",
                              side_effect=fake_location):
        assert setup_cmd._choose_service_python(_console(), {}) == \
            setup_cmd.SYSTEM_PYTHON
    assert tried == [setup_cmd.SYSTEM_PYTHON]


def test_run_stops_before_the_wizard_when_service_cant_load(fairy_dirs):
    console = _console()
    with mock.patch.object(setup_cmd.os, "geteuid", return_value=1000), \
            mock.patch.object(setup_cmd, "_check_ros_visible",
                              return_value=True), \
            mock.patch.object(setup_cmd, "_choose_service_python",
                              return_value=None), \
            mock.patch.object(setup_cmd, "_collect") as collect:
        assert setup_cmd.run(ARGS, console=console) == 1
    collect.assert_not_called()


def test_collect_returns_none_when_review_declined(fairy_dirs, monkeypatch):
    monkeypatch.delenv("ROS_FAIRY_VAR_DIR")  # else it can't be asked
    console = _console()
    config = {"robot": {"name": "X", "platform": "P", "serial_number": "S"},
              "owner": {"organization": "O", "contact_email": "a@b.c"}}
    with mock.patch.object(setup_cmd, "ask_robot", return_value=config), \
            mock.patch.object(setup_cmd, "ask_sensors",
                              return_value=([], [])), \
            mock.patch.object(setup_cmd, "ask_operators", return_value=[]), \
            mock.patch.object(setup_cmd, "ask_var_dir",
                              return_value=Path("/x")), \
            mock.patch.object(setup_cmd, "review", return_value=False):
        assert setup_cmd._collect(console) is None
    assert "Nothing was written" in console.file.getvalue()


def test_collect_returns_config_when_review_confirmed(fairy_dirs):
    console = _console()
    config = {"robot": {"name": "X", "platform": "P", "serial_number": "S"},
              "owner": {"organization": "O", "contact_email": "a@b.c"}}
    with mock.patch.object(setup_cmd, "ask_robot", return_value=config), \
            mock.patch.object(setup_cmd, "ask_sensors",
                              return_value=([], [])), \
            mock.patch.object(setup_cmd, "review", return_value=True):
        assert setup_cmd._collect(console, ["ben"], Path("/x")) == \
            (config, ["ben"], Path("/x"))


# --- setup: self-sourcing ROS (`ros-fairy-setup`, no pre-sourced shell) --------

def test_ensure_ros_environment_already_sourced_is_a_noop(fairy_dirs):
    with mock.patch.object(setup_cmd.shutil, "which", return_value="/bin/ros2"), \
            mock.patch.dict(setup_cmd.os.environ, {"ROS_DISTRO": "jazzy"}), \
            mock.patch.object(setup_cmd.ros_env, "source_setup_bash") as src:
        assert setup_cmd._ensure_ros_environment(_console(), None) is True
    src.assert_not_called()


def test_ensure_ros_environment_autodetects_single_install(fairy_dirs, tmp_path):
    setup_bash = tmp_path / "jazzy" / "setup.bash"
    setup_bash.parent.mkdir()
    setup_bash.write_text("")
    with mock.patch.object(setup_cmd.shutil, "which",
                           side_effect=[None, "/opt/ros/jazzy/bin/ros2"]), \
            mock.patch.dict(setup_cmd.os.environ, {}, clear=True), \
            mock.patch.object(setup_cmd.ros_env, "find_setup_bash",
                              return_value=[setup_bash]), \
            mock.patch.object(setup_cmd.ros_env, "source_setup_bash",
                              return_value={"ROS_DISTRO": "jazzy"}) as src:
        assert setup_cmd._ensure_ros_environment(_console(), None) is True
        # inside the patch: outside it, it would read this shell's ROS
        assert setup_cmd.os.environ.get("ROS_DISTRO") == "jazzy"
    src.assert_called_once_with(setup_bash)


def test_ensure_ros_environment_explicit_path_overrides_autodetect(
        fairy_dirs, tmp_path):
    explicit = tmp_path / "custom" / "setup.bash"
    explicit.parent.mkdir()
    explicit.write_text("")
    console = _console()
    with mock.patch.object(setup_cmd.shutil, "which",
                           side_effect=[None, "/opt/ros/jazzy/bin/ros2"]), \
            mock.patch.dict(setup_cmd.os.environ, {}, clear=True), \
            mock.patch.object(setup_cmd.ros_env, "find_setup_bash") as find, \
            mock.patch.object(setup_cmd.ros_env, "source_setup_bash",
                              return_value={}) as src:
        assert setup_cmd._ensure_ros_environment(console, str(explicit)) is True
    find.assert_not_called()
    src.assert_called_once_with(explicit)


def test_ensure_ros_environment_explicit_path_missing(fairy_dirs, tmp_path):
    console = _console()
    with mock.patch.object(setup_cmd.shutil, "which", return_value=None):
        ok = setup_cmd._ensure_ros_environment(
            console, str(tmp_path / "nope.bash"))
    assert ok is False
    assert "doesn't exist" in console.file.getvalue()


def test_ensure_ros_environment_ambiguous_installs(fairy_dirs, tmp_path):
    a, b = tmp_path / "a" / "setup.bash", tmp_path / "b" / "setup.bash"
    console = _console()
    with mock.patch.object(setup_cmd.shutil, "which", return_value=None), \
            mock.patch.dict(setup_cmd.os.environ, {}, clear=True), \
            mock.patch.object(setup_cmd.ros_env, "find_setup_bash",
                              return_value=[a, b]):
        ok = setup_cmd._ensure_ros_environment(console, None)
    assert ok is False
    assert "Multiple ROS 2 installs" in console.file.getvalue()
    assert "--ros-setup" in console.file.getvalue()


def test_ensure_ros_environment_no_install_found(fairy_dirs):
    console = _console()
    with mock.patch.object(setup_cmd.shutil, "which", return_value=None), \
            mock.patch.dict(setup_cmd.os.environ, {}, clear=True), \
            mock.patch.object(setup_cmd.ros_env, "find_setup_bash",
                              return_value=[]):
        ok = setup_cmd._ensure_ros_environment(console, None)
    assert ok is False
    assert "--ros-setup" in console.file.getvalue()


def test_ensure_ros_environment_source_failure_is_reported(fairy_dirs, tmp_path):
    setup_bash = tmp_path / "jazzy" / "setup.bash"
    setup_bash.parent.mkdir()
    setup_bash.write_text("")
    console = _console()
    with mock.patch.object(setup_cmd.shutil, "which", return_value=None), \
            mock.patch.dict(setup_cmd.os.environ, {}, clear=True), \
            mock.patch.object(setup_cmd.ros_env, "find_setup_bash",
                              return_value=[setup_bash]), \
            mock.patch.object(setup_cmd.ros_env, "source_setup_bash",
                              side_effect=RuntimeError("boom")):
        ok = setup_cmd._ensure_ros_environment(console, None)
    assert ok is False
    assert "boom" in console.file.getvalue()


def test_ensure_ros_environment_sourced_but_still_no_ros2(fairy_dirs, tmp_path):
    """Sourcing succeeded but ros2 still isn't found — a non-ROS script."""
    setup_bash = tmp_path / "jazzy" / "setup.bash"
    setup_bash.parent.mkdir()
    setup_bash.write_text("")
    console = _console()
    with mock.patch.object(setup_cmd.shutil, "which", return_value=None), \
            mock.patch.dict(setup_cmd.os.environ, {}, clear=True), \
            mock.patch.object(setup_cmd.ros_env, "find_setup_bash",
                              return_value=[setup_bash]), \
            mock.patch.object(setup_cmd.ros_env, "source_setup_bash",
                              return_value={"FOO": "bar"}):
        ok = setup_cmd._ensure_ros_environment(console, None)
    assert ok is False
    assert "still can't find ros2" in console.file.getvalue()


def test_setup_ask_robot_validates_email(fairy_dirs):
    answers = iter(["Heron-02", "Clearpath Heron", "H02", "Lab",
                    "not-an-email", "fleet@example.org"])
    with mock.patch.object(setup_cmd.Prompt, "ask",
                           side_effect=lambda *a, **k: next(answers)):
        config = setup_cmd.ask_robot(_console(), {})
    assert config["owner"]["contact_email"] == "fleet@example.org"


def test_setup_ask_sensors_keeps_existing_on_rerun(fairy_dirs):
    # Re-running setup and declining the add-loop must not wipe the sensors
    # already configured (idempotency: current values are the defaults).
    current = {
        "sensors": [{"sensor_id": "gps0", "type": "gps",
                     "make_model": "u-blox ZED-F9P", "topic": "/fix",
                     "calibration": "gps0_cal"}],
        "calibrations": [{"name": "gps0_cal", "source_path": "/tmp/c.yaml"}],
    }
    # Confirm.ask: "Keep the 1 sensor(s)...?" → True, "Add a sensor?" → False
    confirms = iter([True, False])
    with mock.patch.object(setup_cmd.Confirm, "ask",
                           side_effect=lambda *a, **k: next(confirms)), \
         mock.patch.object(setup_cmd, "_live_topics", return_value=[]):
        sensors, calibrations = setup_cmd.ask_sensors(_console(), current)
    assert sensors == current["sensors"]
    assert calibrations == current["calibrations"]


def test_setup_ask_sensors_can_drop_existing(fairy_dirs):
    current = {"sensors": [{"sensor_id": "gps0", "type": "gps",
                            "make_model": "x", "topic": "/fix"}]}
    # Keep? → False, Add? → False
    confirms = iter([False, False])
    with mock.patch.object(setup_cmd.Confirm, "ask",
                           side_effect=lambda *a, **k: next(confirms)), \
         mock.patch.object(setup_cmd, "_live_topics", return_value=[]):
        sensors, calibrations = setup_cmd.ask_sensors(_console(), current)
    assert sensors == [] and calibrations == []


# --- repair ------------------------------------------------------------------

_MCAP = importlib.util.find_spec("mcap") is not None


@pytest.mark.skipif(not _MCAP, reason="mcap package not installed")
def test_repair_command_on_single_bad_bag(tmp_path):
    from tests.conftest import make_mcap_bag
    bad = make_mcap_bag(tmp_path / "rosbag2_bad",
                        {"/data": [float(i) for i in range(1, 31)]
                         + [1_750_000_000.0 + i * 0.5 for i in range(11)]})
    out = tmp_path / "out"
    args = SimpleNamespace(mission=str(bad), output=str(out), all=False,
                           duration=10.0, force=False, json=False)
    assert repair.run(args, console=_console()) == 0
    fixed = out / bad.name
    assert (fixed / "metadata.yaml").is_file() and list(fixed.glob("*.mcap"))


@pytest.mark.skipif(not _MCAP, reason="mcap package not installed")
def test_repair_command_skips_healthy_bag(tmp_path):
    from tests.conftest import make_mcap_bag
    good = make_mcap_bag(tmp_path / "rosbag2_ok",
                         {"/data": [1_750_000_000.0 + i * 0.1 for i in range(50)]})
    out = tmp_path / "out"
    console = _console()
    args = SimpleNamespace(mission=str(good), output=str(out), all=False,
                           duration=None, force=False, json=False)
    assert repair.run(args, console=console) == 0
    assert "nothing to repair" in console.file.getvalue()
    assert not out.exists()


def test_repair_command_unknown_target(fairy_dirs):
    args = SimpleNamespace(mission="nope", output=None, all=False,
                           duration=None, force=False, json=False)
    assert repair.run(args, console=_console()) == 1


# --- data quality / degradation gate -----------------------------------------

def test_quality_ok_for_healthy_mission(fairy_dirs):
    from fairy.manifest import quality
    harvest, context = _spool(fairy_dirs)
    record = builder.build(harvest, context)
    assert quality.assess(record, harvest).level == quality.OK


def test_sensor_silent_in_one_recording_only_is_not_silent(fairy_dirs):
    """2026-10-02: an unrelated recording without sensor topics made every
    sensor of the mission count as 'produced no data at all'."""
    from fairy.manifest import quality
    from fairy.manifest.schema import HealthWarning
    harvest, context = _spool(fairy_dirs, n_bags=2)
    record = builder.build(harvest, context)
    silent = HealthWarning(topic="/fix", sensor_id="gps0",
                           kind="never_published", plain_text="no data")
    record.bags[0].health_warnings = [silent]
    record.bags[1].health_warnings = []
    reasons = quality.assess(record, harvest).reasons
    assert not any("produced no data" in r for r in reasons)
    record.bags[1].health_warnings = [silent]
    reasons = quality.assess(record, harvest).reasons
    assert any("1 sensor(s) produced no data" in r for r in reasons)


def test_quality_poor_without_ros_context(fairy_dirs):
    from fairy.manifest import quality
    harvest, context = _spool(fairy_dirs)
    harvest["ros_graph"]["nodes"] = []
    harvest["provenance"]["harvest_status"]["ros_graph"] = "failed"
    record = builder.build(harvest, context)
    q = quality.assess(record, harvest)
    assert q.level == quality.POOR and any("software" in r for r in q.reasons)


def test_quality_poor_when_all_bags_unusable(fairy_dirs):
    from fairy.manifest import quality
    harvest, context = _spool(fairy_dirs)
    record = builder.build(harvest, context)
    for b in record.bags:
        b.duration_s = None
    assert quality.assess(record, harvest).level == quality.POOR


def test_quality_degraded_when_sensor_not_detected(fairy_dirs):
    from fairy.manifest import quality
    harvest, context = _spool(fairy_dirs)
    record = builder.build(harvest, context)
    for s in record.sensors:
        s.detected_at_start = False
    assert quality.assess(record, harvest).level == quality.DEGRADED


def test_mission_close_gates_poor_mission(fairy_dirs):
    # Spool harvest looks like no ROS context was captured -> poor.
    harvest, _ = _spool(fairy_dirs)
    harvest["ros_graph"]["nodes"] = []
    harvest["provenance"]["harvest_status"]["ros_graph"] = "failed"
    fsio.atomic_write_json(paths.harvest_json_path(), harvest)

    captured = {}

    def fake_confirm(console=None, *, risky=False, assume_yes=False):
        captured["risky"] = risky
        return "keep"

    with mock.patch.object(mission_close.review, "confirm_save", fake_confirm):
        assert mission_close.run(ARGS, console=_console()) == 0
    assert captured["risky"] is True


def test_mission_close_warns_on_likely_duplicate(fairy_dirs):
    from fairy.archive import assembler

    # 1) Save a "Crosslab" mission.
    harvest, context = _spool(fairy_dirs)
    context["intent"]["location_name"] = "Crosslab"
    assembler.assemble(builder.build(harvest, context), harvest)

    # 2) Spool a new mission with the place mistyped "Crossloab".
    harvest2, context2 = _spool(fairy_dirs)
    context2["intent"]["location_name"] = "Crossloab"
    fsio.atomic_write_json(paths.mission_context_path(), context2)

    console = _console()
    with mock.patch.object(mission_close.review, "confirm_save",
                           return_value="keep"):
        assert mission_close.run(ARGS, console=console) == 0
    assert "Possible duplicate" in console.file.getvalue()


def test_mission_close_does_not_gate_healthy_mission(fairy_dirs):
    _spool(fairy_dirs)
    captured = {}

    def fake_confirm(console=None, *, risky=False, assume_yes=False):
        captured["risky"] = risky
        return "keep"

    with mock.patch.object(mission_close.review, "confirm_save", fake_confirm):
        assert mission_close.run(ARGS, console=_console()) == 0
    assert captured["risky"] is False


# --- export ------------------------------------------------------------------

def _make_archive(fairy_dirs, created_at: str | None = None):
    from fairy.archive import assembler
    harvest, context = _spool(fairy_dirs)
    if created_at:
        context["identity"]["created_at"] = created_at
    record = builder.build(harvest, context)
    return assembler.assemble(record, harvest)


def test_export_creates_zip_and_checksum(fairy_dirs, tmp_path):
    import zipfile
    crate = _make_archive(fairy_dirs)
    out = tmp_path / "share"
    out.mkdir()  # an existing directory is treated as the output folder
    args = SimpleNamespace(mission=str(crate), output=str(out), format="zip",
                           force=False, json=False)
    assert export.run(args, console=_console()) == 0

    bundle = out / f"{crate.name}.zip"
    sidecar = out / f"{crate.name}.zip.sha256"
    assert bundle.is_file() and sidecar.is_file()
    # checksum sidecar is correct and sha256sum-compatible
    digest, name = sidecar.read_text().split()
    assert digest == fsio.sha256_file(bundle) and name == bundle.name
    # bundle has a top-level crate folder
    with zipfile.ZipFile(bundle) as zf:
        names = zf.namelist()
    assert f"{crate.name}/mission_record.json" in names


def test_export_refuses_existing_without_force(fairy_dirs, tmp_path):
    crate = _make_archive(fairy_dirs)
    dest = tmp_path / "m.zip"
    dest.write_text("old")
    base = dict(mission=str(crate), output=str(dest), format="zip", json=False)
    assert export.run(SimpleNamespace(**base, force=False),
                      console=_console()) == 1
    assert export.run(SimpleNamespace(**base, force=True),
                      console=_console()) == 0
    assert dest.read_bytes()[:2] == b"PK"  # overwritten with a real zip


def test_export_json(fairy_dirs, tmp_path, capsys):
    crate = _make_archive(fairy_dirs)
    args = SimpleNamespace(mission=str(crate), output=str(tmp_path),
                           format="zip", force=False, json=True)
    assert export.run(args) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["sha256"] == fsio.sha256_file(Path(data["bundle"]))
    assert data["mission_id"] and data["verify_result"] in ("ok", "warn", "fail")


def test_export_unknown_mission(fairy_dirs):
    args = SimpleNamespace(mission="does-not-exist", output=None, format="zip",
                           force=False, json=False)
    assert export.run(args, console=_console()) == 1


def _export_args(crate, out, **overrides):
    base = dict(mission=str(crate), output=str(out), format="zip",
                compress=False, force=False, json=True)
    base.update(overrides)
    return SimpleNamespace(**base)


def _add_bag(crate, name: str, data: bytes) -> None:
    bag = crate / "bags" / "extra"
    bag.mkdir(parents=True, exist_ok=True)
    (bag / name).write_bytes(data)


def test_export_is_uncompressed_by_default(fairy_dirs, tmp_path, capsys):
    import zipfile
    crate = _make_archive(fairy_dirs)
    assert export.run(_export_args(crate, tmp_path)) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["compression"] == "none"
    with zipfile.ZipFile(data["bundle"]) as zf:
        assert {i.compress_type for i in zf.infolist()} == {zipfile.ZIP_STORED}


def test_export_compressed_zip_skips_what_is_already_compressed(
        fairy_dirs, tmp_path, capsys):
    import zipfile
    crate = _make_archive(fairy_dirs)
    plain = b"/scan sensor_msgs/msg/LaserScan " * 300_000   # ~9 MB, shrinks
    noise = os.urandom(6 << 20)                             # doesn't
    _add_bag(crate, "plain_0.mcap", plain)
    _add_bag(crate, "chunked_0.mcap", noise)
    _add_bag(crate, "whole_0.mcap.zstd", b"\0" * 100_000)  # by its name
    assert export.run(_export_args(crate, tmp_path, compress=True)) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["format"] == "zip" and data["compression"] == "deflate"
    with zipfile.ZipFile(data["bundle"]) as zf:
        method = {Path(i.filename).name: i.compress_type
                  for i in zf.infolist()}
        assert zf.read(f"{crate.name}/bags/extra/plain_0.mcap") == plain
        assert zf.read(f"{crate.name}/bags/extra/chunked_0.mcap") == noise
        assert zf.testzip() is None
    assert method["plain_0.mcap"] == zipfile.ZIP_DEFLATED
    assert method["mission_record.json"] == zipfile.ZIP_DEFLATED
    assert method["chunked_0.mcap"] == zipfile.ZIP_STORED
    assert method["whole_0.mcap.zstd"] == zipfile.ZIP_STORED
    assert data["size_bytes"] < len(noise) + len(plain) // 10


def _tar_names_and(path: Path, member: str, opener) -> tuple[set, bytes]:
    import tarfile
    with opener(path) as raw, tarfile.open(fileobj=raw, mode="r|*") as tf:
        names, content = set(), b""
        for info in tf:
            names.add(info.name)
            if info.name == member:
                content = tf.extractfile(info).read()
    return names, content


def test_export_compressed_tar_is_zstd(fairy_dirs, tmp_path, capsys):
    import zstandard
    crate = _make_archive(fairy_dirs)
    assert export.run(_export_args(crate, tmp_path, format="tar",
                                   compress=True)) == 0
    data = json.loads(capsys.readouterr().out)
    bundle = Path(data["bundle"])
    assert bundle.name == f"{crate.name}.tar.zst"
    assert (data["format"], data["compression"]) == ("tar.zst", "zstd")
    assert Path(data["checksum_file"]).name == f"{crate.name}.tar.zst.sha256"
    record = f"{crate.name}/mission_record.json"
    names, content = _tar_names_and(
        bundle, record,
        lambda p: zstandard.ZstdDecompressor().stream_reader(open(p, "rb")))
    assert content == (crate / "mission_record.json").read_bytes()
    assert not list(tmp_path.glob("*.part"))
    from fairy.archive import index
    con = index._connect()
    assert con.execute("SELECT format FROM exports").fetchone()[0] == \
        "tar.zst"


def test_export_tar_gz(fairy_dirs, tmp_path, capsys):
    import gzip
    crate = _make_archive(fairy_dirs)
    assert export.run(_export_args(crate, tmp_path, format="tar.gz")) == 0
    data = json.loads(capsys.readouterr().out)
    assert (data["format"], data["compression"]) == ("tar.gz", "gzip")
    record = f"{crate.name}/mission_record.json"
    _names, content = _tar_names_and(Path(data["bundle"]), record, gzip.open)
    assert content == (crate / "mission_record.json").read_bytes()


def test_export_output_may_name_a_compressed_tar(fairy_dirs, tmp_path):
    crate = _make_archive(fairy_dirs)
    dest = tmp_path / "new" / "mission.tar.gz"
    assert export._resolve_output(crate, str(dest), "tar.gz") == dest


def _batch_args(out_dir, **overrides):
    base = dict(mission=None, all=False, today=False, exclude=None,
               output=str(out_dir), format="zip", force=False, json=True)
    base.update(overrides)
    return SimpleNamespace(**base)


def test_export_all_skips_already_exported(fairy_dirs, tmp_path, capsys):
    crate1 = _make_archive(fairy_dirs, created_at="2026-06-10T09:00:00+00:00")
    crate2 = _make_archive(fairy_dirs, created_at="2026-06-11T09:00:00+00:00")
    mission2 = json.loads((crate2 / "mission_record.json").read_text())
    share = tmp_path / "share"
    share.mkdir()  # an existing directory is treated as the output folder

    # Export mission 1 individually — it now counts as exported.
    args1 = SimpleNamespace(mission=str(crate1), output=str(share),
                            format="zip", force=False, json=False)
    assert export.run(args1, console=_console()) == 0

    with mock.patch.object(export.Confirm, "ask", return_value=True):
        assert export.run(_batch_args(share, all=True),
                          console=_console()) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["exported"] == 1
    assert data["results"][0]["mission_id"] == mission2["identity"]["mission_id"]

    # Running --all again exports nothing further.
    with mock.patch.object(export.Confirm, "ask", return_value=True):
        assert export.run(_batch_args(share, all=True),
                          console=_console()) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["exported"] == 0


def test_export_today_filters_by_date(fairy_dirs, tmp_path, capsys):
    old_tz = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    import time
    time.tzset()
    try:
        old_crate = _make_archive(fairy_dirs,
                                  created_at="2020-01-01T09:00:00+00:00")
        today_iso = datetime.now(timezone.utc).isoformat()
        new_crate = _make_archive(fairy_dirs, created_at=today_iso)
        new_id = json.loads(
            (new_crate / "mission_record.json").read_text())["identity"][
                "mission_id"]

        with mock.patch.object(export.Confirm, "ask", return_value=True):
            assert export.run(_batch_args(tmp_path / "share", today=True),
                              console=_console()) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["exported"] == 1
        assert data["results"][0]["mission_id"] == new_id
        assert old_crate.is_dir()  # sanity: fixture used, untouched
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()


def test_export_exclude_skips_given_ids(fairy_dirs, tmp_path, capsys):
    crate1 = _make_archive(fairy_dirs, created_at="2026-06-10T09:00:00+00:00")
    crate2 = _make_archive(fairy_dirs, created_at="2026-06-11T09:00:00+00:00")
    id1 = json.loads(
        (crate1 / "mission_record.json").read_text())["identity"]["mission_id"]
    id2 = json.loads(
        (crate2 / "mission_record.json").read_text())["identity"]["mission_id"]

    with mock.patch.object(export.Confirm, "ask", return_value=True):
        assert export.run(
            _batch_args(tmp_path / "share", all=True, exclude=[id1]),
            console=_console()) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["exported"] == 1
    assert data["results"][0]["mission_id"] == id2


def test_export_batch_declines_without_confirmation(fairy_dirs, tmp_path):
    _make_archive(fairy_dirs)
    share = tmp_path / "share"
    with mock.patch.object(export.Confirm, "ask", return_value=False):
        assert export.run(_batch_args(share, all=True, json=False),
                          console=_console()) == 0
    assert not list(share.glob("*.zip"))  # nothing was written


def test_export_batch_warns_on_low_disk_space(fairy_dirs, tmp_path):
    _make_archive(fairy_dirs)
    share = tmp_path / "share"
    calls = []

    def fake_ask(prompt, *a, **kw):
        calls.append(prompt)
        return False  # decline at the (first) low-space prompt

    with mock.patch.object(export.shutil, "disk_usage",
                           return_value=SimpleNamespace(total=0, used=0, free=1)), \
         mock.patch.object(export.Confirm, "ask", side_effect=fake_ask):
        assert export.run(_batch_args(share, all=True, json=False),
                          console=_console()) == 0  # declined, not failed
    assert any("free" in c for c in calls)
    assert not list(share.glob("*.zip"))  # nothing was written


def _mission_id(crate) -> str:
    return json.loads(
        (crate / "mission_record.json").read_text())["identity"]["mission_id"]


def test_export_several_missions_in_the_order_given(fairy_dirs, tmp_path,
                                                    capsys):
    crate1 = _make_archive(fairy_dirs, created_at="2026-06-10T09:00:00+00:00")
    crate2 = _make_archive(fairy_dirs, created_at="2026-06-11T09:00:00+00:00")
    _make_archive(fairy_dirs, created_at="2026-06-12T09:00:00+00:00")
    share = tmp_path / "share"  # doesn't exist yet: made as a folder
    # By ID, by path, and the first one again (exported once).
    args = _batch_args(share, mission=[_mission_id(crate2), str(crate1),
                                       _mission_id(crate2)])
    with mock.patch.object(export.Confirm, "ask",
                           side_effect=AssertionError("asked")):
        assert export.run(args, console=_console()) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["exported"] == 2 and data["failed"] == 0
    assert [r["mission_id"] for r in data["results"]] == \
        [_mission_id(crate2), _mission_id(crate1)]
    assert sorted(p.name for p in share.glob("*.zip")) == \
        sorted([f"{crate1.name}.zip", f"{crate2.name}.zip"])


def test_export_several_missions_names_none_unknown(fairy_dirs, tmp_path,
                                                    capsys):
    crate = _make_archive(fairy_dirs)
    share = tmp_path / "share"
    args = _batch_args(share, mission=[str(crate), "does-not-exist"])
    assert export.run(args, console=_console()) == 1
    assert "Nothing was exported" in json.loads(capsys.readouterr().out)[
        "error"]
    assert not share.exists()


def test_export_several_missions_need_a_folder(fairy_dirs, tmp_path, capsys):
    crate1 = _make_archive(fairy_dirs, created_at="2026-06-10T09:00:00+00:00")
    crate2 = _make_archive(fairy_dirs, created_at="2026-06-11T09:00:00+00:00")
    out = tmp_path / "both.zip"
    args = _batch_args(out, mission=[str(crate1), str(crate2)])
    assert export.run(args, console=_console()) == 1
    assert "must be a directory" in json.loads(capsys.readouterr().out)[
        "error"]
    assert not out.exists()


def test_export_yesterday_filters_by_date(fairy_dirs, tmp_path, capsys,
                                          monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    import time
    time.tzset()
    try:
        now = datetime.now(timezone.utc)
        _make_archive(fairy_dirs, created_at=now.isoformat())
        _make_archive(fairy_dirs,
                      created_at=(now - timedelta(days=2)).isoformat())
        yesterday = _make_archive(
            fairy_dirs, created_at=(now - timedelta(days=1)).isoformat())
        assert export.run(_batch_args(tmp_path / "share", yesterday=True),
                          console=_console()) == 0
        data = json.loads(capsys.readouterr().out)
        assert [r["mission_id"] for r in data["results"]] == \
            [_mission_id(yesterday)]
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize("flags, says", [
    (dict(today=True, yesterday=True), "--today and --yesterday can't"),
    (dict(all=True, yesterday=True), "--all and --yesterday can't"),
    (dict(yesterday=True, mission=["1"]), "or --yesterday — not both"),
    (dict(mission=["1", "2"], exclude=["m-x"]), "--exclude only applies"),
])
def test_export_refuses_mixed_selections(fairy_dirs, tmp_path, flags, says):
    console = _console()
    args = _batch_args(tmp_path, json=False, **flags)
    assert export.run(args, console=console) == 1
    assert says in " ".join(console.file.getvalue().split())


def test_export_mission_takes_several_on_the_command_line():
    import argparse
    parser = argparse.ArgumentParser()
    export.ExportVerb().add_arguments(parser, "ros2 fairy")
    assert parser.parse_args([]).mission == []
    assert parser.parse_args(["3", "m-a"]).mission == ["3", "m-a"]
    assert parser.parse_args(["--yesterday"]).yesterday is True


# --- doctor ------------------------------------------------------------------

def test_doctor_check_clock(monkeypatch):
    monkeypatch.setattr(doctor.clock, "is_synchronized", lambda: False)
    assert doctor._check_clock()["status"] == doctor.FAIL
    monkeypatch.setattr(doctor.clock, "is_synchronized", lambda: True)
    assert doctor._check_clock()["status"] == doctor.OK
    monkeypatch.setattr(doctor.clock, "is_synchronized", lambda: None)
    assert doctor._check_clock()["status"] == doctor.SKIP


def test_doctor_service_python_reads_the_installed_unit(fairy_dirs):
    with mock.patch.object(setup_cmd, "UNIT_DIR", fairy_dirs["cfg"]):
        assert doctor._check_service_python()["status"] == doctor.SKIP
        (fairy_dirs["cfg"] / setup_cmd.SERVICE_NAME).write_text(
            "[Service]\nExecStart=/opt/py/bin/python3 -m "
            "fairy.watchdog.watchdog\n")
        with mock.patch.object(setup_cmd, "service_import_location",
                               return_value=None) as loc:
            c = doctor._check_service_python()
        assert c["status"] == doctor.FAIL and "install.sh" in c["hint"]
        assert loc.call_args[0][0] == "/opt/py/bin/python3"
        with mock.patch.object(setup_cmd, "service_import_location",
                               return_value="/usr/lib/fairy"):
            assert doctor._check_service_python()["status"] == doctor.OK


def test_doctor_sees_a_service_set_up_before_the_rename(fairy_dirs):
    # Its unit starts ros_fairy's watchdog; "can load the fairy package"
    # was all doctor checked.
    (fairy_dirs["cfg"] / setup_cmd.SERVICE_NAME).write_text(
        "[Service]\nExecStart=/usr/bin/python3 -m ros_fairy.watchdog.watchdog\n")
    with mock.patch.object(setup_cmd, "UNIT_DIR", fairy_dirs["cfg"]), \
            mock.patch.object(setup_cmd, "service_import_location",
                              return_value="/usr/lib/fairy"):
        c = doctor._check_service_python()
    assert c["status"] == doctor.FAIL
    assert "ros_fairy.watchdog.watchdog" in c["detail"]
    assert "--refresh-env" in c["hint"]


def test_doctor_watchdog_stale_heartbeat_only_matters_while_recording():
    # The watchdog heartbeats only while RECORDING; an IDLE service whose
    # state file is hours old is healthy, not "not responding".
    import os
    from datetime import datetime, timedelta, timezone

    from fairy.watchdog import watchdog as wd
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    idle = {"pid": os.getpid(), "state": "IDLE", "heartbeat_at": old}
    with mock.patch.object(wd, "read_state", return_value=idle):
        assert doctor._check_watchdog()["status"] == doctor.OK
    recording = dict(idle, state="RECORDING")
    with mock.patch.object(wd, "read_state", return_value=recording):
        c = doctor._check_watchdog()
        assert c["status"] == doctor.WARN and "not responding" in c["title"]
    no_heartbeat = dict(recording, heartbeat_at=None)
    with mock.patch.object(wd, "read_state", return_value=no_heartbeat):
        assert doctor._check_watchdog()["status"] == doctor.OK


def test_doctor_service_harvest_distinguishes_service_context():
    from fairy.watchdog import watchdog as wd
    with mock.patch.object(wd, "read_state",
                           return_value={"harvest_status": {"ros_graph": "ok"}}):
        assert doctor._check_service_harvest()["status"] == doctor.OK
    with mock.patch.object(
            wd, "read_state",
            return_value={"harvest_status": {"ros_graph": "failed"}}):
        c = doctor._check_service_harvest()
        assert c["status"] == doctor.FAIL and "ros2 fairy setup" in c["hint"]
    with mock.patch.object(wd, "read_state", return_value=None):
        assert doctor._check_service_harvest()["status"] == doctor.SKIP


def test_doctor_service_harvest_partial_is_history_not_a_warning():
    """2026-10-02: "parameter capture timed out" warned next to "no nodes are
    running" — it described the last recording, not now. A partial capture
    still proves the service reaches ROS."""
    from fairy.watchdog import watchdog as wd
    captured = datetime.now(timezone.utc).isoformat()
    state = {"harvest_status": {"ros_graph": "partial"},
             "harvest_captured_at": captured, "harvest_node_count": 38}
    with mock.patch.object(wd, "read_state", return_value=state):
        c = doctor._check_service_harvest()
    assert c["status"] == doctor.OK
    assert c["detail"].startswith("last capture at ")
    assert "38 node(s)" in c["detail"] and "parameters" in c["detail"]


def test_doctor_service_env_missing_file_fails(fairy_dirs):
    # watchdog.env doesn't exist → the service started blind.
    c = doctor._check_service_env()
    assert c["status"] == doctor.FAIL
    assert "ros2 fairy setup --refresh-env" in c["hint"]


def test_doctor_service_env_no_distro_fails(fairy_dirs):
    from fairy.utils import ros_env
    ros_env.write_file(paths.watchdog_env_path(), {"PATH": "/usr/bin"})
    assert doctor._check_service_env()["status"] == doctor.FAIL


SERVICE_ENV = {"ROS_DISTRO": "jazzy", "ROS_DOMAIN_ID": "7",
               "RMW_IMPLEMENTATION": "rmw_cyclonedds_cpp",
               "AMENT_PREFIX_PATH": "/opt/ros/jazzy"}


def _service_check(shell):
    from fairy.utils import ros_env
    ros_env.write_file(paths.watchdog_env_path(), SERVICE_ENV)
    fairy = {k: v for k, v in os.environ.items() if k.startswith("ROS_FAIRY_")}
    with mock.patch.dict(doctor.os.environ, {**fairy, **shell}, clear=True):
        return doctor._check_service_env()


def test_doctor_service_env_matches_is_ok(fairy_dirs):
    assert _service_check(SERVICE_ENV)["status"] == doctor.OK


def test_doctor_service_env_without_ros_here_is_ok(fairy_dirs):
    c = _service_check({"PATH": "/usr/bin"})
    assert c["status"] == doctor.OK and "source ROS" in c["detail"]


@pytest.mark.parametrize("change, shows", [
    ({"ROS_DOMAIN_ID": "42"}, "ROS_DOMAIN_ID: 7 → 42"),
    ({"ROS_DISTRO": "kilted"}, "ROS_DISTRO: jazzy → kilted"),
    ({"ROS_AUTOMATIC_DISCOVERY_RANGE": "LOCALHOST"},
     "ROS_AUTOMATIC_DISCOVERY_RANGE: SUBNET → LOCALHOST"),
    ({"CYCLONEDDS_URI": "file:///etc/dds.xml"}, "CYCLONEDDS_URI"),
    ({"AMENT_PREFIX_PATH": "/usr:/opt/ros/jazzy"}, "ROS overlays: +/usr"),
])
def test_doctor_service_env_out_of_date_warns(fairy_dirs, change, shows):
    c = _service_check({**SERVICE_ENV, **change})
    assert c["status"] == doctor.WARN
    assert shows in c["detail"]
    assert "ros2 fairy setup --refresh-env" in c["hint"]


def test_doctor_service_env_ignores_overlays_root_cant_trust(fairy_dirs,
                                                             tmp_path):
    # The service drops overlays any user could change; they aren't drift.
    c = _service_check({**SERVICE_ENV, "AMENT_PREFIX_PATH":
                        f"{tmp_path}:/opt/ros/jazzy"})
    assert c["status"] == doctor.OK


def test_doctor_check_that_raises_becomes_fail():
    def boom():
        raise RuntimeError("nope")
    with mock.patch.object(doctor, "_CHECKS", (boom,)):
        results = doctor.diagnose()
    assert results[0]["status"] == doctor.FAIL
    assert "nope" in results[0]["detail"]


@pytest.mark.parametrize("error, status, title", [
    ("no ROS nodes visible: ROS is not running", "warn", "no nodes"),
    ("rclpy is not available: No module named 'rclpy'", "fail", "not on PATH"),
    ("could not join the ROS graph: boom", "fail", "not reachable"),
])
def test_doctor_ros_reachable_classifies_snapshot_errors(error, status, title):
    from fairy.harvest import ros_graph
    with mock.patch.object(ros_graph, "list_nodes",
                           side_effect=ros_graph.RosGraphError(error)):
        result = doctor._check_ros_reachable()
    assert result["status"] == status
    assert title in result["title"]


def test_doctor_archive_check(fairy_dirs):
    paths.archive_dir().mkdir(parents=True, exist_ok=True)
    (paths.archive_dir() / ".staging").mkdir()
    assert doctor._check_archive()["status"] == doctor.OK
    good = paths.archive_dir() / "good"
    good.mkdir()
    (good / "mission_record.json").write_text("{}")
    assert doctor._check_archive()["status"] == doctor.OK
    (paths.archive_dir() / "2026-09-29_17-04-31_cut-off").mkdir()
    result = doctor._check_archive()
    assert result["status"] == doctor.WARN
    assert "2026-09-29_17-04-31_cut-off" in result["detail"]
    # S1: never suggest deleting a folder that may hold the only copy
    assert "mission_close" in result["hint"] and "rm -r" not in result["hint"]


def test_doctor_run_not_ready_exit_and_json(capsys):
    fake = [{"status": doctor.OK, "title": "a", "detail": "", "hint": ""},
            {"status": doctor.FAIL, "title": "b", "detail": "d", "hint": "h"}]
    with mock.patch.object(doctor, "diagnose", return_value=fake):
        rc = doctor.run(SimpleNamespace(json=True))
    data = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert data["result"] == "fail" and len(data["checks"]) == 2


def test_doctor_run_ready():
    fake = [{"status": doctor.OK, "title": "a", "detail": "", "hint": ""}]
    console = _console()
    with mock.patch.object(doctor, "diagnose", return_value=fake):
        rc = doctor.run(ARGS, console=console)
    assert rc == 0
    assert "READY" in console.file.getvalue()


def test_setup_captures_ros_environment(fairy_dirs):
    """The watchdog runs as a service with no sourced ROS env, so setup must
    snapshot the operator's ROS environment into the unit's EnvironmentFile."""
    keep = {"ROS_FAIRY_CONFIG_DIR": os.environ["ROS_FAIRY_CONFIG_DIR"]}
    env = {**keep,
           "ROS_DISTRO": "jazzy",
           "AMENT_PREFIX_PATH": "/opt/ros/jazzy",
           "RMW_IMPLEMENTATION": "rmw_cyclonedds_cpp",
           "ROS_DOMAIN_ID": "7",
           "PATH": "/opt/ros/jazzy/bin:/usr/bin",
           "HOME": "/root", "EDITOR": "vim"}
    # Whether /opt/ros/jazzy/bin exists here is beside the point (the
    # root-safety filter has its own tests).
    with mock.patch.dict(setup_cmd.os.environ, env, clear=True), \
            mock.patch.object(setup_cmd.ros_env, "root_safe_dir",
                              return_value=True):
        setup_cmd.write_watchdog_env(setup_cmd.ros_env.capture())
        text = paths.watchdog_env_path().read_text()
    assert "ROS_DISTRO=jazzy" in text
    assert "RMW_IMPLEMENTATION=rmw_cyclonedds_cpp" in text
    assert "ROS_DOMAIN_ID=7" in text
    assert "AMENT_PREFIX_PATH=/opt/ros/jazzy" in text
    assert "PATH=/opt/ros/jazzy/bin:/usr/bin" in text
    # Non-ROS variables are not snapshotted.
    assert "EDITOR" not in text
    assert "HOME=" not in text


def test_setup_fails_when_ros_environment_missing(fairy_dirs):
    """No captured ROS env must abort setup (not just warn): the service would
    otherwise start blind and harvest an empty graph forever (issue #29)."""
    keep = {"ROS_FAIRY_CONFIG_DIR": os.environ["ROS_FAIRY_CONFIG_DIR"]}
    console = _console()
    with mock.patch.dict(setup_cmd.os.environ, {**keep, "PATH": "/usr/bin"},
                         clear=True):
        assert setup_cmd._check_ros_visible(console) is False
    out = console.file.getvalue()
    assert "ROS_DISTRO is unset" in out and "ros-fairy-setup" in out


def test_setup_fails_when_graph_not_visible(fairy_dirs):
    """ROS sourced but no nodes visible (wrong domain/RMW, software down) must
    abort: the watchdog would harvest an empty graph."""
    keep = {"ROS_FAIRY_CONFIG_DIR": os.environ["ROS_FAIRY_CONFIG_DIR"]}
    console = _console()
    with mock.patch.dict(setup_cmd.os.environ,
                         {**keep, "ROS_DISTRO": "jazzy", "PATH": "/usr/bin"},
                         clear=True), \
            mock.patch.object(setup_cmd, "_ros2_list", return_value=[]):
        assert setup_cmd._check_ros_visible(console) is False
    assert "no nodes are visible" in console.file.getvalue()


def test_setup_ros_visible_passes(fairy_dirs):
    keep = {"ROS_FAIRY_CONFIG_DIR": os.environ["ROS_FAIRY_CONFIG_DIR"]}
    with mock.patch.dict(setup_cmd.os.environ,
                         {**keep, "ROS_DISTRO": "jazzy", "PATH": "/usr/bin"},
                         clear=True), \
            mock.patch.object(setup_cmd, "_ros2_list",
                              return_value=["/robot_node"]):
        assert setup_cmd._check_ros_visible(_console()) is True


def test_setup_written_identity_is_harvestable(fairy_dirs):
    config = {
        "robot": {"name": "Heron-02", "platform": "Heron",
                  "serial_number": "H02"},
        "owner": {"organization": "Lab", "contact_email": "a@b.c"},
        "sensors": [{"sensor_id": "gps0", "type": "gps",
                     "make_model": "F9P", "topic": "/fix"}],
    }
    setup_cmd.write_identity(config)
    from fairy.harvest import robot_identity
    data = robot_identity.harvest()
    assert data["robot"]["name"] == "Heron-02"
    assert data["sensors"][0]["sensor_id"] == "gps0"


# --- verb boundary guard (no tracebacks, Ctrl-C -> 130) ----------------------

def test_guarded_main_turns_ctrl_c_into_130(capsys):
    from fairy.subcommands import guarded_main

    def run(args):
        raise KeyboardInterrupt

    assert guarded_main(run, SimpleNamespace(debug=False)) == 130
    err = capsys.readouterr().err
    assert "Cancelled" in err
    assert "Traceback" not in err


def test_guarded_main_hides_unexpected_errors(capsys):
    from fairy.subcommands import guarded_main

    def run(args):
        raise RuntimeError("internal detail the operator must not see")

    assert guarded_main(run, SimpleNamespace(debug=False)) == 1
    err = capsys.readouterr().err
    assert "--debug" in err
    assert "Traceback" not in err
    assert "internal detail" not in err


def test_guarded_main_reraises_for_engineers():
    from fairy.subcommands import guarded_main

    def run(args):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        guarded_main(run, SimpleNamespace(debug=True))


def test_guarded_main_passes_through_exit_codes():
    from fairy.subcommands import guarded_main
    assert guarded_main(lambda args: 0, SimpleNamespace()) == 0
    assert guarded_main(lambda args: 3, SimpleNamespace()) == 3


def test_all_verb_wrappers_are_guarded():
    """Every VerbExtension.main must route through guarded_main."""
    import importlib
    import inspect
    import re

    from fairy import subcommands as pkg
    # Every verb registered in setup.py (S20: a hand-kept list let a new
    # verb go unchecked).
    setup_py = (Path(__file__).resolve().parents[2] / "setup.py").read_text()
    block = setup_py[setup_py.index('"fairy.verb": ['):]
    block = block[:block.index("]")]
    targets = re.findall(r'"\s*\w+\s*=\s*(fairy\.subcommands\.\w+):'
                         r'(?:"\s*")?(\w+)', block)
    assert len(targets) >= 15, targets
    modules = [importlib.import_module(mod) for mod, _cls in targets]
    for (mod, cls), module in zip(targets, modules, strict=True):
        assert hasattr(module, cls), f"{mod}:{cls} is registered but missing"
    for module in modules:
        wrappers = [obj for _, obj in inspect.getmembers(module, inspect.isclass)
                    if issubclass(obj, pkg.VerbExtension)
                    and obj is not pkg.VerbExtension
                    and obj.__module__ == module.__name__]
        assert wrappers, f"{module.__name__} has no VerbExtension"
        for wrapper in wrappers:
            source = inspect.getsource(wrapper.main)
            assert "guarded_main" in source, \
                f"{module.__name__}.{wrapper.__name__}.main is unguarded"


# --- reindex ------------------------------------------------------------------

def test_reindex_verb_rebuilds_index(fairy_dirs, capsys):
    from fairy.archive import assembler, index
    from fairy.subcommands import reindex

    harvest, context = _spool(fairy_dirs)
    record = builder.build(harvest, context)
    final = assembler.assemble(record, harvest)
    paths.index_db_path().unlink()

    args = SimpleNamespace(json=False, debug=False)
    assert reindex.run(args, console=_console()) == 0
    rows, total = index.query()
    assert total == 1
    assert rows[0]["archive_path"] == str(final)


def test_reindex_verb_json_and_empty_archive(fairy_dirs, capsys):
    from fairy.subcommands import reindex

    args = SimpleNamespace(json=True, debug=False)
    assert reindex.run(args, console=_console()) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["missions"] == 0


# --- delete -------------------------------------------------------------

def _delete(args, confirm=(True,), phrase=delete_verb.PHRASE, tty=True,
            sudo_ok=True):
    """Run delete with scripted answers; sudo is simulated (sudo true
    succeeds or not, `sudo rm -rf` really removes). Returns (rc, output,
    subprocess calls)."""
    import shutil as _shutil
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["sudo", "true"]:
            return subprocess.CompletedProcess(cmd, 0 if sudo_ok else 1)
        if cmd[:3] == ["sudo", "rm", "-rf"]:
            _shutil.rmtree(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0)
        raise AssertionError(f"unexpected command {cmd}")

    console = _console()
    with mock.patch.object(delete_verb.sys.stdin, "isatty",
                           return_value=tty), \
            mock.patch.object(delete_verb.Confirm, "ask",
                              side_effect=list(confirm)), \
            mock.patch.object(delete_verb.Prompt, "ask",
                              return_value=phrase) as prompt, \
            mock.patch.object(delete_verb.subprocess, "run",
                              side_effect=fake_run), \
            mock.patch.object(delete_verb.os, "geteuid",
                              return_value=1000):
        rc = delete_verb.run(SimpleNamespace(**{
            "mission_id": None, "all": False, "today": False,
            "yesterday": False, **args}),
            console=console)
    out = " ".join(console.file.getvalue().split())
    return rc, out, calls, prompt.call_count


def _saved(fairy_dirs, *created):
    from fairy.archive import index
    for c in created:
        _make_archive(fairy_dirs, created_at=c)
    rows, _ = index.query(limit=None)
    return {r["mission_id"]: Path(r["archive_path"]) for r in rows}


def test_delete_one_by_id(fairy_dirs):
    from fairy.archive import index
    saved = _saved(fairy_dirs, "2026-06-10T09:00:00+00:00",
                   "2026-06-11T09:00:00+00:00")
    victim, keep = sorted(saved)
    rc, out, calls, phrased = _delete({"mission_id": victim})
    assert rc == 0 and phrased == 1
    assert "There is no undo" in out and "recordings made outside" in out
    assert not saved[victim].exists() and saved[keep].exists()
    assert [r["mission_id"] for r in index.query()[0]] == [keep]
    assert calls == []  # a single delete needs no sudo


def test_delete_wrong_phrase_or_no_deletes_nothing(fairy_dirs):
    saved = _saved(fairy_dirs, "2026-06-10T09:00:00+00:00")
    (mid, path), = saved.items()
    rc, out, _, _ = _delete({"mission_id": mid},
                            phrase="I understand flames and fire")
    assert rc == 1 and "nothing was deleted" in out and path.exists()
    rc, out, _, phrased = _delete({"mission_id": mid}, confirm=(False,))
    assert rc == 0 and phrased == 0 and path.exists()


def test_delete_takes_exact_ids_only(fairy_dirs):
    saved = _saved(fairy_dirs, "2026-06-10T09:00:00+00:00")
    for bad in ("1", str(next(iter(saved.values()))), "m-nope"):
        rc, out, _, phrased = _delete({"mission_id": bad}, confirm=())
        assert rc == 1 and phrased == 0
    assert next(iter(saved.values())).exists()


def test_delete_several_by_id(fairy_dirs):
    from fairy.archive import index
    saved = _saved(fairy_dirs, "2026-06-10T09:00:00+00:00",
                   "2026-06-11T09:00:00+00:00", "2026-06-12T09:00:00+00:00")
    a, b, keep = sorted(saved)
    rc, out, calls, _ = _delete({"mission_id": [b, a, b]})
    assert rc == 0 and "needs administrator (sudo)" in out
    assert calls[0] == ["sudo", "true"]
    assert [c[:3] for c in calls[1:]] == [["sudo", "rm", "-rf"]] * 2
    assert [r["mission_id"] for r in index.query()[0]] == [keep]


def test_delete_one_unknown_id_deletes_nothing(fairy_dirs):
    saved = _saved(fairy_dirs, "2026-06-10T09:00:00+00:00")
    (mid, path), = saved.items()
    rc, out, calls, phrased = _delete({"mission_id": [mid, "m-nope"]},
                                      confirm=())
    assert rc == 1 and phrased == 0 and calls == []
    assert "'m-nope'" in out and "Nothing was deleted" in out
    assert path.exists()


def test_delete_all_asks_for_sudo_first(fairy_dirs):
    from fairy.archive import index
    saved = _saved(fairy_dirs, "2026-06-10T09:00:00+00:00",
                   "2026-06-11T09:00:00+00:00")
    rc, out, calls, _ = _delete({"all": True})
    assert rc == 0 and "needs administrator (sudo)" in out
    assert calls[0] == ["sudo", "true"]
    assert [c[:3] for c in calls[1:]] == [["sudo", "rm", "-rf"]] * 2
    assert not any(p.exists() for p in saved.values())
    assert index.query()[1] == 0


def test_delete_all_without_sudo_deletes_nothing(fairy_dirs):
    saved = _saved(fairy_dirs, "2026-06-10T09:00:00+00:00")
    rc, out, calls, _ = _delete({"all": True}, sudo_ok=False)
    assert rc == 1 and calls == [["sudo", "true"]]
    assert all(p.exists() for p in saved.values())


@pytest.mark.parametrize("flag, days_ago", [("today", 0), ("yesterday", 1)])
def test_delete_only_that_day(fairy_dirs, flag, days_ago):
    import time
    old_tz = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    try:
        today = datetime.now(timezone.utc).replace(hour=0, minute=30)
        day = today - timedelta(days=days_ago)
        other = today - timedelta(days=1 - days_ago)  # the other of the two
        saved = _saved(fairy_dirs, "2026-06-10T09:00:00+00:00",
                       day.isoformat(), other.isoformat())
        rc, _, calls, _ = _delete({flag: True})
        assert rc == 0 and calls[0] == ["sudo", "true"]
        from fairy.archive import index
        remaining = sorted(r["created_at"] for r in index.query()[0])
        assert remaining == ["2026-06-10T09:00:00+00:00", other.isoformat()]
        assert sum(p.exists() for p in saved.values()) == 2
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()


def test_delete_refuses_without_a_terminal(fairy_dirs):
    saved = _saved(fairy_dirs, "2026-06-10T09:00:00+00:00")
    rc, out, _, _ = _delete({"all": True}, confirm=(), tty=False)
    assert rc == 1 and "interactive terminal" in out
    assert all(p.exists() for p in saved.values())


def test_delete_never_leaves_the_archive(fairy_dirs, tmp_path):
    """An index row pointing outside the archive (corrupt or hand-edited)
    must not turn into an rm -rf of that path."""
    import sqlite3
    saved = _saved(fairy_dirs, "2026-06-10T09:00:00+00:00")
    (mid, _), = saved.items()
    outside = tmp_path / "precious"
    outside.mkdir()
    con = sqlite3.connect(paths.index_db_path())
    con.execute("UPDATE missions SET archive_path = ?", (str(outside),))
    con.commit()
    con.close()
    rc, out, calls, _ = _delete({"all": True})
    assert rc == 1 and "not inside the archive" in out
    assert outside.is_dir()
    assert not any(c[:2] == ["sudo", "rm"] for c in calls)


# --- setup --refresh-env ---------------------------------------------------------

def _refresh(fairy_dirs, tmp_path, shell, service, unit_python="/usr/bin/python3",
             active=True, **extra):
    from fairy.utils import ros_env
    unit_dir = tmp_path / "units"
    unit_dir.mkdir(exist_ok=True)
    (unit_dir / setup_cmd.SERVICE_NAME).write_text(
        f"[Service]\nExecStart={unit_python} -m fairy.watchdog.watchdog\n")
    paths.robot_identity_path().write_text("robot: {}\n")
    ros_env.write_file(paths.watchdog_env_path(), service)
    console = _console()
    args = SimpleNamespace(refresh_env=True, **extra)
    fairy = {k: v for k, v in os.environ.items() if k.startswith("ROS_FAIRY_")}
    with mock.patch.object(setup_cmd, "UNIT_DIR", unit_dir), \
            mock.patch.object(setup_cmd.os, "geteuid", return_value=1000), \
            mock.patch.object(setup_cmd, "_check_ros_visible",
                              return_value=True), \
            mock.patch.object(setup_cmd, "_choose_service_python",
                              return_value="/usr/bin/python3"), \
            mock.patch.object(setup_cmd, "_service_active",
                              return_value=active), \
            mock.patch.object(setup_cmd, "_apply_via_sudo",
                              return_value=0) as sudo, \
            mock.patch.object(setup_cmd, "_collect") as collect, \
            mock.patch.dict(setup_cmd.os.environ, {**fairy, **shell},
                            clear=True):
        code = setup_cmd.run(args, console=console)
    collect.assert_not_called()
    return code, console.file.getvalue(), sudo


ENV = {"ROS_DISTRO": "jazzy", "ROS_DOMAIN_ID": "7",
       "AMENT_PREFIX_PATH": "/opt/ros/jazzy"}


def test_refresh_env_up_to_date_does_nothing(fairy_dirs, tmp_path):
    code, out, sudo = _refresh(fairy_dirs, tmp_path, ENV, ENV)
    assert code == 0 and "already up to date" in out
    sudo.assert_not_called()


def test_refresh_env_restarts_an_inactive_service(fairy_dirs, tmp_path):
    code, out, sudo = _refresh(fairy_dirs, tmp_path, ENV, ENV, active=False)
    assert code == 0
    sudo.assert_called_once()


def test_refresh_env_shows_changes_and_applies(fairy_dirs, tmp_path):
    from fairy.utils import ros_env
    ros_env.write_file(paths.session_env_path(), {"ROS_DOMAIN_ID": "7"})
    shell = {**ENV, "ROS_DOMAIN_ID": "42"}
    code, out, sudo = _refresh(fairy_dirs, tmp_path, shell, ENV,
                               unit_python="/opt/py/bin/python3")
    assert code == 0
    assert "ROS_DOMAIN_ID: 7 → 42" in out
    assert "interpreter: /opt/py/bin/python3 → /usr/bin/python3" in out
    assert "open mission's ROS settings were updated" in out
    assert ros_env.read_file(paths.session_env_path())["ROS_DOMAIN_ID"] == "42"
    payload = sudo.call_args.args[1]
    assert payload["refresh_env"] is True
    assert payload["env"]["ROS_DOMAIN_ID"] == "42"
    assert "Background service" in out  # doctor's checks at the end


def test_refresh_env_without_open_mission_writes_no_session(fairy_dirs,
                                                            tmp_path):
    _refresh(fairy_dirs, tmp_path, {**ENV, "ROS_DOMAIN_ID": "3"}, ENV)
    assert not paths.session_env_path().exists()


def test_refresh_env_refuses_other_options_and_unset_robot(fairy_dirs,
                                                          tmp_path):
    code, out, sudo = _refresh(fairy_dirs, tmp_path, ENV, ENV,
                               operator=["ben"])
    assert code == 1 and "--operator" in out
    paths.robot_identity_path().unlink()
    console = _console()
    assert setup_cmd.run(SimpleNamespace(refresh_env=True),
                         console=console) == 1
    assert "isn't set up yet" in console.file.getvalue()


def test_apply_refresh_only_reinstalls_the_service(fairy_dirs):
    payload = {"refresh_env": True, "env": ENV, "python": "/usr/bin/python3"}
    with mock.patch.object(setup_cmd, "install_service",
                           return_value=True) as install, \
            mock.patch.object(setup_cmd, "write_identity") as identity, \
            mock.patch.object(setup_cmd, "add_operators") as ops:
        assert setup_cmd._apply(_console(), payload) is True
    install.assert_called_once()
    identity.assert_not_called()
    ops.assert_not_called()


def test_mission_abort_colours_the_whole_recording_name(fairy_dirs):
    # Rich's highlighter coloured the digits inside the red name.
    _spool(fairy_dirs)
    console = Console(file=io.StringIO(), width=120, force_terminal=True,
                      color_system="standard")
    with mock.patch.object(mission_abort.Confirm, "ask",
                           side_effect=[True, False]):
        mission_abort.run(ARGS, console=console)
    assert "\x1b[31mrosbag2_0\x1b[0m" in console.file.getvalue()


def test_doctor_before_setup_points_at_setup(fairy_dirs):
    # It said to `systemctl enable` a service that doesn't exist yet, and to
    # refresh the environment of one setup hasn't written.
    with mock.patch.object(setup_cmd, "UNIT_DIR", fairy_dirs["cfg"]):
        results = doctor.diagnose()
    titles = [r["title"] for r in results]
    assert "Recording assistant is not installed" in titles
    assert not any("enable" in r["hint"] or "--refresh-env" in r["hint"]
                   for r in results)


@pytest.mark.parametrize("name, fmt, compress, says", [
    ("m.zip", "tar", False, "is a .zip name, but the bundle would be tar: "
                            "name it {dir}/m.tar"),
    ("m.tar", None, True, "would be tar.zst: name it {dir}/m.tar.zst"),
])
def test_export_refuses_a_name_that_says_another_format(
        fairy_dirs, tmp_path, name, fmt, compress, says):
    # `-o m.zip --format tar` wrote a tar called m.zip.
    crate = _make_archive(fairy_dirs)
    console = Console(file=io.StringIO(), width=1000)
    args = SimpleNamespace(mission=str(crate), output=str(tmp_path / name),
                           format=fmt, compress=compress, force=False,
                           json=False)
    assert export.run(args, console=console) == 1
    assert says.format(dir=tmp_path) in console.file.getvalue()
    assert not (tmp_path / name).exists()


def test_export_takes_the_format_from_the_name(fairy_dirs, tmp_path):
    import tarfile
    crate = _make_archive(fairy_dirs)
    dest = tmp_path / "m.tar.gz"
    args = SimpleNamespace(mission=str(crate), output=str(dest), format=None,
                           force=False, json=False)
    assert export.run(args, console=_console()) == 0
    with tarfile.open(dest) as bundle:  # a real gzip'd tar
        assert any(n.endswith("mission_record.json")
                   for n in bundle.getnames())


def test_export_to_a_folder_it_cannot_read(fairy_dirs, tmp_path):
    # /root for an operator: "something went wrong that ros-fairy didn't
    # expect".
    crate = _make_archive(fairy_dirs)
    console = _console()
    args = SimpleNamespace(mission=str(crate), output="/root/x.zip",
                           format=None, force=False, json=False)
    with mock.patch.object(export.Path, "exists",
                           side_effect=PermissionError(13, "Permission "
                                                       "denied")):
        assert export.run(args, console=console) == 1
    assert "can't write to /root/x.zip: Permission denied" in \
        console.file.getvalue()


def test_export_exclude_needs_all_or_today(fairy_dirs):
    console = _console()
    args = SimpleNamespace(mission="1", output=None, format=None,
                           exclude=["m-x"], force=False, json=False)
    assert export.run(args, console=console) == 1
    assert "--exclude only applies with --all, --today or --yesterday" in \
        " ".join(console.file.getvalue().split())


@pytest.mark.parametrize("since, until, says", [
    ("2026-13-45", None, "--since: '2026-13-45' isn't a date"),
    ("yesterday", None, "--since: 'yesterday' isn't a date"),
    (None, "2026-02-30", "--until: '2026-02-30' isn't a date"),
    ("2027-01-01", "2026-01-01", "--since (2027-01-01) is after --until"),
])
def test_list_refuses_dates_that_find_nothing(fairy_dirs, since, until,
                                              says):
    # They found nothing, as if no mission matched.
    console = _console()
    args = SimpleNamespace(since=since, until=until)
    assert list_missions.run(args, console=console) == 1
    assert says in console.file.getvalue()


def test_diff_with_one_mission_or_the_same_one(fairy_dirs):
    # "There is only 1 saved mission; 2 is out of range", and a mission
    # compared with itself.
    from fairy.archive import assembler
    h1, c1 = _spool(fairy_dirs)
    assembler.assemble(builder.build(h1, c1), h1)
    console = _console()
    assert mission_diff.run(SimpleNamespace(), console=console) == 1
    assert "only one has been saved" in console.file.getvalue()
    console = _console()
    args = SimpleNamespace(mission_a="1", mission_b="1")
    assert mission_diff.run(args, console=console) == 1
    assert "are the same mission" in console.file.getvalue()


def test_no_missions_yet_is_said_plainly(fairy_dirs):
    from fairy.archive import index, locate
    index._connect().close()  # an empty index
    with pytest.raises(locate.LocateError,
                       match="No missions have been saved on this robot yet"):
        locate.resolve_archive("1")


@pytest.mark.parametrize("answer, started", [(False, False), (True, True)])
def test_mission_record_asks_before_a_second_recording(fairy_dirs, answer,
                                                       started):
    # A second mission_record started a second recorder without a word.
    _spool(fairy_dirs)
    fsio.atomic_write_json(paths.watchdog_state_path(), {
        "pid": os.getpid(), "state": "RECORDING",
        "active_bag_dir": "/var/ros-fairy/spool/bags/m_20261019-120000"})
    console = _console()
    with mock.patch.object(mission_record.shutil, "which",
                           return_value="/usr/bin/ros2"), \
            mock.patch.object(mission_record.clock, "is_synchronized",
                              return_value=True), \
            mock.patch("rich.prompt.Confirm.ask",
                       return_value=answer) as ask, \
            mock.patch.object(mission_record.subprocess, "Popen") as popen:
        popen.return_value.wait.return_value = 0
        assert mission_record.run(ARGS, console=console) == 0
    question = ask.call_args.args[0]
    assert "already running (m_20261019-120000)" in question
    assert popen.called is started
    if not started:
        assert "Nothing was started" in console.file.getvalue()


def test_old_verb_names_still_work(monkeypatch, capsys):
    """mission_edit and mission_delete, renamed edit and delete, run until
    1.0 with a note on stderr (stdout may carry --json)."""
    from fairy.subcommands import edit as edit_verb
    setup_py = (Path(__file__).resolve().parents[2] / "setup.py").read_text()
    for module, old, new, cls in ((edit_verb, "mission_edit", "edit",
                                   "MissionEditVerb"),
                                  (delete_verb, "mission_delete", "delete",
                                   "MissionDeleteVerb")):
        assert f'"{old} = fairy.subcommands.{new}:{cls}"' in setup_py
        monkeypatch.setattr(module, "run", lambda args: 0)
        assert getattr(module, cls)().main(args=SimpleNamespace()) == 0
        out, err = capsys.readouterr()
        assert out == ""
        assert f"`ros2 fairy {old}` is now `ros2 fairy {new}`" in err
