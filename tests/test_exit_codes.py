import pytest

from eds_calendar_sync.exit_codes import PRECEDENCE
from eds_calendar_sync.exit_codes import ExitCode
from eds_calendar_sync.exit_codes import worst


def test_member_values():
    assert ExitCode.OK == 0
    assert ExitCode.ERROR == 1
    assert ExitCode.USAGE == 2
    assert ExitCode.ENVIRONMENT == 3
    assert ExitCode.PARTIAL == 4
    assert ExitCode.BUDGET == 5
    assert ExitCode.LOCKED == 75
    assert ExitCode.INTERRUPT == 130


def test_precedence_order():
    assert PRECEDENCE == (
        ExitCode.ENVIRONMENT,
        ExitCode.LOCKED,
        ExitCode.BUDGET,
        ExitCode.ERROR,
        ExitCode.PARTIAL,
        ExitCode.OK,
    )


def test_worst_empty_is_ok():
    assert worst([]) is ExitCode.OK


def test_worst_single_returns_itself():
    for code in ExitCode:
        assert worst([code]) is code


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        ([ExitCode.OK, ExitCode.PARTIAL, ExitCode.LOCKED], ExitCode.LOCKED),
        ([ExitCode.OK, ExitCode.ERROR, ExitCode.PARTIAL], ExitCode.ERROR),
        ([ExitCode.ENVIRONMENT, ExitCode.LOCKED], ExitCode.ENVIRONMENT),
    ],
)
def test_worst_mixture(codes, expected):
    assert worst(codes) is expected


def test_worst_accepts_generator():
    assert (
        worst(code for code in [ExitCode.OK, ExitCode.PARTIAL, ExitCode.LOCKED]) is ExitCode.LOCKED
    )


def test_worst_accepts_set():
    assert worst({ExitCode.OK, ExitCode.PARTIAL}) is ExitCode.PARTIAL


def test_intenum_compares_as_int():
    assert ExitCode.OK == 0
    assert ExitCode.LOCKED == 75
