"""Static validation of the macOS (launchd) boot-chain deploy artifacts.

These artifacts can't be exercised in CI — they need a macOS host with
Colima and a reboot. What CI *can* promise, and what these tests pin down:
the plists parse and reference boot scripts that exist in the repo, the
scripts are syntactically valid bash with the invariants the runbook
documents (bounded waits, correct compose files), and the macOS compose
override actually overrides the tailnet-IP port bind that cannot work under
Colima. The deliberate-reboot drill in deploy/launchd/README.md is the real
integration test. Two tests here are for every node: both role compose files
cap every service's log, and both pin one cloudflared version.
"""

from __future__ import annotations

import plistlib
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHD_DIR = REPO_ROOT / "deploy" / "launchd"
MACOS_OVERRIDE = REPO_ROOT / "docker" / "docker-compose.macos.yml"

PLIST_NAMES = ["com.hrfunc.colima.plist", "com.hrfunc.hrserv.plist"]
# Each daemon must run ITS script — a crossed wiring would pass every other
# structural check while booting the wrong thing.
PLIST_SCRIPT = {
    "com.hrfunc.colima.plist": "colima-up.sh",
    "com.hrfunc.hrserv.plist": "hrserv-up.sh",
}
SCRIPT_PATHS = [
    LAUNCHD_DIR / "bin" / "colima-up.sh",
    LAUNCHD_DIR / "bin" / "hrserv-up.sh",
    LAUNCHD_DIR / "install.sh",
]


def _load_plist(name: str) -> dict[str, Any]:
    with (LAUNCHD_DIR / name).open("rb") as f:
        data: dict[str, Any] = plistlib.load(f)
    return data


def test_expected_artifacts_exist() -> None:
    for name in PLIST_NAMES:
        assert (LAUNCHD_DIR / name).is_file(), f"missing {name}"
    for script in SCRIPT_PATHS:
        assert script.is_file(), f"missing {script}"
    assert MACOS_OVERRIDE.is_file()


@pytest.mark.parametrize("name", PLIST_NAMES)
def test_plist_parses_with_daemon_invariants(name: str) -> None:
    plist = _load_plist(name)

    # Label must match the filename — launchctl addresses daemons by label.
    assert plist["Label"] == name.removesuffix(".plist")

    # Boot-time activation is the whole point of the chain.
    assert plist["RunAtLoad"] is True

    # Repo copies keep the placeholder; install.sh renders the real user.
    assert plist["UserName"] == "REPLACE_WITH_OPERATOR_USER"
    env = plist["EnvironmentVariables"]
    assert env["HOME"] == "/Users/REPLACE_WITH_OPERATOR_USER"
    # Colima + docker CLI are Homebrew-installed; PATH must reach them.
    assert "/opt/homebrew/bin" in env["PATH"]

    # Logs must land somewhere an operator will find them (runbook greps
    # these paths).
    for key in ("StandardOutPath", "StandardErrorPath"):
        assert plist[key].startswith("/opt/hrserv/logs/"), f"{key} outside /opt/hrserv/logs"


@pytest.mark.parametrize("name", PLIST_NAMES)
def test_plist_program_is_a_repo_script(name: str) -> None:
    plist = _load_plist(name)
    program = Path(plist["ProgramArguments"][0])

    # Daemons run scripts from the /opt/hrserv working tree (same convention
    # as the systemd units). Map that onto this repo checkout and require
    # the script to exist and be executable.
    assert program.is_absolute()
    assert str(program).startswith("/opt/hrserv/"), "daemon must run from the /opt/hrserv tree"
    repo_relative = REPO_ROOT / program.relative_to("/opt/hrserv")
    assert repo_relative.is_file(), f"{program} has no counterpart in the repo"
    assert repo_relative.stat().st_mode & 0o111, f"{repo_relative} is not executable"
    assert program.name == PLIST_SCRIPT[name], "plist wired to the wrong boot script"


