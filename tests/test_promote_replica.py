"""Tests of scripts/promote_replica.sh against a real primary and streaming standby.

Two throwaway Postgres clusters run locally. `docker` is replaced by a shim that
sends the script's psql calls to the standby and plays the hrserv container: like
the real one, it takes its role from NODE_ROLE in docker/.env, and only when
recreated. `docker compose config` tests at the end check the real compose files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PG_TOOLS = ["initdb", "pg_ctl", "pg_basebackup", "psql"]

DOCKER_SHIM = r"""#!/bin/bash
echo "$*" >> "$SHIM_DIR/docker.log"
[[ "$1" == compose ]] || exit 64
shift
while [[ "$1" == -f ]]; do file="$2"; shift 2; done
case "$*" in
    "exec -T postgres psql "*)
        shift 4  # exec -T postgres psql
        [[ -z "${SHIM_SQL_FAILS:-}" || "$*" != *"$SHIM_SQL_FAILS"* ]] || exit 1
        exec "$PG_BIN/psql" -h "$SHIM_DIR/sock" -p "$STANDBY_PORT" "$@" ;;
    "exec -T hrserv python "*)
        cat "$SHIM_DIR/app_role" ;;
    "up -d --no-deps hrserv")
        [[ -z "${SHIM_UP_FAILS:-}" ]] || exit 1
        # Compose: the shell wins over .env, and the file's default comes last.
        role="${NODE_ROLE:-$(sed -n 's/^NODE_ROLE=//p' "$(dirname "$file")/.env" | tail -1)}"
        echo "${role:-replica}" > "$SHIM_DIR/app_role" ;;
    *) exit 65 ;;
