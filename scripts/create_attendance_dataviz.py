#!/usr/bin/env python
"""Create the Attendance DataViz datasets, charts, and page.

Absence levels are derived from ``atendace_rate`` on ``current_student`` (100 =
perfect attendance, no absences):

  * No absence — 0.0% absence
  * Moderate absence — 0.1% to 4.9%
  * High absence — 5.0% to 9.9%
  * Chronic absence — 10.0% or above

The page also includes absence-type counts parsed from the ``absence_dates``
JSON on ``student_attendance`` (one row per absence event, mapped to its
instructional week). Both the Absences and Tardies pages live in the Attendance
navbar category under Students.

Run inside the Django container:

    docker compose exec django python manage.py sync_to_clickhouse --tables student_attendance,analytics_student_attendance_weekly
    docker compose exec django python /app/scripts/create_attendance_dataviz.py

Optional: ``--owner you@example.com`` (default: first superuser).
"""
import argparse
import os
import sys
from pathlib import Path

PREFIX = 'Attendance •'


def bootstrap_django() -> str:
    project_dir = os.environ.get('DJANGO_PROJECT_DIR', '').strip()
    if not project_dir or not (Path(project_dir) / 'manage.py').exists():
        start_dirs = [Path(__file__).resolve().parent, Path.cwd()]
        for start in start_dirs:
            for parent in [start, *start.parents]:
                if (parent / 'manage.py').exists():
                    project_dir = str(parent)
                    break
                if (parent / 'django_pro' / 'manage.py').exists():
                    project_dir = str(parent / 'django_pro')
                    break
            if project_dir:
                break
    if not project_dir:
        raise SystemExit(
            'Could not locate the Django project. Set DJANGO_PROJECT_DIR to the '
            'directory containing manage.py (e.g. /app/django_pro).'
        )
    if project_dir not in sys.path:
        sys.path.insert(0, project_dir)
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    import django
    django.setup()
    return project_dir


# ClickHouse analytics SQL (one row per active student with a known attendance rate).
_STUDENTS_SQL = """
SELECT
    cs.stu_annual_key AS stu_annual_key,
    cs.ssid AS ssid,
    cs.student_name AS student_name,
    cs.grade AS grade,
    cs.school AS school,
    cs.school_state_id AS school_state_id,
    cs.status AS status,
    cs.school_year AS school_year,
    cs.atendace_rate AS attendance_rate,
    greatest(0.0, 100.0 - ifNull(cs.atendace_rate, 100.0)) AS absence_pct,
    multiIf(
        ifNull(cs.atendace_rate, 100.0) >= 100.0
            OR greatest(0.0, 100.0 - ifNull(cs.atendace_rate, 100.0)) < 0.1,
        'No Absence',
        greatest(0.0, 100.0 - ifNull(cs.atendace_rate, 100.0)) < 5.0,
        'Moderate Absence',
        greatest(0.0, 100.0 - ifNull(cs.atendace_rate, 100.0)) < 10.0,
        'High Absence',
        'Chronic Absence'
    ) AS absence_category,
    multiIf(
        upper(trimBoth(ifNull(cs.grade, ''))) IN ('TK'), 'TK',
        upper(trimBoth(ifNull(cs.grade, ''))) IN ('KN', 'K', 'KG'), 'KN',
        upper(trimBoth(ifNull(cs.grade, ''))) IN ('US', '250'), 'US.',
        match(trimBoth(ifNull(cs.grade, '')), '^[0-9]+$'),
        lpad(toString(toInt32OrZero(trimBoth(cs.grade))), 2, '0'),
        if(trimBoth(ifNull(cs.grade, '')) = '', 'Unknown', trimBoth(cs.grade))
    ) AS grade_label
FROM current_student AS cs
WHERE cs.atendace_rate IS NOT NULL
  AND cs.status = 'Active'
  AND cs.ssid IS NOT NULL
  AND trimBoth(cs.ssid) != ''
"""

_STUDENT_COLUMNS = [
    'stu_annual_key',
    'ssid',
    'student_name',
    'grade',
    'grade_label',
    'school',
    'school_state_id',
    'status',
    'school_year',
    'attendance_rate',
    'absence_pct',
    'absence_category',
]

_DRILL_COLUMNS = [
    'ssid', 'student_name', 'grade', 'grade_label', 'school', 'school_year',
    'attendance_rate', 'absence_pct', 'absence_category',
]

ABSENCE_COLORS = {
    'No Absence': '#4e79a7',
    'Moderate Absence': '#59a14f',
    'High Absence': '#edc948',
    'Chronic Absence': '#e15759',
}
# Chart builder draws stack_order last-to-first; Chronic ends up on the bottom.
ABSENCE_STACK = ['No Absence', 'Moderate Absence', 'High Absence', 'Chronic Absence']
ABSENCE_CATEGORY_ORDER = ['No Absence', 'Moderate Absence', 'High Absence', 'Chronic Absence']
ABSENCE_TYPE_COLORS = {
    'Excused': '#4e79a7',
    'Uncleared Absence': '#e15759',
    'Verified Sick': '#59a14f',
    'Personal Absence': '#edc948',
    'Indp Study Day': '#76b7b2',
    'Absence': '#f28e2b',
    'Legally Excused': '#9c755f',
    'Suspension': '#b07aa1',
    'Truant': '#ff9da7',
    'School Activity': '#bab0ac',
    'Present': '#a0cbe8',
}
GRADE_ORDER = [
    'TK', 'KN', '01', '02', '03', '04', '05', '06', '07', '08',
    '09', '10', '11', '12', 'US.', 'Unknown',
]

WEEKLY_TABLE = 'analytics_student_attendance_weekly'

INSTRUCTIONAL_WEEK_ORDER = [str(w) for w in range(1, 43)]
SCHOOL_DAY_ORDER = [str(d) for d in range(1, 201)]
TARDY_PERIOD_ORDER = [f'Period {p}' for p in range(0, 12)]

YEAR_LINE_COLORS = {
    '2024-2025': '#4e79a7',
    '2025-2026': '#f28e2b',
    '2026-2027': '#59a14f',
}

