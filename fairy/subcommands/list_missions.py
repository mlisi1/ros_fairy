"""ros2 fairy list — table of saved missions from the SQLite index."""

from datetime import datetime

from rich.console import Console
from rich.table import Table

from fairy.archive import assembler, index
from fairy.subcommands import (
    VerbExtension,
    _configure_logging,
    guarded_main,
    json_error,
    print_json,
)
from fairy.ui.review import human_size
from fairy.utils import paths
from fairy.utils.topic_health import humanize_duration


def _fmt_date(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime(
            "%Y-%m-%d %H:%M")
    except ValueError:
        return iso


def _local_date(iso: str):
    """The calendar date (in local time) a mission's created_at falls on, or
    None if it can't be parsed — used only to group same-day rows."""
    try:
        return datetime.fromisoformat(iso).astimezone().date()
    except ValueError:
        return None


_QUALITY_CELL = {
    "degraded": "[yellow]partial[/yellow]",
    "poor": "[red]poor[/red]",
}


def _quality_cell(value: str | None) -> str:
    return _QUALITY_CELL.get(value or "", "")


def _dates_problem(since: str | None, until: str | None) -> str | None:
    """Why --since/--until can't be used, or None. A date that isn't one
    used to find nothing, as if there were no missions."""
    parsed = {}
    for flag, value in (("--since", since), ("--until", until)):
        if value is None:
            continue
        try:
            parsed[flag] = datetime.fromisoformat(value)
        except ValueError:
            return (f"{flag}: '{value}' isn't a date; write it as "
                    "YYYY-MM-DD, e.g. 2026-10-19.")
    if len(parsed) == 2 and \
            parsed["--since"].date() > parsed["--until"].date():
        return f"--since ({since}) is after --until ({until})."
    return None


def _export_cell(export: dict | None) -> str:
    """✓ exported; ✓↑ exported and uploaded (or marked uploaded)."""
    if not export:
        return ""
    return "[green]✓↑[/green]" if export.get("uploaded_at") \
        else "[green]✓[/green]"


def run(args, console: Console | None = None) -> int:
    _configure_logging(getattr(args, "debug", False))
    console = console or Console()
    as_json = getattr(args, "json", False)
    show_all = getattr(args, "all", False)
    reverse = getattr(args, "reverse", False)
    limit = getattr(args, "limit", None)
    if limit is None:
        limit = 20
    if not show_all and limit < 1:
        message = (f"--limit must be 1 or more (got {limit}). Use --all to "
                   "show every mission.")
        if as_json:
            return json_error(message)
        console.print(f"[red]{message}[/red]")
        return 1

    problem = _dates_problem(getattr(args, "since", None),
                             getattr(args, "until", None))
    if problem:
        if as_json:
            return json_error(problem)
        console.print(f"[red]{problem}[/red]")
        return 1

    if not paths.index_db_path().is_file():
        if as_json:
            print_json({"missions": [], "total": 0, "shown": 0})
        else:
            console.print("No missions have been saved on this robot yet.")
        return 0

    try:
        rows, total = index.query(
            operator=getattr(args, "operator", None),
            location=getattr(args, "location", None),
            since=getattr(args, "since", None),
            until=getattr(args, "until", None),
            quality=getattr(args, "quality", None),
            search=getattr(args, "search", None),
            exported=getattr(args, "exported", None),
            pruned=getattr(args, "pruned", None),
            uploaded=getattr(args, "uploaded", None),
            limit=None if show_all else limit,
            oldest_first=reverse)
    except index.IndexUnavailableError as exc:
        if as_json:
            return json_error(str(exc))
        console.print(f"[red]{exc}[/red]")
        return 1

    if as_json:
        # Rows are already plain dicts of index columns (all JSON-native).
        print_json({"missions": rows, "total": total, "shown": len(rows)})
        return 0

    if not rows:
        console.print("No missions found.")
        return 0

    # The query picks the newest missions (--reverse: the oldest), closest
    # first; print them the other way round, so the one picked first lands
    # at the bottom, right above the prompt: the newest, or the oldest.
    rows = rows[::-1]

    show_path = getattr(args, "path", False)
    table = Table(border_style="dim")
    table.add_column("Date")
    # Fixed-width ("m-YYYYMMDD-HHMMSS-xxxx"), no_wrap so it's always copyable
    # as one contiguous string — this is the identifier `ros2 fairy export`,
    # `verify` and `diff` accept, so an operator can paste it straight from
    # here instead of hunting through archive paths.
    table.add_column("Mission ID", no_wrap=True, style="dim")
    table.add_column("Mission")
    table.add_column("Location")
    table.add_column("Operator")
    table.add_column("Duration", justify="right")
    table.add_column("Size", justify="right")
    table.add_column("⚠", justify="right")
    table.add_column("Data")
    # Narrow on purpose: the table is already tight at 120 columns. When
    # and where are in --json.
    table.add_column("Exp", justify="center", no_wrap=True)
    if show_path:
        table.add_column("Path")
    for i, row in enumerate(rows):
        goal = row["goal"]
        if len(goal) > 40:
            goal = goal[:39] + "…"
        cells = [
            _fmt_date(row["created_at"]),
            row["mission_id"],
            goal,
            row["location"],
            row["operator"],
            humanize_duration(row["duration_s"]) if row["duration_s"] else "",
            # Pruned: the size it had, but it isn't on disk any more.
            "[dim]pruned[/dim]" if row.get("pruned_at") else
            human_size(row["size_bytes"]) if row["size_bytes"] else "",
            str(row["warning_count"]) if row["warning_count"] else "",
            _quality_cell(row.get("data_quality")),
            _export_cell(row.get("export")),
        ]
        if show_path:
            cells.append(row["archive_path"])
        # A rule between two rows landing on different calendar days makes a
        # busy multi-day list scannable at a glance.
        next_day = _local_date(rows[i + 1]["created_at"]) if i + 1 < len(rows) \
            else None
        end_section = next_day is not None and next_day != _local_date(
            row["created_at"])
        table.add_row(*cells, end_section=end_section)
    console.print(table)
    if total > len(rows):
        which = "oldest" if reverse else "latest"
        console.print(f"Showing the {which} {len(rows)} of {total} missions "
                      "(--all to show every one)")
    broken = assembler.find_incomplete_crates()
    if broken:
        n = len(broken)
        console.print(f"[yellow]{n} incomplete mission save"
                      f"{'s' if n != 1 else ''} not shown — run "
                      "[bold]ros2 fairy doctor[/bold] for details.[/yellow]")
    return 0


class ListVerb(VerbExtension):
    """List the missions saved on this robot."""

    def add_arguments(self, parser, cli_name):
        parser.add_argument("--debug", action="store_true",
                            help="verbose logging to stderr (for engineers)")
        parser.add_argument("--operator", help="filter by operator name")
        parser.add_argument("--location", help="filter by location")
        parser.add_argument("--since", metavar="YYYY-MM-DD",
                            help="only missions on or after this date")
        parser.add_argument("--until", metavar="YYYY-MM-DD",
                            help="only missions up to this date")
        parser.add_argument("--search", metavar="WORDS",
                            help="only missions whose goal or notes contain "
                                 "every word (quote a phrase to keep it "
                                 "together)")
        parser.add_argument("--quality", choices=["ok", "degraded", "poor"],
                            help="only missions with this data-quality verdict")
        exported = parser.add_mutually_exclusive_group()
        exported.add_argument("--exported", action="store_true",
                              default=None,
                              help="only missions exported at least once")
        exported.add_argument("--not-exported", dest="exported",
                              action="store_false",
                              help="only missions never exported (what "
                                   "`export --all` would export)")
        pruned = parser.add_mutually_exclusive_group()
        pruned.add_argument("--pruned", action="store_true", default=None,
                            help="only missions whose recordings were "
                                 "pruned (`ros2 fairy prune`)")
        pruned.add_argument("--not-pruned", dest="pruned",
                            action="store_false",
                            help="only missions that still have their "
                                 "recordings")
        uploaded = parser.add_mutually_exclusive_group()
        uploaded.add_argument("--uploaded", action="store_true",
                              default=None,
                              help="only missions whose export was uploaded "
                                   "(or marked uploaded)")
        uploaded.add_argument("--not-uploaded", dest="uploaded",
                              action="store_false",
                              help="only missions not uploaded; with "
                                   "--exported, what `upload --all` would "
                                   "upload or mark")
        parser.add_argument("--limit", type=int, default=20,
                            help="show the latest N missions (default 20)")
        parser.add_argument("--all", action="store_true",
                            help="show every mission (overrides --limit)")
        parser.add_argument(
            "--reverse", "-r", action="store_true",
            help="the oldest missions instead of the latest, printed newest "
                 "first so the oldest is last, above the prompt (with --json: "
                 "oldest first)")
        parser.add_argument("--path", action="store_true",
                            help="also show archive directory paths")
        parser.add_argument("--json", action="store_true",
                            help="machine-readable output for scripts")

    def main(self, *, args):
        return guarded_main(run, args)
