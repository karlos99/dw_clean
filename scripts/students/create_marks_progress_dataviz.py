#!/usr/bin/env python
"""Create the Students -> Marks (ELD vs English) DataViz page.

Progress-growth matrices compare **ELD** and **English/ELA** marks for the **same**
marking period on the current-year roster (Active students):

* Middle school (grades 6–8): P1, Q1, P2, Q2
* High school (grades 9–12): P1, Q1, P2, Q2

Matrix rows/columns use grouped A–F letters (A+/A/A- → A). Students must have
a letter mark in both an ELD course (state code **9104**) and an English course (state codes listed below) for that period.

English state course codes: 9102, 9105, 9106, 9107, 9108, 9116, 9117, 9118, 9119,
9226, 9120, 9121, 9100. ELD state course code: **9104**. Codes come from
``schedule_list.course_state_equivalence_code`` (fallback ``course_code``), joined to marks by
student, school year, and course name.

Prerequisite sync::

    docker compose exec django python manage.py sync_to_clickhouse \\
        --tables current_student,analytics_student_marks

Run inside the Django container::

    docker compose exec django python /app/scripts/students/create_marks_progress_dataviz.py

Optional:
  ``--owner you@example.com`` (default: first superuser)
  ``--check`` print cohort row counts (no writes)
  ``--discover`` list ELD / English courses and periods in ClickHouse
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _common import (  # noqa: E402
    CHART_ROOT_FOLDER,
    attach_page_to_students_menu,
    bootstrap_django,
    current_school_year,
    enable_dataset_tables,
    resolve_owner,
    upsert_chart,
    upsert_dataset,
    upsert_page,
)

PREFIX = 'Students • Marks •'
PAGE_SLUG = 'students-marks'
PAGE_FOLDER = 'Students / Marks'
CHART_FOLDER = 'marks_progress'
DATASET_FOLDER = 'Students / Marks'

_THIS_SY = '{{This School Year}}'

MARK_PERIODS = ('P1', 'Q1', 'P2', 'Q2')

ELD_STATE_CODE = '9104'
ENGLISH_STATE_CODES = (
    '9102', '9105', '9106', '9107', '9108', '9116', '9117', '9118', '9119',
    '9226', '9120', '9121', '9100',
)
_ENGLISH_STATE_IN = ', '.join(f"'{c}'" for c in ENGLISH_STATE_CODES)

ELD_COL = 'eld_mark'
ENG_COL = 'eng_mark'
ELD_MARK_COL = 'eld_mark_reported'
ENG_MARK_COL = 'eng_mark_reported'
ELD_COURSE_COL = 'eld_course'
ENG_COURSE_COL = 'eng_course'

LETTER_GRADE_RANK_SCALE = ['F', 'D', 'C', 'B', 'A']
LETTER_GRADE_AXIS_ORDER = ['A', 'B', 'C', 'D', 'F']

GRADE_BANDS = (
    ('Middle School', 6, 8, 'MS'),
    ('High School', 9, 12, 'HS'),
)

GRADE_SQL = """
multiIf(
    upper(trimBoth(ifNull({col}, ''))) IN ('TK'), 'TK',
    upper(trimBoth(ifNull({col}, ''))) IN ('KN', 'K', 'KG'), 'KN',
    upper(trimBoth(ifNull({col}, ''))) IN ('US', '250'), 'US.',
    match(trimBoth(ifNull({col}, '')), '^[0-9]+$'),
    lpad(toString(toInt32OrZero(trimBoth({col}))), 2, '0'),
    if(trimBoth(ifNull({col}, '')) = '', 'Unknown', trimBoth({col}))
)"""

_MARK_BLANK = (
    "trim(toString(sm.mark)) = '' "
    "OR lower(trim(toString(sm.mark))) IN "
    "('nan','ns','n/a','na','n/s','null','none','-')"
)

_MARK_NORM_SQL = """
multiIf(
    trimBoth(toString(sm.mark)) = '',
    '',
    NOT match(trimBoth(toString(sm.mark)), '^[A-Za-z]'),
    upperUTF8(trimBoth(toString(sm.mark))),
    concat(
        upperUTF8(substring(trimBoth(toString(sm.mark)), 1, 1)),
        if(
            (length(trimBoth(toString(sm.mark))) >= 2)
            AND (substring(trimBoth(toString(sm.mark)), 2, 1) IN ('+', '-')),
            substring(trimBoth(toString(sm.mark)), 2, 1),
            ''
        )
    )
)
"""

_SCHEDULE_CODES_CTE = """
schedule_codes AS (
    SELECT
        ssid,
        school_year,
        trimBoth(ifNull(course_name, '')) AS course_name,
        anyHeavy(
            trimBoth(ifNull(course_state_equivalence_code, ifNull(course_code, '')))
        ) AS state_code
    FROM schedule_list
    WHERE trimBoth(ifNull(course_state_equivalence_code, ifNull(course_code, ''))) != ''
    GROUP BY ssid, school_year, course_name
)
"""

_TRACK_FROM_STATE = f"""
multiIf(
    sc.state_code = '{ELD_STATE_CODE}', 'eld',
    sc.state_code IN ({_ENGLISH_STATE_IN}), 'eng',
    ''
)
"""

_DRILL_COLUMNS = [
    'student_name',
    'ssid',
    'student_id',
    'grade',
    'grade_label',
    'school',
    'status',
    'school_year',
    'mark_period',
    ELD_COURSE_COL,
    ENG_COURSE_COL,
    ELD_MARK_COL,
    ENG_MARK_COL,
    ELD_COL,
    ENG_COL,
]

_DISCOVER_SQL = f"""
WITH {_SCHEDULE_CODES_CTE}
SELECT
    multiIf(
        sc.state_code = '{ELD_STATE_CODE}', 'ELD',
        sc.state_code IN ({_ENGLISH_STATE_IN}), 'English',
        'Other'
    ) AS track,
    sm.course_name,
    sc.state_code,
    sm.mark_period,
    count() AS n
