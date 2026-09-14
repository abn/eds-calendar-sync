"""
Command-line interface for EDS Calendar Sync.
"""

import logging
import os
import signal
import threading
import time
from configparser import ConfigParser
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Annotated
from typing import NoReturn

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from eds_calendar_sync import skills as skilllib
from eds_calendar_sync.automation import ChangeBudgetExceeded
from eds_calendar_sync.automation import NonInteractiveError
from eds_calendar_sync.automation import confirm as _agent_confirm
from eds_calendar_sync.db import get_all_calendar_ids
from eds_calendar_sync.db import migrate_calendar_id
from eds_calendar_sync.db import query_status_all_pairs
from eds_calendar_sync.eds_client import get_calendar_display_info
from eds_calendar_sync.exit_codes import ExitCode
from eds_calendar_sync.exit_codes import worst
from eds_calendar_sync.models import CalendarPairConfig
from eds_calendar_sync.models import CalendarSyncError
from eds_calendar_sync.models import SyncConfig
from eds_calendar_sync.models import SyncLockedError
from eds_calendar_sync.models import default_config_path
from eds_calendar_sync.models import default_state_db_path
from eds_calendar_sync.output import Envelope
from eds_calendar_sync.output import emit_json
from eds_calendar_sync.output import json_error
from eds_calendar_sync.sync import CalendarSynchronizer

# ---------------------------------------------------------------------------
# Typer app
# ---------------------------------------------------------------------------

app = typer.Typer(
    no_args_is_help=True,
    rich_markup_mode="rich",
    help="Bidirectional calendar sync between work and personal calendars via EDS.",
)

# Data output -> stdout; diagnostics/logs -> stderr, so a single JSON document
# on stdout is never corrupted by log lines.
console = Console()
err_console = Console(stderr=True)


# ---------------------------------------------------------------------------
# Global state shared across subcommands
# ---------------------------------------------------------------------------


@dataclass
class _State:
    # None means "not set on the CLI" — resolved via env/XDG by the accessors
    # below, so an explicit --config/--state-db still wins over env and config.
    config_path: Path | None = None
    state_db: Path | None = None
    verbose: bool = False
    output: str = "rich"
    quiet: bool = False
    no_color: bool = False
    non_interactive: bool = False
    result_file: Path | None = None
    max_changes: int | None = None
    timeout: float | None = None
    log_file: Path | None = None
    log_format: str = "text"
    progress: bool = False
    run_id: str = ""
    budget: object | None = None


state = _State()


def _config_path() -> Path:
    """Effective config path: --config, else EDS_CALENDAR_SYNC_CONFIG, else XDG."""
    return state.config_path or default_config_path()


def _state_db_path(global_defaults: dict[str, str] | None = None) -> Path:
    """Effective state DB path: --state-db > env > config > XDG/legacy default."""
    if state.state_db is not None:
        return state.state_db
    env = os.environ.get("EDS_CALENDAR_SYNC_STATE_DB")
    if env:
        return Path(env).expanduser()
    if global_defaults:
        raw = global_defaults.get("state_db_path")
        if raw:
            return Path(raw).expanduser()
    return default_state_db_path()


def _write_result_file(envelope: dict) -> None:
    """Atomically write the JSON envelope to --result-file, if set."""
    if state.result_file is None:
        return
    import json
    import tempfile

    path = state.result_file
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            json.dump(envelope, fh, default=str)
        os.replace(tmp, path)
    except OSError as e:
        err_console.print(f"[yellow]Warning:[/] could not write result file {path}: {e}")


def _emit_result(
    command: str,
    data,
    *,
    ok: bool,
    exit_code: ExitCode,
    error: dict | None = None,
) -> None:
    """Emit the machine-readable envelope (json mode) and/or write --result-file."""
    if state.output != "json" and state.result_file is None:
        return
    env = Envelope(command=command, ok=ok, exit_code=int(exit_code), error=error, data=data)
    if state.run_id:
        env.run_id = state.run_id
    payload = env.to_dict()
    if state.output == "json":
        emit_json(payload)
    _write_result_file(payload)


def _fail(
    command: str, exit_code: ExitCode, code: str, message: str, *, emit: bool = True
) -> NoReturn:
    """Emit a JSON error envelope (if requested), print, and exit.

    ``emit=False`` is used when an outer runner owns the single stdout envelope
    (multi-pair aggregation) so we do not print two JSON documents.
    """
    if emit:
        _emit_result(command, None, ok=False, exit_code=exit_code, error=json_error(code, message))
    err_console.print(f"[bold red]Error:[/] {message}")
    raise typer.Exit(int(exit_code))


def _start_heartbeat(interval: float = 15.0) -> threading.Event:
    """Log a liveness line to stderr every interval seconds until the stop event is set."""
    stop = threading.Event()
    started = time.monotonic()
    logger = logging.getLogger("eds_calendar_sync.cli")

    def _beat() -> None:
        while not stop.wait(interval):
            logger.info("sync still running (%.0fs)", time.monotonic() - started)

    threading.Thread(target=_beat, daemon=True).start()
    return stop


def _prop_value(vevent, kind) -> str | None:
    """Return a property's raw value string, or None if absent."""
    prop = vevent.get_first_property(kind)
    return prop.get_value_as_string() if prop else None


def _exit_code_from_exception(exc: BaseException) -> ExitCode:
    """Map a raised typer.Exit/SystemExit to an ExitCode (default ERROR).

    typer.Exit is a RuntimeError (not SystemExit), carrying ``exit_code``;
    SystemExit carries ``code``.
    """
    raw = getattr(exc, "exit_code", None)
    if raw is None:
        raw = getattr(exc, "code", None)
    try:
        return ExitCode(int(raw)) if raw is not None else ExitCode.ERROR
    except (ValueError, TypeError):
        return ExitCode.ERROR


def _version_callback(value: bool) -> bool:
    if value:
        from eds_calendar_sync import __version__

        typer.echo(__version__)
        raise typer.Exit(int(ExitCode.OK))
    return value


@app.callback()
def _global(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Config file path (default: $XDG_CONFIG_HOME/... )"),
    ] = None,
    state_db: Annotated[
        Path | None,
        typer.Option("--state-db", help="State DB path (default: $XDG_DATA_HOME/... )"),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Enable verbose debug output"),
    ] = False,
    output: Annotated[
        str,
        typer.Option(
            "--output",
            help="Output format: 'rich' (human) or 'json' (machine-readable)",
        ),
    ] = "rich",
    quiet: Annotated[
        bool,
        typer.Option("--quiet", help="Suppress non-error diagnostics"),
    ] = False,
    no_color: Annotated[
        bool,
        typer.Option("--no-color", help="Disable ANSI colour"),
    ] = False,
    non_interactive: Annotated[
        bool,
        typer.Option(
            "--non-interactive",
            help="Never prompt; fail if a prompt would be required (does not imply --yes)",
        ),
    ] = False,
    result_file: Annotated[
        Path | None,
        typer.Option("--result-file", help="Write the JSON result envelope to this path"),
    ] = None,
    max_changes: Annotated[
        int | None,
        typer.Option(
            "--max-changes",
            help="Abort before applying more than N changes in total (per pair)",
        ),
    ] = None,
    timeout: Annotated[
        float | None,
        typer.Option(
            "--timeout",
            help="Best-effort wall-clock limit in seconds (may not interrupt EDS calls)",
        ),
    ] = None,
    log_file: Annotated[
        Path | None,
        typer.Option("--log-file", help="Append diagnostics to this file as well as stderr"),
    ] = None,
    log_format: Annotated[
        str,
        typer.Option("--log-format", help="Diagnostic format: 'text' or 'json'"),
    ] = "text",
    progress: Annotated[
        bool,
        typer.Option("--progress", help="Emit periodic heartbeat lines to stderr during sync"),
    ] = False,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            is_eager=True,
            callback=_version_callback,
            help="Show the version and exit",
        ),
    ] = False,
) -> None:
    if output not in ("rich", "json"):
        Console(stderr=True).print(f"[bold red]Error:[/] invalid --output: {output!r}")
        raise typer.Exit(int(ExitCode.USAGE))
    if log_format not in ("text", "json"):
        Console(stderr=True).print(f"[bold red]Error:[/] invalid --log-format: {log_format!r}")
        raise typer.Exit(int(ExitCode.USAGE))

    global console, err_console
    console = Console(no_color=no_color)
    err_console = Console(stderr=True, no_color=no_color)

    import uuid

    from eds_calendar_sync.automation import ChangeBudget

    state.config_path = config
    state.state_db = state_db
    state.verbose = verbose
    state.output = output
    state.quiet = quiet
    state.no_color = no_color
    state.non_interactive = non_interactive
    state.result_file = result_file
    state.max_changes = max_changes
    state.timeout = timeout
    state.log_file = log_file
    state.log_format = log_format
    state.progress = progress
    state.run_id = uuid.uuid4().hex
    # One budget per process so --max-changes aggregates across all pairs.
    state.budget = ChangeBudget(max_changes) if max_changes is not None else None
    _setup_logging(verbose, quiet, state.run_id, log_file, log_format)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _RunIdFilter(logging.Filter):
    """Attach the current run id to every log record."""

    def __init__(self, run_id: str):
        super().__init__()
        self.run_id = run_id

    def filter(self, record: logging.LogRecord) -> bool:
        record.run_id = self.run_id
        return True


