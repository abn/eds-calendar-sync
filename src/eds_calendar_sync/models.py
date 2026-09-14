"""
Pure data models — no EDS or sqlite imports.
"""

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

_ENV_CONFIG = "EDS_CALENDAR_SYNC_CONFIG"
_ENV_STATE_DB = "EDS_CALENDAR_SYNC_STATE_DB"


def _legacy_config() -> Path:
    return Path.home() / ".config/eds-calendar-sync.conf"


def _legacy_state_db() -> Path:
    return Path.home() / ".local/share/eds-calendar-sync-state.db"


def _xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def _xdg_data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")


def default_config_path() -> Path:
    """Resolve the config path: env override, else XDG, else the legacy location.

    XDG_CONFIG_HOME defaults to ~/.config, so the XDG path equals the legacy
    path unless XDG_CONFIG_HOME is set.  When it is set but no file exists there
    while a legacy file does, fall back to the legacy path so existing users are
    not silently disconnected from their configuration.
    """
    env = os.environ.get(_ENV_CONFIG)
    if env:
        return Path(env).expanduser()
    xdg = _xdg_config_home() / "eds-calendar-sync.conf"
    if xdg.exists() or not _legacy_config().exists():
        return xdg
    return _legacy_config()


def default_state_db_path() -> Path:
    """Resolve the state DB path: env override, else XDG, else the legacy location."""
    env = os.environ.get(_ENV_STATE_DB)
    if env:
        return Path(env).expanduser()
    xdg = _xdg_data_home() / "eds-calendar-sync-state.db"
    if xdg.exists() or not _legacy_state_db().exists():
        return xdg
    return _legacy_state_db()


class CalendarSyncError(Exception):
    """Base exception for calendar sync errors."""

    pass


class SyncLockedError(Exception):
    """Raised when another sync run already holds this calendar pair's lock.

    Deliberately not a CalendarSyncError subclass so callers can map it to a
    distinct, retryable exit code without it being swallowed by generic
    sync-error handling.
    """

    pass


@dataclass
class SyncConfig:
    """Configuration for calendar sync operation."""

    work_calendar_id: str
    personal_calendar_id: str
    state_db_path: Path
    dry_run: bool = False
    refresh: bool = False
    verbose: bool = False
    sync_direction: str = "both"  # 'both', 'to-personal', 'to-work'
    clear: bool = False
    yes: bool = False  # Auto-confirm without prompting
    keep_reminders: bool = False  # Preserve VALARM sub-components (stripped by default)
    private_work_sync: bool = False  # Replace title/strip details for work→personal privacy
    work_account_email: str | None = None  # for PARTSTAT=DECLINED detection
    start_date: date | None = None  # only sync events with an occurrence on/after this date
    max_changes: int | None = None  # abort before applying more than N mutations


@dataclass
class CalendarPairConfig:
    """Configuration for a single named calendar pair (loaded from config file)."""

    name: str
    work_calendar_id: str
    personal_calendar_id: str
    # Per-pair overrides; None means "use global default"
    sync_direction: str | None = None
    work_account_email: str | None = None
    keep_reminders: bool | None = None
    private_work_sync: bool | None = None
    start_date: date | None = None


@dataclass
class SyncStats:
    """Statistics for sync operation."""

    added: int = 0
    modified: int = 0
    deleted: int = 0
    errors: int = 0
