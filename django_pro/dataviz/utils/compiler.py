import hashlib
import json
import logging
import re
from collections import Counter
from django.db import connection
from django.core.cache import cache
from dataexploration.utils import get_user_roles

from dataviz.utils.status_filter import _UNSET

from clickhouse_utils.timing import timed_fn

logger = logging.getLogger(__name__)


def generate_column_aliases(columns: list, existing_mappings: dict | None = None) -> dict:
    """
    Compute a clean display alias for every column in a dataset's column list.
    Returns dict: {"table.column" -> "clean_alias"}.

    Rules (in priority order):
      1. Entries already in *existing_mappings* are kept unchanged.
      2. Standard column  "current_student.grade"         → "grade"
      3. JSONB key suffix "current_student.add_data->'x'" → "x"
      4. Collision (same natural alias from different columns): both get a
         table-prefixed alias, e.g. "current_student_grade" / "student_enroll_grade".
    """
    existing = dict(existing_mappings or {})
    # Columns whose aliases are already user-defined
    user_cols = set(existing)

    # Pass 1 – natural alias for each unmapped column
    natural: dict[str, str] = {}
    for col_str in columns:
        if col_str in user_cols:
            continue
        if '.' not in col_str:
            natural[col_str] = col_str
            continue
        tbl, col = col_str.split('.', 1)
        if '->' in col:
            key = col.split('->', 1)[1].strip("'\"")
            natural[col_str] = key or col.replace('->', '_').strip("'\"")
        else:
            natural[col_str] = col

    # Pass 2 – resolve collisions with table-prefixed aliases
    counts = Counter(natural.values())
    result = dict(existing)
    for col_str, alias in natural.items():
        if counts[alias] > 1:
            tbl = col_str.split('.', 1)[0] if '.' in col_str else col_str
            result[col_str] = f"{tbl}_{alias}"
        else:
            result[col_str] = alias

    _disambiguate_duplicate_column_aliases(result)
    return result


def _disambiguate_duplicate_column_aliases(mappings: dict[str, str]) -> None:
    """In-place: give table-prefixed aliases when multiple sources share one alias."""
    by_alias: dict[str, list[str]] = {}
    for col_str, alias in mappings.items():
        if not alias:
            continue
        by_alias.setdefault(alias, []).append(col_str)

    for alias, cols in by_alias.items():
        if len(cols) <= 1:
            continue

        def _priority(col: str) -> tuple:
            is_json = '->' in col
            tbl = col.split('.', 1)[0] if '.' in col else ''
            # Prefer tests.* / plain columns over other_info JSON duplicates.
            if tbl == 'tests' and not is_json:
                return (0, col)
            if not is_json:
                return (1, col)
            return (2, col)

        cols_sorted = sorted(cols, key=_priority)
        keeper = cols_sorted[0]
        for col_str in cols_sorted[1:]:
            tbl = col_str.split('.', 1)[0] if '.' in col_str else col_str
            mappings[col_str] = f"{tbl}_{alias}"


generate_dataset_column_aliases = generate_column_aliases


def _alias_value_is_blank(val) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return val.strip() == ''
    return False


def _row_with_column_aliases(row: dict, column_mappings: dict) -> dict:
    """Apply *column_mappings* to one row, coalescing duplicate aliases.

    When multiple source columns map to the same alias (e.g. ``tests.test_window``
    and ``results.other_info->'test_window'`` both → ``test_window``), keep the
    first non-blank value so NULL JSON extractions do not wipe real columns.
    """
    out: dict = {}
    for src_key, val in row.items():
        alias = column_mappings.get(src_key, src_key)
        if alias in out:
            existing = out[alias]
            if _alias_value_is_blank(existing) and not _alias_value_is_blank(val):
                out[alias] = val
            elif not _alias_value_is_blank(val):
                out[alias] = val
        else:
            out[alias] = val
    return out


def apply_column_aliases(rows: list, column_mappings: dict | None) -> list:
    """
    Rename row-dict keys from "table.column" format to their clean aliases
    using *column_mappings*.  Keys absent from the mapping are kept as-is.
    """
    if not rows or not column_mappings:
        return rows
    return [_row_with_column_aliases(row, column_mappings) for row in rows]


def build_dataset_col_index(dataset) -> dict:
    """
    Build a reverse index from the dataset's column list + column_mappings:
        bare_name / JSONB_key / exploration_alias  →  "table.column" (full form)

    Used to resolve bare filter keys (from page filters, chart config) back to
    the table-qualified form expected by compile_dataset_to_sql's interactive_filters.
    """
    index: dict[str, str] = {}
    for ds_col in (dataset.columns or []):
        if '.' not in ds_col:
            continue
        _tbl, _col = ds_col.split('.', 1)
        if '->' in _col:
            key = _col.split('->', 1)[1].strip("'\"")
            if key:
                if key not in index:
                    index[key] = ds_col
                if key.lower() not in index:
                    index[key.lower()] = ds_col
        else:
            if _col not in index:
                index[_col] = ds_col
            if _col.lower() not in index:
                index[_col.lower()] = ds_col
    # Inverse of column_mappings: exploration_alias → dataset full col
    col_mappings = getattr(dataset, 'column_mappings', None) or {}
    if not col_mappings:
        col_mappings = generate_column_aliases(dataset.columns or [], {})
    for ds_col, alias in col_mappings.items():
        if alias:
            if alias not in index:
                index[alias] = ds_col
            if alias.lower() not in index:
                index[alias.lower()] = ds_col
            norm = alias.replace(' ', '_').lower()
            if norm not in index:
                index[norm] = ds_col
    return index


def _resolve_year_token(val):
    """Resolve __sy_*__ year-alias tokens to concrete year strings (e.g. '2025-2026')."""
    try:
        from dataexploration.school_year_utils import resolve_school_year
    except ImportError:
        return val
    if isinstance(val, str) and val.startswith('__sy_'):
        return resolve_school_year(val)
    if isinstance(val, list):
        return [resolve_school_year(v) if isinstance(v, str) and v.startswith('__sy_') else v for v in val]
    return val


def _allowed(tbl: str) -> set:
    return set(get_columns_for_table(tbl)) | set(COLUMN_WHITELIST.get(tbl, set()))


_DYNAMIC_ASSESSMENT_COL_RE = re.compile(r'^(test|mark)_(?:\d{4}|__sy_)')


def _is_dynamic_assessment_filter_key(fkey: str) -> bool:
    """True for exploration keys like test_2024_2025_iready_reading_PL, not tests.test_name."""
    return bool(_DYNAMIC_ASSESSMENT_COL_RE.match((fkey or '').replace('-', '_')))


def _resolve_prefixed_table_filter_key(fkey: str, col_index: dict, priority: list[str]) -> str | None:
    """Resolve dataset-builder collision keys like current_student_school_year."""
    for tbl in priority:
        prefix = f'{tbl}_'
        if not fkey.startswith(prefix):
            continue
        bare = fkey[len(prefix):]
        resolved = col_index.get(bare)
        if resolved and resolved.split('.', 1)[0] == tbl:
            return resolved
        if bare in _allowed(tbl):
            return f'{tbl}.{bare}'
    return None


def resolve_dataset_filters(filters: dict, dataset, active_tables: set) -> dict:
    """
    Resolve a mixed filter dict (keys may be bare exploration names, JSONB key
    suffixes, or already-qualified "table.column" strings) into a dict suitable
    for compile_dataset_to_sql's *interactive_filters* parameter.

    Bare keys are resolved via the dataset's column index first (deterministic,
    handles JSONB), then via COLUMN_WHITELIST scanning with base_table priority.
    Already-qualified keys are validated and passed through unchanged.
    Dynamic test_*/mark_* keys are skipped (post-fetch Python filtering).
    Year-alias tokens (e.g. __sy_this__) are resolved to concrete year values.
    """
    col_index = build_dataset_col_index(dataset)

    priority = [dataset.base_table] + [t for t in active_tables if t != dataset.base_table]
    allowed_tables = get_allowed_dataset_tables()

    out: dict = {}
    for fk, fval in filters.items():
        if not fval:
            continue
        if _is_dynamic_assessment_filter_key(fk):
            continue
        fval = _resolve_year_token(fval)
        if not fval:
            continue
        if '.' in fk:
            tbl, col = fk.split('.', 1)
            base = col.split('->', 1)[0]
            if tbl in allowed_tables and (col in _allowed(tbl) or base in _allowed(tbl)):
                out[fk] = fval
        else:
            resolved = col_index.get(fk)
            if not resolved:
                resolved = _resolve_prefixed_table_filter_key(fk, col_index, priority)
            if not resolved:
                for tbl in priority:
                    if fk in _allowed(tbl):
                        resolved = f"{tbl}.{fk}"
                        break
            if not resolved:
                # Resolve to current_student or student_enroll if they exist in schema and allowed,
                # so we can dynamically join them during SQL compilation.
                for tbl in ('current_student', 'student_enroll'):
                    if tbl in allowed_tables and fk in _allowed(tbl):
                        resolved = f"{tbl}.{fk}"
                        break
            if resolved:
                out[resolved] = fval
            else:
                base_allowed = _allowed(dataset.base_table)
                if fk in base_allowed:
                    out[f"{dataset.base_table}.{fk}"] = fval
    return out

