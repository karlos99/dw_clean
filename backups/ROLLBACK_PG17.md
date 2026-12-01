# PostgreSQL rollback (PG 19 → 17)

## What is kept

- **PG 17 data volume:** `dw_clean_postgres_data` (not mounted while running PG 19).
- **Backups:** `django_db_2026-11-30.dump`, `django_db_2026-11-05.dump`.

## Roll back to PG 17

1. `docker compose down`
2. In `docker-compose.yml`:
   - Set `image: postgres:17.0-alpine`
   - Mount `postgres_data:/var/lib/postgresql/data` (not `/var/lib/postgresql`)
   - Restore the `postgres_data` volume name under `volumes:` (remove or stop using `postgres_data_v19`)
3. `docker compose up -d`

## Current production pins (after upgrade)

- PostgreSQL: `19.0-alpine`, volume `postgres_data_v19` → `/var/lib/postgresql`
- Django: `6.1.x` (see `requirements.txt`)
- Fresh DB init restore: `init-databases.sh` → `django_db_2026-11-30.dump`

## PG 19 Docker note

Official images for PostgreSQL 18+ require the data volume on **`/var/lib/postgresql`**, not `/var/lib/postgresql/data`. Using the old mount path causes a restart loop with an error about `pg_ctlcluster` layout.

After a large `pg_restore` in `init-databases.sh`, wait for log line **"Database restore completed"** before relying on the app (restore can run several minutes while Postgres already reports healthy).