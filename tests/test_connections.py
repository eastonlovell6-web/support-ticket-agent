"""The parts that touch the outside world, against local stand-ins."""

import json
import threading
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import anthropic
import pytest

from ticket_agent import inboxes, tools
from ticket_agent.classify import ClaudeClassifier
from ticket_agent.config import load
from ticket_agent.models import ConfigError, LookupFailed, ServiceDown, Ticket

ROOT = Path(__file__).parent.parent
MESSAGES = "/v1/messages"
TICKET = Ticket("t1", "ava@mail.example", "Order", "Where is A1001?")


@pytest.fixture
def server():
    """A local web server: `answers` maps a path to (status, body, headers)."""

    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            length = int(self.headers.get("Content-Length", 0))
            sent = self.rfile.read(length)
            httpd.seen.append((self.command, self.path, dict(self.headers), sent))
            status, body, headers = httpd.answers.get(
                self.path.replace("?beta=true", ""), (404, {}, {}))
            self.send_response(status)
            for key, value in {"Content-Type": "application/json", **headers}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        do_GET = do_POST = respond

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    httpd.seen, httpd.answers = [], {}
    httpd.url = f"http://127.0.0.1:{httpd.server_port}"
    threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


# --- HTTP lookups ---

def http(server, path, **options):
    return tools.build("api", {"type": "http", "url": server.url + path, **options}, ROOT)


def test_http_lookup(server, monkeypatch):
    monkeypatch.setenv("API_KEY", "secret")
    server.answers["/c?email=a%2Bb%40x.example"] = (200, {"data": [{"id": 7}]}, {})
    tool = http(server, "/c?email={email}", result="data", headers={"X-Key": "${API_KEY}"})
    assert tool({"email": "a+b@x.example"}) == {"id": 7}
    method, _, headers, _ = server.seen[0]
    assert method == "GET" and headers["X-Key"] == "secret"
    assert tool({"email": "nobody"}) is None


def test_http_errors(server):
    server.answers.update({
        "/500": (500, {}, {}), "/401": (401, {}, {}), "/400": (400, {}, {}),
        "/text": (200, b"<html>", {}), "/many": (200, [{"a": 1}, {"a": 2}], {}),
        "/away": (302, {}, {"Location": server.url + "/text"}),
    })
    tool = http(server, "/{id}")
    for value in ("500", "401"):
        with pytest.raises(ServiceDown):
            tool({"id": value})
    for value in ("400", "text", "many", "away"):
        with pytest.raises(LookupFailed):
            tool({"id": value})
    assert server.seen[-1][1] == "/away"  # the redirect was not followed


@pytest.mark.parametrize("value", ["../admin", "1/refund", "..", "a\\b"])
def test_http_values_cannot_change_the_address(server, value):
    with pytest.raises(LookupFailed):
        http(server, "/orders/{id}")({"id": value})
    assert server.seen == []


def test_http_needs_https_and_its_secrets():
    for options in ({"url": "http://api.example/x"},
                    {"url": "https://api.example/x", "headers": {"K": "${NOT_SET_ANYWHERE}"}}):
        with pytest.raises(ConfigError):
            tools.build("api", {"type": "http", **options}, ROOT)


def test_python_tool():
    tool = tools.build("f", {"type": "python", "function": "json:loads"}, ROOT)
    assert tool({"s": '{"a": 1}'}) == {"a": 1}
    with pytest.raises(ConfigError):
        tools.build("f", {"type": "python", "function": "json:nope"}, ROOT)


# --- the model call, using the real SDK against the local server ---

def classifier(server):
    client = anthropic.Anthropic(api_key="test", base_url=server.url, max_retries=0)
    return ClaudeClassifier(load(ROOT / "examples/shop/agent.yaml"), client)


def reply(text, stop_reason="end_turn"):
    return (200, {"id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
                  "content": [{"type": "text", "text": text}], "stop_reason": stop_reason,
                  "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}, {})


def test_classifier_request_and_answer(server):
    server.answers[MESSAGES] = reply(json.dumps({
        "needs_reply": True,
        "requests": [{"type": "order_status", "summary": "Where is it",
                      "fields": [{"name": "order_number", "value": "A1001"}]}]}))
    result = classifier(server).classify(TICKET)
    assert result.requests[0].fields == {"order_number": "A1001"}
    sent = json.loads(server.seen[0][3])
    assert json.loads(sent["messages"][0]["content"])["body"] == TICKET.body
    assert sent["fallbacks"] == "default"
    assert "A1001" not in sent["system"] and "tools" not in sent
    kinds = sent["output_config"]["format"]["schema"]["properties"]["requests"]["items"]
    assert "other" in kinds["properties"]["type"]["enum"]


@pytest.mark.parametrize("answer,error", [
    (reply("", "refusal"), LookupFailed), (reply('{"needs', "max_tokens"), LookupFailed),
    (reply("{}", "schema_enforcement_failed"), LookupFailed), (reply("not json"), LookupFailed),
    ((400, {}, {}), LookupFailed), ((401, {}, {}), ServiceDown), ((429, {}, {}), ServiceDown),
    ((529, {}, {}), ServiceDown),
])
def test_classifier_failures(server, answer, error):
    server.answers[MESSAGES] = answer
    with pytest.raises(error):
        classifier(server).classify(TICKET)
    assert len(server.seen) == 1


def test_missing_api_key_is_explained(monkeypatch, tmp_path):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path))
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        ClaudeClassifier(load(ROOT / "examples/shop/agent.yaml")).classify(TICKET)