TABLE_WHITELIST = {
    'current_student': 'current_student',
    'student_enroll': 'student_enroll',
    'school': 'school',
    'tests': 'tests',
    'results': 'results',
    'results_with_tests': 'results_with_tests',
    'schedule_list': 'schedule_list',
    'student_marks_list': 'student_marks_list',
    'student_attendance': 'student_attendance',
    'student_incidents': 'student_incidents',
    'users_user': 'users_user',
    'relative_year': 'relative_year',
    'analytics_student_profile': 'analytics_student_profile',
    'analytics_student_results': 'analytics_student_results',
    'analytics_student_marks': 'analytics_student_marks',
    'analytics_student_attendance': 'analytics_student_attendance',
    'analytics_student_incidents': 'analytics_student_incidents',
    'analytics_student_attendance_weekly': 'analytics_student_attendance_weekly',
    'analytics_student_enrollment_events': 'analytics_student_enrollment_events',
    'analytics_student_enrollment_weekly': 'analytics_student_enrollment_weekly',
    'analytics_ap_results': 'analytics_ap_results',
    'analytics_ap_awards': 'analytics_ap_awards',
    'analytics_sat_results': 'analytics_sat_results',
    'analytics_psat_results': 'analytics_psat_results',
    'analytics_survey_responses': 'analytics_survey_responses',
    'analytics_dbuilder_ap_results': 'analytics_dbuilder_ap_results',
    'analytics_dbuilder_panorama_survey': 'analytics_dbuilder_panorama_survey',
    'analytics_ccgi_application_status': 'analytics_ccgi_application_status',
    # Official assessment aggregates (full reload from officialData pipeline).
    'official_data_db': 'official_data_db',
}


def get_db_tables():
    """
    Query database for all public tables, excluding Django/system tables.
    """
    from django.db import connection
    exclude_prefixes = (
        'django_', 'auth_', 'socialaccount_', 'account_', 
        'landing_', 'dataviz_', 'dataexploration_', 'dataLoader_',
        'placementcards_', 'nextyearlist_', 'sessions_', 'contenttypes_'
    )
    tables = {}
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema='public' ORDER BY table_name"
            )
            for row in cursor.fetchall():
                t = row[0]
                if any(t.startswith(prefix) for prefix in exclude_prefixes):
                    if t != 'users_user':
                        continue
                tables[t] = t
    except Exception:
        return TABLE_WHITELIST
    return tables


def get_dataset_table_registry() -> dict[str, str]:
    """
    All tables that may appear in the dataset builder and Project Settings
    allowlist. Includes PostgreSQL public tables plus ClickHouse-only analytics
    mirrors (they are not listed in information_schema).
    """
    from clickhouse_utils.schema import ANALYTICS_TABLE_NAMES

    registry = dict(get_db_tables())
    for name in ANALYTICS_TABLE_NAMES:
        registry[name] = name
    registry['results_with_tests'] = 'results_with_tests'
    for name in TABLE_WHITELIST:
        registry[name] = name
    return registry


def dataset_table_choices() -> list[tuple[str, str]]:
    """Sorted (key, label) pairs for settings UI checkboxes."""
    choices = []
    for t in sorted(get_dataset_table_registry().keys()):
        label = t.replace('_', ' ').title()
        if label == 'Users User':
            label = 'Users/User'
        choices.append((t, label))
    return choices


def get_columns_for_table(table_name: str) -> set:
    """
    Return columns for table_name. First gets base columns (from static whitelist
    or DB dynamically), then discovers any JSON/JSONB fields to append their keys.
    """
    allowed_tables = get_allowed_dataset_tables()
    if table_name not in allowed_tables:
        return set()

    # Get base columns
    if table_name in COLUMN_WHITELIST:
        base_cols = set(COLUMN_WHITELIST[table_name])
    else:
        from django.db import connection
        base_cols = set()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name = %s",
                    [table_name]
                )
                raw_cols = [row[0] for row in cursor.fetchall()]
                sensitive = {'password', 'secret', 'token', 'session', 'hash', 'crypt', 'salt'}
                for c in raw_cols:
                    if not any(s in c.lower() for s in sensitive):
                        base_cols.add(c)
        except Exception:
            pass

    # For each base column, check if it's JSON/JSONB and find keys
    final_cols = set(base_cols)
    from django.db import connection
    try:
        with connection.cursor() as cursor:
            # Query column types for the table
            cursor.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name = %s",
                [table_name]
            )
            col_types = {row[0]: row[1] for row in cursor.fetchall()}
            
            for c in base_cols:
                dtype = col_types.get(c)
                if dtype in ('json', 'jsonb'):
                    # Fetch keys
                    key_query = f'SELECT DISTINCT key FROM (SELECT jsonb_object_keys(CAST("{c}" AS jsonb)) AS key FROM "{table_name}" WHERE "{c}" IS NOT NULL LIMIT 100000) sub'
                    cursor.execute(key_query)
                    keys = [row[0] for row in cursor.fetchall() if row[0]]
                    for k in keys:
                        final_cols.add(f"{c}->'{k}'")
                    if table_name == 'current_student' and c == 'add_data' and 'school_year' in base_cols:
                        cursor.execute(
                            'SELECT DISTINCT jsonb_object_keys('
                            "CASE WHEN jsonb_typeof(add_data) = 'object' THEN add_data "
                            "WHEN jsonb_typeof(add_data) = 'string' "
                            "AND left(BTRIM(add_data #>> '{}'), 1) = '{' "
                            "THEN (add_data #>> '{}')::jsonb ELSE NULL END"
                            ') AS key FROM current_student '
                            'WHERE add_data IS NOT NULL AND school_year = ('
                            'SELECT MAX(school_year) FROM current_student'
                            ')'
                        )
                        for row in cursor.fetchall():
                            if row[0]:
                                final_cols.add(f"add_data->'{row[0]}'")
    except Exception:
        logger.warning(f"Failed to extract JSON columns for table {table_name}", exc_info=True)

    if table_name == 'current_student':
        from dataexploration.view_modules.column_management import known_add_data_json_paths
        final_cols.update(known_add_data_json_paths())

    return final_cols


def is_allowed_dataset_column(table_name: str, column_name: str) -> bool:
    """True when table is allowed and column exists (static or DB-discovered)."""
    if table_name not in get_allowed_dataset_tables():
        return False
    base_col = (column_name or '').split('->', 1)[0]
    return base_col in get_columns_for_table(table_name)


def _persisted_dataset_base_tables(db_tables: dict) -> set[str]:
    """Base tables referenced by saved datasets (may be outside the builder allowlist)."""
    try:
        from dataviz.models import Dataset
        return {
            t for t in Dataset.objects.values_list('base_table', flat=True).distinct()
            if t and t in db_tables
        }
    except Exception:
        logger.warning('Could not load persisted dataset base tables', exc_info=True)
        return set()


def get_allowed_dataset_tables(*, for_dataset_builder: bool = False):
    """
    Return database tables allowed for dataset construction / compilation.

    ``ProjectConfig.enabled_dataset_tables`` restricts the Dataset Builder UI.
    Saved datasets may still use other base tables (e.g. CCGI analytics) at
    runtime unless ``for_dataset_builder=True``.
    """
    from landing.utils import get_project_config

    db_tables = get_dataset_table_registry()
    try:
        cfg = get_project_config()
        enabled = getattr(cfg, 'enabled_dataset_tables', None)
        if enabled is not None:
            allowed = {t: db_tables[t] for t in enabled if t in db_tables}
            if not for_dataset_builder:
                for t in _persisted_dataset_base_tables(db_tables):
                    allowed[t] = db_tables[t]
            return allowed
    except Exception:
        pass
    return db_tables

