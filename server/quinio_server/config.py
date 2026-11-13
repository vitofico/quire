import os
import re
from collections.abc import Mapping, MutableMapping
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_PREFIX = "QUINIO_SERVER_"

# Variables that share the prefix but are consumed by docker compose, never by
# the server process. Listed so the unknown-variable scan does not flag them.
COMPOSE_ONLY_ENV_VARS: frozenset[str] = frozenset({"QUINIO_SERVER_PORT", "QUINIO_SERVER_IMAGE"})

# Kubernetes gives every pod variables describing each Service in its
# namespace, named after the Service. One called `quinio-server` produces
# QUINIO_SERVER_SERVICE_HOST, QUINIO_SERVER_PORT_80_TCP and the like, plus the
# bare QUINIO_SERVER_PORT listed above. They share the prefix but are not
# settings, so the unknown-variable scan skips them.
_K8S_LINK_SUFFIX = (
    r"(?:SERVICE_HOST|SERVICE_PORT(?:_\w+)?|PORT_\d+_(?:TCP|UDP|SCTP)(?:_(?:PROTO|PORT|ADDR))?)"
)
_K8S_SERVICE_LINK = re.compile(_K8S_LINK_SUFFIX)

# The project was called Quire until November 2026 and its settings were named
# QUIRE_SERVER_*, QUIRE_IDENTITY_* and QUIRE_POLICY_*. Those names still work:
# `adopt_legacy_env` gives each its QUINIO_ name when this module is imported,
# before any settings object reads the environment, and `legacy_env_vars`
# feeds the warning that asks the operator to rename them. A Service or
# compose port still named for `quire-server` is not a setting, as above.
_LEGACY_ENV = re.compile(r"QUIRE_((?:SERVER|IDENTITY|POLICY)_\w+)")
_LEGACY_NOT_SETTINGS = re.compile(r"QUIRE_SERVER_(?:PORT|IMAGE|" + _K8S_LINK_SUFFIX + ")")

# The retrieval sources the AI service knows how to query, by the names
# `QUINIO_SERVER_AI_SOURCES` uses. Anything else in that setting is ignored.
KNOWN_AI_SOURCES: tuple[str, ...] = ("wikipedia", "openlibrary")


