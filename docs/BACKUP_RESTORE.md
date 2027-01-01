# HRServ backup and restore runbook

> **STATUS: running since 2026-12-30** on `big-mac-mini`, with a nearby peer and `jib-jab`
> as the off-site peer. The first restore drill passed the same day
> ([drill-log.md](drill-log.md)); the next is due by 2027-03-30.

Every night the primary writes one encrypted dump and copies it to each peer:

| Copy | Where | Protects against | Kept |
|---|---|---|---|
| Local | the primary | a bad migration, an accidental delete | 30 days |
| Nearby peer | another machine at the primary's site | the primary failing | 365 days |
| Off-site peer | a machine at another site | losing the site | 365 days |

Replication is not a backup: a replica repeats a delete within seconds. Run both.

How it behaves (`scripts/backup.sh`):

- The dump is encrypted with `age` as it streams, so plaintext never reaches a disk.
  The primary needs only the public key and can't read its own backups.
- Each copy is checked against the original's checksum. One failed peer doesn't stop the
  others, but the run fails.
- The heartbeat URL is requested only after every copy is verified, so a missed, failed or
  partial backup all look the same to the monitor: silence.
- If there are fewer submissions than at the last good backup, the dump is still made and
  copied, but the run fails and local pruning stops. Nothing in HRServ deletes submissions, so
  find out why. If it was intended, delete `last-good-count` in the local backup folder.
- It refuses to run on a replica.

## Setup

### 1. Create the encryption key (once, NOT on a server)

```bash
age-keygen -o hrserv-backup.key     # prints the public key, age1...
```

Keep it in at least two places that are neither the primary nor a peer, one of them
offline. Lock any copy that travels, such as one on a flash drive, with a passphrase
(`age -p -o hrserv-backup.key.age hrserv-backup.key`; `age -d -i` accepts the locked file).
Check that each stored copy can decrypt something. **Without this key no backup can be
restored**, and nobody can recover it. For extra safety, create a second key, store it
elsewhere, and list both public keys in `AGE_RECIPIENTS`: either one can then restore.

### 2. On each peer (Linux)

Dumps arrive in `incoming`. The peer then moves them to `nightly`, where that key can't
reach them. Create both, and copy in the script that does the moving:

```bash
mkdir -p ~/hrserv-backups/incoming ~/hrserv-backups/nightly && chmod -R go= ~/hrserv-backups
# from a checkout of this repository:
scp scripts/backup_archive.sh <peer>:hrserv-backups/
```

Add one line to `~/.ssh/authorized_keys` (`rrsync` ships with Debian's and Ubuntu's rsync):

```
command="/usr/bin/rrsync -wo -no-del /home/<operator>/hrserv-backups/incoming",restrict ssh-ed25519 AAAA... hrserv-backup
```

With that line the key can only add or overwrite files in `incoming`: no reading, deleting or
shell. Someone who took over the primary could use it to spoil the latest dump or send bad
ones, but not to touch the history. Don't add `-no-overwrite`: it makes the checksum comparison
skip existing files, so a damaged copy would pass.

**If the peer runs Tailscale SSH** (`tailscale debug prefs | grep RunSSH` shows `true`), the
line above does nothing on port 22: Tailscale answers there itself, ignores
`authorized_keys`, and by default waits for someone to approve the login in a browser. Have
the real sshd listen on a second port as well. It still accepts keys only.

Debian:
```bash
printf 'Port 22\nPort 2222\n' | sudo tee /etc/ssh/sshd_config.d/hrserv-backup.conf
sudo sshd -t && sudo systemctl restart ssh
```

Ubuntu, which starts sshd from a socket:
```bash
printf 'Port 22\nPort 2222\n' | sudo tee /etc/ssh/sshd_config.d/hrserv-backup.conf
sudo install -d -m 755 /run/sshd && sudo sshd -t \
    && sudo systemctl daemon-reload && sudo systemctl restart ssh.socket
```

