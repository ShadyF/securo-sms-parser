-- PROTOTYPE, wipe me (issue #25). Synthetic SMS rows for the ledger variants.
-- Invented senders, payees and amounts only. Re-running replaces the last run.
-- Run: docker compose -p sms-proto exec -T postgres psql -U securo -d securo < scripts/seed_proto_sms.sql
-- Ids 7..40 land on the stub ledger cycle in app/web/sms_proto.py, so every
-- Securo x Sure state pair appears at least once on a parseable row.

-- Drop the previous prototype run and restart ids after the demo seed (1..6).
DELETE FROM messages WHERE id > 6;
SELECT setval('messages_id_seq', 6);

-- One row per n, oldest first, so ids follow n and times rise with ids.
INSERT INTO messages (sender, body, received_at, status, body_hash)
SELECT sender, body, at, status, encode(sha256(convert_to(body, 'UTF8')), 'hex')
FROM (
  SELECT n,
    (ARRAY['ALERTS-BANK', 'CARD-ALERTS', 'ALERTS-BANK', 'RETAIL-BANK'])[1 + n % 4] AS sender,
    CASE
      WHEN n = 40 THEN 'your card statement is ready to view'
      ELSE 'pay ' || ((n * 37) % 400 + 5) || '.' || lpad(((n * 13) % 100)::text, 2, '0')
        || ' to ' || (ARRAY['PHARMACY', 'BAKERY', 'TRANSIT', 'BOOKSHOP', 'GYM', 'MARKET',
                            'CINEMA', 'HARDWARE', 'TEA HOUSE', 'LAUNDRY'])[1 + n % 10]
        || ' on ' || to_char(timestamptz '2026-12-24 09:30+00' - (40 - n) * interval '3 hours 50 minutes', 'DD/MM/YY')
    END AS body,
    timestamptz '2026-12-24 09:30+00' - (40 - n) * interval '3 hours 50 minutes' AS at,
    CASE
      WHEN n = 40 THEN 'unparsed'
      WHEN n = 31 THEN 'duplicate'
      -- Stub cycle slots with a write in either ledger read "written".
      WHEN (n - 1) % 20 IN (0, 1, 4, 5, 6, 8, 10, 14) THEN 'written'
      ELSE 'parsed'
    END AS status
  FROM generate_series(7, 40) AS n
) rows
ORDER BY n;