class AIProviderSettings(BaseModel):
    """Operator-approved connections. Credentials are read from named environment variables."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    label: str = Field(min_length=1, max_length=100)
    base_url: str
    model: str = Field(min_length=1, max_length=200)
    key_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,100}$")
    temperature: float | None = None

    @field_validator("base_url")
    @classmethod
    def valid_url(cls, value):
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("must be an HTTP(S) URL without credentials or query")
        return value.rstrip("/")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX, env_file=".env", extra="ignore")

    # Build-time identity, not a deploy choice. `server/Dockerfile` sets
    # `QUINIO_SERVER_VERSION` from the commit sha via `ARG QUINIO_VERSION` (see
    # the `image` job in `.github/workflows/server-ci.yaml`); a manually run
    # process keeps the "dev" default. Reported verbatim as the FastAPI app
    # `version` and in `GET /health`, so an operator can tell which build a
    # running container is without digging through `docker inspect`.
    version: str = "dev"

    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/opds_sync"
    cwa_base_url: str = "http://calibre-web.calibre-web.svc.cluster.local:8083"
    cwa_probe_path: str = "/opds"
    web_enabled: bool = True
    # Serve the reader at `/` on a host that belongs to Quinio alone.
    web_at_root: bool = False
    web_native_auth_enabled: bool = False
    web_catalog_url: str | None = None
    # Let signed-out visitors read their own files in the browser, without an account.
    web_guest_reading: bool = True

    @field_validator("web_catalog_url")
    @classmethod
    def validate_web_catalog_url(cls, value: str | None) -> str | None:
        from urllib.parse import urlsplit

        if value is None:
            return None
        parts = urlsplit(value)
        if (
            not value
            or any(ord(char) <= 32 for char in value)
            or "\\" in value
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
            or not (
                (value.startswith("/") and not value.startswith("//"))
                or (parts.scheme == "https" and parts.hostname)
            )
        ):
            raise ValueError("Web catalog URL must be a root-relative path or HTTPS URL")
        return value

    cwa_probe_timeout_s: float = 3.0
    auth_cache_positive_ttl_s: int = 60
    auth_cache_negative_ttl_s: int = 10
    auth_cache_max_entries: int = 1024
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # Deploy mode flags (PR-A). Both default true → full-stack mode. Flip to
    # `false` to disable a domain entirely (router not mounted, migration
    # branch skipped, lazy provider imports inhibited).
    progress_enabled: bool = True

    # External HTTPS origin allowed to address the read-only /mcp endpoint.
    # Without one, MCP accepts loopback hosts only. This does not enable any
    # browser identity features or change the existing authentication backend.
    mcp_public_url: str | None = None

    # Maximum allowed request body size in bytes (default 1 MiB). Bounds the
    # hosted cost surface and protects against accidental large uploads.
    # Enforced by RequestSizeMiddleware; oversized requests get 413.
    max_request_bytes: int = 1_048_576

    # Phase 0, task S-2: hard cap on the number of entries `POST
    # /library/v1/sync` will accept in a single request. Middleware
    # already enforces a byte ceiling (max_request_bytes); this guards the
    # parsed-entry count so a tightly-packed but valid payload can't blow
    # past Postgres bind-parameter ceilings or balloon a single transaction.
    # Conservative default; raise once we have data on real Android-side
    # library sizes.
    library_sync_max_items: int = 500

    # AI substrate (Phase 1). Default flipped from False → True in PR-A so the
    # full-stack mode is the documented default. Existing prod deployments
    # already set QUINIO_SERVER_AI_ENABLED=true explicitly, so this flip is
    # invisible there; sync-only deploys must now explicitly set false.
    ai_enabled: bool = True
    ai_base_url: str | None = None
    ai_api_key: str | None = None
    ai_model: str | None = None
    ai_providers: list[AIProviderSettings] = Field(default_factory=list, max_length=15)

    @field_validator("ai_providers")
    @classmethod
    def distinct_providers(cls, providers):
        ids = [p.id for p in providers]
        if len(ids) != len(set(ids)) or "default" in ids:
            raise ValueError("provider IDs must be distinct; default is reserved")
        for provider in providers:
            if not os.environ.get(provider.key_env, "").strip():
                raise ValueError("every AI provider needs its configured key environment variable")
        return providers

    ai_temperature: float | None = 0.2
    ai_timeout_s: float = 120.0
    ai_max_concurrency: int = 4
    # CSV; "" disables retrieval. Read it through `parse_ai_sources`.
    ai_sources: str = "wikipedia,openlibrary"
    ai_retrieval_timeout_s: float = 8.0
    ai_prompt_version: str = "1"

    # Phase 0, task S-3: deprecated server-side metadata fallback for the
    # AI insight endpoints. When False (the default per the push-model API
    # direction), POST /ai/v1/insights/{lookup,regenerate} reject requests
    # that omit the `bundle` block with 400 `metadata_required`. When True,
    # the server falls back to reconstructing a MetadataBundle from the
    # caller's local `library_items` row keyed by identity_hash. The flag
    # exists only for backward compatibility during the OSS push-model
    # migration.
    #
    # DEPRECATED since the Phase 0 release (2026-05-22). Slated for removal
    # in 2 minor releases. When the flag is True at boot, `create_app()`
    # emits both a `DeprecationWarning` (Python tooling channel) and a
    # `logging.warning` (operator channel) naming the env var and the
    # removal window. See `_warn_deprecated_ai_metadata_lookup` in
    # `quinio_server/main.py` and the entry for this variable in
    # `docs/configuration.md`. The push-model contract (clients send `bundle`
    # in the request body) is documented in `docs/sync-api.md` under
    # POST /ai/v1/insights/lookup.
    ai_metadata_server_lookup_enabled: bool = False

    # Quota protection — important when AI_BASE_URL points at a metered/cloud provider
    # (Ollama Cloud subscription, OpenAI, Anthropic, OpenRouter, …). Free-tier Ollama
    # Cloud burns quota the same as a paid API.
    ai_rate_per_min: int = 10  # process-wide token bucket against AI_BASE_URL
    ai_daily_budget: int = 200  # generations per user per UTC day; 0 disables
    ai_regen_daily_limit: int = 3  # tighter ceiling for /insights/regenerate per user/day
    # PR-ζ: /insights/promote per-user, per-UTC-day cap. Process-local
    # counter (no DB row); pod restart resets — acceptable because cost of
    # a promote is dominated by the row-copy, not LLM. 0 disables the limit.
    ai_promote_daily_limit: int = 100
    # Questions each reader may ask per minute about their highlights
    # (POST /ai/v1/highlights/discuss), counted in each server process.
    ai_discuss_rate_per_min: int = Field(10, ge=1)

    # pr-β (Bundle 3, coordinator §3.11): per-user, per-UTC-day cap on
    # POST /ai/v1/profile/refresh. Counted against ai_usage_daily.profile_count.
    # 0 disables the cap entirely.
    ai_profile_refresh_daily_limit: int = 3
    # pr-β (Bundle 3, coordinator §3.7 + §3.14): timeout for one model call of
    # /profile/refresh. Issue #102: the server retries once when the model
    # answers off-schema, and each attempt gets this budget, so a refresh can
    # take up to twice this value.
    ai_profile_timeout_s: float = 90.0

    # Book details and covers (`/details/v1/*`): fill a book's missing details
    # from Open Library, tidy them with one model call and draw a cover for a
    # book that has none. Part of AI: served only when `ai_enabled` is true.
    details_enabled: bool = True
    # Per-reader ceilings per minute, counted in each server process: drawn
    # covers, and lookups plus tidies together.
    details_cover_rate_per_min: int = 30
    details_lookup_rate_per_min: int = 30
    # Painted cover artwork, off by default: an image model paints the
    # background of a drawn cover after a lookup, outside the request, and the
    # server still sets the title and author on it. Its own OpenAI-compatible
    # images provider (`POST {base}/images/generations`), since a chat router
    # may not route images. Needs `details_enabled`. `daily_budget` caps the
    # paintings across the whole server per UTC day.
    cover_art_enabled: bool = False
    cover_art_base_url: str | None = None
    cover_art_api_key: SecretStr | None = None
    cover_art_model: str | None = None
    cover_art_size: str = Field(default="1024x1536", pattern=r"^(?:auto|\d{3,4}x\d{3,4})$")
    cover_art_quality: str | None = Field(default=None, pattern=r"^[a-z]{1,16}$")
    cover_art_daily_budget: int = Field(default=20, ge=0, le=100_000)
    cover_art_timeout_s: float = Field(default=120.0, gt=0, le=600)

    # ---------------------------------------------------------------------
    # PR-B: AI auth abstraction (seam-only). Sync routes unaffected.
    # ---------------------------------------------------------------------
    # Mode of the /ai/v1/* authenticator:
    #   * "basic"  – wraps the existing calibre-web Basic-auth verifier;
    #                tenant_id is always "local". Default.
    #   * "token"  – DEPRECATED (Phase 0, task X-2): HMAC-SHA256 bearer
    #                tokens with claims {iss, aud, exp, iat, sub,
    #                tenant_id, scope?} and a header {alg=HS256, kid}.
    #                Predates the primary AuthBackend abstraction; will be
    #                removed in 2 minor releases. Use
    #                ``QUINIO_SERVER_AUTH_BACKEND=native`` (NativeAuth) as
    #                the long-term replacement. A startup warning fires
    #                when this mode is active with ai_enabled=true.
    ai_auth_mode: Literal["basic", "token"] = "basic"

    # JSON object env var mapping `kid -> secret` (UTF-8 string >= 32 bytes).
    # Required when ai_auth_mode == "token". Multiple kids enable rotation:
    # tokens signed under any listed kid are accepted. Token issuance is NOT
    # implemented here — this server only verifies. Token `sub` claims must
    # be globally unique under the issuer (e.g. tenant-qualified at
    # issuance) since `principal.subject` is stored verbatim in user-scoped
    # tables (preferences, daily quota).
    ai_token_secrets: dict[str, str] | None = None

    # Required when ai_auth_mode == "token". Validated against token `iss`.
    ai_token_issuer: str | None = None

    # Required when ai_auth_mode == "token". Validated against token `aud`.
    ai_token_audience: str | None = None

    # ---------------------------------------------------------------------
    # Phase 0, task S-1: primary AuthBackend selector.
    # ---------------------------------------------------------------------
    # Which AuthBackend resolves ``Depends(current_user_id)``:
    #   * ``"calibreweb"`` (default, OSS) – wraps the existing
    #     :class:`CalibreAuthValidator`. ``Authorization: Basic ...``.
    #     ``user_id`` is the lowercase CWA username.
    #   * ``"native"`` – Quinio Cloud. Email/password + opaque bearer
    #     session tokens. ``user_id`` is ``"native:<NativeUser.id>"``.
    #     Mounts the ``/auth/v1/*`` router; CalibreWeb mode does not.
    #   * "transition" – native login plus Calibre Basic for unbound accounts.
    auth_backend: Literal["calibreweb", "native", "transition"] = "calibreweb"

    # NativeAuth session lifetime. Default 30 days; clients should refresh
    # by logging in again before expiry. No refresh-token mechanism exists
    # at this stage (deferred per spec).
    native_session_ttl_s: int = 30 * 24 * 3600

    # Transition mode only. Lets a reader move their own Calibre reading scope
    # to a new Quinio account from the app, proving ownership with the Calibre
    # login the device already holds (`POST /auth/v1/migrate`).
    self_migration_enabled: bool = False

    # After a reader migrates themselves, how long their other devices may
    # exchange the old Calibre login for a Quinio session. 0 disables claims.
    legacy_claim_days: int = Field(default=30, ge=0, le=365)

    # The one address apps should use for this server. A signed-in app that
    # reaches the server at another address moves itself here.
    canonical_url: str | None = None

    @field_validator("canonical_url")
    @classmethod
    def _canonical_origin(cls, value: str | None) -> str | None:
        if not value:
            return None
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.netloc
            or parts.username
            or parts.query
            or parts.fragment
        ):
            raise ValueError("QUINIO_SERVER_CANONICAL_URL must be an http(s) URL without a query")
        return value.rstrip("/")

    # Issue #102: who may open the server status page (`/quinio-admin`).
    # Comma-separated user ids as the auth backend reports them: the
    # calibre-web username, or `native:<id>` under native auth. Compared
    # case-insensitively. Empty (the default) mounts none of the admin routes.
    admin_users: str = ""

    # Synced catalogs: the keys that encrypt saved catalog logins at rest.
    # JSON object mapping key id to a base64 32-byte key, the same shape as
    # `ai_token_secrets`. The first entry encrypts; every entry decrypts.
    # Kept as text and parsed in `core.catalog_secrets`: a pydantic error on
    # a dict field quotes the raw value, which would print the key at boot.
    catalog_keys: SecretStr | None = None
    # Used when `catalog_keys` is unset; created on first start if missing.
    # Empty means no key file: the keys must come from `catalog_keys`.
    catalog_key_file: str = "/var/lib/quire/catalog.key"
    # Accept plain-http catalog addresses (a catalog on the home network).
    catalog_allow_http: bool = False
    # Quinio Web opens a saved catalog through `/catalogs/v1/catalogs/{id}/fetch`,
    # the server fetching on the browser's behalf. Off leaves sync for phones.
    catalog_proxy_enabled: bool = True
    # Let that fetch reach RFC 1918, CGNAT and IPv6 ULA addresses (a catalog
    # on the home network). Loopback and link-local stay refused.
    catalog_proxy_allow_private: bool = False
    # Fetches per account per minute. A catalog page costs one plus one per cover.
    catalog_proxy_rate_per_min: int = Field(120, ge=1)
    # Fetches in flight at once, all accounts together (each account: 4).
    catalog_proxy_max_concurrent: int = Field(8, ge=1)

    # PDF to EPUB conversion (`/convert/v1/*`). The server takes the upload and
    # keeps every job's state; a separate worker container runs the converter
    # on a folder both of them mount. Off by default.
    convert_enabled: bool = False
    convert_dir: str = "/var/lib/quire-convert"
    convert_max_bytes: int = Field(100 * 1024 * 1024, ge=1)
    convert_max_pages: int = Field(1000, ge=1)
    convert_time_limit_s: int = Field(1200, ge=60)
    # Jobs per account not yet finished, and jobs per account per rolling day.
    convert_max_active_per_owner: int = Field(2, ge=1)
    convert_daily_limit: int = Field(10, ge=1)

    @field_validator("mcp_public_url")
    @classmethod
    def _mcp_public_origin(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        parts = urlsplit(value)
        try:
            port = parts.port
        except ValueError:
            raise ValueError("MCP public URL must be an HTTPS origin") from None
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
            or any(char.isspace() for char in value)
            or parts.netloc.endswith(":")
            or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", parts.netloc)
        ):
            raise ValueError("MCP public URL must be an HTTPS origin")
        authority = parts.netloc.lower()
        if port == 443:
            authority = authority.rsplit(":", 1)[0]
        return f"https://{authority}"

    @field_validator(
        "ai_base_url",
        "ai_api_key",
        "ai_model",
        "cover_art_base_url",
        "cover_art_api_key",
        "cover_art_model",
        "cover_art_quality",
        mode="before",
    )
    @classmethod
    def _blank_means_unset(cls, value: object) -> object:
        """Treat an empty or whitespace-only string as ``None``.

        Compose files and shells hand the container ``""`` for an unset
        variable more often than they omit it. Issue #104.
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("ai_temperature", mode="before")
    @classmethod
    def _optional_temperature(cls, value: object) -> object:
        if isinstance(value, str) and value.strip().lower() in ("", "none"):
            return None
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _log_level_any_case(cls, value: object) -> object:
        """Accept ``info`` as ``INFO``, and read an empty value as the default.

        ``logging.basicConfig`` knows only the capitalised names, so ``info``
        used to stop the server at boot with ``Unknown level``. A name that
        is not a level still fails here, listing the ones that are.
        """
        if isinstance(value, str):
            return value.strip().upper() or "INFO"
        return value