class _JsonFormatter(logging.Formatter):
    """One JSON object per log line, including the run id."""

    def format(self, record: logging.LogRecord) -> str:
        import json as _json

        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "run_id": getattr(record, "run_id", ""),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return _json.dumps(payload)


def _setup_logging(
    verbose: bool,
    quiet: bool = False,
    run_id: str = "",
    log_file: Path | None = None,
    log_format: str = "text",
) -> None:
    if verbose:
        level = logging.DEBUG
    elif quiet:
        level = logging.WARNING
    else:
        level = logging.INFO

    run_filter = _RunIdFilter(run_id)
    handlers: list[logging.Handler] = []
    if log_format == "json":
        stream_handler = logging.StreamHandler()  # defaults to stderr
        stream_handler.setFormatter(_JsonFormatter())
        handlers.append(stream_handler)
    else:
        handlers.append(RichHandler(rich_tracebacks=True, show_path=False, console=err_console))
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file)
        if log_format == "json":
            file_handler.setFormatter(_JsonFormatter())
        else:
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
            )
        handlers.append(file_handler)

    for handler in handlers:
        handler.addFilter(run_filter)

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    root.handlers[:] = handlers


def _load_config_file(config_path: Path) -> dict[str, str]:
    """Return the raw [calendar-sync] key/value dict (backwards compat helper)."""
    if not config_path.exists():
        return {}
    parser = ConfigParser()
    parser.read(config_path)
    if "calendar-sync" not in parser:
        return {}
    return dict(parser["calendar-sync"])


def _parse_start_date(value) -> date | None:
    """Parse a YYYY-MM-DD string (or pass a date through) into a date.

    Exits with a friendly error when the value is not a valid ISO date.
    """
    if value is None:
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        _fail(
            "",
            ExitCode.USAGE,
            "invalid_date",
            f"invalid start date {text!r} (expected YYYY-MM-DD)",
        )


def _resolve_start_date(
    cli_value: str | None,
    pair_value: date | None,
    global_value: str | None,
) -> date | None:
    """Resolve the sync start-date filter: CLI > pair-level > global > None."""
    if cli_value:
        parsed = _parse_start_date(cli_value)
        if parsed is not None:
            return parsed
    if pair_value is not None:
        return pair_value
    return _parse_start_date(global_value)


def _load_app_config(
    config_path: Path,
) -> tuple[dict[str, str], list[CalendarPairConfig]]:
    """Parse the config file and return (global_defaults, pairs).

    global_defaults: all keys from [calendar-sync]
    pairs: one CalendarPairConfig per [pair:<name>] section, or a single
           synthetic "default" pair if old-style IDs live in [calendar-sync].
    """
    if not config_path.exists():
        return {}, []

    parser = ConfigParser()
    parser.read(config_path)

    global_defaults: dict[str, str] = (
        dict(parser["calendar-sync"]) if "calendar-sync" in parser else {}
    )

    pairs: list[CalendarPairConfig] = []
    for section in parser.sections():
        if not section.startswith("pair:"):
            continue
        pair_name = section[len("pair:") :]
        sec = dict(parser[section])
        work_id = sec.get("work_calendar_id") or global_defaults.get("work_calendar_id")
        personal_id = sec.get("personal_calendar_id") or global_defaults.get("personal_calendar_id")
        if not work_id or not personal_id:
            _fail(
                "",
                ExitCode.USAGE,
                "invalid_config",
                f"[pair:{pair_name}] must have work_calendar_id and personal_calendar_id",
            )

        raw_direction = sec.get("sync_direction")
        raw_email = sec.get("work_account_email") or None
        raw_keep = sec.get("keep_reminders")
        keep: bool | None = None
        if raw_keep is not None:
            keep = raw_keep.lower() in ("1", "yes", "true", "on")

        raw_private = sec.get("private_work_sync")
        private: bool | None = None
        if raw_private is not None:
            private = raw_private.lower() in ("1", "yes", "true", "on")

        raw_start = sec.get("start_date")
        pair_start = _parse_start_date(raw_start) if raw_start else None

        pairs.append(
            CalendarPairConfig(
                name=pair_name,
                work_calendar_id=work_id,
                personal_calendar_id=personal_id,
                sync_direction=raw_direction,
                work_account_email=raw_email,
                keep_reminders=keep,
                private_work_sync=private,
                start_date=pair_start,
            )
        )

    # Backwards compat: no [pair:*] sections but IDs in [calendar-sync]
    if not pairs:
        work_id = global_defaults.get("work_calendar_id")
        personal_id = global_defaults.get("personal_calendar_id")
        if work_id and personal_id:
            raw_keep = global_defaults.get("keep_reminders")
            keep = raw_keep.lower() in ("1", "yes", "true", "on") if raw_keep else None
            raw_private = global_defaults.get("private_work_sync")
            private = raw_private.lower() in ("1", "yes", "true", "on") if raw_private else None
            raw_start = global_defaults.get("start_date")
            pair_start = _parse_start_date(raw_start) if raw_start else None
            pairs.append(
                CalendarPairConfig(
                    name="default",
                    work_calendar_id=work_id,
                    personal_calendar_id=personal_id,
                    sync_direction=global_defaults.get("sync_direction"),
                    work_account_email=global_defaults.get("work_account_email") or None,
                    keep_reminders=keep,
                    private_work_sync=private,
                    start_date=pair_start,
                )
            )

    return global_defaults, pairs


def _build_config_for_pair(
    pair: CalendarPairConfig,
    global_defaults: dict[str, str],
    *,
    to_personal: bool,
    to_work: bool,
    dry_run: bool,
    refresh: bool,
    clear: bool,
    yes: bool,
    keep_reminders: bool,
    from_date: str | None = None,
) -> SyncConfig:
    """Build a SyncConfig with resolution: CLI > pair-level > global > built-in."""
    # Direction: CLI flags take precedence over pair/global config
    if to_personal and to_work:
        raise typer.BadParameter("--to-personal and --to-work are mutually exclusive")
    if to_personal:
        direction = "to-personal"
    elif to_work:
        direction = "to-work"
    else:
        # pair-level → global → built-in default
        direction = pair.sync_direction or global_defaults.get("sync_direction") or "both"

    # keep_reminders: CLI flag (True) wins; otherwise pair → global → False
    if not keep_reminders:
        if pair.keep_reminders is not None:
            keep_reminders = pair.keep_reminders
        else:
            raw = global_defaults.get("keep_reminders", "")
            keep_reminders = raw.lower() in ("1", "yes", "true", "on")

    # private_work_sync: pair → global → False
    if pair.private_work_sync is not None:
        private_work_sync = pair.private_work_sync
    else:
        raw_private = global_defaults.get("private_work_sync", "")
        private_work_sync = raw_private.lower() in ("1", "yes", "true", "on")

    # work_account_email: pair → global → None
    work_account_email: str | None = pair.work_account_email or (
        global_defaults.get("work_account_email") or None
    )

    # start_date: CLI --from-date → pair → global → None
    start_date = _resolve_start_date(from_date, pair.start_date, global_defaults.get("start_date"))

    # state_db_path: CLI --state-db > env > config > XDG/legacy default
    db_path = _state_db_path(global_defaults)

    return SyncConfig(
        work_calendar_id=pair.work_calendar_id,
        personal_calendar_id=pair.personal_calendar_id,
        state_db_path=db_path,
        dry_run=dry_run,
        refresh=refresh,
        verbose=state.verbose,
        sync_direction=direction,
        clear=clear,
        yes=yes,
        keep_reminders=keep_reminders,
        private_work_sync=private_work_sync,
        work_account_email=work_account_email,
        start_date=start_date,
        max_changes=state.max_changes,
    )


