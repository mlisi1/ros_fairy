"""Uploading exported bundles with rclone: `export --upload` and `upload`.

A fake `rclone` on PATH copies into a folder per remote, so the command
lines fairy builds are run for real (the sandbox uses the real rclone)."""

import argparse
import io
import json
import os
import sys
import textwrap
from pathlib import Path

import pytest
import yaml
from rich.console import Console

from fairy.archive import index
from fairy.archive import upload as uploading
from fairy.subcommands import doctor, export, prune, upload, verify
from tests.unit.test_prune import no_sudo  # noqa: F401 (fixture)
from tests.unit.test_subcommands import _make_archive

FAKE_RCLONE = textwrap.dedent('''\
    #!{python}
    import json, os, shutil, sys
    from pathlib import Path

    root = Path(os.environ["FAKE_RCLONE_ROOT"])
    remotes = os.environ.get("FAKE_RCLONE_REMOTES", "cloud").split()
    args = sys.argv[1:]
    with open(root / "calls.log", "a") as log:
        log.write(json.dumps(args) + "\\n")

    def where(dest):
        name, sep, rest = dest.partition(":")
        if sep and "/" not in name:
            return root / name / rest
        return Path(dest)

    if args[0] == "listremotes":
        print("".join(r + ":\\n" for r in remotes), end="")
        sys.exit(0)
    src, dest = Path(args[1]), where(args[2])
    names = [n for n in sys.stdin.read().splitlines() if n]
    if args[0] == "copy":
        if os.environ.get("FAKE_RCLONE_FAIL"):
            print(json.dumps({{"level": "error",
                              "msg": "Failed to copy: permission denied"}}),
                  file=sys.stderr)
            sys.exit(1)
        dest.mkdir(parents=True, exist_ok=True)
        total = sum((src / n).stat().st_size for n in names)
        print(json.dumps({{"level": "notice", "msg": "",
                          "stats": {{"bytes": 0, "totalBytes": total}}}}),
              file=sys.stderr)
        for n in names:
            shutil.copyfile(src / n, dest / n)
        print(json.dumps({{"level": "notice", "msg": "",
                          "stats": {{"bytes": total, "totalBytes": total}}}}),
              file=sys.stderr)
        sys.exit(0)
    if args[0] == "check":
        if os.environ.get("FAKE_RCLONE_NOHASH"):
            print("NOTICE: No common hash found - not using a hash for "
                  "checks", file=sys.stderr)
        for n in names:
            if not (dest / n).is_file() or \\
                    (dest / n).read_bytes() != (src / n).read_bytes():
                print(f"ERROR : {{n}}: file not in destination",
                      file=sys.stderr)
                sys.exit(1)
        sys.exit(0)
    sys.exit(2)
''')


@pytest.fixture
def cloud(tmp_path, monkeypatch, fairy_dirs):
    """The fake rclone, with one remote, `cloud:`. Returns its storage
    folder: `cloud:x` is cloud / "cloud" / "x"."""
    root = tmp_path / "rclone"
    (root / "bin").mkdir(parents=True)
    exe = root / "bin" / "rclone"
    exe.write_text(FAKE_RCLONE.format(python=sys.executable))
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{root / 'bin'}{os.pathsep}"
                               f"{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_RCLONE_ROOT", str(root))
    monkeypatch.setenv("FAKE_RCLONE_REMOTES", "cloud")
    return root


def _console():
    return Console(file=io.StringIO(), width=200, force_terminal=False)


def _text(console) -> str:
    return " ".join(console.file.getvalue().split())


