"""Load and check the settings file. Unsafe or broken settings stop here, before
any ticket is read."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .models import ConfigError
from .rules import check_condition
from .template import paths

NAME = re.compile(r"^[a-z][a-z0-9_]*$")
RESERVED = {"sender", "fields", "other"}


@dataclass(frozen=True)
class Field:
    description: str
    pattern: str | None = None
    required: bool = True


@dataclass(frozen=True)
class Lookup:
    name: str
    tool: str
    values: dict[str, str]
    owner: str | None = None
    public: bool = False


@dataclass(frozen=True)
class Reply:
    body: str
    when: dict[str, Any] = field(default_factory=dict)
    auto_send: bool = False


@dataclass(frozen=True)
class TicketType:
    name: str
    description: str
    fields: dict[str, Field]
    lookups: tuple[Lookup, ...]
    replies: tuple[Reply, ...]


@dataclass(frozen=True)
class Config:
    base: Path
    company: str
    handoff_to: str
    greeting: str
    signoff: str
    mode: str
    max_auto_replies_per_day: int
    model: str
    effort: str
    inbox: dict[str, Any]
    tools: dict[str, dict[str, Any]]
    types: dict[str, TicketType]


def _keys(where: str, data: Any, allowed: set[str], required: set[str] = frozenset()) -> dict:
    if not isinstance(data, dict):
        raise ConfigError(f"{where} must be a set of named settings")
    if unknown := set(data) - allowed:
        raise ConfigError(f"{where}: unknown setting {sorted(map(str, unknown))}")
    if missing := required - set(data):
        raise ConfigError(f"{where}: missing setting {sorted(missing)}")
    return data


def _flag(where: str, data: dict, key: str, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):  # "false" in quotes would otherwise count as true
        raise ConfigError(f"{where}: {key} must be true or false")
    return value


def _ticket_type(name: str, data: Any, tools: dict) -> TicketType:
    where = f"ticket type {name}"
    if not NAME.match(name) or name in RESERVED:
        raise ConfigError(f"{where}: use a lowercase name that isn't {sorted(RESERVED)}")
    _keys(where, data, {"description", "fields", "lookups", "replies"}, {"description"})

    fields = {}
    for key, raw in (data.get("fields") or {}).items():
        _keys(f"{where}, field {key}", raw, {"description", "pattern", "required"}, {"description"})
        if pattern := raw.get("pattern"):
            try:
                re.compile(pattern)
            except re.error as error:
                raise ConfigError(f"{where}, field {key}: bad pattern: {error}") from None
        required = _flag(f"{where}, field {key}", raw, "required", True)
        fields[key] = Field(raw["description"], pattern, required)

    # Which names a placeholder may start with; grows as lookups are declared.
    known = {"sender"} | ({"fields"} if fields else set())
    verified: set[str] = set()  # lookups known to belong to the sender

    def check_paths(text: str, spot: str) -> None:
        for path in paths(text):
            root, _, rest = path.partition(".")
            if root not in known:
                raise ConfigError(f"{spot}: nothing called {{{path}}} is available here")
            if root == "sender" and rest != "email":
                raise ConfigError(f"{spot}: only {{sender.email}} is available")
            if root == "fields" and rest not in fields:
                raise ConfigError(f"{spot}: there is no field {{{path}}}")

    lookups = []
    for raw in data.get("lookups") or []:
        _keys(f"{where} lookup", raw, {"name", "tool", "with", "owner", "public"},
              {"name", "tool", "with"})
        spot = f"{where}, lookup {raw['name']}"
        if raw["tool"] not in tools:
            raise ConfigError(f"{spot}: no tool called {raw['tool']}")
        if not NAME.match(raw["name"]) or raw["name"] in known | RESERVED:
            raise ConfigError(f"{spot}: that name is already used or not allowed")
        if not isinstance(raw["with"], dict) or not raw["with"]:
            raise ConfigError(f"{spot}: `with` needs at least one value")
        values = {str(k): str(v) for k, v in raw["with"].items()}
        for value in values.values():
            check_paths(value, spot)
        public = _flag(spot, raw, "public", False)
        # Anyone can type someone else's order number into an email. So a lookup
        # must be tied to the sender, or say outright that its data is public.
        tied = any(
            v == "{sender.email}" or (paths(v) and v == f"{{{paths(v)[0]}}}"
                                      and paths(v)[0].split(".")[0] in verified)
            for v in values.values()
        )
        if not (raw.get("owner") or tied or public):
            raise ConfigError(
                f"{spot}: say who the record belongs to. Set `owner` to the column that "
                "holds the customer's email, look it up by {sender.email}, or set "
                "`public: true` if anyone may see it"
            )
        if raw.get("owner") or tied:
            verified.add(raw["name"])
        known.add(raw["name"])
        lookups.append(Lookup(raw["name"], raw["tool"], values, raw.get("owner"), public))

    replies = []
    for index, raw in enumerate(data.get("replies") or [], 1):
        spot = f"{where}, reply {index}"
        _keys(spot, raw, {"when", "body", "auto_send"}, {"body"})
        when = raw.get("when") or {}
        if not isinstance(when, dict):
            raise ConfigError(f"{spot}: `when` must be a set of conditions")
        for path, condition in when.items():
            check_paths(f"{{{path}}}", spot)
            check_condition(spot, condition)
        check_paths(raw["body"], spot)
        auto_send = _flag(spot, raw, "auto_send", False)
        if auto_send and any(p.startswith("fields.") for p in paths(raw["body"])):
            # Otherwise a forged From address could make you email chosen text to anyone.
            raise ConfigError(f"{spot}: an auto_send reply can't repeat text from the email")
        replies.append(Reply(raw["body"].strip(), when, auto_send))

    return TicketType(name, data["description"], fields, tuple(lookups), tuple(replies))


def load(path: str | Path) -> Config:
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ConfigError(f"can't read {path}: {error.strerror}") from None
    except yaml.YAMLError as error:
        raise ConfigError(f"{path} isn't valid YAML: {error}") from None
    _keys(
        str(path), data,
        {"company", "handoff_to", "greeting", "signoff", "mode", "max_auto_replies_per_day",
         "model", "effort", "inbox", "tools", "ticket_types"},
        {"company", "handoff_to", "inbox", "ticket_types"},
    )
    mode = data.get("mode", "draft")
    if mode not in ("draft", "auto"):
        raise ConfigError("mode must be draft or auto")
    limit = data.get("max_auto_replies_per_day", 1)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise ConfigError("max_auto_replies_per_day must be a whole number")
    if not isinstance(data["ticket_types"], dict) or not data["ticket_types"]:
        raise ConfigError("ticket_types needs at least one type")
    tools = data.get("tools") or {}
    return Config(
        base=path.resolve().parent,
        company=data["company"],
        handoff_to=data["handoff_to"],
        greeting=data.get("greeting", "Hi,"),
        signoff=data.get("signoff", data["company"]),
        mode=mode,
        max_auto_replies_per_day=limit,
        model=data.get("model", "claude-opus-5-6"),
        effort=data.get("effort", "medium"),
        inbox=data["inbox"],
        tools=tools,
        types={n: _ticket_type(n, t, tools) for n, t in data["ticket_types"].items()},
    )
