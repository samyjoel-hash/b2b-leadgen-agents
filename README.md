# B2B Lead Generation Agents

A team of autonomous **Claude** agents that run B2B prospecting end to end:

- they find companies that show an urgent, evidenced need;
- they identify a reachable decision-maker;
- they write and send personalised messages;
- they follow up;
- they keep everything in a CRM.

The operator steers the whole system from **Telegram**, and it runs 24/7 on a small VPS.

> Status: portfolio project. The code is complete and tested with a scripted model (no network,
> no API key needed for the tests). It ships with no data: no leads, no contacts, no credentials.

## Architecture

```mermaid
flowchart TB
  OP([Operator]) <-- Telegram --> ORC
  subgraph Agents
    ORC[Orchestrator<br/>Opus 5.5<br/>campaigns, supervision, reports]
    RES[Research agent<br/>Opus 5.5 + web search<br/>finds and qualifies companies]
    DM[Decision-maker agent<br/>Opus 5.5 + web search<br/>role ladder, 5 levels max]
    WR[Writer<br/>Opus 5.5<br/>quality gate against AI slop]
    FU[Follow-up scheduler<br/>+2 days, +2 days, then release]
    RD[Reader<br/>Haiku 5.5<br/>reads long pages cheaply]
  end
  ORC -- campaigns --> RES
  RES -- qualified lead --> DM
  DM -- decision-maker + contact --> WR
  FU -- next step due --> WR
  WR --> GATE{Compliance<br/>market rules, opt-out,<br/>caps, suppression}
  GATE -- email --> SMTP[SMTP]
  GATE -- LinkedIn / Instagram --> CARD[Ready-to-send card<br/>on Telegram]
  IMAP[IMAP replies] -- reply or STOP --> CRM
  RES & DM & WR & FU --> CRM[(CRM · SQLite)]
  RES & DM -.-> RD
```

### Lead lifecycle

```
discovered → qualified → decision_maker_found → contacted → followup_1 → followup_2 → abandoned (released)
     ↘ rejected            ↘ dropped (ladder exhausted)        ↘ replied → won / lost      ↘ unsubscribed (data purged)
```

## The agents

| Agent | What it does |
|---|---|
| **Orchestrator** | The master: the operator talks to it in plain language on Telegram ("launch 30 accounting firms in Lyon", "how is it going?"). It creates and adjusts campaigns, reads the pipeline, opens any lead, pauses or resumes the system, records outcomes, and sends a daily report. |
| **Research** | Searches the public web for companies that are visibly struggling, through company websites, careers pages and job boards, LinkedIn company pages and posts (through search results), Reddit and industry forums, review sites and local press. It keeps a company only with **at least two signals, each backed by a URL**. The signal catalogue per industry is in [`agents/research.py`](leadgen/agents/research.py), for example: the same job ad reposted for months, repetitive manual roles, reviews about delays, owners asking for help publicly, fast growth, a regulation deadline. |
| **Decision-makers** | Walks down a **role ladder** enforced in code (see below). It searches every public source: site, legal notice, registries, LinkedIn and Instagram profiles through search, press, signed review replies. It rejects generic inboxes, generates candidate addresses from the company's email pattern, and keeps only addresses that are published or verified by SMTP. When there is no email, it gives the person's public profile instead. |
| **Writer** | Writes short messages built on one specific fact from the research, one concrete benefit and one simple question. A deterministic **lint** rejects the usual AI-slop patterns (generic openers, hype words, several asks, links, exclamation marks, a missing name, a missing evidence) and asks for a rewrite, at most twice. |
| **Follow-up** | Deterministic timing, not a model's choice: a first follow-up 2 days after the first message, a second one 2 days later, then the lead is released after 3 more days. Each follow-up is written with the full history and stays in the same email thread. Any reply stops the sequence and notifies the operator. |
| **Reader** | Haiku 5.5 extracts the answer to one precise question from a long page, so the Opus agents only see compact facts. |

The role ladder used by the decision-maker agent:

1. owner, CEO, managing director or founder
2. C-level executives and partners
3. the head of the department the offer serves
4. managers in that department
5. other named staff who could introduce us

A person is accepted only if all of these hold:
- the identity is plausible: either 2 independent sources, or 1 official company page;
- they still hold the role;
- there is a usable contact.

If nobody qualifies at a level, the agent goes one level down. After level 5, the lead is dropped and the system moves on.

## Channels and compliance

All rules live in code, in [`compliance.py`](leadgen/compliance.py). They apply before anything is sent:

- **Email** is fully automatic, through your SMTP account. Each email has:
  - the sender's identity, an opt-out line in the recipient's language and a `List-Unsubscribe` header;
  - a daily cap and a sending window;
  - a check against the suppression list.

  A "STOP" reply suppresses the address and purges the person's data.
- **Markets** are enabled explicitly with `LEADGEN_COUNTRIES`, and each country has a rule.
  - **Opt-out countries** (FR, BE, ES, IT, NL, UK, US…): cold email to a professional address about their job is allowed.
  - **Opt-in countries** (DE, AT, CH, for example under German UWG §7): unsolicited advertising email needs prior consent. Cold email is therefore blocked there, and the system uses another channel. This is not legal advice: check your own case.
- **LinkedIn, Instagram, Facebook and X**:
  - these platforms offer no official API to start a conversation with a stranger, and automating a personal account breaks their terms and gets the account banned;
  - so the system does everything else: it finds the profile, writes the message and tracks the follow-ups;
  - it sends the operator a ready-to-send card on Telegram (*open the profile, paste, tap ✅ Sent*), and the follow-up clock starts then;
  - `SocialChannel` is an interface, so an adapter for an official messaging API can replace this step.