YEAR_ATTENDANCE_SHADES = ['#a0cbe8', '#4e79a7', '#1f4e79']
YEAR_ABSENCE_SHADES = ['#f2a3a5', '#e15759', '#a83234']

ATTENDANCE_Y_BANDS = [
    {'y0': 96, 'y1': 100, 'color': 'rgba(89, 161, 79, 0.35)'},
    {'y0': 87, 'y1': 96, 'color': 'rgba(237, 201, 72, 0.35)'},
    {'y0': 85, 'y1': 87, 'color': 'rgba(225, 87, 89, 0.35)'},
]

_WEEKLY_DRILL_COLUMNS = [
    'ssid',
    'student_name',
    'grade',
    'grade_label',
    'school',
    'school_year',
    'school_week',
    'week_label',
    'attendance_rate_week',
]

_WEEKLY_COLUMNS = [
    'ssid',
    'stu_annual_key',
    'student_name',
    'grade',
    'grade_label',
    'school',
    'school_state_id',
    'status',
    'school_year',
    'school_week',
    'week_start_date',
    'week_end_date',
    'week_label',
    'attendance_rate_week',
]

_ABSENCE_EVENT_COLUMNS = [
    'ssid',
    'stu_annual_key',
    'student_name',
    'grade',
    'grade_label',
    'school',
    'school_state_id',
    'status',
    'school_year',
    'school_week',
    'week_start_date',
    'week_end_date',
    'week_label',
    'absence_date',
    'absence_code',
    'absence_type',
    'absence_event_key',
    'absence_count',
]

_ABSENCE_EVENT_DRILL_COLUMNS = [
    'ssid',
    'student_name',
    'grade',
    'grade_label',
    'school',
    'school_year',
    'school_week',
    'week_label',
    'absence_date',
    'absence_code',
    'absence_type',
]

# One row per absence event, placed in its instructional week by comparing the
# JSON ``absence_dates`` event date against the weekly table's date boundaries.
_ABSENCE_EVENTS_SQL = """
SELECT
    w.ssid AS ssid,
    w.stu_annual_key AS stu_annual_key,
    w.student_name AS student_name,
    w.grade AS grade,
    w.grade_label AS grade_label,
    w.school AS school,
    w.school_state_id AS school_state_id,
    w.status AS status,
    w.school_year AS school_year,
    w.school_week AS school_week,
    w.week_start_date AS week_start_date,
    w.week_end_date AS week_end_date,
    w.week_label AS week_label,
    JSONExtractString(ev, 'date') AS absence_date,
    JSONExtractString(ev, 'code') AS absence_code,
    coalesce(
        nullIf(JSONExtractString(ev, 'code_meaning'), ''),
        nullIf(JSONExtractString(ev, 'code'), ''),
        'Unknown'
    ) AS absence_type,
    concat(
        w.ssid, '|', w.school_year, '|',
        JSONExtractString(ev, 'date'), '|',
        JSONExtractString(ev, 'code')
    ) AS absence_event_key,
    toFloat64(1) AS absence_count
FROM analytics_student_attendance_weekly AS w
INNER JOIN student_attendance AS sa
    ON sa.ssid = w.ssid AND sa.school_year = w.school_year
ARRAY JOIN JSONExtractArrayRaw(assumeNotNull(sa.absence_dates)) AS ev
WHERE JSONExtractString(ev, 'date') >= coalesce(w.week_start_date, '')
  AND JSONExtractString(ev, 'date') <= coalesce(w.week_end_date, '')
"""

_WEEKLY_ABSENCE_COLUMNS = [
    'school_year',
    'school',
    'grade_label',
    'school_week',
    'measure',
    'value',
    'tooltip_value',
    'record_count',
]

# Long format, one row per school year, school, grade, instructional week, and
# measure: the attendance rate for that group/week plus the running total of
# absences up to that week. School and grade are kept so page filters can
# recompute both measures for the filtered subset.
_WEEKLY_ABSENCE_SQL = """
WITH attendance_weekly AS (
    SELECT
        school_year,
        coalesce(school, '') AS school,
        coalesce(grade_label, '') AS grade_label,
        school_week,
        round(avg(attendance_rate_week), 2) AS attendance_rate_week,
        count() AS record_count
    FROM analytics_student_attendance_weekly
    WHERE status = 'Active'
    GROUP BY school_year, school, grade_label, school_week
),
absence_weekly AS (
    SELECT
        w.school_year AS school_year,
        coalesce(w.school, '') AS school,
        coalesce(w.grade_label, '') AS grade_label,
        w.school_week AS school_week,
        toFloat64(count()) AS absence_count
    FROM analytics_student_attendance_weekly AS w
    INNER JOIN student_attendance AS sa
        ON sa.ssid = w.ssid AND sa.school_year = w.school_year
    ARRAY JOIN JSONExtractArrayRaw(assumeNotNull(sa.absence_dates)) AS ev
    WHERE w.status = 'Active'
      AND JSONExtractString(ev, 'date') >= coalesce(w.week_start_date, '')
      AND JSONExtractString(ev, 'date') <= coalesce(w.week_end_date, '')
    GROUP BY w.school_year, school, grade_label, w.school_week
),
weekly AS (
    SELECT
        a.school_year AS school_year,
        a.school AS school,
        a.grade_label AS grade_label,
        a.school_week AS school_week,
        a.attendance_rate_week AS attendance_rate_week,
        a.record_count AS record_count,
        sum(coalesce(b.absence_count, 0.0)) OVER (
            PARTITION BY a.school_year, a.school, a.grade_label
            ORDER BY a.school_week
        ) AS cumulative_absences
    FROM attendance_weekly AS a
    LEFT JOIN absence_weekly AS b
        ON b.school_year = a.school_year
       AND b.school = a.school
       AND b.grade_label = a.grade_label
       AND b.school_week = a.school_week
)
SELECT
    school_year,
    school,
    grade_label,
    school_week,
    'Attendance Rate' AS measure,
    attendance_rate_week AS value,
    cumulative_absences AS tooltip_value,
    record_count
FROM weekly
UNION ALL
SELECT
    school_year,
    school,
    grade_label,
    school_week,
    'Cumulative Absences' AS measure,
    cumulative_absences AS value,
    attendance_rate_week AS tooltip_value,
    record_count
FROM weekly
"""

