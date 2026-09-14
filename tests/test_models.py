"""
Tests for config/state path resolution in models.py.

Precedence: env override > XDG > legacy (~/.config, ~/.local/share).  XDG paths
equal the legacy paths unless the XDG vars are set, so the fallback only matters
when XDG is set and the XDG file is absent while a legacy file exists.
"""

from eds_calendar_sync import models


def test_config_env_override(monkeypatch, tmp_path):
    target = tmp_path / "custom.conf"
    monkeypatch.setenv("EDS_CALENDAR_SYNC_CONFIG", str(target))
    assert models.default_config_path() == target


def test_state_db_env_override(monkeypatch, tmp_path):
    target = tmp_path / "custom.db"
    monkeypatch.setenv("EDS_CALENDAR_SYNC_STATE_DB", str(target))
    assert models.default_state_db_path() == target


def test_config_uses_xdg_file_when_present(monkeypatch, tmp_path):
    monkeypatch.delenv("EDS_CALENDAR_SYNC_CONFIG", raising=False)
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    (xdg / "eds-calendar-sync.conf").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    assert models.default_config_path() == xdg / "eds-calendar-sync.conf"


def test_config_falls_back_to_legacy_when_xdg_absent(monkeypatch, tmp_path):
    monkeypatch.delenv("EDS_CALENDAR_SYNC_CONFIG", raising=False)
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    legacy = home / ".config" / "eds-calendar-sync.conf"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    assert models.default_config_path() == legacy


def test_config_defaults_to_xdg_when_none_exist(monkeypatch, tmp_path):
    monkeypatch.delenv("EDS_CALENDAR_SYNC_CONFIG", raising=False)
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    assert models.default_config_path() == xdg / "eds-calendar-sync.conf"


def test_config_default_without_xdg_env(monkeypatch, tmp_path):
    monkeypatch.delenv("EDS_CALENDAR_SYNC_CONFIG", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))

    assert models.default_config_path() == home / ".config/eds-calendar-sync.conf"


def test_state_db_falls_back_to_legacy_when_xdg_absent(monkeypatch, tmp_path):
    monkeypatch.delenv("EDS_CALENDAR_SYNC_STATE_DB", raising=False)
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    legacy = home / ".local" / "share" / "eds-calendar-sync-state.db"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))

    assert models.default_state_db_path() == legacy


def test_state_db_uses_xdg_when_present(monkeypatch, tmp_path):
    monkeypatch.delenv("EDS_CALENDAR_SYNC_STATE_DB", raising=False)
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    (xdg / "eds-calendar-sync-state.db").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))

    assert models.default_state_db_path() == xdg / "eds-calendar-sync-state.db"
