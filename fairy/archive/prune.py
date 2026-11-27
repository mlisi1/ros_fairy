"""Remove a saved mission's recordings once a copy of them is checked.

What goes: the data files of each recording (``bags/<rec>/*.mcap``, ``.db3``,
``.zstd``…). What stays: everything else, each recording's metadata.yaml
included, and the recordings' checksums in the record, so the copy can
always be checked against them.

The rule: a recording is deleted only once a copy of those exact bytes was
read and checked, at that moment, somewhere other than the archive's disk:

- the copy is an exported bundle, found where the export record says it was
  written or where the operator points (``--bundle``);
- the bundle checks out (its .sha256 file, then everything ``verify``
  checks) and holds the same mission, with every recording file the
  archive's record lists, byte for byte (by sha256);
- it is on another disk than the archive.

``--force`` overrides what couldn't be checked: no bundle readable (the
export record is trusted instead) or a bundle on the same disk. It never
overrides what was checked and found wrong: a bundle that is damaged, holds
another mission or other recordings; nor a mission never exported, an
archive changed by hand, recordings without checksums.

Order, so a crash is never a mystery: the record saying the recordings were
pruned is written first (with the README, RO-Crate and checksums, crash-safe
as in archive/edit.py), then the files are deleted. Stopped in between,
``verify`` says so and pruning again finishes the deletion.
"""

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fairy import SCHEMA_VERSION
from fairy.archive import assembler, bundle, edit, index, locate, ro_crate
from fairy.archive.assembler import CHECKSUMS_FILE
from fairy.archive.edit import CRATE, README, RECORD
from fairy.manifest.schema import BagsPruned, MissionRecord
from fairy.utils import operators

BUNDLE_SUFFIXES = (".zip", ".tar", ".tar.gz", ".tar.zst")


@dataclass
class Copy:
    """The copy a mission's recordings are pruned against."""
    bundle: Path | None
    sha256: str | None
    verified: bool


@dataclass
class Plan:
    """What pruning one mission would do, and what stands in the way."""
    crate: Path
    mission_id: str
    created_at: datetime | None = None
    record: MissionRecord | None = None
    files: list[str] = field(default_factory=list)   # crate-relative
    size: int = 0
    copy: Copy | None = None
    # Can't go ahead, even with --force.
    problems: list[str] = field(default_factory=list)
    # --force may go ahead anyway (each one is then recorded).
    overridable: list[str] = field(default_factory=list)
    # Bundles looked at that didn't do, and why (for the operator).
    notes: list[str] = field(default_factory=list)
    # The record already says pruned; files were left by an interruption.
    finishing: bool = False
    # Already pruned, or nothing to remove.
    nothing_to_do: str | None = None


def data_files(record: MissionRecord) -> dict[str, str]:
    """Crate-relative path -> sha256 of every recording file that pruning
    removes (all but each recording's metadata.yaml)."""
    return {f"{bag.path.rstrip('/')}/{rel}": digest
            for bag in record.bags
            for rel, digest in bag.file_sha256.items()
            if not ro_crate.is_kept_bag_file(rel)}


