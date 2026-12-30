"""A real Postgres primary and its streaming standby, for tests that need both.

They listen only on Unix sockets in their own temporary folder, so they can't
collide with another database or be reached by accident.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PG_TOOLS = ["initdb", "pg_ctl", "pg_basebackup", "psql"]


def _pg_bin() -> Path | None:
    candidates = [Path("/usr/lib/postgresql/16/bin"), Path("/opt/homebrew/opt/postgresql@16/bin")]
    if found := shutil.which("initdb"):
        candidates.append(Path(found).parent)
    return next((c for c in candidates if all((c / t).exists() for t in PG_TOOLS)), None)


def need(ok: object, what: str) -> None:
    if not ok and os.environ.get("CI"):
        pytest.fail(f"CI must have {what}: a skip would hide that failover is untested")
    if not ok:
        pytest.skip(f"needs {what}")


def new_pair_location() -> tuple[Path, Path, int]:
    """Root folder, Postgres tools and port for a new pair."""
    pg_bin = _pg_bin()
    need(pg_bin, "Postgres 16 server tools")
    assert pg_bin is not None
    # A short path: Unix socket names are limited to about 100 characters.
    root = Path(subprocess.check_output(["mktemp", "-d", "/tmp/hrpXXXXXX"], text=True).strip())
    # The port only names the socket file, which is in this pair's own folder.
    return root, pg_bin, 5432


@dataclass
class PostgresPair:
    root: Path
    pg_bin: Path
    port: int

    def seed(self) -> None:
        """Start both, with the schema applied and the standby streaming."""
        self.sock.mkdir()
        self.pg(
            "initdb",
            "-D",
            str(self.root / "primary"),
            "-U",
            "postgres",
            "-A",
            "trust",
            "-E",
            "UTF8",
        )
        self.start("primary", self.port)
        self.sql("primary", "CREATE DATABASE hrserv", db="postgres")
        for migration in sorted((REPO_ROOT / "migrations").glob("*.sql")):
            self.sql("primary", migration.read_text())
        conninfo = f"host={self.sock} port={self.port} user=postgres"
        self.pg(
            "pg_basebackup", "-d", conninfo, "-D", str(self.root / "standby"), "-R", "-c", "fast"
        )
        self.start("standby", self.port + 1)
        self.wait_until("standby", "SELECT status FROM pg_stat_wal_receiver", "streaming")

    def remove(self) -> None:
        self.stop("standby")
        self.stop("primary")
        shutil.rmtree(self.root)

    def dsn(self, node: str) -> str:
        port = self.port if node == "primary" else self.port + 1
        return f"postgresql://postgres@/hrserv?host={self.sock}&port={port}"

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

    def in_recovery(self) -> bool:
        return self.sql("standby", "SELECT pg_is_in_recovery()") == "t"
