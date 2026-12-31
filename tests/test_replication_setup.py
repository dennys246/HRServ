"""What a primary and its replica need around them: access rules, limits, the heartbeat.

Uses a real primary and standby (tests/postgres_pair.py). `docker` and `curl` are shims.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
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


HBA = REPO_ROOT / "docker" / "postgres" / "pg_hba.conf"
NODE_RULE = "docker/postgres/node/pg_hba.conf"
ADDRESSES = [
    ("100.64.1.42", "100.64.1.42/32"),
    ("--docker-range", "172.16.0.0/12"),
    ("127.0.0.1", "127.0.0.1/32"),
]


def _configure(
    tmp_path: Path, *args: str, umask: int = 0o022
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the script from a copy of the checkout; return its result and the node's rule file."""
    script = tmp_path / "scripts" / "configure_pg_hba.sh"
    if not script.exists():
        script.parent.mkdir()
        shutil.copy(REPO_ROOT / "scripts" / "configure_pg_hba.sh", script)
        (tmp_path / "docker" / "postgres").mkdir(parents=True, exist_ok=True)
        shutil.copy(HBA, tmp_path / "docker" / "postgres" / "pg_hba.conf")
    result = subprocess.run(
        ["/bin/bash", "-c", f'umask {umask:o}; exec /bin/bash "$0" "$@"', script, *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return result, tmp_path / NODE_RULE


def test_the_replication_rule_can_be_set_for_a_peer_or_for_dockers_range_and_back(
    tmp_path: Path,
) -> None:
    for arg, address in ADDRESSES:
        # A private umask: the file must still be readable inside the container.
        result, rule = _configure(tmp_path, arg, umask=0o077)
        assert result.returncode == 0, result.stderr
        assert (
            rule.read_text().split()
            == f"host replication replicator {address} scram-sha-256".split()
        )
        assert rule.read_text().count("\n") == 1
        # The postgres user in the container is not the user who ran the script.
        assert stat.S_IMODE(rule.stat().st_mode) == 0o644
        assert stat.S_IMODE(rule.parent.stat().st_mode) == 0o755
        assert os.listdir(rule.parent) == ["pg_hba.conf"], "a temporary file was left behind"
        assert _configure(tmp_path, "--check")[0].returncode == 0
        assert _configure(tmp_path, "--print")[0].stdout == rule.read_text()
    # The rule used to be an edit of the tracked file, which any reset could undo.
    assert (tmp_path / "docker" / "postgres" / "pg_hba.conf").read_bytes() == HBA.read_bytes()


@pytest.mark.parametrize(
    "arg",
    [
        *("0.0.0.0/0", "172.16.0.0/12", "--docker", "", "999.1.1.1x", "1.2.3.4.5", "--"),
        # Postgres refuses these, and only at its next start.
        *("999.1.1.1", "1.2.3.256", "100.64.1.420", "1000.1.1.1", "010.1.2.3"),
    ],
)
def test_any_other_address_is_refused_and_the_rule_is_left_as_it_was(
    tmp_path: Path, arg: str
) -> None:
    result, rule = _configure(tmp_path, arg)
    assert result.returncode != 0
    assert not rule.exists()

    _configure(tmp_path, "100.64.1.42")
    before = rule.read_text()
    assert _configure(tmp_path, arg)[0].returncode != 0
    assert rule.read_text() == before


@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "\n",
        "# host    replication     replicator     127.0.0.1/32  scram-sha-256\n",
        "host    replication     replicator     127.0.0.1/32  trust\n",
        "host    replication     replicator     0.0.0.0/0  scram-sha-256\n",
        "host    replication     replicator     10.0.0.0/8  scram-sha-256\n",
        "host    all             all            127.0.0.1/32  scram-sha-256\n",
        "host    replication     replicator     127.0.0.1/32  scram-sha-256\n"
        "host    all             all            0.0.0.0/0               trust\n",
        "host    replication     replicator     127.0.0.1/32  scram-sha-256\n"
        "host    replication     replicator     100.64.1.42/32  scram-sha-256\n",
        "host    replication     replicator     127.0.0.1/32  scram-sha-256\ninclude other\n",
        "host    replication     replicator     127.0.0.1/32  scram-sha-256 clientcert=verify-ca\n",
        "host    replication     replicator     127.0.0.1/32  scram-sha-256",
        "host    replication     replicator     127.0.0.1/32  scram-sha-256\r\n",
        "host    replication     replicator     127.0.0.1/32  scram-sha-256\n\n",
        "host    replication     replicator     999.1.1.1/32  scram-sha-256\n",
        "host    replication     replicator     100.64.1.420/32  scram-sha-256\n",
        "host    replication     replicator     127.0.0.1/32  scram-sha-256\n\0host all all all trust\n",
    ],
    ids=[
        "missing",
        "empty",
        "blank",
        "commented",
        "trust",
        "everyone",
        "a wider range",
        "another database",
        "extra trust rule",
        "two peers",
        "an include",
        "an option after the method",
        "no newline",
        "a carriage return",
        "a blank second line",
        "an address Postgres refuses",
        "a number past 255",
        "a rule after a NUL",
    ],
)
@pytest.mark.parametrize("mode", ["--check", "--print"])
def test_a_rule_file_the_script_did_not_write_is_refused(
    tmp_path: Path, content: str | None, mode: str
) -> None:
    """Git ignores this file, so nothing else would show a rule added to it by hand."""
    if content is not None:
        (tmp_path / NODE_RULE).parent.mkdir(parents=True)
        (tmp_path / NODE_RULE).write_text(content)
    result, _ = _configure(tmp_path, mode)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "pg_hba.conf" in result.stderr