def candidate_bundles(crate: Path, export: dict | None, given: list[Path],
                      single: bool) -> list[Path]:
    """Bundles that may hold this mission, best first: those the operator
    gave (a file: when it carries the mission's folder name, or only one
    mission is being pruned; a folder: the files in it named after the
    mission, as `export` names them), then where the export record says."""
    names = {crate.name + suffix for suffix in BUNDLE_SUFFIXES}
    found: list[Path] = []
    for path in given:
        if path.is_dir():
            found += [path / n for n in sorted(names) if (path / n).is_file()]
        elif path.is_file() and (single or path.name in names):
            found.append(path)
    if export and export.get("bundle_path"):
        found.append(Path(export["bundle_path"]))
    unique: list[Path] = []
    seen: set[str] = set()
    for path in found:
        key = str(path.resolve()) if path.exists() else str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def check_bundle(path: Path, record: MissionRecord,
                 advance: Callable[[int], None] = lambda n: None
                 ) -> tuple[str | None, str | None]:
    """``(problem, sha256 of the bundle)``: problem is None when the bundle
    checks out and holds every recording file of ``record``, byte for
    byte."""
    from fairy.subcommands.verify import FAIL, verify_tree
    try:
        tree = bundle.read_bundle(path, advance)
    except bundle.BundleError as exc:
        return f"{path} can't be read: {exc}", None
    except OSError as exc:
        return f"{path} can't be read: {exc.strerror or exc}", None
    if tree.unreadable:
        return (f"{path} has files that can't be read: "
                f"{', '.join(tree.unreadable[:5])}"), tree.digest
    sidecar = path.with_name(path.name + ".sha256")
    try:
        listed = sidecar.read_text(errors="replace").split()
    except OSError:
        listed = []
    if listed and listed[0].lower() != tree.digest:
        return f"{path} doesn't match its checksum file", tree.digest
    failed = [c["title"] for c in verify_tree(tree) if c["status"] == FAIL]
    if failed:
        return f"{path} fails its checks: {'; '.join(failed)}", tree.digest
    try:
        theirs, _ = locate.record_from_bytes(
            tree.read_bytes(RECORD), path)
    except (locate.LocateError, FileNotFoundError):
        return f"{path} has no readable mission record", tree.digest
    if theirs.identity.mission_id != record.identity.mission_id:
        return (f"{path} holds another mission "
                f"({theirs.identity.mission_id})"), tree.digest
    differ = [rel for rel, digest in data_files(record).items()
              if tree.sha256(rel) != digest]
    if differ:
        return (f"{path} doesn't hold the same recordings (missing or "
                f"different: {', '.join(differ[:5])}"
                f"{'…' if len(differ) > 5 else ''})"), tree.digest
    return None, tree.digest