esac
"""


def _pg_bin() -> Path | None:
    candidates = [Path("/usr/lib/postgresql/16/bin"), Path("/opt/homebrew/opt/postgresql@16/bin")]
    if found := shutil.which("initdb"):
        candidates.append(Path(found).parent)
    return next((c for c in candidates if all((c / t).exists() for t in PG_TOOLS)), None)


def _need(ok: object, what: str) -> None:
    if not ok and os.environ.get("CI"):
        pytest.fail(f"CI must have {what}: a skip would hide that failover is untested")
    if not ok:
        pytest.skip(f"needs {what}")


@dataclass
class Pair:
    """A primary and its standby, plus a sandboxed checkout of the script."""

    root: Path
    pg_bin: Path
    port: int
    env: dict[str, str] = field(default_factory=dict)

    @property
    def dotenv(self) -> Path:
        return self.root / "repo" / "docker" / ".env"

    def pg(self, tool: str, *args: str) -> None:
        # macOS refuses to start Postgres without an explicit locale.
        env = {**os.environ, "LC_ALL": "C"}
        subprocess.run(
            [self.pg_bin / tool, *args], check=True, capture_output=True, timeout=60, env=env
        )

    def start(self, node: str, port: int) -> None:
        options = f"-p {port} -c listen_addresses='' -c unix_socket_directories={self.sock}"
        log = str(self.root / f"{node}.log")
        self.pg("pg_ctl", "-D", str(self.root / node), "-w", "-l", log, "-o", options, "start")

    @property
    def sock(self) -> Path:
        return self.root / "sock"

    def stop(self, node: str) -> None:
        subprocess.run(
            [self.pg_bin / "pg_ctl", "-D", self.root / node, "-m", "fast", "-w", "stop"],
            capture_output=True,
            check=False,
            timeout=60,
        )

    def sql(self, node: str, query: str, db: str = "hrserv") -> str:
        port = self.port if node == "primary" else self.port + 1
        where = ["-h", self.sock, "-p", str(port), "-U", "postgres", "-d", db]
        return subprocess.run(
            [self.pg_bin / "psql", *where, "-v", "ON_ERROR_STOP=1", "-qtAc", query],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()

    def wait_until(self, node: str, query: str, expected: str) -> None:
        deadline = time.monotonic() + 30
        while self.sql(node, query) != expected:
            assert time.monotonic() < deadline, f"{query} never became {expected}"
            time.sleep(0.1)

    def fence(self) -> None:
        self.stop("primary")
        self.wait_until("standby", "SELECT count(*) FROM pg_stat_wal_receiver", "0")

    def promote(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", self.root / "repo" / "scripts" / "promote_replica.sh", *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def in_recovery(self) -> bool:
        return self.sql("standby", "SELECT pg_is_in_recovery()") == "t"

    def app_role(self) -> str:
        return (self.root / "app_role").read_text().strip()


@pytest.fixture
def pair(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Pair]:
    pg_bin = _pg_bin()
    _need(pg_bin, "Postgres 16 server tools")
    assert pg_bin is not None
    # A short path: Unix socket names are limited to about 100 characters.
    root = Path(subprocess.check_output(["mktemp", "-d", "/tmp/hrpXXXXXX"], text=True).strip())
    # The port only names the socket file, which is in this test's own folder.
    p = Pair(root, pg_bin, port=5432)
    try:
        for d in ("sock", "bin", "repo/docker", "repo/scripts"):
            (root / d).mkdir(parents=True)
        shutil.copy(REPO_ROOT / "scripts" / "promote_replica.sh", root / "repo" / "scripts")
        p.dotenv.write_text("POSTGRES_PASSWORD=a=b$c\n# NODE_ROLE=comment\nTUNNEL_TOKEN=t\n")
        p.dotenv.chmod(0o600)
        (root / "app_role").write_text("replica\n")
        shim = root / "bin" / "docker"
        shim.write_text(DOCKER_SHIM)
        shim.chmod(0o755)
        p.env = {
            "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
            "HOME": str(root),
            "SHIM_DIR": str(root),
            "PG_BIN": str(pg_bin),
            "STANDBY_PORT": str(p.port + 1),
            "ROLE_WAIT_SECS": "3",
        }

        p.pg("initdb", "-D", str(root / "primary"), "-U", "postgres", "-A", "trust", "-E", "UTF8")
        p.start("primary", p.port)
        p.sql("primary", "CREATE DATABASE hrserv", db="postgres")
        for migration in sorted((REPO_ROOT / "migrations").glob("*.sql")):
            p.sql("primary", migration.read_text())
        conninfo = f"host={p.sock} port={p.port} user=postgres"
        p.pg("pg_basebackup", "-d", conninfo, "-D", str(root / "standby"), "-R", "-c", "fast")
        p.start("standby", p.port + 1)
        p.wait_until("standby", "SELECT status FROM pg_stat_wal_receiver", "streaming")
        p.sql(
            "primary",
            """INSERT INTO hrf_submissions (stored_filename, size_bytes, content_sha256, content)
               VALUES ('last.json', 2, 'x', '{}')""",
        )
        p.wait_until("standby", "SELECT count(*) FROM hrf_submissions", "1")
        yield p
    finally:
        p.stop("standby")
        p.stop("primary")
        shutil.rmtree(root)


def test_promotes_and_keeps_every_submission(pair: Pair) -> None:
    pair.fence()
    result = pair.promote("--confirm")
    assert result.returncode == 0, result.stdout + result.stderr

    assert not pair.in_recovery()
    assert pair.app_role() == "primary"
    pair.sql(
        "standby",
        """INSERT INTO hrf_submissions (stored_filename, size_bytes, content_sha256, content)
           VALUES ('after.json', 2, 'x', '{}')""",
    )
    stored = pair.sql("standby", "SELECT string_agg(stored_filename, ',') FROM hrf_submissions")
    assert stored == "last.json,after.json"


def test_role_is_saved_in_dotenv_without_disturbing_it(pair: Pair) -> None:
    """The boot chain reads docker/.env, so this is what survives a reboot."""
    pair.dotenv.write_text(pair.dotenv.read_text() + "NODE_ROLE=replica\n")
    pair.fence()
    assert pair.promote("--confirm").returncode == 0
    assert pair.dotenv.read_text() == (
        "POSTGRES_PASSWORD=a=b$c\n# NODE_ROLE=comment\nTUNNEL_TOKEN=t\nNODE_ROLE=primary\n"
    )
    assert pair.dotenv.stat().st_mode & 0o777 == 0o600
    assert [f.name for f in pair.dotenv.parent.iterdir()] == [".env"], "left a temporary copy"


def test_refuses_while_the_old_primary_is_still_streaming(pair: Pair) -> None:
    result = pair.promote("--confirm")
    assert result.returncode != 0
    assert "not fenced" in result.stderr
    assert pair.in_recovery()
    assert pair.app_role() == "replica"
    assert "NODE_ROLE=primary" not in pair.dotenv.read_text()


def test_without_confirm_only_checks(pair: Pair) -> None:
    pair.fence()
    before = pair.dotenv.read_text()
    result = pair.promote()
    assert result.returncode == 0
    assert "id 1," in result.stdout, "the operator must see what would be kept"
    assert "Nothing was changed" in result.stdout
    assert pair.in_recovery()
    assert pair.dotenv.read_text() == before
    assert "up -d" not in (pair.root / "docker.log").read_text()


def test_a_failed_run_can_be_repeated(pair: Pair) -> None:
    pair.fence()
    assert pair.promote("--confirm", SHIM_UP_FAILS="1").returncode != 0
    assert not pair.in_recovery()
    assert pair.app_role() == "replica"

    result = pair.promote("--confirm")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Continuing from there" in result.stdout
    assert pair.app_role() == "primary"


def test_refuses_on_a_node_that_is_already_primary(pair: Pair) -> None:
    pair.fence()
    assert pair.promote("--confirm").returncode == 0
    result = pair.promote("--confirm")
    assert result.returncode != 0
    assert "already the primary" in result.stderr


def test_refuses_a_database_that_was_never_a_standby(pair: Pair) -> None:
    """A replica stack started on an empty volume must not begin taking uploads."""
    result = pair.promote("--confirm", STANDBY_PORT=str(pair.port))
    assert result.returncode != 0
    assert "not a replica" in result.stderr
    assert pair.app_role() == "replica"


def test_refuses_a_stale_copy_from_an_earlier_failover(pair: Pair) -> None:
    """It lost its standby.signal, so Postgres accepts writes, but nobody promoted it."""
    pair.fence()
    pair.sql("standby", "SELECT pg_promote(true, 30)")
    result = pair.promote("--confirm")
    assert result.returncode != 0
    assert "not a replica" in result.stderr
    assert pair.app_role() == "replica"


@pytest.mark.parametrize("query", ["pg_stat_wal_receiver", "last_xact", "hrf_submissions"])
def test_a_check_that_cannot_run_stops_the_promotion(pair: Pair, query: str) -> None:
    pair.fence()
    result = pair.promote("--confirm", SHIM_SQL_FAILS=query)
    assert result.returncode != 0
    assert "ABORT: cannot" in result.stderr
    assert pair.in_recovery()


def test_refuses_to_run_as_root(pair: Pair) -> None:
    fake_id = pair.root / "bin" / "id"
    fake_id.write_text("#!/bin/bash\necho 0\n")
    fake_id.chmod(0o755)
    pair.fence()
    result = pair.promote("--confirm")
    assert result.returncode != 0
    assert "without sudo" in result.stderr
    assert pair.in_recovery()


def test_a_role_left_in_the_shell_cannot_override_the_promotion(pair: Pair) -> None:
    pair.fence()
    assert pair.promote("--confirm", NODE_ROLE="replica").returncode == 0
    assert pair.app_role() == "primary"


def test_fails_if_hrserv_does_not_become_primary(pair: Pair) -> None:
    pair.fence()
    shim = pair.root / "bin" / "docker"
    shim.write_text(shim.read_text().replace('echo "${role:-replica}" >', "true >>"))
    result = pair.promote("--confirm", ROLE_WAIT_SECS="1")
    assert result.returncode != 0
    assert "does not report itself as primary" in result.stderr


def _compose_config(role_file: str, tmp_path: Path, dotenv: str = "") -> dict[str, object]:
    _need(shutil.which("docker"), "docker compose")
    env_file = tmp_path / ".env"
    names = ["POSTGRES_PASSWORD", "HRSERV_DB_PASSWORD", "REPLICATOR_PASSWORD", "TUNNEL_TOKEN"]
    names += ["TAILSCALE_IP", "PRIMARY_TAILSCALE_IP", "REPLICA_TAILSCALE_IP"]
    env_file.write_text("".join(f"{n}=127.0.0.1\n" for n in names) + dotenv)
    env = {k: v for k, v in os.environ.items() if k != "NODE_ROLE"}
    files = ["--env-file", env_file, "-f", REPO_ROOT / "docker" / role_file]
    out = subprocess.run(
        ["docker", "compose", *files, "config", "--format", "json"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    ).stdout
    config: dict[str, object] = json.loads(out)
    return config


@pytest.mark.parametrize(
    ("role_file", "dotenv", "expected"),
    [
        ("docker-compose.replica.yml", "", "replica"),
        ("docker-compose.replica.yml", "NODE_ROLE=primary\n", "primary"),
        # A stray role in .env must not stop the primary from taking uploads.
        ("docker-compose.primary.yml", "NODE_ROLE=replica\n", "primary"),
    ],
)
def test_compose_takes_a_replicas_role_from_dotenv(
    tmp_path: Path, role_file: str, dotenv: str, expected: str
) -> None:
    config = _compose_config(role_file, tmp_path, dotenv)
    assert config["services"]["hrserv"]["environment"]["NODE_ROLE"] == expected  # type: ignore[index]


def test_linux_boot_unit_has_no_default_role_file() -> None:
    """A replica that boots the primary file comes up on another, stale or empty,
    data volume and looks healthy. So the unit must name a file per machine, and
    fail if nobody did."""
    unit = (REPO_ROOT / "deploy" / "hrserv.service").read_text()
    code = "\n".join(ln for ln in unit.splitlines() if not ln.startswith("#"))
    assert code.count("-f /opt/hrserv/docker/${COMPOSE_ROLE_FILE}") == 3
    assert "docker-compose." not in code


def test_steps_the_script_names_exist_in_the_runbook() -> None:
    """The script sends an operator to numbered steps in the middle of an outage."""
    runbook = (REPO_ROOT / "docs" / "FAILOVER.md").read_text(encoding="utf-8")
    script = (REPO_ROOT / "scripts" / "promote_replica.sh").read_text(encoding="utf-8")
    headings = dict(re.findall(r"^## Step (\d+): (.+)$", runbook, re.MULTILINE))
    topics = {"1": "fence", "3": "route", "4": "test upload", "5": "reboot"}
    topics |= {"6": "backup", "7": "rebuild"}
    assert set(re.findall(r"Step (\d+)", script)) == set(topics)
    for number, topic in topics.items():
        assert topic in headings[number], f"Step {number} is now {headings[number]!r}"