def _build_config(
    work_calendar: str | None,
    personal_calendar: str | None,
    to_personal: bool,
    to_work: bool,
    dry_run: bool,
    refresh: bool,
    clear: bool,
    yes: bool,
    keep_reminders: bool = False,
    from_date: str | None = None,
) -> SyncConfig:
    """Build SyncConfig for an ad-hoc single pair (CLI flags or config fallback)."""
    if to_personal and to_work:
        raise typer.BadParameter("--to-personal and --to-work are mutually exclusive")

    global_defaults, pairs = _load_app_config(_config_path())
    work_id = work_calendar or global_defaults.get("work_calendar_id")
    personal_id = personal_calendar or global_defaults.get("personal_calendar_id")

    # Also check first pair for IDs if not in global section
    if (not work_id or not personal_id) and pairs:
        work_id = work_id or pairs[0].work_calendar_id
        personal_id = personal_id or pairs[0].personal_calendar_id

    if not work_id or not personal_id:
        _fail(
            "",
            ExitCode.USAGE,
            "missing_ids",
            "Work and personal calendar IDs must be provided via "
            "--work-calendar/--personal-calendar or the config file",
        )

    pair = CalendarPairConfig(
        name="default",
        work_calendar_id=work_id,
        personal_calendar_id=personal_id,
    )
    return _build_config_for_pair(
        pair,
        global_defaults,
        to_personal=to_personal,
        to_work=to_work,
        dry_run=dry_run,
        refresh=refresh,
        clear=clear,
        yes=yes,
        keep_reminders=keep_reminders,
        from_date=from_date,
    )


def _run_sync(cfg: SyncConfig, *, emit: bool = True) -> tuple[dict, ExitCode]:
    """Core sync runner: preflight, confirm, run, and report.

    Returns (result_data, exit_code). Raises typer.Exit on fatal failure.
    When emit is False the caller is responsible for emitting the envelope
    (used by the multi-pair runner to produce a single JSON document).
    """
    from eds_calendar_sync.preflight import run_preflight_checks

    command = "clear" if cfg.clear else ("refresh" if cfg.refresh else "sync")

    # Preflight diagnostics go to stderr so JSON stdout stays clean.
    if not run_preflight_checks(cfg, err_console):
        _fail(
            command,
            ExitCode.ENVIRONMENT,
            "preflight_failed",
            "preflight checks failed",
            emit=emit,
        )

    work_name, work_account, work_uid = get_calendar_display_info(cfg.work_calendar_id)
    personal_name, personal_account, personal_uid = get_calendar_display_info(
        cfg.personal_calendar_id
    )

    # -- Info panel ----------------------------------------------------------
    if cfg.clear:
        direction_key = "  Target:    "
        direction_label = {
            "both": "[cyan]both calendars[/] [dim](all managed events)[/dim]",
            "to-personal": "[cyan]personal calendar only[/]"
            " [dim](events created by work→personal sync)[/dim]",
            "to-work": "[cyan]work calendar only[/]"
            " [dim](events created by personal→work sync)[/dim]",
        }[cfg.sync_direction]
    else:
        direction_key = "  Direction: "
        direction_label = {
            "both": "[cyan]↔ Bidirectional[/]",
            "to-personal": "[cyan]→ Work → Personal[/]",
            "to-work": "[cyan]← Personal → Work[/]",
        }[cfg.sync_direction]

    work_display = work_name + (f" ({work_account})" if work_account else "")
    personal_display = personal_name + (f" ({personal_account})" if personal_account else "")

    if cfg.clear:
        op_line = Text("CLEAR (remove all synced events, no resync)", style="bold red")
    elif cfg.refresh:
        op_line = Text("REFRESH (remove synced events then resync)", style="bold yellow")
    else:
        op_line = Text("SYNC", style="bold green")

    info = Text()
    info.append("  Work:      ", style="bold")
    info.append(f"{work_display}\n")
    info.append(f"             {work_uid}\n", style="dim")
    info.append("  Personal:  ", style="bold")
    info.append(f"{personal_display}\n")
    info.append(f"             {personal_uid}\n", style="dim")
    info.append(direction_key, style="bold")
    info.append_text(Text.from_markup(direction_label))
    info.append("\n  Operation: ")
    info.append_text(op_line)
    if cfg.keep_reminders:
        info.append("\n  Reminders: ")
        info.append("preserved", style="yellow")
    if cfg.start_date is not None:
        info.append("\n  From date: ")
        info.append(cfg.start_date.isoformat(), style="cyan")
    if cfg.dry_run:
        info.append("\n  Mode:      ")
        info.append("DRY RUN", style="bold magenta")

    if state.output == "rich":
        console.print(Panel(info, title="[bold]EDS Calendar Sync[/bold]"))

    # -- Confirmation (routed through the automation guard) ------------------
    try:
        if not cfg.dry_run:
            _agent_confirm("Proceed?", yes=cfg.yes, non_interactive=state.non_interactive)
    except NonInteractiveError as e:
        _fail(command, ExitCode.USAGE, e.code, e.message, emit=emit)

    # -- Run (with best-effort wall-clock timeout + optional heartbeat) ------
    alarm_armed = False
    if state.timeout is not None and state.timeout > 0:

        def _on_timeout(_signum, _frame):
            raise TimeoutError(f"sync exceeded --timeout of {state.timeout:g}s")

        try:
            signal.signal(signal.SIGALRM, _on_timeout)
            signal.setitimer(signal.ITIMER_REAL, float(state.timeout))
            alarm_armed = True
        except (ValueError, OSError):
            alarm_armed = False

    heartbeat = _start_heartbeat() if state.progress else None
    try:
        stats = CalendarSynchronizer(cfg, budget=state.budget).run()
    except ChangeBudgetExceeded as e:
        _fail(command, ExitCode.BUDGET, e.code, e.message, emit=emit)
    except TimeoutError as e:
        _fail(command, ExitCode.ERROR, "timeout", str(e), emit=emit)
    except SyncLockedError as e:
        data = {"dry_run": cfg.dry_run, "locked": True}
        if emit:
            _emit_result(
                command,
                data,
                ok=False,
                exit_code=ExitCode.LOCKED,
                error=json_error("locked", str(e)),
            )
        err_console.print(f"[yellow]Sync skipped (locked):[/] {e}")
        raise typer.Exit(int(ExitCode.LOCKED)) from None
    except CalendarSyncError as e:
        _fail(command, ExitCode.ERROR, "sync_failed", str(e), emit=emit)
    except KeyboardInterrupt:
        err_console.print("[yellow]Interrupted by user[/]")
        raise typer.Exit(int(ExitCode.INTERRUPT)) from None
    except Exception as e:
        err_console.print_exception()
        _fail(command, ExitCode.ERROR, "unexpected_error", str(e), emit=emit)
    finally:
        if heartbeat is not None:
            heartbeat.set()
        if alarm_armed:
            signal.setitimer(signal.ITIMER_REAL, 0)

    exit_code = ExitCode.ERROR if stats.errors else ExitCode.OK
    data = {
        "dry_run": cfg.dry_run,
        "locked": False,
        "direction": cfg.sync_direction,
        "work_calendar_id": cfg.work_calendar_id,
        "personal_calendar_id": cfg.personal_calendar_id,
        "added": stats.added,
        "modified": stats.modified,
        "deleted": stats.deleted,
        "errors": stats.errors,
    }
    if emit:
        _emit_result(command, data, ok=stats.errors == 0, exit_code=exit_code)

    # -- Results table (rich only) ------------------------------------------
    if state.output == "rich":
        results = Table.grid(padding=(0, 2))
        results.add_column(style="bold")
        results.add_column(justify="right")
        results.add_row("Added", str(stats.added))
        results.add_row("Modified", str(stats.modified))
        results.add_row("Deleted", str(stats.deleted))
        error_val = Text(str(stats.errors))
        if stats.errors == 0:
            error_val.append(" ✓", style="green")
        else:
            error_val.stylize("bold red")
        results.add_row("Errors", error_val)
        console.print(Panel(results, title="[bold]Results[/bold]", expand=False))

    return data, exit_code


# ---------------------------------------------------------------------------
# Subcommands: sync / refresh / clear share the same options
# ---------------------------------------------------------------------------

_WORK_OPT = Annotated[
    str | None,
    typer.Option("--work-calendar", "-w", help="Work calendar EDS UID (overrides config)"),
]
_PERS_OPT = Annotated[
    str | None,
    typer.Option("--personal-calendar", "-p", help="Personal calendar EDS UID (overrides config)"),
]
_TO_PERS = Annotated[bool, typer.Option("--to-personal", help="One-way: work → personal only")]
_TO_WORK = Annotated[bool, typer.Option("--to-work", help="One-way: personal → work only")]
# clear uses different flag names to avoid the directional confusion: we're describing
# *which calendar to clean up*, not which direction events should flow.
_CLEAR_PERS = Annotated[
    bool,
    typer.Option(
        "--personal",
        help="Remove managed events from the personal calendar only"
        " (those created by work→personal sync)",
    ),
]
_CLEAR_WORK = Annotated[
    bool,
    typer.Option(
        "--work",
        help="Remove managed events from the work calendar only"
        " (those created by personal→work sync)",
    ),
]
_DRY_RUN = Annotated[bool, typer.Option("--dry-run", "-n", help="Preview changes without applying")]
_YES = Annotated[bool, typer.Option("--yes", "-y", help="Skip confirmation prompt")]
_KEEP_REMINDERS = Annotated[
    bool,
    typer.Option(
        "--keep-reminders",
        help=(
            "Preserve VALARM reminders on synced events "
            "(stripped by default to avoid duplicate notifications)"
        ),
    ),
]
_PAIR_OPT = Annotated[
    str | None,
    typer.Option("--pair", help="Run only the named pair from config (e.g. --pair work)"),
]
_FROM_DATE = Annotated[
    str | None,
    typer.Option(
        "--from-date",
        help="Only sync events with an occurrence on/after YYYY-MM-DD (default: no limit)",
    ),
]