COLUMN_WHITELIST = {
    'relative_year': {
        'school_year', 'relative_alias', 'relative_label', 'offset_years', 'is_current'
    },
    'current_student': {
        'stu_annual_key', 'ssid', 'student_id', 'student_name', 'grade', 'school',
        'school_state_id', 'gender', 'race', 'ell', 'sed', 'foster', 'homeless',
        'sped', 'gate', 'in_504', 'dli', 'atendace_rate', 'suspension_indicator',
        'ltel', 'status', 'school_year', 'add_data'
    },
    'student_enroll': {
        'stu_enrollment_key', 'stu_annual_key', 'student_id', 'ssid', 'last_name',
        'middle_name', 'first_name', 'birth_date', 'gender', 'race', 'status',
        'enter_date', 'leave_date', 'us_enter_date', 'state_enter_date', 'ell_status',
        'fep_date', 'instructional_setting', 'grade', 'special_program_code',
        'school_name', 'state_school_code', 'migrant', 'homeless', 'foster', 'school_year'
    },
    'school': {
        'dw_schoolkey', 'state_id', 'sis_key', 'assessment_school_code', 'short_name',
        'school_name', 'school_group'
    },
    'tests': {
        'test_group_key', 'test_name', 'subject', 'school_year', 'test_window'
    },
    'results': {
        'test_id', 'test_group_key', 'ssid', 'local_student_id', 'school_year',
        'school_code', 'pl', 'ss', 'other_info'
    },
    'schedule_list': {
        'schedule_id', 'stu_annual_key', 'ssid', 'school_year', 'student_id',
        'school_name', 'state_school_id', 'course_state_equivalence_code', 'course_code',
        'course_key', 'course_subject', 'course_name', 'period', 'staff_name',
        'staff_email', 'staff_employee_id', 'schedule_status'
    },
    'student_marks_list': {
        'marks_id', 'stu_annual_key', 'ssid', 'school_year', 'student_id',
        'school_name', 'state_school_id', 'subject', 'course_name', 'staff_name',
        'staff_employee_id', 'mark_period', 'mark'
    },
    'results_with_tests': {
        'test_id', 'ssid', 'local_student_id', 'school_year', 'school_code',
        'pl', 'ss', 'other_info', 'test_group_key', 'test_name', 'subject',
        'test_window'
    },
    'analytics_student_profile': {
        'stu_annual_key', 'ssid', 'student_id', 'student_name', 'grade', 'school',
        'school_state_id', 'school_short_name', 'gender', 'race', 'ell', 'sed',
        'foster', 'homeless', 'sped', 'gate', 'in_504', 'dli', 'atendace_rate',
        'suspension_indicator', 'ltel', 'status', 'school_year', 'add_data',
        'first_name', 'middle_name', 'last_name', 'birth_date', 'enter_date',
        'leave_date', 'us_enter_date', 'state_enter_date', 'ell_status',
        'fep_date', 'instructional_setting', 'special_program_code', 'migrant',
        'attendance_percent', 'absent_fte', 'tardy_count', 'days_enrolled'
    },
    'analytics_student_results': {
        'test_id', 'ssid', 'local_student_id', 'school_year', 'school_code',
        'pl', 'ss', 'other_info', 'test_group_key', 'test_name', 'subject',
        'test_window', 'stu_annual_key', 'student_name', 'grade', 'school',
        'school_state_id', 'status', 'gender', 'race', 'ell', 'sed', 'sped'
    },
    'analytics_student_marks': {
        'marks_id', 'stu_annual_key', 'ssid', 'school_year', 'student_id',
        'school_name', 'state_school_id', 'school_type', 'subject', 'course_name',
        'staff_name', 'staff_email', 'staff_employee_id', 'mark_period', 'mark',
        'created_at', 'updated_at', 'student_name', 'grade', 'status', 'gender',
        'school'
    },
    'analytics_ap_results': {
        'ssid', 'admin_year', 'exam_name', 'exam_grade', 'exam_id',
    },
    'analytics_ap_awards': {
        'ssid', 'award_year', 'award_description',
    },
    'analytics_sat_results': {
        'ssid', 'school_year', 'test_date', 'school_name',
        'total_score', 'ebrw_score', 'math_score',
        'percentile_state_total', 'percentile_state_rw', 'percentile_state_math',
        'percentile_country_total', 'percentile_country_rw', 'percentile_country_math',
        'percentile_natrep_total', 'percentile_natrep_rw', 'percentile_natrep_math',
        'percentile_natuser_total', 'percentile_natuser_rw', 'percentile_natuser_math',
    },
    'analytics_psat_results': {
        'ssid', 'school_year', 'psat_type', 'test_date', 'school_name',
        'test_grade', 'total_score', 'ebrw_score', 'math_score',
    },
    'analytics_survey_responses': {
        'student_id', 'ssid', 'survey_type', 'school_year', 'testing_window',
        'grade_range', 'question_order', 'value',
    },
    'analytics_dbuilder_ap_results': {
        'ssid', 'school_year', 'exam_name', 'exam_grade',
    },
    'analytics_dbuilder_panorama_survey': {
        'ssid', 'school', 'category', 'question', 'response', 'response_value',
        'school_year', 'survey_window',
    },
    'analytics_ccgi_favorite_career': {
        'ssid', 'stu_annual_key', 'student_name', 'grade', 'school',
        'school_state_id', 'status', 'school_year', 'career',
    },
    'analytics_ccgi_career_cluster': {
        'ssid', 'stu_annual_key', 'student_name', 'grade', 'school',
        'school_state_id', 'status', 'school_year', 'cluster', 'cluster_count',
    },
    'analytics_ccgi_college_financial': {
        'ssid', 'stu_annual_key', 'student_name', 'grade', 'school',
        'school_state_id', 'status', 'school_year',
        'csu_gpa', 'csu_eligibility', 'csu_completed_apps', 'csu_in_progress_apps',
        'uc_gpa', 'uc_eligibility', 'uc_completed_apps', 'uc_in_progress_apps',
        'ccc_completed_apps', 'ccc_completed_app',
        'ccc_most_recent_completed_date', 'financial_aid_status',
        'csu_eligibility_detail', 'uc_eligibility_detail',
        'csu_requires_review', 'uc_requires_review', 'review_scope',
        'ccc_apply_id',
    },
    'analytics_ccgi_college_application': {
        'ssid', 'stu_annual_key', 'student_name', 'grade', 'school',
        'school_state_id', 'status', 'school_year',
        'system', 'application_status', 'college_name',
        'most_recent_completed_date',
        'csu_eligibility', 'uc_eligibility', 'application_id',
        'csu_gpa', 'uc_gpa',
    },
    'analytics_ccgi_application_status': {
        'ssid', 'stu_annual_key', 'student_name', 'grade', 'school',
        'school_state_id', 'status', 'school_year',
        'system', 'application_status', 'eligibility',
        'csu_gpa', 'uc_gpa',
    },
    'analytics_student_incidents': {
        'ssid', 'stu_annual_key', 'student_id', 'student_name', 'grade', 'school',
        'school_state_id', 'status', 'school_year',
        'severity', 'incident_id', 'incident_date', 'violation', 'ed_code',
        'review_status', 'description', 'suspension_days', 'is_suspended',
        'school_week', 'week_start_date', 'week_end_date', 'week_label',
        'incident_school', 'incident_location',
        'is_expulsion_recommended', 'is_expelled',
    },
    'analytics_student_attendance_weekly': {
        'ssid', 'stu_annual_key', 'student_name', 'grade', 'grade_label', 'school',
        'school_state_id', 'status', 'school_year',
        'school_week', 'week_start_date', 'week_end_date', 'week_label',
        'attendance_rate_week',
    },
    'analytics_student_enrollment_events': {
        'event_type', 'event_date', 'school_year', 'school_week',
        'week_start_date', 'week_end_date', 'week_label', 'ssid',
        'stu_annual_key', 'student_name', 'grade', 'grade_label', 'school',
        'school_state_id', 'school_group', 'status', 'ell', 'ltel', 'sed',
        'sped', 'foster', 'homeless', 'migrant', 'gate', 'in_504', 'dli',
        'fep_date',
    },
    'analytics_student_enrollment_weekly': {
        'ssid', 'stu_annual_key', 'student_name', 'grade', 'grade_label',
        'school', 'school_state_id', 'school_group', 'status', 'school_year',
        'school_week', 'week_start_date', 'week_end_date', 'week_label', 'ell',
        'ltel', 'sed', 'sped', 'foster', 'homeless', 'migrant', 'gate',
        'in_504', 'dli',
    },
    'users_user': {
        'id', 'username', 'email', 'name', 'first_name', 'last_name', 'is_active',
        'is_superuser', 'is_staff'
    }
}


def _append_student_access_filter(where_parts, params, user, active_tables):
    """Inject row-level student access constraints into a compiled query.

    Non-caseload users keep the existing behaviour (teacher/limited roles are
    constrained through ``current_student`` / ``student_enroll``). When the
    counselor caseload context is active, the filter is extended to datasets
    whose base table is not current_student (e.g. ``results`` or analytics
    tables) by matching SSID / local student ID / annual key columns.
    """
    if not hasattr(user, 'get_accessible_student_keys'):
        return

    keys = user.get_accessible_student_keys()
    if keys is None:
        return

    if not keys:
        where_parts.append('1=0')
        return

    keys = list(keys)
    is_caseload = bool(getattr(user, 'active_caseload', False))

    # Preserve the previous priority for normal role contexts.
    if 'current_student' in active_tables and 'stu_annual_key' in COLUMN_WHITELIST.get('current_student', set()):
        where_parts.append('"current_student"."stu_annual_key" = ANY(%s)')
        params.append(keys)
        return
    if 'student_enroll' in active_tables and 'stu_annual_key' in COLUMN_WHITELIST.get('student_enroll', set()):
        where_parts.append('"student_enroll"."stu_annual_key" = ANY(%s)')
        params.append(keys)
        return
    if not is_caseload:
        return

    identifiers = None
    if hasattr(user, 'get_counselor_caseload_identifiers'):
        identifiers = user.get_counselor_caseload_identifiers()
    caseload_ssids, caseload_student_ids = identifiers or ([], [])

    ordered_tables = []
    for preferred in (
        'current_student', 'student_enroll', 'analytics_student_profile',
        'analytics_student_results', 'results',
    ):
        if preferred in active_tables:
            ordered_tables.append(preferred)
    ordered_tables.extend(sorted(t for t in active_tables if t not in ordered_tables))

    # First try annual keys on any table that exposes them.
    for table in ordered_tables:
        cols = COLUMN_WHITELIST.get(table, set())
        if 'stu_annual_key' in cols:
            where_parts.append(f'"{table}"."stu_annual_key" = ANY(%s)')
            params.append(keys)
            return

    # Then fall back to shared student identifiers for caseload users.
    for table in ordered_tables:
        cols = COLUMN_WHITELIST.get(table, set())
        if 'ssid' in cols and caseload_ssids:
            where_parts.append(f'"{table}"."ssid" = ANY(%s)')
            params.append(caseload_ssids)
            return
        if 'student_id' in cols and caseload_student_ids:
            where_parts.append(f'"{table}"."student_id" = ANY(%s)')
            params.append(caseload_student_ids)
            return
        if 'local_student_id' in cols and caseload_student_ids:
            where_parts.append(f'"{table}"."local_student_id" = ANY(%s)')
            params.append(caseload_student_ids)
            return
        if any(c in cols for c in ('ssid', 'student_id', 'local_student_id')):
            # The table exposes student identifiers, but the caseload has no
            # usable values for that identifier type.
            where_parts.append('1=0')
            return


class SQLCompilationError(Exception):
    pass


