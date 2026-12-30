# HRServ backup and restore runbook

> **STATUS (2026-12-29): the job is written and tested, but NOT INSTALLED on the
> primary.** Until the setup below is done and a drill is logged, losing the
> primary's disk loses the only database holding the submissions. hrfunc-web also
> emails each one, with the full JSON attached, but that is best-effort: a last
> resort, not a backup.
>
> When the first drill passes, replace this banner with its date.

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

## Setup

### 1. Create the encryption key (once, NOT on a server)

```bash
age-keygen -o hrserv-backup.key     # prints the public key, age1...
```

Store the whole private key file in the password manager **and** in one offline place. Then
delete the file. **Without this key no backup can be restored**, and nobody can recover it.

### 2. On each peer

Create the folder, then let the primary's backup key write to it and do nothing else:

```bash
mkdir -p ~/hrserv-backups/nightly && chmod 700 ~/hrserv-backups ~/hrserv-backups/nightly
```

Add one line to `~/.ssh/authorized_keys` (`rrsync` ships with Debian's and Ubuntu's rsync):

```
command="/usr/bin/rrsync -wo -no-del /home/<operator>/hrserv-backups/nightly",restrict ssh-ed25519 AAAA... hrserv-backup
```

With that line the primary can't read, list or delete backups there, or open a shell. It
could still overwrite a file. Don't add `-no-overwrite` to stop that: it makes the
checksum comparison skip existing files, so a damaged copy would pass.

The peer deletes its own old copies. In the operator's crontab (`crontab -e`):

```
30 4 * * * find $HOME/hrserv-backups/nightly -type f -name 'hrserv-*.dump.age' -mtime +365 -delete
```

### 3. On the primary

```bash
brew install age                                              # Linux: apt install age
ssh-keygen -t ed25519 -N '' -C hrserv-backup -f ~/.ssh/hrserv_backup
```

The key has no passphrase because nobody is there at 03:15; the peers' `rrsync` line is
what limits it. Put its `.pub` in the line above, then accept each peer's host key
once by hand: `ssh -i ~/.ssh/hrserv_backup <peer>`. The connection itself is refused; that is
expected.

Create `~/.hrserv/backup.env` with mode 600:

```bash
AGE_RECIPIENTS="age1..."
# "/" is the folder named in the peer's rrsync line. End each one with a slash.
BACKUP_PEERS="<nearby-peer>:/ <off-site-peer>:/"
BACKUP_SSH_KEY="$HOME/.ssh/hrserv_backup"
BACKUP_PING_URL="https://..."          # docs/MONITORING.md, "Backup heartbeat"
```

Run it once by hand and read the output: `/opt/hrserv/scripts/backup.sh`. Then schedule it:

- **macOS:** `sudo /opt/hrserv/deploy/launchd/install.sh`, then
  `sudo launchctl bootstrap system /Library/LaunchDaemons/com.hrfunc.backup.plist`. Loading it
  starts nothing until 03:15. Log: `/opt/hrserv/logs/launchd-backup.log`.
- **Linux:** in the operator's crontab. The log must be somewhere the operator can write:
  if cron can't open it, the job never starts and says nothing.
  ```
  15 3 * * * /opt/hrserv/scripts/backup.sh >> $HOME/.hrserv/backup.log 2>&1
  ```

Then do the drill.

After a failover, set this up on the new primary and stop it on the old one
(`sudo launchctl bootout system/com.hrfunc.backup`, or remove the cron line).

## Restore drill

Do this before trusting the backups, then every quarter. Use the off-site copy, and a
machine that has the private key: neither the primary nor a peer.

```bash
mkdir -m 700 drill && cd drill
scp <off-site-peer>:hrserv-backups/nightly/<newest file> latest.dump.age
age -d -i hrserv-backup.key -o latest.dump latest.dump.age

docker run --rm -d --name pg-restore-drill -e POSTGRES_PASSWORD=drill \
    -p 127.0.0.1:55433:5432 postgres:16
export PGPASSWORD=drill
until pg_isready -h 127.0.0.1 -p 55433; do sleep 1; done
createdb -h 127.0.0.1 -p 55433 -U postgres drill
pg_restore -h 127.0.0.1 -p 55433 -U postgres -d drill \
    --no-owner --no-privileges --exit-on-error latest.dump
```

On the shared Mac host, use `docker --context colima`.

Run this against both the drill and the primary:

```sql
SELECT count(*), max(id), max(uploaded_at),
       md5(string_agg(md5(content::text), '' ORDER BY id)) FROM hrf_submissions
WHERE uploaded_at <= '<the drill database''s max(uploaded_at)>';
```

Every column must match. Then clean up, because the folder holds submitters' emails in
plain text:

```bash
docker rm -f pg-restore-drill
cd .. && rm -r drill
```

Record the date and result in `docs/drill-log.md` (create it the first time).

## Restore for real

First keep whatever is left of the damaged database, if you can still reach it.

1. Stand up a primary (`docs/NEW_NODE_SETUP.md`, Path B), or use the surviving one. Stop the
   app so nothing writes during the restore: `dc stop hrserv`.
2. Decrypt the newest good dump on the machine that has the private key and copy it over.
3. Restore. This **replaces** both tables, so check that you are on the right node:
   ```bash
   dc exec -T postgres pg_restore -U postgres -d hrserv \
       --clean --if-exists --exit-on-error --single-transaction < latest.dump
   ```
4. `dc start hrserv`, check `/healthz`, and send one test upload.
5. Delete the decrypted dump.

API keys are part of the dump, so the frontend's key keeps working. Mint a new one only if
the old one may have leaked. Submissions made after the dump are only in the notification
emails.
