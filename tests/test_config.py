"""Settings parsing — env vars, defaults, validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hrserv.config import NodeRole, Settings

# Any env var the developer might have exported in their shell while iterating
# (e.g. README's local-dev snippet exports REQUIRE_CF_ACCESS_HEADERS=false).
# Tests that assert defaults must clear these so they don't read the dev shell.
_OPTIONAL_SETTINGS_ENV = (
    "MAX_UPLOAD_BYTES",
    "REQUIRE_CF_ACCESS_HEADERS",
    "LOG_LEVEL",
    "DB_POOL_MIN_SIZE",
    "DB_POOL_MAX_SIZE",
    "CORS_ORIGINS",
    "HEALTHZ_CACHE_SECONDS",
    "CF_ACCESS_TEAM_DOMAIN",
    "CF_ACCESS_AUD",
)


def _scrub_optional_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove the optional Settings env vars so we test schema defaults, not shell state."""
    for name in _OPTIONAL_SETTINGS_ENV:
        monkeypatch.delenv(name, raising=False)


def test_optional_defaults_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    _scrub_optional_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("NODE_ROLE", "primary")
    s = Settings()  # type: ignore[call-arg]
    assert s.node_role == NodeRole.PRIMARY
    assert s.max_upload_bytes == 5 * 1024 * 1024
    assert s.require_cf_access_headers is True
    assert s.db_pool_min_size == 1
    assert s.db_pool_max_size == 8
    assert s.healthz_cache_seconds == 2.0
    assert s.cors_origins == [
        "https://hrfunc.org",
        "https://www.hrfunc.org",
        "http://localhost:5000",
    ]


def test_cors_origins_parsed_from_csv_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env vars are strings; docker-compose CSV must split into a list, not be
    rejected as 'not a JSON array' the way pydantic-settings would by default.
    """
    _scrub_optional_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("NODE_ROLE", "primary")
    monkeypatch.setenv("CORS_ORIGINS", "https://hrfunc.org, https://staging.hrfunc.org , ")
    s = Settings()  # type: ignore[call-arg]
    # Whitespace trimmed, empty trailing entries dropped.
    assert s.cors_origins == ["https://hrfunc.org", "https://staging.hrfunc.org"]


def test_cors_origins_empty_env_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """`CORS_ORIGINS=` left in a .env template would otherwise silently disable
    CORS for every origin and break the frontend status pill with no signal.
    Fail loudly at startup instead.
    """
    _scrub_optional_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("NODE_ROLE", "primary")
    monkeypatch.setenv("CORS_ORIGINS", "  ,  ")
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_node_role_replica_parsed_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("NODE_ROLE", "replica")
    s = Settings()  # type: ignore[call-arg]
    assert s.node_role == NodeRole.REPLICA


def test_node_role_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """NODE_ROLE has no default — a node must declare its role explicitly."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.delenv("NODE_ROLE", raising=False)
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_invalid_node_role_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("NODE_ROLE", "tertiary")
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_database_url_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("NODE_ROLE", "primary")
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_max_upload_bytes_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("NODE_ROLE", "primary")
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "100")  # below the 1024-byte floor
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_healthz_cache_seconds_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """A huge value would leave /healthz green long after the database went away."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("NODE_ROLE", "primary")
    monkeypatch.setenv("HEALTHZ_CACHE_SECONDS", "0")
    assert Settings().healthz_cache_seconds == 0  # type: ignore[call-arg]
    for bad in ("-1", "31"):
        monkeypatch.setenv("HEALTHZ_CACHE_SECONDS", bad)
        with pytest.raises(ValidationError):
            Settings()  # type: ignore[call-arg]


def _settings(**overrides: object) -> Settings:
    return Settings(database_url="postgresql://x/y", node_role=NodeRole.PRIMARY, **overrides)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad",
    [
        "https://myteam.cloudflareaccess.com",
        "myteam.cloudflareaccess.com/cdn-cgi",
        "myteam.cloudflareaccess.com:8443",
        "myteam.cloudflareaccess.com.evil.example",
        "evil.example",
        "evil.example#.cloudflareaccess.com",
        "cloudflareaccess.com",
        "MyTeam.cloudflareaccess.com",
    ],
)
def test_team_domain_must_be_a_bare_cloudflare_access_host(bad: str) -> None:
    """The keys that decide who may upload are fetched from this host."""
    with pytest.raises(ValidationError):
        _settings(cf_access_team_domain=bad)


def test_team_domain_and_aud_are_read_and_blank_means_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compose passes an unset variable through as an empty string."""
    _scrub_optional_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("NODE_ROLE", "primary")
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", " my-team.cloudflareaccess.com ")
    monkeypatch.setenv("CF_ACCESS_AUD", "abc123")
    s = Settings()  # type: ignore[call-arg]
    assert (s.cf_access_team_domain, s.cf_access_aud) == ("my-team.cloudflareaccess.com", "abc123")

    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", "")
    monkeypatch.setenv("CF_ACCESS_AUD", "  ")
    s = Settings()  # type: ignore[call-arg]
    assert (s.cf_access_team_domain, s.cf_access_aud) == (None, None)


@pytest.mark.parametrize(
    "configured",
    [{}, {"cf_access_team_domain": "my-team.cloudflareaccess.com"}, {"cf_access_aud": "abc123"}],
    ids=["neither", "no-aud", "no-team"],
)
def test_app_refuses_to_start_when_the_access_check_is_on_but_not_configured(
    configured: dict[str, str],
) -> None:
    """Starting anyway would mean either no check at all or refusing every upload."""
    from hrserv.main import create_app

    with pytest.raises(RuntimeError, match="CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD"):
        create_app(_settings(require_cf_access_headers=True, **configured))


def test_app_builds_the_access_check_only_when_it_is_required() -> None:
    from hrserv.access import AccessVerifier
    from hrserv.main import create_app

    on = create_app(
        _settings(cf_access_team_domain="my-team.cloudflareaccess.com", cf_access_aud="abc123")
    )
    verifier = on.state.access_verifier
    assert isinstance(verifier, AccessVerifier)
    assert verifier._issuer == "https://my-team.cloudflareaccess.com"
    assert verifier._certs_url == "https://my-team.cloudflareaccess.com/cdn-cgi/access/certs"
    assert verifier._audience == "abc123"
    assert create_app(_settings(require_cf_access_headers=False)).state.access_verifier is None


def test_tools_that_only_need_the_database_do_not_need_the_access_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """hrserv-mint-key loads Settings in the app's container, where the check is on."""
    _scrub_optional_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("NODE_ROLE", "primary")
    assert Settings().require_cf_access_headers is True  # type: ignore[call-arg]