def _dotenv(settings_model: type[BaseSettings] = Settings) -> dict[str, str | None]:
    """The dotenv file(s) ``Settings`` reads, or nothing.

    Same ``env_file`` config and same parser as pydantic-settings, so the
    scan sees exactly the lines the settings object sees. A missing file
    is not an error, just no names.
    """
    env_file = settings_model.model_config.get("env_file")
    if not env_file:
        return {}
    paths = [env_file] if isinstance(env_file, (str, os.PathLike)) else list(env_file)
    values: dict[str, str | None] = {}
    for candidate in paths:
        path = Path(candidate)
        if path.is_file():
            values.update({name: value for name, value in dotenv_values(path).items() if name})
    return values


def _legacy_settings(environ: Mapping[str, str]) -> dict[str, str]:
    """Settings still under their Quire names, by that name, the environment winning.

    Only ``Settings`` reads the dotenv file, so only its prefix counts there.
    """
    found: dict[str, str] = {}
    for source, prefix in ((_dotenv(), "QUIRE_SERVER_"), (environ, "QUIRE_")):
        for name, value in source.items():
            upper = name.upper()
            if (
                value is not None
                and upper.startswith(prefix)
                and _LEGACY_ENV.fullmatch(upper)
                and not _LEGACY_NOT_SETTINGS.fullmatch(upper)
            ):
                found[upper] = value
    return found


