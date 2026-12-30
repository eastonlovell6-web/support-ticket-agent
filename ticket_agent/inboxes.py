"""Where tickets come from and where replies go. `folder` is for trying things
out, `imap` works with most mailboxes, and `python` loads your own class."""

from __future__ import annotations

import email
import email.policy
import hashlib
import html
import imaplib
import importlib
import json
import re
import smtplib
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import getaddresses, make_msgid
from pathlib import Path
from typing import Any, Protocol

from .models import ConfigError, ServiceDown, Ticket
from .tools import env


class Inbox(Protocol):
    def fetch(self) -> list[Ticket]: ...
    def draft(self, ticket: Ticket, body: str) -> None: ...
    def send(self, ticket: Ticket, body: str) -> None: ...
    def handoff(self, ticket: Ticket, to: str, note: str) -> None: ...


def one_line(text: str) -> str:
    return " ".join(str(text).split())


def reply_subject(subject: str) -> str:
    subject = one_line(subject)
    return subject if subject.lower().startswith("re:") else f"Re: {subject}"


class FolderInbox:
    """Reads tickets from JSON files and writes results as text files. Sends nothing."""

    def __init__(self, options: dict[str, Any], base: Path):
        self.path = base / options["path"]
        self.out = base / options.get("output", "output")
        if not self.path.is_dir():
            raise ConfigError(f"inbox folder not found: {self.path}")

    def fetch(self) -> list[Ticket]:
        tickets = []
        for file in sorted(self.path.glob("*.json")):
            data = json.loads(file.read_text(encoding="utf-8"))
            tickets.append(Ticket(file.stem, data["from"].lower(), data["subject"], data["body"],
                                  data.get("automated", False), tuple(data.get("references", ()))))
        return tickets

    def _write(self, kind: str, ticket: Ticket, to: str, subject: str, body: str) -> None:
        folder = self.out / kind
        folder.mkdir(parents=True, exist_ok=True)
        text = f"To: {to}\nSubject: {subject}\n\n{body}"
        (folder / f"{ticket.id}.txt").write_text(text, encoding="utf-8")

    def draft(self, ticket: Ticket, body: str) -> None:
        self._write("drafts", ticket, ticket.sender, reply_subject(ticket.subject), body)

    def send(self, ticket: Ticket, body: str) -> None:
        self._write("sent", ticket, ticket.sender, reply_subject(ticket.subject), body)

    def handoff(self, ticket: Ticket, to: str, note: str) -> None:
        self._write("handoffs", ticket, to, f"Needs you: {one_line(ticket.subject)}", note)


def _plain_text(message: EmailMessage) -> str:
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, ValueError):  # unknown or broken character set
        text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style|head)\b.*?</\1\s*>", " ", text)
        text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h\d)\s*>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return text.strip()


def _is_automated(message: EmailMessage, sender: str) -> bool:
    auto = str(message.get("Auto-Submitted", "no")).split(";")[0].strip().lower()
    bulk = str(message.get("Precedence", "")).strip().lower() in ("bulk", "list", "junk")
    mailbox = re.sub(r"[-_.]", "", sender.split("@")[0])
    robot = mailbox.startswith(("noreply", "donotreply", "mailerdaemon", "postmaster", "bounce"))
    return auto != "no" or bulk or robot or "List-Id" in message or "List-Unsubscribe" in message


def parse_email(raw: bytes) -> Ticket | None:
    message = email.message_from_bytes(raw, policy=email.policy.default)
    # Replies only ever go to From. Reply-To is ignored, so it can't redirect one.
    senders = [a for _, a in getaddresses([str(message.get("From", ""))]) if "@" in a]
    if len(senders) != 1:
        return None
    sender = senders[0].lower()
    message_id = one_line(message.get("Message-ID", ""))
    if not message_id:
        message_id = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    linked = f"{message.get('References', '')} {message.get('In-Reply-To', '')}"
    return Ticket(message_id, sender, one_line(message.get("Subject", "")), _plain_text(message),
                  _is_automated(message, sender), tuple(re.findall(r"<[^<>\s]+>", linked)))


