"""Fill {name.path} placeholders from a dict. Deliberately not str.format or a
template language: values are inserted once, as text, and nothing is evaluated."""

from __future__ import annotations

import re
from typing import Any

PLACEHOLDER = re.compile(r"\{([A-Za-z_]\w*(?:\.\w+)*)\}")


class MissingValue(Exception):
    pass


def lookup(path: str, context: dict[str, Any]) -> Any:
    value: Any = context
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            raise MissingValue(path)
        value = value[part]
    if value is None or value == "":
        raise MissingValue(path)
    return value


def paths(text: str) -> list[str]:
    return PLACEHOLDER.findall(text)


def fill(text: str, context: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        value = lookup(match[1], context)
        if isinstance(value, (dict, list)):
            raise MissingValue(f"{match[1]} is not a single value")
        return str(value)

    return PLACEHOLDER.sub(replace, text)