This doesn't close port 22. A primary under the same Tailscale account can still ask for a
full login there, and gets one if someone approves it. **Never approve a login from the
primary to a peer that you didn't start.** See `docs/FOLLOWUPS.md` §"Tailscale SSH can let the
primary into its backup peers".

In the operator's crontab (`crontab -e`), move the dumps and prune old ones every hour.
It keeps 365 days, and always the newest 30 whatever their age:

```
30 * * * * /bin/bash $HOME/hrserv-backups/backup_archive.sh $HOME/hrserv-backups >> $HOME/hrserv-backups/archive.log 2>&1
```

### 3. On the primary

```bash
brew install age                                              # Linux: apt install age
ssh-keygen -t ed25519 -N '' -C hrserv-backup -f ~/.ssh/hrserv_backup
```

The key has no passphrase because nobody is there at 03:15; the peers' `rrsync` line is
what limits it. Put its `.pub` in the line above, then name each peer in `~/.ssh/config`. Use
the Tailscale address, because Homebrew's Tailscale doesn't resolve machine names:

```
Host backup-near
    HostName <peer's Tailscale address>
    User <operator>        # the peer's login name
    Port 2222              # leave out if the peer doesn't run Tailscale SSH
    IdentityFile ~/.ssh/hrserv_backup
    IdentitiesOnly yes
```

Check each one **before the first backup**: `ssh backup-near hostname`. Accept the host key
after comparing it with the peer's. The answer must be
`rrsync error: SSH_ORIGINAL_COMMAND does not run rsync`. If it prints a hostname or hangs, the
restriction isn't in force: see the Tailscale SSH note above.

Create `~/.hrserv/backup.env` with mode 600:

```bash
AGE_RECIPIENTS="age1..."
# "/" is the folder named in the peer's rrsync line. End each one with a slash.
BACKUP_PEERS="backup-near:/ backup-offsite:/"
BACKUP_SSH_KEY="$HOME/.ssh/hrserv_backup"
BACKUP_PING_URL="https://..."          # docs/MONITORING.md, "Backup heartbeat"
```

Run it once by hand and read the output: `/opt/hrserv/scripts/backup.sh`. Then schedule it:

- **macOS:** `sudo /opt/hrserv/deploy/launchd/install.sh`, then
  `sudo launchctl bootstrap system /Library/LaunchDaemons/com.hrfunc.backup.plist`. Loading it
  starts nothing until 03:15. To prove it works from launchd too, run it once with
  `sudo launchctl kickstart system/com.hrfunc.backup`. Log: `/opt/hrserv/logs/launchd-backup.log`.
- **Linux:** in the operator's crontab. The log must be somewhere the operator can write:
  if cron can't open it, the job never starts and says nothing.
  ```
  15 3 * * * /opt/hrserv/scripts/backup.sh >> $HOME/.hrserv/backup.log 2>&1
  ```

Then do the drill.

### After a failover

1. **Stop it on the old primary for good**, before it next boots as anything else. An old
   primary that keeps running alone would send stale dumps, and its heartbeat would hide that
   the new primary has none.
   - macOS: `mv ~/.hrserv/backup.env ~/.hrserv/backup.env.retired`, then
     `sudo launchctl bootout system/com.hrfunc.backup` and
     `sudo rm /Library/LaunchDaemons/com.hrfunc.backup.plist`. `bootout` alone lasts only until
     the next boot.
   - Linux: move `backup.env` aside the same way and remove the cron line.
   - If you can't reach it, remove its key from each peer's `authorized_keys`.
2. **Set up step 3 on the new primary with a new heartbeat URL**, so that the old one can't
   answer for it. It needs its own SSH key in each peer's `authorized_keys`.
3. **Choose its peers again.** The new primary can't be its own peer, and one peer must still
   be at a different site from it. A Mac can't be a peer (macOS has no `rrsync`).

## Restore drill

