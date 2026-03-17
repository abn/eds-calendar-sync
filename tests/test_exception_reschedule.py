"""Integration tests for time-only rescheduled exception detection and future-series masters.

Tests that an exception VEVENT with RECURRENCE-ID date == DTSTART date but
different time (same-day time-shift) is treated as a rescheduled standalone
event rather than a non-rescheduled phantom-EXDATE occurrence.

Three scenarios:
  1. Same date AND same time  → non-rescheduled (phantom EXDATE stripped, 1 personal event)
  2. Same date, different time → rescheduled (standalone exception, 2 personal events)
  3. Different date             → rescheduled (standalone exception, 2 personal events)

Also tests future-series masters: exception VEVENTs that carry both RECURRENCE-ID
(the cut-point) and RRULE (Exchange "Change all future occurrences").  These must
be synced as standalone recurring series, not silently dropped.
"""

from eds_calendar_sync.models import SyncStats
from eds_calendar_sync.sync.two_way import run_two_way
from tests.fake_client import FakeCalendarClient

# Original occurrence slot: 2026-03-03 10:30 UTC
_ORIGINAL_TIME = "20260303T103000Z"
_ORIGINAL_END = "20260303T113000Z"

# Same-day time-shift: 2026-03-03 11:30 UTC
_SHIFTED_TIME = "20260303T113000Z"
_SHIFTED_END = "20260303T123000Z"

# Different-week reschedule: 2026-03-10 10:30 UTC
_DIFFERENT_DATE_TIME = "20260310T103000Z"
_DIFFERENT_DATE_END = "20260310T113000Z"


def _make_master_vevent(uid: str) -> str:
    """Weekly recurring meeting with the first occurrence EXDATE'd (Exchange pattern)."""
    return (
        f"BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        f"SUMMARY:Weekly 1:1\r\n"
        f"DTSTART:{_ORIGINAL_TIME}\r\n"
        f"DTEND:{_ORIGINAL_END}\r\n"
        f"DTSTAMP:20260224T000000Z\r\n"
        f"RRULE:FREQ=WEEKLY;COUNT=4\r\n"
        f"EXDATE:{_ORIGINAL_TIME}\r\n"
        f"END:VEVENT\r\n"
    )


def _make_exception_vevent(uid: str, rid: str, dtstart: str, dtend: str) -> str:
    """Exception VEVENT with the given RECURRENCE-ID and DTSTART."""
    return (
        f"BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        f"SUMMARY:Weekly 1:1\r\n"
        f"RECURRENCE-ID:{rid}\r\n"
        f"DTSTART:{dtstart}\r\n"
        f"DTEND:{dtend}\r\n"
        f"DTSTAMP:20260224T000000Z\r\n"
        f"END:VEVENT\r\n"
    )


def _make_future_series_master(uid: str, rid: str, dtstart: str, dtend: str) -> str:
    """Future-series master VEVENT: has RECURRENCE-ID (cut-point) AND RRULE.

    Exchange creates this when the organiser uses "Change all future occurrences".
    The original master's EXDATE for this date must stay (to suppress the phantom
    occurrence from the original RRULE).  This VEVENT must be synced as a new
    standalone recurring series.
    """
    return (
        f"BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        f"SUMMARY:DPS - Regular X-Domain Alignment Operations (Weekly)\r\n"
        f"RECURRENCE-ID:{rid}\r\n"
        f"DTSTART:{dtstart}\r\n"
        f"DTEND:{dtend}\r\n"
        f"DTSTAMP:20260224T000000Z\r\n"
        f"RRULE:FREQ=WEEKLY;COUNT=8\r\n"
        f"END:VEVENT\r\n"
    )


def _run(config, logger, work_client, personal_client, state_db) -> SyncStats:
    stats = SyncStats()
    run_two_way(config, stats, logger, work_client, personal_client, state_db)
    return stats


