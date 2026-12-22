# Upgrading, downgrading and backups

Read the [CHANGELOG](../CHANGELOG.md) entry for the target version first. The
**Breaking**, **Config** and **Schema** sections list what changes for an operator.

## 1. Back up first

The database is the only state you cannot recreate. Take a dump before every
upgrade:

```bash
docker compose exec -T db pg_dump -U mcprouter -d mcprouter -Fc > mcpr-$(date +%F).dump
```

Restore into an empty database (stop `api` first):

```bash
docker compose stop api
docker compose exec -T db pg_restore -U mcprouter -d mcprouter --clean --if-exists < mcpr-2026-10-09.dump
docker compose start api
```

Use your own `POSTGRES_USER` / `POSTGRES_DB` if you changed them.

What the volumes hold:

| Volume | Contents | Back up? |
|---|---|---|
| `mcpr-pgdata` | Postgres: catalog, principals, policy, audit, analytics | **Yes** (use `pg_dump`, not a copy of a live data directory) |
| `mcpr-skills-cache` | Clones of git skill sources | Optional; a sync re-clones them |
| `mcpr-models-cache` | Downloaded models (`HF_HOME`) | No; re-downloaded on demand |
| `mcpr-data` | Mounted at `/data`; the app writes nothing there today | No |

Embeddings are derived data. They are stored with the backend that produced
them and are recomputed on the next sync after you change
`MCPR_EMBEDDING_BACKEND`, so you never need to back them up separately.

### Configuration snapshot (secret-free)

The dump is the backup; the snapshot is the configuration, readable, diffable and
re-appliable to another router. It carries servers, skill sources, policy rules
and principal caps — nothing that is a credential, an internal id or a synced
artefact.

```bash
.venv/bin/python -m mcprouter.config_transfer export --out config.json
```

The same document, field for field, comes from `GET /api/v1/config/export` with
the admin bearer token, and from the **Backup & restore** page's *Download
snapshot* button. It is JSON with `schemaVersion: 1`, `exportedAt`, and four
arrays sorted by their natural key, so two exports of unchanged configuration
differ only in `exportedAt`.

What each object carries:

| Object | Fields |
|---|---|
| server | name, transport, endpoint, stdio command, enabled, the **names** of its environment variables, and every tool whose classification a human reviewed (its domain, operation, capabilities and tags) |
| skill source | name, kind, location, git ref, enabled, sync interval |
| policy rule | agent id, resource kind, its target by **name** (server for tools, skill source for skills) or `null` for "any", tool name, maximum operation, whether it needs approval |
| principal | agent id, enabled, `maxTools`, `maxServers`, `maxSkills` |

What it deliberately leaves out:

- **Credential values.** The userinfo of an endpoint is stripped, a stdio argument
  that names a credential or looks like a live token becomes `<redacted>`, and only
  the names of a server's environment variables travel. The `endpointRedacted`,
  `commandRedacted` and `locationRedacted` flags say that something was withheld;
  a redacted value is never compared or recreated.
- **Agent keys and key hashes.** No key is in the file, in any form.
- **Tool catalogues, tool schemas, embeddings and skill bodies** — what a discovery
  or sync recreates.
- **`MCPR_*` settings.** The target's own environment decides those; the file never
  overrides one.
- Row ids, timestamps and status columns.

#### Restoring a snapshot

Import is dry-run first and create-only. It **never deletes anything**, and it
never rewrites an object that already exists: a difference comes back as a
**conflict** naming the fields that differ. The one thing it updates is a reviewed
tool classification, and only for a tool that exists.

1. **Plan it.** A dry run is the default:

   ```bash
   .venv/bin/python -m mcprouter.config_transfer import config.json
   ```

   On the Backup & restore page, choosing the file runs the same dry run and shows
   the plan in a dialog before anything can be written.

2. **Read the report.** It holds one decision per object — `create`, `update`,
   `skip` or `conflict` — with counts, plus a `credentialsMissing` list. Both lists
   need you:

   - A `conflict` names the object and its differing fields (for example
     `server: "github", fields: ["endpoint"]`). An existing router is never
     silently repointed, re-enabled or given wider caps: change it yourself, or
     import into a fresh database.
   - `credentialsMissing` names every server whose credentials only you can supply,
     with the variable names it expects, and says why (a redacted endpoint/command,
     or names without values).
   - A server whose endpoint or command was redacted and which does not exist yet is
     skipped with a reason: register it again by hand and set its credentials.
   - A principal that does not exist yet is skipped — the file has no key. Create
     the agent and its key through the normal flow first; a policy rule naming an
     agent the target does not have is refused for the same reason, so create
     principals before rules.
   - A reviewed tool classification is skipped as *tool not discovered yet* until a
     refresh has discovered that tool.