def _prepare_dataset_join_context(dataset, interactive_filters=None):
    """Expand DataLoader links and build active table set for compilation."""
    base_table = dataset.base_table
    allowed_tables = get_allowed_dataset_tables()
    if base_table not in allowed_tables:
        raise SQLCompilationError(f"Base table '{base_table}' is not whitelisted.")

    from dataviz.utils.dataloader_links import check_link_allowed, expand_dataloader_joins

    raw_joins = list(dataset.joins or [])
    for j in raw_joins:
        if j.get('kind') == 'dataloader':
            link_err = check_link_allowed(j.get('link_type') or '', allowed_tables)
            if link_err:
                raise SQLCompilationError(link_err)

    try:
        joins_list, dataloader_raw_joins, virtual_columns, dataloader_params = expand_dataloader_joins(
            raw_joins, base_table,
        )
    except ValueError as exc:
        raise SQLCompilationError(str(exc)) from exc

    active_tables = {base_table}
    active_tables.update(virtual_columns.keys())
    for j in joins_list:
        join_table = j.get('table')
        if not join_table:
            continue
        if join_table not in allowed_tables:
            raise SQLCompilationError(f"Joined table '{join_table}' is not whitelisted.")
        active_tables.add(join_table)

    joins_list, active_tables = _inject_student_filter_joins(
        joins_list, active_tables, interactive_filters,
    )
    return (
        allowed_tables,
        joins_list,
        dataloader_raw_joins,
        virtual_columns,
        dataloader_params,
        active_tables,
    )


def validate_column_identifier(col_str, active_tables, virtual_columns=None):
    """
    Validates a column identifier of the format 'table_name.column_name'
    or 'table_name.column_name->key_name'.
    Ensures table is active in the query and column is whitelisted.
    Returns (table_name, column_name).
    """
    parts = col_str.split('.')
    if len(parts) != 2:
        raise SQLCompilationError(f"Invalid column format: '{col_str}'. Expected 'table.column'")
    
    table_name, col_name = parts
    
    if table_name not in active_tables:
        raise SQLCompilationError(f"Table '{table_name}' is not in active query tables list.")
    
    allowed_columns = set(get_columns_for_table(table_name))
    if virtual_columns and table_name in virtual_columns:
        allowed_columns |= set(virtual_columns[table_name])
    if not allowed_columns:
        raise SQLCompilationError(f"Table '{table_name}' has no allowed columns or is not whitelisted.")
    
    # Extract base column if JSON
    base_col = col_name.split('->', 1)[0]
    
    if base_col not in allowed_columns:
        raise SQLCompilationError(f"Column '{base_col}' is not in whitelist for table '{table_name}'.")
        
    return table_name, col_name


def _safe_validate_column_identifier(col_str, active_tables, virtual_columns=None):
    """Call validate_column_identifier, tolerating mocks/legacy callers that only accept 2 args when virtual_columns is None."""
    if virtual_columns:
        return validate_column_identifier(col_str, active_tables, virtual_columns=virtual_columns)
    try:
        return validate_column_identifier(col_str, active_tables)
    except TypeError:
        return validate_column_identifier(col_str, active_tables, virtual_columns=virtual_columns)


def format_column_expr(tbl, col):
    """
    Given a table name and a column name, returns the SQL expression.
    If the column name contains a JSON path like 'other_info->\'lexile\'',
    formats it as '"table"."other_info"->>\'lexile\''.
    JSON-list arrays (add_data->'l_race') are rendered as comma-joined text.
    """
    if '->' in col:
        base_col, key = col.split('->', 1)
        key_clean = key.strip("'\"")
        if base_col == 'add_data':
            from dataexploration.view_modules.column_management import (
                json_list_key_for_column,
                json_list_display_expr,
                JSON_SCALAR_COLUMNS,
                json_scalar_expr,
            )
            json_key = json_list_key_for_column(f"add_data->'{key_clean}'")
            if json_key:
                return json_list_display_expr(json_key, f'"{tbl}"')
            virt = next((c for c, k in JSON_SCALAR_COLUMNS.items() if k == key_clean), None)
            if virt:
                return json_scalar_expr(virt, f'"{tbl}"')
        return f'"{tbl}"."{base_col}"->>\'{key_clean}\''
    return f'"{tbl}"."{col}"'


def _append_dataset_json_list_filter(where_parts, params, tbl, json_key, val, operator='in'):
    """Any-of overlap filter for current_student.add_data JSON-list keys."""
    from dataexploration.view_modules.column_management import append_json_list_filter
    alias = f'"{tbl}"'
    if operator == 'exact':
        values = [val] if val not in (None, '') else []
    elif isinstance(val, list):
        values = val
    else:
        values = [val] if val not in (None, '') else []
    append_json_list_filter(where_parts, params, values, json_key, table_alias=alias)


def find_stu_annual_key_column(active_tables, columns_list=None) -> str | None:
    """Return ``table.stu_annual_key`` from selected columns or active tables."""
    if columns_list:
        for col_str in columns_list:
            if not isinstance(col_str, str):
                continue
            if col_str.endswith('.stu_annual_key') or col_str.split('.')[-1] == 'stu_annual_key':
                return col_str if '.' in col_str else None
    preferred = (
        'current_student', 'student_enroll', 'schedule_list',
        'student_marks_list', 'results',
    )
    for tbl in preferred:
        if tbl in active_tables and 'stu_annual_key' in _allowed(tbl):
            return f'{tbl}.stu_annual_key'
    for tbl in sorted(active_tables):
        if 'stu_annual_key' in _allowed(tbl):
            return f'{tbl}.stu_annual_key'
    return None


def dedupe_rows_by_stu_annual_key(rows: list) -> list:
    """Keep the first row for each non-blank ``stu_annual_key`` value."""
    if not rows:
        return rows
    key_col = None
    for k in rows[0].keys():
        if k == 'stu_annual_key' or str(k).split('.')[-1] == 'stu_annual_key':
            key_col = k
            break
    if not key_col:
        return rows
    seen = set()
    out = []
    for row in rows:
        val = row.get(key_col)
        if val is None or not str(val).strip():
            out.append(row)
            continue
        key = str(val).strip()
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def dedupe_rows_by_ssid(rows: list) -> list:
    """Keep the first row for each non-blank ``ssid`` value."""
    if not rows:
        return rows
    key_col = None
    for k in rows[0].keys():
        if k == 'ssid' or str(k).split('.')[-1] == 'ssid':
            key_col = k
            break
    if not key_col:
        return rows
    seen = set()
    out = []
    for row in rows:
        val = row.get(key_col)
        if val is None or not str(val).strip():
            out.append(row)
            continue
        key = str(val).strip()
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def _is_results_json_column(col_str: str) -> bool:
    """True for ``results.other_info`` / ``results.other_info->'key'`` selections.

    The ``results`` table stores per-test additional info (DFP, writing domain
    scores, etc.) in ``other_info``. That info is frequently loaded as a
    *separate* ``results`` row from the one carrying ``ss``/``pl``, so the same
    student/test can appear twice — once with the JSON key populated and once
    without. ``SELECT DISTINCT`` cannot collapse those rows because the
    extracted ``other_info->'key'`` value differs (blank vs populated).
    """
    if not col_str.startswith('results.'):
        return False
    return '->' in col_str or col_str == 'results.other_info'


def _inject_student_filter_joins(joins_list, active_tables, interactive_filters):
    """LEFT JOIN current_student / student_enroll when a filter needs those tables."""
    if not interactive_filters:
        return joins_list, active_tables
    joins_list = list(joins_list or [])
    active_tables = set(active_tables)
    for target_tbl in ('current_student', 'student_enroll'):
        has_filter = any(str(fkey).startswith(f'{target_tbl}.') for fkey in interactive_filters)
        if not has_filter or target_tbl in active_tables:
            continue
        join_target = None
        join_col = None
        for col in ('stu_annual_key', 'student_id', 'ssid'):
            for t in active_tables:
                if col in _allowed(t) and col in _allowed(target_tbl):
                    join_target, join_col = t, col
                    break
            if join_target:
                break
        if not join_target:
            continue
        extra = []
        if 'school_year' in _allowed(join_target) and 'school_year' in _allowed(target_tbl):
            extra.append({
                'on_left': f'{target_tbl}.school_year',
                'on_right': f'{join_target}.school_year',
            })
        joins_list.append({
            'table': target_tbl,
            'join_type': 'left',
            'conditions': [{
                'on_left': f'{target_tbl}.{join_col}',
                'on_right': f'{join_target}.{join_col}',
            }] + extra,
        })
        active_tables.add(target_tbl)
    return joins_list, active_tables


