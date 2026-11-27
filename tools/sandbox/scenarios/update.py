"""`./update.sh` on a real install: a checkout on devel moves to its newest
commit, one on main to the newest release tag (not past it); the package
is reinstalled and the watchdog restarted on the new code. It waits while
a recording is being captured, and a mission left open between recordings
is saved whole after the restart. A checkout with uncommitted changes is
refused.

The checkout's "origin" is a bare repository made here, so new commits and
tags can be published to it."""

import json
import subprocess
import sys
import time
from pathlib import Path

from fairy_sandbox import (
    BRIEFING,
    IDENTITY,
    data_dir,
    ensure_talkers,
    expect,
    finish,
    interact,
    setup_robot,
    sh,
    step,
    wait_until_idle,
)

REPO = "/home/ana/ros_fairy"
ORIGIN = "/home/ana/origin.git"
WORK = "/home/ana/upstream"   # where the "upstream" commits are made
GIT = "git -c user.name=Sandbox -c user.email=sandbox@example.org"


def git(command: str, where: str = REPO) -> str:
    return sh("ana", f"cd {where} && {GIT} {command}", quiet=True).stdout.strip()


def update(options: str = "") -> subprocess.CompletedProcess:
    result = sh("ana", f"cd {REPO} && ./update.sh {options}", check=False,
                quiet=True)
    print("\n".join("    " + line for line in
                    (result.stdout + result.stderr).splitlines()[-25:]))
    return result


def installed_commit() -> str:
    return sh("ana", "cd / && python3 -c 'from fairy import build_info; "
              "print(build_info.build_info()[\"commit\"])'",
              quiet=True).stdout.strip()


def watchdog_runs_installed_code() -> bool:
    state = json.loads((data_dir() / "watchdog.state").read_text())
    installed = sh("ana", "cd / && python3 -c 'from fairy.utils.code_id "
                   "import code_id; print(code_id())'", quiet=True).stdout.strip()
    return state.get("code_id") == installed


def publish(change: str, branch: str, tag: str | None = None) -> str:
    """A new commit (``change`` appended to a source file, so the code id
    changes) on ``branch`` of origin; returns its hash."""
    git(f"checkout -q {branch}", WORK)
    sh("ana", f"cd {WORK} && echo '# {change}' >> fairy/utils/__init__.py",
       quiet=True)
    git(f"commit -qam '{change}'", WORK)
    if tag:
        git(f"tag {tag}", WORK)
    git(f"push -q --tags origin {branch}", WORK)
    return git("rev-parse HEAD", WORK)


ensure_talkers()
if not IDENTITY.is_file():
    step("setup")
    expect(setup_robot() == 0, "setup")

step("a checkout with an origin to update from")
sh("ana", f"rm -rf {ORIGIN} {WORK}", quiet=True)
# The sandbox copies the working tree in: commit what it holds, so this
# checkout is clean and update.sh is part of it.
git("checkout -q -B devel")
git("add -A")
git("commit -qm 'sandbox: this checkout' --allow-empty")
base = git("rev-parse HEAD")
git("tag -f 0.1.1")           # the "release" a main checkout starts from
git("branch -f main HEAD")
sh("ana", f"git clone -q --bare {REPO} {ORIGIN}", quiet=True)
git(f"remote set-url origin {ORIGIN}")
git("fetch -q --tags origin")
git("branch -q -u origin/devel devel")
sh("ana", f"git clone -q {ORIGIN} {WORK}", quiet=True)
newer = publish("sandbox: a newer devel commit", "devel")

step("--check sees the new commit; uncommitted changes are refused")
expect(update("--check").returncode == 10, "--check: an update is available")
sh("ana", f"cd {REPO} && echo '# local edit' >> fairy/__init__.py",
   quiet=True)
result = update("--yes")
expect(result.returncode == 1 and "aren't committed" in result.stderr,
       "a checkout with changes is refused")
git("checkout -q -- fairy/__init__.py")
expect(git("rev-parse HEAD") == base, "the refusal changed nothing")

step("a mission open between recordings, and a recording in progress")
status = interact("ana", "ros2 fairy mission_start",
                  {**BRIEFING, r"what is this mission trying to do\?":
                   "Update while a mission is open",
                   r"replace it\?": "y",
                   r"Include (them|it) in this new mission\?": "n"})
expect(status == 0, f"mission_start exited {status}")
interact("ana", "ros2 fairy mission_record", {}, interrupt_after=4)
wait_until_idle()
# A second recording, still running when the update starts.
# Popen, not sh(): sh() waits for the output pipes, which a background
# job keeps open.
subprocess.Popen(["sudo", "-u", "ana", "-H", "bash", "-lc",
                  "cd && ros2 fairy mission_record --yes"],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL)
for _ in range(60):
    state = json.loads((data_dir() / "watchdog.state").read_text())
    if state.get("state") == "RECORDING":
        break
    time.sleep(0.5)
expect(state.get("state") == "RECORDING", "the watchdog is recording")
# Stop it a little later, while update.sh is waiting.
subprocess.Popen(["bash", "-c", "sleep 8; pkill -INT -u ana -f "
                  "'ros2 fairy mission_record'"])

step("update on devel: waits for the recording, then updates")
result = update("--yes")
out = result.stdout
expect(result.returncode == 0, f"update.sh exited {result.returncode}")
expect("A recording is in progress" in out and "Done: updating now" in out,
       "it waited for the recording")
expect(git("rev-parse HEAD") == newer, "the checkout is at the new commit")
expect(installed_commit() == newer, "the installed package is the new one")
wait_until_idle()
expect(watchdog_runs_installed_code(), "the watchdog runs the new code")
expect("Already up to date" in update("--check").stdout,
       "--check: up to date now")

step("the open mission is saved whole after the restart")
status = interact("ana", "ros2 fairy mission_close --yes", {}, timeout=180)
expect(status == 0, f"mission_close exited {status}")
record = json.loads(sh("ana", "ros2 fairy list --limit 1 --json",
                       quiet=True).stdout)["missions"][0]
expect(record["bag_count"] == 2, f"both recordings saved "
       f"(got {record['bag_count']})")
result = sh("ana", "ros2 fairy verify 1", check=False, quiet=True)
expect(result.returncode == 0, "the mission verifies")
saved = json.loads((Path(record["archive_path"]) / "mission_record.json")
                   .read_text())
warnings = [w["plain_text"] for b in saved["bags"]
            for w in b["health_warnings"]]
expect(not any("ended unexpectedly" in w for w in warnings),
       f"no recording was cut off ({warnings})")

step("a checkout on main moves to the newest release, not past it")
git("checkout -q main")
git("branch -q -u origin/main main")
git("checkout -q main", WORK)
git(f"merge -q --ff-only {newer}", WORK)
git("push -q origin main", WORK)
release = publish("sandbox: release 0.1.2", "main", tag="0.1.2")
publish("sandbox: after the release", "main")
result = update("--yes")
expect(result.returncode == 0, f"update.sh exited {result.returncode}")
expect(git("rev-parse HEAD") == release, "main is at the tag 0.1.2")
expect("0.1.2" in result.stdout, "it names the release")
expect(installed_commit() == release, "the installed package is 0.1.2")
wait_until_idle()
expect(watchdog_runs_installed_code(), "the watchdog runs the new code")
sys.exit(finish())