3. **Apply it.**

   ```bash
   .venv/bin/python -m mcprouter.config_transfer import config.json --apply
   ```

   …or press *Apply* in the preview dialog, which does the same thing. An apply
   runs in one transaction: either everything the plan promised is created, or
   nothing is written and the error names the object that failed. With a conflict,
   the default `--on-conflict abort` writes nothing and exits 1;
   `--on-conflict skip` writes the clean subset and leaves the conflicts in the
   report.

4. **Re-enter credentials.** Set the values named by `credentialsMissing` through
   the normal secure flow (the API, or the server's page) — the file has the names
   only, never a value.

5. **Refresh, then re-run.** Refresh the servers and sync the skill sources, then
   import the same file again: that second run imports the reviewed tool
   classifications (and any policy rule that could not be created before its target
   existed). Once everything matches, importing the file is a no-op.

The snapshot is **not a replacement for `pg_dump`**. It has no tools, no
embeddings, no skills, no credentials and no audit or analytics history, and
applying it never deletes an object. Keep taking the dump; carry the snapshot when
you want to recreate configuration somewhere else, review it in a diff, or see what
a router is configured with.

## 2. Upgrade (Docker)

```bash
git pull
docker compose build            # always rebuild the base image first
docker compose up -d --wait
```

With the inference flavor, rebuild the base **before** the inference image:
`Dockerfile.inference` layers on whatever `mcp-router:local` currently is, so
skipping this ships the new model stack on top of the old code.

```bash
docker build -t mcp-router:local .
docker compose -f docker-compose.yml -f docker-compose.inference.yml up -d --build --wait
```

For an offline host, pre-load the models into `mcpr-models-cache` and set
`HF_HUB_OFFLINE=1` so the model loader never reaches the network.

## 3. Schema migrations

From 0.6.0 the schema is versioned with Alembic.

- **Automatic.** The container entrypoint runs
  `python -m mcprouter.migrate upgrade` before it starts uvicorn (a failure
  stops the container, exit 1), and the app's own startup runs the same step.
  Both take a Postgres advisory lock, so several starting containers never
  race. A database that is already at `head` gets no DDL at all.
- **Manual.** To migrate before switching traffic, run the same step by hand:
  `docker compose run --rm api python -m mcprouter.migrate upgrade` (source
  install: `.venv/bin/python -m mcprouter.migrate upgrade`, against
  `MCPR_DATABASE_URL`). The subcommand is required; a bare call prints usage
  and exits 2.
- **From 0.5.x or older.** The first 0.6 start recognises the pre-Alembic
  schema, applies the old additive column fixes once, and stamps the database
  at revision `0001`. Later revisions then apply normally. No manual step.

## 4. Downgrade

- **One step back is supported from revision `0002` on**: run
  `python -m mcprouter.migrate downgrade -1` with the *newer* image, then
  deploy the older image.
- **An older image refuses a newer database.** If the database is at a
  revision the image does not know, startup fails with
  `database schema is newer than this build`. This is deliberate: an old build
  writing to a newer schema can corrupt data. Downgrade the schema first, or
  restore the backup from section 1.
- **0.6 back to 0.5.x** is not a migration: restore the pre-upgrade dump.

## 5. Breaking changes in 0.6

These need action when you upgrade from 0.5.x:

- `POSTGRES_PASSWORD` must be set in `.env`; compose no longer has a default.
- Without `MCPR_ADMIN_TOKEN` the API binds to `127.0.0.1` inside the container,
  so it is unreachable from the host. Set a token (recommended) or, for local
  development only, `MCPR_ALLOW_OPEN_DEV=1`.
- Compose publishes on `${MCPR_BIND:-127.0.0.1}`. Set `MCPR_BIND=0.0.0.0` to
  listen on every host interface.
- Requests with a `Host` header outside localhost and `MCPR_ALLOWED_HOSTS` get
  421 on every path, not only `/mcp`.
- `/metrics` needs the admin bearer token when one is configured.

## 6. Source installs

```bash
git pull
uv sync --locked --extra dev        # picks up dependency changes (uv.lock)
cd ui && npm ci && npm run build && cd ..
```

Then restart the server. The restart applies migrations as above.