class ImapInbox:
    """Any mailbox with IMAP. Mail is read without marking it as read."""

    def __init__(self, options: dict[str, Any], base: Path):
        self.host = options["host"]
        self.address = options["address"].lower()
        self.user = env(options.get("username", options["address"]))
        self.password = env(options["password"])
        self.folder = options.get("folder", "INBOX")
        self.drafts = options.get("drafts_folder", "Drafts")
        self.days = int(options.get("lookback_days", 2))
        self.smtp = options.get("smtp")
        self.imap: Any = None

    def _connect(self) -> Any:
        if self.imap is None:
            try:
                self.imap = imaplib.IMAP4_SSL(self.host, timeout=30)
                self.imap.login(self.user, self.password)
            except (OSError, imaplib.IMAP4.error) as error:
                self.imap = None
                raise ServiceDown(f"{self.host}: {type(error).__name__}") from None
        return self.imap

    def _ask(self, method: str, *args: Any) -> list[Any]:
        try:
            status, data = getattr(self._connect(), method)(*args)
        except (OSError, imaplib.IMAP4.error) as error:
            raise ServiceDown(f"{self.host}: {type(error).__name__}") from None
        if status != "OK":
            raise ServiceDown(f"{self.host}: {method} was refused")
        return data

    def fetch(self) -> list[Ticket]:
        self._ask("select", f'"{self.folder}"', True)  # True: read-only
        since = (datetime.now(timezone.utc) - timedelta(days=self.days)).strftime("%d-%b-%Y")
        found = self._ask("uid", "SEARCH", None, "SINCE", since)
        tickets = []
        for uid in (found[0] or b"").split():
            data = self._ask("uid", "FETCH", uid, "(BODY.PEEK[])")
            raw = next((item[1] for item in data if isinstance(item, tuple)), None)
            ticket = parse_email(raw) if raw else None
            if ticket and ticket.sender != self.address:
                tickets.append(ticket)
        return tickets

    def _message(self, to: str, subject: str, body: str, ticket: Ticket | None) -> EmailMessage:
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = self.address, to, one_line(subject)
        message["Message-ID"] = make_msgid(domain=self.address.split("@")[-1])
        if ticket:
            message["Auto-Submitted"] = "auto-replied"  # stops two robots replying forever
            if ticket.id.startswith("<"):
                message["In-Reply-To"] = ticket.id
                message["References"] = " ".join([*ticket.references, ticket.id])
        message.set_content(body)
        return message

    def _save_draft(self, message: EmailMessage) -> None:
        self._ask("append", f'"{self.drafts}"', r"(\Draft)",
                  imaplib.Time2Internaldate(time.time()), message.as_bytes())

    def draft(self, ticket: Ticket, body: str) -> None:
        message = self._message(ticket.sender, reply_subject(ticket.subject), body, ticket)
        del message["Auto-Submitted"]  # a person sends this one
        self._save_draft(message)

    def send(self, ticket: Ticket, body: str) -> None:
        if not self.smtp:
            raise ConfigError("automatic replies need inbox.smtp")
        message = self._message(ticket.sender, reply_subject(ticket.subject), body, ticket)
        with smtplib.SMTP_SSL(self.smtp["host"], int(self.smtp.get("port", 465)), timeout=30) as s:
            s.login(self.user, self.password)
            s.send_message(message)

    def handoff(self, ticket: Ticket, to: str, note: str) -> None:
        self._save_draft(self._message(to, f"Needs you: {ticket.subject}", note, None))


def build(options: dict[str, Any], base: Path) -> Inbox:
    kind = options.get("type")
    try:
        if kind == "folder":
            return FolderInbox(options, base)
        if kind == "imap":
            return ImapInbox(options, base)
        if kind == "python":
            module, _, name = options["class"].partition(":")
            return getattr(importlib.import_module(module), name)(options, base)
    except KeyError as error:
        raise ConfigError(f"inbox: missing setting {error}") from None
    except (ImportError, AttributeError) as error:
        raise ConfigError(f"inbox: can't load it: {error}") from None
    raise ConfigError("inbox type must be folder, imap or python")