@timed_fn('compile_dataset_to_sql')
def compile_dataset_to_sql(
    dataset,
    user=None,
    limit=None,
    offset=None,
    interactive_filters=None,
    status_filter=_UNSET,
    order_by=None,
    one_row_per_stu_annual_key=False,
    projected_columns=None,
):
    """
    Compiles a Dataset definition object into parameterized SQL.
    Returns (sql_query_string, parameters_list).

    When ``one_row_per_stu_annual_key`` is True, emit
    ``SELECT DISTINCT ON (stu_annual_key)`` so join fan-out collapses to one
    enrollment-year record (mirrors chart / drill counts).
    When ``projected_columns`` is provided, narrows the SELECT projection to
    the requested subset of ``dataset.columns`` (preserving dataset column order).
    """
    # Cache compiled SQL keyed on dataset content + user context + interactive filters
    user_part = ""
    if user:
        user_role = getattr(getattr(user, 'active_role', None), 'name', 'None')
        school_id = getattr(getattr(user, 'active_school', None), 'state_id', 'All')
        user_part = f":u{user.pk}:r{user_role}:s{school_id}"
        if getattr(user, 'active_caseload', False) and hasattr(user, 'get_accessible_student_keys'):
            keys = user.get_accessible_student_keys() or []
            caseload_hash = hashlib.md5(
                json.dumps(list(keys), sort_keys=True).encode()
            ).hexdigest()[:12]
            user_part += f":c{caseload_hash}"
    effective_select_cols = list(dataset.columns or [])
    if projected_columns:
        wanted = set(projected_columns)
        narrowed = [c for c in effective_select_cols if c in wanted]
        if narrowed:
            effective_select_cols = narrowed
    hash_payload = {
        'base_table': dataset.base_table,
        'distinct': dataset.distinct,
        'joins': dataset.joins or [],
        'filters': dataset.filters or [],
        'columns': effective_select_cols,
        'limit': limit,
        'offset': offset,
        'updated': str(getattr(dataset, 'updated_at', '')),
        'interactive_filters': interactive_filters or {},
        'status_filter': '__unset__' if status_filter is _UNSET else status_filter,
        'order_by': order_by or getattr(dataset, 'order_by', None) or [],
        'one_row_per_stu_annual_key': bool(one_row_per_stu_annual_key),
    }
    ds_hash = hashlib.md5(
        json.dumps(hash_payload, sort_keys=True, default=str).encode()
    ).hexdigest()
    cache_key = f"dv:compiled_sql:{ds_hash}{user_part}"
    try:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
    except Exception:
        logger.warning("Cache unavailable for compiled SQL", exc_info=True)

    base_table = dataset.base_table
    (
        allowed_tables,
        joins_list,
        dataloader_raw_joins,
        virtual_columns,
        dataloader_params,
        active_tables,
    ) = _prepare_dataset_join_context(dataset, interactive_filters)

    columns_list = list(effective_select_cols)
    if not columns_list:
        raise SQLCompilationError("Dataset has no select columns specified.")

    sak_col = None
    sak_expr = None
    if one_row_per_stu_annual_key:
        sak_col = find_stu_annual_key_column(active_tables, columns_list)
        if sak_col and sak_col not in columns_list:
            columns_list.append(sak_col)
        if sak_col:
            sak_tbl, sak_name = _safe_validate_column_identifier(
                sak_col, active_tables, virtual_columns=virtual_columns,
            )
            sak_expr = format_column_expr(sak_tbl, sak_name)

    # Duplicate `results` rows (one `other_info` carries the DFP/additional-info
    # JSON, one doesn't) survive `SELECT DISTINCT` because the extracted
    # `results.other_info->'key'` value differs between them — the same student
    # then shows up twice, once with data and once blank. When a results JSON
    # column is selected, collapse each set of rows that are identical in every
    # other selected column to one, keeping the non-blank JSON value via MAX.
    results_json_cols = [c for c in columns_list if _is_results_json_column(c)]
    dedupe_results = bool(results_json_cols) and not sak_expr

    select_clauses = []
    group_by_exprs = []
    for col_str in columns_list:
        tbl, col = _safe_validate_column_identifier(
            col_str, active_tables, virtual_columns=virtual_columns,
        )
        expr = format_column_expr(tbl, col)
        alias = f'"{tbl}.{col}"'
        if dedupe_results and col_str in results_json_cols:
            agg_expr = f"MAX(NULLIF({expr}, ''))" if '->' in col_str else f"MAX({expr})"
            select_clauses.append(f'{agg_expr} AS {alias}')
        else:
            select_clauses.append(f'{expr} AS {alias}')
            group_by_exprs.append(expr)

    select_sql = ", ".join(select_clauses)
    _vc = virtual_columns

    # Construct base query. DISTINCT ON (stu_annual_key) wins over row-level DISTINCT
    # when the chart asks for one enrollment-year record; results-JSON dedupe uses
    # GROUP BY (which also collapses the duplicates) and overrides row-level DISTINCT.
    if sak_expr:
        select_keyword = f"SELECT DISTINCT ON ({sak_expr})"
    elif dedupe_results:
        select_keyword = "SELECT"
    elif getattr(dataset, 'distinct', True):
        select_keyword = "SELECT DISTINCT"
    else:
        select_keyword = "SELECT"
    sql = f'{select_keyword} {select_sql} FROM "{base_table}"'
    
    # Construct joins
    join_clauses = []
    for j in joins_list:
        join_table = j.get('table')
        on_left = j.get('on_left')
        on_right = j.get('on_right')
        join_type = j.get('join_type', 'left').lower()
        
        join_keyword_map = {
            'left': 'LEFT JOIN',
            'inner': 'INNER JOIN',
            'right': 'RIGHT JOIN'
        }
        join_keyword = join_keyword_map.get(join_type, 'LEFT JOIN')
        
        conditions = j.get('conditions', [])
        if not conditions:
            # Fallback to single root join mapping
            conditions = [{'on_left': on_left, 'on_right': on_right}]
            
        on_clauses = []
        for cond in conditions:
            cond_left = cond.get('on_left')
            cond_right = cond.get('on_right')
            if not cond_left or not cond_right:
                raise SQLCompilationError(f"Missing columns in join condition for table '{join_table}'.")
            l_tbl, l_col = _safe_validate_column_identifier(
                cond_left, active_tables, virtual_columns=_vc,
            )
            r_tbl, r_col = _safe_validate_column_identifier(
                cond_right, active_tables, virtual_columns=_vc,
            )
            on_clauses.append(f'{format_column_expr(l_tbl, l_col)} = {format_column_expr(r_tbl, r_col)}')

        extra_on = j.get('_extra_on')
        if extra_on:
            on_clauses.append(extra_on)

        join_clauses.append(f'{join_keyword} "{join_table}" ON ' + " AND ".join(on_clauses))

    if join_clauses:
        sql += " " + " ".join(join_clauses)
    if dataloader_raw_joins:
        sql += " " + " ".join(dataloader_raw_joins)

    # Construct filters
    where_parts = []
    params = list(dataloader_params)
    
    filters_list = dataset.filters or []
    for f in filters_list:
        col_str = f.get('column')
        operator = f.get('operator', 'exact').lower()
        val = f.get('value')
        
        tbl, col = _safe_validate_column_identifier(
            col_str, active_tables, virtual_columns=_vc,
        )

        from dataexploration.view_modules.column_management import json_list_key_for_column
        json_key = json_list_key_for_column(col_str) or json_list_key_for_column(col)
        if json_key:
            _append_dataset_json_list_filter(where_parts, params, tbl, json_key, val, operator)
            continue

        expr = format_column_expr(tbl, col)
        
        if operator == 'exact':
            where_parts.append(f'{expr} = %s')
            params.append(val)
        elif operator == 'icontains':
            where_parts.append(f'{expr} ILIKE %s')
            params.append(f'%{val}%')
        elif operator == 'gt':
            where_parts.append(f'{expr} > %s')
            params.append(val)
        elif operator == 'lt':
            where_parts.append(f'{expr} < %s')
            params.append(val)
        elif operator == 'in':
            if isinstance(val, list):
                if val:
                    where_parts.append(f'{expr} = ANY(%s)')
                    params.append(val)
                else:
                    where_parts.append("1=0")  # Empty list matches nothing
            else:
                # Fallback to single value
                where_parts.append(f'{expr} = %s')
                params.append(val)
                
    # School Security Filter Injection
    if user:
        is_unrestricted = False
        if user.is_superuser:
            is_unrestricted = True
        else:
            user_roles = get_user_roles(user)
            unrestricted_names = {'Project Admin', 'District Admin', 'District View'}
            if any(name in unrestricted_names or 'District' in name for name in user_roles):
                is_unrestricted = True
                
        # Inject context filter on current_student if present
        if 'current_student' in active_tables and not is_unrestricted:
            if hasattr(user, 'active_school') and user.active_school:
                where_parts.append('"current_student"."school_state_id" = %s')
                params.append(user.active_school.state_id)
            else:
                user_schools = getattr(user, 'schools', [])
                if isinstance(user_schools, list) and user_schools:
                    where_parts.append('"current_student"."school_state_id" = ANY(%s)')
                    params.append(user_schools)
                else:
                    where_parts.append("1=0")
                    
        # Inject context filter on student_enroll if present and current_student not present
        elif 'student_enroll' in active_tables and not is_unrestricted:
            if hasattr(user, 'active_school') and user.active_school:
                where_parts.append('"student_enroll"."state_school_code" = %s')
                params.append(user.active_school.state_id)
            else:
                user_schools = getattr(user, 'schools', [])
                if isinstance(user_schools, list) and user_schools:
                    where_parts.append('"student_enroll"."state_school_code" = ANY(%s)')
                    params.append(user_schools)
                else:
                    where_parts.append("1=0")
                    
        # Inject grade level restrictions for School Gr View role
        active_role_name = getattr(getattr(user, 'active_role', None), 'name', None)
        if active_role_name == 'School Gr View':
            delegated_grades = getattr(user, 'grade_levels', None)
            if isinstance(delegated_grades, list) and delegated_grades:
                if 'current_student' in active_tables:
                    where_parts.append('"current_student"."grade" = ANY(%s)')
                    params.append(delegated_grades)
                elif 'student_enroll' in active_tables:
                    where_parts.append('"student_enroll"."grade" = ANY(%s)')
                    params.append(delegated_grades)

        # Inject teacher / limited-role / counselor-caseload restrictions.
        _append_student_access_filter(where_parts, params, user, active_tables)

    # Status filter — callers pass this explicitly. Dataset compilation must not
    # implicitly restrict rows to Active when no status was selected.
    from dataviz.utils.status_filter import append_quoted_status_where, normalize_status_value
    if status_filter is not _UNSET:
        resolved_status = status_filter
    elif interactive_filters:
        scratch = dict(interactive_filters)
        resolved_status = normalize_status_value(scratch, pop=True)
        interactive_filters = scratch
    else:
        resolved_status = None
    if 'current_student' in active_tables:
        append_quoted_status_where(where_parts, params, resolved_status, table='current_student')

    # Construct interactive filters
    if interactive_filters:
        allowed_tables = get_allowed_dataset_tables()
        for fkey, fval in interactive_filters.items():
            if not fval:
                continue
            parts = fkey.split('.', 1)
            if len(parts) != 2:
                continue
            ftbl, fname = parts
            if ftbl not in active_tables:
                continue
            
            base_col = fname.split('->', 1)[0]
            allowed_cols = set(get_columns_for_table(ftbl))
            if _vc and ftbl in _vc:
                allowed_cols |= set(_vc[ftbl])
            if ftbl not in allowed_tables or base_col not in allowed_cols:
                continue

            from dataexploration.view_modules.column_management import json_list_key_for_column
            json_key = json_list_key_for_column(fname) or json_list_key_for_column(fkey)
            if json_key:
                _append_dataset_json_list_filter(where_parts, params, ftbl, json_key, fval, 'in')
                continue
            
            # Add filter condition
            expr = format_column_expr(ftbl, fname)
            if isinstance(fval, dict):
                gte = fval.get('gte')
                lte = fval.get('lte')
                exclude = fval.get('exclude')
                if exclude:
                    conds = []
                    if gte:
                        conds.append(f'{expr} < %s')
                        params.append(gte)
                    if lte:
                        conds.append(f'{expr} > %s')
                        params.append(lte)
                    if conds:
                        where_parts.append(f"({' OR '.join(conds)} OR {expr} IS NULL)")
                else:
                    if gte:
                        where_parts.append(f'{expr} >= %s')
                        params.append(gte)
                    if lte:
                        where_parts.append(f'{expr} <= %s')
                        params.append(lte)
            elif isinstance(fval, list):
                vals = [v for v in fval if v]
                if not vals:
                    continue
                has_blank = '(Blank)' in vals
                others = [v for v in vals if v != '(Blank)']
                parts_list = []
                if others:
                    parts_list.append(f'{expr} = ANY(%s)')
                    params.append(others)
                if has_blank:
                    parts_list.append(f'({expr} IS NULL OR {expr} = \'\')')
                if len(parts_list) > 1:
                    where_parts.append(f"({' OR '.join(parts_list)})")
                elif parts_list:
                    where_parts.append(parts_list[0])
            else:
                if fval == '(Blank)':
                    where_parts.append(f'({expr} IS NULL OR {expr} = \'\')')
                else:
                    where_parts.append(f'{expr} = %s')
                    params.append(fval)

    if where_parts:
        sql += " WHERE " + " AND ".join(where_parts)

    # Results-JSON dedupe: GROUP BY on every non-JSON selected column collapses
    # the duplicate `results` rows into one per unique combination of those
    # columns (the MAX'd JSON column carries the populated value).
    if dedupe_results and group_by_exprs:
        sql += " GROUP BY " + ", ".join(group_by_exprs)

    # ORDER BY clause — accepts a list of {"column": "table.col", "direction": "asc"|"desc"}
    # DISTINCT ON requires its expressions to be the leftmost ORDER BY keys.
    order_list = order_by or getattr(dataset, 'order_by', None) or []
    order_parts = []
    if sak_expr:
        order_parts.append(f'{sak_expr} ASC')
        # one_row_per_stu_annual_key: DISTINCT ON (stu_annual_key) picks ONE row
        # per student — among duplicate `results` rows (one carries the JSON
        # value e.g. dfp, one doesn't) it must prefer the populated row, or the
        # chart/drill show a blank DFP for that student.
        for col_str in results_json_cols:
            _tbl, _col = _safe_validate_column_identifier(
                col_str, active_tables, virtual_columns=_vc,
            )
            _expr = format_column_expr(_tbl, _col)
            if '->' in col_str:
                order_parts.append(f'(NULLIF({_expr}, \'\') IS NOT NULL) DESC')
            else:
                order_parts.append(f'({_expr} IS NOT NULL) DESC')
    if order_list:
        for ob in order_list:
            col_str = ob.get('column')
            direction = (ob.get('direction') or 'asc').lower()
            if direction not in ('asc', 'desc'):
                direction = 'asc'
            if not col_str:
                continue
            tbl, col = _safe_validate_column_identifier(
                col_str, active_tables, virtual_columns=_vc,
            )
            expr = format_column_expr(tbl, col)
            if dedupe_results and _is_results_json_column(col_str):
                expr = f"MAX(NULLIF({expr}, ''))" if '->' in col_str else f"MAX({expr})"
            if sak_expr and expr == sak_expr:
                continue
            order_parts.append(f'{expr} {direction.upper()}')
    if order_parts:
        sql += " ORDER BY " + ", ".join(order_parts)
    
    if limit is not None:
        sql += f" LIMIT {limit}"
        if offset is not None and offset > 0:
            sql += f" OFFSET {int(offset)}"
    
    result = (sql, params)
    try:
        cache.set(cache_key, result, 300)
    except Exception:
        logger.warning("Cache unavailable for compiled SQL write", exc_info=True)
    return result