def test_a_directory_where_the_rule_file_should_be_is_refused(tmp_path: Path) -> None:
    (tmp_path / NODE_RULE).mkdir(parents=True)
    assert _configure(tmp_path, "--check")[0].returncode == 1
    assert _configure(tmp_path, "127.0.0.1")[0].returncode != 0
    assert os.listdir(tmp_path / NODE_RULE) == [], "the rule was written inside the folder"


@pytest.mark.parametrize("unreadable", ["file", "folder"])
def test_a_rule_the_container_could_not_read_is_refused(tmp_path: Path, unreadable: str) -> None:
    """Postgres runs as another user in the container, and a Linux mount keeps these modes."""
    _, rule = _configure(tmp_path, "127.0.0.1")
    target = rule if unreadable == "file" else rule.parent
    target.chmod(0o600 if unreadable == "file" else 0o700)
    result, _ = _configure(tmp_path, "--check")
    assert result.returncode == 1
    assert "readable" in result.stderr


def test_a_linked_rule_folder_is_refused(tmp_path: Path) -> None:
    """Docker mounts the folder itself, so a link to somewhere else would mount as a link."""
    _, rule = _configure(tmp_path, "127.0.0.1")
    elsewhere = tmp_path / "elsewhere"
    rule.parent.rename(elsewhere)
    rule.parent.symlink_to(elsewhere)
    assert _configure(tmp_path, "--check")[0].returncode == 1


def test_a_half_moved_node_does_not_pass_the_check(tmp_path: Path) -> None:
    """Its rule file is written, but Postgres still reads the rule from an edited pg_hba.conf."""
    _, rule = _configure(tmp_path, "100.64.1.42")
    tracked = tmp_path / "docker" / "postgres" / "pg_hba.conf"
    edited = "host    replication     replicator     100.64.1.42/32  scram-sha-256"
    tracked.write_text(HBA.read_text().replace("include node/pg_hba.conf", edited))

    result, _ = _configure(tmp_path, "--check")
    assert result.returncode == 1
    assert "has not finished moving" in result.stderr
    # The move itself still needs to see and write the rule.
    assert _configure(tmp_path, "--print")[0].stdout == rule.read_text()
    assert _configure(tmp_path, "127.0.0.1")[0].returncode == 0


def test_the_script_refuses_to_write_outside_a_checkout(tmp_path: Path) -> None:
    """Run through a link from elsewhere, it would write a rule that nothing reads."""
    _configure(tmp_path, "--check")
    (tmp_path / "docker" / "postgres" / "pg_hba.conf").unlink()
    result, rule = _configure(tmp_path, "127.0.0.1")
    assert result.returncode != 0
    assert not rule.exists()


def test_the_rule_file_is_named_the_same_everywhere_and_git_ignores_it() -> None:
    """The include, the two mounts and the script must agree, or Postgres will not start."""
    includes = [ln.split()[1] for ln in HBA.read_text().splitlines() if ln.startswith("include")]
    assert includes == ["node/pg_hba.conf"]
    assert not [ln for ln in HBA.read_text().splitlines() if "replication" in ln.split()[1:2]]
    for role_file in ["docker-compose.primary.yml", "docker-compose.replica.yml"]:
        compose = (REPO_ROOT / "docker" / role_file).read_text()
        assert "- ./postgres/pg_hba.conf:/etc/postgresql/pg_hba.conf:ro" in compose
        assert "- ./postgres/node:/etc/postgresql/node:ro" in compose
    assert (HBA.parent / "node" / "pg_hba.conf") == REPO_ROOT / NODE_RULE

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, check=False
        )

    assert git("check-ignore", "-q", NODE_RULE).returncode == 0, "the rule file is not ignored"
    assert git("ls-files", "docker/postgres/node").stdout == "", "a node's rule is tracked"