def _run_multi_pair(
    pairs: list[CalendarPairConfig],
    global_defaults: dict[str, str],
    *,
    pair_name: str | None,
    to_personal: bool,
    to_work: bool,
    dry_run: bool,
    refresh: bool,
    clear: bool,
    yes: bool,
    keep_reminders: bool,
    from_date: str | None = None,
) -> None:
    """Run sync/refresh/clear across one or more named pairs from the config."""
    command = "clear" if clear else ("refresh" if refresh else "sync")
    if pair_name is not None:
        matches = [p for p in pairs if p.name == pair_name]
        if not matches:
            available = ", ".join(p.name for p in pairs)
            _fail(
                command,
                ExitCode.USAGE,
                "unknown_pair",
                f"No pair named {pair_name!r} in config. Available: {available}",
            )
        pairs = matches

    multi = len(pairs) > 1

    # Multiple pairs: show a summary table, confirm once, run sequentially.
    if multi:
        summary = Table(show_header=True, header_style="bold cyan", box=None, padding=(0, 2))
        summary.add_column("Pair")
        summary.add_column("Work calendar ID", overflow="fold")
        summary.add_column("Personal calendar ID", overflow="fold")
        summary.add_column("Direction")
        for p in pairs:
            direction = p.sync_direction or global_defaults.get("sync_direction") or "both"
            if to_personal:
                direction = "to-personal"
            elif to_work:
                direction = "to-work"
            dir_label = {
                "both": "↔ Both",
                "to-personal": "→ Work→Personal",
                "to-work": "← Personal→Work",
            }.get(direction, direction)
            summary.add_row(p.name, p.work_calendar_id, p.personal_calendar_id, dir_label)

        op = "DRY RUN " if dry_run else ""
        if state.output == "rich":
            console.print(
                Panel(summary, title=f"[bold]EDS Calendar Sync — {op}{len(pairs)} pairs[/bold]")
            )
        try:
            if not dry_run:
                _agent_confirm(
                    f"Run for all {len(pairs)} pair(s)?",
                    yes=yes,
                    non_interactive=state.non_interactive,
                )
        except NonInteractiveError as e:
            _fail(command, ExitCode.USAGE, e.code, e.message)

    pair_results: list[dict] = []
    exit_codes: list[ExitCode] = []
    for pair in pairs:
        if state.output == "rich" and multi:
            console.rule(f"[bold]Pair: {pair.name}[/bold]")
        cfg = _build_config_for_pair(
            pair,
            global_defaults,
            to_personal=to_personal,
            to_work=to_work,
            dry_run=dry_run,
            refresh=refresh,
            clear=clear,
            yes=True if multi else yes,
            keep_reminders=keep_reminders,
            from_date=from_date,
        )
        try:
            data, code = _run_sync(cfg, emit=False)
            pair_results.append({"pair": pair.name, **data})
            exit_codes.append(code)
        except (typer.Exit, SystemExit) as e:
            code = _exit_code_from_exception(e)
            pair_results.append({"pair": pair.name, "status": "error", "exit_code": int(code)})
            exit_codes.append(code)

    overall = worst(exit_codes) if exit_codes else ExitCode.OK
    aggregate_error = (
        None
        if overall == ExitCode.OK
        else json_error("pair_failed", f"one or more pairs failed (worst exit {int(overall)})")
    )
    _emit_result(
        command,
        {"dry_run": dry_run, "pairs": pair_results},
        ok=overall == ExitCode.OK,
        exit_code=overall,
        error=aggregate_error,
    )

    if overall != ExitCode.OK:
        if state.output == "rich" and multi:
            console.print("\n[bold red]Some pairs finished with errors.[/bold red]")
        raise typer.Exit(int(overall))


@app.command()
def sync(
    work_calendar: _WORK_OPT = None,
    personal_calendar: _PERS_OPT = None,
    to_personal: _TO_PERS = False,
    to_work: _TO_WORK = False,
    dry_run: _DRY_RUN = False,
    yes: _YES = False,
    keep_reminders: _KEEP_REMINDERS = False,
    pair: _PAIR_OPT = None,
    from_date: _FROM_DATE = None,
) -> None:
    """Synchronise calendars (bidirectional by default).

    With no arguments, launches an interactive wizard to select the
    calendar pair and sync direction.
    """
    # Ad-hoc single pair via CLI flags
    if work_calendar is not None or personal_calendar is not None:
        _run_sync(
            _build_config(
                work_calendar,
                personal_calendar,
                to_personal,
                to_work,
                dry_run=dry_run,
                refresh=False,
                clear=False,
                yes=yes,
                keep_reminders=keep_reminders,
                from_date=from_date,
            )
        )
        return

    global_defaults, pairs = _load_app_config(_config_path())

    if pairs:
        _run_multi_pair(
            pairs,
            global_defaults,
            pair_name=pair,
            to_personal=to_personal,
            to_work=to_work,
            dry_run=dry_run,
            refresh=False,
            clear=False,
            yes=yes,
            keep_reminders=keep_reminders,
            from_date=from_date,
        )
        return

    # No config pairs — fall back to interactive wizard
    if state.non_interactive:
        _fail(
            "sync",
            ExitCode.USAGE,
            "non_interactive",
            "no calendars configured; pass --work-calendar/--personal-calendar or add a pair",
        )
    if not to_personal and not to_work:
        work_calendar, personal_calendar, direction = _interactive_sync_setup()
        to_personal = direction == "to-personal"
        to_work = direction == "to-work"
        yes = True  # wizard selections serve as confirmation

    _run_sync(
        _build_config(
            work_calendar,
            personal_calendar,
            to_personal,
            to_work,
            dry_run=dry_run,
            refresh=False,
            clear=False,
            yes=yes,
            keep_reminders=keep_reminders,
            from_date=from_date,
        )
    )


@app.command()
def refresh(
    work_calendar: _WORK_OPT = None,
    personal_calendar: _PERS_OPT = None,
    to_personal: _TO_PERS = False,
    to_work: _TO_WORK = False,
    dry_run: _DRY_RUN = False,
    yes: _YES = False,
    keep_reminders: _KEEP_REMINDERS = False,
    pair: _PAIR_OPT = None,
    from_date: _FROM_DATE = None,
) -> None:
    """Remove synced events then re-sync from scratch."""
    if work_calendar is not None or personal_calendar is not None:
        _run_sync(
            _build_config(
                work_calendar,
                personal_calendar,
                to_personal,
                to_work,
                dry_run=dry_run,
                refresh=True,
                clear=False,
                yes=yes,
                keep_reminders=keep_reminders,
                from_date=from_date,
            )
        )
        return

    global_defaults, pairs = _load_app_config(_config_path())
    if pairs:
        _run_multi_pair(
            pairs,
            global_defaults,
            pair_name=pair,
            to_personal=to_personal,
            to_work=to_work,
            dry_run=dry_run,
            refresh=True,
            clear=False,
            yes=yes,
            keep_reminders=keep_reminders,
            from_date=from_date,
        )
        return

    _run_sync(
        _build_config(
            work_calendar,
            personal_calendar,
            to_personal,
            to_work,
            dry_run=dry_run,
            refresh=True,
            clear=False,
            yes=yes,
            keep_reminders=keep_reminders,
            from_date=from_date,
        )
    )


@app.command()
def clear(
    work_calendar: _WORK_OPT = None,
    personal_calendar: _PERS_OPT = None,
    personal: _CLEAR_PERS = False,
    work: _CLEAR_WORK = False,
    dry_run: _DRY_RUN = False,
    yes: _YES = False,
    pair: _PAIR_OPT = None,
) -> None:
    """Remove managed events from calendars without re-syncing.

    By default clears managed events from [bold]both[/bold] calendars.
    Use [cyan]--personal[/] or [cyan]--work[/] to restrict to one calendar.
    """
    if work_calendar is not None or personal_calendar is not None:
        _run_sync(
            _build_config(
                work_calendar,
                personal_calendar,
                to_personal=personal,
                to_work=work,
                dry_run=dry_run,
                refresh=False,
                clear=True,
                yes=yes,
            )
        )
        return

    global_defaults, pairs = _load_app_config(_config_path())
    if pairs:
        _run_multi_pair(
            pairs,
            global_defaults,
            pair_name=pair,
            to_personal=personal,
            to_work=work,
            dry_run=dry_run,
            refresh=False,
            clear=True,
            yes=yes,
            keep_reminders=False,
        )
        return

    _run_sync(
        _build_config(
            work_calendar,
            personal_calendar,
            to_personal=personal,
            to_work=work,
            dry_run=dry_run,
            refresh=False,
            clear=True,
            yes=yes,
        )
    )