# --- mail ---

def mail(body="Hello", html=None, **headers):
    message = EmailMessage()
    defaults = {"From": "Ava <Ava@Mail.example>", "Subject": "Hi", "Message-ID": "<1@mail.example>"}
    for key, value in {**defaults, **headers}.items():
        message[key.replace("_", "-")] = value
    message.set_content(body) if html is None else message.set_content(html, subtype="html")
    return message.as_bytes()


def test_parse_email():
    t = inboxes.parse_email(mail(Reply_To="evil@x.example", References="<a@x> <b@x>"))
    assert (t.id, t.sender, t.body) == ("<1@mail.example>", "ava@mail.example", "Hello")
    assert t.references == ("<a@x>", "<b@x>") and not t.automated


def test_html_only_email():
    t = inboxes.parse_email(mail(html="<style>p{}</style><p>Order&nbsp;A1001</p><p>Thanks</p>"))
    assert "A1001" in t.body and "p{}" not in t.body and "<" not in t.body


@pytest.mark.parametrize("headers", [
    {"Auto_Submitted": "auto-replied"}, {"Precedence": "bulk"}, {"List_Id": "<news.x>"},
    {"From": "no-reply@x.example"}, {"From": "MAILER-DAEMON@x.example"},
])
def test_automated_mail(headers):
    assert inboxes.parse_email(mail(**headers)).automated


def test_sender_must_be_a_single_address():
    assert inboxes.parse_email(mail(From="a@x.example, b@x.example")) is None
    fake = '"victim@x.example" <eve@mail.example>'
    assert inboxes.parse_email(mail(From=fake)).sender == "eve@mail.example"


class FakeImap:
    def __init__(self, *messages):
        self.messages, self.calls, self.saved = messages, [], []

    def select(self, folder, readonly):
        assert readonly
        return "OK", []

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == "SEARCH":
            return "OK", [b" ".join(str(i).encode() for i in range(len(self.messages)))]
        return "OK", [(b"header", self.messages[int(args[0])]), b")"]

    def append(self, folder, flags, when, raw):
        self.saved.append((folder, flags, raw))
        return "OK", []


@pytest.fixture
def mailbox(monkeypatch):
    monkeypatch.setenv("MAIL_PASSWORD", "secret")
    options = {"type": "imap", "host": "imap.example", "address": "support@shop.example",
               "password": "${MAIL_PASSWORD}", "smtp": {"host": "smtp.example"}}
    return inboxes.build(options, ROOT)


def test_imap_reads_without_marking_and_ignores_itself(mailbox):
    mailbox.imap = FakeImap(mail(), mail(From="support@shop.example"))
    assert [t.sender for t in mailbox.fetch()] == ["ava@mail.example"]
    assert mailbox.imap.calls[-1][-1] == "(BODY.PEEK[])"


def test_imap_draft_and_handoff(mailbox):
    mailbox.imap = FakeImap()
    t = inboxes.parse_email(mail(Subject="Where?"))
    mailbox.draft(t, "Answer")
    mailbox.handoff(t, "team@shop.example", "Note")
    (folder, flags, draft), (_, _, note) = mailbox.imap.saved
    assert folder == '"Drafts"' and "Draft" in flags
    assert b"To: ava@mail.example" in draft and b"In-Reply-To: <1@mail.example>" in draft
    assert b"Subject: Re: Where?" in draft
    assert b"To: team@shop.example" in note and b"ava@mail.example" not in note


def test_smtp_send(mailbox, monkeypatch):
    sent = []

    class FakeSmtp:
        def __init__(self, *args, **kwargs): ...
        def __enter__(self): return self
        def __exit__(self, *args): ...
        def login(self, *args): ...
        def send_message(self, message): sent.append(message)

    monkeypatch.setattr(inboxes.smtplib, "SMTP_SSL", FakeSmtp)
    mailbox.send(inboxes.parse_email(mail()), "Answer")
    assert sent[0]["To"] == "ava@mail.example" and sent[0]["Auto-Submitted"] == "auto-replied"
