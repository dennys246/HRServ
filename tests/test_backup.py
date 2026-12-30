"""End-to-end tests of scripts/backup.sh against the test database.

`docker` is replaced by a shim that runs psql and pg_dump against DATABASE_URL;
`ssh` by one that runs the remote command here. age, rsync and pg_restore are real.
Peers are local directories. rrsync and real SSH are only exercised on the hosts.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "backup.sh"
ARCHIVE_SCRIPT = REPO_ROOT / "scripts" / "backup_archive.sh"
PLIST = REPO_ROOT / "deploy" / "launchd" / "com.hrfunc.backup.plist"
TOOLS = ["age", "age-keygen", "pg_dump", "pg_restore", "psql", "rsync"]
RESTORE_DB = "hrserv_restore_test"
PING_URL = "https://ping.invalid/x"

DOCKER_SHIM = r"""#!/bin/bash
case "$1" in
    ps) echo "${SHIM_CONTAINER-abc123}" ;;
    exec)
        tool="$3"; shift 7  # exec ID TOOL -U postgres -d hrserv
        if [[ "$*" == *pg_is_in_recovery* && -n "${SHIM_STANDBY:-}" ]]; then
            echo t; exit
        fi
        if [[ "$tool" == pg_dump && -n "${SHIM_DUMP_FAILS:-}" ]]; then
            echo "half a dump"; exit 1
        fi
        exec "$tool" "$DATABASE_URL" "$@" ;;
    *) exit 64 ;;
esac
"""

SSH_SHIM = r"""#!/bin/bash
echo "$*" >> "$SSH_LOG"
while [[ "$1" == -* ]]; do shift 2; done
[[ "$1" != dead-peer ]] || exit 255
shift
exec /bin/bash -c "$*"
"""

CURL_SHIM = """#!/bin/bash
echo "${@: -1}" >> "$PING_LOG"
"""

# The copy "succeeds", but one byte on the peer differs: same size, same mtime.
CORRUPTING_RSYNC_SHIM = r"""#!/bin/bash
"$REAL_RSYNC" "$@" || exit
case "$*" in
    *--server*|*--dry-run*) ;;
    *)
        dir="${@: -1}"
        for f in "${dir#*:}"*; do
            touch -r "$f" "$f.time"
            printf '\\0' | dd of="$f" bs=1 seek=300 conv=notrunc 2>/dev/null
            touch -r "$f.time" "$f"; rm "$f.time"
        done ;;
