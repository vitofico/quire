# Development

## Prerequisites

- **Docker** — Android builds run inside the project image via `scripts/dgradle`,
  and the server's tests use testcontainers for Postgres.
- **uv** — for the Python sync server (`server/`).
- A calibre-web instance reachable from your dev device (for end-to-end OPDS
  testing). Optional for unit tests.

The host JDK and Android SDK are not required — `scripts/dgradle` provides
both.

## Android

### `scripts/dgradle`

`scripts/dgradle` runs Gradle inside `quire-build:latest`, an image
built from the project's `Dockerfile` (Eclipse Temurin 21 + Android cmdline
tools, platform 35, build-tools 34.0.0).

```sh
scripts/dgradle :app:assembleDebug
scripts/dgradle test
scripts/dgradle :core:identity:test
scripts/dgradle lint
```

First invocation builds the image (~5 minutes on Apple Silicon under Rosetta).
The Gradle and Android caches live in named Docker volumes
(`quire-gradle-cache`, `quire-android-cache`, `quire-m2-cache`) so rebuilds are
fast.

Use `scripts/dgradle` rather than the host `./gradlew` — host JDK/SDK drift
will produce confusing failures.

### Configuring the app

The app needs no compile-time configuration. On first launch it asks
the user for their calibre-web base URL, username, and password; those
go into the Android Keystore and drive both OPDS browsing and sync.

For host (non-Docker) builds you may need a `local.properties`
pointing Gradle at your Android SDK:

```sh
cp local.properties.template local.properties
# Edit sdk.dir if Gradle can't find your SDK.
```

`scripts/dgradle` provides its own SDK and ignores `local.properties`.

### Module layout

```
:app           Compose UI, navigation, DI wiring
:auth          Keystore-backed calibre-web Basic credential store
:core:identity Document identity (hash + dc:identifier normalization)
:core:model    Domain types
:data:local    Room DB, DAOs, sync outbox
:data:opds     calibre-web OPDS client
:data:sync     quinio-server REST client + WorkManager job
:data:library  quinio-server /library/v1 HTTP client (stats today)
:reader        Readium navigator integration
```

`:core:identity` is intentionally tiny and dependency-light — its rules are
shared spec with the server, and both have unit tests against an identical
fixture set.

### Tests

```sh
scripts/dgradle test                         # all unit tests
scripts/dgradle :core:identity:test          # one module
```

Identity fixtures live in `core/identity/src/test/resources` and mirror the
Python fixtures in `server/tests/`. If you change one, change the other.

### Interface translations

English UI copy lives in `app/src/main/res/values/strings*.xml`. Spanish,
Italian, French and German have matching feature files in `values-xx/`.
Add languages with `scripts/new-translation <qualifier>`; AGP discovers them
and generates the Android per-app language configuration. Keep app-owned
sentences in these resources. ViewModels carry `UiText` resource references,
resolved at display time so a locale change does not leave cached English copy.
Server diagnostics and book/catalog content remain dynamic text.

`StringParityTest` runs in the normal test suite and validates every locale's
keys, nonblank values, format arguments, plurals and arrays. `UiTextTest` checks
actual Android resource selection, formatting and fallback. See the
[translation guide](translating.md) for contributor instructions.

### Lint

```sh
scripts/dgradle lint
```

### Building an APK

```sh
scripts/dgradle :app:assembleDebug
# app/build/outputs/apk/debug/app-debug.apk
```

Local builds use the checked-in `VERSION_NAME` and `VERSION_CODE` in
`gradle.properties`; debug builds add `-debug` to the version name and use the
separate `io.theficos.quire.debug` package. CI bumps the static CalVer before its
main build. Release builds are unsigned unless all four signing variables are
explicitly configured. See [release.md](release.md) for offline local signing
and F-Droid reproducibility verification.

The release tooling's fast checks need only Python 3.11 or newer:

```sh
python3 -m unittest discover -s scripts/tests -p 'test_*.py'
python3 scripts/android-release.py
```

## Sync server (`server/`)

### Setup

```sh
cd server
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
```

### Run

```sh
uv run uvicorn quinio_server.main:app --reload
```

Listens on `http://localhost:8000`. Configuration is via environment variables;
see `quinio_server/config.py` for the full list. At minimum:

