"""What a primary and its replica need around them: access rules, limits, the heartbeat.

Uses a real primary and standby (tests/postgres_pair.py). `docker` and `curl` are shims.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.postgres_pair import PostgresPair, new_pair_location

REPO_ROOT = Path(__file__).resolve().parent.parent
PING_URL = "https://ping.invalid/replica"

DOCKER_SHIM = r"""#!/bin/bash
case "$1" in
    ps) echo "${SHIM_CONTAINER-abc123}" ;;
    exec) shift 3; exec "$PG_BIN/psql" -h "$SOCK" -p "$NODE_PORT" "$@" ;;
    *) exit 64 ;;
esac
"""
CURL_SHIM = """#!/bin/bash
[[ -z "${SHIM_CURL_FAILS:-}" ]] || exit 22
echo "${@: -1}" >> "$PING_LOG"
"""


@pytest.fixture(scope="module")
def pair() -> Iterator[PostgresPair]:
    p = PostgresPair(*new_pair_location())
    try:
        p.seed()
        yield p
    finally:
        p.remove()


@dataclass
class Check:
    pair: PostgresPair
    home: Path
    env: dict[str, str] = field(default_factory=dict)

    def run(self, node: str = "standby", **env: str) -> subprocess.CompletedProcess[str]:
        port = self.pair.port + (node == "standby")
        return subprocess.run(
            ["/bin/bash", REPO_ROOT / "scripts" / "check_replica.sh"],
            env={**self.env, "NODE_PORT": str(port), **env},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def pings(self) -> list[str]:
        log = self.home / "ping.log"
        return log.read_text().split() if log.exists() else []

    def assert_refused(self, result: subprocess.CompletedProcess[str], reason: str) -> None:
        assert result.returncode != 0
        assert reason in result.stdout
        assert self.pings() == [], "a stale replica must not look healthy"


@pytest.fixture
def check(pair: PostgresPair, tmp_path: Path) -> Check:
    (tmp_path / ".hrserv").mkdir()
    (tmp_path / ".hrserv" / "replica.env").write_text(f"REPLICA_PING_URL={PING_URL}\n")
    (tmp_path / "bin").mkdir()
    for name, body in {"docker": DOCKER_SHIM, "curl": CURL_SHIM}.items():
        shim = tmp_path / "bin" / name
        shim.write_text(body)
        shim.chmod(0o755)
    return Check(
        pair,
        tmp_path,
        {
            "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "PG_BIN": str(pair.pg_bin),
            "SOCK": str(pair.sock),
            "PING_LOG": str(tmp_path / "ping.log"),
        },
    )


def test_a_replica_that_keeps_up_sends_the_heartbeat_silently(check: Check) -> None:
    result = check.run()
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert check.pings() == [PING_URL]


def test_a_primary_does_not_pass_for_a_replica(check: Check) -> None:
    check.assert_refused(check.run(node="primary"), "not a standby")


def test_paused_replay_is_reported(check: Check, pair: PostgresPair) -> None:
    pair.sql("standby", "SELECT pg_wal_replay_pause()")
    try:
        pair.wait_until("standby", "SELECT pg_get_wal_replay_pause_state()", "paused")
        check.assert_refused(check.run(), "paused")
    finally:
        pair.sql("standby", "SELECT pg_wal_replay_resume()")


def test_changes_that_arrive_but_are_not_applied_are_reported(
    check: Check, pair: PostgresPair
) -> None:
    """Only a few bytes behind, and still connected: it must be judged by age, not size."""
    pair.sql("standby", "ALTER SYSTEM SET recovery_min_apply_delay = '1h'")
    pair.sql("standby", "SELECT pg_reload_conf()")
    pair.wait_until("standby", "SHOW recovery_min_apply_delay", "1h")
    try:
        pair.sql("primary", "INSERT INTO api_keys (id, key_sha256) VALUES ('late', 'late')")
        pair.wait_until(
            "standby", "SELECT pg_last_wal_receive_lsn() > pg_last_wal_replay_lsn()", "t"
        )
        time.sleep(1.1)
        check.assert_refused(check.run(REPLICA_STALLED_SECS="1"), "not being applied")
    finally:
        pair.sql("standby", "ALTER SYSTEM RESET recovery_min_apply_delay")
        pair.sql("standby", "SELECT pg_reload_conf()")
        pair.wait_until("standby", "SELECT count(*) FROM api_keys WHERE id = 'late'", "1")


def test_a_primary_that_goes_silent_is_reported(check: Check, pair: PostgresPair) -> None:
    """The connection still looks open, as it does when the network drops packets."""
    sender = int(pair.sql("primary", "SELECT pid FROM pg_stat_replication"))
    os.kill(sender, signal.SIGSTOP)
    try:
        time.sleep(1.5)
        check.assert_refused(check.run(REPLICA_SILENT_SECS="1"), "gone silent")
    finally:
        os.kill(sender, signal.SIGCONT)


def test_no_container_or_database_is_reported(check: Check) -> None:
    check.assert_refused(check.run(SHIM_CONTAINER=""), "not running")
    check.assert_refused(check.run(NODE_PORT="1"), "cannot query Postgres")


def test_a_failed_heartbeat_request_is_reported(check: Check) -> None:
    check.assert_refused(check.run(SHIM_CURL_FAILS="1"), "heartbeat request failed")


def test_a_missing_url_is_reported(check: Check) -> None:
    (check.home / ".hrserv" / "replica.env").write_text("")
    check.assert_refused(check.run(), "REPLICA_PING_URL is not set")


def test_losing_the_primary_is_reported(check: Check, pair: PostgresPair) -> None:
    # Last user of the module's pair: it stops the primary for good.
    pair.fence()
    check.assert_refused(check.run(), "not connected to the primary")


def _configure(tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    hba = tmp_path / "docker" / "postgres" / "pg_hba.conf"
    if not hba.exists():
        hba.parent.mkdir(parents=True)
        (tmp_path / "scripts").mkdir()
        shutil.copy(REPO_ROOT / "scripts" / "configure_pg_hba.sh", tmp_path / "scripts")
        shutil.copy(REPO_ROOT / "docker" / "postgres" / "pg_hba.conf", hba)
    script = tmp_path / "scripts" / "configure_pg_hba.sh"
    result = subprocess.run(
        ["/bin/bash", script, *args], capture_output=True, text=True, check=False, timeout=10
    )
    return result, hba


def _replication_rules(hba: Path) -> list[str]:
    lines = [ln.split() for ln in hba.read_text().splitlines() if not ln.startswith("#")]
    return [f"{ln[2]} {ln[3]} {ln[4]}" for ln in lines if ln[1:2] == ["replication"]]


def test_the_pg_hba_template_is_unchanged_while_nodes_edit_it_in_place() -> None:
    """Each node's replication rule is an uncommitted edit of this tracked file, so a commit
    that changes it stops the next pull on every node. Fix docs/FOLLOWUPS.md "A git operation
    on a node can lose its `pg_hba.conf` rule" first, then delete this test."""
    hba = REPO_ROOT / "docker" / "postgres" / "pg_hba.conf"
    assert hashlib.sha256(hba.read_bytes()).hexdigest() == (
        "5908e386b7ebe4c4d1420574f4c0d64706f6fa6fec357cb5ff43d657dcd26a6d"
    )