class TestExceptionRescheduleDetection:
    """Verify rescheduled-exception detection covers date AND time components."""

    def test_same_date_same_time_is_synced_as_standalone(self, state_db, sync_config, sync_logger):
        """RECURRENCE-ID date and time == DTSTART → exception VEVENT synced as standalone.

        All valid exception VEVENTs are now synced as standalone personal events
        (compound key uid::RID::rid_str) regardless of whether the occurrence is
        rescheduled.  The EXDATE in the master is left intact so the RRULE does
        not generate a duplicate at that slot, and the standalone event provides
        the occurrence visibility.  This handles Exchange personal calendars that
        re-add EXDATEs even when the master is written without them.

        Expected: 2 creates — master + standalone exception event.
        """
        uid = "EXC_SAME_TIME"
        work_client = FakeCalendarClient(
            {
                uid: _make_master_vevent(uid),
                uid + "_exc": _make_exception_vevent(
                    uid, rid=_ORIGINAL_TIME, dtstart=_ORIGINAL_TIME, dtend=_ORIGINAL_END
                ),
            }
        )
        personal_client = FakeCalendarClient({})

        _run(sync_config, sync_logger, work_client, personal_client, state_db)

        assert len(personal_client.creates) == 2, (
            "Exception VEVENT (same date+time as RID) must produce 2 personal events: "
            "master (RRULE with EXDATE intact) + standalone exception event. "
            f"Got {len(personal_client.creates)} creates."
        )

    def test_same_date_different_time_is_rescheduled(self, state_db, sync_config, sync_logger):
        """RECURRENCE-ID date == DTSTART date but time differs → rescheduled.

        Both the master (EXDATE intact, suppressing the original slot) and the
        rescheduled exception (as a standalone event at the new time) must be
        synced to personal.
        """
        uid = "EXC_TIME_SHIFT"
        work_client = FakeCalendarClient(
            {
                uid: _make_master_vevent(uid),
                uid + "_exc": _make_exception_vevent(
                    uid, rid=_ORIGINAL_TIME, dtstart=_SHIFTED_TIME, dtend=_SHIFTED_END
                ),
            }
        )
        personal_client = FakeCalendarClient({})

        _run(sync_config, sync_logger, work_client, personal_client, state_db)

        assert len(personal_client.creates) == 2, (
            "Time-shifted exception on same date must produce 2 personal events "
            "(master + standalone rescheduled exception)"
        )

    def test_different_date_is_rescheduled(self, state_db, sync_config, sync_logger):
        """RECURRENCE-ID date != DTSTART date → rescheduled (original behaviour).

        Both the master (EXDATE intact) and the rescheduled exception (standalone)
        must be synced to personal.
        """
        uid = "EXC_DIFF_DATE"
        work_client = FakeCalendarClient(
            {
                uid: _make_master_vevent(uid),
                uid + "_exc": _make_exception_vevent(
                    uid,
                    rid=_ORIGINAL_TIME,
                    dtstart=_DIFFERENT_DATE_TIME,
                    dtend=_DIFFERENT_DATE_END,
                ),
            }
        )
        personal_client = FakeCalendarClient({})

        _run(sync_config, sync_logger, work_client, personal_client, state_db)

        assert len(personal_client.creates) == 2, (
            "Different-date rescheduled exception must produce 2 personal events "
            "(master + standalone rescheduled exception)"
        )


