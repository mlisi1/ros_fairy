"""ros2 fairy prune — free disk space by removing the recordings of missions
already exported, keeping everything else.

A mission's recordings go only once it was exported; the bundle isn't
looked for, since it's usually uploaded elsewhere and deleted (see
archive/prune.py for the rule). The operator's name is always asked (or
given with --by) and recorded in the mission, with the export. The files are
deleted through sudo, so the system's auth log keeps the command next to
the account.
"""

import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    TaskProgressColumn,
    TextColumn,
    TimeRemainingColumn,
)
from rich.prompt import Prompt
from rich.table import Table

from fairy.archive import index, locate
from fairy.archive import prune as pruning
from fairy.subcommands import (
    VerbExtension,
    _configure_logging,
    confirm,
    guarded_main,
    json_error,
    print_json,
    refuse_without_access,
)
from fairy.ui.review import human_size


def _select(args) -> tuple[list[Path], dict[str, dict]]:
    """(archives to consider, mission ID -> export record). Raises
    LocateError or IndexUnavailableError."""
    rows, _ = index.query(limit=None)
    exports = {r["mission_id"]: r["export"] for r in rows if r.get("export")}
    missions = getattr(args, "mission", None) or []
    if missions:
        crates: list[Path] = []
        for identifier in missions:
            crate = locate.resolve_archive(identifier)
            if crate.resolve() not in {c.resolve() for c in crates}:
                crates.append(crate)
        return crates, exports
    cutoff = datetime.now().astimezone() - timedelta(days=args.older_than)
    old = []
    for row in rows:
        try:
            created = datetime.fromisoformat(row["created_at"])
        except ValueError:
            continue
        if created <= cutoff:
            old.append(row)
    old.sort(key=lambda r: r["created_at"])
    return [Path(r["archive_path"]) for r in old], exports


def _plans(crates: list[Path], exports: dict[str, dict]
           ) -> list[pruning.Plan]:
    plans: list[pruning.Plan] = []
    for crate in crates:
        export = None
        try:
            export = exports.get(locate.load_record(crate)
                                 .identity.mission_id)
        except locate.LocateError:
            pass  # plan() says why it can't be read
        plans.append(pruning.plan(crate, export))
    return plans


def _progress(console: Console, quiet: bool) -> Progress:
    return Progress(TextColumn("{task.description}"), BarColumn(),
                    TaskProgressColumn(), TextColumn("{task.fields[detail]}"),
                    TimeRemainingColumn(), console=console, transient=True,
                    disable=quiet)


def _date(p: pruning.Plan) -> str:
    return p.created_at.astimezone().strftime("%Y-%m-%d") \
        if p.created_at else ""


def _exported(p: pruning.Plan) -> str:
    if p.finishing:
        return "[dim]already recorded; finishing an interrupted prune[/dim]"
    export = p.export or {}
    when = export.get("exported_at") or ""
    try:
        when = datetime.fromisoformat(when).astimezone().strftime("%Y-%m-%d")
    except ValueError:
        pass
    name = Path(export["bundle_path"]).name if export.get("bundle_path") \
        else "?"
    if export.get("uploaded_to"):
        from fairy.archive.upload import where
        return (f"{when}  {name}, uploaded to "
                f"{where(export['uploaded_to'], export.get('uploaded_how'))}")
    return f"{when}  {name}"


def _show(console: Console, go: list[pruning.Plan]) -> None:
    table = Table(border_style="dim")
    table.add_column("Date")
    table.add_column("Mission ID", no_wrap=True, style="dim")
    table.add_column("Frees", justify="right")
    table.add_column("Exported", overflow="fold")
    for p in go:
        table.add_row(_date(p), p.mission_id, human_size(p.size),
                      _exported(p))
    console.print(table)


def _skipped(console: Console, plans: list[pruning.Plan]) -> None:
    for p in plans:
        if p.problems:
            console.print(f"[red]Skipped[/red] {p.mission_id}: "
                          f"{'; '.join(p.problems)}")


def _plan_json(p: pruning.Plan) -> dict:
    export = p.export or {}
    return {"mission_id": p.mission_id, "archive": str(p.crate),
            "bytes": p.size, "files": p.files,
            "exported_at": export.get("exported_at"),
            "bundle": export.get("bundle_path"),
            "uploaded_to": export.get("uploaded_to"),
            "uploaded_how": export.get("uploaded_how"),
            "problems": p.problems, "finishing": p.finishing,
            "nothing_to_do": p.nothing_to_do}


def _ask_name(console: Console) -> str:
    by = ""
    while not by:
        by = Prompt.ask("Your full name (recorded in each mission pruned)",
                        console=console).strip()
    return by


def _have_sudo(console: Console) -> bool:
    if os.geteuid() == 0:
        return True
    if shutil.which("sudo") is None:
        return False
    console.print("[dim]Deleting the recordings goes through sudo, which may "
                  "ask for your password.[/dim]")
    # Not `sudo -v`: it asks a NOPASSWD sudoer for a password too, when
    # another rule (the sudo group's) would want one.
    return subprocess.run(["sudo", "true"]).returncode == 0