@pytest.mark.parametrize("name", PLIST_NAMES)
def test_daemons_retry_until_first_success(name: str) -> None:
    plist = _load_plist(name)
    # SuccessfulExit=false on both: relaunch on failure (colima: failed
    # start or tailnet-wait timeout; hrserv: dockerd-wait timeout), but leave
    # a clean exit alone — after hrserv's first successful down/up, runtime
    # crash recovery belongs to compose `restart: unless-stopped`. Colima's
    # process does not watch the VM, so this does not cover a VM that dies
    # later (docs/FOLLOWUPS.md).
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    # A failing wait loop must back off, not hot-loop.
    assert plist["ThrottleInterval"] >= 10


def test_colima_daemon_gets_shutdown_grace() -> None:
    plist = _load_plist("com.hrfunc.colima.plist")
    # launchd's default ExitTimeOut is 20s SIGTERM->SIGKILL, which hard-kills
    # the Lima VM (and Postgres inside it) on every reboot. Mirror the Linux
    # unit's TimeoutStopSec=120.
    assert plist["ExitTimeOut"] >= 60


@pytest.mark.parametrize("script", SCRIPT_PATHS, ids=lambda p: p.name)
def test_script_is_valid_bash(script: Path) -> None:
    assert script.read_text().startswith("#!/bin/bash\n")
    result = subprocess.run(
        ["bash", "-n", str(script)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, f"bash -n failed:\n{result.stderr}"


@pytest.mark.parametrize("script", SCRIPT_PATHS, ids=lambda p: p.name)
def test_script_waits_are_bounded(script: Path) -> None:
    """Every wait loop must be bounded — visible failure over infinite hang.

    install.sh has no wait loops, but all three scripts use `set -euo
    pipefail` so a failed step can't be silently skipped.
    """
    text = script.read_text()
    assert "set -euo pipefail" in text
    if script.name != "install.sh":
        # The deadline must actually be COMPARED, not just computed — a
        # deleted comparison with the variable left behind must fail here.
        assert re.search(r"SECONDS\s*>=\s*deadline", text), "wait loop must enforce its deadline"
        assert re.search(r"exit 1", text), "timeout must exit nonzero so launchd sees failure"


def test_install_sed_patterns_match_plist_placeholders() -> None:
    """install.sh's sed must target the exact placeholders the plists carry.

    Renaming a placeholder on either side alone would install unrendered
    plists whose daemons run as a nonexistent user — and every other test
    would stay green.
    """
    text = (LAUNCHD_DIR / "install.sh").read_text()
    assert "s|/Users/REPLACE_WITH_OPERATOR_USER|" in text, "HOME sed pattern drifted"
    assert "s/REPLACE_WITH_OPERATOR_USER/" in text, "username sed pattern drifted"


def test_install_verifies_repo_mounted_in_colima_vm() -> None:
    """Bind mounts resolve inside Colima's VM; a missing source silently
    becomes an empty directory and Postgres crash-loops. install.sh must
    probe visibility through the VM, not just on the Mac."""
    text = (LAUNCHD_DIR / "install.sh").read_text()
    assert "colima ssh" in text, "installer no longer probes the VM for the repo mount"


def test_colima_script_self_heals_stale_lima_state() -> None:
    """An unclean shutdown leaves Lima claiming Running with a dead
    hostagent socket; `colima start` then fails on inspection forever.
    The wrapper must detect the disagreement and force-reset — without
    this, every hard reboot needs hands (observed live 2026-07-15)."""
    text = (LAUNCHD_DIR / "bin" / "colima-up.sh").read_text()
    assert "ha.sock" in text, "no hostagent liveness probe"
    assert "stop -f colima" in text, "no stale-state force-reset"
    # Without LIMA_HOME, limactl looks in ~/.lima (empty) instead of
    # colima's ~/.colima/_lima — the probe silently never fires.
    assert 'LIMA_HOME="${LIMA_HOME:-$HOME/.colima/_lima}"' in text, "LIMA_HOME not exported"


def test_hrserv_script_uses_role_file_plus_macos_override() -> None:
    text = (LAUNCHD_DIR / "bin" / "hrserv-up.sh").read_text()
    # Same clean-boot semantics as deploy/hrserv.service: down before up,
    # never with -v (the Postgres volume must survive).
    assert "down --remove-orphans" in text
    assert "up -d" in text
    assert "down -v" not in text
    # Both compose files must be passed; the override is what makes the
    # port bind work under Colima at all.
    assert "docker-compose.macos.yml" in text


HRSERV_UP = LAUNCHD_DIR / "bin" / "hrserv-up.sh"
ROLE_FILES = ["docker-compose.primary.yml", "docker-compose.replica.yml"]

# Stands in for docker: records each call, and answers `info` at once.
FAKE_DOCKER = """#!/bin/bash
echo "$*" >> "$DOCKER_CALLS"
"""


GOOD_RULE = "host    replication     replicator     127.0.0.1/32  scram-sha-256\n"


def _run_hrserv_up(
    tmp_path: Path, node_env: str | None, *args: str, rule: str | None = GOOD_RULE
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the boot script against a fake docker; return its result and docker's calls."""
    checkout = tmp_path / "hrserv"
    (checkout / "scripts").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "scripts" / "configure_pg_hba.sh", checkout / "scripts")
    (checkout / "docker" / "postgres").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "docker" / "postgres" / "pg_hba.conf", checkout / "docker" / "postgres")
    if rule is not None:
        (checkout / "docker" / "postgres" / "node").mkdir()
        (checkout / "docker" / "postgres" / "node" / "pg_hba.conf").write_text(rule)
    docker = tmp_path / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    calls = tmp_path / "docker-calls"
    calls.touch()
    env_file = tmp_path / "node.env"
    if node_env is not None:
        env_file.write_text(node_env)
    result = subprocess.run(
        ["/bin/bash", str(HRSERV_UP), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "HRSERV_NODE_ENV": str(env_file),
            "HRSERV_DIR": str(checkout),
            "DOCKER_BIN": str(docker),
            "DOCKER_CALLS": str(calls),
            "DOCKER_WAIT_SECS": "5",
            # A role left in the environment must not count: only the file does.
            "COMPOSE_ROLE_FILE": "docker-compose.replica.yml",
        },
    )
    return result, calls.read_text().splitlines()


@pytest.mark.parametrize("role_file", ROLE_FILES)
def test_hrserv_script_boots_the_role_named_outside_the_repository(
    tmp_path: Path, role_file: str
) -> None:
    result, calls = _run_hrserv_up(tmp_path, f"COMPOSE_ROLE_FILE={role_file}\n")

    assert result.returncode == 0, result.stderr
    docker_dir = tmp_path / "hrserv" / "docker"
    files = f"-f {docker_dir}/{role_file} -f {docker_dir}/docker-compose.macos.yml"
    assert calls == [
        "info",
        f"compose {files} down --remove-orphans",
        f"compose {files} up -d",
        f"compose {files} ps",
    ]


@pytest.mark.parametrize(
    "node_env",
    [
        None,
        "",
        "# COMPOSE_ROLE_FILE=docker-compose.primary.yml\n",
        "COMPOSE_ROLE_FILE=\n",
        "COMPOSE_ROLE_FILE=docker-compose.test.yml\n",
        "COMPOSE_ROLE_FILE=../docker-compose.primary.yml\n",
        "COMPOSE_ROLE_FILE=docker-compose.primary.yml -v\n",
        "COMPOSE_ROLE_FILE=docker-compose.primary.yml\nCOMPOSE_ROLE_FILE=docker-compose.replica.yml\n",
        "COMPOSE_ROLE_FILE=$(touch pwned)docker-compose.primary.yml\n",
        "COMPOSE_ROLE_FILE=docker-compose.replica.yml\n\nCOMPOSE_ROLE_FILE=\n",
        "COMPOSE_ROLE_FILE=docker-compose.primary.yml\r\n",
        "COMPOSE_ROLE_FILE=\"docker-compose.primary.yml'\n",
        "export COMPOSE_ROLE_FILE=docker-compose.primary.yml\n",
    ],
    ids=[
        "missing",
        "empty",
        "commented",
        "blank",
        "other-file",
        "path",
        "extra",
        "two",
        "code",
        "second-blank",
        "crlf",
        "mixed-quotes",
        "export",
    ],
)
@pytest.mark.parametrize("args", [(), ("--print-role",)], ids=["boot", "print-role"])
def test_hrserv_script_touches_nothing_without_a_valid_role(
    tmp_path: Path, node_env: str | None, args: tuple[str, ...]
) -> None:
    """No default: the other role's file would start another database, looking healthy."""
    result, calls = _run_hrserv_up(tmp_path, node_env, *args)

    assert result.returncode == 1
    assert calls == [], "docker was called without a known role"
    assert "node.env" in result.stderr
    assert "COMPOSE_ROLE_FILE=docker-compose.primary.yml" in result.stderr
    assert not (tmp_path / "pwned").exists(), "the file's contents were executed"


def test_hrserv_script_refuses_a_directory_where_the_role_file_should_be(tmp_path: Path) -> None:
    (tmp_path / "node.env").mkdir()
    result, calls = _run_hrserv_up(tmp_path, None)
    assert result.returncode == 1
    assert calls == []


def test_print_role_refuses_extra_arguments(tmp_path: Path) -> None:
    result, calls = _run_hrserv_up(
        tmp_path, "COMPOSE_ROLE_FILE=docker-compose.primary.yml\n", "--print-role", "now"
    )
    assert result.returncode == 1
    assert calls == []


@pytest.mark.parametrize("quote", ["", '"', "'"], ids=["bare", "double", "single"])
@pytest.mark.parametrize("role_file", ROLE_FILES)
def test_print_role_names_the_compose_file_and_changes_nothing(
    tmp_path: Path, role_file: str, quote: str
) -> None:
    node_env = f"# this node's role\nOTHER=1\nCOMPOSE_ROLE_FILE={quote}{role_file}{quote}\n"
    result, calls = _run_hrserv_up(tmp_path, node_env, "--print-role")

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{role_file}\n"
    assert calls == []


def test_print_role_works_before_the_replication_rule_is_written(tmp_path: Path) -> None:
    """The installer asks for the role first; it reports a missing rule itself."""
    result, calls = _run_hrserv_up(
        tmp_path, "COMPOSE_ROLE_FILE=docker-compose.primary.yml\n", "--print-role", rule=None
    )
    assert (result.returncode, result.stdout) == (0, "docker-compose.primary.yml\n")
    assert calls == []


def test_installer_checks_the_replication_rule_before_installing() -> None:
    text = (LAUNCHD_DIR / "install.sh").read_text()
    check = text.index('scripts/configure_pg_hba.sh" --check')
    assert check < text.index("# --- Install")


def test_hrserv_script_refuses_an_unknown_argument(tmp_path: Path) -> None:
    result, calls = _run_hrserv_up(
        tmp_path, "COMPOSE_ROLE_FILE=docker-compose.primary.yml\n", "--print-rol"
    )
    assert result.returncode == 1
    assert calls == [], "a mistyped --print-role must not restart the stack"


@pytest.mark.parametrize(
    "rule",
    [
        None,
        "",
        GOOD_RULE + "host    all             all            0.0.0.0/0               trust\n",
        "host    replication     replicator     0.0.0.0/0  scram-sha-256\n",
    ],
    ids=["missing", "empty", "extra rule", "everyone"],
)
def test_hrserv_script_leaves_the_stack_alone_without_a_sound_replication_rule(
    tmp_path: Path, rule: str | None
) -> None:
    """Postgres starts on an empty rule file, and on one with a rule nobody reviewed."""
    result, calls = _run_hrserv_up(
        tmp_path, "COMPOSE_ROLE_FILE=docker-compose.primary.yml\n", rule=rule
    )
    assert result.returncode == 1
    assert calls == [], "docker was called without a sound replication rule"
    assert "replication rule" in result.stderr


def test_linux_boot_unit_checks_the_replication_rule_before_it_stops_anything() -> None:
    unit = (REPO_ROOT / "deploy" / "hrserv.service").read_text()
    steps = [ln for ln in unit.splitlines() if ln.startswith(("ExecStartPre=", "ExecStart="))]
    assert steps[0] == "ExecStartPre=/opt/hrserv/scripts/configure_pg_hba.sh --check"


def test_role_is_not_a_tracked_setting_any_more() -> None:
    """A role inside a tracked file is a local edit that a pull or checkout can undo."""
    text = HRSERV_UP.read_text()
    assert "COMPOSE_ROLE_FILE:-" not in text
    assert 'NODE_ENV="${HRSERV_NODE_ENV:-$HOME/.hrserv/node.env}"' in text


def test_installer_checks_the_role_before_installing() -> None:
    text = (LAUNCHD_DIR / "install.sh").read_text()
    check = text.index('bin/hrserv-up.sh" --print-role')
    assert check < text.index("# --- Install")
    assert '-f "$HRSERV_DIR/docker/$ROLE_FILE"' in text, "config check must use this node's role"


def test_both_role_files_feed_initdb_all_role_passwords() -> None:
    """01-create-roles.sh hard-requires HRSERV_DB_PASSWORD and
    REPLICATOR_PASSWORD. A role compose file that omits one from the
    postgres environment aborts first boot mid-init on a fresh volume,
    and the restart policy then boots a half-initialized cluster (healthy
    postgres, no app role/schema)."""
    for role_file in ("docker-compose.primary.yml", "docker-compose.replica.yml"):
        text = (REPO_ROOT / "docker" / role_file).read_text()
        postgres_env = text.split("environment:")[1]
        for var in ("HRSERV_DB_PASSWORD", "REPLICATOR_PASSWORD"):
            assert f"{var}: ${{{var}" in postgres_env, f"{role_file} postgres env lacks {var}"
        # The whole init pipeline, not just its env: without POSTGRES_DB and
        # these mounts the entrypoint logs "ignoring
        # /docker-entrypoint-initdb.d/*" and boots a roleless, schemaless
        # cluster.
        assert "POSTGRES_DB: hrserv" in postgres_env, f"{role_file} lacks POSTGRES_DB"
        assert "./postgres/initdb:/docker-entrypoint-initdb.d:ro" in text, (
            f"{role_file} lacks the initdb mount"
        )
        assert "../migrations:/migrations:ro" in text, f"{role_file} lacks the migrations mount"


def test_both_role_files_pass_the_access_values_to_the_app() -> None:
    """The app refuses to start without them. A replica file that dropped one
    would only be noticed when that node is rebuilt, possibly during a failover."""
    for role_file in ("docker-compose.primary.yml", "docker-compose.replica.yml"):
        text = (REPO_ROOT / "docker" / role_file).read_text()
        for var in ("CF_ACCESS_TEAM_DOMAIN", "CF_ACCESS_AUD"):
            assert f"{var}: ${{{var}:-}}" in text, f"{role_file} does not pass {var}"


def test_both_role_files_pass_the_healthz_cache_setting_with_the_apps_default() -> None:
    from hrserv.config import Settings

    default = Settings.model_fields["healthz_cache_seconds"].default
    for role_file in ("docker-compose.primary.yml", "docker-compose.replica.yml"):
        text = (REPO_ROOT / "docker" / role_file).read_text()
        assert f"HEALTHZ_CACHE_SECONDS: ${{HEALTHZ_CACHE_SECONDS:-{default:g}}}" in text, role_file


def test_every_migration_is_named_wherever_migrations_are_applied() -> None:
    """There is no migration runner: three files each list them by name."""
    migrations = sorted(path.name for path in (REPO_ROOT / "migrations").glob("*.sql"))
    assert migrations, "no migrations found"
    for listing in (
        ".github/workflows/ci.yml",
        "docker/postgres/initdb/01-create-roles.sh",
        "docker/postgres/test-initdb/01-apply-migrations.sh",
    ):
        text = (REPO_ROOT / listing).read_text()
        positions = [text.find(name) for name in migrations]
        assert -1 not in positions, f"{listing} does not apply every migration"
        assert positions == sorted(positions), f"{listing} applies migrations out of order"


def test_tunnel_example_publishes_only_health_and_upload() -> None:
    """A hostname rule without a path would publish everything the app serves."""
    text = (REPO_ROOT / "docker" / "cloudflared.example.yml").read_text()
    rules = re.findall(r"^  - hostname: (\S+)\n    path: (\S+)\n", text, flags=re.M)
    assert dict(rules) == {
        "api.hrfunc.org": "^/(healthz|upload_json)$",
        "<node>.hrfunc.org": "healthz",
    }
    assert len(rules) == len(re.findall(r"^  - hostname:", text, flags=re.M))


def test_macos_override_replaces_tailnet_port_bind() -> None:
    text = MACOS_OVERRIDE.read_text()
    # `!override` is load-bearing: without it compose MERGES the ports lists
    # and the broken ${TAILSCALE_IP} bind comes back.
    assert "ports: !override" in text
    # Host port 15432: the Colima VM is shared with other projects' stacks
    # that also want loopback 5432 at boot (see the override's header).
    assert '"127.0.0.1:15432:5432"' in text
    # The tailnet IP must not appear in effective YAML (comments explaining
    # why it can't be used are fine).
    effective = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "${TAILSCALE_IP}" not in effective


# The Mac host is shared (AvServ, Reflect, HRServ); since 2026-09-30 no
# project may change the host's current Docker context. These pin the three
# ways HRServ could violate that.
CONTEXT_SAFE_SCRIPTS = [*SCRIPT_PATHS, REPO_ROOT / "scripts" / "promote_replica.sh"]


def test_colima_boot_does_not_activate_its_context() -> None:
    """colima activates the started profile's context by default, so a bare
    `colima start` at boot switches the host to `colima` on every reboot
    (caught by AvServ's context-pin check during a reboot drill)."""
    text = (LAUNCHD_DIR / "bin" / "colima-up.sh").read_text()
    assert 'exec "$COLIMA_BIN" start --foreground --activate=false' in text
    starts = [ln for ln in text.splitlines() if re.search(r"COLIMA_BIN\"? start\b", ln)]
    assert starts and all("--activate=false" in ln for ln in starts), starts


@pytest.mark.parametrize("script", CONTEXT_SAFE_SCRIPTS, ids=lambda p: p.name)
def test_scripts_never_switch_or_touch_foreign_docker_state(script: Path) -> None:
    """No `docker context use`, and no colima invocation aimed at a profile
    HRServ didn't create (AvServ's `avserv`, Reflect's ReflectVault one)."""
    code = "\n".join(
        ln for ln in script.read_text().splitlines() if not ln.lstrip().startswith("#")
    )
    assert "context use" not in code
    assert not re.search(r"colima\b[^\n]*(--profile|-p\s)", code), "colima aimed at a named profile"
    assert "avserv" not in code.lower() and "ReflectVault" not in code


def test_install_docker_calls_address_colima_engine_explicitly() -> None:
    """Every docker call in install.sh goes through operator_docker, which
    pins DOCKER_HOST to HRServ's Colima socket — never the current context."""
    text = (LAUNCHD_DIR / "install.sh").read_text()
    assert 'DOCKER_HOST="unix://$OPERATOR_HOME/.colima/default/docker.sock"' in text
    bare = [ln for ln in text.splitlines() if "/opt/homebrew/bin/docker " in ln]
    # The only direct invocation allowed is the one inside operator_docker.
    assert len(bare) == 1 and "DOCKER_HOST" not in bare[0], bare
    # Nor via PATH / a variable: any docker subcommand outside the helper.
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith(("#", "echo"))]
    stray = [
        ln
        for ln in code
        if re.search(r"\bdocker\b\s+(compose|buildx|ps|info|exec|run|context)\b", ln)
        and "operator_docker" not in ln
    ]
    assert not stray, stray
    assert re.search(
        r"operator_docker\(\) \{\n[^}]*DOCKER_HOST=[^}]*/opt/homebrew/bin/docker", text
    )