FROM analytics_student_marks AS sm
INNER JOIN current_student AS cs ON sm.ssid = cs.ssid
INNER JOIN schedule_codes AS sc
    ON sc.ssid = sm.ssid
   AND sc.school_year = sm.school_year
   AND sc.course_name = trimBoth(ifNull(sm.course_name, ''))
WHERE cs.status = 'Active'
  AND cs.school_year = '{_THIS_SY}'
  AND sm.school_year = '{_THIS_SY}'
  AND NOT ({_MARK_BLANK})
  AND sc.state_code IN ('{ELD_STATE_CODE}', {_ENGLISH_STATE_IN})
GROUP BY track, sm.course_name, sc.state_code, sm.mark_period
ORDER BY track, sm.course_name, sm.mark_period
LIMIT 200
"""

_FILTER_BASE_SQL = f"""
SELECT
    cs.ssid AS ssid,
    coalesce(cs.school_year, '') AS school_year,
    coalesce(cs.school, '') AS school,
    ({GRADE_SQL.format(col='cs.grade')}) AS grade_label
FROM current_student AS cs
WHERE cs.status = 'Active'
  AND cs.school_year = '{_THIS_SY}'
"""


def _filter_sql(base_sql: str, col: str) -> str:
    return (
        f"SELECT DISTINCT d.{col} AS v "
        f"FROM ({base_sql}) AS d "
        f"WHERE d.{col} IS NOT NULL AND trim(toString(d.{col})) != '' "
        f"ORDER BY v"
    )


def _eld_vs_english_cohort_sql(
    *,
    grade_lo: int,
    grade_hi: int,
    mark_period: str,
) -> str:
    period_lit = mark_period.replace("'", "''")
    return f"""
WITH {_SCHEDULE_CODES_CTE},
marks_classified AS (
    SELECT
        sm.ssid AS ssid,
        sm.course_name AS course_name,
        sc.state_code AS state_code,
        {_MARK_NORM_SQL} AS mark_norm,
        multiIf(
            match({_MARK_NORM_SQL}, '^[A-F][+-]?$'),
            substring({_MARK_NORM_SQL}, 1, 1),
            ''
        ) AS mark_val,
        {_TRACK_FROM_STATE} AS track
    FROM analytics_student_marks AS sm
    INNER JOIN current_student AS cs ON sm.ssid = cs.ssid
    INNER JOIN schedule_codes AS sc
        ON sc.ssid = sm.ssid
       AND sc.school_year = sm.school_year
       AND sc.course_name = trimBoth(ifNull(sm.course_name, ''))
    WHERE cs.status = 'Active'
      AND cs.school_year = '{_THIS_SY}'
      AND sm.school_year = '{_THIS_SY}'
      AND toInt32OrZero(trimBoth(cs.grade)) BETWEEN {grade_lo} AND {grade_hi}
      AND sm.mark_period = '{period_lit}'
      AND NOT ({_MARK_BLANK})
),
marks_valid AS (
    SELECT * FROM marks_classified
    WHERE track != '' AND mark_val IN ('A', 'B', 'C', 'D', 'F')
),
eld_pick AS (
    SELECT
        ssid,
        argMin(course_name, course_name) AS {ELD_COURSE_COL},
        argMin(mark_norm, course_name) AS {ELD_MARK_COL},
        argMin(mark_val, course_name) AS {ELD_COL}
    FROM marks_valid
    WHERE track = 'eld'
    GROUP BY ssid
),
eng_pick AS (
    SELECT
        ssid,
        argMin(course_name, course_name) AS {ENG_COURSE_COL},
        argMin(mark_norm, course_name) AS {ENG_MARK_COL},
        argMin(mark_val, course_name) AS {ENG_COL}
    FROM marks_valid
    WHERE track = 'eng'
    GROUP BY ssid
)
SELECT
    cs.ssid AS ssid,
    coalesce(cs.student_name, '') AS student_name,
    coalesce(cs.student_id, '') AS student_id,
    coalesce(cs.grade, '') AS grade,
    ({GRADE_SQL.format(col='cs.grade')}) AS grade_label,
    coalesce(cs.school, '') AS school,
    coalesce(cs.status, '') AS status,
    coalesce(cs.school_year, '') AS school_year,
    '{period_lit}' AS mark_period,
    coalesce(eld.{ELD_COURSE_COL}, '') AS {ELD_COURSE_COL},
    coalesce(eng.{ENG_COURSE_COL}, '') AS {ENG_COURSE_COL},
    coalesce(eld.{ELD_MARK_COL}, '') AS {ELD_MARK_COL},
    coalesce(eng.{ENG_MARK_COL}, '') AS {ENG_MARK_COL},
    coalesce(eld.{ELD_COL}, '') AS {ELD_COL},
    coalesce(eng.{ENG_COL}, '') AS {ENG_COL}
