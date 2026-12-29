# Repository Guidelines

## Project Structure & Module Organization

`apps/market-web/` contains the public Vue 3 market UI managed by Vite Plus (`vp`). Source lives in `src/`, with `components/`, `views/`, `router/`, `stores/`, `utils/`, `types/`, and `assets/theme.css`; static assets belong in `public/`. `apps/api/` contains the FastAPI service, with `app/main.py`, shared schemas, auth, configuration, OpenAPI filtering, and storage helpers. API tests live in `apps/api/tests/`. Project documentation is under `docs/`. Keep server-owned plugin data and runtime state out of this repository.

## Build, Test, and Development Commands

- `npm install` installs workspace and frontend dependencies.
- `uv sync --project apps/api` installs API dependencies for Python 3.11+.
- `npm run dev:web` starts the market UI.
- `npm run dev:api` starts FastAPI on `127.0.0.1:8787`.
- `make build-web` builds the frontend bundle.
- `make test-api-unit` runs API unit tests without services.
- `make test-api-integration` runs API integration tests with isolated PostgreSQL and Redis.
- `make test-api` runs both API lanes and checks the selection reports.
- `make test-web` runs frontend Vitest tests.
- `make check-api` runs Ruff and basedpyright with the committed baseline locked.
- `make check-web` runs `vp check`.

Frontend tooling is routed through Vite Plus. Use the npm scripts above, or the package scripts in `apps/market-web/package.json` (`vp dev`, `vp build`, `vp preview`, `vp test --run`); do not call `vite` or `vitest` directly. `apps/market-web/package.json` declares the supported npm version range through `devEngines`, so use a compatible npm version when local npm rejects a frontend command.

## Coding Style & Naming Conventions

Use small, single-purpose modules and prefer existing local patterns. Python code uses four-space indentation, type hints for public helpers, Ruff with a 100-character line length, and Python 3.11 syntax. Vue code should use TypeScript, Composition API patterns, Pinia for shared state, and Vue Router for navigation. Keep plugin IDs in the `astrbot_plugin_<name>` pattern. API routes stay under `/v1/*`, with explicit admin and core-admin paths.

## Testing Guidelines

Backend tests use pytest with `TestClient` for synchronous HTTP flows and explicit `unit` / `integration` marks. Use `make test-api` after backend changes and `make build-web` after visible UI or routing changes.

A test exists to catch a concrete mistake in this codebase and to keep a boundary intact. Never write, run, or keep a test for the sake of "running tests", coverage numbers, or test count. Before adding a test, be able to name the specific accident it prevents (for example cross-owner deletion, concurrent duplicate publication, auto-approve bypass, or privilege escalation). If you cannot name one, or the test cannot turn red when that accident happens in our code, delete it outright — never keep a meaningless test because it is fast or small, and never replace deleted filler with new filler. Removing tests that cannot prevent real failures is expected cleanup, not a coverage regression.

Permanent regression tests vs one-off verification: commit a test only when a future code change could break the same behavior again (for example RBAC/ownership checks, input-parsing edge cases, concurrency idempotency, or review-routing invariants). Verification written for a single historical event — such as a migration or data backfill that production has already executed and will never run again, a one-off snapshot upgrade rehearsal, or a throwaway experiment — may and often should be run once, but must not be committed into `apps/api/tests/` or any tracked source/test tree where it masquerades as an important permanent contract. Run one-off scripts from an untracked path outside tracked test directories (for example `plan/` or `/tmp`), record the environment, command, and result in the PR description or a verification record under `plan/` as evidence, and never keep the script in tracked test sources for reference. Do not confuse this with code-defect regression tests: a test that reproduces a bug in code that still exists and can regress stays in the repository.

Do not add or keep tests that assert:
- **Framework, library, or stdlib behavior we do not own**: FastAPI/Pydantic/Starlette/httpx mechanics such as `maxItems` echoed from `Field(...)`, `ValidationError` or `too_long` strings from declarative field bounds, trivial 200/422 checks proving only that Pydantic validated input, or JSON serialization round-trips. Test our custom validators and cross-field rules, not Pydantic itself.
- **Tautologies, echoes, or "did not crash"**: enum members belonging to their own enum, constants compared against copies of themselves, echoed query parameters such as `limit`/`offset`, trivial arithmetic on in-memory lists, mocks asserting the return value the test configured on them, or assertions stopping at `status_code == 200` or `result is not None`. Assert transformed outcomes and business invariants.
- **Frozen migration history**: never hardcode the full `discover_schema_migrations()` version list, assert substrings of historical `app/migrations/*.sql` text, or replay historical upgrade chains (`001` onward) on empty databases in pytest. Test migration-runner rules (duplicate versions, applied checksum mismatch) with in-memory inputs only; verify a new migration once against a restored pre-upgrade copy of real data during release preparation. Never delete `app/migrations/*.sql` files to clean up tests: fresh installs and incremental upgrades still execute them.
- **Duplicate logic matrices inside expensive shells**: run routing, policy, and state-machine branch matrices directly against the deciding function. Reserve HTTP + PostgreSQL/Redis/uvicorn E2E for minimal link smoke tests proving components are actually wired. Test full invalid-input tables in the shared validator, and only one representative bad input per entry point to prove the entry point calls that guard.

