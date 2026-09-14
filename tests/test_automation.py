"""Tests for prompt guards and change budgets in eds_calendar_sync.automation."""

import sys
from dataclasses import dataclass

import pytest

from eds_calendar_sync.automation import BudgetedClient
from eds_calendar_sync.automation import ChangeBudget
from eds_calendar_sync.automation import ChangeBudgetExceeded
from eds_calendar_sync.automation import NonInteractiveError
from eds_calendar_sync.automation import confirm
from eds_calendar_sync.automation import prompt


@dataclass
class _Stdin:
    value: bool

    def isatty(self) -> bool:
        return self.value


def test_confirm_yes_returns_without_prompt(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(False))
    assert confirm("Proceed?", yes=True, non_interactive=False) is None


def test_confirm_non_interactive_raises():
    with pytest.raises(NonInteractiveError) as excinfo:
        confirm("Proceed?", yes=False, non_interactive=True)
    assert excinfo.value.code == "non_interactive"


def test_confirm_non_tty_raises(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(False))
    with pytest.raises(NonInteractiveError):
        confirm("Proceed?", yes=False, non_interactive=False)


def test_prompt_non_interactive_raises():
    with pytest.raises(NonInteractiveError):
        prompt("Count?", non_interactive=True)


def test_prompt_non_tty_raises(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(False))
    with pytest.raises(NonInteractiveError):
        prompt("Count?", non_interactive=False)


def test_budget_unlimited_never_raises():
    budget = ChangeBudget(None)
    budget.charge(1000)
    budget.check(1000)
    assert budget.remaining is None


def test_budget_charge_within_limit_increments():
    budget = ChangeBudget(10)
    budget.charge(4)
    assert budget.used == 4
    assert budget.remaining == 6


def test_budget_charge_exceeding_limit_raises():
    budget = ChangeBudget(5)
    with pytest.raises(ChangeBudgetExceeded):
        budget.charge(6)
    assert budget.used == 0


def test_budget_check_does_not_mutate_used():
    budget = ChangeBudget(10)
    budget.charge(2)
    budget.check(5)
    assert budget.used == 2


def test_budget_check_exceeding_limit_raises():
    budget = ChangeBudget(3)
    with pytest.raises(ChangeBudgetExceeded):
        budget.check(4)
    assert budget.used == 0


def test_budget_remaining_clamps_at_zero():
    budget = ChangeBudget(3)
    budget.check(3)
    assert budget.remaining == 3
    budget.charge(3)
    assert budget.remaining == 0


def test_exception_classes_expose_code_and_message():
    nix = NonInteractiveError("no tty")
    assert nix.code == "non_interactive"
    assert nix.message == "no tty"
    assert str(nix) == "no tty"

    budget = ChangeBudgetExceeded("over")
    assert budget.code == "change_budget_exceeded"
    assert budget.message == "over"
    assert str(budget) == "over"


class _Recorder:
    """Stand-in calendar client recording mutating calls."""

    def __init__(self):
        self.calls: list[tuple[str, object]] = []

    def create_event(self, component):
        self.calls.append(("create", component))
        return "assigned-uid"

    def modify_event(self, component):
        self.calls.append(("modify", component))

    def remove_event(self, uid):
        self.calls.append(("remove", uid))

    def get_all_events(self):
        return ["evt"]


def test_budgeted_client_charges_mutations_only():
    recorder = _Recorder()
    budget = ChangeBudget(2)
    client = BudgetedClient(recorder, budget)

    assert client.create_event("a") == "assigned-uid"
    client.modify_event("b")
    assert budget.used == 2

    # Reads pass through without charging.
    assert client.get_all_events() == ["evt"]
    assert budget.used == 2

    with pytest.raises(ChangeBudgetExceeded):
        client.remove_event("u")
    # The over-budget write must not reach the wrapped client.
    assert ("remove", "u") not in recorder.calls
