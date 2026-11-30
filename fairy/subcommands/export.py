"""ros2 fairy export — package a saved mission as one portable, checksummed file.

A mission archive is an RO-Crate *directory*; sharing it means an operator
hand-zips it (and hopes the transfer didn't corrupt anything). This makes that a
first-class, safe step: it bundles the crate into a single ``.zip`` (or ``.tar``)
with a top-level folder, uncompressed unless ``--compress`` is given, writes a
``sha256sum``-compatible sidecar so the recipient can prove the transfer, and
refuses to clobber an existing file. The crate's own per-file checksums still
let the recipient run ``ros2 fairy verify`` after unpacking.

``--upload`` then copies each bundle to cloud storage with rclone (see
``ros2 fairy upload``), as soon as it's written.

Read-only with respect to the archive and index.
"""

import logging
import os
import shutil
import tarfile
import zipfile
import zlib
from datetime import datetime, timedelta
from pathlib import Path

from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TimeRemainingColumn,
)
from rich.prompt import Confirm  # noqa: F401 (tests patch Confirm.ask)

from fairy.archive import index, locate
from fairy.subcommands import (
    VerbExtension,
    _configure_logging,
    confirm,
    guarded_main,
    json_error,
    print_json,
)
from fairy.ui.review import human_size
from fairy.utils import fsio

log = logging.getLogger("fairy.subcommands.export")

FORMATS = ("zip", "tar", "tar.gz", "tar.zst")
_EXT = {fmt: "." + fmt for fmt in FORMATS}

# Files already compressed are stored in a compressed zip as they are:
# deflating them again costs time and saves nothing. Anything else is
# probed (see _worth_deflating).
_COMPRESSED_SUFFIXES = {
    ".zst", ".zstd", ".gz", ".xz", ".bz2", ".lz4", ".zip", ".7z",
    ".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mkv", ".webm"}
_PROBE_BYTES = 4 << 20
_CHUNK = 1 << 20


def choose_format(fmt: str, compress: bool) -> tuple[str, str]:
    """(format, compression) from --format and --compress.

    ``--compress`` deflates a zip, so it still opens everywhere, and turns a
    tar into .tar.zst. Naming tar.gz or tar.zst asks for that directly.
    """
    if fmt == "zip":
        return "zip", ("deflate" if compress else "none")
    if fmt == "tar" and compress:
        fmt = "tar.zst"
    return fmt, {"tar": "none", "tar.gz": "gzip", "tar.zst": "zstd"}[fmt]


def named_format(output: str | None) -> str | None:
    """The format a bundle file name says (``x.tar.gz``: tar.gz), or None."""
    name = (output or "").lower()
    return next((fmt for fmt in FORMATS if name.endswith(_EXT[fmt])), None)


def _resolve_output(crate: Path, output: str | None, fmt: str) -> Path:
    """Where to write the bundle, from --output (file or dir) and format.

    A path that doesn't exist yet is a folder unless it names a bundle file
    (ends in .zip, .tar, .tar.gz or .tar.zst): `-o /media/usb/missions`
    makes that folder rather than writing a file called "missions".
    """
    default_name = crate.name + _EXT[fmt]
    if not output:
        return Path.cwd() / default_name
    out = Path(output).expanduser()
    names_a_bundle = output.lower().endswith(tuple(_EXT.values()))
    if out.is_dir() or output.endswith(os.sep) or \
            (not out.exists() and not names_a_bundle):
        return out / default_name
    return out


def _bundle_files(crate: Path) -> list[tuple[Path, str]]:
    """(absolute path, arcname) for every file, under a top-level crate folder."""
    return [(f, f"{crate.name}/{f.relative_to(crate).as_posix()}")
            for f in sorted(crate.rglob("*")) if f.is_file()]


