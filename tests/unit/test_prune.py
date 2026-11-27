"""ros2 fairy prune: recordings go only against a checked copy, and the
mission stays whole and verifiable without them."""

import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from rich.console import Console

from fairy.archive import edit, index, locate
from fairy.archive import prune as pruning
from fairy.subcommands import export, prune, repair, verify
from tests.unit.test_subcommands import _make_archive


def _console():
    return Console(file=io.StringIO(), width=200, force_terminal=False)


def _text(console) -> str:
    return " ".join(console.file.getvalue().split())


@pytest.fixture
def other_disk(monkeypatch):
    """Every bundle counts as on another disk (tmp_path is one disk)."""
    monkeypatch.setattr(pruning, "_same_disk", lambda a, b: False)


@pytest.fixture(autouse=True)
def no_sudo(monkeypatch):
    """Delete directly instead of through sudo."""
    monkeypatch.setattr(prune, "_have_sudo", lambda console: True)

    def unlink(paths):
        for p in paths:
            p.unlink()
    monkeypatch.setattr(pruning, "_remove", unlink)
    # apply() took _remove as a default argument when it was defined.
    monkeypatch.setattr(pruning.apply, "__defaults__", (unlink,))


def _export(crate, share: Path) -> Path:
    share.mkdir(exist_ok=True)
    args = SimpleNamespace(mission=str(crate), output=str(share) + "/",
                           format="zip", force=False, json=False)
    assert export.run(args, console=_console()) == 0
    return share / f"{crate.name}.zip"


def _args(**overrides):
    base = dict(mission=[], older_than=None, bundle=None, force=False,
                dry_run=False, by="Ana Rossi", yes=True, json=True)
    base.update(overrides)
    return SimpleNamespace(**base)


def _data_files(crate) -> list[Path]:
    return [p for p in (crate / "bags").rglob("*")
            if p.is_file() and p.name != "metadata.yaml"]


def _run(capsys, **overrides) -> tuple[int, dict]:
    code = prune.run(_args(**overrides), console=_console())
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip() else {}


def _fails(crate) -> list[str]:
    return [c["title"] for c in verify.verify_archive(crate)
            if c["status"] == verify.FAIL]


def test_prune_keeps_everything_but_the_recordings(fairy_dirs, tmp_path,
                                                   other_disk, capsys):
    crate = _make_archive(fairy_dirs)
    bundle = _export(crate, tmp_path / "usb")
    size = sum(p.stat().st_size for p in _data_files(crate))
    assert size > 0

    code, data = _run(capsys, mission=[str(crate)])
    assert code == 0 and data["pruned"] == 1
    assert data["freed_bytes"] == size
    assert _data_files(crate) == []
    assert list((crate / "bags").rglob("metadata.yaml"))
    record = locate.load_record(crate)
    pruned = record.provenance.bags_pruned
    assert pruned.by == "Ana Rossi" and pruned.bundle_verified
    assert pruned.bundle_path == str(bundle) and not pruned.forced
    assert pruned.freed_bytes == size and pruned.files
    assert record.schema_version == "1.4"
    # Still a whole mission: checksums, RO-Crate references, README.
    assert edit.changed_by_hand(crate) == []
    assert _fails(crate) == []
    titles = [c["title"] for c in verify.verify_archive(crate)]
    assert any(t.startswith("Recordings pruned on") for t in titles)
    assert "Recordings removed" in (crate / "README.md").read_text()
    graph = json.loads((crate / "ro-crate-metadata.json").read_text())
    ids = {e["@id"] for e in graph["@graph"]}
    assert not any(i.endswith((".mcap", ".db3")) for i in ids)
    # The list knows.
    rows, _ = index.query(pruned=True, limit=None)
    assert [r["mission_id"] for r in rows] == [record.identity.mission_id]
    assert index.query(pruned=False, limit=None)[1] == 0


def test_same_disk_needs_force_and_is_recorded(fairy_dirs, tmp_path,
                                               capsys):
    crate = _make_archive(fairy_dirs)
    _export(crate, tmp_path / "share")
    code, data = _run(capsys, mission=[str(crate)])
    assert code == 1 and data["pruned"] == 0
    assert "same disk" in data["skipped"][0]["overridable"][0]
    assert _data_files(crate)

    code, data = _run(capsys, mission=[str(crate)], force=True)
    assert code == 0 and data["pruned"] == 1
    pruned = locate.load_record(crate).provenance.bags_pruned
    assert pruned.bundle_verified and "same disk" in pruned.forced[0]
    statuses = {c["title"]: c["status"]
                for c in verify.verify_archive(crate)}
    assert any(s == verify.WARN and "--force" in t
               for t, s in statuses.items())