def legacy_env_vars(environ: Mapping[str, str] | None = None) -> list[str]:
    """Names of the settings that still use a ``QUIRE_`` name, sorted."""
    return sorted(_legacy_settings(os.environ if environ is None else environ))


def adopt_legacy_env(environ: MutableMapping[str, str] | None = None) -> None:
    """Give each ``QUIRE_`` setting its ``QUINIO_`` name, unless that name is set too.

    ``environ`` defaults to ``os.environ``, which this changes; tests pass a dict.
    """
    env = os.environ if environ is None else environ
    taken = {name.upper() for name in env} | {name.upper() for name in _dotenv()}
    for old, value in _legacy_settings(env).items():
        new = "QUINIO_" + old.removeprefix("QUIRE_")
        if new not in taken:
            env[new] = value


def unknown_env_vars(environ: Mapping[str, str] | None = None) -> list[str]:
    """Find unknown variables in the settings namespaces read at app startup.

    Names are compared case-insensitively to match pydantic-settings. Check
    the process environment and any dotenv files read by the settings models.
    """
    from quinio_server.api.browser_identity import IdentitySettings
    from quinio_server.core.ai.monthly_policy import PolicySettings

    models = (Settings, IdentitySettings, PolicySettings)
    namespaces = {model.model_config["env_prefix"].upper(): model.model_fields for model in models}
    known = COMPOSE_ONLY_ENV_VARS | {
        prefix + name.upper() for prefix, fields in namespaces.items() for name in fields
    }
    names = set(os.environ if environ is None else environ)
    for model in models:
        names.update(_dotenv(model))
    return sorted(
        name
        for name in names
        if (upper := name.upper()) not in known
        and any(
            upper.startswith(prefix) and not _K8S_SERVICE_LINK.fullmatch(upper[len(prefix) :])
            for prefix in namespaces
        )
    )


