-- An API key can be given an end date.
--
-- A key past `expires_at` is refused like a revoked one. NULL means the key has
-- no end date, which is what every existing key keeps. It serves a key handed
-- out for a limited time, and lets an old key be left to run out after a
-- rotation instead of being revoked by hand.
--
-- Safe to run more than once, and safe to apply ahead of time: code that does
-- not know the column ignores it. Apply on the primary, before deploying code
-- that reads `expires_at`.
--
-- The ALTER needs a moment of exclusive access to api_keys. If another session
-- holds the table (an open psql transaction, say) this gives up after 5 seconds
-- rather than make every upload queue behind it: close that session and re-run.

BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;

COMMIT;
