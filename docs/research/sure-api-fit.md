# Sure API fit for parsed SMS — research #23

Question: can Sure's API take every transaction shape this pipeline produces?
Verdict: **plain transactions, yes; transfers and payees, only degraded.**
Single-leg writes map cleanly, including a real idempotency key. Transfer
*linking* and payee *creation* have no API. Accounts must exist beforehand.
All Sure claims cite primary sources at commit
`e3e1df68ff2749674f3b96b1b6ef84a0af64355f` (2026-12-24). No live Sure
instance was contacted; nothing below is verified against a running server.

## What this repo sends today (Securo)

| Shape | Securo path |
|---|---|
| Plain write | `POST` JSON-RPC `propose_create_transaction` with positive `amount`, `type: debit` for outflow / `credit` for inflow, `date`, `account_id`, `currency` as captured, `category_id` if set, `apply: true`, and `notes: "securo-sms-parser:{message_id}"` ([jobs.py `_create_payload`](../../app/pipeline/jobs.py)). |
| Payee | `list_payees` → `propose_create_payee` if missing → `propose_update_transaction` with `payee_id` ([jobs.py `_link_payee`](../../app/pipeline/jobs.py)). |
| Transfer | Second mirrored leg on `to_account_id`, opposite type, `notes` suffixed `:to`, then `propose_link_transfer` and a `list_transfer_candidates` guard on retry ([jobs.py `_deliver_transfer_leg`](../../app/pipeline/jobs.py)). |
| Retry dedupe | On retry, `list_transactions` by account/date/type/currency and adopt a row whose `notes` contains the message tag ([jobs.py `_deliver`](../../app/pipeline/jobs.py)). |
| Lists | `list_accounts` / `list_categories`, cached 300 s, each item needs `id` + `name` ([lists.py](../../app/securo/lists.py)). |
| Parsed shape | `Transaction(account_id, type: outflow\|inflow, date, amount: Decimal, currency, description, payee, category_id, to_account_id)` ([engine.py](../../app/rules/engine.py)). Refunds become inflow in the LLM path ([llm.py `rule_type_for`](../../app/pipeline/llm.py)). |

## Sure: create transaction