_ATTENDANCE_DRILL_COLUMNS = [
    'ssid',
    'student_name',
    'school_year',
    'school',
    'grade_label',
    'school_week',
    'weekly_absences',
    'cumulative_absences',
    'attendance_rate',
]

# Student-level drill source: one row per student and week with at least one
# absence, carrying that student's cumulative absences through the week and
# their attendance rate.
_ATTENDANCE_DRILL_SQL = """
WITH absence_weekly AS (
    SELECT
        w.ssid AS ssid,
        w.student_name AS student_name,
        w.school_year AS school_year,
        coalesce(w.school, '') AS school,
        coalesce(w.grade_label, '') AS grade_label,
        w.school_week AS school_week,
        round(any(w.attendance_rate_week), 2) AS attendance_rate,
        toFloat64(count()) AS weekly_absences
    FROM analytics_student_attendance_weekly AS w
    INNER JOIN student_attendance AS sa
        ON sa.ssid = w.ssid AND sa.school_year = w.school_year
    ARRAY JOIN JSONExtractArrayRaw(assumeNotNull(sa.absence_dates)) AS ev
    WHERE w.status = 'Active'
      AND JSONExtractString(ev, 'date') >= coalesce(w.week_start_date, '')
      AND JSONExtractString(ev, 'date') <= coalesce(w.week_end_date, '')
    GROUP BY
        w.ssid, w.student_name, w.school_year, w.school, w.grade_label,
        w.school_week
)
SELECT
    ssid,
    student_name,
    school_year,
    school,
    grade_label,
    school_week,
    weekly_absences,
    sum(weekly_absences) OVER (
        PARTITION BY ssid, school_year ORDER BY school_week
    ) AS cumulative_absences,
    attendance_rate
FROM absence_weekly
"""


_SCHOOL_DAY_COLUMNS = [
    'ssid',
    'student_name',
    'grade',
    'grade_label',
    'school',
    'school_state_id',
    'status',
    'school_year',
    'school_day_number',
    'absence_date',
    'absence_type',
    'absence_event_key',
    'absence_count',
]

_SCHOOL_DAY_DRILL_COLUMNS = [
    'ssid',
    'student_name',
    'grade',
    'grade_label',
    'school',
    'school_year',
    'school_day_number',
    'absence_date',
    'absence_type',
]

# Absence events keyed to the district calendar's sequential school-day number.
# Uses dw_cal, which is intentionally read from PostgreSQL rather than ClickHouse.
_SCHOOL_DAY_SQL = """
SELECT
    sa.ssid AS ssid,
    cs.student_name AS student_name,
    cs.grade AS grade,
    CASE
        WHEN upper(trim(coalesce(cs.grade, ''))) = 'TK' THEN 'TK'
        WHEN upper(trim(coalesce(cs.grade, ''))) IN ('KN', 'K', 'KG') THEN 'KN'
        WHEN upper(trim(coalesce(cs.grade, ''))) IN ('US', '250') THEN 'US.'
        WHEN trim(coalesce(cs.grade, '')) ~ '^[0-9]+$'
            THEN lpad((trim(cs.grade))::int::text, 2, '0')
        WHEN trim(coalesce(cs.grade, '')) = '' THEN 'Unknown'
        ELSE trim(cs.grade)
    END AS grade_label,
    cs.school AS school,
    cs.school_state_id AS school_state_id,
    cs.status AS status,
    sa.school_year AS school_year,
    (NULLIF(cal.school_day_number, ''))::int AS school_day_number,
    (ev->>'date') AS absence_date,
    coalesce(
        nullif(ev->>'code_meaning', ''),
        nullif(ev->>'code', ''),
        'Unknown'
    ) AS absence_type,
    concat(
        sa.ssid, '|', sa.school_year, '|',
        ev->>'date', '|', coalesce(ev->>'code', '')
    ) AS absence_event_key,
    1::float8 AS absence_count
FROM student_attendance AS sa
INNER JOIN current_student AS cs ON cs.stu_annual_key = sa.stu_annual_key
INNER JOIN relative_year AS ry ON ry.school_year = sa.school_year
CROSS JOIN LATERAL jsonb_array_elements(sa.absence_dates::jsonb) AS ev
INNER JOIN dw_cal AS cal
    ON cal.calendar_date = (ev->>'date')
   AND cal.school_year_label = sa.school_year
   AND trim(coalesce(cal.is_instructional_day, '')) = '1'
WHERE sa.absence_dates IS NOT NULL
  AND trim(sa.absence_dates::text) NOT IN ('', '[]')
  AND ry.offset_years >= -2
  AND cal.calendar_date <= to_char(CURRENT_DATE, 'YYYY-MM-DD')
"""

_TARDY_COLUMNS = [
    'ssid',
    'student_name',
    'grade',
    'grade_label',
    'school',
    'school_state_id',
    'status',
    'school_year',
    'tardy_date',
    'tardy_period',
    'tardy_period_label',
    'tardy_code',
    'tardy_type',
    'tardy_event_key',
    'tardy_count',
]

_TARDY_DRILL_COLUMNS = [
    'ssid',
    'student_name',
    'grade',
    'grade_label',
    'school',
    'school_year',
    'tardy_date',
    'tardy_period_label',
    'tardy_type',
]

