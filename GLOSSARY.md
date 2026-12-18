# securo-sms-parser

An SMS-to-Securo pipeline service: bank alert SMS forwarded from a phone are parsed into transactions and written to Securo, the user's finance app.

## Language

**SMS rule**:
A regex bound to one sender that maps its message format to a transaction template: target Securo account, debit/credit type, and named extraction groups. Rules are ordered per sender; the first match wins.
_Avoid_: parser, pattern, config entry

**Duplicate**:
An exact-forward repeat of an already-processed SMS (same sender, body, and receive time), stored but never reprocessed.
_Avoid_: dup, retry

**Format variation**:
A message from a known sender that matches no existing **SMS rule** yet parses cleanly — a suspected new bank format, which produces a regex suggestion for approval.
_Avoid_: new format, drift

**Unparsed SMS**:
An SMS that matched no **SMS rule** and that the LLM also failed to parse. Stored and notified; never written to Securo.
_Avoid_: failed SMS, miss