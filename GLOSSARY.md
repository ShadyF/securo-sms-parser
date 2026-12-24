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
One SMS sent to one **Ledger**: the account, transfer destination and category for that ledger, plus its own status and attempts. It is fixed when the write is requested, so a retry resends the same data. An SMS has at most one ledger write per ledger.
_Avoid_: delivery, sync, export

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
An SMS that matched no **SMS rule** and that the LLM also failed to parse. Stored and notified; never written to Securo.
_Avoid_: failed SMS, miss

**Transfer rule**:
An **SMS rule** with a Transfer flag and a destination account per **Ledger**. Its SMS moves money between two of the owner's own accounts: the write creates this leg on the rule's account and the opposite-type leg on the destination, and never asks for a category. A transfer rule without both accounts for a ledger has no account for that ledger.
_Avoid_: internal move, two-way rule

**Payee memory**:
The stored `payee → category` pairs, kept separately for each **Ledger**; one ledger's memory never answers for the other. Every category the LLM picks is saved. A later SMS from the same payee takes the remembered category with no LLM call. When no category fits, the SMS is written with no category and the owner sets it in Securo. The **categorization** switch on the Settings page turns both the payee memory and the LLM pick off: with it off, no categories are set (transfers still take the Transfers category).
_Avoid_: category cache, payee map

**Securo list**:
A live account or category list fetched from Securo through MCP and cached in-process for the pickers. A save refuses a stale pick: an id that left the live list.
_Avoid_: dropdown, lookup table, cache entry

**Thinking**:
The level of reasoning an LLM provider is asked to use for a parse. Set per provider; unset asks for the provider's own default.
_Avoid_: reasoning depth, effort

**Token episode**:
A run of 401 refusals from the expired Securo MCP token. The first 401 starts it and fires the one "Securo token expired" event; every job it stopped waits on it in the Inbox; any successful MCP call lifts it.
_Avoid_: token flag, token state