# One row per tardy event parsed from the student_attendance tardy_dates JSON.
_TARDIES_SQL = """
SELECT
    sa.ssid AS ssid,
    cs.student_name AS student_name,
    cs.grade AS grade,
    multiIf(
        upper(trimBoth(ifNull(cs.grade, ''))) IN ('TK'), 'TK',
        upper(trimBoth(ifNull(cs.grade, ''))) IN ('KN', 'K', 'KG'), 'KN',
        upper(trimBoth(ifNull(cs.grade, ''))) IN ('US', '250'), 'US.',
        match(trimBoth(ifNull(cs.grade, '')), '^[0-9]+$'),
        lpad(toString(toInt32OrZero(trimBoth(cs.grade))), 2, '0'),
        if(trimBoth(ifNull(cs.grade, '')) = '', 'Unknown', trimBoth(cs.grade))
    ) AS grade_label,
    cs.school AS school,
    cs.school_state_id AS school_state_id,
    cs.status AS status,
    sa.school_year AS school_year,
    JSONExtractString(ev, 'date') AS tardy_date,
    toInt32OrZero(JSONExtractString(ev, 'period')) AS tardy_period,
    concat('Period ', toString(toInt32OrZero(JSONExtractString(ev, 'period')))) AS tardy_period_label,
    JSONExtractString(ev, 'code') AS tardy_code,
    coalesce(
        nullIf(JSONExtractString(ev, 'code_meaning'), ''),
        nullIf(JSONExtractString(ev, 'code'), ''),
        'Unknown'
    ) AS tardy_type,
    concat(
        sa.ssid, '|', sa.school_year, '|',
        JSONExtractString(ev, 'date'), '|',
        JSONExtractString(ev, 'period'), '|',
        JSONExtractString(ev, 'code')
    ) AS tardy_event_key,
    toFloat64(1) AS tardy_count
FROM student_attendance AS sa
INNER JOIN current_student AS cs ON cs.stu_annual_key = sa.stu_annual_key
ARRAY JOIN JSONExtractArrayRaw(assumeNotNull(sa.tardy_dates)) AS ev
WHERE cs.status = 'Active'
"""