Real boundaries and fixtures:
- **Never fake persistence or concurrency boundaries**: `InMemoryMarketStore` and fake connections cannot prove PostgreSQL constraints, row or advisory locks, transaction isolation, multi-connection races, or Redis TTL/atomicity. Tests claiming those properties must run against real PostgreSQL/Redis or be deleted, never pass against fakes.
- **No silent skips presented as coverage**: integration tests required in CI must fail, not `pytest.skip`, when PostgreSQL/Redis is unavailable. Do not split CI by filename globs such that integration tests skip in one command and are never selected by another.
- **Isolate test infrastructure**: use databases/schemas and Redis DBs or key namespaces owned by the test run (isolated per parallel worker, never production or shared developer data, never Redis db0). Tests must never reach `https://plugins.eloina.cn`, send real email, or call real GitHub/webhook endpoints.
- **Keep real safety tripwires even when tiny**: one-line assertions guarding dangerous defaults or security allowlists (for example `ADVISORY_OPTIONAL_CHECKS` membership, GitHub users never auto-becoming core admins, cross-user resource isolation) prevent real configuration or authorization accidents and must not be deleted as "constant tests".
- **Use FastAPI lifespans and async boundaries correctly**: use `with TestClient(app) as client:` when lifespan or startup state is used (plain `TestClient` skips lifespan and opens a temporary portal per request). In `async def` tests use `@pytest.mark.anyio` with `AsyncClient(transport=ASGITransport(app=app))` instead of calling `TestClient` or nesting `asyncio.run`. Override external calls via `app.dependency_overrides` (cleared on teardown) or injected clients with `MockTransport`, not monkeypatches on global `httpx` transport classes (Starlette `TestClient` may import `httpx2` or `httpx`).

After route, navigation, head metadata, sitemap, runtime HTML injection, or cache-header changes, verify a unique title, description, canonical and absolute Open Graph image; exactly one H1; crawlable `<a href>` navigation; query-backed search and pagination; listed plugin and active author URLs in `/sitemap.xml` and runtime-injected HTML; `noindex,nofollow` on private routes; a real 404 for unknown paths; and the expected Cache-Control class for HTML, fingerprinted assets, public static assets, APIs, plugin feeds, and crawler files.

## AGENTS.md Maintenance

Keep this file limited to long-lived repository rules. Put one-time plans, migrations, audits, and temporary operational notes in a dedicated document under `docs/`, delete them when obsolete, and reference them here in at most one sentence when a durable pointer is useful.

## SEO Requirements

SEO requirements are merge-blocking for public UI changes.

- Indexable content must have its own URL route; never make a modal or drawer the only entry. Admin, setup, settings, personal, and notification routes must emit `noindex,nofollow`.
- Internal navigation must use `<router-link>` or `<a href>`, never click-only navigation. Search and pagination state must be represented in URL query parameters.
- Every public page must use `@unhead/vue` `useHead` through the local SEO helper to set a unique Chinese `{页面名} - {品牌名}` title, description, self-referencing canonical URL, and Open Graph metadata. Plugin details require `SoftwareApplication` JSON-LD; the homepage requires `WebSite` plus `SearchAction`.
- `og:image` must be an absolute URL to a 1200x630 PNG. Relative URLs and SVG Open Graph images are forbidden.
- Every page must contain exactly one H1: the homepage positioning statement or the plugin display name. Images require descriptive alt text.
- `/sitemap.xml` and `/robots.txt` are generated dynamically by FastAPI at runtime from listed plugins and the configured runtime `WEB_URL` (never from untrusted `Host` / `X-Forwarded-Host` headers). Production deployments must configure `WEB_URL` to the public origin so canonical URLs, Open Graph tags, JSON-LD, sitemap, and robots stay accurate.
- Unknown paths (including legacy 2-segment `/plugin/{id}` paths) must return an actual HTTP 404. A blanket SPA fallback with status 200 is forbidden.
- Public content pages are served through FastAPI runtime HTML injection (`apps/api/app/seo_render.py`) using `<!-- SSR_HEAD_START -->`, `<!-- SSR_HEAD_END -->`, and `<!-- SSR_BODY -->` markers in `index.html`. Register every new public route in both runtime HTML rendering and dynamic `/sitemap.xml`.
- Head metadata has one source of truth: FastAPI runtime injection renders initial `<head>` metadata from runtime site config (`WEB_URL`, `SITE_NAME`, `SITE_DESCRIPTION`), client-side `@unhead/vue` `useHead` via `useSeo.ts` owns runtime updates from `siteConfig`, `applySiteConfig()` must not manipulate `<head>` directly, backend brand defaults must match the static fallback title, and favicon MIME type must match its file.

## Cache Requirements

The origin must explicitly classify every response with Cache-Control; CDN behavior is fallback only and must not override origin policy. Fingerprinted `/assets/*` files use `public, max-age=31536000, immutable`; HTML uses `public, max-age=0, must-revalidate`; non-fingerprinted public static assets in `dist/` (such as `/og-cover.png`, `/logo.webp`, `/font/*`) use `public, max-age=3600`; APIs default to `private, no-store` with explicitly reviewed public exceptions; plugin feeds use `public, max-age=300`; and sitemap/robots/llms files use `public, max-age=3600`. Every new endpoint or static directory must be assigned a class and covered by a response-header test.

## Commit & Pull Request Guidelines

Recent commits use concise imperative subjects, for example `Improve plugin card display and logo fallback` or `Add role-aware API docs endpoints`. Keep commits focused. PRs should describe the affected API or UI surface, link issues when available, list validation commands, and include screenshots for visible UI changes.

## Security & Configuration Tips

Do not commit GitHub OAuth secrets, API keys, Redis data, PostgreSQL dumps, session cookies, `.env` files, `node_modules/`, `.venv/`, or build output. PostgreSQL is the durable market store; Redis handles sessions, OAuth state, cache, and rate limits. First-run setup creates the internal core admin account; GitHub users must not become core admins automatically. Plugin owners may edit only their own listings, while normal admins are limited to moderation actions.