`POST /api/v1/transactions` exists, write-scoped
([routes.rb L876](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/config/routes.rb#L876),
[transactions.md](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/docs/api/transactions.md)).
Permitted fields: `date, amount, name, description, notes, currency,
category_id, merchant_id, nature, user_modified, tag_ids`
([transactions_controller.rb `transaction_params`](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/transactions_controller.rb#L314-L318)).
`account_id` is read from the outer `transaction` hash and is required
([`account_id_param` / `create`](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/transactions_controller.rb#L70-L80)).

Mapping from our shape:

- **Date / amount / currency**: sent as-is. `currency` defaults to the
  family currency when omitted
  ([`entry_params_for_create`](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/transactions_controller.rb#L335-L342)).
  No account-currency equality check in the create path; `Entry` only
  requires `date, name, amount, currency`
  ([entry.rb L75](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/models/entry.rb#L75)).
  So a transaction in a currency different from its account is accepted by
  the API; conversion/`exchange_rate` is a provider concern, not set here.
- **Debit/credit sign**: use `nature`. `income`/`inflow` stores the amount
  negative, `expense`/`outflow` stores it positive; the controller takes
  `abs` of the supplied amount
  ([`calculate_signed_amount`](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/transactions_controller.rb#L509-L521),
  [transactions.md "Creating transactions"](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/docs/api/transactions.md)).
  Send a positive amount plus `nature: outflow` for outflow and
  `nature: inflow` for inflow, exactly mirroring `_create_payload`. **Gap:**
  `nature` is not validated as present — an omitted `nature` stores the
  amount as supplied, so a positive amount silently becomes an outflow.
  The client must always send `nature`. (OpenAPI lists only
  `account_id, date, amount, name` as required
  ([openapi.yaml](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/docs/api/openapi.yaml#L11520-L11545)).)
- **Payee/description**: there is no `payee` field. `name` falls back to
  `description` ([`entry_params_for_create`](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/transactions_controller.rb#L336-L338)).
  Send both `name` and `description` set to our description to satisfy the
  OpenAPI-required `name` and keep the fallback safe. Payee identity is
  `merchant_id` only — see Gap 2.
- **Category**: `category_id` is accepted and validated against the family
  (unknown id → 422)
  ([`unknown_category_id?`](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/transactions_controller.rb#L408-L417)).
  No category classification (income/expense) is needed on create.
- **Notes**: accepted verbatim; usable for our tag, but see idempotency —
  prefer `external_id` (Gap 4).
- **`kind`**: not a permitted create field. API-created rows get the
  default kind; transfer kinds (`funds_movement`, `cc_payment`, …) only
  arise when a `Transfer` is created/matched, which the API cannot do
  (Gap 1).

## Sure: transfers between two own accounts

**Gap 1 — no API to create or link a transfer.** `resources :transfers`
is `only: [ :index, :show ]`, read-only
([routes.rb L882](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/config/routes.rb#L882),
[transfers_controller.rb](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/transfers_controller.rb)).
Transfer creation lives only in the web controller via `Transfer::Creator`
([transfers_controller.rb L47](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/transfers_controller.rb#L47)).
`Transfer` itself validates different accounts, opposite amounts, same
family, and a date range
([transfer.rb](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/models/transfer.rb#L14-L20))
— none of which an API caller can invoke.

Workaround: create two plain transactions, one per leg, opposite `nature`,
same amount/date, distinct `external_id`s (e.g. `{message_id}` and
`{message_id}:to`). They will **not** be linked by the API. Auto-matching
runs on provider sync (`Family::Syncer`, `Account::Syncer`), not on API
create, so a pair may stay unlinked until the next sync or a manual web
match
([auto_transfer_matchable.rb](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/models/family/auto_transfer_matchable.rb#L146-L160),
[syncer.rb](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/models/family/syncer.rb#L23)).
Unlinked legs still move each account balance correctly, but Sure reports
them as ordinary income/expense, not as a transfer. Losing the
`list_transfer_candidates` retry guard also means a retry must rely on
`external_id` (below) rather than a link check. This is the largest fit
gap: transfer *shape* is representable, transfer *linkage* is not.

## Sure: accounts and categories

- **Accounts: list yes, create no.** `GET /api/v1/accounts` (paginated,
  `per_page` default 25, max 100) and `GET /api/v1/accounts/{id}` exist;
  `update` only edits `name, institution_name, institution_domain,
  exclude_from_reports, logo` — currency and type are explicitly left to
  the app
  ([routes.rb L859](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/config/routes.rb#L859),
  [accounts_controller.rb](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/accounts_controller.rb#L6-L8)).
  Each account has a single `currency` and it is returned in the list
  ([_account.json.jbuilder](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/views/api/v1/accounts/_account.json.jbuilder)).
  **Gap:** accounts (and their currencies) must be created in Sure's web
  UI or via a provider sync before any rule can target them; a rule's
  `account_id` must be remapped to a Sure UUID per ledger.
  List responses are `{accounts: [...], pagination: {...}}`, not
  `{items: [...]}`, so `lists.py`'s trust-boundary check and pagination
  (default 25) need rework, not reuse.
- **Categories: list and create yes.** `GET /api/v1/categories` (paginated,
  `{categories, pagination}`) and `POST /api/v1/categories` with
  `name, color, icon, parent_id`, write-scoped, blocked when the family
  has categories locked or for guests
  ([routes.rb L864](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/config/routes.rb#L864),
  [categories_controller.rb](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/categories_controller.rb#L46-L62)).
  Note the categories doc page's endpoint table omits `create`
  ([categories.md](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/docs/api/categories.md))
  — trust the controller/OpenAPI over the table.

## Sure: payees (merchants)

**Gap 2 — no single-merchant create.** `POST /api/v1/merchants` is a CSV
bulk import only (`name` column required, duplicates skipped)
([merchants_controller.rb](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/merchants_controller.rb#L61-L140),
[merchants.md](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/docs/api/merchants.md)).
`GET /api/v1/merchants` lists family + provider merchants. So the Securo
`_link_payee` sequence (list → create-if-missing → update) degrades to:
list → match case-insensitively → set `merchant_id` on create, or skip
merchant linking when absent (the `name` still carries the payee text).
New merchants can only be seeded in batches by CSV upload, or created in
the web UI. A missing merchant never blocks the transaction write.

## Sure: auth, errors, rate limits, scopes

- **Auth header:** API key via `X-Api-Key` header, or OAuth2 bearer token
  ([openapi.yaml securitySchemes](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/docs/api/openapi.yaml#L12-L36),
  [base_controller.rb `authenticate_api_key`](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/base_controller.rb#L133-L136)).
  API keys are looked up by value and must be active
  ([api_key.rb](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/models/api_key.rb#L37-L44)).
- **Scopes:** an API key carries exactly one of `read` or `read_write`
  ([api_key.rb `scopes_not_empty`](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/models/api_key.rb#L102-L108)).
  Writes require `read_write` (`authorize_scope!(:write)` fails on a
  `read` key); `read_write` also satisfies reads
  ([base_controller.rb `authorize_scope!`](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/base_controller.rb#L221-L241)).
  **Gap vs. today:** our Securo bearer JWT is replaced by one long-lived
  `read_write` key per ledger — no expiry episode, but no rotation story
  either; a `read`-only key silently 403s on every write.
- **Errors:** JSON `{error, message, errors?}`. `401 unauthorized`
  (bad/missing key or token), `403 insufficient_scope` (and 403 for a
  shared account without full control), `404` (`not_found` /
  `record_not_found`), `422 validation_failed` with an `errors` array,
  `500 internal_server_error` (generic), `429 rate_limit_exceeded` with
  `X-RateLimit-*` / `Retry-After` headers
  ([base_controller.rb](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/base_controller.rb#L315-L336),
  [render_rate_limit_exceeded](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/base_controller.rb#L171-L192)).
  Unlike Securo's MCP, errors are HTTP-status errors, not successful
  results carrying an `error` key — the client error mapping must change.
- **Rate limits:** API-key only, 100 requests/hour on the default
  (`standard`) tier, fixed hourly window
  ([api_rate_limiter.rb](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/services/api_rate_limiter.rb#L2-L11)).
  **Self-hosted mode uses `NoopApiRateLimiter` — no limiting at all**
  ([api_rate_limiter.rb `self.limit`](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/services/api_rate_limiter.rb#L73-L81)).
  OAuth tokens are not rate-limited by this mechanism. For a self-hosted
  instance this is a non-issue; do not design retry backoff around 100/h
  unless Sure is hosted.

## Sure: idempotency / external id

**Good news — a real one.** `POST /api/v1/transactions` accepts
`external_id` + `source` (default `source: "api"`; `source` without
`external_id` is a 422). A repeat with the same `(account_id, external_id,
source)` returns the existing transaction with **200** instead of creating
a duplicate, and the uniqueness is also enforced at the model level
([transactions_controller.rb `create` / `existing_idempotent_entry`](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/controllers/api/v1/transactions_controller.rb#L70-L96),
[entry.rb L78](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/app/models/entry.rb#L78),
[openapi.yaml 200 response](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/docs/api/openapi.yaml#L11462-L11470)).
This replaces the notes-tag adopt check for the first leg and the `:to`
leg (use distinct external_ids, e.g. `securo-sms-parser:{message_id}` and
`...:to`, with a fixed `source`). Caveats: the key is scoped per account,
so the same `external_id` on a different account is a different key; and
there is no `Idempotency-Key` header — the field is in the body only.
Without `external_id` there is no dedupe at all; the fallback would be
`GET /api/v1/transactions` filtered by account/date/`type` and searched
by notes tag (search matches name, notes, merchant name)
([transactions.md "Filtering options"](https://github.com/we-promise/sure/blob/e3e1df68ff2749674f3b96b1b6ef84a0af64355f/docs/api/transactions.md)),
weaker than the `external_id` path.

## Gap summary

| # | Gap | Workaround |
|---|---|---|
| 1 | No transfer create/link API; legs stay unlinked | Two plain writes, opposite `nature`; accept unlinked legs, rely on sync auto-match or manual web match |
| 2 | No merchant create-by-name; CSV bulk import only | List-and-match `merchant_id`, else skip; seed merchants by CSV/web UI |
| 3 | No account create; currency/type immutable via API | Create accounts in web UI first; remap rule ids per ledger |
| 4 | `nature` not required by server | Always send `nature` with a positive amount |
| 5 | List shapes paginated (`{accounts\|categories, pagination}`, max 100), not `{items}` | Paginate and re-validate in the Sure client |
| 6 | No `kind`, no `payee`, no `Idempotency-Key` header | Default kind; `name` carries payee text; body `external_id` + `source` |
| 7 | Write needs a `read_write` key (no expiry, no scope split for writes) | One key per ledger; treat 403 as mis-scoped key, not expired token |
| 8 | Self-hosted rate limit is a no-op | No 100/h concern locally; keep `Retry-After` handling only for hosted |

Plain SMS writes (including refunds-as-inflow, multi-currency amounts,
categories, notes) fit with `external_id` dedupe. The only shapes that do
not fully fit are transfer *linkage* and payee *creation*.
