# Spec: securo-sms-parser

Bank alert SMS forwarded from a phone (Tasker) become transactions in Securo, the owner's finance app, without babysitting. Rules do the routine; an LLM parses what rules miss and proposes new rules; a human approves proposals and fixes failures. Every automated decision is traceable to the rule or LLM that made it and the Securo row it produced.

## Scope

In scope: ingest API, parsing pipeline, rule model, LLM fallback, suggestion approval, Securo write path, retries and dead letters, notifications, web frontend, Dockerfile, devcontainer.

Out of scope:

- Deployment wiring (namespace, chart source, ingress, sizing, SOPS secrets) lives in the homelab repo. This repo delivers the app image and devcontainer; the chart and secrets are wired externally.
- Replacing actual-budget-sms-proxy. The old proxy keeps running in parallel.

## Architecture

One Python service, two processes from the same image:

| Component | Role |
|---|---|
| web | FastAPI: ingest API + Jinja2/HTMX frontend |
| worker | RQ worker: parse jobs and Securo write jobs |
| Postgres | messages, rules, suggestions, parses, writes |
| Redis | RQ broker and result backend |

External systems:

| System | Interface |
|---|---|
| Tasker (phone) | POST to the ingest endpoint |
| Securo MCP server | JSON-RPC `tools/call` over HTTP, bearer JWT (~90-day expiry, manual rotation) |
| LLM providers | OpenAI-compatible chat APIs (see Configuration) |
| ntfy | apprise via `APPRISE_URLS`, topic `securo-sms` |

Flow:

1. Tasker posts `{api_key, sms_sender, sms}` to `/sms-transaction`.
2. The app validates the token, stores the message, and dedupes exact forwards.
3. A parse job runs the sender's ordered rules; first match wins.
4. Match: build the transaction, enqueue a write job, create the Securo row, record its id.
5. No match: an LLM parse job runs. Parsed: a pending suggestion, notify. Not parsed: unparsed, notify.
6. Write or LLM failures retry three times, then dead-letter and notify.

## Ingest API

`POST /sms-transaction` — the path is kept from the old proxy so Tasker profiles do not change.

- Body: JSON `{api_key, sms_sender, sms}`.
- Auth: `api_key` must equal `INGEST_API_TOKEN` (constant-time comparison). 401 otherwise.
- Response: 202 with `{message_id, status}`, where status is `accepted` or `duplicate`.
- This is the only unauthenticated route; the cluster reverse proxy fronts everything else (wiring in the homelab repo).

## Data model

| Table | Purpose | Key fields |
|---|---|---|
| messages | every forwarded SMS | id, sender, body, received_at, status |
| rules | ordered per sender | id, sender, position, regex, type, account_id, to_account_id, fx_fee_percent, account_currency |
| llm_parses | LLM output per message | id, message_id, provider, parsed (JSON), verdict, created_at |
| suggestions | LLM proposals awaiting approval | id, parse_id, proposed_regex, suggested_account_id, suggested_type, suggested_category, verdict, status, decided_at |
| writes | Securo delivery per message | id, message_id, securo_transaction_id, status, attempts, last_error |

Message status: `accepted`, `duplicate`, `parsed`, `suggestion`, `rejected`, `unparsed`, `skipped_declined`, `written`.

## Rule engine

