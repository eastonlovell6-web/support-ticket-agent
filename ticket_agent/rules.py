"""The `when:` conditions that choose a reply. A value that can't be compared
never matches, so bad data ends with a person instead of a wrong reply."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from .models import ConfigError
from .template import MissingValue, lookup

OPERATORS = {"is", "not", "in", "at_least", "at_most", "exists", "within_days", "older_than_days"}
NUMERIC = {"at_least", "at_most", "within_days", "older_than_days"}


def check_condition(where: str, condition: Any) -> None:
    if not isinstance(condition, dict):
        return
    if not condition or (unknown := set(condition) - OPERATORS):
        raise ConfigError(f"{where}: unknown condition {sorted(unknown) if condition else '{}'}, "
                          f"use {sorted(OPERATORS)}")
    for name in NUMERIC & set(condition):
        if isinstance(condition[name], bool) or not isinstance(condition[name], (int, float)):
            raise ConfigError(f"{where}: {name} needs a number")
    if "in" in condition and not isinstance(condition["in"], list):
        raise ConfigError(f"{where}: in needs a list")
    if "exists" in condition and not isinstance(condition["exists"], bool):
        raise ConfigError(f"{where}: exists needs true or false")


def _text(value: Any) -> str:
    return str(value).strip().casefold()


def _age_in_days(value: Any, today: date) -> int:
    return (today - datetime.fromisoformat(str(value).strip()).date()).days


def _holds(operator: str, expected: Any, value: Any, today: date) -> bool:
    if operator == "is":
        return _text(value) == _text(expected)
    if operator == "not":
        return _text(value) != _text(expected)
    if operator == "in":
        return _text(value) in [_text(e) for e in expected]
    if operator == "at_least":
        return float(value) >= expected
    if operator == "at_most":
        return float(value) <= expected
    if operator == "within_days":
        return 0 <= _age_in_days(value, today) <= expected
    if operator == "older_than_days":
        return _age_in_days(value, today) > expected
    raise ValueError(operator)


def matches(when: dict[str, Any], context: dict[str, Any], today: date) -> bool:
    for path, condition in when.items():
        checks = dict(condition) if isinstance(condition, dict) else {"is": condition}
        should_exist = checks.pop("exists", True)
        try:
            value = lookup(path, context)
        except MissingValue:
            if should_exist:
                return False
            continue
        if not should_exist:
            return False
        try:
            if not all(_holds(op, expected, value, today) for op, expected in checks.items()):
                return False
        except (ValueError, TypeError):
            return False
    return True
