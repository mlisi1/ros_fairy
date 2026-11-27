"""`ros2 fairy export` with several missions named at once, and
`--yesterday`: two real missions exported in one command into a folder,
each with a sidecar that `sha256sum -c` accepts; a mission named twice is
exported once; an unknown one stops the command before anything is
written; `--yesterday` exports none of today's missions."""

import json
import sys

from fairy_sandbox import (
    IDENTITY,
    ensure_talkers,
    expect,
    finish,
    record_mission,
    setup_robot,
    sh,
    step,
)

OUT = "/home/ana/several"


def export(options: str) -> tuple[int, dict]:
    result = sh("ana", f"ros2 fairy export {options} --json", check=False,
                quiet=True)
    return result.returncode, json.loads(result.stdout or "{}")


ensure_talkers()
if not IDENTITY.is_file():
    step("setup")
    expect(setup_robot() == 0, "setup")
sh("ana", f"rm -rf {OUT}", quiet=True)

step("two missions to export")
record_mission(goal="Export several: first", seconds=4)
record_mission(goal="Export several: second", seconds=4)
missions = json.loads(sh("ana", "ros2 fairy list --json", quiet=True)
                      .stdout)["missions"]
newest, older = missions[0]["mission_id"], missions[1]["mission_id"]

step("export 2 <newest ID> 1: both, in the order given, the newest once")
code, data = export(f"2 {newest} 1 -o {OUT}")
expect(code == 0 and data.get("exported") == 2 and data.get("failed") == 0,
       f"exit {code}: exported {data.get('exported')}, "
       f"failed {data.get('failed')}")
expect([r["mission_id"] for r in data.get("results", [])] == [older, newest],
       "older first, as named")
for r in data.get("results", []):
    name = r["bundle"].rsplit("/", 1)[-1]
    result = sh("ana", f"cd {OUT} && sha256sum -c {name}.sha256",
                check=False, quiet=True)
    expect(result.returncode == 0, f"sha256sum -c {name}.sha256")

step("an unknown mission among them: nothing is written")
sh("ana", f"rm -rf {OUT}", quiet=True)
code, data = export(f"1 m-nope -o {OUT}")
expect(code == 1 and "Nothing was exported" in data.get("error", ""),
       f"exit {code}: {data.get('error')}")
expect(sh("ana", f"test -e {OUT}", check=False, quiet=True).returncode != 0,
       f"{OUT} wasn't created")

step("a bundle file name for two missions is refused")
code, data = export(f"1 2 -o {OUT}/both.zip")
expect(code == 1 and "must be a directory" in data.get("error", ""),
       f"exit {code}: {data.get('error')}")

step("--yesterday leaves today's missions alone")
code, data = export(f"--yesterday -o {OUT}")
expect(code == 0 and data.get("exported") == 0,
       f"exit {code}: exported {data.get('exported')}")
sys.exit(finish())