esac
"""


@dataclass
class Backup:
    """One sandboxed node: its home, two peers and an age identity."""

    root: Path
    env: dict[str, str]
    identity: Path
    recipient: str

    @property
    def local(self) -> Path:
        return self.root / "home" / ".hrserv" / "backups" / "nightly"

    def peer(self, name: str) -> Path:
        return self.root / name

    def shim(self, name: str, text: str) -> None:
        path = self.root / "bin" / name
        path.write_text(text)
        path.chmod(0o755)

    def configure(self, **settings: str) -> None:
        values = {
            "AGE_RECIPIENTS": self.recipient,
            "BACKUP_PEERS": f"peer-a:{self.peer('a')}/ peer-b:{self.peer('b')}/",
            "BACKUP_PING_URL": PING_URL,
            **settings,
        }
        env_file = self.root / "home" / ".hrserv" / "backup.env"
        env_file.write_text("".join(f'{k}="{v}"\n' for k, v in values.items()))

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(SCRIPT)],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def pings(self) -> list[str]:
        log = Path(self.env["PING_LOG"])
        return log.read_text().splitlines() if log.exists() else []

    def decrypt(self, encrypted: Path) -> Path:
        out = self.root / "restored.dump"
        subprocess.run(["age", "-d", "-i", self.identity, "-o", out, encrypted], check=True)
        return out


@pytest.fixture
def backup(database_url: str, tmp_path: Path) -> Backup:
    missing = [t for t in TOOLS if shutil.which(t) is None]
    if missing and os.environ.get("CI"):
        pytest.fail(f"CI must have {missing}: a skip would hide that backups are untested")
    if missing:
        pytest.skip(f"missing tools: {missing}")

    for name in ("a", "b", "bin", "home/.hrserv"):
        (tmp_path / name).mkdir(parents=True)
    identity = tmp_path / "identity.txt"
    subprocess.run(["age-keygen", "-o", identity], check=True, capture_output=True)
    recipient = subprocess.run(
        ["age-keygen", "-y", identity], check=True, capture_output=True, text=True
    ).stdout.strip()

    env = {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "DATABASE_URL": database_url,
        "PING_LOG": str(tmp_path / "ping.log"),
        "SSH_LOG": str(tmp_path / "ssh.log"),
        "REAL_RSYNC": shutil.which("rsync") or "",
    }
    node = Backup(tmp_path, env, identity, recipient)
    node.shim("docker", DOCKER_SHIM)
    node.shim("ssh", SSH_SHIM)
    node.shim("curl", CURL_SHIM)
    node.configure()
    return node


@pytest.fixture
async def stored_row(pool: asyncpg.Pool) -> str:
    """Store one submission; return a checksum of the whole row."""
    async with pool.acquire() as conn:
        await conn.execute("INSERT INTO api_keys (id, key_sha256) VALUES ('k', 'h')")
        await conn.execute(
            """INSERT INTO hrf_submissions
               (stored_filename, submitter_email, api_key_id, size_bytes, content_sha256, content)
               VALUES ('canary.json', 'canary@example.org', 'k', 2, 'x', '{"canary": [1, 2]}')"""
        )
        checksum: str = await conn.fetchval("SELECT md5(t::text) FROM hrf_submissions t")
    return checksum


@pytest.fixture
async def restore_url(database_url: str) -> AsyncIterator[str]:
    """An empty scratch database next to the test one, dropped afterwards."""
    conn = await asyncpg.connect(database_url)
    try:
        await conn.execute(f"DROP DATABASE IF EXISTS {RESTORE_DB}")
        await conn.execute(f"CREATE DATABASE {RESTORE_DB}")
        yield urlunsplit(urlsplit(database_url)._replace(path=f"/{RESTORE_DB}"))
        await conn.execute(f"DROP DATABASE {RESTORE_DB} WITH (FORCE)")
    finally:
        await conn.close()


async def test_every_copy_is_encrypted_and_restores(
    backup: Backup, stored_row: str, restore_url: str
) -> None:
    result = backup.run()
    assert result.returncode == 0, result.stdout + result.stderr

    [local] = backup.local.glob("hrserv-*.dump.age")
    for peer in ("a", "b"):
        [copy] = backup.peer(peer).iterdir()
        assert copy.name == local.name
        assert copy.read_bytes() == local.read_bytes()
    assert local.read_bytes().startswith(b"age-encryption.org/")
    assert local.stat().st_mode & 0o077 == 0
    assert backup.pings() == [PING_URL]

    dump = backup.decrypt(copy)
    drill = ["pg_restore", "--no-owner", "--no-privileges", "--exit-on-error"]
    subprocess.run([*drill, "-d", restore_url, dump], check=True)
    conn = await asyncpg.connect(restore_url)
    try:
        assert await conn.fetchval("SELECT md5(t::text) FROM hrf_submissions t") == stored_row
    finally:
        await conn.close()


def test_dump_keeps_ownership_for_a_real_restore(backup: Backup, stored_row: str) -> None:
    """Without owners, a restored database would refuse the app role's writes."""
    assert backup.run().returncode == 0
    dump = backup.decrypt(next(backup.local.glob("*.age")))
    sql = subprocess.run(
        ["pg_restore", "-f", "-", dump], check=True, capture_output=True, text=True
    ).stdout
    assert "ALTER TABLE public.hrf_submissions OWNER TO" in sql


def test_one_dead_peer_fails_the_run_but_not_the_other_copy(
    backup: Backup, stored_row: str
) -> None:
    backup.configure(BACKUP_PEERS=f"dead-peer:/x/ peer-b:{backup.peer('b')}/")
    result = backup.run()
    assert result.returncode != 0
    assert "no verified copy on" in result.stdout
    assert len(list(backup.peer("b").iterdir())) == 1
    assert len(list(backup.local.iterdir())) == 1
    assert backup.pings() == [], "a partial backup must not look healthy"


def test_a_corrupted_copy_is_not_reported_as_verified(backup: Backup, stored_row: str) -> None:
    backup.shim("rsync", CORRUPTING_RSYNC_SHIM)
    result = backup.run()
    assert result.returncode != 0
    assert "and verified" not in result.stdout
    assert backup.pings() == []