Do this before trusting the backups, then every quarter. Use the off-site copy, and a
machine that has the private key: neither the primary nor a peer.

```bash
mkdir -m 700 drill && cd drill
# As your normal login on the peer. A dump stays in incoming/ for its first hour or two.
scp <off-site-peer>:hrserv-backups/nightly/<newest file> latest.dump.age
age -d -i <path to the private key> -o latest.dump latest.dump.age

docker run --rm -d --name pg-restore-drill \
    -e POSTGRES_PASSWORD=drill -e POSTGRES_DB=drill postgres:16.16-trixie
until docker exec pg-restore-drill pg_isready -h 127.0.0.1; do sleep 1; done
docker exec -i pg-restore-drill pg_restore -U postgres -d drill \
    --no-owner --no-privileges --exit-on-error < latest.dump
```

Use the container's `pg_restore`, as above. A newer one from your own machine sends settings
that Postgres 16 rejects.

Run these against both the drill (`docker exec -it pg-restore-drill psql -U postgres drill`)
and the primary (`dc exec postgres psql -U postgres -d hrserv`):

```sql
SELECT count(*), max(id), max(uploaded_at),
       md5(string_agg(md5(content::text), '' ORDER BY id)) FROM hrf_submissions
WHERE uploaded_at <= '<the drill database''s max(uploaded_at)>';

SELECT count(*), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM api_keys t;

SELECT last_value FROM hrf_submissions_id_seq;
```

The first must match exactly. The other two may differ only if a key was minted or revoked, or
something was uploaded, since the dump. Then clean up, because the folder holds submitters' emails in
plain text:

```bash
docker rm -f pg-restore-drill
cd .. && rm -r drill
```

Record the date and result in [drill-log.md](drill-log.md).

## Restore for real

First keep whatever is left of the damaged database, if you can still reach it.

1. Stand up a primary (`docs/NEW_NODE_SETUP.md`, Path B, steps 1 to 3 only), or use the
   surviving one. **Don't mint a key or change Render:** the restore replaces the key table,
   so it would delete a new key and bring back the one Render already has. Stop the app so
   nothing writes during the restore: `dc stop hrserv`.
2. Find the newest good dump: look in **both** `nightly/` and `incoming/` on **every** peer,
   because the latest one stays in `incoming/` for an hour or two. Decrypt it on the machine
   that has the private key and copy it over.
3. Restore. This **replaces** both tables, so check that you are on the right node:
   ```bash
   dc exec -T postgres pg_restore -U postgres -d hrserv \
       --clean --if-exists --exit-on-error --single-transaction < latest.dump
   ```
   If it stops with "other objects depend on it", a later migration added something that
   points at these tables. Nothing has changed yet: drop that object, then run it again.
4. Apply every migration, in order, because the restore put the tables back as they were that
   night. Running one twice is harmless.
   ```bash
   cd /opt/hrserv
   for f in migrations/*.sql; do
       dc exec -T postgres psql -U hrserv -d hrserv -v ON_ERROR_STOP=1 < "$f" || break
   done
   ```
5. `dc start hrserv`, check `/healthz`, and send one test upload. If it is refused with
   "Invalid API key", the dump predates that key's SHA-256 (any dump from before
   2026-12-30 16:40 UTC does): this query lists such keys. Mint a replacement with a new
   label and put it on Render (`docs/KEY_ROTATION.md`).
   ```bash
   dc exec -T postgres psql -U hrserv -d hrserv -c \
       "SELECT id FROM api_keys WHERE key_sha256 IS NULL AND revoked_at IS NULL;"
   ```
6. Delete the decrypted dump.
7. On a new primary, do Path B step 5 (monitoring), then **set up its backups**:
   §"After a failover" above. Until then it has none.

If the old key may have leaked, rotate it now, after the restore (`docs/KEY_ROTATION.md`).
Submissions made after the dump may still be in the old primary's database, if its disk survives
(`docs/FAILOVER.md` Step 7). Otherwise they are only in the notification emails.