def test_a_moved_bundle_is_found_with_bundle(fairy_dirs, tmp_path,
                                             other_disk, capsys):
    crate = _make_archive(fairy_dirs)
    bundle = _export(crate, tmp_path / "share")
    moved = tmp_path / "nas"
    moved.mkdir()
    bundle.rename(moved / bundle.name)
    (bundle.parent / f"{bundle.name}.sha256").rename(
        moved / f"{bundle.name}.sha256")

    code, data = _run(capsys, mission=[str(crate)])
    assert code == 1 and "export record says" in \
        data["skipped"][0]["overridable"][0]
    code, data = _run(capsys, mission=[str(crate)], bundle=[str(moved)])
    assert code == 0 and data["pruned"] == 1
    assert locate.load_record(crate).provenance.bags_pruned.bundle_path == \
        str(moved / bundle.name)


def test_force_trusts_the_export_record_when_nothing_can_be_read(
        fairy_dirs, tmp_path, other_disk, capsys):
    crate = _make_archive(fairy_dirs)
    bundle = _export(crate, tmp_path / "share")
    bundle.unlink()
    code, data = _run(capsys, mission=[str(crate)], force=True)
    assert code == 0 and data["pruned"] == 1
    pruned = locate.load_record(crate).provenance.bags_pruned
    assert not pruned.bundle_verified and pruned.forced
    assert pruned.bundle_path == str(bundle)


