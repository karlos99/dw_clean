#!/usr/bin/env python
"""Create the College/Career Indicator (CCI) DataViz page.

Read-only PostgreSQL SQL over ``cci_table`` joined to ``current_student`` for
Active students. ``cci_readiness_level`` is normalized to Prepared / Approaching /
Not Prepared and charts organize counts by school.

``cci_table`` is not mirrored into ClickHouse; dataset SQL uses PostgreSQL syntax.

Run inside the Django container::

    docker compose exec django python /app/scripts/create_cci_dataviz.py

Optional:
  ``--owner you@example.com`` (default: first superuser)
  ``--check`` print cohort row counts (no writes)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / 'students'))

from _common import (  # noqa: E402
    GRADE_ORDER,
    SCHOOL_TYPE_ORDER,
    base_chart_cfg,
    bootstrap_django,
    enable_dataset_tables,
    resolve_owner,
    summary_cfg,
    upsert_chart,
    upsert_dataset,
    upsert_page,
)

PREFIX = 'CCI •'
PAGE_SLUG = 'cci-readiness'
PAGE_TITLE = 'CCI Readiness'
PAGE_FOLDER = 'College & Career Readiness / CCI'
CHART_ROOT_FOLDER = 'College_and_Career_Readiness'
CHART_FOLDER = 'cci'
DATASET_FOLDER = 'College & Career Readiness / CCI'
MENU_SLUG = 'college-career-readiness'
MENU_NAME = 'College & Career Readiness'
MENU_ORDER = 56

_THIS_SY = '{{This School Year}}'

READINESS_ORDER = ['Prepared', 'Approaching', 'Not Prepared']
READINESS_COLORS = {
    'Prepared': '#59a14f',
    'Approaching': '#f28e2b',
    'Not Prepared': '#e15759',
    'Unknown': '#bab0ac',
}

PG_GRADE_LABEL = """
CASE
    WHEN upper(trim(coalesce({col}, ''))) IN ('TK') THEN 'TK'
    WHEN upper(trim(coalesce({col}, ''))) IN ('KN', 'K', 'KG') THEN 'KN'
    WHEN upper(trim(coalesce({col}, ''))) IN ('US', '250') THEN 'US.'
    WHEN trim(coalesce({col}, '')) ~ '^[0-9]+$' THEN lpad(trim({col})::text, 2, '0')
    WHEN trim(coalesce({col}, '')) = '' THEN 'Unknown'
    ELSE trim({col})
END"""

# Avoid SQL ``replace()`` — run_raw_sql treats the word ``replace`` as a blocked keyword.
_READINESS_LABEL_SQL = """
CASE lower(btrim(coalesce(c.cci_readiness_level, '')))
    WHEN 'prepared' THEN 'Prepared'
    WHEN 'approaching' THEN 'Approaching'
    WHEN 'not_prepared' THEN 'Not Prepared'
    WHEN '' THEN 'Unknown'
    ELSE initcap(translate(btrim(c.cci_readiness_level), '_', ' '))
END"""

_COHORT_SQL = f"""
SELECT
    cs.ssid AS ssid,
    coalesce(cs.stu_annual_key, '') AS stu_annual_key,
    coalesce(cs.student_name, c.student_name, '') AS student_name,
    coalesce(cs.student_id, c.student_id, '') AS student_id,
    coalesce(cs.grade, c.grade, '') AS grade,
    ({PG_GRADE_LABEL.format(col='cs.grade')}) AS grade_label,
    coalesce(nullif(btrim(cs.school), ''), nullif(btrim(c.school), ''), 'Unknown') AS school,
    coalesce(cs.school_state_id, '') AS school_state_id,
    coalesce(nullif(btrim(sch.school_group), ''), 'Unknown') AS school_group,
    coalesce(cs.status, '') AS status,
    coalesce(cs.school_year, c.school_year, '{_THIS_SY}') AS school_year,
    ({_READINESS_LABEL_SQL}) AS cci_readiness_level,
    coalesce(c.uc_csu_met, '') AS uc_csu_met,
    coalesce(c.cte_p_met, '') AS cte_p_met,
    coalesce(c.cte_c_met, '') AS cte_c_met,
    coalesce(c.ap_met, '') AS ap_met,
    coalesce(c.ib_met, '') AS ib_met,
    coalesce(c.cc_met, '') AS cc_met,
    coalesce(c.sb_i_met, '') AS sb_i_met,
    coalesce(c.sb_ii_met, '') AS sb_ii_met,
    coalesce(c.sb_both_l3_met, '') AS sb_both_l3_met,
    coalesce(c.sb_both_l2_met, '') AS sb_both_l2_met,
    coalesce(c.lms_met, '') AS lms_met,
    coalesce(c.wbl_proxy_met, '') AS wbl_proxy_met,
    coalesce(c.prepared_path_count, '') AS prepared_path_count,
    coalesce(c.prepared_paths, '') AS prepared_paths,
    coalesce(c.approaching_path_count, '') AS approaching_path_count,
    coalesce(c.approaching_paths, '') AS approaching_paths
