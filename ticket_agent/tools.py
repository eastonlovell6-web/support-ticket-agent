"""Read-only lookups. Each tool takes named values and returns one record, or
None when nothing matches. Add your own with `type: python` or `register`."""

from __future__ import annotations

import csv
import importlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .models import ConfigError, LookupFailed, ServiceDown

Record = dict[str, Any]
Tool = Callable[[dict[str, str]], "Record | None"]
MAX_RESPONSE_BYTES = 1_000_000


def env(text: str) -> str:
    """Replace ${NAME} with an environment variable, so secrets stay out of files."""

    def replace(match: re.Match[str]) -> str:
        value = os.environ.get(match[1])
        if not value:
            raise ConfigError(f"environment variable {match[1]} is not set")
        return value

    return re.sub(r"\$\{(\w+)\}", replace, text)


def csv_tool(options: Record, base: Path) -> Tool:
    path = base / options["path"]
    if not path.is_file():
        raise ConfigError(f"CSV file not found: {path}")

    def run(values: dict[str, str]) -> Record | None:
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            unknown = set(values) - set(reader.fieldnames or [])
            if unknown:
                raise LookupFailed(f"{path.name} has no column {sorted(unknown)}")
            wanted = {k: v.strip().casefold() for k, v in values.items()}
            rows = [
                row
                for row in reader
                if all((row[k] or "").strip().casefold() == v for k, v in wanted.items())
            ]
        if len(rows) > 1:
            raise LookupFailed(f"{len(rows)} rows in {path.name} match, expected one")
        return rows[0] if rows else None

    return run


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect could carry the API key to another host, so none are followed."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def http_tool(options: Record, base: Path) -> Tool:
    """GET a JSON API. There is no option for any other HTTP method."""
    url_template = options["url"]
    parts = urllib.parse.urlsplit(url_template)
    local = parts.hostname in ("localhost", "127.0.0.1")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise ConfigError(f"http tool needs an https:// address: {url_template}")
    if "{" in parts.netloc:
        raise ConfigError("an http tool's host can't contain a placeholder")
    headers = {k: env(str(v)) for k, v in options.get("headers", {}).items()}
    headers.setdefault("Accept", "application/json")
    result_path = options.get("result", "")
    timeout = float(options.get("timeout", 20))
    opener = urllib.request.build_opener(_NoRedirects)

    def run(values: dict[str, str]) -> Record | None:
        for name, value in values.items():
            # Values come from an email: don't let one climb to another endpoint.
            if ".." in value or "/" in value or "\\" in value or value == ".":
                raise LookupFailed(f"{name} has characters that aren't allowed in a URL")
        url = re.sub(
            r"\{(\w+)\}",
            lambda m: urllib.parse.quote(values[m[1]], safe=""),
            url_template,
        )
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if error.code in (401, 403, 429) or error.code >= 500:
                raise ServiceDown(f"{parts.hostname} answered {error.code}") from None
            raise LookupFailed(f"{parts.hostname} answered {error.code}") from None
        except OSError as error:
            raise ServiceDown(f"{parts.hostname}: {type(error).__name__}") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise LookupFailed("the response was too large")
        try:
            data = json.loads(raw)
        except ValueError:
            raise LookupFailed("the response wasn't JSON") from None
        for key in filter(None, result_path.split(".")):
            if isinstance(data, dict):
                data = data.get(key)
            elif isinstance(data, list) and key.isdigit():
                data = data[int(key)] if int(key) < len(data) else None
            else:
                data = None
        if isinstance(data, list):
            if len(data) > 1:
                raise LookupFailed(f"{len(data)} records match, expected one")
            data = data[0] if data else None
        if data is not None and not isinstance(data, dict):
            raise LookupFailed("the response wasn't a single record")
        return data or None

    return run


def python_tool(options: Record, base: Path) -> Tool:
    """Call your own function: `function: my_module:find_order`."""
    module, _, name = options["function"].partition(":")
    try:
        function = getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError, ValueError) as error:
        raise ConfigError(f"can't load {options['function']}: {error}") from None

    def run(values: dict[str, str]) -> Record | None:
        result = function(**values)
        if result is not None and not isinstance(result, dict):
            raise LookupFailed(f"{options['function']} must return a dict or None")
        return result

    return run


REGISTRY: dict[str, Callable[[Record, Path], Tool]] = {
    "csv": csv_tool,
    "http": http_tool,
    "python": python_tool,
}


def register(name: str, factory: Callable[[Record, Path], Tool]) -> None:
    REGISTRY[name] = factory


def build(name: str, options: Record, base: Path) -> Tool:
    factory = REGISTRY.get(options.get("type", ""))
    if factory is None:
        raise ConfigError(f"tool {name}: type must be one of {sorted(REGISTRY)}")
    try:
        return factory(options, base)
    except KeyError as error:
        raise ConfigError(f"tool {name}: missing setting {error}") from None
