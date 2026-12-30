# support-ticket-agent

[![tests](https://github.com/eastonlovell6-web/support-ticket-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/eastonlovell6-web/support-ticket-agent/actions/workflows/tests.yml)

An agent that answers support email for any kind of business. You describe your ticket types and
connect your tools in one settings file. Claude reads each email and says what is being asked.
Your rules decide what happens next.

```mermaid
flowchart LR
  E[Email] --> M[Claude<br/>what are they asking?]
  M --> R1[Request 1] & R2[Request 2]
  R1 & R2 --> C[Your rules<br/>look it up, pick a reply]
  C -->|every part answered| D[Draft or send]
  C -->|anything unclear| P[Note to a person]
```

An email that asks two things is split into two requests, and each is handled by its own rules.
If one part needs a person, they get a note with the other part already answered.

## Try it

You need Python 3.10 or newer. This example uses saved answers, so it needs no API key.

```bash
git clone https://github.com/eastonlovell6-web/support-ticket-agent
cd support-ticket-agent
python3 -m venv .venv && source .venv/bin/activate
pip install -e .

ticket-agent run examples/shop/agent.yaml --replay examples/shop/answers.json --today 2026-06-15
```

```text
send     01-shipped  every part may be sent automatically
send     02-two-questions  every part may be sent automatically
draft    03-return  ready for a person to check
handoff  04-old-return  no reply rule fits
handoff  05-someone-elses-order  the order belongs to a different email address
handoff  06-damaged-and-hours  damaged_item always goes to a person
skip     07-thanks  nothing to answer
1 draft, 3 handoff, 2 send, 1 skip
```

The replies and notes are in `examples/shop/output/`. Nothing is really sent.

To have Claude read the emails, set `ANTHROPIC_API_KEY`, drop the `--replay` part, and add
`--dry-run` to see decisions without saving anything.

## Describe your tickets

```yaml
ticket_types:
  order_status:
    description: Where an order is, or when it will arrive.
    fields:                          # what to pick out of the email
      order_number:
        description: The order number, a letter A followed by digits.
        pattern: 'A\d{4}'
    lookups:                         # what to find out
      - name: order
        tool: orders
        with: {order_number: "{fields.order_number}"}
        owner: email                 # must match the sender
    replies:                         # the first one that fits is used
      - when: {order.status: shipped}
        auto_send: true
        body: |
          Your order is on its way. Track it here: {order.tracking_url}
```

A type with no `replies` always goes to a person, already sorted and summarized. If no reply fits,
that goes to a person too.

Conditions can be a plain value, or `not`, `in`, `at_least`, `at_most`, `exists`, `within_days`
and `older_than_days`. See [the shop example](examples/shop/agent.yaml) for a full file.

## Connect your tools

| What | Type | Use it for |
|---|---|---|
| Lookups | `csv` | A spreadsheet export |
| | `http` | Any JSON API. It can only read (GET) |
| | `python` | Your own function: a database, an SDK, anything else |
| Inbox | `folder` | Trying things out with files |
| | `imap` | A real mailbox. Drafts land in its Drafts folder |
| | `python` | Your own class, for a help desk such as Zendesk |

[`examples/mailbox-and-api.yaml`](examples/mailbox-and-api.yaml) is a template for a mailbox and an
API. Secrets are written as `${NAME}` and read from environment variables.

A lookup function takes the values from `with` and returns a dict, or `None` if nothing matches:

```python
# my_tools.py, used with: {type: python, function: "my_tools:find_booking"}
def find_booking(reference):
    return {"email": "ava@example.com", "date": "2026-07-01"}
```

An inbox class is created with `(options, base_folder)` and needs four methods: `fetch`, `draft`,
`send` and `handoff`. Copy `FolderInbox` in [`inboxes.py`](ticket_agent/inboxes.py) to start.

## Go live

1. Run `ticket-agent check agent.yaml`. It catches broken or unsafe settings.
2. Run with `--dry-run` on real email and read the decisions.
3. Use `mode: draft` (the default). A person sends every reply.
4. When the drafts are reliably right, set `mode: auto` and add `auto_send: true` to the safest
   replies. Everything else stays a draft.

Each run handles new email once and exits, so put it on a schedule such as cron. Don't let two runs
overlap. If a service is down, the run stops and the next one picks up the rest.

## What keeps it safe

- **The model only sorts.** It can't look things up, write replies or send anything.
- **Email is treated as text, not orders.** Tricking the model can at worst sort an email wrongly.
  The rules still check everything after that.
- **People only see their own records.** Every lookup must be tied to the sender's address, or be
  marked `public`. The settings check refuses a file that does neither.
- **Values must really be in the email.** An order number the model made up is rejected.
- **Replies go only to the From address.** Reply-To is ignored.
- **No double replies or loops.** Handled email is remembered, automated mail is skipped, and
  automatic replies are limited per person per day.

## Limits

- It has automated tests against local stand-ins for Claude, web APIs and mail servers. It has not
  been proven on a busy live inbox, so start with drafts.
- It reads text only. Attachments and images are ignored, and the note doesn't mention them.
- It looks things up but never changes anything, so it can't issue a refund or cancel a plan.
- It trusts your mail provider to reject forged senders. A forged email can't redirect a reply, but
  it can cause one to be sent to the real owner of that address.
- Email text is sent to the Claude API. Check that this fits your privacy rules.
- The default model is Claude Opus 5.6, which needs 30-day data retention. Change it with `model`.

## Tests

```bash
pip install -e ".[dev]"
ruff check . && pytest
```

MIT license.