def _worth_deflating(path: Path) -> bool:
    """Whether deflate would shrink this file, judged on a sample.

    Bags recorded with rosbag2's defaults are plain MCAP or sqlite3 and
    shrink a lot; an MCAP with compressed chunks, or a file compressed
    whole, doesn't. The sample comes from the middle, past an MCAP's
    uncompressed header and schemas.
    """
    if path.suffix.lower() in _COMPRESSED_SUFFIXES:
        return False
    size = path.stat().st_size
    with open(path, "rb") as f:
        f.seek(max(0, size // 2 - _PROBE_BYTES // 2))
        sample = f.read(_PROBE_BYTES)
    if len(sample) < 4096:
        return True
    return len(zlib.compress(sample, 1)) < 0.9 * len(sample)


class _Counted:
    """A file read through to the progress bar, so a multi-GB bag that is
    being compressed doesn't leave the bar still for minutes."""

    def __init__(self, f, advance):
        self._f = f
        self._advance = advance

    def read(self, size=-1):
        data = self._f.read(size)
        self._advance(len(data))
        return data


def _pack_zip(part: Path, files, compress: bool, advance) -> None:
    with zipfile.ZipFile(part, "w", zipfile.ZIP_STORED,
                         allowZip64=True) as zf:
        for src, arc in files:
            info = zipfile.ZipInfo.from_file(src, arc)
            if compress and _worth_deflating(src):
                info.compress_type = zipfile.ZIP_DEFLATED
            with open(src, "rb") as f, zf.open(info, "w") as out:
                shutil.copyfileobj(_Counted(f, advance), out, _CHUNK)


def _pack_tar(tf: tarfile.TarFile, files, advance) -> None:
    for src, arc in files:
        info = tf.gettarinfo(str(src), arcname=arc)
        with open(src, "rb") as f:
            tf.addfile(info, _Counted(f, advance))


def _write_bundle(files: list[tuple[Path, str]], dest: Path, fmt: str,
                  compression: str, console: Console) -> None:
    """Pack files into dest atomically (.part then rename)."""
    total = sum(f.stat().st_size for f, _ in files) or 1
    part = dest.with_name(dest.name + ".part")
    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(), DownloadColumn(), TimeRemainingColumn(),
        console=console, transient=True)
    try:
        with progress:
            task = progress.add_task(
                "Compressing" if compression != "none" else "Packaging",
                total=total)

            def advance(n: int) -> None:
                progress.advance(task, n)

            if fmt == "zip":
                _pack_zip(part, files, compression == "deflate", advance)
            elif fmt == "tar.zst":
                import zstandard
                # Level 3 (zstd's default) on every core: measured on real
                # bags at 1-2.5 GB/s, faster than the disk being written.
                cctx = zstandard.ZstdCompressor(level=3, threads=-1)
                with open(part, "wb") as raw, \
                        cctx.stream_writer(raw, closefd=False) as zw, \
                        tarfile.open(fileobj=zw, mode="w|") as tf:
                    _pack_tar(tf, files, advance)
            elif fmt == "tar.gz":
                # Level 6 like gzip's own default; tarfile's 9 is much
                # slower for a few percent.
                with tarfile.open(part, "w:gz", compresslevel=6) as tf:
                    _pack_tar(tf, files, advance)
            else:
                with tarfile.open(part, "w") as tf:
                    _pack_tar(tf, files, advance)
        os.replace(part, dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def _local_date(iso: str):
    try:
        return datetime.fromisoformat(iso).astimezone().date()
    except ValueError:
        return None


def _export_one(crate: Path, output_arg: str | None, fmt: str,
                compression: str, force: bool, console: Console,
                quiet: bool = False) -> dict:
    """Export one archive. Never raises — failures come back as {"ok": False,
    "error": ...} so both the single-mission and batch paths can report them
    without a bundle failure aborting the whole batch."""
    try:
        record = locate.load_record(crate)
    except locate.LocateError as exc:
        return {"mission_id": None, "source": str(crate), "ok": False,
                "error": str(exc)}
    pruned = record.provenance.bags_pruned
    if pruned is not None:
        # A bundle without recordings could pass for a full copy later.
        from fairy.archive.upload import where
        place = where(pruned.uploaded_to, pruned.uploaded_how) or \
            pruned.bundle_path
        copy = f" A copy is in {place}." if place else ""
        return {"mission_id": record.identity.mission_id, "source": str(crate),
                "ok": False,
                "error": f"{record.identity.mission_id}: its recordings were "
                         f"pruned on {pruned.at.astimezone():%Y-%m-%d}, so "
                         f"there's no complete mission to export.{copy}"}

    try:
        dest = _resolve_output(crate, output_arg, fmt)
        exists = dest.exists()
    except OSError as exc:
        # A folder this account can't look into, such as /root.
        return {"mission_id": record.identity.mission_id, "source": str(crate),
                "ok": False,
                "error": f"can't write to {output_arg}: "
                         f"{exc.strerror or exc}"}
    if exists and not force:
        return {"mission_id": record.identity.mission_id, "source": str(crate),
                "ok": False,
                "error": f"{dest} already exists (use --force to overwrite)"}

    # Integrity gate: warn loudly if the source archive doesn't verify, but let
    # the operator export it anyway (they asked, and a flawed copy can still be
    # worth shipping for diagnosis). verify must never block the export, so a
    # broken index or any other hiccup degrades to "unknown".
    try:
        from fairy.subcommands.verify import _overall, verify_archive
        verify_result = _overall(verify_archive(crate))
    except Exception:
        verify_result = "unknown"
    if verify_result == "fail" and not quiet:
        console.print(f"[yellow]Warning: {record.identity.mission_id} failed "
                      "integrity checks (run `ros2 fairy verify` for "
                      "details). Exporting anyway.[/yellow]")

    files = _bundle_files(crate)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        _write_bundle(files, dest, fmt, compression, console)
    except OSError as exc:
        return {"mission_id": record.identity.mission_id, "source": str(crate),
                "ok": False,
                "error": f"couldn't write the bundle: {exc.strerror or exc}"}

    checksum_path = dest.with_name(dest.name + ".sha256")
    try:
        digest = fsio.sha256_file(dest)
        # sha256sum-compatible: recipient runs `sha256sum -c <file>.sha256`.
        fsio.atomic_write_text(checksum_path, f"{digest}  {dest.name}\n")
    except OSError as exc:
        # A bundle the recipient can't check isn't a finished export.
        dest.unlink(missing_ok=True)
        return {"mission_id": record.identity.mission_id, "source": str(crate),
                "ok": False,
                "error": f"couldn't write the checksum file "
                         f"({exc.strerror or exc}); the bundle was removed"}

    # Only reached once the bundle file actually exists on disk — this is
    # what `export --all` treats as "already exported".
    try:
        index.mark_exported(record.identity.mission_id, dest, fmt, digest)
    except Exception:
        log.warning("couldn't record export of %s in the index",
                   record.identity.mission_id, exc_info=True)

    return {
        "mission_id": record.identity.mission_id,
        "source": str(crate),
        "ok": True,
        "bundle": str(dest),
        "format": fmt,
        "compression": compression,
        "size_bytes": dest.stat().st_size,
        "sha256": digest,
        "checksum_file": str(checksum_path),
        "verify_result": verify_result,
    }


def _print_result(result: dict, console: Console) -> None:
    console.print(
        f"[green]Exported[/green] {result['mission_id']} → "
        f"{result['bundle']} [dim]({human_size(result['size_bytes'])})[/dim]")
    console.print(f"[dim]sha256: {result['sha256']}[/dim]")
    console.print(f"[dim]checksum saved to "
                  f"{Path(result['checksum_file']).name} — the recipient can "
                  "run `ros2 fairy verify` after unpacking.[/dim]")


def _upload(result: dict, dest: str | None, delete_local: bool,
            console: Console, quiet: bool) -> bool:
    """With --upload, copy a freshly written bundle; the outcome goes in
    ``result["upload"]``. False when the upload failed."""
    if dest is None or not result["ok"]:
        return True
    from fairy.subcommands import upload
    sent = upload.send(result["mission_id"], Path(result["bundle"]), dest,
                       delete_local, console)
    result["upload"] = sent
    if not quiet:
        console.print(upload.describe(sent), highlight=False)
    return sent["ok"]


def _run_batch(args, console: Console, candidates: list[dict], what: str,
               fmt: str, compression: str, named: bool = False,
               dest: str | None = None) -> int:
    """Shared body of the batch exports: check disk space, confirm, export
    each. Missions the operator named one by one keep their order and
    aren't confirmed (only a disk-space shortfall is); the --all, --today
    and --yesterday selections go oldest first, after a confirmation."""
    yes = getattr(args, "yes", False) or getattr(args, "json", False)
    if not named:
        exclude = set(getattr(args, "exclude", None) or [])
        candidates = [r for r in candidates if r["mission_id"] not in exclude]
        candidates.sort(key=lambda r: r["created_at"])

    as_json = getattr(args, "json", False)
    if not candidates:
        if as_json:
            print_json({"exported": 0, "failed": 0, "results": []})
        else:
            console.print("Nothing to export.")
        return 0

    output_arg = getattr(args, "output", None)
    out_dir = Path(output_arg).expanduser() if output_arg else Path.cwd()
    if (out_dir.exists() and not out_dir.is_dir()) or \
            named_format(output_arg):
        # A bundle file name would otherwise become a folder called x.zip.
        message = (f"{output_arg} is a file name — --output must be a "
                   "directory when exporting more than one mission.")
        if as_json:
            return json_error(message)
        console.print(f"[red]{message}[/red]")
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)
    # Batch output names one folder; each bundle goes in it.
    output_arg = str(out_dir) + os.sep

    total_bytes = sum(r["size_bytes"] for r in candidates)
    if not as_json:
        console.print(f"{len(candidates)} mission(s) to export"
                      f"{' ' + what if what else ''}, "
                      f"~{human_size(total_bytes)} total"
                      + (f", then upload to {dest}." if dest else "."),
                      highlight=False)

    delete_local = getattr(args, "delete_local", False)
    # Each bundle is gone once uploaded: only the largest needs room.
    needed = max(r["size_bytes"] for r in candidates) if delete_local \
        else total_bytes
    free = shutil.disk_usage(out_dir).free
    if free < needed:
        proceed = confirm(
            f"Only {human_size(free)} free at {out_dir}, but this needs "
            f"about {human_size(needed)}. Continue anyway?",
            default=False, console=console, assume_yes=yes)
        if not proceed:
            return 0

    if not named:
        proceed = confirm(
            f"This will export {len(candidates)} mission(s) and could take a "
            "while. Continue?", default=True, console=console,
            assume_yes=yes)
        if not proceed:
            return 0

    force = getattr(args, "force", False)
    results = []
    upload_failed = 0
    for row in candidates:
        result = _export_one(Path(row["archive_path"]), output_arg, fmt,
                             compression, force, console, quiet=as_json)
        results.append(result)
        if not as_json:
            if result["ok"]:
                console.print(f"[green]Exported[/green] {result['mission_id']}"
                              f" → {result['bundle']}", highlight=False)
            else:
                console.print(f"[red]Failed[/red] {row['mission_id']}: "
                              f"{result['error']}")
        if not _upload(result, dest, delete_local, console, as_json):
            upload_failed += 1

    ok_count = sum(1 for r in results if r["ok"])
    if as_json:
        summary = {"exported": ok_count, "failed": len(results) - ok_count}
        if dest:
            summary.update(uploaded=ok_count - upload_failed,
                           upload_failed=upload_failed)
        print_json({**summary, "results": results})
    else:
        uploads = (f"; {ok_count - upload_failed} uploaded, {upload_failed} "
                   "failed to upload") if dest else ""
        console.print(f"Done: {ok_count} exported, "
                      f"{len(results) - ok_count} failed{uploads}.",
                      highlight=False)
    return 0 if ok_count == len(results) and not upload_failed else 1


def _named_candidates(identifiers: list[str]) -> list[dict]:
    """Batch rows for the missions named on the command line, in the order
    given, each once. Raises LocateError on the first one that can't be
    found, before anything is exported."""
    rows: list[dict] = []
    seen: set[Path] = set()
    for identifier in identifiers:
        crate = locate.resolve_archive(identifier)
        key = crate.resolve()
        if key in seen:
            continue
        seen.add(key)
        record = locate.load_record(crate)
        rows.append({
            "mission_id": record.identity.mission_id,
            "archive_path": str(crate),
            "created_at": record.identity.created_at,
            "size_bytes": sum(f.stat().st_size for f, _ in
                              _bundle_files(crate)),
        })
    return rows


def run(args, console: Console | None = None) -> int:
    _configure_logging(getattr(args, "debug", False))
    as_json = getattr(args, "json", False)
    # In --json mode stdout carries the JSON only; the progress bar and any
    # notes go to stderr.
    console = console or Console(stderr=as_json)

    def fail(message: str) -> int:
        if as_json:
            return json_error(message)
        console.print(f"[red]{message}[/red]")
        return 1

    all_mode = getattr(args, "all", False)
    today_mode = getattr(args, "today", False)
    yesterday_mode = getattr(args, "yesterday", False)
    missions = getattr(args, "mission", None) or []
    if isinstance(missions, str):
        missions = [missions]
    selection = all_mode or today_mode or yesterday_mode
    several = len(missions) > 1

    flags = [f for f, on in (("--all", all_mode), ("--today", today_mode),
                             ("--yesterday", yesterday_mode)) if on]
    if len(flags) > 1:
        return fail(f"{' and '.join(flags)} can't be used together.")
    if selection and missions:
        return fail(f"Give missions, or {flags[0]} — not both.")

    output = getattr(args, "output", None)
    asked = getattr(args, "format", None)
    named = None if (selection or several) else named_format(output)
    fmt, compression = choose_format(asked or named or "zip",
                                     getattr(args, "compress", False))
    # It used to write a tar called x.zip.
    if output and named and named != fmt:
        return fail(f"{output} is a .{named} name, but the bundle would be "
                    f"{fmt}: name it {output[:-len(_EXT[named])]}{_EXT[fmt]}"
                    f", or leave out --format/--compress.")
    if getattr(args, "exclude", None) and not selection:
        return fail("--exclude only applies with --all, --today or "
                    "--yesterday.")

    upload_to = getattr(args, "upload_to", None)
    wants_upload = getattr(args, "upload", False) or upload_to is not None
    if getattr(args, "delete_local", False) and not wants_upload:
        return fail("--delete-local only applies with --upload.")
    dest = None
    if wants_upload:
        # Before anything is exported: rclone and the remote are there.
        from fairy.archive.upload import UploadError
        from fairy.subcommands.upload import destination
        try:
            dest = destination(upload_to)
        except UploadError as exc:
            return fail(f"{exc} Nothing was exported.")

    if several:
        try:
            candidates = _named_candidates(missions)
        except locate.LocateError as exc:
            return fail(f"{exc} Nothing was exported.")
        return _run_batch(args, console, candidates, "", fmt, compression,
                          named=True, dest=dest)

    if selection:
        try:
            # --all: what `list --not-exported` shows.
            # Pruned missions have nothing complete left to export.
            rows, _total = index.query(
                exported=False if all_mode else None, pruned=False,
                limit=None)
        except index.IndexUnavailableError as exc:
            return fail(str(exc))
        if all_mode:
            candidates = rows
            what = "not already exported"
        else:
            day = datetime.now().astimezone().date()
            if yesterday_mode:
                day -= timedelta(days=1)
            candidates = [r for r in rows
                         if _local_date(r["created_at"]) == day]
            what = "recorded yesterday" if yesterday_mode else \
                "recorded today"
        return _run_batch(args, console, candidates, what, fmt,
                          compression, dest=dest)

    try:
        crate = locate.resolve_archive(missions[0] if missions else "1")
    except locate.LocateError as exc:
        return fail(str(exc))

    result = _export_one(crate, getattr(args, "output", None), fmt,
                         compression, getattr(args, "force", False), console,
                         quiet=as_json)
    if not result["ok"]:
        if as_json:
            return json_error(result["error"], result=result)
        console.print(f"[red]{result['error']}[/red]")
        return 1

    if not as_json:
        _print_result(result, console)
    uploaded = _upload(result, dest, getattr(args, "delete_local", False),
                       console, as_json)
    if as_json:
        if not uploaded:
            return json_error(result["upload"]["error"], result=result)
        print_json(result)
    return 0 if uploaded else 1


class ExportVerb(VerbExtension):
    """Package a saved mission into one portable file for sharing."""

    def add_arguments(self, parser, cli_name):
        parser.add_argument(
            "mission", nargs="*",
            help="missions to export: number (1 = newest), archive path, or "
                 "mission ID; several may be given. Defaults to the most "
                 "recent mission. Not used with --all/--today/--yesterday.")
        parser.add_argument(
            "--all", action="store_true",
            help="export every saved mission that hasn't been successfully "
                 "exported yet")
        parser.add_argument(
            "--today", action="store_true",
            help="export every mission recorded today")
        parser.add_argument(
            "--yesterday", action="store_true",
            help="export every mission recorded yesterday")
        parser.add_argument(
            "--exclude", "-e", action="append", metavar="MISSION_ID",
            help="mission ID to skip; repeatable. Only applies with "
                 "--all/--today/--yesterday")
        parser.add_argument(
            "--output", "-o",
            help="output file (single mission), or a directory to write "
                 "<mission>.<ext> into — required to be a directory when "
                 "exporting more than one mission (default: current "
                 "directory)")
        parser.add_argument(
            "--format", choices=FORMATS,
            help="bundle format (default: the -o file's extension, else "
                 "zip). tar.gz and tar.zst are compressed tar files; tar.gz "
                 "for recipients without zstd")
        parser.add_argument(
            "--compress", "-z", action="store_true",
            help="compress the bundle: a zip is deflated (files that are "
                 "already compressed are stored as they are), a tar becomes "
                 ".tar.zst. "
                 "Bags recorded with rosbag2's defaults often shrink by half or "
                 "more")
        parser.add_argument(
            "--force", action="store_true",
            help="overwrite output files that already exist")
        parser.add_argument(
            "--upload", action="store_true",
            help="copy each bundle to cloud storage once it's written, with "
                 "rclone, to the destination saved with `setup --upload-to`")
        parser.add_argument(
            "--upload-to", metavar="DEST",
            help="like --upload, to this rclone destination (e.g. "
                 "lab-nas:fairy/heron)")
        parser.add_argument(
            "--delete-local", action="store_true",
            help="with --upload: delete each local bundle once rclone has "
                 "compared it with the uploaded copy")
        parser.add_argument(
            "--yes", "-y", action="store_true",
            help="export --all/--today/--yesterday without asking "
                 "(implied by --json)")
        parser.add_argument(
            "--json", action="store_true",
            help="machine-readable output for scripts")
        parser.add_argument(
            "--debug", action="store_true",
            help="verbose logging to stderr (for engineers)")

    def main(self, *, args):
        return guarded_main(run, args)
