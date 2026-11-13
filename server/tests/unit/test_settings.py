"""Tests for quinio_server.config.Settings defaults.

PR-A flips ai_enabled default to True and adds progress_enabled +
max_request_bytes.
"""

from __future__ import annotations

import pytest

from quinio_server.config import (
    COMPOSE_ONLY_ENV_VARS,
    Settings,
    adopt_legacy_env,
    config_warnings,
    get_settings,
    legacy_env_vars,
    parse_ai_sources,
    unknown_env_vars,
)


@pytest.fixture(autouse=True)
def _clear_settings_cache(monkeypatch):
    """Ensure each test sees a fresh settings instance (no env-bleed)."""
    for var in (
        "QUINIO_SERVER_AI_ENABLED",
        "QUINIO_SERVER_AUTH_BACKEND",
        "QUINIO_SERVER_NATIVE_SESSION_TTL_S",
        "QUINIO_SERVER_AI_TEMPERATURE",
        "QUINIO_SERVER_PROGRESS_ENABLED",
        "QUINIO_SERVER_MAX_REQUEST_BYTES",
        "QUINIO_SERVER_AI_AUTH_MODE",
        "QUINIO_SERVER_AI_TOKEN_SECRETS",
        "QUINIO_SERVER_AI_TOKEN_ISSUER",
        "QUINIO_SERVER_AI_TOKEN_AUDIENCE",
    ):
        monkeypatch.delenv(var, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_defaults_match_pr_a_contract(monkeypatch):
    s = Settings()
    assert s.ai_enabled is True
    assert s.progress_enabled is True
    assert s.max_request_bytes == 1_048_576
    assert s.auth_backend == "calibreweb"
    assert s.native_session_ttl_s == 30 * 24 * 3600


@pytest.mark.parametrize(
    "env,expected",
    [
        pytest.param(
            {"PROGRESS_ENABLED": "false"}, {"progress_enabled": False}, id="progress-disabled"
        ),
        pytest.param({"AI_ENABLED": "false"}, {"ai_enabled": False}, id="ai-disabled"),
        pytest.param({"MAX_REQUEST_BYTES": "2048"}, {"max_request_bytes": 2048}, id="request-size"),
        pytest.param({"AI_AUTH_MODE": "token"}, {"ai_auth_mode": "token"}, id="token-mode"),
        pytest.param({"AUTH_BACKEND": "native"}, {"auth_backend": "native"}, id="native-backend"),
        pytest.param(
            {"AI_TOKEN_ISSUER": "quire-cloud", "AI_TOKEN_AUDIENCE": "quinio-server"},
            {"ai_token_issuer": "quire-cloud", "ai_token_audience": "quinio-server"},
            id="issuer-and-audience",
        ),
    ],
)
def test_settings_env_overrides(monkeypatch, env, expected):
    for name, raw in env.items():
        monkeypatch.setenv(f"QUINIO_SERVER_{name}", raw)
    settings = Settings()
    assert {field: getattr(settings, field) for field in expected} == expected


def test_ai_temperature_defaults_to_point_two():
    assert Settings().ai_temperature == 0.2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", None),
        ("   ", None),
        ("none", None),
        ("NoNe", None),
        (" NONE ", None),
        ("0.7", 0.7),
        ("0", 0.0),
    ],
)
def test_ai_temperature_env_override(monkeypatch, raw, expected):
    monkeypatch.setenv("QUINIO_SERVER_AI_TEMPERATURE", raw)
    assert Settings().ai_temperature == expected


# --- PR-B: AI auth abstraction --------------------------------------------


def test_ai_auth_mode_defaults_to_basic(monkeypatch):
    s = Settings()
    assert s.ai_auth_mode == "basic"
    assert s.ai_token_secrets is None
    assert s.ai_token_issuer is None
    assert s.ai_token_audience is None


def test_ai_token_secrets_parses_json_object(monkeypatch):
    monkeypatch.setenv("QUINIO_SERVER_AI_TOKEN_SECRETS", '{"k1": "a" , "k2": "b"}')
    s = Settings()
    assert s.ai_token_secrets == {"k1": "a", "k2": "b"}