def _sql_date_bucket(expr, bucket):
    """ClickHouse labels matching ``_bucket_date_column`` (day/week/month/quarter/year)."""
    d = f"toDateOrNull(left(toString({expr}), 10))"
    bucket = (bucket or 'day').lower()
    if bucket == 'year':
        return f"toString(toYear({d}))"
    if bucket == 'month':
        return f"formatDateTime({d}, '%Y-%m')"
    if bucket == 'quarter':
        return f"concat(toString(toYear({d})), '-Q', toString(toQuarter({d})))"
    if bucket == 'week':
        return f"formatDateTime({d}, '%G-W%V')"
    return f"formatDateTime({d}, '%Y-%m-%d')"


# Must stay identical to the blank set ``build_option`` drops before aggregating
# (see dataviz/utils/chart_builder/build.py). When a pushed-down aggregation
# filters blanks, SQL and the Python chart builder have to discard exactly the
# same values or the chart categories diverge.
_CHART_BLANK_VALUES = (
    '', '-', '\u2014', '\u2013', 'N/A', 'n/a', 'None', 'null', 'NULL',
    'nan', 'NAN', 'NaN',
)


def _chart_blank_filter_expr(expr):
    """ClickHouse predicate mirroring ``build_option``'s blank/nulls drop.

    Matches a null value or a blank sentinel, case-insensitively for the
    alphabetic sentinels so ``NULL``/``null`` and ``NAN``/``nan`` both match.
    """
    blanks = ', '.join("'" + b.replace("'", "''") + "'" for b in _CHART_BLANK_VALUES)
    text = f"lower(trimBoth(toString({expr})))"
    return f"({expr} IS NOT NULL AND {text} NOT IN ({blanks}))"


def _chart_agg_sql(agg_func, aggregation, col_expr):
    """ClickHouse aggregate expression for one chart measure."""
    if agg_func == 'COUNT' and not col_expr:
        return 'COUNT(*)'
    if aggregation in ('count', 'count_occurrence', 'count_non_null'):
        return f'COUNT({col_expr})'
    if aggregation == 'count_unique':
        return f'uniqExact({col_expr})'
    return f"{agg_func}(toFloat64OrNull(nullIf(toString({col_expr}), '')))"


