# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). Dates come from the git history.
Upgrade steps: [docs/upgrade.md](docs/upgrade.md).

## [Unreleased]

### Added

- `scripts/test-db.sh` (also a prerequisite of `make test-fast` and
  `make test-full`): makes the tests' PostgreSQL server reachable and is safe
  to re-run. It starts the compose dev database when Docker is available and
  otherwise an embedded PostgreSQL 16 with pgvector (the `pgserver` wheel), so
  the database-backed suite also runs where there is no Docker daemon. A bare
  `pytest` run uses the same script when the server is not listening
  (`tests/support/db.py`; `MCPR_AUTOSTART_TEST_DB=0` opts out), so the suite no
  longer half-fails on a checkout with no database.

- `POST /api/v1/policy-rules/preview` (admin): the advisory, read-only impact
  of creating, patching or deleting one policy rule for its agent, decided by
  the same matcher as the live evaluator and never an authorization input.

### Fixed

- `uv.lock`: `filelock` at the patched 4.3.0 and `transformers` at 5.25.0, so
  dependency-review and pip-audit stop flagging the lock (GHSA-5qxg-3g64-7g62,
  GHSA-gqj6-5294-r46r, GHSA-8f2v-28m2-26xx for `filelock` 4.0.12 and
  GHSA-p9cj-vqc4-6qf6 for `transformers` 5.19.0). The dependabot re-resolve of
  `filelock` to 4.3.0 (merge #49, the first change of the first red nightly) is
  kept rather than reverted: the nightly regression was the lock churn, and
  this lock re-resolves with zero diff (`uv lock --check` and `uv lock` both
  clean). `transformers` 5.25.0 drags the rest of the `[inference]` stack:
  `huggingface-hub` 2.8.0, `sentence-transformers` 6.3.0, `tokenizers` 0.23.3,
  `hf-xet` 1.8.2, plus the new transitive `kernels` and `tomlkit`.

- `ui/package.json` and the UI lock: `vite` at the patched 7.3.8 (critical,
  GHSA-p4f5-76q4-ffq7: the network-exposed dev server permitted remote code
  execution), plus the `npm audit fix` re-resolve of the transitives
  (`parse5` 8.1.1 for GHSA-wp8c-jm64-5g84, `js-yaml` 4.3.3 for
  GHSA-2xrw-5p2q-h55j, `semver` 6.3.2, `minimatch` 11.0.31,
  `brace-expansion` 5.1.6), so `npm audit --audit-level=high` is clean again
  (the npm-deps check). `react-router` needed no change: 7.18.5 from #54 is
  already past the flagged range.

## [0.6.0] - 2026-10-09

Wave 6: security posture, full-surface test coverage with meta-tests, Alembic baseline, CI restructure.

### Breaking

- The container binds to `127.0.0.1` when `MCPR_ADMIN_TOKEN` is unset and logs
  a warning; set the token, or `MCPR_ALLOW_OPEN_DEV=1` for local development.
- Compose publishes the API on `${MCPR_BIND:-127.0.0.1}` instead of every
  host interface.
- `POSTGRES_PASSWORD` must be set in `.env`; the base compose file has no
  default password any more.
- A `Host` header outside localhost and `MCPR_ALLOWED_HOSTS` gets **421** on
  every path (before: `/mcp` only).
- `/metrics` requires the admin token when one is configured.
- In dev mode with no admin token, the first `POST /api/v1/principals`
  returns **409**: set `MCPR_ADMIN_TOKEN` before creating the first agent.

### Added

- `/readyz` readiness endpoint (database, inference engine, degraded flag);
  `/healthz` answers a curated 503 when the database is down.
- Node 22 (`node`, `npm`, `npx`) in the image, so imported `npx` stdio servers
  run in the container.
- Structured logging (`MCPR_LOG_LEVEL`, `MCPR_LOG_FORMAT`).
- Per-credential MCP session cap (`MCPR_MCP_MAX_SESSIONS_PER_AGENT`) and a
  decision-edge rate limit (`MCPR_DECISION_RATE_LIMIT_PER_MIN`).
- MCP sessions and listen streams are bound to the key that opened them:
  rotating a key, disabling or deleting a principal closes them at once.
- `_FILE` variants for every secret (`MCPR_ADMIN_TOKEN_FILE`, …).
- Docs: `CONTRIBUTING.md`, `docs/architecture.md`, `docs/upgrade.md`, and the
  generated `docs/reference/configuration.md` and `docs/reference/api.md`, plus
  `docs/reference/cli.md`.

### Config

- New: `MCPR_ADMIN_TOKEN` in `.env.example`, `MCPR_ALLOW_OPEN_DEV`,
  `MCPR_BIND`, `MCPR_LOG_LEVEL`, `MCPR_LOG_FORMAT`, `MCPR_MCP_MAX_SESSIONS`,
  `MCPR_MCP_MAX_SESSIONS_PER_AGENT`, `MCPR_DECISION_RATE_LIMIT_PER_MIN`,
  `MCPR_DEDUP_MAX_PAIRS`.
- Compose passes `.env` to the api service, so every `MCPR_*` setting reaches
  the container.
- Invalid settings stop startup with `FATAL: <VAR> …` (exit 2) instead of a
  misleading database error.
- `.env.example` lists every setting with its real choices; the embedding
  backends are `hash | bge | aoai` (`local` was never valid).

### Schema

- Alembic migrations replace the startup `ALTER TABLE` list. Revision `0001`
  is the baseline; `0002` adds the HNSW vector indexes and a routing-decision
  index. A 0.5 database is bridged and stamped automatically on first start.
- Migrations run at startup under an advisory lock (the container entrypoint
  runs `python -m mcprouter.migrate upgrade` before uvicorn); the same
  command runs them by hand. One-step downgrade from `0002`; an old image refuses a
  newer schema.

### API

- `POST /api/v1/dedup/suggestions/{id}/accept` takes an optional
  `preferredToolId`; dedup scans report `truncated` (always a boolean).
- `GET /api/v1/analytics/suggestions` answers a curated 503 when the
  staleness scan of a large decision log times out.
- `GET /api/v1/skills` accepts `sourceId` and `hasScripts`.
- Validation errors no longer echo request input; unknown body fields are
  rejected (422).

## [0.5.0] - 2026-10-09

### Added

- **Containers**: Dockerfile, entrypoint, `docker-compose.yml` with inference and
  GPU overrides, a dev-only `docker-compose.dev.yml` for the test database,
  `scripts/smoke.sh`, a compose-smoke CI job and a release workflow
  (see `docs/deploy.md`).
- **Web server**: the API serves the built UI; `MCPR_ALLOWED_HOSTS` controls
  Host/transport security for the API and MCP gateway.
- **Setup wizard**: first-run setup endpoints and a guided UI wizard.
- **Savings and feedback**: savings metrics, a routing feedback table with REST
  endpoints and the `router.feedback` MCP meta-tool, feedback analytics and a
  prior (see `docs/analytics.md`), plus UI cards, thumbs and the route lens.

### Config

- `MCPR_ALLOWED_HOSTS`, `MCPR_UI_DIST`, `MCPR_HOST_PORT`,
  `MCPR_PREFILL_MS_PER_1K_TOKENS`, `MCPR_PRICE_PER_1K_INPUT_TOKENS`,
  `MCPR_CURRENCY`.

### Schema

- New table `route_feedback` and `app_settings` (created at startup).

## [0.4.0] - 2026-10-09

### Added

- Agent Skills routing: skill sources, catalog, unified tool + skill routing,
  and MCP prompts/resources exposure.

### Config

- `MCPR_MAX_EXPOSED_SKILLS`, `MCPR_SKILL_BODY_MAX_BYTES`,
  `MCPR_SKILL_RESOURCE_MAX_BYTES`, `MCPR_SKILLS_CACHE_DIR`.

### Schema

- New tables `skill_sources`, `skills`, `skill_versions`.

## [0.3.0] - 2026-10-08

### Added

- Remote and Azure OpenAI inference backends; edge deployment support.

## [0.2.0] - 2026-10-08

### Added

- Budgets, response cache, analytics and the admin UI.

## [0.1.0] - 2026-10-08

### Added

- Initial release: MCP gateway, tool discovery, routing, execution and audit.
