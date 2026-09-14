"""
Tests for verify.run_verify()'s exception-VEVENT handling.

These guard the alignment between verify and the sync engine: sync keeps
master EXDATEs and mirrors every exception VEVENT as a standalone personal
event (compound key uid::RID::rid).  verify must model the same convention,
otherwise it reports false STALE (stripped-hash mismatch) and false
ORPHANED_SOURCE (compound work UID not in its work_events map).

EDS is stubbed out via monkeypatch so the tests run without a daemon.
"""

import io
import types
from datetime import date

import gi

gi.require_version("ICalGLib", "3.0")
from gi.repository import ICalGLib
from rich.console import Console

from eds_calendar_sync import verify
from eds_calendar_sync.sync.utils import compute_hash
from tests.conftest import PERSONAL_CAL_ID
from tests.conftest import WORK_CAL_ID
from tests.fake_client import FakeCalendarClient

# ---------------------------------------------------------------------------
# iCal fixtures
# ---------------------------------------------------------------------------

_MASTER = (
    "BEGIN:VEVENT\r\n"
    "UID:REC1\r\n"
    "SUMMARY:Weekly Sync\r\n"
    "DTSTART:20260901T100000Z\r\n"
    "DTEND:20260901T110000Z\r\n"
    "DTSTAMP:20260801T000000Z\r\n"
    "RRULE:FREQ=WEEKLY;COUNT=5\r\n"
    "EXDATE:20260908T100000Z\r\n"
    "END:VEVENT\r\n"
)

# Non-rescheduled exception: DTSTART date == RECURRENCE-ID date, and the date
# is present in the master's EXDATE list.  Sync mirrors it as a standalone
# event even though it is not rescheduled.
_EXCEPTION = (
    "BEGIN:VEVENT\r\n"
    "UID:REC1\r\n"
    "SUMMARY:Weekly Sync\r\n"
    "DTSTART:20260908T100000Z\r\n"
    "DTEND:20260908T110000Z\r\n"
    "DTSTAMP:20260801T000000Z\r\n"
    "RECURRENCE-ID:20260908T100000Z\r\n"
    "END:VEVENT\r\n"
)


def _managed(uid: str, dtstart: str, dtend: str) -> str:
    return (
        f"BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        f"SUMMARY:Weekly Sync\r\n"
        f"DTSTART:{dtstart}\r\n"
        f"DTEND:{dtend}\r\n"
        f"DTSTAMP:20260801T000000Z\r\n"
        f"CATEGORIES:CALENDAR-SYNC-MANAGED\r\n"
        f"END:VEVENT\r\n"
    )


def _compound_uid(exception_ical: str) -> str:
    """Reproduce verify's compound-key format for the exception VEVENT."""
    comp = ICalGLib.Component.new_from_string(exception_ical)
    rid = comp.get_first_property(ICalGLib.PropertyKind.RECURRENCEID_PROPERTY).get_recurrenceid()
    return f"REC1::RID::{rid.as_ical_string()}"


class _FakeClient(FakeCalendarClient):
    """FakeCalendarClient plus the EDSCalendarClient methods verify calls."""

    def connect(self, timeout: int = 10) -> None:
        return None

    def get_account_email(self) -> str | None:
        return None


def _patch_clients(monkeypatch, work_client, personal_client) -> None:
    monkeypatch.setattr(
        verify,
        "EDataServer",
        types.SimpleNamespace(
            SourceRegistry=types.SimpleNamespace(new_sync=staticmethod(lambda *_a, **_k: None))
        ),
    )
    monkeypatch.setattr(
        verify,
        "EDSCalendarClient",
        lambda _registry, uid: work_client if uid == WORK_CAL_ID else personal_client,
    )
    monkeypatch.setattr(verify, "get_calendar_display_info", lambda uid: ("Cal", "acct", uid))


def _run_verify(monkeypatch, db_path, work_ical_by_key, personal_ical_by_key) -> bool:
    work_client = _FakeClient(work_ical_by_key)
    personal_client = _FakeClient(personal_ical_by_key)
    _patch_clients(monkeypatch, work_client, personal_client)

    return verify.run_verify(
        WORK_CAL_ID,
        PERSONAL_CAL_ID,
        db_path,
        Console(file=io.StringIO(), width=120),
        date(2026, 9, 1),
        date(2026, 9, 30),
    )


def _collect_verify_result(monkeypatch, db_path, work_ical_by_key, personal_ical_by_key):
    work_client = _FakeClient(work_ical_by_key)
    personal_client = _FakeClient(personal_ical_by_key)
    _patch_clients(monkeypatch, work_client, personal_client)

    return verify.collect_verify_result(
        WORK_CAL_ID,
        PERSONAL_CAL_ID,
        db_path,
        Console(file=io.StringIO(), width=120),
        date(2026, 9, 1),
        date(2026, 9, 30),
    )


def _seed(state_db, compound: str) -> None:
    """Record the master and its standalone exception as synced pairs."""
    state_db.insert_bidirectional(
        "REC1", "PM_MASTER", compute_hash(_MASTER), "tgt", "source", sanitizer_hash="x"
    )
    state_db.insert_bidirectional(
        compound, "PE_EXC", compute_hash(_EXCEPTION), "tgt", "source", sanitizer_hash="x"
    )
    state_db.commit()


def test_non_rescheduled_exception_is_not_stale_or_orphaned(monkeypatch, db_path, state_db):
    """A series with a non-rescheduled exception verifies clean.

    Regression: verify previously stripped the master's EXDATE before hashing
    and omitted the standalone exception from work_events, producing a false
    STALE and a false ORPHANED_SOURCE.
    """
    compound = _compound_uid(_EXCEPTION)
    _seed(state_db, compound)

    result = _run_verify(
        monkeypatch,
        db_path,
        {"m": _MASTER, "e": _EXCEPTION},
        {
            "pm": _managed("PM_MASTER", "20260901T100000Z", "20260901T110000Z"),
            "pe": _managed("PE_EXC", "20260908T100000Z", "20260908T110000Z"),
        },
    )

    assert result is True


def test_changed_master_is_reported_stale(monkeypatch, db_path, state_db):
    """A master whose hash no longer matches the stored source_hash is STALE."""
    compound = _compound_uid(_EXCEPTION)
    _seed(state_db, compound)

    # Change the master summary so its computed hash differs from the seed.
    changed_master = _MASTER.replace("SUMMARY:Weekly Sync", "SUMMARY:Renamed")

    result = _run_verify(
        monkeypatch,
        db_path,
        {"m": changed_master, "e": _EXCEPTION},
        {
            "pm": _managed("PM_MASTER", "20260901T100000Z", "20260901T110000Z"),
            "pe": _managed("PE_EXC", "20260908T100000Z", "20260908T110000Z"),
        },
    )

    assert result is False


def test_collect_verify_result_is_clean(monkeypatch, db_path, state_db):
    """collect_verify_result reports a clean scenario with structured counts."""
    state_db.insert_bidirectional(
        "REC1", "PM_MASTER", compute_hash(_MASTER), "tgt", "source", sanitizer_hash="x"
    )
    state_db.commit()

    result = _collect_verify_result(
        monkeypatch,
        db_path,
        {"m": _MASTER},
        {"pm": _managed("PM_MASTER", "20260901T100000Z", "20260901T110000Z")},
    )

    assert result.ok is True
    assert result.issues == []
    assert result.counts["ok"] == 1
