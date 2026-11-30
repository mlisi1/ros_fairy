"""Uploading exported missions with the real rclone: refused before rclone
is installed; `setup --upload-to` installs rclone and hands over to
`rclone config`, which makes a local "cloud" (an alias remote);
`export --upload`, `upload --all --delete-local`, doctor as two
accounts, a remote rclone can't reach, and prune recording where the
bundle went."""

import json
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

USB = "/tmp/usb-upload"
STORE = "/home/ana/cloudstore"


def fairy(command: str, user: str = "ana") -> tuple[int, dict, str]:
    result = sh(user, f"ros2 fairy {command}", check=False, quiet=True)
    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    return result.returncode, data, " ".join(result.stdout.split())


ensure_talkers()
if not IDENTITY.is_file():
    step("setup")
    expect(setup_robot() == 0, "setup")
sh("ana", f"rm -rf {USB} {STORE}; mkdir -p {USB}", quiet=True)

step("two missions")
record_mission(goal="Upload: with export --upload", seconds=4)
record_mission(goal="Upload: uploaded later", seconds=4)
missions = json.loads(sh("ana", "ros2 fairy list --json", quiet=True)
                      .stdout)["missions"]
later, first = (m["mission_id"] for m in missions[:2])

step("no rclone yet: refused, nothing exported")
sh("ana", "sudo apt-get remove -y rclone >/dev/null 2>&1 || true",
   quiet=True)
code, _, out = fairy(f"export {first} -o {USB}/ --upload-to cloud:fairy")
expect(code == 1 and "rclone isn't installed" in out and
       "Nothing was exported" in out, f"exit {code}: {out}")
expect(sh("ana", f"ls {USB}", quiet=True).stdout.strip() == "",
       "no bundle written")
_, _, out = fairy("doctor")
expect("No upload destination" in out, "doctor: no destination yet")

step("setup --upload-to installs rclone, then runs rclone config")
sh("ana", f"mkdir -p {STORE}", quiet=True)
status = interact("ana", "ros2 fairy setup --upload-to cloud:fairy/heron", {
    r"Install it now": "y",
    r"Set it up now with `rclone config`": "y",
    r"s/q> ": ["n", "q"],          # rclone's menu: new remote, then quit
    r"name> ": "cloud",
    r"Storage> ": "alias",
    r"remote> ": STORE,
    r"Edit advanced config\?": "n",
    r"y/e/d> ": "y",
    r"Write this\?": "y",
}, timeout=300)
expect(status == 0, f"setup exited {status}")
print(sh("ana", "rclone version | head -1", quiet=True).stdout)
expect("cloud:" in sh("ana", "rclone listremotes", quiet=True).stdout,
       "ana's rclone has the remote")
_, _, out = fairy("setup --show")
expect("Uploads to cloud:fairy/heron" in out, "saved")

step("setup --upload-to: a typo refused, then saved")
code, _, out = fairy("setup --upload-to typo:fairy --yes")
expect(code == 1 and "no remote called 'typo'" in out, f"exit {code}: {out}")
code, _, out = fairy("setup --upload-to cloud:fairy/heron --yes")
expect(code == 0, f"exit {code}: {out}")
_, _, out = fairy("setup --show")
expect("Uploads to cloud:fairy/heron" in out, "setup --show has it")

step("doctor: ana has the remote, ben doesn't")
_, _, out = fairy("doctor")
expect("Upload destination set up" in out, "doctor as ana")
sh("ana", "sudo usermod -aG ros-fairy ben", quiet=True)
_, _, out = fairy("doctor", user="ben")
expect("Can't upload to cloud:fairy/heron" in out and "account ben" in out,
       "doctor as ben warns")

step("export --upload: bundle and checksum land in the cloud")
code, data, _ = fairy(f"export {first} -o {USB}/ --upload --json")
upload = data.get("upload") or {}
expect(code == 0 and upload.get("ok"), f"exit {code}: {data}")
name = data["bundle"].rsplit("/", 1)[-1]
expect(upload.get("destination") == f"cloud:fairy/heron/{name}",
       f"destination {upload.get('destination')}")
check = sh("ana", f"cd {STORE}/fairy/heron && sha256sum -c {name}.sha256",
           check=False, quiet=True)
expect(check.returncode == 0, f"the uploaded copy checks: {check.stdout}")
expect(sh("ana", f"test -f {USB}/{name}", check=False,
          quiet=True).returncode == 0, "the local bundle is kept")