# ---------------------------------------------------------------------------
# EDS / interactive helpers  (used by sync wizard and migrate)
# ---------------------------------------------------------------------------


def _load_eds_calendars():
    """
    Initialise EDS and return (registry, entries).
    entries: list of (name, account, mode, mode_style, uid)
    """
    import gi

    gi.require_version("ECal", "2.0")
    gi.require_version("EDataServer", "1.2")
    from gi.repository import ECal
    from gi.repository import EDataServer

    registry = EDataServer.SourceRegistry.new_sync(None)
    sources = registry.list_sources(EDataServer.SOURCE_EXTENSION_CALENDAR)
    entries = []
    for source in sources:
        sname = source.get_display_name() or "(unnamed)"
        suid = source.get_uid() or ""
        parent = source.get_parent()
        account = ""
        if parent:
            psrc = registry.ref_source(parent)
            if psrc:
                account = psrc.get_display_name() or ""
        try:
            client = ECal.Client.connect_sync(source, ECal.ClientSourceType.EVENTS, 5, None)
            mode = "Read-write" if not client.is_readonly() else "Read-only"
            mode_style = "green" if not client.is_readonly() else "yellow"
        except Exception:
            mode = "Unknown"
            mode_style = "red"
        entries.append((sname, account, mode, mode_style, suid))
    return registry, entries


def _print_picker_table(entries) -> None:
    """Print a numbered EDS calendar table for interactive selection."""
    picker = Table(show_header=True, header_style="bold cyan")
    picker.add_column("#", style="bold", justify="right", width=3)
    picker.add_column("Display Name / UID", min_width=36, overflow="fold")
    picker.add_column("Account")
    picker.add_column("Mode")
    for i, (sname, account, mode, mode_style, suid) in enumerate(entries, 1):
        name_cell = Text()
        name_cell.append(sname, style="bold")
        name_cell.append("\n")
        name_cell.append(suid, style="dim")
        picker.add_row(str(i), name_cell, account, Text(mode, style=mode_style))
    console.print(picker)


def _pick_calendar(
    entries, allow_skip: bool = False, prompt: str = "Select replacement"
) -> str | None:
    """
    Prompt the user to choose a calendar from entries by number.
    Returns the chosen UID, or None if the user enters 0 and allow_skip is True.
    """
    n = len(entries)
    suffix = " (0 to skip)" if allow_skip else ""
    choice = typer.prompt(f"{prompt} [1-{n}]{suffix}", type=int)
    if allow_skip and choice == 0:
        return None
    if choice < 1 or choice > n:
        _fail("", ExitCode.USAGE, "invalid_selection", "Invalid selection.")
    return entries[choice - 1][4]


def _interactive_sync_setup() -> tuple[str, str, str]:
    """
    Three-step wizard: pick work calendar, personal calendar, sync direction.
    Returns (work_id, personal_id, direction) where direction is one of
    'both', 'to-personal', 'to-work'.
    """
    global_defaults, pairs = _load_app_config(_config_path())
    first_pair = pairs[0] if pairs else None
    config_work = (first_pair.work_calendar_id if first_pair else None) or global_defaults.get(
        "work_calendar_id"
    )
    config_personal = (
        first_pair.personal_calendar_id if first_pair else None
    ) or global_defaults.get("personal_calendar_id")

    _, eds_entries = _load_eds_calendars()
    if not eds_entries:
        _fail("", ExitCode.ENVIRONMENT, "eds_unavailable", "No EDS calendars found.")

    uid_to_idx = {suid: i + 1 for i, (_, _, _, _, suid) in enumerate(eds_entries)}

    # -- Step 1: work calendar ------------------------------------------------
    console.rule("[bold]Step 1 of 3 — Work calendar[/bold]")
    if config_work:
        hint = uid_to_idx.get(config_work)
        hint_str = f"#{hint}  {config_work}" if hint else f"{config_work} [red](not in EDS)[/red]"
        console.print(f"  [dim]Config: {hint_str}[/dim]\n")
    _print_picker_table(eds_entries)
    console.print()
    work_id = _pick_calendar(eds_entries, prompt="Select work calendar")

    # -- Step 2: personal calendar --------------------------------------------
    console.rule("[bold]Step 2 of 3 — Personal calendar[/bold]")
    if config_personal:
        hint = uid_to_idx.get(config_personal)
        hint_str = (
            f"#{hint}  {config_personal}" if hint else f"{config_personal} [red](not in EDS)[/red]"
        )
        console.print(f"  [dim]Config: {hint_str}[/dim]\n")
    _print_picker_table(eds_entries)
    console.print()
    personal_id = _pick_calendar(eds_entries, prompt="Select personal calendar")

    # -- Step 3: direction ----------------------------------------------------
    console.rule("[bold]Step 3 of 3 — Sync direction[/bold]")
    dir_table = Table(show_header=False, box=None, padding=(0, 2))
    dir_table.add_column("#", style="bold", justify="right", width=3)
    dir_table.add_column()
    dir_table.add_row("1", "[cyan]↔[/]  Bidirectional [dim](default)[/dim]")
    dir_table.add_row("2", "[cyan]→[/]  Work → Personal only")
    dir_table.add_row("3", "[cyan]←[/]  Personal → Work only")
    console.print(dir_table)
    console.print()
    dir_choice = typer.prompt("Select direction [1-3]", type=int, default=1)
    direction = {1: "both", 2: "to-personal", 3: "to-work"}.get(dir_choice)
    if direction is None:
        _fail("", ExitCode.USAGE, "invalid_selection", "Invalid selection.")

    console.print()
    return work_id, personal_id, direction


_NEXT_STEPS = (
    "\n[bold]Next steps:[/]\n"
    "  1. Update [cyan]~/.config/eds-calendar-sync.conf[/] with the new UID(s)\n"
    "  2. Run [cyan]eds-calendar-sync sync --dry-run[/] to verify everything works"
)


# ---------------------------------------------------------------------------
# Subcommand: migrate
# ---------------------------------------------------------------------------


