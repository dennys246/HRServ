"""Guards for the instructions coding agents read (AGENTS.md and its shims).

Every tool must see the same rules, and most fail silently when they don't:
some truncate a long file, and some prefer their own file over AGENTS.md. This
repo is also public, so AGENTS.md must not pick up private detail. Needs no
database.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_MD = REPO_ROOT / "AGENTS.md"

# Antigravity truncates a rules file past 24,000 bytes without saying so; Codex
# stops at 32 KiB. The lower limit binds.
MAX_BYTES = 24_000

# Files some tools read instead of, or ahead of, AGENTS.md.
SHADOWING_FILES = [
    ".claude/CLAUDE.md",
    ".clinerules",
    ".cursorrules",
    ".github/copilot-instructions.md",
    ".rules",
    ".windsurfrules",
    "AGENT.md",
    "AGENTS.override.md",
    "GEMINI.md",
]

# pattern -> why it must not appear in a public, tool-neutral file
FORBIDDEN = {
    r"/(?:Users|home)/\w+": "a personal home path",
    r"\b(?!(?:127\.0\.0\.1|0\.0\.0\.0)\b)\d{1,3}(?:\.\d{1,3}){3}\b": "an IP address",
    r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}": "a UUID such as a tunnel ID",
    r"\b(?!postgres@|git@)[\w.+-]+@[\w-]+\.[\w.]+": "an email address",
    r"AskUserQuestion|subagent|Agent tool": "one vendor's tool name",
}

# Real files that are never committed, so CI can't see them.
UNCOMMITTED_PATHS = {"docker/.env", "docker/postgres/node/", "docker/postgres/node/pg_hba.conf"}

# Losing one of these could cost production data or break a co-tenant.
SAFETY_RULES = [
    "Run pytest only against the throwaway test database",
    "Ask the owner before anything that touches production",
    "Never run `down -v` on a production stack",
    "Check the production Mac's role before restarting its stack, and before and after any git operation",
    "Never run `git clean -x`, `git clean -X` or `git stash -a` on a node",
    "stop and tell the owner: never commit, stash, reset or discard that file",
    "Don't run `scripts/promote_replica.sh --confirm`",
    "Never switch a node to the other role's compose file",
    "This repository is public",
    "Never run `docker context use`",
    "Never start, stop or delete a Colima profile",
]


@pytest.fixture(scope="module")
def agents_md() -> str:
    return AGENTS_MD.read_text(encoding="utf-8")


def test_agents_md_fits_every_tool() -> None:
    size = len(AGENTS_MD.read_bytes())
    assert size <= MAX_BYTES, f"AGENTS.md is {size} bytes; tools drop the end past {MAX_BYTES}"


def test_claude_md_only_imports_agents_md() -> None:
    text = (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert text.strip() == "@AGENTS.md", "put rules in AGENTS.md; other tools never see CLAUDE.md"


def test_gemini_cli_reads_agents_md() -> None:
    settings = json.loads((REPO_ROOT / ".gemini" / "settings.json").read_text(encoding="utf-8"))
    assert settings["context"]["fileName"] == ["AGENTS.md"]


@pytest.mark.parametrize("name", SHADOWING_FILES)
def test_no_file_shadows_agents_md(name: str) -> None:
    assert not (REPO_ROOT / name).exists(), f"{name} would compete with AGENTS.md; fold it in"


@pytest.mark.parametrize("rule", SAFETY_RULES)
def test_safety_rule_is_present(agents_md: str, rule: str) -> None:
    assert rule in agents_md


@pytest.mark.parametrize("pattern", FORBIDDEN)
def test_no_private_or_vendor_detail(agents_md: str, pattern: str) -> None:
    match = re.search(pattern, agents_md)
    assert match is None, f"AGENTS.md contains {FORBIDDEN[pattern]}"


def test_links_and_repo_paths_exist(agents_md: str) -> None:
    links = re.findall(r"\]\((?!https?://)([^)#]+)", agents_md)
    paths = re.findall(
        r"`((?:\.github|deploy|docker|docs|hrserv|migrations|scripts|tests)/[^\s`#:]+)", agents_md
    )
    assert links and paths, "the patterns stopped matching anything"
    candidates = {p for p in links + paths if "*" not in p} - UNCOMMITTED_PATHS
    missing = sorted(p for p in candidates if not (REPO_ROOT / p).exists())
    assert not missing, f"AGENTS.md points at missing files: {missing}"


def test_ci_checks_are_documented(agents_md: str) -> None:
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    checks = re.findall(r"run: (uv run [^\n]+)", ci)
    assert checks, "no `uv run` steps found in ci.yml"
    for check in checks:
        command = check.removesuffix(" -v")
        assert command in agents_md, f"CI runs `{command}` but AGENTS.md doesn't list it"
