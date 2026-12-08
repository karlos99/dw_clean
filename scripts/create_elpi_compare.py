#!/usr/bin/env python
"""Create the ELPAC Summative ELPI Comparison progress-growth chart.

Compares Summative ELPAC Regular ELPI from the **last** and **two-years-prior**
test years on the **Progress Growth** matrix. The roster is **Active** students
enrolled in **this** school year only; ELPI is not taken from the current test year
(summative results typically lag). Students need ELPI in both test years.

SQL placeholders ``{{This School Year}}`` (roster), ``{{Last School Year}}``, and
``{{Two Years Prior}}`` are resolved from ``relative_year`` at query time.

Prerequisite sync:

    docker compose exec django python manage.py sync_to_clickhouse \\
        --tables results,tests,results_with_tests,current_student,relative_year

Run:

    docker compose exec django python /app/scripts/create_elpi_compare.py

Optional:
  ``--owner you@example.com`` (default: first superuser)
  ``--skip-page`` do not place the chart on the ELPAC Summative page
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

# Reuse ELPAC naming and upsert helpers from the main ELPAC dataviz script.
from create_elpac_dataviz import (  # noqa: E402
    CHART_FOLDER,
    CHART_ROOT_FOLDER,
    DATASET_FOLDER,
    ELPAC_PREFIX,
    PAGE_SLUG,
    _ELPI_LEVEL_SQL,
    bootstrap_django,
    chart_storage_name,
    enable_dataset_tables,
    resolve_owner,
)

CHART_NAME = f'{ELPAC_PREFIX} ELPI Comparison'
DATASET_NAME = f'{ELPAC_PREFIX} ELPI Comparison Cohort'
LIVE_CHART_ID = 617
LIVE_DATASET_ID = 83
ELPI_RESULTS_TAB = 'ELPI Results'
PAGE_ROW_LABEL = 'ELPI year-over-year comparison'

PG_BEFORE_COL = 'elpi_two_years_prior'
PG_AFTER_COL = 'elpi_last_school_year'
PG_LABEL_BEFORE = 'ELPI Level (Two Years Prior)'
PG_LABEL_AFTER = 'ELPI Level (Last School Year)'

# Matches live chart #617 matrix scale (Desert Sands).
ELPI_PL_SCALE = [
    'Level 1',
    'Level 2L',
    'Level 2H',
    'Level 3L',
    'Level 3H',
    'Level 4',
]

_DRILL_COLUMNS = [
    'student_name',
    'ssid',
    'student_id',
    'grade',
    'school',
    'ltel',
    'status',
    'school_year',
    PG_BEFORE_COL,
    PG_AFTER_COL,
]

_ELPI_RESULTS_SUBQUERY = f"""
SELECT
    r.ssid AS ssid,
    r.school_year AS test_year,
    ({_ELPI_LEVEL_SQL}) AS elpi_level
FROM results_with_tests AS r
WHERE lower(trim(r.test_name)) = 'elpac_summative'
  AND lower(trim(r.subject)) = 'regular'
  AND r.ssid IS NOT NULL AND trim(r.ssid) != ''
  AND r.other_info IS NOT NULL AND trim(r.other_info) != ''
  AND r.school_year IN ('{{{{Last School Year}}}}', '{{{{Two Years Prior}}}}')
HAVING elpi_level != ''
"""

_THIS_SY = '{{This School Year}}'
_LAST_SY = '{{Last School Year}}'
_TWO_PRIOR_SY = '{{Two Years Prior}}'

_STUDENTS_SQL = f"""
SELECT
    cs.ssid AS ssid,
    coalesce(cs.student_name, '') AS student_name,
    coalesce(cs.student_id, '') AS student_id,
    coalesce(cs.grade, '') AS grade,
    coalesce(cs.school, '') AS school,
    coalesce(cs.ltel, '') AS ltel,
    coalesce(cs.status, '') AS status,
    coalesce(cs.school_year, '') AS school_year,
    maxIf(elpi.elpi_level, elpi.test_year = '{_TWO_PRIOR_SY}') AS {PG_BEFORE_COL},
    maxIf(elpi.elpi_level, elpi.test_year = '{_LAST_SY}') AS {PG_AFTER_COL}
FROM current_student AS cs
INNER JOIN ({_ELPI_RESULTS_SUBQUERY}) AS elpi
    ON elpi.ssid = cs.ssid
WHERE cs.status = 'Active'
  AND cs.school_year = '{_THIS_SY}'
GROUP BY
    cs.ssid,
    cs.student_name,
    cs.student_id,
    cs.grade,
    cs.school,
    cs.ltel,
    cs.status,
    cs.school_year