- **Privacy**: every fact keeps its source URL. When a lead is closed, its people and contacts are purged after `LEADGEN_RETENTION_DAYS` (default 90 days). An unsubscribe request purges them immediately.

## Claude API usage

The loop runs on the official `anthropic` Python SDK, on the Messages API ([`llm.py`](leadgen/llm.py)).

| Role | Model |
|---|---|
| Orchestrator, research, decision-makers, writer | `claude-opus-5-5` |
| Bulk page reading | `claude-haiku-5-5` |

Each role is configurable in `config.py`. The loop works like this:
- **Tools**:
  - client tools are plain Python functions: fetch, crawl, read, email verification and candidates;
  - web search uses Anthropic's server-side `web_search_20260209`;
  - the loop handles `tool_use`, `pause_turn`, `max_tokens` and `refusal`.
- **Requests**:
  - the system prompt is cached, and tools are sorted so the prompt stays stable;
  - effort is set per role;
  - agents return their results as JSON that matches a schema (structured outputs), and the code stores them in the database.
- **Safety and cost**:
  - server-side refusal fallbacks (`fallbacks: "default"`) are on for the Opus agents;
  - token usage is recorded per day and per model, and visible in the CRM and the daily report.
- **Why this design**: the agent loop runs in this process on your own server, so you keep full control over tools, state and scheduling, without a separate agent framework.

## CRM

A single-page app served by the same process, with:
- a pipeline board, a lead list and a "to send" queue for social messages;
- a campaigns view and an activity log;
- a lead drawer with the evidence, people, contacts, every message and reply, the history, and the won / lost / release buttons.

It listens on `127.0.0.1` only. Open it through an SSH tunnel.

## Run it

```bash
python3 -m venv venv && . venv/bin/activate
pip install -e .                       # Python 3.10+
cp config/offer.template.md config/offer.md   # describe what you sell (kept out of git)
export ANTHROPIC_API_KEY=...           # or `ant auth login`
export LEADGEN_COUNTRIES=FR
python -m leadgen campaign "Logistics Lyon" "logistics" "Lyon" FR --count 20
python -m leadgen run                  # pipeline + CRM on http://127.0.0.1:8820 (+ Telegram if configured)
```

### Configuration

All settings are environment variables. Secrets never go in the repository.

| Variable | Purpose |
|---|---|
| `ANTHROPIC_API_KEY` | Claude API |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Bot from @BotFather. Only this chat is served |
| `LEADGEN_COUNTRIES` | Markets to contact, e.g. `FR,BE` |
| `LEADGEN_SENDER_NAME`, `LEADGEN_SENDER_EMAIL`, `LEADGEN_COMPANY_LEGAL` | Sender identity and legal footer |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` | Sending. Use a dedicated domain with SPF, DKIM and DMARC set up |
| `IMAP_HOST`, `IMAP_USER`, `IMAP_PASSWORD` | Reply detection |
| `LEADGEN_DAILY_EMAIL_CAP`, `LEADGEN_SEND_WINDOW`, `LEADGEN_SEND_WEEKENDS` | Sending limits |
| `LEADGEN_OFFER` | Path to your offer description |
| `LEADGEN_RETENTION_DAYS` | Purge delay for closed leads |
| `LEADGEN_CRM_TOKEN`, `LEADGEN_CRM_HOST`, `LEADGEN_CRM_PORT` | CRM access |

## Deploy on a VPS (24/7)

Use Hetzner or OVH: outbound port 25 is available after a request, which SMTP verification needs. Oracle Cloud blocks it by default.

```bash
git clone <this repo> && cd b2b-leadgen-agents
sudo bash deploy/install.sh      # venv, systemd service, /etc/leadgen.env (mode 640)
sudo nano /etc/leadgen.env       # API key, Telegram, SMTP/IMAP, markets
sudo nano /etc/leadgen-offer.md  # your offer
sudo systemctl start leadgen && journalctl -u leadgen -f
```

- systemd restarts the service on failure.
- All state is in SQLite under `/var/lib/leadgen`. A lead is locked only while a worker processes it, and the lock expires, so a restart never loses work.

## Project layout

```
leadgen/
  llm.py             Claude agent loop (tools, web search, structured output, caching, fallbacks)
  tools.py           fetch / crawl / read (Haiku) / email verification tools
  agents/            orchestrator, research, decision_makers, writer, outreach (+ follow-up timing)
  pipeline.py        stage workers, leases, retries, reply handling, retention
  compliance.py      market rules, opt-out, caps, sending window
  channels/          email (SMTP + IMAP), social (assisted send)
  telegram.py        operator bot (long polling, owner-only)
  crm/               JSON API + single-page UI
  scraping/          polite fetcher, HTML extraction, MX / SMTP checks, email patterns
deploy/              systemd unit + installer
tests/               scripted-model tests (fictional data only)
```

## Tests

```bash
python -m unittest discover -s tests
```

The tests cover these areas, with fictional companies and people only:
- **The agent loop**: tool round-trips, pause turns, refusals, the request shape.
- **The rules**: compliance, the ladder rules, the writer's lint.
- **The full pipeline**: discover, qualify, decision-maker, first touch, follow-ups 1 and 2, then abandon.
- **Reply handling**: a reply stops the sequence, a "STOP" unsubscribes and purges, and in Germany the system switches to the social channel.
- **The interfaces**: email parsing, Telegram access control and the CRM API.
