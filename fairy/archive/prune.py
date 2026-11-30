"""Remove a saved mission's recordings once it has been exported.

What goes: the data files of each recording (``bags/<rec>/*.mcap``, ``.db3``,
``.zstd``…). What stays: everything else, each recording's metadata.yaml
included, and the recordings' checksums in the record, so a copy can
always be checked against them.

The rule: a mission is pruned once it was exported (the index holds an
export record for it). The bundle isn't looked for: exported missions are
usually uploaded elsewhere and the bundle deleted. An export record is
forgotten when the mission is edited, so it always names a bundle of the
mission as it is now. Never pruned: a mission never exported, an archive
changed by hand since it was saved, recordings without checksums (saved
before 1.0: there is no list of their files).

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
from fairy.archive import assembler, edit, index, ro_crate
from fairy.archive.assembler import CHECKSUMS_FILE
from fairy.archive.edit import CRATE, README, RECORD
from fairy.manifest.schema import BagsPruned, MissionRecord
from fairy.utils import operators


@dataclass
class Plan:
    """What pruning one mission would do, and what stands in the way."""
    crate: Path
    mission_id: str
    created_at: datetime | None = None
    record: MissionRecord | None = None
    files: list[str] = field(default_factory=list)   # crate-relative
    size: int = 0
    # The export record (exported_at, bundle_path, format, sha256).
    export: dict | None = None
    # Why it can't be pruned.
    problems: list[str] = field(default_factory=list)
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


def plan(crate: Path, export: dict | None) -> Plan:
    """Check everything pruning ``crate`` depends on; changes nothing.
    ``export`` is the mission's export record from the index, if any."""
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
            "1.0): there is no list of their files to delete, nor anything "
            "to check a copy against later")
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

    if not export:
        result.problems.append("it was never exported: export it first")
        return result
    result.export = export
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


def apply(p: Plan, by: str,
          remove: Callable[[list[Path]], None] = _remove) -> int:
    """Prune one planned mission: record it, then delete the files.
    Returns the bytes freed."""
    assert p.record is not None
    crate = p.crate
    targets = [_inside_bags(crate, rel) for rel in p.files]
    if not p.finishing:
        assert p.export is not None
        edit.finish_interrupted(crate)
        record = p.record
        old = record.model_copy(deep=True)
        record.provenance.bags_pruned = BagsPruned(
            at=datetime.now(timezone.utc), account=operators.invoking_user(),
            by=by,
            exported_at=p.export.get("exported_at"),
            bundle_path=p.export.get("bundle_path"),
            bundle_sha256=p.export.get("sha256"),
            uploaded_to=p.export.get("uploaded_to"),
            uploaded_how=p.export.get("uploaded_how"), bundle_verified=False,
            files=p.files, freed_bytes=p.size)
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