- Rules are sender-scoped and ordered; first match wins. This mirrors the old config.json shape: named-group regex plus account/type mapping.
- Named groups drive the mapping: `currency`, `amount`, `day`/`month`/`year`, `payee_name`/`payee`, `notes`.
- Date: built from the day/month/year groups. A two-digit year resolves to the nearest year within a window around the receive date. This replaces the old proxy's `append_year_prefix` hack.
- `fx_fee_percent` (optional): added to the written amount; notes carry the original currency and amount (Securo's FX convention). The build session mirrors the old proxy's exact fee formula.
- `account_currency` (optional): informational metadata.
- `to_account_id` (optional): carried from the old config's `to_account`; the build session maps it to Securo transfer pairing via `propose_link_transfer` where applicable.
- Old-proxy-only fields (`append_year_prefix`, `cleared`, `auto_add_date`) are not carried over.

## LLM fallback

Trigger: no rule matched.

Inputs: the SMS body, the sender's existing rules, and Securo's category list (fetched via MCP).

Provider chain, first configured wins: OpenRouter, then OpenAI-compatible, then the Securo endpoint.

Decisions:

- Verdict: same transaction shape as an existing rule with new wording = `format_variation`; a shape no existing rule covers = `new`.
- Category: classify against Securo's existing categories. If nothing fits, leave the category empty and propose a new category name.
- Refund notices: write a negative amount. Declined-transaction notices: skipped — labeled, no write, no rule, no notification.
- An LLM-parsed SMS is never written directly. It becomes a pending suggestion. Nothing lands in Securo until the owner approves the regex and picks the account.

## Suggestions and approval

- The suggestion inbox shows the proposed regex with its groups highlighted against the message, a test run against the last 30 days of messages from that sender, and the suggested account and category.
- Approval checks: the regex compiles and passes the complexity cap (same validation as manual rule edits), and the owner picks a Securo account from the live list fetched via MCP.
- On approval: the rule goes live, and the originating message re-runs through the rule engine and writes to Securo.
- On rejection: the decision is recorded; the message stays stored with status `rejected`.

## Securo write path

- MCP JSON-RPC `tools/call` with bearer token (`SECURO_MCP_URL`, `SECURO_MCP_TOKEN`).
- Accounts and categories are fetched from Securo via MCP and cached. Account ids are never stored as literals in code or docs.
- Create: `propose_create_transaction` with `{description, amount (signed), type, account_id, date (YYYY-MM-DD), apply: true, currency?}`.
- Payee: check `list_payees`; create with `propose_create_payee` if missing; link via `propose_update_transaction` after creation.
- Idempotency: one write row per message. Before retrying a write whose outcome is unknown (timeout), look for an existing transaction with the same account, date, and amount via `list_transactions` and adopt it instead of creating a duplicate.
- Transfer rules (`to_account_id` set): link the pair via `propose_link_transfer`.

## Retries and dead letters

- Parse-job failures (LLM call) and write-job failures: retry three times, then dead-letter and notify.
- Dead letters surface on the Needs-you page; the owner retries or discards them there.
- MCP auth failure (401): the write dead-letters immediately — retries cannot fix an expired JWT — and fires the token-expired event.

## Notifications

apprise via `APPRISE_URLS` to the ntfy topic `securo-sms`. The ntfy server lives in the cluster (wiring in the homelab repo) with a one-time topic access token.

| Event | Trigger | ntfy priority |
|---|---|---|
| Suggestion waiting | new pending suggestion | high |
| Dead letter | a job exhausted retries | high |
| Token expired | MCP auth failure | high |
| Unparsed SMS | the LLM could not parse | normal |
| Format variation | LLM verdict is `format_variation` | normal |

Payload: sender, event, short reason, deep link to the frontend. Never SMS bodies.

## Frontend

Visual direction: the Triage variant of the design prototype (branch `prototype/frontend-designs`): dark mail-client split pane, exception queue left, detail pane right, sticky approve bar. System font stacks, no web fonts. Jinja2 + HTMX, no build step.

| Page | Contents |
|---|---|
| Needs-you (home) | suggestion inbox, dead letters, failures, token expiry |
| SMS browser | every message with its parse result and Securo delivery status; filter by sender and status |
| SMS rules | rules per sender, ordered, editable; validation on save |
| Settings | config display, notification test, LLM provider status |

The frontend has no auth of its own for now; it sits behind the cluster reverse proxy.

## Configuration

Environment variables only; secrets arrive via the homelab repo's SOPS secrets.

| Variable | Purpose |
|---|---|
| DATABASE_URL | Postgres connection |
| REDIS_URL | Redis connection |
| INGEST_API_TOKEN | the single ingest API token |
| SECURO_MCP_URL, SECURO_MCP_TOKEN | Securo MCP endpoint and bearer JWT |
| LLM_OPENROUTER_API_KEY, LLM_OPENROUTER_MODEL | OpenRouter provider |
| LLM_OPENAI_BASE_URL, LLM_OPENAI_API_KEY, LLM_OPENAI_MODEL | OpenAI-compatible provider |
| LLM_SECURO_BASE_URL, LLM_SECURO_API_KEY, LLM_SECURO_MODEL | Securo LLM endpoint provider |
| APPRISE_URLS | apprise targets (ntfy) |

## Config migration

One-time seed from the deployed actual-budget-sms-proxy `config.json` (sender keys: CIB, HSBC, WioPersonal; ordered rules with named-group regexes plus account/type/FX fields). The config file is private and never committed. A CLI command imports it: each rule's account name is mapped to a fetched Securo account; unmapped names are flagged for manual assignment.

## Deliverables

- Dockerfile: python:3.13 slim base; the entrypoint selects web (uvicorn) or worker (rq).
- `.devcontainer/devcontainer.json`: python:3.13-trixie image with the JetBrains PyCharm backend.
- No Helm chart in this repo; chart wiring lives in the homelab repo.

## Testing and acceptance

Rule-engine tests use synthetic SMS bodies only. The repo is public: real SMS content, account names, balances, and tokens never land in it.

Acceptance criteria:

1. Correct API token plus a rule-matching SMS produces a Securo transaction within one job cycle.
2. A duplicate forward is stored and never reprocessed.
3. A rule miss that the LLM parses produces a pending suggestion and a notification; nothing is written before approval.
4. Approval with account selection makes the rule live and writes the originating SMS.
5. A write failure retries three times, then dead-letters and notifies; an auth failure dead-letters immediately and fires the token-expired event.
6. An unparsed SMS is stored and notified.
7. The frontend shows every SMS with its parse result and Securo status; Needs-you lists all exception types.

## Terminology

Fixed in GLOSSARY.md: SMS rule, Duplicate, Format variation, Unparsed SMS.