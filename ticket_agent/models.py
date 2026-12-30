"""The plain data objects passed between the parts, and the errors they raise."""

from __future__ import annotations

from dataclasses import dataclass, field


class ConfigError(Exception):
    """The settings file is wrong. Raised before any ticket is read."""


class LookupFailed(Exception):
    """One lookup went wrong. That ticket goes to a person; the run continues."""


class ServiceDown(Exception):
    """A connected service is unavailable. The run stops and later runs retry."""


@dataclass(frozen=True)
class Ticket:
    id: str
    sender: str
    subject: str
    body: str
    automated: bool = False  # newsletters, bounces, out-of-office replies
    references: tuple[str, ...] = ()  # earlier messages in the thread


@dataclass(frozen=True)
class Request:
    """One thing the sender asked for. An email can contain several."""

    type: str
    summary: str
    fields: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Classification:
    needs_reply: bool
    requests: tuple[Request, ...] = ()


@dataclass(frozen=True)
class RequestResult:
    request: Request
    answer: str | None  # None means a person has to handle it
    reason: str
    auto_send: bool = False


@dataclass(frozen=True)
class Decision:
    action: str  # "skip", "draft", "send" or "handoff"
    reason: str
    results: tuple[RequestResult, ...] = ()
    reply: str | None = None
    note: str | None = None
