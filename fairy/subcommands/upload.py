"""ros2 fairy upload — copy exported bundles to cloud storage, with rclone.

The storage is an rclone remote set up once with ``rclone config``; the
destination is given with ``--to`` or saved with ``setup --upload-to``.
Each bundle goes with its ``.sha256`` file, is checked against its export
record first (a bundle changed since export isn't uploaded), and the upload
is recorded in the index, so ``upload --all`` uploads only what hasn't
been. ``--delete-local`` deletes the local bundle once rclone has compared
the two copies. ``export --upload`` does the same right after exporting.

``--mark-only`` records missions uploaded some other way (by hand, before
fairy could): nothing is copied or checked, the destination is recorded as
given, and the bundle doesn't have to be here any more.
"""

from pathlib import Path

from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.prompt import Confirm  # noqa: F401 (tests patch Confirm.ask)

from fairy.archive import index, locate
from fairy.archive import upload as uploading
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


def destination(given: str | None) -> str:
    """The destination to upload to: ``given``, else the one saved with
    ``setup --upload-to``. Raises UploadError when there's none, or rclone
    can't reach it from this account."""
    if given is None or not given.strip():
        from fairy.harvest import robot_identity
        try:
            given = robot_identity.harvest().get("upload_to")
        except robot_identity.RobotIdentityError:
            given = None
        if not given:
            raise uploading.UploadError(
                "No upload destination: give one (an rclone remote, e.g. "
                "lab-nas:fairy), or save it with `ros2 fairy setup "
                "--upload-to DEST`.")
    given = given.strip()
    if uploading.remote_name(given) is None and not given.startswith(":"):
        # A folder here: recorded as it can be found again.
        given = str(Path(given).expanduser().absolute()) + \
            ("/" if given.endswith("/") else "")
    problem = uploading.destination_problem(given)
    if problem:
        raise uploading.UploadError(problem)
    return given


def send(mission_id: str, bundle: Path, dest: str, delete_local: bool,
         console: Console) -> dict:
    """Upload one exported bundle and record it. Never raises: the result
    says ``ok`` and either where it went or the ``error``."""
    size = bundle.stat().st_size if bundle.is_file() else 0
    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(), DownloadColumn(), TransferSpeedColumn(),
        TimeRemainingColumn(), console=console, transient=True)
    try:
        with progress:
            task = progress.add_task("Uploading", total=size or None)

            def advance(done: int, total: int) -> None:
                progress.update(task, completed=done,
                                total=total or size or None)
            done = uploading.upload(bundle, dest, delete_local, advance)
    except (uploading.UploadError, OSError) as exc:
        return {"mission_id": mission_id, "bundle": str(bundle), "ok": False,
                "error": str(exc)}
    try:
        index.mark_uploaded(mission_id, done.destination)
    except Exception as exc:
        return {"mission_id": mission_id, "bundle": str(bundle), "ok": False,
                "destination": done.destination,
                "error": f"uploaded to {done.destination}, but it couldn't "
                         f"be recorded in the index: {exc}"}
    return {"mission_id": mission_id, "bundle": str(bundle), "ok": True,
            "destination": done.destination, "size_bytes": size,
            "checked_by": done.checked_by or None,
            "local_deleted": done.local_deleted}


def describe(result: dict) -> str:
    """One line for a finished upload."""
    if not result["ok"]:
        return f"[red]Upload failed[/red] {result['mission_id']}: " \
               f"{result['error']}"
    line = f"[green]Uploaded[/green] {result['mission_id']} → " \
           f"{result['destination']}"
    if result.get("local_deleted"):
        how = "by hash" if result.get("checked_by") == "hash" else \
            "by size only: the storage keeps no hash rclone can compare"
        line += f"\n  [dim]local bundle deleted; copy checked {how}[/dim]"
    return line