def test_failed_dump_leaves_nothing_behind(backup: Backup, stored_row: str) -> None:
    result = backup.run(SHIM_DUMP_FAILS="1")
    assert result.returncode != 0
    assert list(backup.local.iterdir()) == []
    assert list(backup.peer("a").iterdir()) == []
    assert backup.pings() == []


def test_stopped_postgres_is_an_error(backup: Backup) -> None:
    result = backup.run(SHIM_CONTAINER="")
    assert result.returncode != 0
    assert "not running" in result.stdout


@pytest.mark.parametrize("setting", ["AGE_RECIPIENTS", "BACKUP_PEERS"])
def test_missing_setting_stops_before_dumping(backup: Backup, setting: str) -> None:
    backup.configure(**{setting: ""})
    result = backup.run()
    assert result.returncode != 0
    assert setting in result.stdout
    assert not backup.local.exists()


@pytest.mark.parametrize(
    "peers",
    ["   ", "backup-a/", "/local/dir/", "a:/,b:/", "a:/x", "a:/ b", "a:/ a:/"],
    ids=["blank", "no-colon", "local-path", "commas", "no-slash", "second-bad", "duplicate"],
)
def test_malformed_peers_stop_before_dumping(backup: Backup, peers: str) -> None:
    """rsync happily "copies" to a local folder when the colon is missing."""
    backup.configure(BACKUP_PEERS=peers)
    result = backup.run()
    assert result.returncode != 0
    assert "BACKUP_PEERS" in result.stdout
    assert not backup.local.exists()
    assert backup.pings() == []


def test_replica_refuses_to_back_up(backup: Backup) -> None:
    """A demoted node must not keep the new primary's heartbeat green."""
    result = backup.run(SHIM_STANDBY="1")
    assert result.returncode != 0
    assert "replica" in result.stdout
    assert backup.pings() == []


async def test_fewer_submissions_than_last_time_raises_the_alarm(
    backup: Backup, stored_row: str, pool: asyncpg.Pool
) -> None:
    assert backup.run().returncode == 0
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM hrf_submissions")
    for _ in range(2):  # it must not accept the lower count by itself
        result = backup.run()
        assert result.returncode != 0
        assert "down from 1" in result.stdout
    assert len(backup.pings()) == 1
    (backup.local / "last-good-count").unlink()
    assert backup.run().returncode == 0


def test_every_recipient_can_decrypt(backup: Backup, stored_row: str) -> None:
    first, second = backup.recipient, backup.root / "second.txt"
    subprocess.run(["age-keygen", "-o", second], check=True, capture_output=True)
    other = subprocess.run(
        ["age-keygen", "-y", second], check=True, capture_output=True, text=True
    ).stdout.strip()
    backup.configure(AGE_RECIPIENTS=f"{first},{other}")
    assert backup.run().returncode == 0
    encrypted = next(backup.local.glob("*.age"))
    backup.decrypt(encrypted)
    backup.identity = second
    backup.decrypt(encrypted)


def test_uses_only_the_configured_ssh_key(backup: Backup, stored_row: str) -> None:
    backup.configure(BACKUP_SSH_KEY="/keys/backup")
    assert backup.run().returncode == 0
    calls = Path(backup.env["SSH_LOG"]).read_text().splitlines()
    assert len(calls) == 4  # copy and verify, for each of two peers
    assert all("BatchMode=yes" in c and "IdentitiesOnly=yes -i /keys/backup" in c for c in calls)


def test_missing_heartbeat_is_called_out(backup: Backup, stored_row: str) -> None:
    backup.configure(BACKUP_PING_URL="")
    result = backup.run()
    assert result.returncode == 0
    assert "BACKUP_PING_URL is not set" in result.stdout


def test_prunes_only_its_own_old_local_copies(backup: Backup, stored_row: str) -> None:
    backup.local.mkdir(parents=True)
    (backup.local / "archive").mkdir()
    old, stale_partial, recent, unrelated, archived = (
        "hrserv-mini-20260101T000000Z.dump.age",
        ".hrserv-mini-20260101T000000Z.dump.age.partial",
        "hrserv-mini-20260201T000000Z.dump.age",
        "keep-me.dump",
        "archive/hrserv-mini-20250101T000000Z.dump.age",
    )
    ages = {old: 40, stale_partial: 40, recent: 10, unrelated: 400, archived: 400}
    for name, days in ages.items():
        path = backup.local / name
        path.touch()
        os.utime(path, (time.time() - days * 86400,) * 2)
    assert backup.run().returncode == 0
    left = {name for name in ages if (backup.local / name).exists()}
    assert left == {recent, unrelated, archived}