FROM cci_table AS c
INNER JOIN current_student AS cs
    ON cs.ssid = c.ssid
   AND cs.school_year = c.school_year
LEFT JOIN (
    SELECT state_id, max(school_group) AS school_group
    FROM school
    WHERE state_id IS NOT NULL AND btrim(state_id) <> ''
    GROUP BY state_id
) AS sch ON sch.state_id = cs.school_state_id
WHERE cs.status = 'Active'
  AND cs.ssid IS NOT NULL AND btrim(cs.ssid) <> ''
  AND c.cci_readiness_level IS NOT NULL AND btrim(c.cci_readiness_level) <> ''
  AND ({_READINESS_LABEL_SQL}) <> 'Unknown'
"""

_DRILL_COLUMNS = [
    'ssid', 'stu_annual_key', 'student_name', 'student_id', 'grade', 'grade_label',
    'school', 'school_state_id', 'school_group', 'status', 'school_year',
    'cci_readiness_level',
    'prepared_path_count', 'prepared_paths', 'approaching_path_count', 'approaching_paths',
    'uc_csu_met', 'cte_p_met', 'cte_c_met', 'ap_met', 'ib_met', 'cc_met',
    'sb_i_met', 'sb_ii_met', 'sb_both_l3_met', 'sb_both_l2_met', 'lms_met', 'wbl_proxy_met',
]

_COLUMN_DEFS = {
    'student_name': 'Student',
    'ssid': 'SSID',
    'student_id': 'Student ID',
    'grade': 'Grade',
    'grade_label': 'Grade Label',
    'school': 'School',
    'school_state_id': 'School State ID',
    'school_group': 'School Type',
    'status': 'Status',
    'school_year': 'School Year',
    'cci_readiness_level': 'CCI Readiness',
    'prepared_path_count': 'Prepared path count',
    'prepared_paths': 'Prepared paths',
    'approaching_path_count': 'Approaching path count',
    'approaching_paths': 'Approaching paths',
    'uc_csu_met': 'UC/CSU met',
    'cte_p_met': 'CTE participant met',
    'cte_c_met': 'CTE completer met',
    'ap_met': 'AP met',
    'ib_met': 'IB met',
    'cc_met': 'CC met',
    'sb_i_met': 'SB I met',
    'sb_ii_met': 'SB II met',
    'sb_both_l3_met': 'SB both L3 met',
    'sb_both_l2_met': 'SB both L2 met',
    'lms_met': 'LMS met',
    'wbl_proxy_met': 'WBL proxy met',
}


def _filter_sql(expr: str) -> str:
    return f"""
