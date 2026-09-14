"""Process exit codes for the CLI.

These codes let automation distinguish *why* a run failed, not just that it
did, so callers can decide whether to retry, back off, or alert.
"""

from collections.abc import Iterable
from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    ERROR = 1
    USAGE = 2
    ENVIRONMENT = 3
    PARTIAL = 4
    BUDGET = 5
    # Mirrors sysexits EX_TEMPFAIL: a transient condition worth retrying.
    LOCKED = 75
    INTERRUPT = 130


PRECEDENCE: tuple[ExitCode, ...] = (
    ExitCode.ENVIRONMENT,
    ExitCode.LOCKED,
    ExitCode.BUDGET,
    ExitCode.ERROR,
    ExitCode.PARTIAL,
    ExitCode.OK,
)


def worst(codes: Iterable[ExitCode]) -> ExitCode:
    """Return the highest-precedence code in *codes*, or OK when empty."""
    rank = {code: index for index, code in enumerate(PRECEDENCE)}
    return min(codes, key=lambda code: rank.get(code, -1), default=ExitCode.OK)
