# securo-sms-parser

An SMS-to-Securo pipeline service: bank alert SMS forwarded from a phone are parsed into transactions and written to Securo, the user's finance app.

## Language

**SMS rule**:
A regex bound to one sender that maps its message format to a transaction template: target Securo account, debit/credit type, and named extraction groups. Rules are ordered per sender; the first match wins.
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

**Securo list**:
A live account or category list fetched from Securo through MCP and cached in-process for the pickers. A save refuses a stale pick: an id that left the live list.
_Avoid_: dropdown, lookup table, cache entry

**Token episode**:
A run of 401 refusals from the expired Securo MCP token. The first 401 starts it and fires the one "Securo token expired" event; every job it stopped waits on it in the Inbox; any successful MCP call lifts it.
_Avoid_: token flag, token state