def test_hrserv_and_promote_scripts_pin_colima_socket() -> None:
    hrserv_up = (LAUNCHD_DIR / "bin" / "hrserv-up.sh").read_text()
    assert (
        'export DOCKER_HOST="${DOCKER_HOST:-unix://$HOME/.colima/default/docker.sock}"' in hrserv_up
    )
    promote = (REPO_ROOT / "scripts" / "promote_replica.sh").read_text()
    # Unconditional on Darwin: a DOCKER_HOST left in the operator's shell may
    # point at a co-tenant's engine.
    assert re.search(
        r'if \[\[ "\$\(uname -s\)" == "Darwin" \]\]; then\n'
        r'    export DOCKER_HOST="unix://\$HOME/\.colima/default/docker\.sock"',
        promote,
    ), "promote_replica.sh no longer pins HRServ's Colima socket on macOS"


def test_install_requires_colima_autoactivate_off() -> None:
    """--activate=false only covers the boot path; autoActivate: false in the
    profile config covers manual `colima start`/`restart` too."""
    text = (LAUNCHD_DIR / "install.sh").read_text()
    assert "autoActivate:[[:space:]]*false" in text
    assert '.colima/default/colima.yaml"' in text


@pytest.mark.parametrize("role_file", ROLE_FILES)
def test_every_service_caps_its_log(role_file: str) -> None:
    """Docker keeps a container's whole log by default, on the disk the database is on."""
    compose = yaml.safe_load((REPO_ROOT / "docker" / role_file).read_text())
    assert set(compose["services"]) == {"postgres", "hrserv", "cloudflared"}
    for name, service in compose["services"].items():
        assert service.get("logging") == {
            "driver": "json-file",
            "options": {"max-size": "10m", "max-file": "5"},
        }, f"{role_file}: {name} does not have the 5 x 10 MB log cap"