class TestFutureSeriesMaster:
    """Exchange 'Change all future occurrences' creates a future-series master VEVENT.

    Such a VEVENT carries both RECURRENCE-ID (the cut-point in the original series)
    and RRULE (the new recurring rule for the tail of the series).  It must be synced
    as a standalone recurring series in the personal calendar, not silently discarded.

    Regression test for: DPS recurring event not syncing to personal calendar.
    """

    # Original series: weekly from 2026-01-06, cut after first occurrence.
    _UID = "DPS_FUTURE_MASTER"
    _ORIGINAL_DTSTART = "20260106T090000Z"
    _ORIGINAL_DTEND = "20260106T093000Z"
    # The cut-point: Exchange adds this as EXDATE in the original master.
    _CUT_POINT = "20260113T090000Z"
    # Future-series master starts at the cut-point.
    _FUTURE_DTEND = "20260113T093000Z"

    def _make_original_master(self) -> str:
        """Original master with one EXDATE at the cut-point."""
        return (
            f"BEGIN:VEVENT\r\n"
            f"UID:{self._UID}\r\n"
            f"SUMMARY:DPS - Regular X-Domain Alignment Operations (Weekly)\r\n"
            f"DTSTART:{self._ORIGINAL_DTSTART}\r\n"
            f"DTEND:{self._ORIGINAL_DTEND}\r\n"
            f"DTSTAMP:20260101T000000Z\r\n"
            f"RRULE:FREQ=WEEKLY;COUNT=2\r\n"
            f"EXDATE:{self._CUT_POINT}\r\n"
            f"END:VEVENT\r\n"
        )

    def test_future_series_master_is_synced(self, state_db, sync_config, sync_logger):
        """Future-series master (RECURRENCE-ID + RRULE) must be synced as a standalone series.

        Expected: 2 personal creates — the original master (1 occurrence after EXDATE
        suppresses the cut-point) and the future-series master (new weekly series).
        Before the fix, only 1 personal event was created; the future-series master
        was silently dropped.
        """
        work_client = FakeCalendarClient(
            {
                self._UID: self._make_original_master(),
                self._UID + "_future": _make_future_series_master(
                    self._UID,
                    rid=self._CUT_POINT,
                    dtstart=self._CUT_POINT,
                    dtend=self._FUTURE_DTEND,
                ),
            }
        )
        personal_client = FakeCalendarClient({})

        stats = _run(sync_config, sync_logger, work_client, personal_client, state_db)

        assert len(personal_client.creates) == 2, (
            "Future-series master (RECURRENCE-ID + RRULE) must produce 2 personal events: "
            "original master + standalone future-series master. "
            f"Got {len(personal_client.creates)} creates."
        )
        assert stats.added == 2

    def test_future_series_master_exdate_preserved(self, state_db, sync_config, sync_logger):
        """The original master's EXDATE at the cut-point must NOT be stripped.

        EXDATEs are never stripped from master events — they are authoritative and
        prevent the RRULE from generating phantom duplicates.  The future-series
        master is synced as a standalone event instead.
        """
        work_client = FakeCalendarClient(
            {
                self._UID: self._make_original_master(),
                self._UID + "_future": _make_future_series_master(
                    self._UID,
                    rid=self._CUT_POINT,
                    dtstart=self._CUT_POINT,
                    dtend=self._FUTURE_DTEND,
                ),
            }
        )
        personal_client = FakeCalendarClient({})

        _run(sync_config, sync_logger, work_client, personal_client, state_db)

        # The original master personal event must still carry its EXDATE.
        # creates holds sanitizer-assigned UIDs; look up the iCal from _events.
        # The original master has COUNT=2 in its RRULE; the future-series master has COUNT=8.
        all_icals = [personal_client._events[uid] for uid in personal_client.creates if uid]
        original_ical = next(ical for ical in all_icals if "COUNT=2" in ical)
        assert f"EXDATE:{self._CUT_POINT}" in original_ical, (
            "Original master's EXDATE at the cut-point must be preserved so the "
            "original RRULE does not generate a phantom occurrence."
        )


