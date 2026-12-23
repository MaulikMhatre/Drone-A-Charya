# Database Migrations (Alembic)

The original Docker init scripts in `backend/sql/` are preserved untouched for
fresh empty PostgreSQL/PostGIS deployments.

Alembic is introduced alongside them to manage all schema evolution safely:

- `20261221_0001` — Idempotent baseline matching `init.sql`, `02_cadastral.sql`,
  and `03_topology_and_audit.sql`. Safe to run against **both** fresh databases
  and existing databases created via `docker-entrypoint-initdb.d`.
- `20261221_0002` — Additive Stage 1 raster ingestion hardening columns,
  foreign keys, check constraints, and indexes on `imagery_assets` and
  `processing_jobs`.

## Commands (run from `backend/`)

```bash
# Install dependencies (includes alembic==1.14.0)
pip install -r requirements.txt

# Check current revision
alembic current

# Upgrade a fresh OR existing database to head (non-destructive)
alembic upgrade head

# Roll back Stage 1 hardening migration (preserves all pre-Phase-B data)
alembic downgrade 20261221_0001

# Preview SQL without executing against a database
alembic upgrade head --sql
```

## Notes

- `20261221_0001` deliberately refuses automatic `downgrade()` to prevent
  accidental table drops on existing databases.
- Always back up PostgreSQL (`pg_dump`) before running migrations in production.
- Stage 1 requires `POSTGRES_PORT=5433` when using the default `.env`.