```
QUINIO_SERVER_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/quire
QUINIO_SERVER_CWA_BASE_URL=https://library.example.com
# Optional, defaults shown:
QUINIO_SERVER_CWA_PROBE_PATH=/opds
QUINIO_SERVER_CWA_PROBE_TIMEOUT_S=3.0
QUINIO_SERVER_AUTH_CACHE_POSITIVE_TTL_S=60
QUINIO_SERVER_AUTH_CACHE_NEGATIVE_TTL_S=10
# Deploy-mode flags (PR-A). Both default true → full-stack.
QUINIO_SERVER_PROGRESS_ENABLED=true
QUINIO_SERVER_AI_ENABLED=true
# Request-size cap enforced by RequestSizeMiddleware (default 1 MiB). Bodies
# above this return 413.
QUINIO_SERVER_MAX_REQUEST_BYTES=1048576
# AI auth seam (PR-B). Default 'basic' wraps the calibre-web Basic verifier;
# 'token' enables HMAC-SHA256 bearer-token verification for hosted multi-tenant.
QUINIO_SERVER_AI_AUTH_MODE=basic
# Required only when AI_AUTH_MODE=token. JSON object mapping kid -> secret
# (UTF-8 string, >= 32 bytes). Multiple kids enable rotation:
# QUINIO_SERVER_AI_TOKEN_SECRETS='{"v1":"…32+ bytes…","v2":"…"}'.
# QUINIO_SERVER_AI_TOKEN_ISSUER and QUINIO_SERVER_AI_TOKEN_AUDIENCE are also required
# in token mode; missing/short config crashloops the process on startup.
```

Every request flows through `RequestIDMiddleware`, which reads or generates an
`X-Request-ID` header, binds it into a `contextvars` ContextVar so logs include
it, and echoes it back on the response (including error responses).

### Tests

```sh
uv run pytest                    # unit + integration
uv run pytest tests/unit         # unit only
uv run pytest -k progress        # filter
```

Integration tests spin up Postgres via testcontainers — Docker must be
running.

### Migrations

```sh
uv run alembic revision --autogenerate -m "add foo"
uv run alembic upgrade head
```

In containers, the entrypoint calls `python /app/scripts/migrate.py`, a wrapper
that upgrades the unlabeled `0001..0004` backbone, then runs
`alembic upgrade <branch>@head` for each enabled+materialized branch
(`progress`, `ai`). Today's heads: `ai@head=ai_004_themes` (PR3, 2026-05-17),
`progress@head=progress_001_library_items`. See `server/migrations/README.md`
for the branch-label convention and the `--splice` rule for adding the first
migration on a new branch.

### Lint / format

```sh
uv run ruff check
uv run ruff format
```

### Module layout

```
quinio_server/
  api/
    health.py        /health, /readyz (root-mounted, no /sync prefix)
    progress.py      /sync/v1/progress
    library.py       /library/v1/items (PUT/GET/DELETE; progress-mode-gated)
    library_schemas.py
    ai.py            /ai/v1/* (config, preferences, insights/*, health)
    ai_schemas.py
    ai_auth.py       AiPrincipal + BasicAuthAiAuthenticator + TokenAiAuthenticator (PR-B seam)
    middleware/
      request_id.py  X-Request-ID propagation
      request_size.py 413 on bodies above QUINIO_SERVER_MAX_REQUEST_BYTES
    # bookmarks.py — planned
    # documents.py   — /documents/alias, alias reconciliation (planned)
  core/
    auth.py          Basic-header validator (probes calibre-web /opds, TTL-cached)
    identity.py      Identity normalization (mirrors :core:identity)
    ai/
      identity.py    resolve_identity / register_alias / reconcile_aliases (PR2)
      health_state.py In-memory tri-state provider + retrieval reachability holder (PR5)
      service.py     InsightOrchestrator
      retrieval.py   Wikipedia + OpenLibrary grounding clients
      client.py      OpenAI-compatible chat client
      prompts.py     PROMPT_VERSION + prompt assembly
    # merge.py       — record-level LWW for bookmark alias merge (planned)
  db/
    models.py        SQLAlchemy models
    session.py
  main.py            FastAPI app factory
migrations/          Alembic (backbone 0001..0004 + branches: progress_*, ai_*)
tests/
  unit/
  integration/       Real Postgres via testcontainers
```

## CI

Android and server validation workflows in `.github/workflows/`:

- `android-ci.yaml` — fires on Android-relevant paths. Assembles debug APK,
  runs release-tooling checks, `test` and `lint`, uploads the debug APK and tags
  `vYYYY.MM.DD.<run>` on pushes to `main`. Its release job verifies and publishes
  the signed APK, checksum and source identity record.
