-- API keys are looked up by the SHA-256 of the presented secret.
--
-- Keys are 256 random bits, so a slow password hash protects nothing, while
-- verifying one argon2 hash per active key made every request with a wrong key
-- cost tens of megabytes and milliseconds. `key_sha256` is found through its
-- unique index instead.
--
-- Rows minted before this migration have only the argon2 `key_hash`. HRServ
-- fills in `key_sha256` the first time such a key is used; after that the
-- argon2 hash is no longer read. New keys leave `key_hash` NULL.
--
-- Safe to run more than once. Apply on the primary, before deploying code that
-- reads `key_sha256`.

BEGIN;

ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS key_sha256 TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS api_keys_key_sha256_idx
    ON api_keys (key_sha256);

ALTER TABLE api_keys ALTER COLUMN key_hash DROP NOT NULL;

ALTER TABLE api_keys DROP CONSTRAINT IF EXISTS api_keys_has_a_hash;
ALTER TABLE api_keys ADD CONSTRAINT api_keys_has_a_hash
    CHECK (key_hash IS NOT NULL OR key_sha256 IS NOT NULL);

COMMIT;
