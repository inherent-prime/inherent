# Taking Inherent to Production

The published stack (`docker-compose.release.yml`) is a **zero-setup demo**: it
runs entirely from published images with bundled databases so you can evaluate
Inherent in minutes. Those defaults — an in-container S3 mock, an unauthenticated
Mongo, `ENVIRONMENT: development` — are correct for a demo and wrong for real
users and real data.

This page lists what to change before you expose Inherent to production traffic.
Every item configures behavior that already exists in the code; nothing here is
future or hosted-only.

**Golden rule:** only `inh-public-api-svc` should be internet-facing. Keep every
datastore on an internal network (the release stack already binds them to
loopback).

## Running From Published Images

The two custom services are public images —
`ghcr.io/inherent-prime/ingestion-svc` and `ghcr.io/inherent-prime/public-api-svc`
— no registry login is needed to pull. Override the source with the
`INHERENT_REGISTRY` / `INHERENT_VERSION` env vars to pin a version or point at
a private mirror.

The stack initializes the database automatically: an init container runs the
ingestion image in `SERVICE_MODE=migrate`, applying the SQL migrations baked
into the image (idempotent and non-destructive — safe to restart).

The embedding service (`text-embeddings-inference`) is **amd64-only**; on
Apple Silicon / arm64 it runs under emulation (slower first start). Run the
full stack on an amd64 host for production-like performance.

Seed a local dev workspace + API key with the bootstrap script (needs no
checkout — it only talks to the running containers via `docker exec`):

```bash
curl -O https://raw.githubusercontent.com/inherent-prime/inherent/main/scripts/dev/bootstrap.sh
PG_CONTAINER=inherent-oss-postgres MONGO_CONTAINER=inherent-oss-mongodb \
  bash bootstrap.sh
```

