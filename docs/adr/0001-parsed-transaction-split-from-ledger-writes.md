# Parsed transaction split from ledger writes

An SMS can be written to two ledgers (Securo and Sure), each once and tracked on its own. We store what the parse extracted (rule, date, amount, currency, type, payee, description) once per SMS in `parsed_transactions`, and one `writes` row per SMS per ledger, unique on (message_id, ledger), holding only that ledger's account, destination, category, ids, status and attempts. A second-ledger write reuses the parsed transaction and never re-parses; its ledger fields are fixed when the write is requested, so a retry resends the same data.

## Considered Options

- **One wide row with `sure_*` columns**: no new table, but every query, screen and job branches per ledger, and a third ledger means another column set.
- **Keep `writes` and add `ledger`, copying the parse fields into each row**: smaller migration, but two copies of the parse can drift, and "what was parsed" has no single home.

## Consequences

- `messages.status` records the pipeline stage only; "written" is derived per ledger from `writes`.
- Rows from before this change migrate as Securo writes.