def _recent_school_years(limit: int = 3) -> list[str]:
    from django.db import connection

    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT school_year
            FROM current_student
            WHERE school_year IS NOT NULL AND trim(school_year) != ''
            ORDER BY school_year DESC
            LIMIT %s
            """,
            [limit],
        )
        years = [str(r[0]).strip() for r in cur.fetchall() if r and r[0]]
    return list(reversed(years)) if years else []


def _base_cfg(chart_type, title, **overrides):
    cfg = {
        'chart_type': chart_type,
        'chart_title': title,
        'agg': 'count_unique',
        'x_col': '',
        'y_col': 'ssid',
        'stack_col': '',
        'group_col': '',
        'series_col': '',
        'sort_col': '',
        'sort_dir': 'asc',
        'bar_layout': 'stacked' if chart_type == 'stacked_bar' else 'grouped',
        'bar_orientation': 'vertical',
        'background': 'white',
        'legend_pos': 'bottom',
        'data_labels': True,
        'show_grid': True,
        'show_tooltip': True,
        'show_zoom': False,
        'animation': True,
        'palette': '',
        'color_map': ABSENCE_COLORS,
        'label_position': 'inside',
        'x_label_rotation': 0,
        'y_axis_min': 0,
    }
    cfg.update(overrides)
    return cfg


DATASET_SPECS = [
    {
        'name': f'{PREFIX} Weekly by School Week',
        'base_table': WEEKLY_TABLE,
        'columns': _WEEKLY_COLUMNS,
        'description': (
            'One row per active student and instructional school week. '
            'Attendance rate is cumulative through that week (instructional days '
            'from dw_cal minus absences parsed from absence_dates).'
        ),
        'status_filter': ['Active'],
    },
    {
        'name': f'{PREFIX} Weekly Attendance and Cumulative Absences',
        'description': (
            'Long format: one row per school year, school, grade, instructional '
            'week, and measure. The measure is either the attendance rate for '
            'the week (two decimals) or the running total of absences from the '
            'start of that school year through the week. Keeping school and '
            'grade lets page filters recompute both measures for the filtered '
            'students.'
        ),
        'columns': _WEEKLY_ABSENCE_COLUMNS,
        'sql': _WEEKLY_ABSENCE_SQL,
    },
    {
        'name': f'{PREFIX} Student Absences by Week',
        'description': (
            'Student-level drill source: one row per student and instructional '
            'week with at least one absence, including the week absences, the '
            'running total through that week, and the attendance rate.'
        ),
        'columns': _ATTENDANCE_DRILL_COLUMNS,
        'sql': _ATTENDANCE_DRILL_SQL,
    },
    {
        'name': f'{PREFIX} Absence Events by Week',
        'description': (
            'One row per absence event from the student_attendance absence_dates '
            'JSON, mapped to its instructional school week. Used for absence-type '
            'counts, year-over-year trends, and student-group comparisons.'
        ),
        'columns': _ABSENCE_EVENT_COLUMNS,
        'sql': _ABSENCE_EVENTS_SQL,
    },
    {
        'name': f'{PREFIX} Absences by School Day',
        'description': (
            'One row per absence event from the student_attendance absence_dates '
            'JSON, labelled with the district calendar school-day number so counts '
            'can be charted by school day instead of calendar date.'
        ),
        'columns': _SCHOOL_DAY_COLUMNS,
        'sql': _SCHOOL_DAY_SQL,
    },
    {
        'name': f'{PREFIX} Tardies by Period',
        'description': (
            'One row per tardy event from the student_attendance tardy_dates JSON, '
            'including the recorded period and grade so tardies can be counted by '
            'period and student group.'
        ),
        'columns': _TARDY_COLUMNS,
        'sql': _TARDIES_SQL,
    },
    {
        'name': f'{PREFIX} Students',
        'description': (
            'One row per active student with a known attendance rate. '
            'Absence percent is 100 minus attendance rate; categories follow '
            'chronic absence reporting bands (0%, 0.1–4.9%, 5–9.9%, 10%+).'
        ),
        'columns': _STUDENT_COLUMNS,
        'sql': _STUDENTS_SQL,
    },
]

CHART_SPECS = [
    {
        'name': f'{PREFIX} Weekly Attendance Trend',
        'chart_type': 'line',
        'dataset': f'{PREFIX} Weekly by School Week',
        'source_filters': {},  # filled in main() with last three school years
        'recent_years': True,
        'drill_columns': _WEEKLY_DRILL_COLUMNS,
        'drill_through_filter_map': {
            'x_col': 'school_week',
            'series_col': 'school_year',
        },
        'column_defs': {
            'school_week': 'School Instructional Week',
            'attendance_rate_week': '% Attendance',
            'school_year': 'School Year',
        },
        'config': _base_cfg(
            'line',
            'The weekly attendance trend for students over the last 3 years.',
            x_col='school_week',
            y_col='attendance_rate_week',
            stack_col='school_year',
            agg='avg',
            agg_decimals=2,
            sort_col='__manual__',
            category_order=INSTRUCTIONAL_WEEK_ORDER,
            show_grid=False,
            data_labels=True,
            show_points=True,
            smooth=False,
            y_axis_min=85,
            y_axis_max=100,
            skip_page_filters=['school_year'],
            truncate_current_year_at_last_data=True,
            color_map=YEAR_LINE_COLORS,
            y_band_zones=ATTENDANCE_Y_BANDS,
            legend_pos='bottom',
        ),
    },
    {
        'name': f'{PREFIX} Cumulative Absences by Week',
        'chart_type': 'line',
        'dataset': f'{PREFIX} Weekly Attendance and Cumulative Absences',
        'source_filters': {'measure': ['Cumulative Absences']},
        'recent_years': True,
        'recent_years_colors': 'absence',
        'drill_dataset': f'{PREFIX} Student Absences by Week',
        'drill_columns': _ATTENDANCE_DRILL_COLUMNS,
        'drill_through_filter_map': {
            'x_col': 'school_week',
            'series_col': 'school_year',
        },
        'column_defs': {
            'school_week': 'Instructional Week',
            'value': 'Cumulative Absences',
            'school_year': 'School Year',
        },
        'config': _base_cfg(
            'line', 'Cumulative Absences by Week (Last 3 School Years)',
            x_col='school_week',
            y_col='value',
            stack_col='school_year',
            series_col='school_year',
            agg='sum',
            sort_col='__manual__',
            category_order=INSTRUCTIONAL_WEEK_ORDER,
            skip_page_filters=['school_year'],
            drill_skip_source_filters=['measure'],
            show_grid=True,
            data_labels=False,
            show_points=True,
            smooth=False,
            sparse_series=True,
            zero_as_gap=True,
            connect_nulls=True,
            tooltip_show_count=False,
            y_axis_min=0,
            legend_pos='bottom',
        ),
    },
    {
        'name': f'{PREFIX} Attendance Rate by Week',
        'chart_type': 'line',
        'dataset': f'{PREFIX} Weekly Attendance and Cumulative Absences',
        'source_filters': {'measure': ['Attendance Rate']},
        'recent_years': True,
        'recent_years_colors': 'attendance',
        'drill_dataset': f'{PREFIX} Student Absences by Week',
        'drill_columns': _ATTENDANCE_DRILL_COLUMNS,
        'drill_through_filter_map': {
            'x_col': 'school_week',
            'series_col': 'school_year',
        },
        'column_defs': {
            'school_week': 'Instructional Week',
            'value': '% Attendance',
            'school_year': 'School Year',
        },
        'config': _base_cfg(
            'line', 'Attendance Rate by Week (Last 3 School Years)',
            x_col='school_week',
            y_col='value',
            stack_col='school_year',
            series_col='school_year',
            agg='avg',
            weight_col='record_count',
            agg_decimals=2,
            sort_col='__manual__',
            category_order=INSTRUCTIONAL_WEEK_ORDER,
            skip_page_filters=['school_year'],
            drill_skip_source_filters=['measure'],
            show_grid=True,
            data_labels=False,
            show_points=True,
            smooth=False,
            sparse_series=True,
            zero_as_gap=True,
            connect_nulls=True,
            tooltip_show_pct=False,
            tooltip_show_count=False,
            tooltip_value_col='tooltip_value',
            tooltip_value_agg='sum',
            tooltip_value_label='Absences',
            y_axis_min=85,
            y_axis_max=100,
            legend_pos='bottom',
        ),
    },
    {
        'name': f'{PREFIX} Share by Absence Level',
        'chart_type': 'bar',
        'dataset': f'{PREFIX} Students',
        'drill_columns': _DRILL_COLUMNS,
        'column_defs': {
            'absence_category': 'Absence Level',
            'ssid': 'Students',
        },
        'config': _base_cfg(
            'bar', 'Share of Students by Absence Level',
            x_col='absence_category',
            y_col='ssid',
            agg='count_unique',
            sort_col='__manual__',
            category_order=ABSENCE_CATEGORY_ORDER,
            show_percent=True,
            student_share_percent=True,
            percent_decimals=1,
            show_percent_symbol=True,
            y_axis_max=100,
            one_row_per_stu_annual_key=True,
            one_row_per_ssid=True,
            data_labels=True,
            label_position='top',
        ),
    },
    {
        'name': f'{PREFIX} Share by Grade',
        'chart_type': 'stacked_bar',
        'dataset': f'{PREFIX} Students',
        'drill_columns': _DRILL_COLUMNS,
        'column_defs': {
            'grade_label': 'Grade',
            'absence_category': 'Absence Level',
            'ssid': 'Students',
        },
        'config': _base_cfg(
            'stacked_bar', 'Share of Students by Grade and Absence Level',
            x_col='grade_label',
            y_col='ssid',
            agg='count_unique',
            stack_col='absence_category',
            series_col='absence_category',
            sort_col='__manual__',
            category_order=GRADE_ORDER,
            stack_order=ABSENCE_STACK,
            show_percent=True,
            percent_decimals=1,
            show_percent_symbol=True,
            y_axis_max=100,
            one_row_per_stu_annual_key=True,
            one_row_per_ssid=True,
            data_labels=True,
            label_position='inside',
        ),
    },
    {
        'name': f'{PREFIX} Absence Types by Week',
        'chart_type': 'stacked_bar',
        'dataset': f'{PREFIX} Absence Events by Week',
        'drill_columns': _ABSENCE_EVENT_DRILL_COLUMNS,
        'drill_through_filter_map': {
            'x_col': 'school_week',
            'series_col': 'absence_type',
        },
        'column_defs': {
            'school_week': 'Instructional Week',
            'absence_type': 'Absence Type',
            'absence_count': 'Absences',
        },
        'config': _base_cfg(
            'stacked_bar', 'Absences by Type and Instructional Week',
            x_col='school_week',
            y_col='absence_count',
            agg='sum',
            stack_col='absence_type',
            series_col='absence_type',
            sort_col='__manual__',
            category_order=INSTRUCTIONAL_WEEK_ORDER,
            color_map=ABSENCE_TYPE_COLORS,
            data_labels=False,
            label_position='inside',
            y_axis_min=0,
        ),
    },
    {
        'name': f'{PREFIX} Absence Count Trend',
        'chart_type': 'line',
        'dataset': f'{PREFIX} Absence Events by Week',
        'source_filters': {},  # filled in main() with last three school years
        'recent_years': True,
        'drill_columns': _ABSENCE_EVENT_DRILL_COLUMNS,
        'drill_through_filter_map': {
            'x_col': 'school_week',
            'series_col': 'school_year',
        },
        'column_defs': {
            'school_week': 'Instructional Week',
            'absence_count': 'Absences',
            'school_year': 'School Year',
        },
        'config': _base_cfg(
            'line', 'Absence Count Trend Across School Years',
            x_col='school_week',
            y_col='absence_count',
            agg='sum',
            stack_col='school_year',
            series_col='school_year',
            sort_col='__manual__',
            category_order=INSTRUCTIONAL_WEEK_ORDER,
            skip_page_filters=['school_year'],
            truncate_current_year_at_last_data=True,
            color_map=YEAR_LINE_COLORS,
            show_grid=True,
            data_labels=False,
            show_points=True,
            smooth=False,
            y_axis_min=0,
        ),
    },
    {
        'name': f'{PREFIX} Absence Count by Student Group',
        'chart_type': 'stacked_bar',
        'dataset': f'{PREFIX} Absence Events by Week',
        'drill_columns': _ABSENCE_EVENT_DRILL_COLUMNS,
        'drill_through_filter_map': {
            'x_col': 'grade_label',
            'series_col': 'absence_type',
        },
        'column_defs': {
            'grade_label': 'Grade',
            'absence_type': 'Absence Type',
            'absence_count': 'Absences',
        },
        'config': _base_cfg(
            'stacked_bar', 'Absence Count by Grade and Absence Type',
            x_col='grade_label',
            y_col='absence_count',
            agg='sum',
            stack_col='absence_type',
            series_col='absence_type',
            sort_col='__manual__',
            category_order=GRADE_ORDER,
            color_map=ABSENCE_TYPE_COLORS,
            data_labels=False,
            label_position='inside',
            y_axis_min=0,
        ),
    },
    {
        'name': f'{PREFIX} Absences by School Day',
        'chart_type': 'line',
        'dataset': f'{PREFIX} Absences by School Day',
        'drill_columns': _SCHOOL_DAY_DRILL_COLUMNS,
        'drill_through_filter_map': {
            'x_col': 'school_day_number',
            'series_col': 'school_year',
        },
        'column_defs': {
            'school_day_number': 'School Day',
            'absence_count': 'Absences',
            'absence_date': 'Date',
            'school_year': 'School Year',
        },
        'config': _base_cfg(
            'line', 'Absence Count by School Day Across School Years',
            x_col='school_day_number',
            y_col='absence_count',
            agg='sum',
            stack_col='school_year',
            series_col='school_year',
            sort_col='__manual__',
            category_order=SCHOOL_DAY_ORDER,
            skip_page_filters=['school_year'],
            skip_blank_filter=True,
            truncate_current_year_at_last_data=True,
            color_map=YEAR_LINE_COLORS,
            data_labels=False,
            show_points=False,
            smooth=False,
            y_axis_min=0,
        ),
    },
    {
        'name': f'{PREFIX} Tardies by Period and Grade',
        'chart_type': 'stacked_bar',
        'dataset': f'{PREFIX} Tardies by Period',
        'drill_columns': _TARDY_DRILL_COLUMNS,
        'drill_through_filter_map': {
            'x_col': 'tardy_period_label',
            'series_col': 'grade_label',
        },
        'column_defs': {
            'tardy_period_label': 'Period',
            'grade_label': 'Grade',
            'tardy_count': 'Tardies',
        },
        'config': _base_cfg(
            'stacked_bar', 'Tardies by Period and Grade',
            x_col='tardy_period_label',
            y_col='tardy_count',
            agg='sum',
            stack_col='grade_label',
            series_col='grade_label',
            sort_col='__manual__',
            category_order=TARDY_PERIOD_ORDER,
            data_labels=False,
            label_position='inside',
            y_axis_min=0,
        ),
    },
]

PAGE_FILTER_SPECS = [
    {
        'id': 'school_year',
        'label': 'School Year',
        'source_col': 'school_year',
        'source_table': 'current_student',
        'widget': 'select',
        'default_val': '__sy_this__',
        'hidden': False,
    },
    {
        'id': 'school',
        'label': 'School',
        'source_col': 'school',
        'source_table': 'current_student',
        'widget': 'multi',
        'default_val': '',
        'hidden': False,
    },
    {
        'id': 'grade',
        'label': 'Grade',
        'source_col': 'grade_label',
        'source_table': 'current_student',
        'widget': 'multi',
        'default_val': '',
        'hidden': False,
    },
]

ABSENCE_LEVEL_DESCRIPTION = """
<div class="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
  <h2 class="text-sm font-bold text-slate-800">Absence Levels</h2>
  <p class="mt-1 text-xs text-slate-600">
    Absence percent is 100 minus the stored attendance rate. Students are grouped into
    four reporting bands, from no absences through chronic absence:
  </p>
  <ul class="mt-2 grid gap-1.5 text-xs text-slate-700 sm:grid-cols-2">
    <li><span class="inline-block h-2.5 w-2.5 rounded-full" style="background:#4e79a7"></span>
      <strong>No Absence</strong> — 0.0% absence</li>
    <li><span class="inline-block h-2.5 w-2.5 rounded-full" style="background:#59a14f"></span>
      <strong>Moderate Absence</strong> — 0.1% to 4.9%</li>
    <li><span class="inline-block h-2.5 w-2.5 rounded-full" style="background:#edc948"></span>
      <strong>High Absence</strong> — 5.0% to 9.9%</li>
    <li><span class="inline-block h-2.5 w-2.5 rounded-full" style="background:#e15759"></span>
      <strong>Chronic Absence</strong> — 10.0% or above</li>
  </ul>