HAVING {PG_BEFORE_COL} != '' AND {PG_AFTER_COL} != ''
"""


def _progress_growth_cfg() -> dict:
    """Chart config aligned with live SavedChart #617."""
    return {
        'chart_type': 'progress_growth',
        'chart_title': 'ELPI Comparison: Last vs Two Years Prior (Active Students)',
        'agg': 'count',
        'x_col': '',
        'y_col': 'ssid',
        'stack_col': '',
        'group_col': '',
        'series_col': '',
        'pg_display': 'matrix',
        'pg_before_col': PG_BEFORE_COL,
        'pg_after_col': PG_AFTER_COL,
        'pg_before_label': PG_LABEL_BEFORE,
        'pg_after_label': PG_LABEL_AFTER,
        'pl_scale': ELPI_PL_SCALE,
        'one_row_per_ssid': True,
        'one_row_per_stu_annual_key': False,
        'show_title': True,
        'show_tooltip': True,
        'show_grid': True,
        'show_toolbox': True,
        'background': 'white',
        'legend_pos': 'bottom',
        'legend_item_gap': 10,
        'legend_icon_size': 10,
        'legend_font_size': 11,
        'grid_left': 75,
        'grid_right': 62,
        'grid_top': 45,
        'grid_bottom': 46,
        'container_width': 1069,
        'container_height': 470,
        'label_font_size': 10,
        'x_label_font_size': 11,
        'title_font_size': 16,
        'bar_category_gap': '20',
        'animation': True,
    }


DATASET_SPEC = {
    'name': DATASET_NAME,
    'description': (
        'One row per Active student on this school year\'s roster with normalized '
        'Summative ELPAC Regular ELPI from the last school year and two years prior. '
        'Students without ELPI in both test years are excluded.'
    ),
    'columns': _DRILL_COLUMNS,
    'sql': _STUDENTS_SQL,
}


CHART_SPEC = {
    'name': CHART_NAME,
    'chart_type': 'progress_growth',
    'dataset': DATASET_NAME,
    'drill_columns': _DRILL_COLUMNS,
    'column_defs': {
        'student_name': 'Student',
        'ssid': 'SSID',
        'student_id': 'Student ID',
        'grade': 'Grade',
        'school': 'School',
        'ltel': 'LTEL',
        'status': 'Status',
        'school_year': 'Enrollment Year',
        PG_BEFORE_COL: PG_LABEL_BEFORE,
        PG_AFTER_COL: PG_LABEL_AFTER,
    },
    'config': _progress_growth_cfg(),
}


def upsert_dataset(spec: dict, owner):
    from dataviz.models import Dataset, DataVizDatasetFolder

    mappings = {c: c for c in spec['columns']}
    dataset = Dataset.objects.filter(name=spec['name']).order_by('id').first()
    if dataset is None:
        dataset = Dataset(name=spec['name'], owner=owner)
    else:
        dataset.owner = owner
    dataset.source_type = Dataset.SOURCE_SQL
    dataset.source_sql = spec['sql']
    dataset.base_table = 'current_student'
    dataset.distinct = False
    dataset.columns = spec['columns']
    dataset.column_mappings = mappings
    dataset.joins = []
    dataset.filters = []
    dataset.status_filter = []
    dataset.order_by = []
    dataset.description = spec['description']
    dataset.folder = DATASET_FOLDER
    dataset.save()
    if DATASET_FOLDER:
        parts = DATASET_FOLDER.split(' / ')
        for i in range(1, len(parts) + 1):
            DataVizDatasetFolder.objects.get_or_create(path=' / '.join(parts[:i]))
    print(f'  dataset ready: {dataset.name} (#{dataset.pk})')
    return dataset


def upsert_chart(spec: dict, datasets: dict, owner):
    from dataviz.models import SavedChart

    raw_name = spec['name']
    if not raw_name.startswith(ELPAC_PREFIX):
        raise SystemExit(f'Refusing to write chart outside ELPAC set: {raw_name}')
    folder_name = chart_storage_name(raw_name)
    dataset = datasets[spec['dataset']]
    chart = (
        SavedChart.objects.filter(name=folder_name).order_by('id').first()
        or SavedChart.objects.filter(name=raw_name).order_by('id').first()
    )
    if chart is None:
        chart = SavedChart(name=folder_name)
    else:
        chart.name = folder_name
    chart.owner = owner
    chart.chart_type = spec['chart_type']
    chart.config = spec['config']
    chart.source_type = SavedChart.SOURCE_DATASET
    chart.source_id = dataset.pk
    chart.source_sql = ''
    chart.source_filters = spec.get('source_filters', {})
    chart.column_defs = spec.get('column_defs', {})
    chart.school_filter_mode = 'enrolled'
    chart.drill_through_columns = list(spec.get('drill_columns') or [])
    chart.drill_through_filter_map = spec.get('drill_through_filter_map') or {}
    chart.description = spec['config'].get('chart_title', '')
    chart.save()
    print(f'  chart ready:   {chart.name} (#{chart.pk})')
    return chart