def test_ai_token_issuer_audience_env_override(monkeypatch):
    monkeypatch.setenv("QUINIO_SERVER_AI_TOKEN_ISSUER", "quinio-cloud")
    monkeypatch.setenv("QUINIO_SERVER_AI_TOKEN_AUDIENCE", "quinio-server")
    s = Settings()
    assert s.ai_token_issuer == "quinio-cloud"
    assert s.ai_token_audience == "quinio-server"


# --- Issue #104: unknown QUINIO_SERVER_* variable detection -----------------


def test_unknown_env_vars_flags_only_unread_prefixed_names():
    env = {
        "QUINIO_SERVER_AI_MODEL": "m",  # real field
        "QUINIO_SERVER_PORT": "8000",  # compose-only, never read by the server
        "QUINIO_SERVER_AI_MODLE": "typo",
        "QUINIO_SERVER_AI_PROVIDER": "ollama",  # invented name
        "POSTGRES_PASSWORD": "x",  # other prefix, not ours to judge
    }
    assert unknown_env_vars(env) == ["QUINIO_SERVER_AI_MODLE", "QUINIO_SERVER_AI_PROVIDER"]


def test_unknown_env_vars_ignores_kubernetes_service_links():
    """Kubernetes gives every pod variables for each Service in its namespace.
    One named quinio-server produces these, and the 2026-09-29 production
    rollout logged all of them as typos. Near misses are still flagged."""
    service_links = (
        "QUINIO_SERVER_SERVICE_HOST",
        "QUINIO_SERVER_SERVICE_PORT",
        "QUINIO_SERVER_SERVICE_PORT_HTTP",
        "QUINIO_SERVER_PORT_80_TCP",
        "QUINIO_SERVER_PORT_80_TCP_ADDR",
        "QUINIO_SERVER_PORT_80_TCP_PORT",
        "QUINIO_SERVER_PORT_80_TCP_PROTO",
    )
    env = dict.fromkeys(service_links, "x")
    env |= {"QUINIO_SERVER_AI_MODLE": "typo", "QUINIO_SERVER_SERVICE_HOSTNAME": "x"}
    assert unknown_env_vars(env) == ["QUINIO_SERVER_AI_MODLE", "QUINIO_SERVER_SERVICE_HOSTNAME"]


def test_unknown_env_vars_matches_case_insensitively_like_pydantic_settings():
    assert unknown_env_vars({"quinio_server_ai_model": "m"}) == []
    assert unknown_env_vars({"quinio_server_ai_modle": "x"}) == ["quinio_server_ai_modle"]


def test_unknown_env_vars_empty_when_nothing_is_prefixed():
    assert unknown_env_vars({"PATH": "/bin", "HOME": "/root"}) == []


def test_compose_only_names_are_not_settings_fields():
    for name in COMPOSE_ONLY_ENV_VARS:
        assert name.startswith("QUINIO_SERVER_")
        assert name.removeprefix("QUINIO_SERVER_").lower() not in Settings.model_fields


def test_unknown_env_vars_reads_dotenv_file(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "QUINIO_SERVER_AI_MODLE=typo\n"
        "QUINIO_SERVER_PORT=8000\n"
        "QUINIO_SERVER_AI_MODEL=gpt-oss:120b-cloud\n"
        "POSTGRES_PASSWORD=x\n"
        "# QUINIO_SERVER_COMMENTED=out\n"
    )
    monkeypatch.setitem(Settings.model_config, "env_file", str(env_file))
    assert unknown_env_vars(environ={}) == ["QUINIO_SERVER_AI_MODLE"]


def test_unknown_env_vars_tolerates_missing_dotenv_file(monkeypatch, tmp_path):
    monkeypatch.setitem(Settings.model_config, "env_file", str(tmp_path / "absent.env"))
    assert unknown_env_vars(environ={"QUINIO_SERVER_AI_MODLE": "typo"}) == [
        "QUINIO_SERVER_AI_MODLE"
    ]


# --- Issue #104: blank AI provider strings mean unset -----------------------