def _mark(args, console: Console, as_json: bool, fail) -> int:
    """upload --mark-only: record exported missions as uploaded, copying
    and checking nothing."""
    missions = getattr(args, "mission", None) or []
    if isinstance(missions, str):
        missions = [missions]
    dest = (getattr(args, "to", None) or "").strip()
    if not dest:
        from fairy.harvest import robot_identity
        try:
            dest = robot_identity.harvest().get("upload_to") or ""
        except robot_identity.RobotIdentityError:
            dest = ""
    if not dest:
        return fail("Say where they were uploaded with --to (any text, e.g. "
                    "\"onedrive:Missions\" or \"lab NAS\"), or save a "
                    "destination with `ros2 fairy setup --upload-to`. "
                    "Nothing was marked.")

    todo: list[str] = []
    if getattr(args, "all", False):
        try:
            rows, _ = index.query(exported=True, uploaded=False, limit=None,
                                  oldest_first=True)
        except index.IndexUnavailableError as exc:
            return fail(str(exc))
        todo = [r["mission_id"] for r in rows]
        if not todo:
            if as_json:
                print_json({"marked": 0, "results": []})
            else:
                console.print("Nothing to mark: every exported mission is "
                              "already marked uploaded.")
            return 0
    else:
        try:
            for identifier in missions or ["1"]:
                mission_id = locate.load_record(locate.resolve_archive(
                    identifier)).identity.mission_id
                if mission_id in todo:
                    continue
                if index.export_record(mission_id) is None:
                    raise locate.LocateError(
                        f"{mission_id} was never exported, so there's no "
                        "bundle to have uploaded: export it first.")
                todo.append(mission_id)
        except locate.LocateError as exc:
            return fail(f"{exc} Nothing was marked.")

    if not as_json:
        console.print(f"{len(todo)} mission(s) to mark as uploaded to "
                      f"{dest}. Nothing is copied or checked: make sure "
                      "the copies are there.")
    if getattr(args, "all", False) and not confirm(
            f"Mark {len(todo)} exported mission(s) as uploaded?",
            default=True, console=console,
            assume_yes=getattr(args, "yes", False) or as_json):
        return 0
    results = []
    for mission_id in todo:
        index.mark_uploaded(mission_id, dest, how="marked")
        results.append({"mission_id": mission_id, "ok": True,
                        "destination": dest, "marked": True})
        if not as_json:
            console.print(f"[green]Marked[/green] {mission_id} as uploaded "
                          f"to {dest}")
    if as_json:
        print_json({"marked": len(results), "results": results})
    return 0


def _bundle_of(mission_id: str, pruned: bool = False) -> Path:
    """The local bundle of an exported mission. Raises LocateError (in
    plain words) when it was never exported or the bundle is gone."""
    record = index.export_record(mission_id)
    if record is None:
        raise locate.LocateError(
            f"{mission_id} was never exported: export it first (or use "
            "`ros2 fairy export --upload`).")
    bundle = Path(record["bundle_path"])
    if not bundle.is_file():
        again = "" if pruned else " Export it again to upload it."
        went = uploading.where(record.get("uploaded_to"),
                               record.get("uploaded_how"))
        where = f" It was uploaded to {went}." if went else ""
        raise locate.LocateError(
            f"{mission_id}: its bundle {bundle} isn't there any more."
            f"{where}{again}")
    return bundle


def _check_bundle(mission_id: str, bundle: Path, console: Console) -> None:
    """Refuse a bundle that changed since it was exported."""
    record = index.export_record(mission_id) or {}
    with console.status(f"Checking {bundle.name}…"):
        digest = fsio.sha256_file(bundle)
    if digest != record.get("sha256"):
        raise locate.LocateError(
            f"{mission_id}: {bundle} isn't the bundle that was exported "
            "(its sha256 differs). Export the mission again.")