def ensure_elpi_comparison_on_page(chart, owner) -> None:
    """Place the comparison chart on the ELPAC page ELPI Results tab (after ELPI by year)."""
    from django.db import transaction

    from dataviz.models import DataVizPage, DataVizPageRow, DataVizPageSection, DataVizPageTab
    from dataviz.utils.page_publish import publish_page

    page = DataVizPage.objects.filter(slug=PAGE_SLUG).first()
    if not page:
        print(f'  skip page: no page with slug {PAGE_SLUG!r} (run create_elpac_dataviz.py first)')
        return

    tab = DataVizPageTab.objects.filter(page=page, name=ELPI_RESULTS_TAB).first()
    if tab is None:
        print(f'  skip page: tab {ELPI_RESULTS_TAB!r} not found on {PAGE_SLUG}')
        return

    existing = (
        DataVizPageSection.objects.filter(page=page, chart=chart)
        .select_related('row', 'row__tab')
        .first()
    )
    if (
        existing
        and existing.row
        and existing.row.tab_id == tab.pk
        and existing.row.label == PAGE_ROW_LABEL
        and existing.gs_w == 12
        and existing.gs_h == 9
    ):
        print('  page: ELPI Comparison already on ELPI Results section')
        return

    from django.db import models

    with transaction.atomic():
        DataVizPageSection.objects.filter(page=page, chart=chart).delete()

        old_labeled = DataVizPageRow.objects.filter(
            page=page, tab=tab, label=PAGE_ROW_LABEL,
        ).first()
        if old_labeled and not old_labeled.sections.filter(chart=chart).exists():
            old_labeled.delete()

        anchor = (
            DataVizPageRow.objects.filter(page=page, tab=tab, label='ELPI by year')
            .order_by('position')
            .first()
        )
        if anchor:
            insert_pos = anchor.position + 1
        else:
            max_pos = DataVizPageRow.objects.filter(page=page, tab=tab).aggregate(
                m=models.Max('position'),
            )['m']
            insert_pos = (max_pos if max_pos is not None else -1) + 1

        comparison_row = DataVizPageRow.objects.filter(
            page=page, tab=tab, label=PAGE_ROW_LABEL,
        ).first()
        if comparison_row is None:
            for row in DataVizPageRow.objects.filter(
                page=page, position__gte=insert_pos,
            ).order_by('-position'):
                row.position += 1
                row.save(update_fields=['position'])
            comparison_row = DataVizPageRow.objects.create(
                page=page, tab=tab, label=PAGE_ROW_LABEL, position=insert_pos,
            )
        elif comparison_row.position != insert_pos:
            comparison_row.position = insert_pos
            comparison_row.save(update_fields=['position', 'label', 'tab'])

        DataVizPageSection.objects.filter(row=comparison_row).delete()
        DataVizPageSection.objects.create(
            page=page,
            row=comparison_row,
            element_type=DataVizPageSection.TYPE_CHART,
            chart=chart,
            show_title=False,
            gs_x=0,
            gs_y=0,
            gs_w=12,
            gs_h=9,
            position=0,
        )

    publish_page(page, owner)
    print(
        f'  page: placed ELPI Comparison on /dataviz/pages/{page.slug}/ '
        f'({ELPI_RESULTS_TAB} → {PAGE_ROW_LABEL})'
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--owner', default='', help='Chart/dataset owner (username or email)')
    parser.add_argument(
        '--skip-page',
        action='store_true',
        help='Do not update the ELPAC Summative page layout',
    )
    parser.add_argument(
        '--check',
        action='store_true',
        help='Run the cohort SQL and print row count (no writes)',
    )
    args = parser.parse_args()

    bootstrap_django()
    if args.check:
        from dataviz.utils.data_loader import run_raw_sql

        result = run_raw_sql(_STUDENTS_SQL)
        if result.get('error'):
            raise SystemExit(f'Cohort query error: {result["error"]}')
        print(f'Cohort rows (both ELPI years): {result.get("row_count", 0)}')
        return

    owner = resolve_owner(args.owner or None)
    enable_dataset_tables()

    print('Upserting ELPI Comparison dataset and chart…')
    datasets = {DATASET_SPEC['name']: upsert_dataset(DATASET_SPEC, owner)}
    chart = upsert_chart(CHART_SPEC, datasets, owner)
    if not args.skip_page:
        ensure_elpi_comparison_on_page(chart, owner)
    print('Done.')


if __name__ == '__main__':
    main()