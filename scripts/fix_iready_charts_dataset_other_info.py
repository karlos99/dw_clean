#!/usr/bin/env python
"""Fix DataViz dataset #71 alias collisions and restore i-Ready other_info columns.

Charts 131 and 196 (i-Ready LCAP monitoring) use x_col ``grade,test_window``.
Dataset 71 mapped both ``tests.test_window`` and ``results.other_info->'test_window'``
to alias ``test_window``; NULL JSON values overwrote real windows after aliasing,
so the x-axis showed blanks instead of Fall / Winter / Spring.

Also adds i-Ready ``other_info`` fields (e.g. LQMeasure, placement) that belong
on the results-based dataset column list.

Run:
    docker compose exec django python /app/scripts/fix_iready_charts_dataset_other_info.py

Optional:
    --dataset-id 71
    --dry-run
"""
from __future__ import annotations

import argparse
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
DJANGO_ROOT = os.path.join(REPO_ROOT, 'django_pro')
if DJANGO_ROOT not in sys.path:
    sys.path.insert(0, DJANGO_ROOT)
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

import django  # noqa: E402

django.setup()

from django.db import connection  # noqa: E402

from dataviz.models import Dataset  # noqa: E402
from dataviz.utils.compiler import generate_column_aliases  # noqa: E402

DEFAULT_DATASET_ID = 71
CHART_IDS = (131, 196)

# Redundant with tests.* for window/name; keeping both caused alias wipe-outs.
REMOVE_OTHER_INFO_COLS = {
    "results.other_info->'test_window'",
    "results.other_info->'test_name'",
}

# i-Ready stores placement metadata in other_info (not in tests.*).
IREADY_OTHER_INFO_COLS = (
    "results.other_info->'LQMeasure'",
    "results.other_info->'placement'",
)


def discover_results_other_info_columns(limit_rows: int = 500_000) -> list[str]:
    """Return ``results.other_info->'key'`` paths seen in the DB."""
    with connection.cursor() as cur:
        cur.execute(
            f"""
            SELECT DISTINCT key
            FROM (
                SELECT jsonb_object_keys(other_info) AS key
                FROM results
                WHERE other_info IS NOT NULL
                LIMIT {int(limit_rows)}
            ) sub
            WHERE key IS NOT NULL AND trim(key) <> ''
            ORDER BY key
            """
        )
        keys = [row[0] for row in cur.fetchall()]
    return [f"results.other_info->'{k}'" for k in keys]


def fix_dataset(ds: Dataset, *, dry_run: bool, add_all_other_info: bool) -> dict:
    columns = list(ds.columns or [])
    removed = [c for c in columns if c in REMOVE_OTHER_INFO_COLS]
    columns = [c for c in columns if c not in REMOVE_OTHER_INFO_COLS]

    added = []
    for col in IREADY_OTHER_INFO_COLS:
        if col not in columns:
            columns.append(col)
            added.append(col)

    if add_all_other_info:
        for col in discover_results_other_info_columns():
            if col not in columns and col not in REMOVE_OTHER_INFO_COLS:
                columns.append(col)
                added.append(col)

    # Preserve user overrides where they do not create duplicate alias targets.
    prev_mappings = dict(ds.column_mappings or {})
    for col in removed:
        prev_mappings.pop(col, None)

    new_mappings = generate_column_aliases(columns, prev_mappings)

    changes = {
        'dataset_id': ds.pk,
        'name': ds.name,
        'removed': removed,
        'added': added,
        'column_count': len(columns),
        'mapping_collisions_fixed': sorted(
            alias for alias, cols in _aliases_by_target(new_mappings).items() if len(cols) == 1
        ),
    }

    if dry_run:
        return changes

    ds.columns = columns
    ds.column_mappings = new_mappings
    ds.save(update_fields=['columns', 'column_mappings'])
    return changes


def _aliases_by_target(mappings: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for col, alias in mappings.items():
        out.setdefault(alias, []).append(col)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset-id', type=int, default=DEFAULT_DATASET_ID)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument(
        '--add-all-other-info',
        action='store_true',
        help='Append every results.other_info key found in the database.',
    )
    args = parser.parse_args()

    ds = Dataset.objects.get(pk=args.dataset_id)
    result = fix_dataset(ds, dry_run=args.dry_run, add_all_other_info=args.add_all_other_info)

    print(f"Dataset {result['dataset_id']}: {result['name']}")
    if result['removed']:
        print('  removed:', result['removed'])
    if result['added']:
        print('  added:', len(result['added']), 'columns')
        for col in result['added'][:20]:
            print('   ', col)
        if len(result['added']) > 20:
            print('    ...')
    print('  total columns:', result['column_count'])
    if args.dry_run:
        print('(dry run — no database writes)')
    else:
        print('Saved columns and column_mappings.')
        print('Charts affected (re-render to pick up test_window):', CHART_IDS)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())