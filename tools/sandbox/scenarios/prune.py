"""`ros2 fairy prune` on real missions: the recordings go only against a
copy checked on another disk (/tmp is a tmpfs here, standing in for a USB
stick; the home folder is on the archive's disk); the name is asked; the
deletion goes through sudo and its log; the mission still verifies, and
`list`, `export` and `repair` know it was pruned."""

import json
import subprocess
import sys

from fairy_sandbox import (
    IDENTITY,
    ensure_talkers,
    expect,
    finish,
    interact,
    record_mission,
    setup_robot,
    sh,
    step,
)

USB = "/tmp/usb"
SAME_DISK = "/home/ana/share"


def prune(options: str, user: str = "ana") -> tuple[int, dict]:
    result = sh(user, f"ros2 fairy prune {options} --json", check=False,
                quiet=True)
    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        data = {"_stdout": result.stdout}
    return result.returncode, data


def data_files(mission: str) -> list[str]:
    folder = sh("ana", "ros2 fairy list --all --json", quiet=True)
    path = next(m["archive_path"] for m in json.loads(folder.stdout)
                ["missions"] if m["mission_id"] == mission)
    out = sh("ana", f"find {path}/bags -type f ! -name metadata.yaml",
             quiet=True).stdout
    return out.split()


ensure_talkers()
if not IDENTITY.is_file():
    step("setup")
    expect(setup_robot() == 0, "setup")
sh("ana", f"rm -rf {USB} {SAME_DISK}", quiet=True)

step("two missions")
record_mission(goal="Prune: kept elsewhere", seconds=4)
record_mission(goal="Prune: never exported", seconds=4)
missions = json.loads(sh("ana", "ros2 fairy list --json", quiet=True)
                      .stdout)["missions"]
never, kept = missions[0]["mission_id"], missions[1]["mission_id"]

step("list --reverse: the oldest first, and last on screen")
oldest = json.loads(sh("ana", "ros2 fairy list --reverse --limit 1 --json",
                       quiet=True).stdout)["missions"]
picked = [m["mission_id"] for m in oldest]
expect(picked == [kept], f"--reverse --limit 1 picks the older mission "
       f"(got {picked})")
screen = sh("ana", "ros2 fairy list --reverse --all", quiet=True).stdout
expect(screen.index(never) < screen.index(kept), "the oldest is printed last")

step("a copy on the archive's own disk isn't enough")
sh("ana", f"ros2 fairy export {kept} -o {SAME_DISK}/", quiet=True)
code, data = prune(f"{kept} --by 'Ana Rossi'")
skipped = (data.get("skipped") or [{}])[0]
expect(code == 1 and "same disk" in " ".join(skipped.get("overridable", [])),
       f"exit {code}: {skipped.get('overridable')}")
expect(data_files(kept), "the recordings are still there")

step("never exported: not even with --force")
code, data = prune(f"{never} --by 'Ana Rossi' --force")
skipped = (data.get("skipped") or [{}])[0]
expect(code == 1 and "never exported" in " ".join(skipped.get("problems",
                                                              [])),
       f"exit {code}: {skipped.get('problems')}")

step("a copy on another disk: --dry-run first")
sh("ana", f"ros2 fairy export {kept} -o {USB}/", quiet=True)
code, data = prune(f"{kept} --dry-run")
expect(code == 0 and data.get("would_prune") == 1,
       f"exit {code}: would prune {data.get('would_prune')}")
expect(data_files(kept), "a dry run changes nothing")

step("an operator without sudo: nothing changes")
sh("ana", "sudo usermod -aG ros-fairy ben", quiet=True)
code, data = prune(f"{kept} --by 'Ben' --bundle {USB}", user="ben")
expect(code == 1 and "sudo" in data.get("error", ""),
       f"exit {code}: {data.get('error')}")
expect(data_files(kept), "the recordings are still there")

step("prune it, answering the questions")
status = interact("ana", f"ros2 fairy prune {kept}",
                  {r"Your full name": "Ana Rossi",
                   r"Delete the recordings of 1 mission": "y"})
expect(status == 0, f"prune exited {status}")
expect(data_files(kept) == [], "the data files are gone")
result = sh("ana", f"ros2 fairy verify {kept}", check=False, quiet=True)
print(result.stdout)
expect(result.returncode == 0, "the mission still verifies")
expect("Recordings pruned on" in result.stdout and "Ana Rossi" in
       result.stdout, "verify says when and by whom")
log = subprocess.run(["journalctl", "_COMM=sudo", "--no-pager", "-o", "cat"],
                     capture_output=True, text=True).stdout
expect(any("rm -f --" in line and "/bags/" in line and "ana" in line
           for line in log.splitlines()),
       "sudo's log has the deletion, with the account")

step("list, export and repair know")
result = sh("ana", "ros2 fairy list --pruned --json", quiet=True)
expect([m["mission_id"] for m in json.loads(result.stdout)["missions"]]
       == [kept], "list --pruned shows it")
expect("pruned" in sh("ana", "ros2 fairy list", quiet=True).stdout,
       "list marks it")
result = sh("ana", f"ros2 fairy export {kept} -o {USB}/again/", check=False,
            quiet=True)
expect(result.returncode == 1 and "no complete mission" in
       " ".join(result.stdout.split()), "export refuses it")
result = sh("ana", f"ros2 fairy repair {kept}", check=False, quiet=True)
expect(result.returncode == 1 and "pruned" in result.stdout,
       "repair refuses it")
code, data = prune(f"{kept} --by 'Ana Rossi'")
expect(code == 0 and data.get("pruned") == 0, "pruning again does nothing")
sys.exit(finish())
