"""Decide what happens to a ticket. No model here: the same classification and
the same records always give the same decision."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date
from typing import Any

from .config import Config, TicketType
from .models import (
    Classification,
    Decision,
    LookupFailed,
    Request,
    RequestResult,
    ServiceDown,
    Ticket,
)
from .rules import matches
from .template import MissingValue, fill, lookup
from .tools import Tool

MAX_FIELD_LENGTH = 200


def _normal(text: str) -> str:
    return " ".join(text.split()).casefold()


def check_fields(request: Request, kind: TicketType, ticket: Ticket) -> dict[str, str]:
    """Keep only values that are really in the email and look right."""
    email = _normal(f"{ticket.subject}\n{ticket.body}")
    good = {}
    for name, spec in kind.fields.items():
        value = request.fields.get(name, "").strip()
        problem = None
        if not value:
            problem = "is missing"
        elif len(value) > MAX_FIELD_LENGTH or not value.isprintable():
            problem = "isn't usable"
        elif _normal(value) not in email:
            problem = "isn't in the email"
        elif spec.pattern and not re.fullmatch(spec.pattern, value):
            problem = "doesn't look right"
        if problem is None:
            good[name] = value
        elif spec.required:
            raise LookupFailed(f"{name} {problem}")
    return good


def resolve(
    request: Request, ticket: Ticket, config: Config, tools: dict[str, Tool], today: date
) -> RequestResult:
    """Handle one request on its own: check fields, look things up, pick a reply."""

    def person(reason: str) -> RequestResult:
        return RequestResult(request, None, reason)

    kind = config.types.get(request.type)
    if kind is None:
        return person("not one of the ticket types the agent answers")
    if not kind.replies:
        return person(f"{kind.name} always goes to a person")
    try:
        context: dict[str, Any] = {
            "sender": {"email": ticket.sender},
            "fields": check_fields(request, kind, ticket),
        }
        for step in kind.lookups:
            values = {k: fill(v, context) for k, v in step.values.items()}
            try:
                record = tools[step.tool](values)
            except (LookupFailed, ServiceDown):
                raise
            except Exception as error:  # a plug-in tool can raise anything
                raise LookupFailed(f"{step.tool} failed ({type(error).__name__})") from error
            if record is None:
                return person(f"no {step.name} found")
            if step.owner:
                try:
                    owner = str(lookup(step.owner, record))
                except MissingValue:
                    return person(f"can't tell who the {step.name} belongs to")
                if owner.strip().casefold() != ticket.sender.casefold():
                    return person(f"the {step.name} belongs to a different email address")
            context[step.name] = record
        for reply in kind.replies:
            if matches(reply.when, context, today):
                return RequestResult(
                    request, fill(reply.body, context), "answered by a rule", reply.auto_send
                )
    except LookupFailed as error:
        return person(str(error))
    except MissingValue as error:
        return person(f"a value is missing: {error}")
    return person("no reply rule fits")


def compose(config: Config, answers: list[str]) -> str:
    return "\n\n".join([config.greeting, *answers, config.signoff]) + "\n"


def write_note(
    ticket: Ticket, reason: str, results: tuple[RequestResult, ...], config: Config
) -> str:
    lines = [f"From: {ticket.sender}", f"Subject: {ticket.subject}", "", f"Why you: {reason}"]
    for result in results:
        mark = "ready to send" if result.answer else f"needs you: {result.reason}"
        lines += ["", f"- {result.request.type}: {result.request.summary}", f"  {mark}"]
    answers = [r.answer for r in results if r.answer]
    if answers:
        lines += ["", "Suggested text for the parts that are ready:", "", compose(config, answers)]
    return "\n".join(lines).rstrip() + "\n"


def handoff(
    ticket: Ticket, reason: str, config: Config, results: tuple[RequestResult, ...] = ()
) -> Decision:
    return Decision("handoff", reason, results, note=write_note(ticket, reason, results, config))


def decide(
    ticket: Ticket,
    classification: Classification,
    config: Config,
    tools: dict[str, Tool],
    today: date,
    follow_up: bool = False,
    may_auto_send: Callable[[], bool] = lambda: True,
) -> Decision:
    if not classification.requests:
        if classification.needs_reply:
            return handoff(ticket, "it isn't clear what they need", config)
        return Decision("skip", "nothing to answer")

    results = tuple(
        resolve(request, ticket, config, tools, today) for request in classification.requests
    )
    if follow_up:
        return handoff(ticket, "they wrote back after an earlier answer", config, results)
    if open_requests := [r for r in results if r.answer is None]:
        return handoff(ticket, open_requests[0].reason, config, results)

    reply = compose(config, list(dict.fromkeys(r.answer for r in results if r.answer)))
    if config.mode != "auto" or not all(r.auto_send for r in results):
        return Decision("draft", "ready for a person to check", results, reply)
    if not may_auto_send():
        return Decision("draft", "daily limit of automatic replies reached", results, reply)
    return Decision("send", "every part may be sent automatically", results, reply)