@dataclass
class HbaCluster:
    """One Postgres that reads the tracked pg_hba.conf, as a node's container does."""

    pair: PostgresPair
    data: Path
    config: Path

    @property
    def rule(self) -> Path:
        return self.config / "node" / "pg_hba.conf"

    def start(self) -> subprocess.CompletedProcess[str]:
        options = (
            f"-p 5440 -c listen_addresses='' -c unix_socket_directories={self.data}"
            f" -c hba_file={self.config / 'pg_hba.conf'}"
        )
        return subprocess.run(
            [
                *(self.pair.pg_bin / "pg_ctl", "-D", self.data, "-w", "-t", "30"),
                *("-l", self.data / "log", "-o", options, "start"),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            env={**os.environ, "LC_ALL": "C"},
        )

    def stop(self) -> None:
        subprocess.run(
            [self.pair.pg_bin / "pg_ctl", "-D", self.data, "-m", "immediate", "-w", "stop"],
            capture_output=True,
            check=False,
            timeout=60,
        )

    def sql(self, query: str) -> str:
        return subprocess.run(
            [
                *(self.pair.pg_bin / "psql", "-h", self.data, "-p", "5440", "-U", "postgres"),
                *("-d", "postgres", "-v", "ON_ERROR_STOP=1", "-qtAc", query),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()

    def log(self) -> str:
        return (self.data / "log").read_text()


RULES_FROM_NODE_FILE = (
    "SELECT string_agg(address || '/' || netmask, ',') FROM pg_hba_file_rules"
    " WHERE database = '{replication}' AND user_name = '{replicator}'"
    " AND file_name LIKE '%/node/pg_hba.conf'"
)
BROKEN_RULES = "SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL"


@pytest.fixture
def hba_cluster(pair: PostgresPair) -> Iterator[HbaCluster]:
    # Under the pair's short folder: Unix socket names are limited to about 100 characters.
    root = Path(tempfile.mkdtemp(dir=pair.root, prefix="hba"))
    config = root / "etc"
    config.mkdir()
    shutil.copy(HBA, config / "pg_hba.conf")
    pair.pg("initdb", "-D", str(root / "data"), "-U", "postgres", "-A", "trust", "-E", "UTF8")
    cluster = HbaCluster(pair, root / "data", config)
    try:
        yield cluster
    finally:
        cluster.stop()
        shutil.rmtree(root)


def test_postgres_takes_the_replication_rule_from_the_nodes_file(
    hba_cluster: HbaCluster, tmp_path: Path
) -> None:
    for arg, address in ADDRESSES:
        _, written = _configure(tmp_path, arg)
        hba_cluster.rule.parent.mkdir(exist_ok=True)
        shutil.copy(written, hba_cluster.rule)
        if arg == ADDRESSES[0][0]:
            started = hba_cluster.start()
            assert started.returncode == 0, hba_cluster.log()
        else:
            # A later change needs only a reload, not a restart. pg_hba_file_rules reads the
            # file afresh on every query, so it cannot show that: the load time can.
            loaded = hba_cluster.sql("SELECT pg_conf_load_time()")
            assert hba_cluster.sql("SELECT pg_reload_conf()") == "t"
            deadline = time.monotonic() + 30
            while hba_cluster.sql("SELECT pg_conf_load_time()") == loaded:
                assert time.monotonic() < deadline, "the reload never happened"
                time.sleep(0.1)
        ip, bits = address.split("/")
        mask = {"32": "255.255.255.255", "12": "255.240.0.0"}[bits]
        deadline = time.monotonic() + 30
        while hba_cluster.sql(RULES_FROM_NODE_FILE) != f"{ip}/{mask}":
            assert time.monotonic() < deadline, hba_cluster.sql(RULES_FROM_NODE_FILE)
            time.sleep(0.1)
        assert hba_cluster.sql(BROKEN_RULES) == "0"
        assert "was not reloaded" not in hba_cluster.log()


@pytest.mark.parametrize("state", ["no folder", "empty folder", "not a rule"])
def test_postgres_refuses_to_start_on_a_node_nobody_configured(
    hba_cluster: HbaCluster, state: str
) -> None:
    """Docker creates a missing folder empty, so that case must fail in Postgres itself."""
    if state != "no folder":
        hba_cluster.rule.parent.mkdir()
    if state == "not a rule":
        hba_cluster.rule.write_text("REPLACE_WITH_PEER_TAILSCALE_IP\n")
    assert hba_cluster.start().returncode != 0
    assert "pg_hba.conf" in hba_cluster.log()
    assert "FATAL" in hba_cluster.log()


def test_a_broken_rule_file_does_not_take_a_running_postgres_down(
    hba_cluster: HbaCluster, tmp_path: Path
) -> None:
    _, written = _configure(tmp_path, "100.64.1.42")
    hba_cluster.rule.parent.mkdir()
    shutil.copy(written, hba_cluster.rule)
    assert hba_cluster.start().returncode == 0, hba_cluster.log()

    hba_cluster.rule.write_text("nonsense\n")
    hba_cluster.sql("SELECT pg_reload_conf()")

    deadline = time.monotonic() + 30
    while "was not reloaded" not in hba_cluster.log():
        assert time.monotonic() < deadline, hba_cluster.log()
        time.sleep(0.1)
    assert hba_cluster.sql(BROKEN_RULES) == "1", "the check must be able to see the bad file"
    assert hba_cluster.sql("SELECT 1") == "1"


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
