"""Prompt guards and change-budget primitives for unattended operation."""

import sys

import typer


class NonInteractiveError(RuntimeError):
    code = "non_interactive"

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class ChangeBudgetExceeded(RuntimeError):
    code = "change_budget_exceeded"

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


def confirm(message: str, *, yes: bool, non_interactive: bool) -> None:
    if yes:
        return
    if non_interactive:
        raise NonInteractiveError(
            "confirmation required but --non-interactive was set; pass --yes to proceed"
        )
    if not sys.stdin.isatty():
        raise NonInteractiveError("cannot prompt for confirmation without a TTY; pass --yes")
    typer.confirm(message, abort=True)


def prompt(message: str, *, non_interactive: bool, default=None, type=int):
    if non_interactive:
        raise NonInteractiveError(message + " (non-interactive)")
    if not sys.stdin.isatty():
        raise NonInteractiveError("cannot prompt without a TTY")
    return typer.prompt(message, default=default, type=type)


class ChangeBudget:
    def __init__(self, limit: int | None):
        self.limit = limit
        self.used = 0

    @property
    def remaining(self) -> int | None:
        if self.limit is None:
            return None
        return max(0, self.limit - self.used)

    def charge(self, n: int = 1) -> None:
        if self.limit is not None and self.used + n > self.limit:
            raise ChangeBudgetExceeded(f"change budget exceeded: {self.used + n} > {self.limit}")
        self.used += n

    def check(self, projected: int) -> None:
        if self.limit is not None and self.used + projected > self.limit:
            raise ChangeBudgetExceeded(
                f"change budget exceeded: {self.used + projected} > {self.limit}"
            )