SELECT DISTINCT ({expr}) AS v
FROM ({_COHORT_SQL}) AS d
WHERE trim(v::text) <> ''
ORDER BY v
"""


DATASET_NAME = f'{PREFIX} Active Cohort'


def build_specs() -> dict:
    dataset_spec = {
        'name': DATASET_NAME,
        'sql': _COHORT_SQL,
        'base_table': 'cci_table',
        'columns': _DRILL_COLUMNS,
        'folder': DATASET_FOLDER,
        'description': (
            'Active students with a CCI readiness level from cci_table for the '
            'enrollment school year.'
        ),
    }

    chart_specs = [
        {
            'name': f'{PREFIX} Readiness Mix by School',
            'chart_type': 'stacked_bar',
            'dataset': DATASET_NAME,
            'drill_columns': _DRILL_COLUMNS,
            'column_defs': _COLUMN_DEFS,
            'config': base_chart_cfg(
                'stacked_bar',
                'CCI Readiness by School',
                x_col='school',
                y_col='ssid',
                agg='count_unique',
                stack_col='cci_readiness_level',
                series_col='cci_readiness_level',
                sort_col='_value',
                sort_dir='desc',
                top_n=30,
                stack_order=READINESS_ORDER,
                color_map=READINESS_COLORS,
                x_label_rotation=35,
                one_row_per_stu_annual_key=True,
                skip_page_filters=['school'],
            ),
        },
        {
            'name': f'{PREFIX} Readiness by School Type',
            'chart_type': 'stacked_bar',
            'dataset': DATASET_NAME,
            'drill_columns': _DRILL_COLUMNS,
            'column_defs': _COLUMN_DEFS,
            'config': base_chart_cfg(
                'stacked_bar',
                'CCI Readiness by School Type',
                x_col='school_group',
                y_col='ssid',
                agg='count_unique',
                stack_col='cci_readiness_level',
                series_col='cci_readiness_level',
                sort_col='__manual__',
                category_order=SCHOOL_TYPE_ORDER,
                stack_order=READINESS_ORDER,
                color_map=READINESS_COLORS,
                one_row_per_stu_annual_key=True,
            ),
        },
        {
            'name': f'{PREFIX} District Readiness Mix',
            'chart_type': 'bar',
            'dataset': DATASET_NAME,
            'drill_columns': _DRILL_COLUMNS,
            'column_defs': _COLUMN_DEFS,
            'config': base_chart_cfg(
                'bar',
                'CCI Readiness (District)',
                x_col='cci_readiness_level',
                y_col='ssid',
                agg='count_unique',
                sort_col='__manual__',
                category_order=READINESS_ORDER,
                color_map=READINESS_COLORS,
                one_row_per_stu_annual_key=True,
            ),
        },
        {
            'name': f'{PREFIX} Readiness by Grade',
            'chart_type': 'stacked_bar',
            'dataset': DATASET_NAME,
            'drill_columns': _DRILL_COLUMNS,
            'column_defs': _COLUMN_DEFS,
            'config': base_chart_cfg(
                'stacked_bar',
                'CCI Readiness by Grade',
                x_col='grade_label',
                y_col='ssid',
                agg='count_unique',
                stack_col='cci_readiness_level',
                series_col='cci_readiness_level',
                sort_col='__manual__',
                category_order=GRADE_ORDER,
                stack_order=READINESS_ORDER,
                color_map=READINESS_COLORS,
                one_row_per_stu_annual_key=True,
            ),
        },
        {
            'name': f'{PREFIX} School Readiness Table',
            'chart_type': 'summary_table',
            'dataset': DATASET_NAME,
            'drill_columns': _DRILL_COLUMNS,
            'column_defs': _COLUMN_DEFS,
            'config': summary_cfg(
                'CCI Readiness Counts by School',
                'school',
                'cci_readiness_level',
                agg='count_unique',
                value_col='ssid',
            ),
        },
    ]

    page_spec = {
        'title': PAGE_TITLE,
        'slug': PAGE_SLUG,
        'folder': PAGE_FOLDER,
        'show_chart_titles': False,
        'description': (
            'College/Career Indicator readiness for Active students, sourced from '
            'cci_table and organized by school. Prepared, Approaching, and Not '
            'Prepared levels are normalized from cci_readiness_level.'
        ),
        'page_filters': [
            {
                'id': 'school_year',
                'label': 'School Year',
                'source_col': 'school_year',
                'source_table': 'cci_table',
                'source_distinct_sql': _filter_sql('d.school_year'),
                'widget': 'select',
                'default_val': '__sy_this__',
                'hidden': False,
            },
            {
                'id': 'school_group',
                'label': 'School Type',
                'source_col': 'school_group',
                'source_table': 'cci_table',
                'source_distinct_sql': _filter_sql('d.school_group'),
                'widget': 'multi',
                'default_val': '',
                'hidden': False,
            },
            {
                'id': 'school',
                'label': 'School',
                'source_col': 'school',
                'source_table': 'cci_table',
                'source_distinct_sql': _filter_sql('d.school'),
                'widget': 'multi',
                'default_val': '',
                'hidden': False,
            },
            {
                'id': 'grade',
                'label': 'Grade',
                'source_col': 'grade_label',
                'source_table': 'cci_table',
                'source_distinct_sql': _filter_sql('d.grade_label'),
                'widget': 'multi',
                'default_val': '',
                'hidden': False,
            },
            {
                'id': 'cci_readiness_level',
                'label': 'CCI Readiness',
                'source_col': 'cci_readiness_level',
                'source_table': 'cci_table',
                'source_distinct_sql': _filter_sql('d.cci_readiness_level'),
                'widget': 'multi',
                'default_val': '',
                'hidden': False,
            },
        ],
        'tabs': ['By School', 'Overview'],
        'rows': [
            {
                'tab': 'By School',
                'label': 'Readiness by school',
                'sections': [
                    {
                        'chart': f'{PREFIX} Readiness Mix by School',
                        'gs_x': 0,
                        'gs_w': 12,
                        'gs_h': 11,
                    },
                ],
            },
            {
                'tab': 'By School',
                'label': 'School summary',
                'sections': [
                    {
                        'chart': f'{PREFIX} School Readiness Table',
                        'gs_x': 0,
                        'gs_w': 12,
                        'gs_h': 12,
                    },
                ],
            },
            {
                'tab': 'Overview',
                'label': 'District and school type',
                'sections': [
                    {
                        'chart': f'{PREFIX} District Readiness Mix',
                        'gs_x': 0,
                        'gs_w': 5,
                        'gs_h': 8,
                    },
                    {
                        'chart': f'{PREFIX} Readiness by School Type',
                        'gs_x': 5,
                        'gs_w': 7,
                        'gs_h': 8,
                    },
                ],
            },
            {
                'tab': 'Overview',
                'label': 'By grade',
                'sections': [
                    {
                        'chart': f'{PREFIX} Readiness by Grade',
                        'gs_x': 0,
                        'gs_w': 12,
                        'gs_h': 9,
                    },
                ],
            },
        ],
    }

    return {
        'dataset_spec': dataset_spec,
        'chart_specs': chart_specs,
        'page_spec': page_spec,
    }


def attach_to_college_career_menu(page, order: int = 2) -> None:
    from users.models_pages import Page

    category, _ = Page.objects.update_or_create(
        slug=MENU_SLUG,
        defaults={
            'name': MENU_NAME,
            'app_reference': 'college-career-readiness',
            'description': 'College and career readiness dashboards',
            'url_path': '',
            'status': 'active',
            'is_menu_category': True,
            'show_in_menu': True,
            'menu_order': MENU_ORDER,
            'required_roles': [],
            'is_public': False,
        },
    )
    if not page.linked_site_page_id:
        return
    site = Page.objects.get(pk=page.linked_site_page_id)
    site.parent_page = category
    site.menu_order = order
    site.show_in_menu = True
    site.status = 'active'
    site.save(update_fields=['parent_page', 'menu_order', 'show_in_menu', 'status'])
    print(f'  menu: {MENU_NAME} -> {site.name} (order {order})')


def _run_check() -> None:
    from django.db import connection

    with connection.cursor() as cur:
        cur.execute(f'SELECT count(*) FROM ({_COHORT_SQL}) AS q')
        total = cur.fetchone()[0]
        print(f'Active CCI cohort rows: {total}')
        cur.execute(f"""
            SELECT cci_readiness_level, count(*) AS n
            FROM ({_COHORT_SQL}) AS q
            GROUP BY 1
            ORDER BY 1
        """)
        print('By readiness level:')
        for level, n in cur.fetchall():
            print(f'  {level}: {n}')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--owner', default='', help='Owner username or email.')
    parser.add_argument('--check', action='store_true', help='Run cohort SQL counts only.')
    args = parser.parse_args()

    project_dir = bootstrap_django()
    print(f'Django project: {project_dir}')

    if args.check:
        _run_check()
        return

    owner = resolve_owner(args.owner or None)
    print(f'Using owner: {owner}')

    specs = build_specs()
    enable_dataset_tables(['cci_table', 'current_student', 'school'])

    dataset = upsert_dataset(specs['dataset_spec'], owner, default_folder=DATASET_FOLDER)
    datasets = {dataset.name: dataset}
    charts = {
        spec['name']: upsert_chart(
            spec,
            datasets,
            owner,
            chart_root=CHART_ROOT_FOLDER,
            chart_folder=CHART_FOLDER,
            allowed_prefix=PREFIX,
        )
        for spec in specs['chart_specs']
    }
    page = upsert_page(specs['page_spec'], charts, owner)
    attach_to_college_career_menu(page, order=2)
    print(f'CCI page ready -> /dataviz/pages/{PAGE_SLUG}/')


if __name__ == '__main__':
    main()