def test_blank_ai_provider_strings_are_unset(monkeypatch):
    monkeypatch.setenv("QUINIO_SERVER_AI_BASE_URL", "")
    monkeypatch.setenv("QUINIO_SERVER_AI_MODEL", "   ")
    monkeypatch.setenv("QUINIO_SERVER_AI_API_KEY", "")
    s = Settings()
    assert s.ai_base_url is None
    assert s.ai_model is None
    assert s.ai_api_key is None


def test_non_blank_ai_provider_strings_are_kept(monkeypatch):
    monkeypatch.setenv("QUINIO_SERVER_AI_BASE_URL", "https://ollama.com/v1")
    monkeypatch.setenv("QUINIO_SERVER_AI_MODEL", "gpt-oss:120b-cloud")
    monkeypatch.setenv("QUINIO_SERVER_AI_API_KEY", "k")
    s = Settings()
    assert (s.ai_base_url, s.ai_model, s.ai_api_key) == (
        "https://ollama.com/v1",
        "gpt-oss:120b-cloud",
        "k",
    )


def test_config_warnings_ai_enabled_without_provider():
    s = Settings(ai_enabled=True, ai_base_url=None, ai_model=None)
    assert config_warnings(s) == [
        "AI is enabled but QUINIO_SERVER_AI_BASE_URL and QUINIO_SERVER_AI_MODEL are not set; "
        "the app will report AI as unconfigured. Set them or set QUINIO_SERVER_AI_ENABLED=false"
    ]


def test_config_warnings_ai_enabled_missing_model_only():
    s = Settings(ai_enabled=True, ai_base_url="http://ollama:11434/v1", ai_model=None)
    assert config_warnings(s) == [
        "AI is enabled but QUINIO_SERVER_AI_MODEL is not set; the app will report AI as "
        "unconfigured. Set it or set QUINIO_SERVER_AI_ENABLED=false"
    ]


def test_config_warnings_base_url_without_v1_suffix():
    s = Settings(ai_enabled=True, ai_base_url="http://ollama:11434", ai_model="m")
    assert config_warnings(s) == [
        "QUINIO_SERVER_AI_BASE_URL does not end with /v1; OpenAI-compatible providers "
        "such as Ollama expect for example http://ollama:11434/v1"
    ]


def test_config_warnings_silent_when_ai_configured():
    s = Settings(
        ai_enabled=True, ai_base_url="https://ollama.com/v1/", ai_model="gpt-oss:120b-cloud"
    )
    assert config_warnings(s) == []


def test_config_warnings_silent_when_ai_disabled():
    assert config_warnings(Settings(ai_enabled=False, progress_enabled=True)) == []


def test_config_warnings_both_modes_off():
    s = Settings(ai_enabled=False, progress_enabled=False)
    assert config_warnings(s) == [
        "QUINIO_SERVER_PROGRESS_ENABLED and QUINIO_SERVER_AI_ENABLED are both false; "
        "only /health and /readyz are served"
    ]


# --- AI retrieval source names ----------------------------------------------

UNKNOWN_SOURCE_WARNING = (
    "QUINIO_SERVER_AI_SOURCES contains a name Quinio does not recognise, so that name is "
    "ignored; the known names are wikipedia and openlibrary"
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("wikipedia,openlibrary", ("wikipedia", "openlibrary")),
        ("Wikipedia, OpenLibrary", ("wikipedia", "openlibrary")),
        ("  OPENLIBRARY ,wikipedia  ", ("openlibrary", "wikipedia")),
        ("wikipedia,open_library,Open-Library", ("wikipedia",)),
        ("openlibrary,Wikipedia,OpenLibrary,wikipedia", ("openlibrary", "wikipedia")),
        ("", ()),
        (" , ,", ()),
        (None, ()),
    ],
)
def test_parse_ai_sources(raw, expected):
    assert parse_ai_sources(raw) == expected


def _ai_configured(**overrides) -> Settings:
    return Settings(
        ai_enabled=True, ai_base_url="http://ollama:11434/v1", ai_model="m", **overrides
    )


def test_config_warnings_unrecognised_ai_source_is_named_by_variable_only():
    assert config_warnings(_ai_configured(ai_sources="Wikipedia,open_library")) == [
        UNKNOWN_SOURCE_WARNING
    ]