@app.command()
def migrate(
    old: Annotated[
        str | None,
        typer.Argument(help="Calendar UID to replace (audit mode if omitted)"),
    ] = None,
    new: Annotated[
        str | None,
        typer.Argument(help="Replacement calendar UID (interactive picker if omitted)"),
    ] = None,
    dry_run: _DRY_RUN = False,
) -> None:
    """Replace a calendar UID everywhere in the state DB.

    [bold]No arguments[/bold]: audits all UIDs in the state DB against EDS,
    flags any that no longer resolve, and lets you pick a replacement
    for each missing UID one at a time.

    [bold]OLD only[/bold]: shows an interactive EDS calendar picker for the replacement.

    [bold]OLD NEW[/bold]: replaces immediately without prompting.

    Useful after a GOA reconnection assigns a new EDS UID to a calendar.
    """
    state_db_path = _state_db_path()
    if not state_db_path.exists():
        _fail(
            "migrate",
            ExitCode.ENVIRONMENT,
            "state_db_missing",
            f"State database not found: {state_db_path}",
        )

    # ---- Audit mode (no arguments) ----------------------------------------
    if old is None:
        all_uids = get_all_calendar_ids(state_db_path)

        # Headless audit: JSON output or --non-interactive reports unresolved
        # UIDs and exits instead of prompting for replacements.
        if state.output == "json" or state.non_interactive:
            _, entries = _load_eds_calendars()
            by_uid = {suid: (sname, account) for sname, account, _, _, suid in entries}
            rows_out = []
            missing_uid = []
            for uid in all_uids:
                if uid in by_uid:
                    sname, account = by_uid[uid]
                    rows_out.append({"uid": uid, "name": sname, "account": account, "active": True})
                else:
                    rows_out.append({"uid": uid, "name": None, "account": None, "active": False})
                    missing_uid.append(uid)
            error = (
                json_error(
                    "unresolved_uids", f"{len(missing_uid)} calendar UID(s) no longer resolve"
                )
                if missing_uid
                else None
            )
            _emit_result(
                "migrate",
                {"dry_run": dry_run, "audit": rows_out, "missing": missing_uid},
                ok=not missing_uid,
                exit_code=ExitCode.OK if not missing_uid else ExitCode.ENVIRONMENT,
                error=error,
            )
            if missing_uid:
                err_console.print(
                    f"[bold red]Error:[/] {len(missing_uid)} unresolved calendar UID(s); "
                    "run without --non-interactive to pick replacements"
                )
                raise typer.Exit(int(ExitCode.ENVIRONMENT))
            return

        if not all_uids:
            console.print("[yellow]State database is empty — nothing to audit.[/]")
            return

        _, eds_entries = _load_eds_calendars()
        eds_by_uid = {suid: (sname, account) for sname, account, _, _, suid in eds_entries}

        audit = Table(show_header=True, header_style="bold cyan")
        audit.add_column("UID", min_width=36, overflow="fold")
        audit.add_column("Name")
        audit.add_column("Account")
        audit.add_column("Status")

        missing: list[str] = []
        for uid in all_uids:
            if uid in eds_by_uid:
                sname, account = eds_by_uid[uid]
                audit.add_row(uid, sname, account, Text("✓ Active", style="green"))
            else:
                audit.add_row(
                    uid,
                    Text("(not found)", style="dim"),
                    "",
                    Text("✗ Missing", style="bold red"),
                )
                missing.append(uid)

        console.print(Panel(audit, title="[bold]Calendar UID Audit[/bold]"))

        if not missing:
            console.print("[green]All calendar UIDs resolve correctly.[/]")
            return

        console.print(
            f"\n[bold yellow]{len(missing)} unresolved UID(s)[/bold yellow] — "
            "select a replacement for each (0 to skip).\n"
        )

        migrated_any = False
        for uid in missing:
            console.rule(f"[dim]{uid}[/dim]")
            console.print()
            _print_picker_table(eds_entries)
            console.print()
            new_uid = _pick_calendar(eds_entries, allow_skip=True)
            if new_uid is None:
                console.print("[dim]Skipped.[/dim]\n")
                continue
            rows = migrate_calendar_id(state_db_path, uid, new_uid, dry_run)
            prefix = "Would update" if dry_run else "Updated"
            console.print(
                f"  {prefix} [bold]{rows}[/bold] record(s): "
                f"[dim]{uid}[/dim] → [cyan]{new_uid}[/cyan]\n"
            )
            migrated_any = True

        if migrated_any and not dry_run:
            console.print(_NEXT_STEPS)
        return

    # ---- Single UID mode (old given, new optional) ------------------------
    if new is None:
        _, eds_entries = _load_eds_calendars()
        if not eds_entries:
            _fail("migrate", ExitCode.ENVIRONMENT, "eds_unavailable", "No EDS calendars found.")
        _print_picker_table(eds_entries)
        console.print()
        new = _pick_calendar(eds_entries)
        console.print()

    info = Text()
    info.append("  State DB:  ", style="bold")
    info.append(f"{state_db_path}\n")
    info.append("  Old UID:   ", style="bold")
    info.append(f"{old}\n")
    info.append("  New UID:   ", style="bold")
    info.append(f"{new}\n")
    if dry_run:
        info.append("  Mode:      ", style="bold")
        info.append("DRY RUN", style="bold magenta")

    console.print(Panel(info, title="[bold]Calendar ID Migration[/bold]"))

    rows = migrate_calendar_id(state_db_path, old, new, dry_run)

    prefix = "Would update" if dry_run else "Updated"
    results = Table.grid(padding=(0, 2))
    results.add_column(style="bold")
    results.add_column(justify="right")
    results.add_row("Records matched", f"{prefix} {rows}")

    console.print(Panel(results, title="[bold]Results[/bold]", expand=False))

    if rows == 0:
        console.print("[yellow]Warning:[/] No matching records found — verify the old UID.")

    if not dry_run:
        console.print(_NEXT_STEPS)


# ---------------------------------------------------------------------------
# Subcommand: status
# ---------------------------------------------------------------------------


@app.command()
def status() -> None:
    """Show sync configuration and state database summary."""
    from datetime import datetime

    # -- Configuration section -----------------------------------------------
    cfg_path = _config_path()
    db_path = _state_db_path()
    config_exists = cfg_path.exists()
    db_exists = db_path.exists()

    cfg_info = Text()
    cfg_info.append("  Config:   ", style="bold")
    cfg_info.append(str(cfg_path) + " ")
    cfg_info.append(
        "✓" if config_exists else "(not found)", style="green" if config_exists else "red"
    )
    cfg_info.append("\n  State DB: ", style="bold")
    cfg_info.append(str(db_path) + " ")
    cfg_info.append("✓" if db_exists else "(not found)", style="green" if db_exists else "yellow")

    # Try to resolve the configured calendar pairs' display names via EDS.
    _, config_pairs = _load_app_config(_config_path())

    if state.output == "json":
        db_rows = query_status_all_pairs(db_path)
        pairs_data = []
        for cp in config_pairs:
            pair_state = [
                {
                    "origin": r["origin"],
                    "tracked": r["count"],
                    "last_sync_at": r["last_sync_at"],
                }
                for r in db_rows
                if r["work_calendar_id"] == cp.work_calendar_id
                and r["personal_calendar_id"] == cp.personal_calendar_id
            ]
            pairs_data.append(
                {
                    "name": cp.name,
                    "work_calendar_id": cp.work_calendar_id,
                    "personal_calendar_id": cp.personal_calendar_id,
                    "options": {
                        "direction": cp.sync_direction,
                        "start_date": cp.start_date.isoformat() if cp.start_date else None,
                        "keep_reminders": cp.keep_reminders,
                        "private_work_sync": cp.private_work_sync,
                        "work_account_email": cp.work_account_email,
                    },
                    "state": pair_state,
                }
            )
        tracked: dict[tuple[str, str], list] = {}
        for r in db_rows:
            key = (r["work_calendar_id"], r["personal_calendar_id"])
            tracked.setdefault(key, []).append(
                {"origin": r["origin"], "tracked": r["count"], "last_sync_at": r["last_sync_at"]}
            )
        data = {
            "config_path": str(cfg_path),
            "config_exists": config_exists,
            "state_db_path": str(db_path),
            "state_db_exists": db_exists,
            "pairs": pairs_data,
            "tracked": [
                {"work_calendar_id": k[0], "personal_calendar_id": k[1], "origins": v}
                for k, v in tracked.items()
            ],
        }
        _emit_result("status", data, ok=True, exit_code=ExitCode.OK)
        return

    if config_pairs:
        cfg_info.append("\n")

    for cp in config_pairs:
        pair_label = f"[pair:{cp.name}]" if cp.name != "default" else "Pair"
        cfg_info.append(f"\n  {pair_label}\n", style="bold")

        try:
            work_name, work_account, _ = get_calendar_display_info(cp.work_calendar_id)
            work_display = work_name + (f" ({work_account})" if work_account else "")
        except Exception:
            work_display = cp.work_calendar_id
        cfg_info.append("    Work:     ", style="bold")
        cfg_info.append(work_display + "\n")
        cfg_info.append(f"              {cp.work_calendar_id}\n", style="dim")

        try:
            pers_name, pers_account, _ = get_calendar_display_info(cp.personal_calendar_id)
            pers_display = pers_name + (f" ({pers_account})" if pers_account else "")
        except Exception:
            pers_display = cp.personal_calendar_id
        cfg_info.append("    Personal: ", style="bold")
        cfg_info.append(pers_display + "\n")
        cfg_info.append(f"              {cp.personal_calendar_id}", style="dim")

    console.print(Panel(cfg_info, title="[bold]EDS Calendar Sync — Status[/bold]"))

    # Keep a set of configured pair IDs to mark them in the DB section.
    configured_pairs = {(cp.work_calendar_id, cp.personal_calendar_id) for cp in config_pairs}

    # -- State DB section ----------------------------------------------------
    rows = query_status_all_pairs(db_path)

    if not rows:
        if not db_exists:
            console.print(
                "[yellow]No state database yet — run[/] "
                "[cyan]eds-calendar-sync sync[/] "
                "[yellow]to create it.[/]"
            )
        else:
            console.print("[yellow]State database is empty — no syncs recorded yet.[/]")
        return

    # Group rows by (work_calendar_id, personal_calendar_id) pair
    pairs = {}
    for row in rows:
        key = (row["work_calendar_id"], row["personal_calendar_id"])
        pairs.setdefault(key, []).append(row)

    for (w_id, p_id), pair_rows in pairs.items():
        # Resolve display names (best-effort; fall back to short UID on failure)
        def _short(uid: str) -> str:
            return uid[:16] + "…" if len(uid) > 16 else uid

        try:
            w_name, w_acct, _ = get_calendar_display_info(w_id)
            w_label = w_name + (f" ({w_acct})" if w_acct else "")
        except Exception:
            w_label = _short(w_id)

        try:
            p_name, p_acct, _ = get_calendar_display_info(p_id)
            p_label = p_name + (f" ({p_acct})" if p_acct else "")
        except Exception:
            p_label = _short(p_id)

        is_configured_pair = (w_id, p_id) in configured_pairs
        pair_title = f"[bold]{w_label}[/bold] ↔ [bold]{p_label}[/bold]"
        if is_configured_pair:
            pair_title += "  [green](configured)[/green]"

        table = Table(show_header=True, header_style="bold cyan", box=None, padding=(0, 2))
        table.add_column("Direction")
        table.add_column("Tracked", justify="right")
        table.add_column("Last sync")

        overall_last_sync = 0
        for row in pair_rows:
            direction = "Work → Personal" if row["origin"] == "source" else "Personal → Work"
            ts = row["last_sync_at"] or 0
            overall_last_sync = max(overall_last_sync, ts)
            last_sync_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "—"
            table.add_row(direction, str(row["count"]), last_sync_str)

        console.print(Panel(table, title=pair_title, expand=False))


