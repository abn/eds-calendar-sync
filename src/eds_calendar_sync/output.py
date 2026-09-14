"""Machine-readable output contract for eds-calendar-sync."""

import json
import uuid
from dataclasses import dataclass
from dataclasses import field

import typer
from rich.console import Console

SCHEMA_VERSION = 1


@dataclass
class Envelope:
    schema_version: int = SCHEMA_VERSION
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    command: str = ""
    ok: bool = True
    exit_code: int = 0
    error: dict | None = None
    data: object | None = None

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "command": self.command,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "error": self.error,
            "data": self.data,
        }


def json_error(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def dumps(payload: dict) -> str:
    return json.dumps(payload, default=str)


def emit_json(payload: dict) -> None:
    typer.echo(dumps(payload))


class Output:
    def __init__(self, mode: str = "rich", quiet: bool = False, no_color: bool = False) -> None:
        if mode not in {"rich", "json"}:
            raise ValueError(f"invalid output mode: {mode!r}")
        self.mode = mode
        self.quiet = quiet
        self.no_color = no_color

    @property
    def data_console(self) -> Console:
        return Console(no_color=self.no_color)

    @property
    def diag_console(self) -> Console:
        return Console(stderr=True, no_color=self.no_color)

    def emit(self, payload: dict) -> None:
        if self.mode == "json":
            emit_json(payload)

    def error(self, message: str) -> None:
        self.diag_console.print(message)

    def info(self, message: str) -> None:
        if not self.quiet:
            self.diag_console.print(message)