step("upload --all --delete-local: only the one not uploaded")
fairy(f"export {later} -o {USB}/")
code, data, _ = fairy("upload --all --delete-local --json")
results = data.get("results") or []
expect(code == 0 and [r["mission_id"] for r in results] == [later],
       f"exit {code}: {data}")
expect(results and results[0].get("checked_by") == "hash" and
       results[0].get("local_deleted"), f"checked and deleted: {results}")
left = sh("ana", f"ls {USB}", quiet=True).stdout.split()
expect(left == [name, f"{name}.sha256"], f"local bundles left: {left}")
code, _, out = fairy("upload --all")
expect(code == 0 and "Nothing to upload" in out, out)

step("progress display with the real rclone (not --json)")
code, _, out = fairy(f"upload {first}")
expect(code == 0 and "Uploaded" in out, out)

step("a remote rclone can't reach")
sh("ana", "rclone config create broken sftp host=127.0.0.1 port=1 user=x "
          ">/dev/null", quiet=True)
code, data, _ = fairy(f"upload {first} --to broken:x --json")
error = data.get("error") or ""
expect(code == 1 and "couldn't copy" in error and "2026/" not in error,
       f"exit {code}: {error}")
print("   ", data.get("error"))

step("upload a bundle already deleted")
code, _, out = fairy(f"upload {later}")
expect(code == 1 and "isn't there any more" in out and
       "It was uploaded to cloud:fairy/heron" in out, out)

step("list and prune know where it went")
rows = json.loads(sh("ana", "ros2 fairy list --json", quiet=True)
                  .stdout)["missions"]
export = next(m["export"] for m in rows if m["mission_id"] == later)
expect(export["uploaded_to"].startswith("cloud:fairy/heron/"),
       f"list: {export}")
code, data, _ = fairy(f"prune {later} --by 'Ana Rossi' --yes --json")
expect(code == 0 and data.get("pruned") == 1, f"exit {code}: {data}")
code, _, out = fairy(f"verify {later}")
# The line may wrap inside verify's box.
expect(code == 0 and "uploaded to" in out and "cloud:fairy/heron/" in out,
       out)

step("--mark-only: a mission uploaded by hand")
record_mission(goal="Upload: by hand", seconds=4)
by_hand = json.loads(sh("ana", "ros2 fairy list --limit 1 --json",
                        quiet=True).stdout)["missions"][0]["mission_id"]
code, _, out = fairy(f"upload {by_hand} --mark-only --to 'lab NAS'")
expect(code == 1 and "never exported" in out, out)
fairy(f"export {by_hand} -o {USB}/")
waiting = json.loads(sh("ana", "ros2 fairy list --exported --not-uploaded "
                               "--json", quiet=True).stdout)["missions"]
expect([m["mission_id"] for m in waiting] == [by_hand],
       f"list --exported --not-uploaded: {waiting}")
sh("ana", f"rm {USB}/*", quiet=True)  # copied by hand, then deleted
code, data, _ = fairy(f"upload {by_hand} --mark-only --to 'lab NAS' --json")
expect(code == 0 and data.get("marked") == 1, f"exit {code}: {data}")
row = next(m for m in json.loads(sh("ana", "ros2 fairy list --json",
                                    quiet=True).stdout)["missions"]
           if m["mission_id"] == by_hand)
expect(row["export"]["uploaded_how"] == "marked" and
       row["export"]["uploaded_to"] == "lab NAS", f"{row['export']}")
screen = sh("ana", "ros2 fairy list", quiet=True).stdout
line = next(x for x in screen.splitlines() if by_hand in x)
expect("✓↑" in line, f"list shows ✓↑: {line}")
waiting = json.loads(sh("ana", "ros2 fairy list --exported --not-uploaded "
                               "--json", quiet=True).stdout)["missions"]
expect(waiting == [], "nothing waiting to be uploaded")
code, data, _ = fairy(f"prune {by_hand} --by 'Ana Rossi' --yes --json")
expect(code == 0 and data.get("pruned") == 1, f"exit {code}: {data}")
code, _, out = fairy(f"verify {by_hand}")
expect(code == 0 and "lab NAS (marked by hand)" in out, out)

sh("ana", "ros2 fairy setup --upload-to none --yes", quiet=True)
sys.exit(finish())
