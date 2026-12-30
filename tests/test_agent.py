"""Decision rules, settings checks and full runs. No network and no API key."""

import json
from datetime import date
from pathlib import Path

import pytest
import yaml

from ticket_agent import cli, tools
from ticket_agent.config import load
from ticket_agent.decide import decide
from ticket_agent.models import (
    Classification,
    ConfigError,
    LookupFailed,
    Request,
    ServiceDown,
    Ticket,
)
from ticket_agent.rules import matches
from ticket_agent.runner import run
from ticket_agent.state import State

ROOT = Path(__file__).parent.parent
SHOP = ROOT / "examples/shop/agent.yaml"
TODAY = date(2026, 6, 15)


@pytest.fixture
def shop():
    config = load(SHOP)
    return config, {n: tools.build(n, o, config.base) for n, o in config.tools.items()}


def ticket(body="Where is A1001?", sender="ava@mail.example", **kw):
    return Ticket(kw.pop("id", "t1"), sender, kw.pop("subject", "Order"), body, **kw)


def asks(*requests):
    return Classification(True, tuple(Request(t, "summary", f) for t, f in requests))


STATUS = asks(("order_status", {"order_number": "A1001"}))


def settings(tmp_path, **changes):
    data = yaml.safe_load(SHOP.read_text())
    data["inbox"]["path"] = str(ROOT / "examples/shop/inbox")
    data["tools"]["orders"]["path"] = str(ROOT / "examples/shop/orders.csv")
    data.update(changes)
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


# --- decisions ---

def test_answers_and_sends(shop):
    d = decide(ticket(), STATUS, *shop, TODAY)
    assert d.action == "send"
    assert "https://track.example/A1001" in d.reply


def test_other_peoples_records_are_never_shared(shop):
    d = decide(ticket(sender="eve@mail.example"), STATUS, *shop, TODAY)
    assert d.action == "handoff" and d.reply is None
    assert "track.example" not in d.note


@pytest.mark.parametrize("body,value", [
    ("Where is my order?", "A1001"),  # the model made it up
    ("Where is A1001x?", "A1001x"),  # wrong shape
    ("Where is it?", ""),
])
def test_bad_fields_go_to_a_person(shop, body, value):
    d = decide(ticket(body), asks(("order_status", {"order_number": value})), *shop, TODAY)
    assert d.action == "handoff"


def test_each_request_is_handled_on_its_own(shop):
    d = decide(ticket("Broken mug. When are you open?"),
               asks(("damaged_item", {}), ("opening_hours", {})), *shop, TODAY)
    assert d.action == "handoff"
    assert "9 am to 5 pm" in d.note and "damaged_item" in d.note


def test_two_answers_make_one_reply(shop):
    both = asks(("order_status", {"order_number": "A1001"}), ("opening_hours", {}))
    d = decide(ticket(), both, *shop, TODAY)
    assert d.action == "send"
    assert "A1001" in d.reply and "9 am" in d.reply and d.reply.count("Hi,") == 1


def test_one_part_without_auto_send_makes_it_a_draft(shop):
    both = asks(("refund", {"order_number": "A1003"}), ("opening_hours", {}))
    d = decide(ticket("return A1003", "cara@mail.example"), both, *shop, TODAY)
    assert d.action == "draft"


def test_unknown_type_unclear_and_nothing_to_do(shop):
    assert decide(ticket(), asks(("other", {})), *shop, TODAY).action == "handoff"
    assert decide(ticket(), Classification(True), *shop, TODAY).action == "handoff"
    assert decide(ticket(), Classification(False), *shop, TODAY).action == "skip"


def test_follow_up_and_daily_limit(shop):
    assert decide(ticket(), STATUS, *shop, TODAY, follow_up=True).action == "handoff"
    assert decide(ticket(), STATUS, *shop, TODAY, may_auto_send=lambda: False).action == "draft"


def test_refund_window(shop):
    ask = asks(("refund", {"order_number": "A1003"}))
    t = ticket("return A1003", "cara@mail.example")
    assert decide(t, ask, *shop, date(2026, 7, 5)).action == "draft"
    assert decide(t, ask, *shop, date(2026, 7, 6)).action == "handoff"


def test_record_values_are_not_expanded_again(shop):
    config, _ = shop
    record = {"order_number": "{sender.email}", "email": "ava@mail.example",
              "status": "shipped", "tracking_url": "x"}
    d = decide(ticket(), STATUS, config, {"orders": lambda values: record}, TODAY)
    assert "{sender.email}" in d.reply


def test_missing_template_value_goes_to_a_person(shop):
    config, _ = shop
    record = {"email": "ava@mail.example", "status": "shipped", "order_number": "A1001"}
    d = decide(ticket(), STATUS, config, {"orders": lambda values: record}, TODAY)
    assert d.action == "handoff"


@pytest.mark.parametrize("condition,value,expected", [
    ("Paid", "paid", True), ({"not": "paid"}, "open", True), ({"in": ["a", "b"]}, "c", False),
    ({"at_least": 5}, "5", True), ({"at_most": 5}, "6", False), ({"at_least": 5}, "soon", False),
    ({"within_days": 7}, "2026-06-10", True), ({"within_days": 7}, "2026-06-20", False),
    ({"older_than_days": 7}, "2026-06-01T09:00:00", True), ({"within_days": 7}, "June", False),
    ({"exists": False}, "", True), ({"exists": True}, "", False), ({"not": "paid"}, "", False),
])
def test_conditions(condition, value, expected):
    assert matches({"r.v": condition}, {"r": {"v": value}}, TODAY) is expected