@pytest.mark.parametrize("sources", ["wikipedia,openlibrary", " OpenLibrary , ", ""])
def test_config_warnings_silent_for_recognised_or_empty_ai_sources(sources):
    # The default value is covered by test_config_warnings_silent_when_ai_configured.
    assert config_warnings(_ai_configured(ai_sources=sources)) == []


def test_config_warnings_unrecognised_ai_source_silent_when_ai_disabled():
    assert config_warnings(Settings(ai_enabled=False, ai_sources="open_library")) == []


# --- Log level ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("info", "INFO"), (" debug ", "DEBUG"), ("Warning", "WARNING"), ("", "INFO"), ("  ", "INFO")],
)
def test_log_level_any_case_and_empty_means_default(monkeypatch, raw, expected):
    """``logging.basicConfig`` only knows capitalised names, so a lower-case or
    empty value used to stop the server at boot with ``Unknown level``."""
    monkeypatch.setenv("QUINIO_SERVER_LOG_LEVEL", raw)
    assert Settings(_env_file=None).log_level == expected


def test_log_level_rejects_a_name_that_is_not_a_level(monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("QUINIO_SERVER_LOG_LEVEL", "verbose")
    with pytest.raises(ValidationError, match="log_level"):
        Settings(_env_file=None)


# --- Settings still under the names they had while the project was Quire ----


def test_legacy_names_get_their_new_name_unless_it_is_set():
    env = {
        "QUIRE_SERVER_AI_MODEL": "old-name-model",
        "QUIRE_SERVER_AI_TIMEOUT_S": "9",
        "QUINIO_SERVER_AI_TIMEOUT_S": "30",
        "QUIRE_IDENTITY_PUBLIC_URL": "https://books.example.test",
        "QUIRE_POLICY_URL": "https://policy.example.test",
        # A Service or compose port still named quire-server: not settings.
        "QUIRE_SERVER_PORT": "tcp://10.0.0.1:80",
        "QUIRE_SERVER_SERVICE_HOST": "10.0.0.1",
        "QUIRE_SERVER_PORT_80_TCP_ADDR": "10.0.0.1",
        "QUIRE_RELEASE_KEY_ALIAS": "another tool's variable",
    }

    assert legacy_env_vars(env) == [
        "QUIRE_IDENTITY_PUBLIC_URL",
        "QUIRE_POLICY_URL",
        "QUIRE_SERVER_AI_MODEL",
        "QUIRE_SERVER_AI_TIMEOUT_S",
    ]
    adopt_legacy_env(env)

    assert env["QUINIO_SERVER_AI_MODEL"] == "old-name-model"
    assert env["QUINIO_SERVER_AI_TIMEOUT_S"] == "30"
    assert env["QUINIO_IDENTITY_PUBLIC_URL"] == "https://books.example.test"
    assert env["QUINIO_POLICY_URL"] == "https://policy.example.test"
    assert not {
        "QUINIO_SERVER_PORT",
        "QUINIO_SERVER_SERVICE_HOST",
        "QUINIO_RELEASE_KEY_ALIAS",
    } & set(env)


def test_legacy_names_in_the_dotenv_file_count_for_the_server_settings_only(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "QUIRE_SERVER_AI_MODEL=from-file\n"
        "QUIRE_SERVER_LOG_LEVEL=debug\n"
        "QUINIO_SERVER_LOG_LEVEL=info\n"
        "QUIRE_IDENTITY_PUBLIC_URL=https://books.example.test\n"
    )
    monkeypatch.setitem(Settings.model_config, "env_file", str(env_file))
    env: dict[str, str] = {}

    adopt_legacy_env(env)

    assert env == {"QUINIO_SERVER_AI_MODEL": "from-file"}


def test_settings_read_a_value_set_under_its_legacy_name(monkeypatch):
    monkeypatch.delenv("QUINIO_SERVER_AI_MODEL", raising=False)
    monkeypatch.setenv("QUIRE_SERVER_AI_MODEL", "old-name-model")

    adopt_legacy_env()

    assert Settings(_env_file=None).ai_model == "old-name-model"
