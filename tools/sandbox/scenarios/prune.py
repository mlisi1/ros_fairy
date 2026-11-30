"""`ros2 fairy prune` on real missions: the recordings go once a mission
was exported, even after the bundle was deleted (it's usually uploaded
elsewhere); several missions in one go; the name is asked; the deletion
goes through sudo and its log; the mission still verifies, and `list`,
`export` and `repair` know it was pruned. Then `mission_delete` with
several IDs."""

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
sh("ana", f"rm -rf {USB}", quiet=True)

step("three missions")
record_mission(goal="Prune: uploaded, bundle deleted", seconds=4)
record_mission(goal="Prune: still on the stick", seconds=4)
record_mission(goal="Prune: never exported", seconds=4)
missions = json.loads(sh("ana", "ros2 fairy list --json", quiet=True)
                      .stdout)["missions"]
never, second, kept = (m["mission_id"] for m in missions[:3])

step("list --reverse: the oldest first, and last on screen")
oldest = json.loads(sh("ana", "ros2 fairy list --reverse --limit 1 --json",
                       quiet=True).stdout)["missions"]
picked = [m["mission_id"] for m in oldest]
expect(picked == [kept], f"--reverse --limit 1 picks the older mission "
       f"(got {picked})")
screen = sh("ana", "ros2 fairy list --reverse --all", quiet=True).stdout
expect(screen.index(never) < screen.index(kept), "the oldest is printed last")

step("never exported: refused")
code, data = prune(f"{never} --by 'Ana Rossi'")
skipped = (data.get("skipped") or [{}])[0]
expect(code == 1 and "never exported" in " ".join(skipped.get("problems",
                                                              [])),
       f"exit {code}: {skipped.get('problems')}")

step("exported, then the bundle deleted: --dry-run first")
sh("ana", f"ros2 fairy export {kept} {second} -o {USB}/", quiet=True)
folder = next(m["archive_path"] for m in missions
              if m["mission_id"] == kept).rstrip("/").rsplit("/", 1)[-1]
sh("ana", f"rm {USB}/{folder}.zip {USB}/{folder}.zip.sha256", quiet=True)
code, data = prune(f"{kept} {second} --dry-run")
expect(code == 0 and data.get("would_prune") == 2,
       f"exit {code}: would prune {data.get('would_prune')}")
expect(data_files(kept), "a dry run changes nothing")

step("an operator without sudo: nothing changes")
sh("ana", "sudo usermod -aG ros-fairy ben", quiet=True)
code, data = prune(f"{kept} --by 'Ben'", user="ben")
expect(code == 1 and "sudo" in data.get("error", ""),
       f"exit {code}: {data.get('error')}")
expect(data_files(kept), "the recordings are still there")

step("prune both at once, answering the questions")
status = interact("ana", f"ros2 fairy prune {kept} {second}",
                  {r"Your full name": "Ana Rossi",
                   r"Delete the recordings of 2 mission": "y"})
expect(status == 0, f"prune exited {status}")
expect(data_files(kept) == [] and data_files(second) == [],
       "the data files are gone")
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
expect(sorted(m["mission_id"] for m in json.loads(result.stdout)
              ["missions"]) == sorted([kept, second]),
       "list --pruned shows them")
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

step("mission_delete with two IDs")
status = interact("ana", f"ros2 fairy mission_delete {second} {never}",
                  {r"Delete these 2 missions": "y",
                   r"to confirm": "I understand: flames and fire"})
expect(status == 0, f"mission_delete exited {status}")
left = [m["mission_id"] for m in json.loads(
    sh("ana", "ros2 fairy list --all --json", quiet=True).stdout)["missions"]]
expect(second not in left and never not in left and kept in left,
       f"both gone, the other kept (left: {left})")
sys.exit(finish())
