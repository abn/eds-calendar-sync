"""
Tests for structured preflight checks in preflight.py.

These exercise ``collect_preflight_checks`` with a fake EDS registry so the
missing-UID and state-DB failure paths run without gi/EDS installed.
"""

from eds_calendar_sync.models import SyncConfig
from eds_calendar_sync.preflight import collect_preflight_checks


class _FakeRegistry:
    def __init__(self, sources=None):
        self._sources = sources or {}

    def ref_source(self, uid):
        return self._sources.get(uid)


def _cfg(tmp_path, work="dummy-work-uid", personal="dummy-personal-uid", db=None):
    return SyncConfig(
        work_calendar_id=work,
        personal_calendar_id=personal,
        state_db_path=db if db is not None else tmp_path / "state.db",
    )


def test_missing_uids_reported(tmp_path):
    cfg = _cfg(tmp_path)
    results = collect_preflight_checks(cfg, _FakeRegistry())
    by_name = {result.name: result for result in results}

    work = by_name["Work calendar"]
    personal = by_name["Personal calendar"]

    assert work.ok is False
    assert personal.ok is False
    assert cfg.work_calendar_id in work.detail
    assert cfg.personal_calendar_id in personal.detail
    assert "migrate" in work.hint
    assert "migrate" in personal.hint


def test_state_db_unwritable(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    cfg = _cfg(tmp_path, db=blocker / "state.db")

    results = collect_preflight_checks(cfg, _FakeRegistry())
    state = [result for result in results if result.name == "State database"]

    assert len(state) == 1
    assert state[0].ok is False
    assert str(blocker) in state[0].hint
    assert "ReadWritePaths" in state[0].hint or "permissions" in state[0].hint
