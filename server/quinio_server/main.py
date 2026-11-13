"""FastAPI app factory. Mounts routers conditionally based on deploy mode flags.

PR-A introduces three deploy modes controlled by env vars:
  * QUINIO_SERVER_PROGRESS_ENABLED=true (default) → /sync/v1/* mounted
  * QUINIO_SERVER_AI_ENABLED=true (default) → /ai/v1/* mounted + AI orchestrator wired

Always-on regardless of mode: /health and /readyz.

Provider lazy-import boundary: quinio_server.core.ai.* and quinio_server.api.ai
import only inside the ai_enabled block. quinio_server.api.progress imports only
inside the progress_enabled block. This keeps sync-only and ai-only deploys
from paying the cost of the other domain's modules.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import warnings
from contextlib import AsyncExitStack
from datetime import timedelta

import httpx
from fastapi import Depends, FastAPI

from quinio_server.api import health
from quinio_server.api.middleware import RequestIDMiddleware, RequestSizeMiddleware
from quinio_server.config import (
    Settings,
    admin_user_ids,
    config_warnings,
    get_settings,
    legacy_env_vars,
    unknown_env_vars,
)
from quinio_server.core.auth import CalibreAuthValidator
from quinio_server.core.auth_backend import (
    CalibreWebBasicAuth,
    NativeAuth,
    TransitionAuth,
    lock_calibre_scope,
    require_unbound_calibre_scope,
)
from quinio_server.core.logging_ctx import RequestIdLogFilter
from quinio_server.db.session import configure, make_engine, make_session_factory

logger = logging.getLogger(__name__)


def _warn_deprecated_ai_metadata_lookup(settings: Settings) -> None:
    """Emit a startup deprecation notice for ``ai_metadata_server_lookup_enabled``.

    Phase 0, task S-4: the server-side AI metadata lookup fallback (added by
    task S-3) is the only path on which `quinio_server` still pulls book
    metadata from the operator's own DB instead of accepting it on the
    request body. The Phase 0 push-model contract makes the client the sole
    source of metadata; this flag is the migration escape hatch.

    Deprecated since the Phase 0 release (2026-05-22). Removal target:
    2 minor releases later. Both channels fire so that:

    * `warnings.warn(..., DeprecationWarning)` surfaces in test runs, IDEs,
      and any tooling that opts into `-W error::DeprecationWarning`.
    * `logging.warning` is the channel operators actually read in container
      logs and Loki/Grafana dashboards.

    Fires once at boot. Per-request signalling on the fallback path is
    intentionally NOT added — the operator already has the boot warning,
    and per-request log spam would not change their behavior.
    """
    if not settings.ai_metadata_server_lookup_enabled:
        return
    message = (
        "QUINIO_SERVER_AI_METADATA_SERVER_LOOKUP_ENABLED is deprecated and will be "
        "removed in 2 minor releases. Have clients push metadata via the `bundle` "
        "block on POST /ai/v1/insights/{lookup,regenerate} instead. See "
        "server/README.md and docs/sync-api.md for the push-model contract."
    )
    # stacklevel=3: warn() -> this helper -> create_app() -> caller of create_app().
    # Points the warning at the boot site (e.g. uvicorn factory) rather than this
    # helper, which is the useful frame for tooling.
    warnings.warn(message, DeprecationWarning, stacklevel=3)
    logging.getLogger(__name__).warning(message)


def _validate_ai_auth_settings(settings: Settings) -> None:
    """Fail loudly when token-mode AI auth is misconfigured.

    Called once during create_app() when settings.ai_enabled is true. The
    intent: a hosted multi-tenant deployment that intended token mode but
    forgot the secrets must crashloop rather than silently accept anything.

    Basic mode requires no extra config (today's default).
    """
    if settings.ai_auth_mode != "token":
        return
    secrets = settings.ai_token_secrets
    if not isinstance(secrets, dict) or not secrets:
        raise RuntimeError(
            "QUINIO_SERVER_AI_AUTH_MODE=token requires QUINIO_SERVER_AI_TOKEN_SECRETS "
            "to be a non-empty JSON object mapping kid -> secret"
        )
    for kid, secret in secrets.items():
        if not isinstance(kid, str) or not kid:
            raise RuntimeError(
                "QUINIO_SERVER_AI_TOKEN_SECRETS has an empty kid; "
                "every kid must be a non-empty string"
            )
        if not isinstance(secret, str):
            raise RuntimeError(f"QUINIO_SERVER_AI_TOKEN_SECRETS[{kid!r}] must be a string")
        if len(secret.encode("utf-8")) < 32:
            raise RuntimeError(
                f"QUINIO_SERVER_AI_TOKEN_SECRETS[{kid!r}] is shorter than 32 bytes; "
                "use a random 32+ byte secret"
            )
    if not settings.ai_token_issuer or not settings.ai_token_issuer.strip():
        raise RuntimeError(
            "QUINIO_SERVER_AI_AUTH_MODE=token requires QUINIO_SERVER_AI_TOKEN_ISSUER"
        )
    if not settings.ai_token_audience or not settings.ai_token_audience.strip():
        raise RuntimeError(
            "QUINIO_SERVER_AI_AUTH_MODE=token requires QUINIO_SERVER_AI_TOKEN_AUDIENCE"
        )


def _warn_if_ai_auth_mode_deprecated(settings: Settings) -> None:
    """Phase 0, task X-2: deprecate ``QUINIO_SERVER_AI_AUTH_MODE=token``.

    The AI-only Bearer auth seam predates the primary :class:`AuthBackend`
    abstraction introduced in S-1. ``NativeAuth`` is now the long-term home
    for session-token-based authentication. Token mode of ``AI_AUTH_MODE``
    is being retired with a removal window of two minor releases.

    Only warns when token mode would actually be active — i.e. AI is
    enabled. Operators with stale ``AI_AUTH_MODE=token`` in a sync-only
    ``.env`` are not nagged because the setting is inert for them.

    Emitted **after** ``_validate_ai_auth_settings`` so misconfigured
    token-mode deploys still crashloop with the original ``RuntimeError``
    rather than producing a deprecation warning that gets eaten by the
    subsequent raise.

    The structured ``event=config.deprecated`` suffix matches the existing
    log-style convention so log scrapers can match on a stable key. Never
    log token secrets, issuer, or audience.
    """
    if not settings.ai_enabled:
        return
    if settings.ai_auth_mode != "token":
        return
    msg = (
        "QUINIO_SERVER_AI_AUTH_MODE=token is deprecated and will be removed "
        "in 2 minor releases. Use QUINIO_SERVER_AUTH_BACKEND=native as the "
        "long-term replacement for token-based authentication; existing "
        "HS256 tokens continue to validate during the deprecation window. "
        "See server/README.md for the migration note. "
        "event=config.deprecated setting=QUINIO_SERVER_AI_AUTH_MODE value=token"
    )
    logging.getLogger(__name__).warning(msg)
    warnings.warn(msg, DeprecationWarning, stacklevel=2)


def _collect_config_warnings(settings: Settings) -> list[str]:
    """Plain-language boot warnings, logged once and exposed on GET /health.

    Issue #104. Unknown variables come first because a typo of something the
    operator meant to set is the most common cause; semantic checks from
    ``config_warnings`` follow. Messages name variables, never values, so
    nothing secret can leak through this path.
    """
    messages = [
        f"Unknown setting {name} is ignored; check the spelling against docs/configuration.md"
        for name in unknown_env_vars()
    ]
    messages.extend(
        f"{name} is the old name of QUINIO_{name.removeprefix('QUIRE_')}. It still works "
        "unless the new name is set too; rename it when you next edit the configuration"
        for name in legacy_env_vars()
    )
    messages.extend(config_warnings(settings))
    for msg in messages:
        logger.warning("event=config.warning msg=%s", msg)
    return messages


def _build_ai_authenticator(settings: Settings, validator, auth_backend, session_factory):
    """Build the configured AI authenticator with migrated-scope protection."""
    from quinio_server.api.ai_auth import (
        BackendAiAuthenticator,
        BasicAuthAiAuthenticator,
        TokenAiAuthenticator,
    )

    if settings.ai_auth_mode == "basic":
        if settings.auth_backend == "calibreweb":
            return BasicAuthAiAuthenticator(validator, session_factory)
        return BackendAiAuthenticator(auth_backend)
    # token mode — validation already ran, so secrets/iss/aud are guaranteed.
    assert settings.ai_token_secrets is not None
    assert settings.ai_token_issuer is not None
    assert settings.ai_token_audience is not None
    return TokenAiAuthenticator(
        secrets=settings.ai_token_secrets,
        issuer=settings.ai_token_issuer,
        audience=settings.ai_token_audience,
        session_factory=session_factory,
    )


CONVERT_UPLOAD = re.compile(r"/convert/v1/jobs/[0-9a-fA-F-]{32,36}/source")


def _install_convert(app: FastAPI, settings, session_factory) -> None:
    """Mount ``/convert/v1`` and its sweep, unless the job folder cannot be used."""
    from quinio_server.core import convert

    folder = convert.Folder(settings.convert_dir)
    try:
        folder.prepare()
    except OSError as exc:
        message = (
            "PDF conversion is off: QUINIO_SERVER_CONVERT_DIR cannot be prepared "
            f"({type(exc).__name__}); mount a writable folder there"
        )
        logger.error(message)
        app.state.config_warnings.append(message)
        return
    from quinio_server.api.convert import router as convert_router

    app.state.convert_folder = folder
    app.state.hosting_capabilities["pdf_conversion"] = True
    app.include_router(convert_router, prefix="/convert/v1")
    tasks: list[asyncio.Task] = []

    async def start() -> None:
        tasks.append(asyncio.create_task(convert.run_sweeps(session_factory, folder, settings)))

    async def stop() -> None:
        for task in tasks:
            task.cancel()

    app.router.add_event_handler("startup", start)
    app.router.add_event_handler("shutdown", stop)


def create_app() -> FastAPI:
    settings = get_settings()
    from quinio_server.core.ai.monthly_policy import MonthlyPolicy, PolicySettings

    policy_settings = PolicySettings()
    if settings.auth_backend == "transition" and (
        policy_settings.url or (settings.ai_enabled and settings.ai_auth_mode == "token")
    ):
        raise RuntimeError("Transition auth requires self-hosted account and AI authentication")
    from quinio_server.api.browser_identity import IdentitySettings
    from quinio_server.core.login_guard import LoginGuard

    identity_settings = IdentitySettings()
    logging.basicConfig(level=settings.log_level)
    # Inject request_id into every log record routed through the root
    # handlers. Logger-level filters on the root logger do NOT apply to
    # records propagated up from child loggers, so we attach the filter to
    # the handlers themselves. Idempotent if create_app() runs more than
    # once (e.g., in tests).
    _filter = RequestIdLogFilter()
    for _h in logging.getLogger().handlers:
        if not any(isinstance(f, RequestIdLogFilter) for f in _h.filters):
            _h.addFilter(_filter)

    # Phase 0, task S-4: surface the deprecation of the server-side AI
    # metadata lookup fallback. Fires once at boot when the flag is True;
    # the helper is a no-op otherwise. Placed AFTER logging setup so the
    # operator-channel warning goes through the configured root handler,
    # and BEFORE engine creation so a misconfigured DB URL doesn't
    # accidentally mask the notice.
    _warn_deprecated_ai_metadata_lookup(settings)

    # Issue #104: say at boot what cannot work, instead of failing later with
    # a bare 500. Logged here (after logging setup) and stored on app.state
    # below so /health can repeat it.
    boot_warnings = _collect_config_warnings(settings)

    engine = make_engine(settings.database_url)
    configure(engine)
    session_factory = make_session_factory(engine)

    app = FastAPI(title="quinio-server", version=settings.version)
    app.state.config_warnings = boot_warnings
    app.state.identity_settings = identity_settings
    app.state.canonical_url = settings.canonical_url
    app.state.identity_factory = session_factory
    app.state.native_login_guard = LoginGuard()
    # Synced catalogs are on when `catalog_secrets` is not None. With no key
    # configured, the first start creates one, but only once the database
    # confirms no saved catalog needs a key this server lacks.
    from quinio_server.core.catalog_secrets import create_catalog_key, load_catalog_secrets

    app.state.catalog_secrets, app.state.catalog_key_source = load_catalog_secrets(settings)
    if app.state.catalog_secrets is None:

        async def create_catalog_key_on_start() -> None:
            async with session_factory() as session:
                created = await create_catalog_key(settings, session)
            if created is not None:
                app.state.catalog_secrets, app.state.catalog_key_source = created, "file"

        app.router.add_event_handler("startup", create_catalog_key_on_start)
    hosted_policy = (
        MonthlyPolicy(policy_settings, httpx.AsyncClient(), session_factory)
        if policy_settings.url
        else None
    )
    app.state.hosted_policy = hosted_policy
    app.state.hosting_capabilities = {
        "progress_metadata_sync": settings.progress_enabled,
        "ai_enabled": settings.ai_enabled,
        "ai_policy_enabled": bool(policy_settings.url),
        "book_details": settings.ai_enabled and settings.details_enabled,
        "browser_pairing": bool(identity_settings.public_url),
        "identity_provider_onboarding": bool(identity_settings.oidc_issuer),
        "pdf_conversion": False,
    }

    httpx_client = httpx.AsyncClient(timeout=settings.cwa_probe_timeout_s)
    app.state.httpx_client = httpx_client
    # The CalibreWeb validator is kept constructed unconditionally so that
    # tests overriding ``app.state.auth_validator`` (the pre-S-1 pattern)
    # still work even in NativeAuth deployments. The AI-routes Basic
    # authenticator also relies on its existence. In NativeAuth mode the
    # primary-auth path simply doesn't dispatch through it.
    app.state.auth_validator = CalibreAuthValidator(
        client=httpx_client,
        cwa_base_url=settings.cwa_base_url,
        probe_path=settings.cwa_probe_path,
        positive_ttl_s=settings.auth_cache_positive_ttl_s,
        negative_ttl_s=settings.auth_cache_negative_ttl_s,
        max_entries=settings.auth_cache_max_entries,
    )

    # Phase 0, task S-1: pick the primary AuthBackend before any router
    # mounts so /readyz and the AI-auth wiring below see a consistent
    # picture. Under ``auth_backend=native`` the AI seam delegates to this
    # same backend (see ``_build_ai_authenticator``), so there is no longer a
    # forbidden ``native + ai_auth_mode=basic`` combination to guard against.
    legacy_backend = CalibreWebBasicAuth(app.state.auth_validator, session_factory)
    if settings.auth_backend != "calibreweb":
        backend_type = TransitionAuth if settings.auth_backend == "transition" else NativeAuth
        backend_options = {"legacy": legacy_backend} if backend_type is TransitionAuth else {}
        app.state.auth_backend = backend_type(
            session_factory=session_factory,
            session_ttl_s=settings.native_session_ttl_s,
            cookie_name=identity_settings.cookie_name if identity_settings.public_url else None,
            public_origin=identity_settings.public_url,
            account_allowed=hosted_policy.allow_account if hosted_policy else None,
            **backend_options,
        )
    else:
        app.state.auth_backend = legacy_backend

    resources = AsyncExitStack()
    resources.push_async_callback(engine.dispose)
    resources.push_async_callback(httpx_client.aclose)
    if hosted_policy:
        resources.push_async_callback(hosted_policy.client.aclose)
    app.state.close_resources = resources.aclose
    app.router.add_event_handler("shutdown", app.state.close_resources)

    # Always-on root endpoints (no prefix). Mounted before mode gates so they
    # remain available even when both flags are false.
    app.include_router(health.router)
    from quinio_server.api.web_account import install_web_account

    install_web_account(app, settings, identity_settings)

    # Issue #102: the status page exists only for a deploy that names its
    # admins. No names, no routes, the same 404 as a disabled mode.
    admin_users = admin_user_ids(settings)
    if admin_users:
        from quinio_server.api.admin import ADMIN_PATH, LEGACY_ADMIN_PATH
        from quinio_server.api.admin import router as admin_router

        app.state.admin_users = admin_users
        app.include_router(admin_router, prefix=ADMIN_PATH)
        app.include_router(admin_router, prefix=LEGACY_ADMIN_PATH, include_in_schema=False)

    # Legacy-only deployments leave the native identity routes unmounted.
    if settings.auth_backend != "calibreweb":
        from quinio_server.api.auth import router as auth_router

        app.include_router(auth_router, prefix="/auth/v1")
        from quinio_server.api.account_lifecycle import router as lifecycle_router
        from quinio_server.api.browser_identity import Transactions
        from quinio_server.api.browser_identity import router as browser_router

        app.include_router(browser_router, prefix="/auth/v1")
        app.include_router(lifecycle_router)
        from quinio_server.api.catalogs import router as catalogs_router
        from quinio_server.core.catalog_proxy import FetchSlots, LoginBackoff, RateWindow

        app.include_router(catalogs_router, prefix="/catalogs/v1")
        app.state.catalog_proxy_limit = RateWindow(settings.catalog_proxy_rate_per_min)
        app.state.catalog_proxy_slots = FetchSlots(4, settings.catalog_proxy_max_concurrent)
        app.state.catalog_proxy_backoff = LoginBackoff()
        if settings.auth_backend == "transition" and settings.self_migration_enabled:
            from quinio_server.api.calibre_migration import router as migration_router

            app.state.legacy_claim_window = timedelta(days=settings.legacy_claim_days)
            app.include_router(migration_router, prefix="/auth/v1")
        if identity_settings.oidc_issuer:
            from quinio_server.core.oidc import OIDCClient

            app.state.oidc_client = OIDCClient(
                identity_settings.oidc_settings(),
                transaction_store=Transactions(session_factory),
                http_client=httpx_client,
            )

        # A fenced request holds a connection while its handler uses another.
        # Reserve the pool's overflow capacity for handlers and account administration.
        fence_limit = asyncio.Semaphore(engine.pool.size())

        @app.middleware("http")
        async def closure_fence(request, call_next):
            from fastapi import HTTPException
            from fastapi.responses import JSONResponse
            from sqlalchemy import select

            from quinio_server.db.models import NativeUser

            issuance = request.url.path in {
                "/auth/v1/login",
                "/auth/v1/browser/login",
                "/auth/v1/oidc/start",
                "/auth/v1/oidc/callback",
                "/auth/v1/pairing/exchange",
                "/auth/v1/migrate",
                "/auth/v1/migrate/claim",
            }
            legacy_ai = request.url.path.startswith("/ai/") and settings.ai_auth_mode == "token"
            # A saved-catalog fetch writes nothing and can wait long on another
            # site, so it must not hold a fence slot (and its connection) all
            # that time. The auth backend still refuses a closed account or a
            # revoked or expired session, and the route reads its row and lets
            # the connection go before it contacts the catalog.
            catalog_fetch = (
                request.method == "GET"
                and request.url.path.startswith("/catalogs/v1/catalogs/")
                and request.url.path.endswith("/fetch")
            )
            # A PDF upload can take minutes; the route reads its row, lets the
            # connection go while the body arrives, then checks the row again.
            convert_upload = request.method == "PUT" and CONVERT_UPLOAD.fullmatch(request.url.path)
            if (
                issuance
                or legacy_ai
                or catalog_fetch
                or convert_upload
                or request.url.path in {"/", "/quire"}
                or (
                    request.url.path.startswith("/quire/")
                    and not request.url.path.startswith("/quire/v1/")
                )
                or request.url.path == "/quire/v1/bootstrap"
                or request.url.path.startswith("/internal/")
                or not (
                    request.headers.get("authorization")
                    or request.cookies.get(identity_settings.cookie_name)
                )
            ):
                return await call_next(request)
            try:
                user = await app.state.auth_backend.current_user(request)
                async with fence_limit, session_factory() as session:
                    if user.backend == "calibreweb":
                        await lock_calibre_scope(session, user.user_id, shared=True)
                        await require_unbound_calibre_scope(session, user.user_id)
                        return await call_next(request)
                    row = (
                        await session.execute(
                            select(NativeUser)
                            .where(NativeUser.id == int(user.user_id.split(":")[1]))
                            .with_for_update(read=True)
                        )
                    ).scalar_one_or_none()
                    if row is None or row.closed_at is not None:
                        return JSONResponse(
                            {"detail": "account_closed"},
                            status_code=401,
                            headers={"Cache-Control": "no-store"},
                        )
                    if (
                        hosted_policy
                        and request.method not in {"GET", "HEAD", "OPTIONS"}
                        and (
                            request.url.path.startswith("/sync/")
                            or request.url.path.startswith("/library/")
                            or request.url.path == "/convert/v1/jobs"
                        )
                        and not await hosted_policy.allow_sync(user.user_id)
                    ):
                        return JSONResponse(
                            {"detail": "hosting_subscription_required"}, status_code=403
                        )
                    return await call_next(request)
            except HTTPException as exc:
                headers = exc.headers
                if (
                    settings.auth_backend == "transition"
                    and request.url.path.startswith("/quinio-admin")
                    and exc.status_code == 401
                ):
                    headers = {"WWW-Authenticate": 'Basic realm="Quinio Server", charset="UTF-8"'}
                response = JSONResponse(
                    {"detail": exc.detail}, status_code=exc.status_code, headers=headers
                )
                # An answer about this login is never one to cache.
                response.headers["Cache-Control"] = "no-store"
                return response

    if settings.progress_enabled:
        # Lazy import: only pull progress + library routers when progress mode
        # is on. The `library_items` migration lives on the `progress` alembic
        # branch, so the gate must match for the table to exist.
        from quinio_server.api.agent_highlights import router as agent_highlights_router
        from quinio_server.api.highlights import router as highlights_router
        from quinio_server.api.library import router as library_router
        from quinio_server.api.progress import router as progress_router
        from quinio_server.api.reading_activity import router as reading_activity_router
        from quinio_server.mcp import mount_highlight_mcp

        app.include_router(progress_router, prefix="/sync/v1")
        app.include_router(highlights_router, prefix="/sync/v1")
        app.include_router(library_router, prefix="/library/v1")
        app.include_router(reading_activity_router, prefix="/library/v1")
        app.include_router(agent_highlights_router)
        mount_highlight_mcp(app, settings, session_factory)

    if settings.ai_enabled:
        # PR-B: validate AI auth settings and build the authenticator BEFORE
        # either AI router branch mounts. Token-mode misconfiguration must
        # crashloop here — never silently downgrade to basic. Sync-only
        # deploys (ai_enabled=false) skip this block entirely.
        _validate_ai_auth_settings(settings)
        # Phase 0, task X-2: surface the deprecation only once token mode
        # is known to be valid. Misconfigured token deploys still crashloop
        # via _validate_ai_auth_settings above.
        _warn_if_ai_auth_mode_deprecated(settings)
        app.state.ai_authenticator = _build_ai_authenticator(
            settings, app.state.auth_validator, app.state.auth_backend, session_factory
        )
        # Issue #102: the AI settings an admin can change on the status page.
        # Every AI request first brings the saved values up to date.
        from quinio_server.core.runtime_settings import (
            RuntimeSettings,
            refresh_runtime_settings,
        )

        runtime = RuntimeSettings(settings)
        app.state.runtime_settings = runtime
        ai_router_deps = [Depends(refresh_runtime_settings)]
        from quinio_server.core.rate_limit import RateLimit

        # Questions about highlights, per reader per minute.
        app.state.discuss_limit = RateLimit()

        if settings.ai_base_url and settings.ai_model:
            # Lazy imports: only pull AI modules when AI mode is on AND configured.
            # This is the "provider lazy-import boundary" — keeps the openai-client
            # surface (httpx wrapper today; possibly the openai SDK tomorrow) and
            # the Wikipedia/OpenLibrary clients out of sync-only deploys.
            from quinio_server.api.ai import router as ai_router
            from quinio_server.core.ai._compat import _resolve_prompt_version
            from quinio_server.core.ai.client import AIClient
            from quinio_server.core.ai.health_state import AiHealthState
            from quinio_server.core.ai.retrieval import Retriever
            from quinio_server.core.ai.service import InsightOrchestrator

            ai_client = AIClient(
                base_url=settings.ai_base_url,
                api_key=settings.ai_api_key,
                model=settings.ai_model,
                temperature=settings.ai_temperature,
            )
            # Issue #102: the admin status page's "test connection" button
            # probes through this same client.
            app.state.ai_client = ai_client
            # PR5: process-local reachability holder, fed by chat_structured +
            # retrieval calls. Exposed via GET /ai/v1/health.
            ai_health = AiHealthState()
            app.state.ai_health = ai_health

            def retriever_factory(s):
                return Retriever(
                    session=s,
                    timeout_s=settings.ai_retrieval_timeout_s,
                    health_state=ai_health,
                )

            orch = InsightOrchestrator(
                ai=ai_client,
                retriever_factory=retriever_factory,
                # The Reader Profile's discovery step looks up the works of
                # the reader's top authors on Open Library. Without it the
                # orchestrator skips that step and every profile came back
                # with no discovery recommendations.
                profile_retriever_factory=retriever_factory,
                sources_enabled=runtime.sources,
                model_id=settings.ai_model,
                # PR-ε / coordinator §3.1 / Lock #19: the in-code constant
                # ``prompts.PROMPT_VERSION`` is the source of truth. The legacy
                # default value ``"1"`` is treated as "unset" so the constant
                # wins. Any other value (set in an env override) is honored as
                # an emergency rollback per Lock #2.
                prompt_version=_resolve_prompt_version(settings.ai_prompt_version),
                max_concurrency=settings.ai_max_concurrency,
                ai_timeout_s=settings.ai_timeout_s,
                # Issue #102: /profile/refresh quotes this variable in its 504
                # body, so the orchestrator must run on it rather than on the
                # constructor default.
                profile_timeout_s=settings.ai_profile_timeout_s,
                # The constructor default (3) used to apply whatever the
                # operator set.
                profile_refresh_daily_limit=settings.ai_profile_refresh_daily_limit,
                rate_per_min=settings.ai_rate_per_min,
                daily_budget=settings.ai_daily_budget,
                regen_daily_limit=settings.ai_regen_daily_limit,
                health_state=ai_health,
                # Per-task session factory: `_retrieve` mints a fresh
                # AsyncSession per source-lookup so wikipedia + openlibrary
                # don't race on a single asyncpg connection.
                session_factory=session_factory,
                monthly_policy=hosted_policy,
            )
            app.state.ai_orchestrator = orch
            provider_orchestrators = {}
            provider_health = {"default": ai_health}
            for provider in settings.ai_providers:
                provider_state = AiHealthState()
                provider_health[provider.id] = provider_state
                provider_orchestrators[provider.id] = orch.with_provider(
                    ai=AIClient(
                        base_url=provider.base_url,
                        api_key=os.environ[provider.key_env],
                        model=provider.model,
                        temperature=provider.temperature,
                    ),
                    # Different endpoints can serve identically named models.
                    model_id=f"{provider.id}:{provider.model}",
                    health_state=provider_state,
                )
            app.state.ai_provider_orchestrators = provider_orchestrators
            app.state.ai_provider_health = provider_health
            for provider_orch in provider_orchestrators.values():
                runtime.on_change(
                    lambda target=provider_orch: target.apply_tunables(
                        ai_timeout_s=runtime.get("ai_timeout_s"),
                        profile_timeout_s=runtime.get("ai_profile_timeout_s"),
                        sources_enabled=runtime.sources,
                        rate_per_min=runtime.get("ai_rate_per_min"),
                        daily_budget=runtime.get("ai_daily_budget"),
                        regen_daily_limit=runtime.get("ai_regen_daily_limit"),
                    )
                )
            runtime.on_change(
                lambda: orch.apply_tunables(
                    ai_timeout_s=runtime.get("ai_timeout_s"),
                    profile_timeout_s=runtime.get("ai_profile_timeout_s"),
                    sources_enabled=runtime.sources,
                    rate_per_min=runtime.get("ai_rate_per_min"),
                    daily_budget=runtime.get("ai_daily_budget"),
                    regen_daily_limit=runtime.get("ai_regen_daily_limit"),
                )
            )
            # Issue #102: a provider failure used to escape as a bare 500.
            # Now it is a 502/504 with a code, a sentence and a hint.
            from quinio_server.api.ai_errors import register_provider_error_handler

            register_provider_error_handler(app, model=settings.ai_model)
            app.include_router(ai_router, prefix="/ai/v1", dependencies=ai_router_deps)
        else:
            # AI enabled but missing base_url/model — still mount the router
            # so the /ai/v1/config endpoint can report `configured: false`.
            # The authenticator is already wired above, so token-mode deploys
            # still require valid Bearer tokens on /config (no silent downgrade).
            from quinio_server.api.ai import router as ai_router
            from quinio_server.core.ai.health_state import AiHealthState

            # Attach an empty holder so GET /ai/v1/health returns an all-null
            # snapshot rather than the "defensive empty body" branch.
            app.state.ai_health = AiHealthState()
            app.include_router(ai_router, prefix="/ai/v1", dependencies=ai_router_deps)

        if settings.details_enabled:
            # Book details and designed covers share the AI router's auth,
            # opt-in and allowance; with AI unconfigured they answer 503.
            from quinio_server.api.details import CoverCache
            from quinio_server.api.details import router as details_router
            from quinio_server.core.ai.details import RecentFailures

            app.state.details_cover_limit = RateLimit()
            app.state.details_lookup_limit = RateLimit()
            app.state.details_covers = CoverCache()
            app.state.details_failures = RecentFailures()
            app.state.cover_artist = None
            if (
                settings.cover_art_enabled
                and settings.cover_art_base_url
                and settings.cover_art_model
            ):
                from quinio_server.core.cover_art import CoverArtist, ImageProvider

                key = settings.cover_art_api_key
                artist = CoverArtist(
                    ImageProvider(
                        base_url=settings.cover_art_base_url,
                        api_key=key.get_secret_value() if key else None,
                        model=settings.cover_art_model,
                        size=settings.cover_art_size,
                        quality=settings.cover_art_quality,
                        timeout_s=settings.cover_art_timeout_s,
                    ),
                    session_factory,
                    daily_budget=settings.cover_art_daily_budget,
                )
                app.state.cover_artist = artist
                resources.push_async_callback(artist.aclose)
            app.include_router(details_router, prefix="/details/v1", dependencies=ai_router_deps)

    if settings.convert_enabled:
        _install_convert(app, settings, session_factory)

    # Middleware: registered LAST is OUTERMOST in ASGI execution order.
    # We want RequestID outermost so it can attach X-Request-ID to ANY
    # response (including 413s from RequestSize). So add RequestSize first,
    # then RequestID.
    app.add_middleware(
        RequestSizeMiddleware,
        max_bytes=settings.max_request_bytes,
        # The PDF upload is the one body allowed past the global limit.
        routes=[("PUT", CONVERT_UPLOAD, settings.convert_max_bytes)],
    )
    app.add_middleware(RequestIDMiddleware)

    from quinio_server.web import install_web

    install_web(app, enabled=settings.web_enabled, at_root=settings.web_at_root)
    return app


app = create_app()