def run(args, console: Console | None = None) -> int:
    _configure_logging(getattr(args, "debug", False))
    as_json = getattr(args, "json", False)
    console = console or Console(stderr=as_json)

    def fail(message: str) -> int:
        if as_json:
            return json_error(message)
        console.print(f"[red]{message}[/red]")
        return 1

    missions = getattr(args, "mission", None) or []
    if isinstance(missions, str):
        missions = [missions]
    all_mode = getattr(args, "all", False)
    if all_mode and missions:
        return fail("Give missions, or --all — not both.")
    delete_local = getattr(args, "delete_local", False)
    yes = getattr(args, "yes", False) or as_json
    if getattr(args, "mark_only", False):
        if delete_local:
            return fail("--delete-local can't be used with --mark-only: "
                        "nothing is uploaded or checked.")
        return _mark(args, console, as_json, fail)

    try:
        dest = destination(getattr(args, "to", None))
    except uploading.UploadError as exc:
        return fail(f"{exc} Nothing was uploaded.")

    # (mission_id, bundle) to upload, in order.
    todo: list[tuple[str, Path]] = []
    if all_mode:
        try:
            rows, _ = index.query(exported=True, uploaded=False, limit=None,
                                  oldest_first=True)
        except index.IndexUnavailableError as exc:
            return fail(str(exc))
        gone = 0
        for row in rows:
            export = row["export"] or {}
            bundle = Path(export["bundle_path"])
            if bundle.is_file():
                todo.append((row["mission_id"], bundle))
            else:
                gone += 1
        if gone and not as_json:
            console.print(f"[dim]{gone} exported mission(s) not uploaded "
                          "have no bundle here any more: skipped.[/dim]")
        if not todo:
            if as_json:
                print_json({"uploaded": 0, "failed": 0, "results": []})
            else:
                console.print("Nothing to upload.")
            return 0
    else:
        seen: set[str] = set()
        try:
            for identifier in missions or ["1"]:
                record = locate.load_record(
                    locate.resolve_archive(identifier))
                mission_id = record.identity.mission_id
                if mission_id in seen:
                    continue
                seen.add(mission_id)
                todo.append((mission_id, _bundle_of(
                    mission_id, record.provenance.bags_pruned is not None)))
        except locate.LocateError as exc:
            return fail(f"{exc} Nothing was uploaded.")

    total = sum(b.stat().st_size for _, b in todo)
    if not as_json:
        console.print(f"{len(todo)} bundle(s), {human_size(total)}, to "
                      f"{dest}.")
    if all_mode and not confirm(
            f"Upload {len(todo)} bundle(s) not uploaded yet?", default=True,
            console=console, assume_yes=yes):
        return 0

    results = []
    for mission_id, bundle in todo:
        try:
            _check_bundle(mission_id, bundle, console)
        except locate.LocateError as exc:
            result = {"mission_id": mission_id, "bundle": str(bundle),
                      "ok": False, "error": str(exc)}
        else:
            result = send(mission_id, bundle, dest, delete_local, console)
        results.append(result)
        if not as_json:
            console.print(describe(result), highlight=False)

    ok = sum(1 for r in results if r["ok"])
    if as_json:
        if len(results) == 1 and not all_mode and not missions[1:]:
            if not ok:
                return json_error(str(results[0]["error"]), result=results[0])
            print_json(results[0])
        else:
            print_json({"uploaded": ok, "failed": len(results) - ok,
                        "results": results})
    elif len(results) > 1:
        console.print(f"Done: {ok} uploaded, {len(results) - ok} failed.")
    return 0 if ok == len(results) else 1


class UploadVerb(VerbExtension):
    """Copy exported missions to cloud storage (with rclone)."""

    def add_arguments(self, parser, cli_name):
        parser.add_argument(
            "mission", nargs="*",
            help="exported missions to upload: number (1 = newest), archive "
                 "path, or mission ID; several may be given. Defaults to "
                 "the most recent mission. Not used with --all")
        parser.add_argument(
            "--all", action="store_true",
            help="upload every exported bundle not uploaded yet")
        parser.add_argument(
            "--to", metavar="DEST",
            help="an rclone destination, e.g. lab-nas:fairy/heron (default: "
                 "the one saved with `setup --upload-to`)")
        parser.add_argument(
            "--delete-local", action="store_true",
            help="delete each local bundle once rclone has compared it with "
                 "the uploaded copy")
        parser.add_argument(
            "--mark-only", action="store_true",
            help="record the missions as uploaded (some other way, e.g. by "
                 "hand) without copying or checking anything; --to is then "
                 "any text saying where (default: the saved destination)")
        parser.add_argument(
            "--yes", "-y", action="store_true",
            help="upload (or mark) --all without asking (implied by --json)")
        parser.add_argument(
            "--json", action="store_true",
            help="machine-readable output for scripts")
        parser.add_argument(
            "--debug", action="store_true",
            help="verbose logging to stderr (for engineers)")

    def main(self, *, args):
        return guarded_main(run, args)