def test_script_names_the_colima_engine() -> None:
    text = SCRIPT.read_text()
    assert 'export DOCKER_HOST="unix://$HOME/.colima/default/docker.sock"' in text
    assert "context use" not in text


def test_plist_schedules_the_script_without_running_it_at_load() -> None:
    plist = plistlib.loads(PLIST.read_bytes())
    assert plist["Label"] == PLIST.stem
    assert plist["ProgramArguments"] == ["/opt/hrserv/scripts/backup.sh"]
    assert SCRIPT.stat().st_mode & 0o111
    assert plist["StartCalendarInterval"] == {"Hour": 3, "Minute": 15}
    assert "RunAtLoad" not in plist and "KeepAlive" not in plist
    # The placeholders install.sh renders.
    assert plist["UserName"] == "REPLACE_WITH_OPERATOR_USER"
    assert plist["EnvironmentVariables"]["HOME"] == "/Users/REPLACE_WITH_OPERATOR_USER"
    assert "/opt/homebrew/bin" in plist["EnvironmentVariables"]["PATH"]


def test_installer_adds_the_job_only_where_backups_are_configured() -> None:
    text = (REPO_ROOT / "deploy" / "launchd" / "install.sh").read_text()
    guard = text.index('if [[ -f "$OPERATOR_HOME/.hrserv/backup.env" ]]')
    assert guard < text.index("DAEMONS+=(com.hrfunc.backup)") < text.index("for name in")
    assert "com.hrfunc.backup" not in text.split("DAEMONS=(")[1].split(")")[0]


def archive(root: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(ARCHIVE_SCRIPT), str(root)],
        env={"PATH": os.environ["PATH"], "SETTLE_MINUTES": "0", **env},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


@pytest.fixture
def peer_root(tmp_path: Path) -> Path:
    (tmp_path / "incoming").mkdir()
    (tmp_path / "nightly").mkdir()
    return tmp_path


def test_archive_moves_backups_out_of_the_primarys_reach(peer_root: Path) -> None:
    name = "hrserv-mini-20260101T000000Z.dump.age"
    incoming = peer_root / "incoming" / name
    incoming.write_text("good")
    os.utime(incoming, (0, 0))  # a backdated file must not be pruned as ancient
    assert archive(peer_root, KEEP_NEWEST="0").returncode == 0
    assert (peer_root / "nightly" / name).read_text() == "good"
    assert not incoming.exists()

    incoming.write_text("overwritten by an intruder")
    assert archive(peer_root).returncode == 0
    assert (peer_root / "nightly" / name).read_text() == "good"


def test_archive_leaves_a_copy_that_just_arrived(peer_root: Path) -> None:
    """The primary is still comparing checksums with it."""
    incoming = peer_root / "incoming" / "hrserv-mini-20260101T000000Z.dump.age"
    incoming.touch()
    assert archive(peer_root, SETTLE_MINUTES="60").returncode == 0
    assert incoming.exists()


def test_archive_never_prunes_the_newest_copies(peer_root: Path) -> None:
    """If backups stopped a year ago, the last ones are all there is."""
    nightly = peer_root / "nightly"
    names = [f"hrserv-mini-2025010{d}T000000Z.dump.age" for d in range(1, 6)]
    for age_rank, name in enumerate(reversed(names)):
        (nightly / name).touch()
        os.utime(nightly / name, (time.time() - (400 + age_rank) * 86400,) * 2)
    assert archive(peer_root, KEEP_NEWEST="2").returncode == 0
    assert sorted(p.name for p in nightly.iterdir()) == names[-2:]


def test_archive_keeps_everything_within_the_retention_period(peer_root: Path) -> None:
    names = {f"hrserv-mini-2025010{d}T000000Z.dump.age" for d in range(1, 6)}
    for name in names:
        (peer_root / "nightly" / name).touch()
    assert archive(peer_root, KEEP_NEWEST="1").returncode == 0
    assert {p.name for p in (peer_root / "nightly").iterdir()} == names


def test_archive_fails_on_a_wrong_folder(tmp_path: Path) -> None:
    assert archive(tmp_path).returncode != 0