def test_cloudflared_is_pinned_to_one_version() -> None:
    """`latest` is whatever a node last pulled: two nodes, or one node before and after a
    rebuild, could run different versions with nothing in the repository saying so."""
    services = {
        role_file: yaml.safe_load((REPO_ROOT / "docker" / role_file).read_text())["services"][
            "cloudflared"
        ]
        for role_file in ROLE_FILES
    }
    images = {role_file: service["image"] for role_file, service in services.items()}
    assert len(set(images.values())) == 1, f"the role files pin different versions: {images}"
    image = next(iter(images.values()))
    assert re.fullmatch(r"cloudflare/cloudflared:\d{4}\.\d{1,2}\.\d+", image), (
        f"{image} is not an exact cloudflared version"
    )
    for role_file, service in services.items():
        assert "--no-autoupdate" in service["command"], (
            f"{role_file}: cloudflared may replace itself with a newer version"
        )
    override = "\n".join(
        line
        for line in MACOS_OVERRIDE.read_text().splitlines()
        if not line.lstrip().startswith("#")
    )
    assert "cloudflared" not in override, (
        "the macOS override now touches cloudflared: check it does not change the image"
    )
    architecture = (REPO_ROOT / "docs" / "ARCHITECTURE.md").read_text()
    assert re.findall(r"cloudflare/cloudflared:[^\s|]+", architecture) == [image], (
        f"docs/ARCHITECTURE.md does not name {image}, or names another version too"
    )