The seeded `ink_dev_local_key_001` is a **dev convenience** — create your own
workspace and API keys (see [§8](#8-provision-workspaces-and-api-keys)) before
exposing the stack to anything real.

## CLI clients

Point client-only commands at this deployment without writing local config:

```bash
export INHERENT_URL=https://memory.example.com
export INHERENT_API_KEY=ink_<key>
inherent --json whoami
```

`inherent up`, key creation, and key revocation manage a local stack only.

## Pre-flight Checklist

- [ ] Strong secrets set: `POSTGRES_PASSWORD`, `WEAVIATE_API_KEY`, `INGESTION_API_KEY`
- [ ] Seeded `ink_dev_local_key_001` **not** reused — your own `ink_` key created
- [ ] Both services connect to Postgres as `inherent_app`, not the admin user
- [ ] `ENVIRONMENT=production` on the public API
- [ ] Real object storage configured; `s3rver` removed
- [ ] MongoDB authentication enabled
- [ ] Valkey eviction policy changed from `allkeys-lru` to `noeviction`
- [ ] Temporal running on a managed/provisioned cluster (not `auto-setup`)
- [ ] TLS terminated by a reverse proxy in front of the public API
- [ ] Datastores kept on the internal network only
- [ ] Backups scheduled for Postgres, MongoDB, Weaviate, and object storage

---

## 1. Replace every dev secret

The release stack already refuses to boot with default values for
`POSTGRES_PASSWORD`, `WEAVIATE_API_KEY`, and `INGESTION_API_KEY` (the `:?` guards
in `docker-compose.release.yml`). Set strong, unique values for all three.

Do **not** reuse the seeded application API key `ink_dev_local_key_001` or the
dev ingestion key. Create your own — see [§8](#8-provision-workspaces-and-api-keys).

### Use a least-privilege database role

By default both services connect to PostgreSQL as the admin user, so a leaked
`DATABASE_URL` gives full control of the server, including Temporal's
databases. Run them as `inherent_app` instead:

| Job | Connects as | Why |
| --- | --- | --- |
| `inh-ingestion-svc`, `inh-public-api-svc` | `inherent_app` | Read and write rows. No schema changes, no `TRUNCATE` |
| Migrations (`postgres-init`) | admin | Creates and drops tables |
| `bootstrap`, `inherent keys create` / `revoke` | admin | Creates API keys |
| Temporal | admin, or its own role | Owns its own databases |

On `api_keys`, `inherent_app` can read, and can update only `status`,
`last_used_at` and `updated_at`. It can revoke a key but not reactivate one, and
it cannot create a key or change what a key may access. It has no access to the `_migrations` table.

1. After the migrations have run, create the role **as the user that runs the
   migrations**. Default grants for future tables apply only to that user's
   tables.

   ```bash
   curl -O https://raw.githubusercontent.com/inherent-prime/inherent/main/scripts/postgres/create_app_role.sql

   # Compose stack:
   docker exec -i inherent-oss-postgres psql -U postgres -d knowledge_base \
     -v ON_ERROR_STOP=1 --single-transaction < create_app_role.sql

   # Managed PostgreSQL:
   psql "$ADMIN_DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction \
     -f create_app_role.sql
   ```

   The script stops without changing anything if an `inherent_app` role with
   other powers already exists, or if every role may create tables in `public`
   (databases first created on PostgreSQL 14 or older) or schemas in the
   database. The error says what to do.

2. Set its password: open `psql` as the admin and run `\password inherent_app`.
3. Point both services at the role and recreate them. With Compose, set
   `APP_DATABASE_URL`; migrations and bootstrap keep the admin user. Elsewhere,
   set `DATABASE_URL` on the two services only. URL-encode special characters
   in the password.

   ```bash
   # .env
   APP_DATABASE_URL=postgresql://inherent_app:<password>@postgres:5432/knowledge_base
   ```

   ```bash
   # Not `restart`: that keeps the old environment, so the services stay admin.
   docker compose -f docker-compose.release.yml up -d inh-ingestion-svc inh-public-api-svc

   # Check: the user must be inherent_app.
   docker exec inherent-oss-postgres psql -U postgres -c \
     "SELECT DISTINCT usename FROM pg_stat_activity WHERE datname = 'knowledge_base'"
   ```

Existing volumes and data stay as they are. To go back, unset
`APP_DATABASE_URL` and run the same `up -d`. Tables added by later upgrades are covered; running the
script again is safe.

## 2. Set `ENVIRONMENT=production`

The release stack ships `ENVIRONMENT: development` on the public API
(`docker-compose.release.yml:279`). This flag is not cosmetic — it gates real
security posture:

| Behavior | development | production |
| --- | --- | --- |
| `/docs` and `/redoc` OpenAPI UIs | served | disabled (`main.py:63-64`) |
| HSTS response header | off | on (`middleware/security_headers.py:32`) |
| Error responses | include internal detail | detail suppressed (`middleware/error_handler.py:135,246`) |
| Logs | human-readable | JSON (`main.py:35`) |

Set `ENVIRONMENT=production` before exposing the API to anything real.

## 3. Use real object storage

The demo stores document blobs in `s3rver`, a Node-based S3 mock, with
credentials defaulting to `S3RVER`. Replace it with real S3-compatible storage.

The application implements only `s3`-compatible and `local` storage backends.
`services/inh-ingestion-svc/src/temporal/models.py` also defines `gcs` and
`azure` as enum values, but neither has a client implementation — setting
`STORAGE_BACKEND=gcs` or `azure` fails at runtime. On a cloud without native
S3, run an S3-compatible store such as MinIO. To switch to real S3-compatible
storage:

1. Remove the `s3rver` service and the `depends_on: s3rver` entries from your
   compose file.
2. In `docker-compose.release.yml`, `AWS_S3_ENDPOINT` is **hardcoded** to
   `http://s3rver:9000` (lines 229, 287) rather than read from an env var, so
   you must edit those lines to point at your provider (or omit them entirely for
   AWS S3).
3. Set real credentials and target:

   ```bash
   STORAGE_BACKEND=s3
   AWS_S3_ENDPOINT=https://s3.us-east-1.amazonaws.com   # or your provider
   AWS_ACCESS_KEY_ID=<real>
   AWS_SECRET_ACCESS_KEY=<real>
   AWS_S3_BUCKET=<your-bucket>
   AWS_REGION=<your-region>
   ```

   `AWS_REGION` configures **both** services (#132) — ingestion-svc reads it
   directly, and public-api-svc now accepts it too (`aws_s3_region`'s
   `AliasChoices`). Set it explicitly whenever your bucket is outside
   `us-east-1`, the code-level default both services fall back to when the
   var is unset. If you need public-api-svc on a *different* region than
   ingestion-svc (uncommon), set `AWS_S3_REGION` as well — it takes
   precedence over `AWS_REGION` for that service only.

4. Give the credentials these permissions. A workspace purge deletes the
   workspace's uploads, and fails if one is missing:

   | Permission | On | Used by |
   | --- | --- | --- |
   | `s3:PutObject`, `s3:DeleteObject` | `<bucket>/*` | public-api: upload, delete a document |
   | `s3:GetObject` | `<bucket>/*` | ingestion: read uploads |
   | `s3:ListBucket`, `s3:GetBucketVersioning` | `<bucket>` | ingestion: workspace purge |
   | `s3:DeleteObject` | `<bucket>/*` | ingestion: workspace purge |
   | `s3:ListBucketVersions` on `<bucket>`, `s3:DeleteObjectVersion` on `<bucket>/*` | | ingestion: workspace purge, if the bucket has (or had) versioning |

   Object Lock or a retention rule on the bucket makes the purge fail until it
   expires.

## 4. Enable MongoDB authentication

The bundled Mongo runs with no authentication, and the connection strings carry
no credentials (`MONGODB_URI: mongodb://mongodb:27017`). Enable auth:

1. Set root credentials on the Mongo service:

   ```yaml
   environment:
     MONGO_INITDB_ROOT_USERNAME: <user>
     MONGO_INITDB_ROOT_PASSWORD: <password>
   ```

2. Put the credentials in `MONGODB_URI` for **both** services:

   ```bash
   MONGODB_URI=mongodb://<user>:<password>@mongodb:27017/main?authSource=admin
   ```

## 5. Fix the event-queue eviction policy

The MQ runs on Valkey (Redis) Streams. The demo starts Valkey with
`--maxmemory-policy allkeys-lru` (`docker-compose.release.yml:118`). Streams are
keys, so under memory pressure LRU eviction can **silently drop undelivered
upload events**, causing documents to never be ingested.

Change the policy so the durable queue is never evicted:

```bash
valkey-server --appendonly yes --maxmemory 512mb --maxmemory-policy noeviction
```

Raise `maxmemory` to fit your throughput, or run a dedicated Valkey instance for
the queue separate from any cache use. Monitor memory headroom.

## 6. Run Temporal on a real cluster

The demo uses `temporalio/auto-setup` (`docker-compose.release.yml:174`), which
upstream documents as **not for production** — it auto-provisions schema on
startup. Use a properly provisioned Temporal cluster (managed schema) or Temporal
Cloud, and point the services at it:

```bash
TEMPORAL_ENABLED=true
TEMPORAL_HOST=<your-temporal-host>:7233
TEMPORAL_NAMESPACE=<your-namespace>
TEMPORAL_TASK_QUEUE=document-ingestion
```

## 7. Terminate TLS at a reverse proxy

Nothing in the stack terminates TLS. Put a reverse proxy (Caddy, Traefik, or
nginx) in front of `inh-public-api-svc` (container port `8080`), terminate HTTPS
there, and forward to the service over the internal network.

Do **not** publish Postgres, MongoDB, Weaviate, Valkey, s3rver, or Temporal on a
public interface. The release stack already binds them to `127.0.0.1`; on a
multi-host deployment, keep them on a private network reachable only by the two
services.

## 8. Provision workspaces and API keys

Inherent has **no key-management REST API** today — application keys are stored
as an SHA-256 hash in the PostgreSQL `api_keys` table plus a workspace record in
MongoDB. The release stack's one-shot `bootstrap` service creates one principal
from `INHERENT_API_KEY`, `INHERENT_WORKSPACE_ID`, and `INHERENT_USER_ID`; it
must complete before the public API starts. Set deployment-specific values.
For a checkout-based deployment, `bootstrap.sh` creates the same two records:

```bash
API_KEY=ink_<your-strong-key> WORKSPACE_ID=<your-workspace> \
USER_ID=<your-user> \
PG_CONTAINER=inherent-oss-postgres MONGO_CONTAINER=inherent-oss-mongodb \
  bash bootstrap.sh
```

Application keys must start with `ink_` (any other prefix is rejected). Rotate
the `INGESTION_API_KEY` on the same schedule as your other secrets.

**The script also knows about a second, tenancy-test principal
(`ink_dev_local_key_002` / `ws_local_002`, plus a user-scoped key
`ink_dev_local_key_003` for the fan-out test) and deliberately does NOT create it
here.** It is seeded only when `API_KEY` is left at the local dev default
`ink_dev_local_key_001`, or when `SEED_PRINCIPAL_B=1` is passed explicitly.
The user-scoped key is stricter: it is seeded only when `API_KEY` is the local
dev default, never via `SEED_PRINCIPAL_B=1`. Overriding `API_KEY` as above — which every non-local caller does — skips it,
and the script says so on stdout. Never set `SEED_PRINCIPAL_B=1` on a real
deployment without also overriding `API_KEY_B`, `WORKSPACE_ID_B` and
`USER_ID_B`: the defaults are published in this repository.

`KEY_ID` (and `KEY_ID_B`) default to empty, which mints a fresh uuid for the
`api_keys.key_id` column. Pin one only if you want a readable identifier in
logs, and be aware that `key_id` is `UNIQUE` while the upsert matches on
`key_hash` — re-running with a pinned `KEY_ID` and a **rotated** `API_KEY` will
fail on the unique constraint. To rotate a key value, either leave `KEY_ID`
empty or pass a new one.

> Programmatic key/workspace management (create, list, revoke via API) does not
> exist yet — provisioning is script- or SQL-driven. Track this before you need
> self-service key rotation.

## 9. Back up your data

`make clean` only destroys data; there is no backup tooling in the repo. Schedule
snapshots for every stateful store:

| Store | Holds | Losing it means |
| --- | --- | --- |
| PostgreSQL | Document metadata, `api_keys`, Temporal state | Lost auth + metadata; re-ingest required |
| MongoDB | Workspace records, raw documents | Lost control-plane + source docs |
| Weaviate | Vector embeddings | Rebuildable by re-ingesting from source |
| Object storage | Uploaded file blobs | Lost source documents — unrecoverable |

Weaviate is the only store you can fully rebuild (re-embed from the originals),
and only if the object storage blobs survive. Protect object storage and Postgres
first.

### After a full disk

Uploads are refused or end as `failed` while the disk is full. Free some space,
then restart the running services: Weaviate stays read-only above 90% disk use
until it restarts, so new documents would keep failing.

```bash
docker compose -f docker-compose.release.yml restart \
  $(docker compose -f docker-compose.release.yml ps --services --status running)
```

Then upload the failed documents again.

## 10. (Optional) Point at managed dependencies

For a hosted deployment, swap the bundled containers for managed services via
env. `.env.example` includes commented Cloud SQL connector settings
(`USE_CLOUD_SQL_CONNECTOR`, `CLOUD_SQL_INSTANCE`, …). The same pattern applies to
managed Weaviate, managed Mongo, real S3, and Temporal Cloud — set the relevant
connection env vars and drop the corresponding bundled service from your compose
file.

---

## See Also

- [Getting Started Locally](../getting-started/local.md) — the demo stack this
  page hardens
- [Request Examples](../examples/README.md) — endpoint-by-endpoint API reference
- [Access-control model](../access-control.md) — the workspace security
  boundary and the one-workspace-per-clearance-tier pattern
- [ADR 0002 — Weaviate multi-tenancy](../adr/0002-weaviate-multi-tenancy-scale.md)
  — how workspace isolation is enforced