# --- settings ---

def test_example_settings_are_valid():
    for path in (SHOP, ROOT / "examples/mailbox-and-api.yaml"):
        assert load(path).types


def change(edit):
    data = yaml.safe_load(SHOP.read_text())["ticket_types"]
    edit(data)
    return data


@pytest.mark.parametrize("edit,message", [
    (lambda t: t["order_status"]["lookups"][0].pop("owner"), "who the record belongs to"),
    (lambda t: t["order_status"]["replies"][0].update(body="{fields.order_number}"), "repeat text"),
    (lambda t: t["order_status"]["replies"][0].update(body="{oder.status}"), "nothing called"),
    (lambda t: t["order_status"]["replies"][0].update(auto_send="false"), "true or false"),
    (lambda t: t["order_status"]["replies"][0].update(when={"order.x": {"above": 1}}), "condition"),
    (lambda t: t["order_status"].update(reply="x"), "unknown setting"),
])
def test_unsafe_or_broken_settings_are_refused(tmp_path, edit, message):
    with pytest.raises(ConfigError, match=message):
        load(settings(tmp_path, ticket_types=change(edit)))


def test_a_record_found_through_a_public_one_still_needs_an_owner(tmp_path):
    def edit(types):
        first = types["order_status"]["lookups"][0]
        first.pop("owner")
        first["public"] = True
        types["order_status"]["lookups"].append(
            {"name": "more", "tool": "orders", "with": {"email": "{order.email}"}})
    with pytest.raises(ConfigError, match="lookup more"):
        load(settings(tmp_path, ticket_types=change(edit)))


# --- whole runs ---

class FakeInbox:
    def __init__(self, *tickets, fail=False):
        self.tickets, self.fail, self.log = list(tickets), fail, []

    def fetch(self):
        return self.tickets

    def draft(self, t, body):
        self.log.append(("draft", t.id))

    def send(self, t, body):
        if self.fail:
            raise TimeoutError
        self.log.append(("send", t.id))

    def handoff(self, t, to, note):
        self.log.append(("handoff", t.id))


class Always:
    def __init__(self, answer):
        self.answer = answer

    def classify(self, t):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def go(shop, inbox, answer=STATUS, state=None, **kw):
    state = state or State(":memory:")
    config, connected = shop
    run(config, inbox, Always(answer), connected, state, TODAY, log=lambda line: None, **kw)
    return state


def test_nothing_is_answered_twice(shop):
    inbox = FakeInbox(ticket())
    state = go(shop, inbox)
    go(shop, inbox, state=state)
    assert inbox.log == [("send", "t1")]


def test_daily_limit_per_sender(shop):
    inbox = FakeInbox(*(ticket(id=f"t{i}") for i in range(3)))
    go(shop, inbox)
    assert [kind for kind, _ in inbox.log] == ["send", "send", "draft"]


def test_reply_to_a_handled_ticket_goes_to_a_person(shop):
    inbox = FakeInbox(ticket(id="<a>"), ticket(id="<b>", references=("<a>",)))
    go(shop, inbox)
    assert inbox.log == [("send", "<a>"), ("handoff", "<b>")]


def test_failed_or_interrupted_send_is_never_retried(shop):
    inbox = FakeInbox(ticket(), fail=True)
    state = go(shop, inbox)
    state.record("t2", "ava@mail.example", "sending")  # as left by a crash
    inbox.tickets.append(ticket(id="t2"))
    inbox.fail = False
    go(shop, inbox, state=state)
    assert inbox.log == [("handoff", "t1"), ("handoff", "t2")]


def test_automated_mail_is_skipped_without_the_model(shop):
    inbox = FakeInbox(ticket(automated=True))
    go(shop, inbox, answer=AssertionError("should not be called"))
    assert inbox.log == []


def test_outage_stops_the_run_and_loses_nothing(shop):
    inbox, state = FakeInbox(ticket()), State(":memory:")
    with pytest.raises(ServiceDown):
        go(shop, inbox, answer=ServiceDown("down"), state=state)
    assert inbox.log == [] and state.status("t1") is None
    go(shop, inbox, state=state)
    assert inbox.log == [("send", "t1")]


def test_unsortable_email_goes_to_a_person(shop):
    inbox = FakeInbox(ticket())
    go(shop, inbox, answer=LookupFailed("no"))
    assert inbox.log == [("handoff", "t1")]


def test_dry_run_changes_nothing(shop):
    inbox = FakeInbox(ticket())
    state = go(shop, inbox, dry_run=True)
    assert inbox.log == [] and state.status("t1") is None


def test_shop_example_end_to_end(tmp_path, capsys):
    path = settings(tmp_path)
    args = ["run", str(path), "--replay", str(ROOT / "examples/shop/answers.json"),
            "--today", "2026-06-15"]
    assert cli.main(args) == 0
    assert "1 draft, 3 handoff, 2 send, 1 skip" in capsys.readouterr().out
    out = tmp_path / "output"
    assert {p.name[:2] for p in (out / "sent").iterdir()} == {"01", "02"}
    assert {p.name[:2] for p in (out / "handoffs").iterdir()} == {"04", "05", "06"}
    assert "track.example" not in (out / "handoffs/05-someone-elses-order.txt").read_text()
    assert cli.main(args) == 0
    assert "No new tickets" in capsys.readouterr().out


def test_saved_answers_match_the_sample_inbox():
    answers = json.loads((ROOT / "examples/shop/answers.json").read_text())
    assert set(answers) == {p.stem for p in (ROOT / "examples/shop/inbox").glob("*.json")}