def _parse(verb, *argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    verb.add_arguments(parser, "fairy")
    return parser.parse_args(list(argv))


def _export(*argv: str) -> tuple[int, str]:
    console = _console()
    code = export.run(_parse(export.ExportVerb(), *argv), console=console)
    return code, _text(console)


def _upload(*argv: str) -> tuple[int, str]:
    console = _console()
    code = upload.run(_parse(upload.UploadVerb(), *argv), console=console)
    return code, _text(console)


def _save_destination(fairy_dirs, dest: str) -> None:
    path = fairy_dirs["cfg"] / "robot_identity.yaml"
    config = yaml.safe_load(path.read_text())
    config["export"] = {"upload_to": dest}
    path.write_text(yaml.safe_dump(config))


def test_export_upload_to_copies_bundle_and_checksum(fairy_dirs, cloud,
                                                     tmp_path):
    crate = _make_archive(fairy_dirs)
    share = tmp_path / "share"
    code, out = _export(str(crate), "-o", f"{share}/",
                        "--upload-to", "cloud:missions")
    assert code == 0, out
    bundle = share / f"{crate.name}.zip"
    copied = cloud / "cloud" / "missions" / bundle.name
    assert copied.read_bytes() == bundle.read_bytes()
    assert (copied.parent / f"{bundle.name}.sha256").is_file()
    assert bundle.is_file()  # kept without --delete-local
    assert f"Uploaded {crate.name}" in out or "Uploaded" in out
    record = index.export_record(json.loads(
        (crate / "mission_record.json").read_text())["identity"]["mission_id"])
    assert record["uploaded_to"] == f"cloud:missions/{bundle.name}"
    assert record["uploaded_at"]


def test_export_upload_uses_the_saved_destination(identity_yaml, fairy_dirs,
                                                  cloud, tmp_path):
    _save_destination(fairy_dirs, "cloud:fairy/heron")
    crate = _make_archive(fairy_dirs)
    code, out = _export(str(crate), "-o", f"{tmp_path}/", "--upload")
    assert code == 0, out
    assert (cloud / "cloud" / "fairy" / "heron" / f"{crate.name}.zip"
            ).is_file()


@pytest.mark.parametrize("setup_fn, argv, says", [
    (lambda env: None, ["--upload"], "No upload destination"),
    (lambda env: env.setenv("FAKE_RCLONE_REMOTES", "other"),
     ["--upload-to", "cloud:x"], "no remote called 'cloud'"),
    (lambda env: env.setenv("PATH", "/nonexistent"),
     ["--upload-to", "cloud:x"], "rclone isn't installed"),
    (lambda env: None, ["--delete-local"], "only applies with --upload"),
])
def test_nothing_is_exported_when_it_cant_upload(fairy_dirs, cloud,
                                                 tmp_path, monkeypatch,
                                                 setup_fn, argv, says):
    crate = _make_archive(fairy_dirs)
    setup_fn(monkeypatch)
    code, out = _export(str(crate), "-o", f"{tmp_path}/out/", *argv)
    assert code == 1
    assert says in out
    assert not (tmp_path / "out").exists()
    assert index.exported_mission_ids() == set()


def test_delete_local_after_check(fairy_dirs, cloud, tmp_path, monkeypatch):
    crate = _make_archive(fairy_dirs)
    code, out = _export(str(crate), "-o", f"{tmp_path}/", "--upload-to",
                        "cloud:", "--delete-local")
    assert code == 0, out
    assert not (tmp_path / f"{crate.name}.zip").exists()
    assert not (tmp_path / f"{crate.name}.zip.sha256").exists()
    assert (cloud / "cloud" / f"{crate.name}.zip").is_file()
    assert "checked by hash" in out
    calls = [json.loads(line)[0] for line in
             (cloud / "calls.log").read_text().splitlines()]
    assert calls == ["listremotes", "copy", "check"]


def test_delete_local_says_when_only_sizes_were_compared(
        fairy_dirs, cloud, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_RCLONE_NOHASH", "1")
    crate = _make_archive(fairy_dirs)
    code, out = _export(str(crate), "-o", f"{tmp_path}/", "--upload-to",
                        "cloud:", "--delete-local")
    assert code == 0, out
    assert "by size only" in out


def test_a_failed_upload_keeps_the_export(fairy_dirs, cloud, tmp_path,
                                          monkeypatch):
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "1")
    crate = _make_archive(fairy_dirs)
    code, out = _export(str(crate), "-o", f"{tmp_path}/", "--upload-to",
                        "cloud:", "--delete-local")
    assert code == 1
    assert "permission denied" in out
    assert (tmp_path / f"{crate.name}.zip").is_file()  # never deleted
    [mission_id] = index.exported_mission_ids()
    assert index.export_record(mission_id)["uploaded_to"] is None


def test_batch_export_uploads_each(fairy_dirs, cloud, tmp_path):
    a = _make_archive(fairy_dirs, created_at="2026-11-01T10:00:00+00:00")
    b = _make_archive(fairy_dirs, created_at="2026-11-02T10:00:00+00:00")
    console = _console()
    args = _parse(export.ExportVerb(), str(a), str(b), "-o", f"{tmp_path}/",
                  "--upload-to", "cloud:m", "--json")
    assert export.run(args, console=console) == 0
    for crate in (a, b):
        assert (cloud / "cloud" / "m" / f"{crate.name}.zip").is_file()


def test_upload_after_export(fairy_dirs, cloud, tmp_path):
    crate = _make_archive(fairy_dirs)
    assert _export(str(crate), "-o", f"{tmp_path}/")[0] == 0
    code, out = _upload(str(crate), "--to", "cloud:later")
    assert code == 0, out
    assert (cloud / "cloud" / "later" / f"{crate.name}.zip").is_file()


def test_upload_all_only_what_wasnt_uploaded(fairy_dirs, cloud, tmp_path):
    a = _make_archive(fairy_dirs, created_at="2026-11-01T10:00:00+00:00")
    b = _make_archive(fairy_dirs, created_at="2026-11-02T10:00:00+00:00")
    assert _export(str(a), "-o", f"{tmp_path}/", "--upload-to",
                   "cloud:first")[0] == 0
    assert _export(str(b), "-o", f"{tmp_path}/")[0] == 0
    code, out = _upload("--all", "--to", "cloud:second", "--yes")
    assert code == 0, out
    second = cloud / "cloud" / "second"
    assert [p.name for p in second.glob("*.zip")] == [f"{b.name}.zip"]
    code, out = _upload("--all", "--to", "cloud:second", "--yes")
    assert code == 0 and "Nothing to upload" in out


def test_upload_refuses_what_it_cant_trust(fairy_dirs, cloud, tmp_path):
    crate = _make_archive(fairy_dirs)
    code, out = _upload(str(crate), "--to", "cloud:")
    assert code == 1 and "never exported" in out

    assert _export(str(crate), "-o", f"{tmp_path}/")[0] == 0
    bundle = tmp_path / f"{crate.name}.zip"
    bundle.write_bytes(bundle.read_bytes() + b"x")
    code, out = _upload(str(crate), "--to", "cloud:")
    assert code == 1 and "sha256 differs" in out
    assert not (cloud / "cloud").exists()

    bundle.unlink()
    code, out = _upload(str(crate), "--to", "cloud:")
    assert code == 1 and "isn't there any more" in out


def test_exporting_again_forgets_the_upload(fairy_dirs, cloud, tmp_path):
    crate = _make_archive(fairy_dirs)
    assert _export(str(crate), "-o", f"{tmp_path}/", "--upload-to",
                   "cloud:")[0] == 0
    assert _export(str(crate), "-o", f"{tmp_path}/", "--force")[0] == 0
    [mission_id] = index.exported_mission_ids()
    assert index.export_record(mission_id)["uploaded_to"] is None


def test_prune_records_where_it_was_uploaded(fairy_dirs, cloud, tmp_path,
                                             capsys):
    crate = _make_archive(fairy_dirs)
    assert _export(str(crate), "-o", f"{tmp_path}/", "--upload-to",
                   "cloud:arch", "--delete-local")[0] == 0
    args = argparse.Namespace(mission=[str(crate)], older_than=None,
                              dry_run=False, by="Ana Rossi", yes=True,
                              json=True)
    assert prune.run(args, console=_console()) == 0
    capsys.readouterr()
    record = json.loads((crate / "mission_record.json").read_text())
    where = f"cloud:arch/{crate.name}.zip"
    assert record["provenance"]["bags_pruned"]["uploaded_to"] == where
    assert f"uploaded to {where}" in (crate / "README.md").read_text()
    assert verify.run(argparse.Namespace(mission=str(crate), json=False),
                      console=(c := _console())) == 0
    assert f"uploaded to {where}" in _text(c)


def test_destination_join():
    assert uploading.joined("cloud:", "a.zip") == "cloud:a.zip"
    assert uploading.joined("cloud:x", "a.zip") == "cloud:x/a.zip"
    assert uploading.joined("/srv/out/", "a.zip") == "/srv/out/a.zip"
    assert uploading.remote_name("cloud:x") == "cloud"
    assert uploading.remote_name("/srv/x") is None
    assert uploading.remote_name(":s3,provider=AWS:bucket") is None


def test_doctor_checks_the_destination(identity_yaml, fairy_dirs, cloud,
                                       monkeypatch):
    assert doctor._check_upload()["status"] == doctor.SKIP
    _save_destination(fairy_dirs, "cloud:fairy")
    assert doctor._check_upload()["status"] == doctor.OK
    monkeypatch.setenv("FAKE_RCLONE_REMOTES", "other")
    check = doctor._check_upload()
    assert check["status"] == doctor.WARN
    assert "no remote called 'cloud'" in check["detail"]


def test_bad_saved_destination_is_a_configuration_mistake(identity_yaml):
    from fairy.harvest import robot_identity
    config = yaml.safe_load(identity_yaml.read_text())
    config["export"] = {"upload_to": ["cloud:"]}
    with pytest.raises(robot_identity.RobotIdentityError,
                       match="export.upload_to"):
        robot_identity.validate(config)
    config["export"] = {"upload_to": " cloud:x "}
    assert robot_identity.validate(config)["upload_to"] == "cloud:x"


def test_upload_parses_like_its_siblings():
    args = _parse(upload.UploadVerb(), "3", "2", "--to", "cloud:x",
                  "--delete-local")
    assert args.mission == ["3", "2"] and args.to == "cloud:x"
    # --upload takes no value, so it can't swallow a mission number.
    args = _parse(export.ExportVerb(), "--upload", "3")
    assert args.upload and args.mission == ["3"]


def test_upload_path_is_absolute_in_the_record(fairy_dirs, cloud, tmp_path,
                                               monkeypatch):
    monkeypatch.chdir(tmp_path)
    crate = _make_archive(fairy_dirs)
    code, out = _export(str(crate), "--upload-to", "nas")
    assert code == 0, out
    assert (tmp_path / "nas" / f"{crate.name}.zip").is_file()
    assert Path(index.export_record(index.query(limit=1)[0][0]["mission_id"])
                ["uploaded_to"]).is_absolute()


def test_rclone_errors_without_its_log_prefix():
    said = ("2026/11/30 09:38:57 ERROR : a.zip: Failed to copy: denied\n"
            '{"level": "error", "msg": "Failed to copy: quota"}\n')
    assert uploading._last_line(said) == "Failed to copy: quota"
    assert uploading._last_line(said.splitlines()[0]) == \
        "a.zip: Failed to copy: denied"
    assert uploading._last_line("2026/11/30 09:38:57 Failed to create "
                                "file system") == \
        "Failed to create file system"


def _mission_id(crate) -> str:
    return json.loads((crate / "mission_record.json").read_text()
                      )["identity"]["mission_id"]


def test_mark_only_records_without_copying(fairy_dirs, tmp_path,
                                           monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")  # no rclone needed
    crate = _make_archive(fairy_dirs)
    assert _export(str(crate), "-o", f"{tmp_path}/")[0] == 0
    (tmp_path / f"{crate.name}.zip").unlink()  # uploaded by hand, deleted
    code, out = _upload(str(crate), "--mark-only", "--to", "lab NAS")
    assert code == 0, out
    assert "Marked" in out and "Nothing is copied or checked" in out
    record = index.export_record(_mission_id(crate))
    assert record["uploaded_to"] == "lab NAS"
    assert record["uploaded_how"] == "marked"


def test_mark_only_refuses_what_wasnt_exported(fairy_dirs, tmp_path):
    a = _make_archive(fairy_dirs, created_at="2026-11-01T10:00:00+00:00")
    b = _make_archive(fairy_dirs, created_at="2026-11-02T10:00:00+00:00")
    assert _export(str(a), "-o", f"{tmp_path}/")[0] == 0
    code, out = _upload(str(a), str(b), "--mark-only", "--to", "x")
    assert code == 1 and "never exported" in out
    assert "Nothing was marked" in out
    assert index.export_record(_mission_id(a))["uploaded_to"] is None


@pytest.mark.parametrize("argv, says", [
    (["--mark-only"], "Say where they were uploaded"),
    (["--mark-only", "--to", "x", "--delete-local"], "can't be used with"),
])
def test_mark_only_wrong_uses(fairy_dirs, tmp_path, argv, says):
    crate = _make_archive(fairy_dirs)
    assert _export(str(crate), "-o", f"{tmp_path}/")[0] == 0
    code, out = _upload(str(crate), *argv)
    assert code == 1 and says in out


def test_mark_only_all_then_nothing_to_upload(identity_yaml, fairy_dirs,
                                              cloud, tmp_path):
    _save_destination(fairy_dirs, "cloud:fairy")
    a = _make_archive(fairy_dirs, created_at="2026-11-01T10:00:00+00:00")
    b = _make_archive(fairy_dirs, created_at="2026-11-02T10:00:00+00:00")
    c = _make_archive(fairy_dirs, created_at="2026-11-03T10:00:00+00:00")
    assert _export(str(a), str(b), "-o", f"{tmp_path}/")[0] == 0
    code, out = _upload("--all", "--mark-only", "--yes")
    assert code == 0, out
    for crate in (a, b):
        record = index.export_record(_mission_id(crate))
        assert record["uploaded_to"] == "cloud:fairy"  # the saved one
        assert record["uploaded_how"] == "marked"
    assert index.export_record(_mission_id(c)) is None
    assert _upload("--all", "--yes")[1].endswith("Nothing to upload.")
    assert not (cloud / "cloud").exists()


def test_list_shows_and_filters_uploads(fairy_dirs, cloud, tmp_path):
    from fairy.subcommands import list_missions
    a = _make_archive(fairy_dirs, created_at="2026-11-01T10:00:00+00:00")
    b = _make_archive(fairy_dirs, created_at="2026-11-02T10:00:00+00:00")
    c = _make_archive(fairy_dirs, created_at="2026-11-03T10:00:00+00:00")
    assert _export(str(a), "-o", f"{tmp_path}/", "--upload-to",
                   "cloud:")[0] == 0
    assert _export(str(b), "-o", f"{tmp_path}/")[0] == 0

    def listed(*argv: str) -> list[str]:
        rows, _ = index.query(**{k: v for k, v in vars(_parse(
            list_missions.ListVerb(), *argv)).items()
            if k in ("exported", "uploaded")}, limit=None)
        return sorted(r["mission_id"] for r in rows)
    assert listed("--uploaded") == [_mission_id(a)]
    assert listed("--not-uploaded") == sorted([_mission_id(b),
                                               _mission_id(c)])
    assert listed("--exported", "--not-uploaded") == [_mission_id(b)]

    console = _console()
    args = _parse(list_missions.ListVerb())
    assert list_missions.run(args, console=console) == 0
    lines = console.file.getvalue().splitlines()
    line_a = next(line for line in lines if _mission_id(a) in line)
    line_b = next(line for line in lines if _mission_id(b) in line)
    assert "✓↑" in line_a
    assert "✓" in line_b and "✓↑" not in line_b


def test_a_marked_upload_says_so_when_pruned(fairy_dirs, tmp_path, capsys):
    crate = _make_archive(fairy_dirs)
    assert _export(str(crate), "-o", f"{tmp_path}/")[0] == 0
    assert _upload(str(crate), "--mark-only", "--to", "onedrive:M")[0] == 0
    args = argparse.Namespace(mission=[str(crate)], older_than=None,
                              dry_run=False, by="Ana Rossi", yes=True,
                              json=True)
    assert prune.run(args, console=_console()) == 0
    capsys.readouterr()
    pruned = json.loads((crate / "mission_record.json").read_text()
                        )["provenance"]["bags_pruned"]
    assert pruned["uploaded_to"] == "onedrive:M"
    assert pruned["uploaded_how"] == "marked"
    assert "uploaded to onedrive:M (marked by hand)" in \
        (crate / "README.md").read_text()
