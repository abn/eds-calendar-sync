import json

import pytest

from eds_calendar_sync.output import Envelope
from eds_calendar_sync.output import Output
from eds_calendar_sync.output import emit_json
from eds_calendar_sync.output import json_error


def test_envelope_defaults():
    env = Envelope()
    assert env.schema_version == 1
    assert len(env.run_id) == 32
    int(env.run_id, 16)
    assert env.ok is True
    assert env.exit_code == 0
    assert env.error is None
    assert env.data is None


def test_envelope_to_dict_key_order():
    d = Envelope().to_dict()
    assert list(d.keys()) == [
        "schema_version",
        "run_id",
        "command",
        "ok",
        "exit_code",
        "error",
        "data",
    ]


def test_json_error():
    assert json_error("x", "y") == {"code": "x", "message": "y"}


def test_emit_json(capsys):
    emit_json({"a": 1})
    captured = capsys.readouterr()
    assert captured.err == ""
    lines = captured.out.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"a": 1}


def test_output_json_emit(capsys):
    Output(mode="json").emit({"b": 2})
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {"b": 2}


def test_output_rich_emit_is_noop(capsys):
    Output(mode="rich").emit({"b": 2})
    captured = capsys.readouterr()
    assert captured.out == ""


def test_output_invalid_mode():
    with pytest.raises(ValueError):
        Output(mode="bogus")


def test_output_no_color():
    assert Output(no_color=True).data_console.no_color is True


def test_output_quiet_info(capsys):
    Output(quiet=True).info("x")
    assert capsys.readouterr().err == ""


def test_output_error(capsys):
    Output().error("boom")
    assert capsys.readouterr().err.strip() == "boom"