def run(args, console: Console | None = None) -> int:
    _configure_logging(getattr(args, "debug", False))
    as_json = getattr(args, "json", False)
    console = console or Console(stderr=as_json)

    def fail(message: str, code: int = 1) -> int:
        if as_json:
            return json_error(message, code)
        console.print(f"[red]{message}[/red]")
        return code

    refused = refuse_without_access(console, as_json)
    if refused is not None:
        return refused
    missions = getattr(args, "mission", None) or []
    older_than = getattr(args, "older_than", None)
    if bool(missions) == (older_than is not None):
        return fail("Name the missions to prune, or give --older-than DAYS "
                    "(one of the two).", 2)
    if older_than is not None and older_than < 0:
        return fail(f"--older-than must be 0 or more days (got "
                    f"{older_than}).", 2)
    dry_run = getattr(args, "dry_run", False)
    yes = getattr(args, "yes", False) or as_json
    by = (getattr(args, "by", None) or "").strip() or None
    if not dry_run and by is None and (as_json or not sys.stdin.isatty()):
        return fail("Pruning records your name: give it with --by "
                    "\"First Last\" (there's no terminal to ask on).", 2)
    try:
        crates, exports = _select(args)
    except (locate.LocateError, index.IndexUnavailableError) as exc:
        return fail(f"{exc} Nothing was pruned.")
    if not crates:
        if as_json:
            print_json({"pruned": 0, "failed": 0, "freed_bytes": 0,
                        "results": [], "skipped": []})
        else:
            console.print(f"No missions older than {older_than} days.")
        return 0

    plans = _plans(crates, exports)
    go = [p for p in plans if not p.problems and p.nothing_to_do is None]
    skipped = [p for p in plans if p.problems]
    if not as_json:
        _skipped(console, plans)
        done = [p for p in plans if p.nothing_to_do]
        if done and missions:
            for p in done:
                console.print(f"[dim]{p.mission_id}: {p.nothing_to_do}."
                              "[/dim]")

    if not go:
        if as_json:
            print_json({"pruned": 0, "failed": 0, "freed_bytes": 0,
                        "results": [],
                        "skipped": [_plan_json(p) for p in skipped]})
        else:
            console.print("Nothing to prune.")
        return 1 if skipped and missions else 0

    total = sum(p.size for p in go)
    if dry_run:
        if as_json:
            print_json({"dry_run": True, "would_prune": len(go),
                        "would_free_bytes": total,
                        "missions": [_plan_json(p) for p in go],
                        "skipped": [_plan_json(p) for p in skipped]})
        else:
            _show(console, go)
            console.print(f"Would free {human_size(total)} from {len(go)} "
                          "mission(s). Dry run: nothing was changed.")
        return 0

    if not as_json:
        _show(console, go)
        console.print(
            f"{len(go)} mission(s): their recordings' data files will be "
            f"deleted, freeing {human_size(total)}. Everything else stays, "
            "each recording's metadata.yaml included. The exported bundles "
            "aren't checked: make sure they're kept somewhere safe, or "
            "these recordings are gone for good.")
    if by is None:
        by = _ask_name(console)
    question = f"Delete the recordings of {len(go)} mission(s)?"
    if not confirm(question, default=False, console=console,
                   assume_yes=yes):
        console.print("Nothing was changed.")
        return 0
    if not _have_sudo(console):
        return fail("Deleting the recordings needs administrator (sudo) "
                    "rights, through sudo or as root. Nothing was changed.")

    results = []
    with _progress(console, as_json) as progress:
        task = progress.add_task("Pruning", total=total or 1,
                                 detail=f"0/{len(go)} missions")
        for i, p in enumerate(go, start=1):
            entry = _plan_json(p) | {"ok": False}
            try:
                freed = pruning.apply(p, by)
            except subprocess.CalledProcessError:
                entry["error"] = ("deleting the files failed; the record "
                                  "says pruned: run prune on it again to "
                                  "finish")
            except Exception as exc:
                entry["error"] = str(exc)
            else:
                entry |= {"ok": True, "freed_bytes": freed}
            results.append(entry)
            progress.update(task, advance=p.size,
                            detail=f"{i}/{len(go)} missions")
            if not as_json:
                # Printed above the bar, which stays at the bottom.
                if entry["ok"]:
                    progress.console.print(
                        f"[green]Pruned[/green] {p.mission_id}: freed "
                        f"{human_size(entry['freed_bytes'])}")
                else:
                    progress.console.print(
                        f"[red]Failed[/red] {p.mission_id}: "
                        f"{entry['error']}")
    ok = [r for r in results if r["ok"]]
    freed_total = sum(r["freed_bytes"] for r in ok)
    if as_json:
        print_json({"pruned": len(ok), "failed": len(results) - len(ok),
                    "freed_bytes": freed_total, "results": results,
                    "skipped": [_plan_json(p) for p in skipped]})
    else:
        console.print(f"Done: {len(ok)} pruned, {len(results) - len(ok)} "
                      f"failed; {human_size(freed_total)} freed.")
    return 0 if len(ok) == len(results) else 1


class PruneVerb(VerbExtension):
    """Free disk space: delete the recordings of exported missions, keeping
    everything else."""

    def add_arguments(self, parser, cli_name):
        parser.add_argument(
            "mission", nargs="*",
            help="missions to prune: number (1 = newest), archive path, or "
                 "mission ID; several may be given. Or --older-than.")
        parser.add_argument(
            "--older-than", type=int, metavar="DAYS",
            help="every mission saved at least DAYS days ago")
        parser.add_argument(
            "--dry-run", "-n", action="store_true",
            help="show what would be pruned; change nothing")
        parser.add_argument(
            "--by", metavar="NAME",
            help="your full name, recorded in each mission pruned (asked "
                 "when not given)")
        parser.add_argument(
            "--yes", "-y", action="store_true",
            help="don't ask before deleting (implied by --json)")
        parser.add_argument(
            "--json", action="store_true",
            help="machine-readable output for scripts (needs --by)")
        parser.add_argument(
            "--debug", action="store_true",
            help="verbose logging to stderr (for engineers)")

    def main(self, *, args):
        return guarded_main(run, args)
