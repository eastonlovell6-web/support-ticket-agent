"""One run: read new tickets, decide each one, save the result."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import date

from .classify import Classifier
from .config import Config
from .decide import decide, handoff
from .inboxes import Inbox
from .models import Decision, LookupFailed, Ticket
from .state import State
from .tools import Tool


def run(
    config: Config,
    inbox: Inbox,
    classifier: Classifier,
    tools: dict[str, Tool],
    state: State,
    today: date | None = None,
    dry_run: bool = False,
    log: Callable[[str], None] = print,
) -> Counter[str]:
    """Raises ServiceDown if something is unavailable. Tickets not reached yet
    stay unrecorded, so the next run picks them up."""
    today = today or date.today()
    totals: Counter[str] = Counter()
    for ticket in inbox.fetch():
        status = state.status(ticket.id)
        if status not in (None, "sending"):
            continue
        if status == "sending":
            decision = handoff(
                ticket, "a reply may already have been sent, check before answering", config)
        else:
            decision = _decide(ticket, config, classifier, tools, state, today)
        if not dry_run:
            decision = _carry_out(ticket, decision, config, inbox, state)
        totals[decision.action] += 1
        log(f"{decision.action:8} {ticket.id}  {decision.reason}")
    return totals


def _decide(ticket: Ticket, config: Config, classifier: Classifier, tools: dict[str, Tool],
            state: State, today: date) -> Decision:
    if ticket.automated:
        return Decision("skip", "automated email")
    try:
        classification = classifier.classify(ticket)
    except LookupFailed as error:
        return handoff(ticket, str(error), config)
    return decide(
        ticket, classification, config, tools, today,
        follow_up=any(state.status(r) for r in ticket.references),
        may_auto_send=lambda: state.sent_today(ticket.sender) < config.max_auto_replies_per_day,
    )


def _carry_out(ticket: Ticket, decision: Decision, config: Config, inbox: Inbox,
               state: State) -> Decision:
    status = decision.action
    if decision.action == "send":
        # Recorded first: after a crash here a person checks, and nobody gets two replies.
        state.record(ticket.id, ticket.sender, "sending")
        try:
            inbox.send(ticket, decision.reply or "")
        except Exception as error:
            reason = f"sending failed ({type(error).__name__}), check before answering"
            decision = handoff(ticket, reason, config, decision.results)
            status = "send-unconfirmed"
    if decision.action == "draft":
        inbox.draft(ticket, decision.reply or "")
    elif decision.action == "handoff":
        inbox.handoff(ticket, config.handoff_to, decision.note or "")
    state.record(ticket.id, ticket.sender, status)
    return decision