def _ai_source_names(raw: str | None) -> list[str]:
    """Every name in a ``QUINIO_SERVER_AI_SOURCES`` value, trimmed and lower-cased."""
    return [name for part in (raw or "").split(",") if (name := part.strip().lower())]


def parse_ai_sources(raw: str | None) -> tuple[str, ...]:
    """The retrieval sources a ``QUINIO_SERVER_AI_SOURCES`` value turns on.

    Retrieval matches the names in ``KNOWN_AI_SOURCES`` exactly, so this is
    the one place that reads the setting: case and spaces do not matter,
    unknown names are dropped (``config_warnings`` reports them), and a
    repeated name counts once, in first-seen order. What it returns is both
    what the orchestrator queries and what ``/ai/v1/config`` and
    ``/ai/v1/health`` report.
    """
    return tuple(dict.fromkeys(n for n in _ai_source_names(raw) if n in KNOWN_AI_SOURCES))


def config_warnings(settings: Settings) -> list[str]:
    """Semantic checks that must not crash boot but must not stay silent.

    Pure function so tests can call it with a constructed ``Settings``. Each
    message names the variable to fix and never echoes a value. Native auth
    has no environment prerequisites beyond migrations, which ``/readyz``
    already reports, so there is no check for it here.
    """
    out: list[str] = []
    if settings.ai_enabled:
        missing = [
            name
            for name, value in (
                ("QUINIO_SERVER_AI_BASE_URL", settings.ai_base_url),
                ("QUINIO_SERVER_AI_MODEL", settings.ai_model),
            )
            if not value
        ]
        if missing:
            names = " and ".join(missing)
            verb, pronoun = ("is", "it") if len(missing) == 1 else ("are", "them")
            out.append(
                f"AI is enabled but {names} {verb} not set; the app will report AI as "
                f"unconfigured. Set {pronoun} or set QUINIO_SERVER_AI_ENABLED=false"
            )
        if settings.ai_base_url and not settings.ai_base_url.rstrip("/").endswith("/v1"):
            out.append(
                "QUINIO_SERVER_AI_BASE_URL does not end with /v1; OpenAI-compatible providers "
                "such as Ollama expect for example http://ollama:11434/v1"
            )
        if any(name not in KNOWN_AI_SOURCES for name in _ai_source_names(settings.ai_sources)):
            out.append(
                "QUINIO_SERVER_AI_SOURCES contains a name Quinio does not recognise, so that name "
                f"is ignored; the known names are {' and '.join(KNOWN_AI_SOURCES)}"
            )
    if settings.cover_art_enabled:
        missing = [
            name
            for name, value in (
                ("QUINIO_SERVER_COVER_ART_BASE_URL", settings.cover_art_base_url),
                ("QUINIO_SERVER_COVER_ART_MODEL", settings.cover_art_model),
            )
            if not value
        ]
        if missing:
            out.append(
                f"Cover artwork is enabled without {' and '.join(missing)}; covers stay "
                f"drawn. Set {'it' if len(missing) == 1 else 'them'} or set "
                "QUINIO_SERVER_COVER_ART_ENABLED=false"
            )
        elif not (settings.ai_enabled and settings.details_enabled):
            out.append(
                "QUINIO_SERVER_COVER_ART_ENABLED needs QUINIO_SERVER_AI_ENABLED and "
                "QUINIO_SERVER_DETAILS_ENABLED; covers stay drawn"
            )
    if not settings.progress_enabled and not settings.ai_enabled:
        out.append(
            "QUINIO_SERVER_PROGRESS_ENABLED and QUINIO_SERVER_AI_ENABLED are both false; "
            "only /health and /readyz are served"
        )
    return out


def admin_user_ids(settings: Settings) -> frozenset[str]:
    """The lowercased entries of ``QUINIO_SERVER_ADMIN_USERS``, blanks dropped."""
    return frozenset(
        entry.strip().lower() for entry in settings.admin_users.split(",") if entry.strip()
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


adopt_legacy_env()