def test_pg_hba_can_be_set_for_a_peer_or_for_dockers_range_and_back(tmp_path: Path) -> None:
    before = (REPO_ROOT / "docker" / "postgres" / "pg_hba.conf").read_text().splitlines()
    for arg, address in [
        ("100.64.1.42", "100.64.1.42/32"),
        ("--docker-range", "172.16.0.0/12"),
        ("127.0.0.1", "127.0.0.1/32"),
    ]:
        result, hba = _configure(tmp_path, arg)
        assert result.returncode == 0, result.stderr
        assert _replication_rules(hba) == [f"replicator {address} scram-sha-256"]
        changed = [a for a, b in zip(before, hba.read_text().splitlines(), strict=True) if a != b]
        assert len(changed) == 1, "only the replication line may change"


@pytest.mark.parametrize("arg", ["0.0.0.0/0", "172.16.0.0/12", "--docker", "", "999.1.1.1x"])
def test_pg_hba_refuses_any_other_address(tmp_path: Path, arg: str) -> None:
    result, hba = _configure(tmp_path, arg)
    assert result.returncode != 0
    assert "REPLACE_WITH_PEER" in _replication_rules(hba)[0]


@pytest.mark.parametrize("conf", ["primary.conf", "replica.conf"])
def test_an_absent_replica_cannot_fill_the_disk(pair: PostgresPair, conf: str) -> None:
    """A replication slot keeps every change for its replica. Asked of Postgres itself,
    so that a typo in the file fails too."""
    limit = subprocess.run(
        [
            *(pair.pg_bin / "postgres", "-C", "max_slot_wal_keep_size"),
            *("-D", pair.root / "primary"),
            *("-c", f"config_file={REPO_ROOT / 'docker' / 'postgres' / conf}"),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    ).stdout.strip()
    assert limit == "4096", "in MB; -1 means no limit"


def test_every_node_and_command_names_the_same_exact_postgres() -> None:
    """The primary and its replica share data files, so a floating tag would let a rebuild
    or a new node run another version, or another libc that sorts text differently."""
    files = [*(REPO_ROOT / "docker").glob("*.yml"), *(REPO_ROOT / "docs").glob("*.md")]
    files.append(REPO_ROOT / ".github" / "workflows" / "ci.yml")
    history = {"PHASE_2A_HRSERV1_SETUP.md", "SHADOW_WINDOW.md"}
    found = {
        (f.name, tag)
        for f in files
        if f.name not in history
        for tag in re.findall(r"\bpostgres:(16[\w.-]*)", f.read_text(encoding="utf-8"))
    }
    assert {"docker-compose.primary.yml", "docker-compose.replica.yml"} <= {n for n, _ in found}
    tags = {tag for _, tag in found}
    assert len(tags) == 1, sorted(found)
    assert re.fullmatch(r"16\.\d+-[a-z]+", tags.pop())
