"""Copy exported bundles to cloud storage with rclone.

fairy holds no credentials and speaks to no cloud itself: the storage is
an rclone "remote" the user set up once with ``rclone config`` (S3, Google
Drive, OneDrive, Nextcloud, SFTP, ...). A destination is anything rclone
takes: ``remote:``, ``remote:some/folder`` or a local folder.

A bundle goes together with its ``.sha256`` file, in one ``rclone copy``:
rclone checks the size and, when the storage keeps one, a hash of every file
it copied. Before a local bundle is deleted, ``rclone check`` compares the
two copies again.
"""

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

INSTALL_HINT = ("install it with `sudo apt install rclone`, then add your "
                "storage with `rclone config`")

# `name:` at the start: a configured remote. `:backend:` (rclone's
# on-the-fly remotes) and plain paths aren't looked up.
_REMOTE_RE = re.compile(r"^([\w.+@ -]+):")
# The start of rclone's plain log lines: "2026/11/30 09:38:57 ERROR : ".
_LOG_PREFIX = re.compile(
    r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d\s+(?:[A-Z]+\s*:\s*)?")


class UploadError(Exception):
    """The upload didn't happen or can't be trusted, in plain words."""


@dataclass
class Uploaded:
    # Where the bundle is now, e.g. "lab-nas:fairy/heron/<mission>.zip".
    destination: str
    # How the copy was compared before the local one was deleted: "hash",
    # "size" (the storage keeps no hash rclone can compare), or "" (not
    # compared again: the local bundle was kept).
    checked_by: str = ""
    local_deleted: bool = False


def where(uploaded_to: str | None, how: str | None) -> str:
    """Where a bundle was uploaded, in words: "lab-nas:x/m.zip", or
    "lab NAS (marked by hand)" when it was only marked."""
    if not uploaded_to:
        return ""
    return f"{uploaded_to} (marked by hand)" if how == "marked" \
        else uploaded_to


def rclone() -> str | None:
    return shutil.which("rclone")


def remote_name(destination: str) -> str | None:
    """The configured remote a destination names, or None for a local
    folder or an on-the-fly remote."""
    match = _REMOTE_RE.match(destination)
    return match.group(1) if match else None


def joined(destination: str, name: str) -> str:
    """The destination of a file called ``name`` copied into it."""
    if destination.endswith((":", "/")):
        return destination + name
    return f"{destination}/{name}"


def _run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    exe = rclone()
    if exe is None:
        raise UploadError(f"rclone isn't installed: {INSTALL_HINT}.")
    return subprocess.run([exe, *args], text=True, **kwargs)


def remotes() -> list[str]:
    """The remotes this account's rclone knows, without the colon."""
    result = _run(["listremotes"], capture_output=True, timeout=30)
    if result.returncode != 0:
        raise UploadError(f"rclone couldn't list its remotes: "
                          f"{_last_line(result.stderr)}")
    return [line.strip().rstrip(":") for line in result.stdout.splitlines()
            if line.strip()]


def destination_problem(destination: str) -> str | None:
    """Why ``destination`` can't be uploaded to from this account, or None.

    Only looks: rclone is installed and knows the remote. Whether the
    storage accepts the files shows when they're copied."""
    if not destination.strip():
        return "The upload destination is empty."
    if rclone() is None:
        return f"rclone isn't installed: {INSTALL_HINT}."
    name = remote_name(destination)
    if name is None:
        return None
    try:
        known = remotes()
    except (UploadError, OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    if name not in known:
        have = ", ".join(known) if known else "none yet"
        return (f"rclone has no remote called {name!r} for this account "
                f"(it has: {have}). Add it with `rclone config`.")
    return None


def _last_line(text: str) -> str:
    """The last thing rclone said, for an error message."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return "no details"
    line = lines[-1]
    try:
        entry = json.loads(line)
    except ValueError:
        entry = None
    if isinstance(entry, dict):
        line = str(entry.get("msg", line))
    return _LOG_PREFIX.sub("", line.strip()).strip()


def _copy(files: list[Path], destination: str,
          progress: Callable[[int, int], None] | None) -> None:
    """``rclone copy`` the files (all in one folder) into destination,
    reporting (bytes done, bytes total) as it goes."""
    folder = files[0].parent
    listing = "".join(f.name + "\n" for f in files)
    exe = rclone()
    if exe is None:
        raise UploadError(f"rclone isn't installed: {INSTALL_HINT}.")
    process = subprocess.Popen(
        [exe, "copy", str(folder), destination, "--files-from-raw", "-",
         "--use-json-log", "--stats", "1s", "--stats-log-level", "NOTICE"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, text=True)
    assert process.stdin is not None and process.stderr is not None
    process.stdin.write(listing)
    process.stdin.close()
    said: list[str] = []
    for line in process.stderr:
        try:
            entry = json.loads(line)
        except ValueError:
            entry = None
        stats = entry.get("stats") if isinstance(entry, dict) else None
        if isinstance(stats, dict):
            if progress is not None:
                progress(int(stats.get("bytes") or 0),
                         int(stats.get("totalBytes") or 0))
            continue
        if line.strip():
            said.append(line)
    if process.wait() != 0:
        raise UploadError(f"rclone couldn't copy it: "
                          f"{_last_line(''.join(said))}")


def _check(files: list[Path], destination: str) -> str:
    """Compare the copies with ``rclone check``: "hash", or "size" when the
    storage keeps no hash rclone can compare. Raises UploadError when they
    differ."""
    result = _run(["check", str(files[0].parent), destination, "--one-way",
                   "--files-from-raw", "-"],
                  input="".join(f.name + "\n" for f in files),
                  capture_output=True, timeout=None)
    said = result.stdout + result.stderr
    if result.returncode != 0:
        raise UploadError(f"the uploaded copy doesn't match the bundle: "
                          f"{_last_line(said)}")
    lowered = said.lower()
    if "no common hash" in lowered or "not using a hash" in lowered:
        return "size"
    return "hash"


def upload(bundle: Path, destination: str, delete_local: bool = False,
           progress: Callable[[int, int], None] | None = None) -> Uploaded:
    """Copy a bundle and its .sha256 file into destination.

    With ``delete_local`` the copies are compared again (``rclone check``)
    and only then are the local files deleted."""
    checksum = bundle.with_name(bundle.name + ".sha256")
    files = [bundle] + ([checksum] if checksum.is_file() else [])
    _copy(files, destination, progress)
    done = Uploaded(destination=joined(destination, bundle.name))
    if delete_local:
        done.checked_by = _check(files, destination)
        for f in files:
            f.unlink(missing_ok=True)
        done.local_deleted = True
    return done