class TestExchangeExdateRegression:
    """Regression: Exchange re-adds EXDATEs after any write, so stripping does not help.

    Root cause of the DPS bug: the work master had EXDATEs for every explicitly-defined
    occurrence (Exchange's normal representation).  The syncer stripped those EXDATEs
    before writing to personal.  On read-back, Exchange had re-added them all — so the
    personal mirror still blocked every RRULE occurrence and nothing showed in GNOME Calendar.

    Fix: stop stripping EXDATEs.  Instead, sync every valid exception VEVENT as a standalone
    personal event (compound key uid::RID::rid_str).  The master provides RRULE coverage for
    non-exception dates; the standalone events provide visibility for exception dates even
    when the master EXDATE blocks the RRULE at those dates.
    """

    # Weekly recurring series: 4 occurrences starting 2026-03-03.
    _UID = "DPS_EXDATE_REGRESSION"
    _OCC1 = "20260303T090000Z"  # week 1 — has exception VEVENT, EXDATE in master
    _OCC1_END = "20260303T093000Z"
    _OCC2 = "20260310T090000Z"  # week 2 — has exception VEVENT, EXDATE in master
    _OCC2_END = "20260310T093000Z"
    # weeks 3 and 4 are plain RRULE occurrences (no exception VEVENTs, no EXDATEs)

    def _make_master(self) -> str:
        """Master with EXDATEs for the two explicitly-defined occurrences."""
        return (
            f"BEGIN:VEVENT\r\n"
            f"UID:{self._UID}\r\n"
            f"SUMMARY:DPS Weekly\r\n"
            f"DTSTART:{self._OCC1}\r\n"
            f"DTEND:{self._OCC1_END}\r\n"
            f"DTSTAMP:20260224T000000Z\r\n"
            f"RRULE:FREQ=WEEKLY;COUNT=4\r\n"
            f"EXDATE:{self._OCC1}\r\n"
            f"EXDATE:{self._OCC2}\r\n"
            f"END:VEVENT\r\n"
        )

    def _make_exception(self, rid: str, dtstart: str, dtend: str) -> str:
        return (
            f"BEGIN:VEVENT\r\n"
            f"UID:{self._UID}\r\n"
            f"SUMMARY:DPS Weekly\r\n"
            f"RECURRENCE-ID:{rid}\r\n"
            f"DTSTART:{dtstart}\r\n"
            f"DTEND:{dtend}\r\n"
            f"DTSTAMP:20260224T000000Z\r\n"
            f"END:VEVENT\r\n"
        )

    def test_exception_vevents_produce_standalone_events(self, state_db, sync_config, sync_logger):
        """Every valid exception VEVENT must produce a standalone personal event.

        With stripping removed, the master's EXDATEs block the RRULE at weeks 1 and 2.
        The only way those occurrences are visible in the personal calendar is via the
        standalone events synced from the exception VEVENTs.  Both must be created.
        """
        work_client = FakeCalendarClient(
            {
                self._UID: self._make_master(),
                self._UID + "_occ1": self._make_exception(self._OCC1, self._OCC1, self._OCC1_END),
                self._UID + "_occ2": self._make_exception(self._OCC2, self._OCC2, self._OCC2_END),
            }
        )
        personal_client = FakeCalendarClient({})

        stats = _run(sync_config, sync_logger, work_client, personal_client, state_db)

        # master + 2 standalone exception events = 3 creates
        assert len(personal_client.creates) == 3, (
            "Expected 3 personal creates: master (RRULE, 2 EXDATEs) + 2 standalone "
            f"exception events. Got {len(personal_client.creates)}."
        )
        assert stats.added == 3

    def test_master_exdates_not_stripped(self, state_db, sync_config, sync_logger):
        """Master EXDATEs must be preserved verbatim in the personal mirror.

        If EXDATEs were stripped (old behaviour), Exchange would re-add them anyway,
        causing the RRULE to show nothing at those dates in GNOME Calendar.  Even for
        non-Exchange personal calendars, preserving EXDATEs is correct: the RRULE
        occurrence is blocked and the standalone exception event fills the slot instead.
        """
        work_client = FakeCalendarClient(
            {
                self._UID: self._make_master(),
                self._UID + "_occ1": self._make_exception(self._OCC1, self._OCC1, self._OCC1_END),
                self._UID + "_occ2": self._make_exception(self._OCC2, self._OCC2, self._OCC2_END),
            }
        )
        personal_client = FakeCalendarClient({})

        _run(sync_config, sync_logger, work_client, personal_client, state_db)

        all_icals = [personal_client._events[uid] for uid in personal_client.creates if uid]
        # The master has RRULE:FREQ=WEEKLY;COUNT=4; standalone events have no RRULE.
        master_ical = next(ical for ical in all_icals if "COUNT=4" in ical)
        assert f"EXDATE:{self._OCC1}" in master_ical, (
            f"Master EXDATE for week-1 occurrence ({self._OCC1}) must be preserved."
        )
        assert f"EXDATE:{self._OCC2}" in master_ical, (
            f"Master EXDATE for week-2 occurrence ({self._OCC2}) must be preserved."
        )

    def test_standalone_events_have_no_exdate(self, state_db, sync_config, sync_logger):
        """Standalone exception events must not carry EXDATEs.

        Exception VEVENTs have no EXDATE property; the sanitizer must not inject one.
        An EXDATE on a non-recurring standalone event would be meaningless.
        """
        work_client = FakeCalendarClient(
            {
                self._UID: self._make_master(),
                self._UID + "_occ1": self._make_exception(self._OCC1, self._OCC1, self._OCC1_END),
            }
        )
        personal_client = FakeCalendarClient({})

        _run(sync_config, sync_logger, work_client, personal_client, state_db)

        all_icals = [personal_client._events[uid] for uid in personal_client.creates if uid]
        standalone_icals = [ical for ical in all_icals if "COUNT=4" not in ical]
        assert standalone_icals, "Expected at least one standalone exception event."
        for ical in standalone_icals:
            assert "EXDATE" not in ical, (
                "Standalone exception personal event must not contain EXDATE."
            )