def test_a_damaged_copy_is_never_overridden(fairy_dirs, tmp_path,
                                            other_disk, capsys):
    crate = _make_archive(fairy_dirs)
    bundle = _export(crate, tmp_path / "share")
    data_bytes = bytearray(bundle.read_bytes())
    data_bytes[len(data_bytes) // 2] ^= 0xFF
    bundle.write_bytes(bytes(data_bytes))
    code, data = _run(capsys, mission=[str(crate)], force=True)
    assert code == 1 and data["pruned"] == 0
    assert data["skipped"][0]["problems"]
    assert _data_files(crate)


def test_another_missions_bundle_is_refused(fairy_dirs, tmp_path,
                                            other_disk, capsys):
    crate = _make_archive(fairy_dirs, created_at="2026-06-10T09:00:00+00:00")
    other = _make_archive(fairy_dirs, created_at="2026-06-11T09:00:00+00:00")
    wrong = _export(other, tmp_path / "share")
    code, data = _run(capsys, mission=[str(crate)], bundle=[str(wrong)],
                      force=True)
    assert code == 1
    skipped = data["skipped"][0]
    assert any("another mission" in n for n in skipped["notes"])
    assert _data_files(crate)


def test_never_exported_is_never_pruned(fairy_dirs, capsys):
    crate = _make_archive(fairy_dirs)
    code, data = _run(capsys, mission=[str(crate)], force=True)
    assert code == 1
    assert "never exported" in data["skipped"][0]["problems"][0]
    assert _data_files(crate)


def test_dry_run_changes_nothing(fairy_dirs, tmp_path, other_disk, capsys):
    crate = _make_archive(fairy_dirs)
    _export(crate, tmp_path / "usb")
    before = (crate / "mission_record.json").read_text()
    code, data = _run(capsys, mission=[str(crate)], dry_run=True, by=None)
    assert code == 0 and data["would_prune"] == 1
    assert (crate / "mission_record.json").read_text() == before
    assert _data_files(crate)


def test_the_name_is_always_asked(fairy_dirs, tmp_path, other_disk, capsys,
                                  monkeypatch):
    crate = _make_archive(fairy_dirs)
    _export(crate, tmp_path / "usb")
    # No terminal, no --by: refused before anything.
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    code, data = _run(capsys, mission=[str(crate)], by=None)
    assert code == 2 and "--by" in data["error"]

    # A terminal: asked, then confirmed (default no).
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    console = _console()
    with mock.patch.object(prune.Prompt, "ask",
                           side_effect=["", "Ana Rossi"]) as ask, \
            mock.patch("rich.prompt.Confirm.ask", return_value=True) as ok:
        assert prune.run(_args(mission=[str(crate)], by=None, yes=False,
                               json=False), console=console) == 0
    assert ask.call_count == 2  # an empty answer is asked again
    assert ok.call_args.kwargs["default"] is False
    assert locate.load_record(crate).provenance.bags_pruned.by == "Ana Rossi"


def test_declining_changes_nothing(fairy_dirs, tmp_path, other_disk):
    crate = _make_archive(fairy_dirs)
    _export(crate, tmp_path / "usb")
    with mock.patch("rich.prompt.Confirm.ask", return_value=False):
        assert prune.run(_args(mission=[str(crate)], yes=False, json=False),
                         console=_console()) == 0
    assert locate.load_record(crate).provenance.bags_pruned is None
    assert _data_files(crate)


def test_force_warns(fairy_dirs, tmp_path):
    crate = _make_archive(fairy_dirs)
    _export(crate, tmp_path / "share")  # same disk
    console = _console()
    assert prune.run(_args(mission=[str(crate)], force=True, json=False),
                     console=console) == 0
    assert "Warning — --force" in _text(console)
    assert "gone for good" in _text(console)


def test_an_interrupted_prune_is_finished(fairy_dirs, tmp_path, other_disk,
                                          capsys):
    crate = _make_archive(fairy_dirs)
    _export(crate, tmp_path / "usb")
    plan = pruning.plan(crate, index.query(limit=None)[0][0]["export"], [],
                        single=True)

    def crash(paths):
        raise subprocess.CalledProcessError(1, "rm")
    with pytest.raises(subprocess.CalledProcessError):
        pruning.apply(plan, "Ana Rossi", [], remove=crash)
    assert locate.load_record(crate).provenance.bags_pruned is not None
    assert _data_files(crate)
    checks = verify.verify_archive(crate)
    assert any("still here" in c["title"] for c in checks)
    assert _fails(crate) == []

    code, data = _run(capsys, mission=[str(crate)])
    assert code == 0 and data["pruned"] == 1
    assert _data_files(crate) == []


def test_older_than_selects_by_age(fairy_dirs, tmp_path, other_disk, capsys):
    old = _make_archive(fairy_dirs, created_at="2020-01-01T09:00:00+00:00")
    from datetime import datetime, timezone
    new = _make_archive(fairy_dirs,
                        created_at=datetime.now(timezone.utc).isoformat())
    _export(old, tmp_path / "usb")
    _export(new, tmp_path / "usb")
    code, data = _run(capsys, older_than=30)
    assert code == 0 and data["pruned"] == 1
    assert data["results"][0]["archive"] == str(old)
    assert _data_files(new)
    # Again: the old one is already pruned, nothing else is old enough.
    code, data = _run(capsys, older_than=30)
    assert code == 0 and data["pruned"] == 0


@pytest.mark.parametrize("overrides, says", [
    (dict(), "one of the two"),
    (dict(mission=["1"], older_than=3), "one of the two"),
    (dict(older_than=-1), "0 or more"),
    (dict(mission=["1"], bundle=["/nowhere/x.zip"]), "doesn't exist"),
])
def test_wrong_uses(fairy_dirs, capsys, overrides, says):
    code, data = _run(capsys, **overrides)
    assert code != 0 and says in data["error"]


def test_pruned_missions_cant_be_exported_or_repaired(fairy_dirs, tmp_path,
                                                     other_disk, capsys):
    crate = _make_archive(fairy_dirs)
    _export(crate, tmp_path / "usb")
    assert _run(capsys, mission=[str(crate)])[0] == 0
    console = _console()
    args = SimpleNamespace(mission=str(crate), output=str(tmp_path / "again"),
                           format="zip", force=True, json=False)
    assert export.run(args, console=console) == 1
    assert "no complete mission to export" in _text(console)
    # --all leaves it out, even once its export record is gone.
    index.forget_export(locate.load_record(crate).identity.mission_id)
    batch = SimpleNamespace(mission=None, all=True, today=False,
                            exclude=None, output=str(tmp_path / "again"),
                            format="zip", force=False, json=True)
    assert export.run(batch, console=_console()) == 0
    assert json.loads(capsys.readouterr().out)["exported"] == 0
    with pytest.raises(locate.LocateError, match="pruned"):
        repair._bag_dirs(str(crate))


def test_a_pruned_mission_can_still_be_edited(fairy_dirs, tmp_path,
                                              other_disk, capsys):
    crate = _make_archive(fairy_dirs)
    _export(crate, tmp_path / "usb")
    assert _run(capsys, mission=[str(crate)])[0] == 0
    changes, crate = edit.apply(crate, {"goal": "A better goal"})
    assert changes
    record = locate.load_record(crate)
    assert record.provenance.bags_pruned is not None
    assert _fails(crate) == []


def test_only_files_inside_bags_are_deleted(tmp_path):
    crate = tmp_path / "crate"
    (crate / "bags" / "r").mkdir(parents=True)
    assert pruning._inside_bags(crate, "bags/r/x.mcap") == \
        crate / "bags" / "r" / "x.mcap"
    for rel in ("mission_record.json", "bags/../mission_record.json",
                "bags/r/../../README.md"):
        with pytest.raises(OSError, match="refusing"):
            pruning._inside_bags(crate, rel)


def test_one_progress_display_covers_the_run(fairy_dirs, tmp_path,
                                             other_disk):
    crate1 = _make_archive(fairy_dirs, created_at="2026-06-10T09:00:00+00:00")
    crate2 = _make_archive(fairy_dirs, created_at="2026-06-11T09:00:00+00:00")
    _export(crate1, tmp_path / "usb")
    _export(crate2, tmp_path / "usb")
    console = Console(file=io.StringIO(), width=200, force_terminal=True)
    assert prune.run(_args(mission=[str(crate1), str(crate2)], json=False),
                     console=console) == 0
    out = console.file.getvalue()
    assert "Checking copies" in out and "2/2 missions" in out
    assert f"{crate1.name}.zip" in out  # the bundle being read
    assert "Pruning" in out
    assert _data_files(crate1) == [] and _data_files(crate2) == []
