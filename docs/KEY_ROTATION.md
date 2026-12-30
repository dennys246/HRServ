# API key rotation

Procedure for rotating an HRServ API key without breaking uploads. The key
lives in two places that must agree byte-for-byte: its hash is a row in
`api_keys` on HRServ, and its plaintext is `HRFUNC_API_KEY` on hrfunc-web's Render
service. (Before the 2026-05-14 cutover the Render variable was
`HRFUNC_API_KEY_HRSERV`. That name no longer does anything.)

This is the trickiest cross-repo coordination point in the system. The Phase
2b rollout lost about 30 minutes to a Render value that didn't match: the
Cloudflare Access Client Secret had been pasted into the wrong slot.

## When to rotate

- **Suspected compromise** — secret in logs, screen-share leak, lost
  device, etc. Rotate immediately.
- **Quarterly hygiene** — no specific signal, just good practice.
- **Operator handoff** — when a new operator joins or an old one leaves.

## Rotation strategies — overlap vs cutover

There are two ways to do this. Pick based on traffic volume + risk tolerance:

### Overlap rotation (safer; recommended)

Both old and new keys are active for ~minutes. Frontend can use either.
No upload window where requests fail.

1. **Note the current label.** On the primary:
   ```bash
   cd /opt/hrserv
   dc exec postgres psql -U hrserv -d hrserv -c \
       "SELECT id, created_at, revoked_at, expires_at FROM api_keys ORDER BY created_at DESC;"
   ```

2. **Mint a new key** with a new, dated label:
   ```bash
   dc exec hrserv hrserv-mint-key --label render-frontend-YYYY-MM-DD
   # Prints the plaintext exactly ONCE. Save it to the password manager
   # immediately, next to the current HRSERV_API_KEY entry.
   ```
3. **Test the new key directly**, before the frontend depends on it:
   ```bash
   # From the repo root, after setting HRSERV_API_KEY to the new plaintext in smoke.env:
   source ~/.hrserv/smoke.env
   curl -sSi -X POST https://api.hrfunc.org/upload_json \
       -H "CF-Access-Client-Id: $CF_ACCESS_CLIENT_ID" \
       -H "CF-Access-Client-Secret: $CF_ACCESS_CLIENT_SECRET" \
       -H "x-api-key: $HRSERV_API_KEY" \
       -F "jsonFile=@tests/fixtures/sample_hrf.json"
   ```
   Expect 200 with `"ok":true`. **This writes to production:** the first run adds
   the fixture as a row, and later runs return that same row's id.

4. **Update Render.** hrfunc-web → Environment → `HRFUNC_API_KEY` → paste the new
   plaintext. Save, then wait for "Deploy live".

5. **Prove the frontend is using the new key.** Upload through hrfunc.org, then:
   ```bash
   dc exec postgres psql -U hrserv -d hrserv -c \
       "SELECT id, api_key_id, stored_filename, uploaded_at FROM hrf_submissions ORDER BY id DESC LIMIT 3;"
   ```
   Find the row for the file you just uploaded (step 3's fixture row carries the new
   label too, so don't mistake it for this one). Its `api_key_id` must be the **new** label. A successful upload is
   not enough: the old key still works, so it proves nothing. If it shows the
   old label, stop and fix Render. Revoking now would break every upload.

6. **Revoke the old key,** about 10 minutes later:
   ```bash
   dc exec postgres psql -U hrserv -d hrserv -c \
       "UPDATE api_keys SET revoked_at = now() WHERE id = '<old label>';"
   ```

7. **Check that the old key now fails,** with the curl from step 3 and the old
   plaintext. Expect `401 Invalid API key`. Then upload once more through hrfunc.org.

8. **Delete the old plaintext** from the password manager and move the new one into
   the `HRSERV_API_KEY` entry.

### Cutover rotation (avoid — listed for completeness)

There is no clean "same-label, replace-in-place" rotation path with the
current schema. Two reasons it fails:

1. **`api_keys.id TEXT PRIMARY KEY`** means
   `mint_key.py` rejects a re-mint with the same label.
2. **The FK `hrf_submissions.api_key_id REFERENCES api_keys(id)`** has
   no `ON DELETE` clause. As soon as the first submission lands tagged
   with a label, you CANNOT DELETE that row — Postgres will
   refuse the DELETE with a foreign-key violation.

So even if you stop the frontend, mint a new key with the same label
fails. Use the overlap rotation above. Old labels stay in the table as an audit
trail; only Render's value changes.

## Verifying values match byte-for-byte (when in doubt)

The Phase 2b debug specifically needed this. Use the Render Shell tab to
inspect what the running worker actually sees:

```bash
# In Render Shell on hrfunc-web:
echo "len=${#HRFUNC_API_KEY} hash=$(printf '%s' "$HRFUNC_API_KEY" | sha256sum | head -c 16)"
```

```bash
# On your Mac with the password manager value loaded:
source ~/.hrserv/smoke.env
echo "len=${#HRSERV_API_KEY} hash=$(printf '%s' "$HRSERV_API_KEY" | shasum -a 256 | head -c 16)"
```

If `len` and the 16-char hash prefix match, the bytes are identical.
Mismatch = re-paste from your password manager via shell to avoid
trailing-whitespace from GUI paste:
```bash
printf '%s' "$HRSERV_API_KEY" | pbcopy   # exact bytes, no trailing newline
```
Then paste into Render's env-var field.

## What can go wrong

| Symptom | Likely cause | Fix |
|---|---|---|
| Render Shell shows `len=64` | You pasted CF Access Client Secret (typically 64 hex chars) | Paste the actual API key (43 URL-safe chars from token_urlsafe(32)) |
| `len=43` matches but hash differs | Different secret (typo, wrong line copied, old value) | Re-paste from password manager via shell |
| `len=44` instead of 43 | Trailing newline from paste | Use `printf '%s' | pbcopy` to copy without newline |
| Render Shell var is unset (empty) | Wrong env-var name (e.g., `HRFUNC_HRSERV_API_KEY`) | Fix the name in Render Environment tab — must be `HRFUNC_API_KEY` exactly |
| `hrserv-mint-key` fails with UNIQUE violation | Label already exists | Use a different label (e.g., add a date suffix) |
| Uploads fail with "Invalid API key" after a rotation | Render has the wrong value, or the old key was revoked or reached its end date before Render switched | Fix `HRFUNC_API_KEY`; compare hashes as above. `SELECT id, revoked_at, expires_at FROM api_keys;` shows which keys still work |

## Keys with an end date

`api_keys.expires_at` is when a key stops working by itself; empty means never. A key
past its end date is refused exactly like a revoked one, with "Invalid API key".
`hrserv-mint-key --expires-at 2027-06-30T00:00:00+00:00` mints a key that ends then, which
suits a key handed to someone for a limited time. The row stays in the table either way,
as the record of who uploaded what.

An end date can also stand in for step 6 when you would rather let the old key run out
than come back to revoke it. Set it only after step 5 has shown the frontend on the new
key, because once it passes, a frontend still on the old key fails every upload:

```bash
dc exec postgres psql -U hrserv -d hrserv -c \
    "UPDATE api_keys SET expires_at = now() + interval '1 day' WHERE id = '<old label>';"
```

`SET expires_at = NULL` takes an end date off again.