# ---------------------------------------------------------------------------
# Subcommand: doctor
# ---------------------------------------------------------------------------


@app.command()
def doctor() -> None:
    """Run environment/config preflight checks (read-only).

    Exits 3 (ENVIRONMENT) if any check fails. Use `--output json` for a
    machine-readable list of checks.
    """
    import gi

    gi.require_version("EDataServer", "1.2")
    from gi.repository import EDataServer

    from eds_calendar_sync.preflight import CheckResult
    from eds_calendar_sync.preflight import collect_preflight_checks

    global_defaults, pairs = _load_app_config(_config_path())

    checks: list[CheckResult] = []
    registry = None
    try:
        registry = EDataServer.SourceRegistry.new_sync(None)
        checks.append(CheckResult("EDS registry", True, "reachable"))
    except Exception as e:
        checks.append(
            CheckResult("EDS registry", False, str(e), "Is evolution-data-server running?")
        )

    if registry is not None and pairs:
        cfg = _build_config_for_pair(
            pairs[0],
            global_defaults,
            to_personal=False,
            to_work=False,
            dry_run=True,
            refresh=False,
            clear=False,
            yes=True,
            keep_reminders=False,
        )
        checks.extend(collect_preflight_checks(cfg, registry))

    ok = all(c.ok for c in checks)

    if state.output == "json":
        _emit_result(
            "doctor",
            {"ok": ok, "checks": [c.__dict__ for c in checks]},
            ok=ok,
            exit_code=ExitCode.OK if ok else ExitCode.ENVIRONMENT,
        )
    else:
        table = Table(show_header=True, header_style="bold cyan", box=None, padding=(0, 2))
        table.add_column("Check")
        table.add_column("Status")
        table.add_column("Detail", overflow="fold")
        for c in checks:
            status = Text("✓ ok", style="green") if c.ok else Text("✗ fail", style="bold red")
            table.add_row(c.name, status, c.detail or c.hint)
        console.print(Panel(table, title="[bold]EDS Calendar Sync — Doctor[/bold]"))

    if not ok:
        raise typer.Exit(int(ExitCode.ENVIRONMENT))


# ---------------------------------------------------------------------------
# Subcommand: config
# ---------------------------------------------------------------------------


@app.command()
def config() -> None:
    """Show the effective configuration (paths and pairs) without connecting."""
    cfg_path = _config_path()
    db_path = _state_db_path()
    _, pairs = _load_app_config(cfg_path)

    pairs_data = [
        {
            "name": p.name,
            "work_calendar_id": p.work_calendar_id,
            "personal_calendar_id": p.personal_calendar_id,
            "direction": p.sync_direction,
            "start_date": p.start_date.isoformat() if p.start_date else None,
            "keep_reminders": p.keep_reminders,
            "private_work_sync": p.private_work_sync,
            "work_account_email": p.work_account_email,
        }
        for p in pairs
    ]
    data = {
        "config_path": str(cfg_path),
        "config_exists": cfg_path.exists(),
        "state_db_path": str(db_path),
        "state_db_exists": db_path.exists(),
        "pairs": pairs_data,
    }

    if state.output == "json":
        _emit_result("config", data, ok=True, exit_code=ExitCode.OK)
        return

    lines = Text()
    lines.append("  Config:   ", style="bold")
    lines.append(f"{cfg_path} " + ("✓" if cfg_path.exists() else "(not found)") + "\n")
    lines.append("  State DB: ", style="bold")
    lines.append(f"{db_path} " + ("✓" if db_path.exists() else "(not found)") + "\n")
    for p in pairs_data:
        lines.append(f"\n  [pair:{p['name']}]\n", style="bold")
        lines.append(f"    work_calendar_id     = {p['work_calendar_id']}\n")
        lines.append(f"    personal_calendar_id = {p['personal_calendar_id']}\n")
        lines.append(f"    direction            = {p['direction'] or 'both'}\n")
        lines.append(f"    start_date           = {p['start_date'] or '(none)'}\n")
    console.print(Panel(lines, title="[bold]Effective Configuration[/bold]"))


# ---------------------------------------------------------------------------
# Subcommand: calendars
# ---------------------------------------------------------------------------


@app.command()
def calendars() -> None:
    """List all configured EDS calendars."""
    import gi

    gi.require_version("EDataServer", "1.2")
    from gi.repository import EDataServer

    if state.output == "json":
        try:
            _, entries = _load_eds_calendars()
        except Exception as e:
            _fail("calendars", ExitCode.ENVIRONMENT, "eds_unavailable", str(e))
        data = [
            {"uid": suid, "display_name": sname, "account": account, "mode": mode}
            for (sname, account, mode, _style, suid) in entries
        ]
        _emit_result("calendars", data, ok=True, exit_code=ExitCode.OK)
        return

    from eds_calendar_sync.debug import list_calendars as _list_calendars

    try:
        registry = EDataServer.SourceRegistry.new_sync(None)
    except Exception as e:
        _fail("calendars", ExitCode.ENVIRONMENT, "eds_unavailable", str(e))
    _list_calendars(registry, console)


# ---------------------------------------------------------------------------
# Subcommand: inspect
# ---------------------------------------------------------------------------


@app.command()
def inspect(
    calendar_uid: Annotated[str, typer.Argument(help="Calendar UID to inspect")],
    title: Annotated[
        str | None, typer.Option(help="Filter by SUMMARY substring (case-insensitive)")
    ] = None,
    uid: Annotated[
        str | None, typer.Option(help="Filter by UID substring (case-insensitive)")
    ] = None,
    no_raw: Annotated[bool, typer.Option("--no-raw", help="Omit the raw iCal block")] = False,
    exceptions_only: Annotated[
        bool,
        typer.Option("--exceptions-only", help="Show only exception VEVENTs (have RECURRENCE-ID)"),
    ] = False,
    masters_only: Annotated[
        bool, typer.Option("--masters-only", help="Show only master VEVENTs (no RECURRENCE-ID)")
    ] = False,
) -> None:
    """Inspect / debug events in a calendar."""
    import gi

    gi.require_version("EDataServer", "1.2")
    gi.require_version("ECal", "2.0")
    gi.require_version("ICalGLib", "3.0")
    from gi.repository import ECal
    from gi.repository import EDataServer
    from gi.repository import ICalGLib

    from eds_calendar_sync.debug import dump_event

    try:
        registry = EDataServer.SourceRegistry.new_sync(None)
        source = registry.ref_source(calendar_uid)
        if not source:
            _fail(
                "inspect",
                ExitCode.ENVIRONMENT,
                "calendar_not_found",
                f"Calendar not found: {calendar_uid}",
            )
        client = ECal.Client.connect_sync(source, ECal.ClientSourceType.EVENTS, 30, None)
        _, objects = client.get_object_list_sync("#t", None)
    except typer.Exit:
        raise
    except Exception as e:
        _fail("inspect", ExitCode.ENVIRONMENT, "eds_error", str(e))

    if state.output == "rich":
        console.print(f"[bold]Calendar:[/] {source.get_display_name()} [dim]({calendar_uid})[/dim]")
        console.print(f"[bold]Events:[/] {len(objects)} total")

    title_filter = title.lower() if title else None
    uid_filter = uid.lower() if uid else None

    json_events: list[dict] = []
    count = 0
    for obj in objects:
        comp = ICalGLib.Component.new_from_string(obj) if isinstance(obj, str) else obj

        vevent = comp
        if comp.isa() == ICalGLib.ComponentKind.VCALENDAR_COMPONENT:
            vevent = comp.get_first_component(ICalGLib.ComponentKind.VEVENT_COMPONENT)
            if not vevent:
                continue

        if title_filter:
            sp = vevent.get_first_property(ICalGLib.PropertyKind.SUMMARY_PROPERTY)
            summary = (sp.get_summary() or "") if sp else ""
            if title_filter not in summary.lower():
                continue

        if uid_filter:
            if uid_filter not in (vevent.get_uid() or "").lower():
                continue

        has_rid = vevent.get_first_property(ICalGLib.PropertyKind.RECURRENCEID_PROPERTY) is not None

        if exceptions_only and not has_rid:
            continue
        if masters_only and has_rid:
            continue

        count += 1
        if state.output == "json":
            json_events.append(
                {
                    "uid": vevent.get_uid(),
                    "summary": _prop_value(vevent, ICalGLib.PropertyKind.SUMMARY_PROPERTY),
                    "dtstart": _prop_value(vevent, ICalGLib.PropertyKind.DTSTART_PROPERTY),
                    "dtend": _prop_value(vevent, ICalGLib.PropertyKind.DTEND_PROPERTY),
                    "rrule": _prop_value(vevent, ICalGLib.PropertyKind.RRULE_PROPERTY),
                    "recurrence_id": _prop_value(
                        vevent, ICalGLib.PropertyKind.RECURRENCEID_PROPERTY
                    ),
                }
            )
        else:
            dump_event(vevent, console, show_raw=not no_raw)

    if state.output == "json":
        _emit_result(
            "inspect",
            {"calendar_uid": calendar_uid, "count": count, "events": json_events},
            ok=True,
            exit_code=ExitCode.OK,
        )
    else:
        console.print(f"\n[bold]Matched {count} event(s)[/bold]")