def compile_aggregated_dataset_to_sql(
    dataset, group_by_cols, y_col, aggregation, series_col=None, user=None,
    limit=None, interactive_filters=None, one_row_per_stu_annual_key=False,
    date_bucket=None, status_filter=_UNSET, extra_group_cols=None,
    filter_blank_group_cols=False, distinct_over_cols=None, measure_specs=None,
):
    """
    Compiles a Dataset definition into aggregated SQL with GROUP BY.

    ``group_by_cols`` — list of ``table.column`` strings for the GROUP BY clause.
    ``y_col``          — ``table.column`` string for the value column to aggregate,
                         or ``None`` for row counts.
    ``aggregation``    — one of ``count, sum, avg, min, max, median,
                         count_unique, count_occurrence``.
    ``series_col``     — optional ``table.column`` for series grouping (added to GROUP BY).
    ``extra_group_cols`` — additional ``table.column`` dimensions appended to the
                         GROUP BY after ``group_by_cols``/``series_col``. Used by
                         chart pushdown for grouped bars (group column) and
                         composite category axes (multi-column x). One output
                         column is emitted per dimension, aliased to the
                         ``table_column`` key the chart config expects.
    ``filter_blank_group_cols`` — drop rows whose group values are null or a blank
                         sentinel. Must be true whenever the caller feeds the
                         result to ``build_option``, which performs the same drop
                         before aggregating.
    ``distinct_over_cols`` — when set, aggregate over ``SELECT DISTINCT`` of these
                         ``table.column`` values instead of the raw table rows.
                         The raw-row chart path compiles with ``SELECT DISTINCT``
                         (``Dataset.distinct`` defaults to True), so a pushed-down
                         aggregation that skips this counts join fan-out rows the
                         chart never saw. Mutually exclusive with ``date_bucket``:
                         bucketing a dimension rewrites its expression, so the
                         caller must fall back to the raw path instead.

    Returns ``(sql_query_string, parameters_list)``.
    """
    SQL_FUNCS = {
        'count': 'COUNT', 'sum': 'SUM', 'avg': 'AVG',
        'min': 'MIN', 'max': 'MAX', 'median': 'median',
        'count_unique': 'uniqExact', 'count_occurrence': 'COUNT',
        'count_non_null': 'COUNT',
    }
    agg_func = SQL_FUNCS.get(aggregation)
    if not agg_func:
        raise SQLCompilationError(f"Unsupported aggregation: {aggregation}")
    if distinct_over_cols and date_bucket:
        raise SQLCompilationError(
            'date_bucket cannot be combined with a DISTINCT aggregation input'
        )

    base_table = dataset.base_table
    (
        allowed_tables,
        joins_list,
        dataloader_raw_joins,
        virtual_columns,
        dataloader_params,
        active_tables,
    ) = _prepare_dataset_join_context(dataset, interactive_filters)
    _vc = virtual_columns

    all_group_cols = list(group_by_cols)
    if series_col and series_col not in all_group_cols:
        all_group_cols.append(series_col)
    for extra_col in (extra_group_cols or []):
        if extra_col and extra_col not in all_group_cols:
            all_group_cols.append(extra_col)
    x_col_str = group_by_cols[0] if group_by_cols else None

    # Columns the raw-row path would have fetched before deduplicating. Only
    # used to rebuild that projection when aggregating over DISTINCT.
    distinct_exprs = []
    if distinct_over_cols:
        for col_str in distinct_over_cols:
            if col_str in all_group_cols:
                continue
            tbl, col = _safe_validate_column_identifier(
                col_str, active_tables, virtual_columns=_vc,
            )
            distinct_exprs.append((format_column_expr(tbl, col), col_str.replace('.', '_')))

    group_items = []
    for col_str in all_group_cols:
        tbl, col = _safe_validate_column_identifier(
            col_str, active_tables, virtual_columns=_vc,
        )
        expr = format_column_expr(tbl, col)
        if date_bucket and col_str == x_col_str:
            expr = _sql_date_bucket(expr, date_bucket)
        alias = col_str.replace('.', '_')
        group_items.append((expr, alias))

    # ``build_option`` drops blank/null group values before aggregating, so the
    # pushdown has to drop the same rows or the chart gains blank categories.
    blank_parts = []
    if filter_blank_group_cols:
        for expr, _alias in group_items:
            blank_parts.append(_chart_blank_filter_expr(expr))

    y_expr = None
    if not (aggregation == 'count' and not y_col):
        if not y_col:
            raise SQLCompilationError(f"Aggregation '{aggregation}' requires a value column")
        y_tbl, y_col_name = _safe_validate_column_identifier(
            y_col, active_tables, virtual_columns=_vc,
        )
        y_expr = format_column_expr(y_tbl, y_col_name)

    # Named measures: each gets its own aggregate over the same grouped rows.
    # ``filter_sql`` is a raw predicate applied only inside that aggregate, so a
    # threshold column (e.g. attendance < 85) never narrows the other columns.
    resolved_measures = []
    for spec in (measure_specs or []):
        m_name = spec.get('name')
        if not m_name:
            continue
        m_agg = str(spec.get('aggregation') or 'count').lower()
        m_func = SQL_FUNCS.get(m_agg)
        if not m_func:
            raise SQLCompilationError(f"Unsupported aggregation: {m_agg}")
        m_col = spec.get('y_col')
        m_expr = None
        m_alias = ''
        if m_col:
            m_tbl, m_col_name = _safe_validate_column_identifier(
                m_col, active_tables, virtual_columns=_vc,
            )
            m_expr = format_column_expr(m_tbl, m_col_name)
            m_alias = m_col.replace('.', '_')
        elif m_agg != 'count':
            raise SQLCompilationError(f"Aggregation '{m_agg}' requires a value column")
        resolved_measures.append(
            (m_name, m_agg, m_func, m_expr, spec.get('filter_sql') or '', m_alias)
        )

    def _measure_sql(m_func, m_agg, m_expr, m_filter):
        """One chart measure, optionally restricted by a threshold predicate."""
        if m_agg in ('count', 'count_occurrence', 'count_non_null'):
            # A filtered count only counts rows the predicate accepts.
            if m_filter:
                return f'countIf({m_filter})' if not m_expr else f'countIf({m_filter})'
            return _chart_agg_sql('COUNT', m_agg, m_expr)
        if m_agg == 'count_unique':
            expr = f'uniqExact({m_expr})'
            return f'uniqExactIf({m_expr}, {m_filter})' if m_filter else expr
        numeric = f"toFloat64OrNull(nullIf(toString({m_expr}), ''))"
        if m_filter:
            return f'{m_func}If({m_filter})({numeric})'
        return f'{m_func}({numeric})'

    from_sql = f'FROM "{base_table}"'

    # Joins (same as compile_dataset_to_sql)
    join_clauses = []
    for j in joins_list:
        join_table = j.get('table')
        join_type = j.get('join_type', 'left').lower()
        join_keyword_map = {'left': 'LEFT JOIN', 'inner': 'INNER JOIN', 'right': 'RIGHT JOIN'}
        join_keyword = join_keyword_map.get(join_type, 'LEFT JOIN')
        conditions = j.get('conditions', [])
        if not conditions:
            conditions = [{'on_left': j.get('on_left'), 'on_right': j.get('on_right')}]
        on_clauses = []
        for cond in conditions:
            cond_left = cond.get('on_left')
            cond_right = cond.get('on_right')
            l_tbl, l_col = _safe_validate_column_identifier(
                cond_left, active_tables, virtual_columns=_vc,
            )
            r_tbl, r_col = _safe_validate_column_identifier(
                cond_right, active_tables, virtual_columns=_vc,
            )
            on_clauses.append(f'{format_column_expr(l_tbl, l_col)} = {format_column_expr(r_tbl, r_col)}')
        extra_on = j.get('_extra_on')
        if extra_on:
            on_clauses.append(extra_on)
        join_clauses.append(f'{join_keyword} "{join_table}" ON ' + " AND ".join(on_clauses))
    if join_clauses:
        from_sql += " " + " ".join(join_clauses)
    if dataloader_raw_joins:
        from_sql += " " + " ".join(dataloader_raw_joins)

    # Filters (same as compile_dataset_to_sql)
    where_parts = []
    params = list(dataloader_params)
    filters_list = dataset.filters or []
    for f in filters_list:
        col_str = f.get('column')
        operator = f.get('operator', 'exact').lower()
        val = f.get('value')
        tbl, col = _safe_validate_column_identifier(
            col_str, active_tables, virtual_columns=_vc,
        )
        from dataexploration.view_modules.column_management import json_list_key_for_column
        json_key = json_list_key_for_column(col_str) or json_list_key_for_column(col)
        if json_key:
            _append_dataset_json_list_filter(where_parts, params, tbl, json_key, val, operator)
            continue
        expr = format_column_expr(tbl, col)
        if operator == 'exact':
            where_parts.append(f'{expr} = %s')
            params.append(val)
        elif operator == 'icontains':
            where_parts.append(f'{expr} ILIKE %s')
            params.append(f'%{val}%')
        elif operator == 'gt':
            where_parts.append(f'{expr} > %s')
            params.append(val)
        elif operator == 'lt':
            where_parts.append(f'{expr} < %s')
            params.append(val)
        elif operator == 'in':
            if isinstance(val, list):
                if val:
                    where_parts.append(f'{expr} = ANY(%s)')
                    params.append(val)
                else:
                    where_parts.append("1=0")
            else:
                where_parts.append(f'{expr} = %s')
                params.append(val)

    # Status filter — callers pass this explicitly or through interactive filters.
    from dataviz.utils.status_filter import append_quoted_status_where, normalize_status_value
    if status_filter is not _UNSET:
        resolved_status = status_filter
    elif interactive_filters:
        scratch = dict(interactive_filters)
        resolved_status = normalize_status_value(scratch, pop=True)
        interactive_filters = scratch
    else:
        resolved_status = None
    if 'current_student' in active_tables:
        append_quoted_status_where(where_parts, params, resolved_status, table='current_student')

    # Interactive filters are supplied separately by chart/page requests and
    # must be applied before aggregation. The caller resolves these keys to
    # whitelisted table.column names before calling this compiler.
    for col_str, val in (interactive_filters or {}).items():
        tbl, col = validate_column_identifier(col_str, active_tables)
        expr = format_column_expr(tbl, col)
        if isinstance(val, (list, tuple, set)):
            values = list(val)
            if values:
                where_parts.append(f'{expr} = ANY(%s)')
                params.append(values)
            else:
                where_parts.append('1=0')
        else:
            where_parts.append(f'{expr} = %s')
            params.append(val)

    # School security filter injection (same as compile_dataset_to_sql)
    if user:
        is_unrestricted = False
        if user.is_superuser:
            is_unrestricted = True
        else:
            user_roles = get_user_roles(user)
            unrestricted_names = {'Project Admin', 'District Admin', 'District View'}
            if any(name in unrestricted_names or 'District' in name for name in user_roles):
                is_unrestricted = True
        if 'current_student' in active_tables and not is_unrestricted:
            if hasattr(user, 'active_school') and user.active_school:
                where_parts.append('"current_student"."school_state_id" = %s')
                params.append(user.active_school.state_id)
            else:
                user_schools = getattr(user, 'schools', [])
                if isinstance(user_schools, list) and user_schools:
                    where_parts.append('"current_student"."school_state_id" = ANY(%s)')
                    params.append(user_schools)
                else:
                    where_parts.append("1=0")
        elif 'student_enroll' in active_tables and not is_unrestricted:
            if hasattr(user, 'active_school') and user.active_school:
                where_parts.append('"student_enroll"."state_school_code" = %s')
                params.append(user.active_school.state_id)
            else:
                user_schools = getattr(user, 'schools', [])
                if isinstance(user_schools, list) and user_schools:
                    where_parts.append('"student_enroll"."state_school_code" = ANY(%s)')
                    params.append(user_schools)
                else:
                    where_parts.append("1=0")
        active_role_name = getattr(getattr(user, 'active_role', None), 'name', None)
        if active_role_name == 'School Gr View':
            delegated_grades = getattr(user, 'grade_levels', None)
            if isinstance(delegated_grades, list) and delegated_grades:
                if 'current_student' in active_tables:
                    where_parts.append('"current_student"."grade" = ANY(%s)')
                    params.append(delegated_grades)
                elif 'student_enroll' in active_tables:
                    where_parts.append('"student_enroll"."grade" = ANY(%s)')
                    params.append(delegated_grades)

        # Inject teacher / limited-role / counselor-caseload restrictions.
        _append_student_access_filter(where_parts, params, user, active_tables)

    from_where = from_sql

    aliases = [alias for _expr, alias in group_items]

    if distinct_over_cols:
        # Aggregate over exactly the projection the raw-row chart path fetches
        # (``SELECT DISTINCT`` over every dataset column, with the chart's own
        # dimensions and measure aliased), so join fan-out rows cannot inflate
        # the measure.
        #
        # Every predicate runs inside the subquery: the join filters address the
        # source tables (``current_student.status``, joined-table columns), which
        # are only in scope there, and ``build_option`` drops blank group values
        # itself, so filtering them before aggregating changes nothing. A
        # predicate selects the same rows before or after deduplication.
        inner_cols = [f'{expr} AS "{alias}"' for expr, alias in distinct_exprs]
        for col_str in all_group_cols:
            alias = col_str.replace('.', '_')
            tbl, col = validate_column_identifier(col_str, active_tables)
            expr = format_column_expr(tbl, col)
            if date_bucket and col_str == x_col_str:
                expr = _sql_date_bucket(expr, date_bucket)
            inner_cols.append(f'{expr} AS "{alias}"')
        if y_expr is not None and y_col:
            y_alias = y_col.replace('.', '_')
            inner_cols.append(f'{y_expr} AS "{y_alias}"')
            y_expr = f'"{y_alias}"'
        # Named measures each read their own projected column.
        for m_name, m_agg, _m_func, _m_expr, _m_filter, m_alias in resolved_measures:
            if m_alias:
                inner_cols.append(f'"{m_alias}" AS "{m_alias}"')

        inner_sql = f'SELECT DISTINCT {", ".join(inner_cols)} {from_sql}'
        # ``blank_parts`` is only populated when the caller asked for blank
        # filtering; a measure that is itself a group column must not be
        # filtered, and the caller signals that by passing False.
        inner_predicates = blank_parts + where_parts
        if inner_predicates:
            inner_sql += " WHERE " + " AND ".join(inner_predicates)
        from_where = f'FROM ({inner_sql}) AS "_dv_rows"'

        # The outer query can only see the projected aliases, so the GROUP BY
        # and SELECT clauses have to reference those instead of the table
        # expressions that produced them.
        group_items = [(f'"{alias}"', alias) for _expr, alias in group_items]
        aliases = [alias for _expr, alias in group_items]
    else:
        # No deduplication step: every predicate applies to the base tables.
        all_predicates = where_parts + blank_parts
        if all_predicates:
            from_where += " WHERE " + " AND ".join(all_predicates)

    if one_row_per_stu_annual_key:
        sak_col = find_stu_annual_key_column(active_tables, dataset.columns or [])
        if not sak_col:
            raise SQLCompilationError(
                'one_row_per_stu_annual_key requires a stu_annual_key column'
            )
        sak_tbl, sak_name = validate_column_identifier(sak_col, active_tables)
        sak_expr = format_column_expr(sak_tbl, sak_name)
        inner_cols = [f'{sak_expr} AS _sak']
        for expr, alias in group_items:
            inner_cols.append(f'any({expr}) AS "{alias}"')
        if resolved_measures:
            for m_name, _m_agg, _m_func, m_expr, _m_filter, _m_alias in resolved_measures:
                inner_cols.append(
                    f'groupArray({m_expr}) AS _m_{m_name}' if m_expr
                    else f'count() AS _m_{m_name}'
                )
        elif y_expr is not None:
            inner_cols.append(f'any({y_expr}) AS _y')
        inner = (
            f"SELECT {', '.join(inner_cols)} {from_where} GROUP BY {sak_expr}"
        )
        outer_groups = ", ".join(f'"{a}"' for a in aliases)
        if resolved_measures:
            out_cols = []
            for m_name, m_agg, m_func, m_expr, m_filter, _m_alias in resolved_measures:
                ref = f'_m_{m_name}'
                if m_agg in ('count', 'count_occurrence', 'count_non_null'):
                    agg_sql = f'countIf({m_filter})({ref})' if m_filter else f'length({ref})'
                elif m_agg == 'count_unique':
                    agg_sql = f'uniqExactIf({m_filter})({ref})' if m_filter else f'uniqExact({ref})'
                else:
                    base = f'{m_func}If({m_filter})({ref})' if m_filter else f'{m_func}({ref})'
                    agg_sql = base
                out_cols.append(f'{agg_sql} AS "{m_name}"')
            sql = (
                f'SELECT {outer_groups}, {", ".join(out_cols)} '
                f'FROM ({inner}) AS _sak GROUP BY {outer_groups}'
            )
        else:
            if y_expr is None:
                outer_agg = 'COUNT(*)'
            elif aggregation in ('count', 'count_non_null'):
                outer_agg = 'COUNT(_y)'
            elif aggregation in ('count_unique', 'count_occurrence'):
                outer_agg = 'uniqExact(_y)' if aggregation == 'count_unique' else 'COUNT(_y)'
            else:
                outer_agg = (
                    f"{agg_func}(toFloat64OrNull(nullIf(toString(_y), '')))"
                )
            sql = (
                f'SELECT {outer_groups}, {outer_agg} AS "__dv_value" '
                f'FROM ({inner}) AS _sak GROUP BY {outer_groups}'
            )
    else:
        select_clauses = [f'{expr} AS "{alias}"' for expr, alias in group_items]
        if resolved_measures:
            for m_name, m_agg, m_func, m_expr, m_filter, m_alias in resolved_measures:
                # Inside a DISTINCT subquery the measure is read from its
                # projected alias; otherwise from the column expression.
                ref = f'"{m_alias}"' if (distinct_over_cols and m_alias) else m_expr
                select_clauses.append(
                    f'{_measure_sql(m_func, m_agg, ref, m_filter)} AS "{m_name}"'
                )
        elif y_expr is None:
            select_clauses.append('COUNT(*) AS "__dv_value"')
        elif aggregation in ('count', 'count_occurrence', 'count_non_null'):
            select_clauses.append(f'COUNT({y_expr}) AS "__dv_value"')
        elif aggregation == 'count_unique':
            select_clauses.append(f'uniqExact({y_expr}) AS "__dv_value"')
        else:
            num_expr = f"toFloat64OrNull(nullIf(toString({y_expr}), ''))"
            select_clauses.append(f'{agg_func}({num_expr}) AS "__dv_value"')
        group_clauses = [expr for expr, _alias in group_items]
        sql = (
            f'SELECT {", ".join(select_clauses)} {from_where} '
            f'GROUP BY {", ".join(group_clauses)}'
        )
    if limit is not None:
        sql += f" LIMIT {limit}"

    return sql, params