FROM current_student AS cs
INNER JOIN eld_pick AS eld ON eld.ssid = cs.ssid
INNER JOIN eng_pick AS eng ON eng.ssid = cs.ssid
WHERE cs.status = 'Active'
  AND cs.school_year = '{_THIS_SY}'
  AND toInt32OrZero(trimBoth(cs.grade)) BETWEEN {grade_lo} AND {grade_hi}
  AND eld.{ELD_COL} != '' AND eng.{ENG_COL} != ''
"""


def _progress_growth_cfg(
    *,
    title: str,
    period: str,
) -> dict:
    return {
        'chart_type': 'progress_growth',
        'chart_title': title,
        'agg': 'count',
        'x_col': '',
        'y_col': 'ssid',
        'stack_col': '',
        'group_col': '',
        'series_col': '',
        'pg_display': 'matrix',
        'pg_before_col': ELD_COL,
        'pg_after_col': ENG_COL,
        'pg_before_label': f'ELD ({period})',
        'pg_after_label': f'English ({period})',
        'pl_scale': LETTER_GRADE_RANK_SCALE,
        'pg_matrix_axis_order': LETTER_GRADE_AXIS_ORDER,
        'category_order': LETTER_GRADE_AXIS_ORDER,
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


def _dataset_name(band_label: str, period: str) -> str:
    return f'{PREFIX} {band_label} ELD vs English {period} Cohort'


def _chart_name(band_label: str, period: str) -> str:
    return f'{PREFIX} {band_label} ELD vs English ({period})'


def build_mark_progress_bundle() -> dict:
    dataset_specs = []
    chart_specs = []
    cohort_sqls: list[tuple[str, str]] = []
    page_rows: list[dict] = []

    column_defs = {
        'student_name': 'Student',
        'ssid': 'SSID',
        'student_id': 'Student ID',
        'grade': 'Grade',
        'grade_label': 'Grade Label',
        'school': 'School',
        'status': 'Status',
        'school_year': 'Enrollment Year',
        'mark_period': 'Marking period',
        ELD_COURSE_COL: 'ELD course',
        ENG_COURSE_COL: 'English course',
        ELD_MARK_COL: 'ELD mark (reported)',
        ENG_MARK_COL: 'English mark (reported)',
        ELD_COL: 'ELD mark (grouped)',
        ENG_COL: 'English mark (grouped)',
    }

    for band_label, grade_lo, grade_hi, tab_key in GRADE_BANDS:
        tab_name = band_label
        for period in MARK_PERIODS:
            ds_name = _dataset_name(band_label, period)
            ch_name = _chart_name(band_label, period)
            sql = _eld_vs_english_cohort_sql(
                grade_lo=grade_lo,
                grade_hi=grade_hi,
                mark_period=period,
            )
            cohort_sqls.append((f'{band_label} {period}', sql))
            dataset_specs.append({
                'name': ds_name,
                'description': (
                    f'Active {band_label.lower()} students with A–F marks in both ELD (9104) '
                    f'and English (state codes 9100–9121, 9226) for marking period {period}, '
                    f'via schedule state course codes.'
                ),
                'columns': _DRILL_COLUMNS,
                'sql': sql,
            })
            chart_specs.append({
                'name': ch_name,
                'chart_type': 'progress_growth',
                'dataset': ds_name,
                'drill_columns': _DRILL_COLUMNS,
                'column_defs': column_defs,
                'config': _progress_growth_cfg(
                    title=f'{band_label}: ELD vs English ({period})',
                    period=period,
                ),
            })
            page_rows.append({
                'tab': tab_name,
                'label': f'{period}: ELD vs English',
                'sections': [
                    {'chart': ch_name, 'gs_x': 0, 'gs_w': 12, 'gs_h': 9},
                ],
            })

    page_spec = {
        'title': 'Student Marks',
        'slug': PAGE_SLUG,
        'folder': PAGE_FOLDER,
        'show_chart_titles': False,
        'description': (
            'Compare ELD (state course 9104) and English (state courses 9100–9121, 9226) marks '
            'for the same marking period (P1, Q1, P2, Q2). Only A–F letter marks are included '
            '(plus/minus grouped to the base letter).'
        ),
        'page_filters': [
            {
                'id': 'school_year',
                'label': 'School Year',
                'source_col': 'school_year',
                'source_table': 'current_student',
                'source_distinct_sql': _filter_sql(_FILTER_BASE_SQL, 'school_year'),
                'widget': 'select',
                'default_val': '__sy_this__',
                'hidden': False,
            },
            {
                'id': 'school',
                'label': 'School',
                'source_col': 'school',
                'source_table': 'current_student',
                'source_distinct_sql': _filter_sql(_FILTER_BASE_SQL, 'school'),
                'widget': 'multi',
                'default_val': '',
                'hidden': False,
            },
            {
                'id': 'grade',
                'label': 'Grade',
                'source_col': 'grade_label',
                'source_table': 'current_student',
                'source_distinct_sql': _filter_sql(_FILTER_BASE_SQL, 'grade_label'),
                'widget': 'multi',
                'default_val': '',
                'hidden': False,
            },
        ],
        'tabs': ['Middle School', 'High School'],
        'rows': page_rows,
    }

    return {
        'dataset_specs': dataset_specs,
        'chart_specs': chart_specs,
        'page_spec': page_spec,
        'cohort_sqls': cohort_sqls,
    }


def _run_cohort_checks(bundle: dict) -> None:
    from dataviz.utils.data_loader import run_raw_sql

    for label, sql in bundle['cohort_sqls']:
        result = run_raw_sql(sql)
        if result.get('error'):
            raise SystemExit(f'{label} query error: {result["error"]}')
        print(f'{label}: {result.get("row_count", 0)} students')


def _discover() -> None:
    from dataviz.utils.data_loader import run_raw_sql

    sy = current_school_year()
    if sy:
        print(f'Note: DB current school year is {sy!r}; SQL uses placeholder {_THIS_SY}.')
    result = run_raw_sql(_DISCOVER_SQL)
    if result.get('error'):
        raise SystemExit(result['error'])
    rows = result.get('rows') or []
    if not rows:
        print('No ELD / English mark rows found for Active students this school year.')
        return
    print(f'{"track":<8} {"code":<6} {"course":<36} {"period":<8} rows')
    print('-' * 72)
    for row in rows:
        if isinstance(row, dict):
            track = row.get('track', '')
            code = row.get('state_code', '')
            course = row.get('course_name', '')
            period = row.get('mark_period', '')
            n = row.get('n', '')
        else:
            track, course, code, period, n = row[0], row[1], row[2], row[3], row[4]
        print(
            f'{str(track):<8} {str(code):<6} {str(course)[:36]:<36} {str(period):<8} {n}'
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--owner', default='', help='Owner username or email.')
    parser.add_argument('--check', action='store_true', help='Run cohort SQL counts only.')
    parser.add_argument(
        '--discover',
        action='store_true',
        help='List ELD and English courses/periods in ClickHouse (no writes).',
    )
    args = parser.parse_args()

    project_dir = bootstrap_django()
    print(f'Django project: {project_dir}')

    if args.discover:
        _discover()
        return

    bundle = build_mark_progress_bundle()

    if args.check:
        _run_cohort_checks(bundle)
        return

    owner = resolve_owner(args.owner or None)
    print(f'Using owner: {owner}')
    print(f'Charts: {len(bundle["chart_specs"])} (ELD vs English × {MARK_PERIODS} × 2 bands)')

    enable_dataset_tables(['current_student', 'analytics_student_marks', 'schedule_list'])

    datasets = {
        spec['name']: upsert_dataset(spec, owner, default_folder=DATASET_FOLDER)
        for spec in bundle['dataset_specs']
    }
    charts = {
        spec['name']: upsert_chart(
            spec,
            datasets,
            owner,
            chart_root=CHART_ROOT_FOLDER,
            chart_folder=CHART_FOLDER,
            allowed_prefix=PREFIX,
        )
        for spec in bundle['chart_specs']
    }
    page = upsert_page(bundle['page_spec'], charts, owner)
    attach_page_to_students_menu(page, 3)
    print('Student Marks page ready (Students menu → /dataviz/pages/students-marks/).')


if __name__ == '__main__':
    main()