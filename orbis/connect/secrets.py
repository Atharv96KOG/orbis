"""
Process-wide registry of credential values that must never be written out.

Connectors register every credential they hold -- including ones that never
pass through an environment variable, such as keys read from
~/.aws/credentials or short-lived assumed-role credentials -- and the CLI's
redactor scrubs all of them from logs and output files.
"""
from __future__ import annotations

_MIN_LENGTH = 8  # shorter values would redact ordinary text
_values: set[str] = set()


def register(*values: str | None) -> None:
    for value in values:
        if value and len(value) >= _MIN_LENGTH:
            _values.add(value)


def known() -> list[str]:
    """Registered values, longest first, so a value containing another is replaced whole."""
    return sorted(_values, key=len, reverse=True)
