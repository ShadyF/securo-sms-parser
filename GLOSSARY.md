# securo-sms-parser

An SMS-to-Securo pipeline service: bank alert SMS forwarded from a phone are parsed into transactions and written to Securo, the user's finance app.

## Language

**Ledger**:
A finance app that receives the transactions: Securo or Sure. An SMS can be written to each ledger once, and each write is tracked on its own.
_Avoid_: backend, target, sink

**Active ledger**:
The one ledger that new SMS are written to automatically, chosen on the Settings page. Manual and bulk writes can go to either ledger.
_Avoid_: default ledger, primary

**Ledger write**:
One SMS sent to one **Ledger**: the account, transfer destination and category for that ledger, plus its own status and attempts. It is fixed when the write is requested, so a retry resends the same data, except after a **No-account refusal** or a **Rejected write**, where the retry takes the account and category again. An SMS has at most one ledger write per ledger.
_Avoid_: delivery, sync, export

**Rejected write**:
A **Ledger write** the ledger refused as invalid, for example because its account or category is gone. Retrying the same data cannot fix it, so it becomes a **Dead letter** at once.
_Avoid_: validation error, bad write

**No-account refusal**:
An automatic write refused because its **SMS rule** has no account for the **Active ledger**. It becomes a **Dead letter**, and the **Inbox** groups these per rule until each SMS is written or discarded.
_Avoid_: missing mapping, unmapped write

**Dead letter**:
A job that stopped for good, because its retries ran out or it was refused at once. It waits in the **Inbox** until the owner retries or discards it.
_Avoid_: failed job, error

**Inbox**:
The queue of everything that waits on the owner: dead letters, rule suggestions, **Unparsed SMS** and **Auth episodes**.
_Avoid_: queue, alerts, errors page

**Parsed transaction**:
What a parse extracted from one SMS, shared by every **Ledger write** of that SMS: matched rule, date, amount, currency, type, payee and description. It holds no account or category, because those differ per ledger.
_Avoid_: parse result, snapshot, stored transaction

**SMS rule**:
A regex bound to one sender that maps its message format to a transaction template: one account per **Ledger**, debit/credit type, and named extraction groups. A rule with no account for a ledger cannot be written to that ledger. A rule carries no category: the category is picked per SMS (see **Payee memory**). Rules are ordered per sender; the first match wins.
_Avoid_: parser, pattern, config entry

**Duplicate**:
A forward whose SMS text has the same SHA-256 hash as an already-processed SMS, stored but never reprocessed. The sender and the receive time do not count, and there is no time window.
_Avoid_: dup, retry

**Format variation**:
A message from a known sender that matches no existing **SMS rule** yet parses cleanly — a suspected new bank format, which produces a regex suggestion for approval.
_Avoid_: new format, drift

**Unparsed SMS**:
An SMS that matched no **SMS rule** and that the LLM also failed to parse. Stored and notified; never written to any **Ledger**.
_Avoid_: failed SMS, miss

**Transfer rule**:
An **SMS rule** with a Transfer flag and a destination account per **Ledger**. Its SMS moves money between two of the owner's own accounts: the write creates this leg on the rule's account and the opposite-type leg on the destination, and never asks for a category. Both legs belong to one **Ledger write**. A transfer rule without both accounts for a ledger has no account for that ledger.
_Avoid_: internal move, two-way rule

**Transfer leg**:
One of the two mirrored transactions that a **Transfer rule** writes to a **Ledger**: same amount, currency, date and name, opposite direction. In Securo the app links the two legs as one transfer. In Sure the legs stay unlinked until Sure matches them and the owner confirms the pair in Sure.
_Avoid_: half, side, mirror row

**Unconfirmed transfer**:
A pair of Sure **Transfer legs** that the owner has not yet confirmed as a transfer in Sure. Until the owner confirms it, Sure counts one leg as income and the other as expense. The app does not track when the owner confirms.
_Avoid_: pending transfer, unlinked pair

**Payee memory**:
The stored `payee → category` pairs, kept separately for each **Ledger**; one ledger's memory never answers for the other. Every category the LLM picks is saved. A later SMS from the same payee takes the remembered category with no LLM call. When no category fits, the SMS is written with no category and the owner sets it in Securo. The **categorization** switch on the Settings page turns both the payee memory and the LLM pick off: with it off, no categories are set (Securo transfers still take the Transfers category; Sure transfers never take a category).
_Avoid_: category cache, payee map

**Securo list**:
A live account or category list fetched from Securo through MCP and cached in-process for the pickers. A save refuses a stale pick: an id that left the live list.
_Avoid_: dropdown, lookup table, cache entry

**Thinking**:
The level of reasoning an LLM provider is asked to use for a parse. Set per provider; unset asks for the provider's own default.
_Avoid_: reasoning depth, effort

**Auth episode**:
A run of credential refusals from one **Ledger**: Securo's expired MCP token (401), or Sure's refused key (401) or read-only key (403). Each ledger has its own. The first refusal starts it, and the first refusal of a job fires the one notification for it; every job it stopped waits on it in the Inbox; any successful call to that ledger ends it, except that an episode started by a read-only key (403) ends only on a successful write, since that key still reads. An episode on one ledger never stops writes to the other.
_Avoid_: token episode, token flag, token state