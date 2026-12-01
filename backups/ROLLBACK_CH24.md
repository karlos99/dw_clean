# ClickHouse rollback (26.6 → 24.11)

## What is kept

- **ClickHouse 24.11 data volume:** `dw_clean_clickhouse_data` (not mounted while running 26.6).
- **PostgreSQL** remains the source of truth; analytics can be rebuilt with `sync_to_clickhouse`.

## Roll back to ClickHouse 24.11

1. `docker compose stop django clickhouse`
2. In [`docker-compose.yml`](../docker-compose.yml):
   - Set `image: clickhouse/clickhouse-server:24.11-alpine`
   - Mount `clickhouse_data:/var/lib/clickhouse` (not `clickhouse_data_v26`)
3. Optionally revert [`requirements.txt`](../requirements.txt) driver pin: `clickhouse-connect>=0.8.0` (only if 1.x driver misbehaves on 24.11 — not recommended long term).
4. `docker compose up -d`

## Current production pins (after upgrade)

| Component | Pin |
|-----------|-----|
| Server image | `clickhouse/clickhouse-server:26.6-alpine` (running **26.6.8.7** at cutover) |
| Volume | `clickhouse_data_v26` → `/var/lib/clickhouse` |
| Python driver | `clickhouse-connect>=1.12.0,<2` (image built with **1.13.0**) |
| Schema | All `MergeTree` tables use `SETTINGS allow_nullable_key = 1` in [`schema.py`](../django_pro/clickhouse_utils/schema.py) for CH 26 nullable sort keys |

## ClickHouse 26.6 schema note

PostgreSQL 24.11 tolerated nullable columns in `ORDER BY` keys; **26.6 rejects** them unless `allow_nullable_key = 1`. Without that setting, `student_marks_list` (and similar DDL) fails to create and downstream analytics sync fails.

## Rebuild analytics after rollback or fresh volume

```bash
docker compose exec django sh -c "cd /app/django_pro && python manage.py sync_to_clickhouse"
```

Optional enrollment DataViz republish:

```bash
docker compose exec django sh -c "python /app/scripts/students/create_enrollment_dataviz.py"
```