def _same_disk(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_dev == b.stat().st_dev
    except OSError:
        return False


def plan(crate: Path, export: dict | None, given: list[Path], single: bool,
         progress: Callable[[Path], Callable[[int], None]] | None = None
         ) -> Plan:
    """Check everything pruning ``crate`` depends on; changes nothing.
    ``progress(bundle)`` gives the advance callback for reading a bundle."""
    result = Plan(crate=crate, mission_id=crate.name)
    if edit.interrupted(crate):
        result.problems.append(
            "an edit of its briefing was interrupted: run `ros2 fairy "
            "mission_edit` on it to finish or undo it first")
        return result
    try:
        record = edit.load(crate)
    except edit.EditError as exc:
        result.problems.append(str(exc))
        return result
    result.record = record
    result.mission_id = record.identity.mission_id
    result.created_at = record.identity.created_at
    files = data_files(record)
    present = [rel for rel in files if (crate / rel).is_file()]
    result.files = present
    result.size = sum((crate / rel).stat().st_size for rel in present)

    if record.provenance.bags_pruned is not None:
        if present:
            # Interrupted after the record was written: finish deleting.
            result.finishing = True
        else:
            result.nothing_to_do = "already pruned"
        return result
    if not record.bags:
        result.nothing_to_do = "it has no recordings"
        return result
    unchecked = [b.path for b in record.bags if not b.file_sha256]
    if unchecked:
        result.problems.append(
            "no checksums were recorded for its recordings (saved before "
            "1.0): there is nothing to check a copy against")
        return result
    if not present:
        result.nothing_to_do = "its recording files aren't here"
        return result
    differ = edit.changed_by_hand(crate)
    if differ:
        result.problems.append(
            f"the archive was changed after it was saved ({', '.join(differ)}"
            "): `ros2 fairy verify` shows what")
        return result

    on_same_disk: Copy | None = None
    bad_copy = False
    for path in candidate_bundles(crate, export, given, single):
        if not path.exists():
            result.notes.append(f"{path} isn't there any more")
            continue
        advance = progress(path) if progress else (lambda n: None)
        problem, digest = check_bundle(path, record, advance)
        if problem:
            result.notes.append(problem)
            bad_copy = True
            continue
        if _same_disk(path, crate):
            on_same_disk = on_same_disk or Copy(path, digest, True)
            result.notes.append(f"{path} checks out, but is on the same "
                                "disk as the archive")
            continue
        result.copy = Copy(path, digest, True)
        return result

    if on_same_disk is not None:
        result.copy = on_same_disk
        result.overridable.append(
            "the only checked copy is on the same disk as the archive: one "
            "disk failure would lose both")
        return result
    if bad_copy:
        result.problems.append(
            "the copy found doesn't check out (see above): export the "
            "mission again")
        return result
    if export:
        when = export.get("exported_at", "")
        try:
            when = datetime.fromisoformat(when).astimezone().strftime(
                "%d %B %Y")
        except ValueError:
            pass
        result.copy = Copy(Path(export["bundle_path"]), export.get("sha256"),
                           False)
        result.overridable.append(
            f"no copy could be read to check it; the export record says one "
            f"was written to {export['bundle_path']} on {when} (point to it "
            "with --bundle)")
        return result
    result.problems.append("it was never exported, and no bundle of it was "
                           "found: export it first")
    return result


def _remove(paths: list[Path]) -> None:
    """Delete the files: as root directly, otherwise through sudo, so the
    system's auth log keeps the command next to the account."""
    if not paths:
        return
    if os.geteuid() == 0:
        for path in paths:
            path.unlink(missing_ok=True)
        return
    sudo = shutil.which("sudo")
    if sudo is None:
        raise OSError("deleting the recordings needs sudo, which isn't "
                      "available here")
    subprocess.run([sudo, "rm", "-f", "--", *map(str, paths)], check=True)


def _inside_bags(crate: Path, rel: str) -> Path:
    """The file, refusing any path that would leave the crate's bags/."""
    target = crate / rel
    root = (crate / "bags").resolve()
    if not target.parent.resolve().is_relative_to(root) or \
            Path(rel).name in ("", ".", ".."):
        raise OSError(f"refusing to delete {target}: it isn't inside "
                      f"{crate / 'bags'}")
    return target


def apply(p: Plan, by: str, forced: list[str],
          remove: Callable[[list[Path]], None] = _remove) -> int:
    """Prune one planned mission: record it, then delete the files.
    Returns the bytes freed."""
    assert p.record is not None
    crate = p.crate
    targets = [_inside_bags(crate, rel) for rel in p.files]
    if not p.finishing:
        assert p.copy is not None
        edit.finish_interrupted(crate)
        record = p.record
        old = record.model_copy(deep=True)
        record.provenance.bags_pruned = BagsPruned(
            at=datetime.now(timezone.utc), account=operators.invoking_user(),
            by=by,
            bundle_path=str(p.copy.bundle) if p.copy.bundle else None,
            bundle_sha256=p.copy.sha256, bundle_verified=p.copy.verified,
            forced=forced, files=p.files, freed_bytes=p.size)
        record.schema_version = SCHEMA_VERSION
        record.provenance.schema_version = SCHEMA_VERSION
        readme = assembler._render_readme(
            record, edit._saved_warnings((crate / README).read_text(), old))
        crate_doc = edit._patch_crate(
            json.loads((crate / CRATE).read_text()), ro_crate.build(old),
            ro_crate.build(record))
        texts: dict[str, Any] = {
            RECORD: json.dumps(record.model_dump(mode="json"), indent=2)
            + "\n",
            README: readme,
            CRATE: json.dumps(crate_doc, indent=2, ensure_ascii=False) + "\n",
        }
        sums = crate / CHECKSUMS_FILE
        if sums.is_file():
            texts[CHECKSUMS_FILE] = edit._updated_checksums(sums.read_text(),
                                                            texts)
        edit._write_together(crate, texts)
        index.insert(record, crate)
    remove(targets)
    return p.size