# ---------------------------------------------------------------------------
# Subcommand: verify
# ---------------------------------------------------------------------------


@app.command()
def verify(
    work_calendar: _WORK_OPT = None,
    personal_calendar: _PERS_OPT = None,
    weeks: Annotated[
        int, typer.Option("--weeks", help="Number of weeks to check (default: 4)")
    ] = 4,
    from_date: Annotated[
        str | None,
        typer.Option("--from-date", help="Start date YYYY-MM-DD (default: today)"),
    ] = None,
    pair: _PAIR_OPT = None,
    all_pairs: Annotated[
        bool, typer.Option("--all-pairs", help="Verify every configured pair")
    ] = False,
) -> None:
    """Verify sync completeness: check that expected events appear in both calendars.

    Fetches [bold]--weeks[/] weeks of events from work and personal calendars,
    applies the same eligibility guards as sync, and reports any missing,
    stale, or orphaned events.

    By default only the first configured pair is checked; use [bold]--pair NAME[/]
    or [bold]--all-pairs[/] to select others. Exits non-zero if any issues are found.
    """
    from datetime import date
    from datetime import timedelta

    from eds_calendar_sync.verify import collect_verify_result

    global_defaults, pairs = _load_app_config(_config_path())

    # Resolve which (name, work_id, personal_id) tuples to verify.
    selected: list[tuple[str | None, str, str]] = []
    if work_calendar or personal_calendar:
        work_id = work_calendar or global_defaults.get("work_calendar_id")
        personal_id = personal_calendar or global_defaults.get("personal_calendar_id")
        if not work_id or not personal_id:
            _fail("verify", ExitCode.USAGE, "missing_ids", "Work and personal IDs required.")
        selected = [(None, work_id, personal_id)]
    else:
        relevant = pairs
        if pair is not None:
            relevant = [p for p in pairs if p.name == pair]
            if not relevant:
                _fail("verify", ExitCode.USAGE, "unknown_pair", f"No pair named {pair!r}")
        elif not all_pairs and pairs:
            relevant = pairs[:1]  # backwards compatible: first pair only
        selected = [(p.name, p.work_calendar_id, p.personal_calendar_id) for p in relevant]
        if not selected:
            work_id = global_defaults.get("work_calendar_id")
            personal_id = global_defaults.get("personal_calendar_id")
            if not work_id or not personal_id:
                _fail("verify", ExitCode.USAGE, "missing_ids", "Work and personal IDs required.")
            selected = [(None, work_id, personal_id)]

    if from_date:
        try:
            window_start = date.fromisoformat(from_date)
        except ValueError:
            _fail("verify", ExitCode.USAGE, "invalid_date", f"Invalid date: {from_date!r}")
    else:
        window_start = date.today()
    window_end = window_start + timedelta(weeks=weeks)

    # In JSON mode the human report is a diagnostic (stderr) so stdout stays a
    # single JSON document.
    report_console = err_console if state.output == "json" else console
    db_path = _state_db_path(global_defaults)

    pair_results: list[dict] = []
    exit_codes: list[ExitCode] = []
    for name, work_id, personal_id in selected:
        if state.output == "rich" and len(selected) > 1:
            console.rule(f"[bold]Pair: {name or work_id}[/bold]")
        try:
            res = collect_verify_result(
                work_calendar_id=work_id,
                personal_calendar_id=personal_id,
                state_db_path=db_path,
                console=report_console,
                window_start=window_start,
                window_end=window_end,
            )
        except Exception as e:
            pair_results.append({"pair": name, "ok": False, "error": str(e), "issues": []})
            exit_codes.append(ExitCode.ENVIRONMENT)
            continue
        pair_results.append(
            {
                "pair": name,
                "work_calendar_id": work_id,
                "personal_calendar_id": personal_id,
                "ok": res.ok,
                "counts": res.counts,
                "issues": res.issues,
            }
        )
        exit_codes.append(ExitCode.OK if res.ok else ExitCode.ERROR)

    overall = worst(exit_codes) if exit_codes else ExitCode.OK
    _emit_result(
        "verify",
        {
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "pairs": pair_results,
        },
        ok=overall == ExitCode.OK,
        exit_code=overall,
    )
    if overall != ExitCode.OK:
        raise typer.Exit(int(overall))


# ---------------------------------------------------------------------------
# Subcommand group: skills
# ---------------------------------------------------------------------------

skills_app = typer.Typer(
    no_args_is_help=True,
    rich_markup_mode="rich",
    help="Install the bundled agent skill to a skills directory.",
)
app.add_typer(skills_app, name="skills")

_SKILL_DIR = Annotated[
    Path | None,
    typer.Option("--dir", help="Skills root directory (default: ~/.agents/skills)"),
]
_SKILL_FORCE = Annotated[
    bool,
    typer.Option("--force", help="Overwrite/remove even if the existing file differs"),
]


def _skills_guard(func, *args, **kwargs):
    """Call a skills operation, mapping SkillError to USAGE and OSError to ENVIRONMENT."""
    try:
        return func(*args, **kwargs)
    except skilllib.SkillError as e:
        _fail("skills", ExitCode.USAGE, e.code, e.message)
    except OSError as e:
        _fail("skills", ExitCode.ENVIRONMENT, "write_failed", str(e))


@skills_app.command("list")
def skills_list() -> None:
    """List the bundled skills."""
    items = skilllib.list_skills()
    data = [{"name": s.name, "version": s.version, "description": s.description} for s in items]
    _emit_result("skills", {"skills": data}, ok=True, exit_code=ExitCode.OK)
    if state.output == "rich":
        table = Table(show_header=True, header_style="bold cyan", box=None, padding=(0, 2))
        table.add_column("Name")
        table.add_column("Version")
        table.add_column("Description", overflow="fold")
        for s in items:
            table.add_row(s.name, s.version, s.description)
        console.print(Panel(table, title="[bold]Bundled Skills[/bold]"))


@skills_app.command("print")
def skills_print(
    name: Annotated[str, typer.Argument(help="Skill name")] = skilllib.SKILL_NAME,
) -> None:
    """Print a bundled skill's SKILL.md to stdout (no filesystem writes)."""
    content = _skills_guard(skilllib.skill_content, name)
    if state.output == "json":
        _emit_result(
            "skills",
            {"name": name, "version": skilllib.__version__, "content": content},
            ok=True,
            exit_code=ExitCode.OK,
        )
    else:
        typer.echo(content, nl=False)


@skills_app.command("install")
def skills_install(
    name: Annotated[str, typer.Argument(help="Skill name")] = skilllib.SKILL_NAME,
    dir: _SKILL_DIR = None,
    force: _SKILL_FORCE = False,
    dry_run: _DRY_RUN = False,
) -> None:
    """Install the skill to a skills directory (default ~/.agents/skills)."""
    root = _skills_guard(skilllib.skills_root, dir)
    dest = root / name / "SKILL.md"

    if dry_run:
        data = {"name": name, "path": str(dest), "written": False, "dry_run": True}
        _emit_result("skills", data, ok=True, exit_code=ExitCode.OK)
        if state.output == "rich":
            console.print(f"[bold]Would install[/] {name} → {dest}")
        return

    dest, written = _skills_guard(skilllib.install, name, directory=dir, force=force)
    data = {"name": name, "path": str(dest), "written": written, "dry_run": False}
    _emit_result("skills", data, ok=True, exit_code=ExitCode.OK)
    if state.output == "rich":
        verb = "Installed" if written else "Already up to date"
        console.print(f"[green]{verb}[/] {name} → {dest}")


@skills_app.command("uninstall")
def skills_uninstall(
    name: Annotated[str, typer.Argument(help="Skill name")] = skilllib.SKILL_NAME,
    dir: _SKILL_DIR = None,
    force: _SKILL_FORCE = False,
) -> None:
    """Remove an installed skill (refuses if the file appears locally edited)."""
    dest, removed = _skills_guard(skilllib.uninstall, name, directory=dir, force=force)
    data = {"name": name, "path": str(dest), "removed": removed}
    _emit_result("skills", data, ok=True, exit_code=ExitCode.OK)
    if state.output == "rich":
        verb = "Removed" if removed else "Not installed"
        console.print(f"[green]{verb}[/] {name} ({dest})")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    app()
