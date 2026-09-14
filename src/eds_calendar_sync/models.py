"""
Pure data models — no EDS or sqlite imports.
"""

from dataclasses import dataclass
from datetime import date
from pathlib import Path

DEFAULT_STATE_DB = Path.home() / ".local/share/eds-calendar-sync-state.db"
DEFAULT_CONFIG = Path.home() / ".config/eds-calendar-sync.conf"


class CalendarSyncError(Exception):
    """Base exception for calendar sync errors."""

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