- `server-ci.yaml` — fires on `server/**`. Runs `pytest` and `ruff`, plus a
  three-mode boot smoke (full / sync-only / AI-only) that verifies each mode's
  router set and migration heads against a fresh Postgres.

`release-apk.yaml` is a manual repair workflow for missing assets on an existing
tag; it never overwrites existing asset bytes.

Both validation workflows use path filters so an Android-only change doesn't run server
CI and vice versa. A consequence: server-only PRs do NOT cut a release —
release tagging is gated on Android-relevant paths.

## Releases

Pushes to `main` that touch Android paths produce:

- An uploaded debug APK artifact named `app-debug-<version>`.
- A `vYYYY.MM.DD.<run>` git tag.

Server is deployed via the cluster's Kustomize app
(`applications/quire-server/`); see the cluster repo for the rollout flow.

For non-Kubernetes self-hosters, `server/` ships two reference
docker-compose files matching the deploy-mode table above:
`docker-compose.yml` (minimal: postgres + quinio-server, bring your own
proxy) and `docker-compose.full.yml` (Caddy-fronted postgres +
calibre-web + quinio-server with TLS behind one base URL, mirroring the
k8s ingress). See `docs/configuration.md` for env-var setup and
`server/README.md` for smoke commands.

## Open catalogs

`catalogs/open-catalogs.json` is the short list of free, legal OPDS catalogs
that the Android app and Quinio Web offer to add in one tap. Both read it at
build time; nothing fetches the list at run time. Each entry has an `id`, a
`name`, an `https` feed `url`, the BCP 47 `languages` of its books, what it
`offers` (`public_domain`, `public_domain_us` or `open_licence`), its `home`
page, shown as a link on each row, and a one-line `description` in every app
language. An optional `search` is a `{searchTerms}` template on the catalog's
own host: both apps search with it when the catalog's OpenSearch description
cannot be read. Project Gutenberg needs one, because its feeds link
`/catalog/osd-books.xml`, which answers `404`.

Only add a catalog that answers without a login over `https`, offers EPUBs on
its own origin and has legally free content. Before changing the list, run the
live check, which fetches each catalog the way Quinio Web's server does:

```sh
PYTHONPATH=server uv run --project server python scripts/check-open-catalogs.py
```

Project Gutenberg leads the list as `public_domain_us` (its books are public
domain in the US, not everywhere). There is one entry, its main feed: it
searches and browses books in every language, so a language search of its own
for each reader language would only repeat it. It was added on 2026-11-26 while
gutenberg.org answered only `503` for maintenance; the live check first passed
for it on 2026-12-05. The hand-written
`data/opds/src/test/resources/opds/open-gutenberg-root-handwritten.xml` is still
to be replaced with a trimmed copy of the live root.

## Conventions

- **Commit messages**: gitmoji + conventional commits, e.g.
  `:sparkles: feat: progress sync server (FastAPI + deploy)`.
- **Identity rules** (Kotlin and Python) must stay in lockstep — fixture
  parity is the only enforcement, so update both sides together.
- **Migrations are append-only.** Once a migration ships to any environment it
  is immutable; create a new one to change anything.


## Browser client

Use Node 26 and the pnpm version pinned in `web/package.json`. From `web/`, run `pnpm install --frozen-lockfile` and `pnpm dev`, then open the printed development URL under `/quire/`. Vite forwards Quinio API requests to the local server on port 8000. A local EPUB import works independently of a server account.

Run `pnpm test`, `pnpm typecheck` and `pnpm build`. To run the browser suites, install the Playwright browsers with `pnpm exec playwright install` and run `pnpm test:e2e`. Run the packaged-server smoke as well when changing assets, offline storage or proxy routing. [Server guide](../server/README.md)

The browser client uses React, TypeScript and Vite. Book parsing and OPDS are in `web/src/books/`, rendering and Android-compatible anchors in `web/src/reader/`, and account-scoped IndexedDB and sync in `web/src/data/`. The `web/src/account/` code owns browser identity and catalog credentials. Optional AI operations use the active account transport in `web/src/discovery/`.

Client code follows the repository's Apache-2.0 license. The server retains its AGPL-3.0-only license. The web settings include source and license links. The browser distribution includes the license text for its bundled runtime dependencies.