</div>
"""

PAGE_SPEC = {
    'title': 'Absences',
    'slug': 'attendance',
    'description': (
        'Student attendance summarized as absence rate (100 minus the stored '
        'attendance rate, where 100 means no absences). Students are grouped '
        'into no, moderate, high, and chronic absence bands. Use the school '
        'year and school filters to match CALPADS-style reporting views.'
    ),
    'page_filters': PAGE_FILTER_SPECS,
    'rows': [
        {'sections': [
            {'html': ABSENCE_LEVEL_DESCRIPTION, 'gs_x': 0, 'gs_w': 12, 'gs_h': 4},
        ]},
        {'sections': [
            {'chart': f'{PREFIX} Weekly Attendance Trend', 'gs_x': 0, 'gs_w': 12, 'gs_h': 9},
        ]},
        {'sections': [
            {'chart': f'{PREFIX} Cumulative Absences by Week', 'gs_x': 0, 'gs_w': 12, 'gs_h': 9},
        ]},
        {'sections': [
            {'chart': f'{PREFIX} Attendance Rate by Week', 'gs_x': 0, 'gs_w': 12, 'gs_h': 9},
        ]},
        {'sections': [
            {'chart': f'{PREFIX} Share by Absence Level', 'gs_x': 0, 'gs_w': 12, 'gs_h': 7},
        ]},
        {'sections': [
            {'chart': f'{PREFIX} Share by Grade', 'gs_x': 0, 'gs_w': 12, 'gs_h': 8},
        ]},
        {'sections': [
            {'chart': f'{PREFIX} Absence Types by Week', 'gs_x': 0, 'gs_w': 12, 'gs_h': 8},
        ]},
        {'sections': [
            {'chart': f'{PREFIX} Absence Count Trend', 'gs_x': 0, 'gs_w': 12, 'gs_h': 9},
        ]},
        {'sections': [
            {'chart': f'{PREFIX} Absence Count by Student Group', 'gs_x': 0, 'gs_w': 12, 'gs_h': 8},
        ]},
        {'sections': [
            {'chart': f'{PREFIX} Absences by School Day', 'gs_x': 0, 'gs_w': 12, 'gs_h': 8},
        ]},
    ],
}

TARDY_PAGE_SPEC = {
    'title': 'Tardies',
    'slug': 'tardies',
    'description': (
        'Student tardies parsed from the attendance records, counted by the '
        'recorded period and grade. Use the school year, school, and grade '
        'filters to focus the view.'
    ),
    'page_filters': PAGE_FILTER_SPECS,
    'rows': [
        {'sections': [
            {'chart': f'{PREFIX} Tardies by Period and Grade', 'gs_x': 0, 'gs_w': 12, 'gs_h': 8},
        ]},
    ],
}


def resolve_owner(owner_ref):
    from users.models import User

    if owner_ref:
        user = (
            User.objects.filter(username=owner_ref).first()
            or User.objects.filter(email__iexact=owner_ref).first()
        )
        if not user:
            raise SystemExit(f'No user found for "{owner_ref}".')
        return user
    user = User.objects.filter(is_superuser=True).order_by('id').first()
    if not user:
        user = User.objects.order_by('id').first()
    if not user:
        raise SystemExit('No users exist to own the attendance page.')
    return user


def enable_dataset_tables():
    from landing.models import ProjectConfig

    cfg = ProjectConfig.get()
    enabled = list(cfg.enabled_dataset_tables or [])
    if not enabled:
        print('enabled_dataset_tables is empty; leaving unrestricted.')
        return
    added = []
    for table in (WEEKLY_TABLE, 'student_attendance'):
        if table not in enabled:
            enabled.append(table)
            added.append(table)
    if added:
        cfg.enabled_dataset_tables = enabled
        cfg.save()
        print(f'Enabled dataset table(s): {", ".join(added)}')


def upsert_dataset(spec, owner):
    from dataviz.models import Dataset

    if spec.get('base_table'):
        base = spec['base_table']
        columns = [f'{base}.{c}' for c in spec['columns']]
        mappings = {f'{base}.{c}': c for c in spec['columns']}
    else:
        columns = spec['columns']
        mappings = {c: c for c in columns}
    if spec.get('base_table'):
        defaults = {
            'source_type': Dataset.SOURCE_VISUAL,
            'source_sql': '',
            'base_table': spec['base_table'],
            'distinct': True,
            'columns': columns,
            'column_mappings': mappings,
            'joins': [],
            'filters': spec.get('filters', []),
            'status_filter': spec.get('status_filter', ['Active']),
            'order_by': [],
            'description': spec['description'],
        }
    else:
        defaults = {
            'source_type': Dataset.SOURCE_SQL,
            'source_sql': spec['sql'],
            'base_table': 'current_student',
            'distinct': False,
            'columns': columns,
            'column_mappings': mappings,
            'joins': [],
            'filters': [],
            'status_filter': [],
            'order_by': [],
            'description': spec['description'],
        }
    dataset, _ = Dataset.objects.update_or_create(
        name=spec['name'],
        owner=owner,
        defaults=defaults,
    )
    print(f'  dataset ready: {dataset.name} (#{dataset.pk})')
    return dataset


def upsert_chart(spec, datasets, owner):
    from dataviz.models import SavedChart

    if not spec['name'].startswith(PREFIX):
        raise SystemExit(f'Refusing to write a chart outside the attendance set: {spec["name"]}')
    dataset = datasets[spec['dataset']]
    config = dict(spec['config'])
    drill_dataset_name = spec.get('drill_dataset')
    if drill_dataset_name:
        drill_dataset = datasets.get(drill_dataset_name)
        if drill_dataset:
            config['drill_dataset_id'] = drill_dataset.pk
    chart, _ = SavedChart.objects.update_or_create(
        name=spec['name'],
        owner=owner,
        defaults={
            'chart_type': spec['chart_type'],
            'config': config,
            'source_type': SavedChart.SOURCE_DATASET,
            'source_id': dataset.pk,
            'source_sql': '',
            'source_filters': spec.get('source_filters', {}),
            'column_defs': spec.get('column_defs', {}),
            'school_filter_mode': 'enrolled',
            'drill_through_columns': list(spec.get('drill_columns') or []),
            'drill_through_filter_map': spec.get('drill_through_filter_map')
            or {
                'x_col': 'grade_label' if spec['chart_type'] == 'stacked_bar' else 'absence_category',
                'series_col': 'absence_category',
            },
            'description': spec['config'].get('chart_title', ''),
        },
    )
    print(f'  chart ready:   {chart.name} (#{chart.pk})')
    return chart


def upsert_page(spec, charts, owner):
    from django.db import transaction
    from dataviz.models import (
        DataVizPage, DataVizPageRow, DataVizPageSection,
    )
    from dataviz.utils.page_publish import publish_page

    page, _ = DataVizPage.objects.update_or_create(
        slug=spec['slug'],
        defaults={
            'title': spec['title'],
            'description': spec['description'],
            'folder': 'Attendance',
            'container_width': DataVizPage.CONTAINER_WIDE,
            'show_header': True,
            'owner': owner,
            'page_filters': spec.get('page_filters', []),
            'status': DataVizPage.STATUS_ACTIVE,
        },
    )
    with transaction.atomic():
        page.rows.all().delete()
        page.tabs.all().delete()
        for r_idx, row_spec in enumerate(spec['rows']):
            row = DataVizPageRow.objects.create(
                page=page,
                label=row_spec.get('label', ''),
                position=r_idx,
                tab=None,
            )
            for s_idx, sec_spec in enumerate(row_spec['sections']):
                common = {
                    'page': page,
                    'row': row,
                    'show_title': False,
                    'gs_x': sec_spec.get('gs_x', 0),
                    'gs_y': 0,
                    'gs_w': sec_spec.get('gs_w', 6),
                    'gs_h': sec_spec.get('gs_h', 6),
                    'position': s_idx,
                }
                if sec_spec.get('html'):
                    DataVizPageSection.objects.create(
                        element_type=DataVizPageSection.TYPE_HTML,
                        html_content=sec_spec['html'],
                        **common,
                    )
                else:
                    DataVizPageSection.objects.create(
                        element_type=DataVizPageSection.TYPE_CHART,
                        chart=charts[sec_spec['chart']],
                        **common,
                    )
    publish_page(page, owner)
    print(f'  page published: {page.title} -> /dataviz/pages/{page.slug}/')
    return page


def attach_to_menu(page, tardy_page=None):
    from users.models_pages import Page

    students, _ = Page.objects.update_or_create(
        slug='students',
        defaults={
            'name': 'Students',
            'status': 'active',
            'is_menu_category': True,
            'show_in_menu': True,
            'menu_order': 58,
            'url_path': '',
            'required_roles': [],
            'is_public': False,
        },
    )
    attendance_category, _ = Page.objects.update_or_create(
        slug='attendance',
        defaults={
            'name': 'Attendance',
            'app_reference': 'attendance',
            'description': 'Student absences and tardies',
            'status': 'active',
            'url_path': '',
            'is_menu_category': True,
            'show_in_menu': True,
            'menu_order': 0,
            'parent_page': students,
            'required_roles': [],
            'is_public': False,
        },
    )

    def _place(site_page_id, order):
        if not site_page_id:
            return
        site = Page.objects.get(pk=site_page_id)
        site.parent_page = attendance_category
        site.menu_order = order
        site.show_in_menu = True
        site.save(update_fields=['parent_page', 'menu_order', 'show_in_menu'])

    _place(page.linked_site_page_id, 0)
    if tardy_page:
        _place(tardy_page.linked_site_page_id, 1)

    print('  menu: Absences and Tardies placed under "Students > Attendance".')


def main():
    parser = argparse.ArgumentParser(description='Create the Attendance DataViz page.')
    parser.add_argument('--owner', default='', help='Username or email of the owner.')
    args = parser.parse_args()

    project_dir = bootstrap_django()
    print(f'Django project: {project_dir}')
    owner = resolve_owner(args.owner)
    print(f'Using owner: {owner}')

    enable_dataset_tables()

    recent_years = _recent_school_years(3)
    chart_specs = []
    for spec in CHART_SPECS:
        item = dict(spec)
        if item.pop('recent_years', False) and recent_years:
            item['source_filters'] = {
                **(item.get('source_filters') or {}),
                'school_year': recent_years,
            }
        shade_key = item.pop('recent_years_colors', None)
        if shade_key and recent_years:
            shades = (
                YEAR_ABSENCE_SHADES
                if shade_key == 'absence'
                else YEAR_ATTENDANCE_SHADES
            )
            color_map = {
                year: shades[idx % len(shades)]
                for idx, year in enumerate(recent_years)
            }
            item['config'] = {**item['config'], 'color_map': color_map}
        chart_specs.append(item)

    datasets = {spec['name']: upsert_dataset(spec, owner) for spec in DATASET_SPECS}
    charts = {spec['name']: upsert_chart(spec, datasets, owner) for spec in chart_specs}
    page = upsert_page(PAGE_SPEC, charts, owner)
    tardy_page = upsert_page(TARDY_PAGE_SPEC, charts, owner)
    attach_to_menu(page, tardy_page)
    print('Attendance pages ready.')


if __name__ == '__main__':
    main()