def execute_compiled_query(sql, params, *, active_tables=None):
    """
    Executes a compiled SQL query, routing through ClickHouse when available.
    Returns {'columns': [...], 'rows': [...], 'row_count': N, 'error': None}
    """
    from clickhouse_utils.executor import (
        CLICKHOUSE_SYNCED_TABLES, QueryExecutor, _sql_requires_postgres,
    )

    force_pg = _sql_requires_postgres(sql)
    if not force_pg and active_tables:
        force_pg = not set(active_tables).issubset(CLICKHOUSE_SYNCED_TABLES)
    executor = QueryExecutor(analytics=True, force_postgres=force_pg)
    result = executor.execute(sql, params)
    return result


def execute_compiled_query_aliased(sql, params, column_mappings, *, active_tables=None):
    """
    Same as execute_compiled_query(), but builds rows with column_mappings
    applied directly — skipping the intermediate "table.column"-keyed dict
    that execute_compiled_query() + apply_column_aliases() would otherwise
    build and then immediately discard. Only use this where the raw,
    unaliased dict is never needed (chart render/preview); other callers
    (drill-through, dataset preview) need the raw "table.column" keys and
    must keep using execute_compiled_query() + apply_column_aliases().
    """
    from clickhouse_utils.executor import (
        CLICKHOUSE_SYNCED_TABLES, QueryExecutor, _sql_requires_postgres,
    )

    force_pg = _sql_requires_postgres(sql)
    if not force_pg and active_tables:
        force_pg = not set(active_tables).issubset(CLICKHOUSE_SYNCED_TABLES)
    executor = QueryExecutor(analytics=True, force_postgres=force_pg)
    result = executor.execute(sql, params)

    if result['error']:
        return result

    if column_mappings:
        result['rows'] = [
            _row_with_column_aliases(row, column_mappings)
            for row in result['rows']
        ]

    return result


def load_dataset_result(
    dataset,
    *,
    user=None,
    interactive_filters=None,
    limit=None,
    status_filter=_UNSET,
    one_per_sak=False,
    apply_aliases=True,
):
    """Execute a Dataset (visual join or custom SQL) and return row dicts."""
    from dataviz.models import Dataset as DatasetModel
    from dataviz.utils.data_loader import execute_sql_dataset
    from dataviz.utils.status_filter import dataset_status_value

    source_type = getattr(dataset, 'source_type', None) or DatasetModel.SOURCE_VISUAL
    col_mappings = dataset.column_mappings or generate_column_aliases(dataset.columns or [], {})

    if source_type == DatasetModel.SOURCE_SQL:
        res = execute_sql_dataset(dataset.source_sql or '', limit=limit)
        if res.get('error'):
            return res
        rows = res.get('rows') or []
        if apply_aliases and col_mappings:
            rows = apply_column_aliases(rows, col_mappings)
        if one_per_sak:
            rows = dedupe_rows_by_stu_annual_key(rows)
        columns = list(rows[0].keys()) if rows else (res.get('columns') or [])
        return {
            'columns': columns,
            'rows': rows,
            'row_count': len(rows),
            'error': None,
        }

    if status_filter is _UNSET:
        status_filter = dataset_status_value(dataset)
    sql, params = compile_dataset_to_sql(
        dataset,
        user=user,
        interactive_filters=interactive_filters or {},
        limit=limit,
        status_filter=status_filter,
        one_row_per_stu_annual_key=one_per_sak,
    )
    if apply_aliases:
        return execute_compiled_query_aliased(sql, params, col_mappings)
    return execute_compiled_query(sql, params)
