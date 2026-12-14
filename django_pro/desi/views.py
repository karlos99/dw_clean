from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.paginator import Paginator
from django.core import signing
from django.db import connection, transaction
from django.db.models import Count, Prefetch, Q
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.template.loader import render_to_string
from django.urls import reverse
import csv
import json

from studata.models import CurrentStudent, Result, School as StudataSchool, Schedule, Test
from landing.utils import get_project_config
from users.models import UNRESTRICTED_ROLE_NAMES
from .models import (
    Accommodation,
    AccommodationCategory,
    AccommodationOption,
    AccommodationResource,
    Assessment,
    AssessmentCriteria,
    DesiExportConfiguration,
    DesiSchoolAccess,
    MANAGED_BY_CHOICES,
    StudentAccommodation,
    StudentAssessmentCompletion,
    SupportRule,
    SupportRuleCriteria,
    SupportDefaultRule,
    SupportDefaultRuleCriteria,
)
from .seis_data import (
    build_seis_option_map,
    fetch_seis_rows,
    seis_assigned_assessments,
    seis_assigned_assessments_by_ssid,
)


BASE_EXPORT_COLUMNS = [
    ('student_name', 'Student Name', 'student'),
    ('student_id', 'Local Student ID', 'student'),
    ('ssid', 'SSID', 'student'),
    ('stu_annual_key', 'Student Annual Key', 'student'),
    ('grade', 'Grade', 'student'),
    ('school_name', 'School', 'student'),
    ('school_year', 'School Year', 'student'),
    ('assessment_name', 'Assessment Name', 'support'),
    ('assessment_subject', 'Assessment Subject', 'support'),
    ('assessment_completed', 'Assessment Completed', 'support'),
]

ASSESSMENT_CARD_COLORS = ('blue', 'emerald', 'violet', 'amber', 'rose', 'cyan')

EXPORT_ENDPOINT_SIGNING_SALT = "desi-export-endpoint"
EXPORT_ENDPOINT_MAX_AGE_SECONDS = 60 * 60 * 24 * 30


def _is_project_admin(user):
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if hasattr(user, 'active_role') and user.active_role and user.active_role.name == 'Project Admin':
        return True
    return user.roles.filter(name='Project Admin').exists() if hasattr(user, 'roles') else False


def _is_roster_teacher(user):
    """
    Whether the user is confined to their own roster as a Teacher.

    Membership-based: a school-wide role (e.g. Testing Coordinator, School
    Admin) takes precedence even when the user also holds the Teacher role.
    Those users see the teacher/staff picker and reveal a staff member's
    periods only after selecting that staff; a pure classroom teacher instead
    gets their own periods filter automatically.
    """
    if not user.is_authenticated:
        return False
    role_names = user.role_names()
    if any(name in UNRESTRICTED_ROLE_NAMES or 'District' in name for name in role_names):
        return False
    return 'Teacher' in role_names


def _has_role(user, name):
    """Membership-based role check (add-on roles work regardless of active role)."""
    if not user or not user.is_authenticated:
        return False
    if name in user.role_names():
        return True
    return user.roles.filter(name=name).exists() if hasattr(user, 'roles') else False


def _has_district_role(user):
    if not user or not user.is_authenticated:
        return False
    return any('District' in role for role in user.role_names())


def _is_testing_coordinator(user):
    return _has_role(user, 'Testing Coordinator')


def _coordinator_school_ids(user):
    """Schools a coordinator administers (from user.schools; all if project-level)."""
    if user.is_superuser or _has_role(user, 'Project Admin') or _has_district_role(user):
        return None  # unrestricted
    schools = getattr(user, 'schools', None)
    return list(schools) if isinstance(schools, list) and schools else []


def _is_504_student(student):
    """Whether a student has a 504 plan (in_504 = 'Y'/'1')."""
    if student is None:
        return False
    return str(getattr(student, 'in_504', '') or '').strip() in ('Y', '1')


def _is_sped_student(student):
    """Whether a student is in special education (sped = 'Y'/'1')."""
    if student is None:
        return False
    return str(getattr(student, 'sped', '') or '').strip() in ('Y', '1')


def _is_504_admin(user):
    return _has_role(user, '504_Admin')


def can_edit_desi(user, student=None, school_state_id=None):
    """
    Whether the user may save designated supports/completions for a student.

    Project/District/School Admin -> edit. Teachers edit their own students unless
    the school's DesiSchoolAccess.teachers_can_edit is False (a user who also holds
    Testing Coordinator is school-wide and follows coordinator rules, not the
    teacher toggle). Testing Coordinators may edit students in the schools they
    administer regardless of teachers_can_edit. School View /
    School Gr View users are read-only, but either role combined with a role
    that grants edit rights (Testing Coordinator, School Admin, 504_Admin, ...)
    keeps those rights.

    Students with a 504 plan (``in_504 = Y``) are editable only by users holding
    the ``504_Admin`` role (scoped to the schools they are assigned to).
    Project/District admins and superusers retain full rights to all students.
    """
    if not user or not user.is_authenticated:
        return False

    if school_state_id is None and student is not None:
        school_state_id = getattr(student, 'school_state_id', None)

    # 504 students are editable only by the 504_Admin role (scoped to assigned
    # schools). Project/District admins and superusers retain full rights to all.
    if _is_504_student(student):
        if user.is_superuser or _has_role(user, 'Project Admin') or _has_district_role(user):
            return True
        if not _is_504_admin(user):
            return False
        assigned_schools = getattr(user, 'schools', None)
        if isinstance(assigned_schools, list) and assigned_schools:
            if not school_state_id or school_state_id not in assigned_schools:
                return False
        return True

    if user.is_superuser or _has_role(user, 'Project Admin') or _has_district_role(user):
        return True

    role_names = user.role_names()

    if 'School Admin' in role_names:
        return True

    # Coordinator (including Teacher + Testing Coordinator) is school-wide and
    # ignores teachers_can_edit. Teacher must be checked after this, otherwise
    # the view-only school flag strips coordinator edit rights.
    if _has_role(user, 'Testing Coordinator'):
        if school_state_id is None and student is not None:
            school_state_id = getattr(student, 'school_state_id', None)
        allowed_schools = _coordinator_school_ids(user)
        if allowed_schools is not None:
            if not school_state_id or school_state_id not in allowed_schools:
                return False
        return True

    if 'Teacher' in role_names:
        if school_state_id is None and student is not None:
            school_state_id = getattr(student, 'school_state_id', None)
        if school_state_id:
            try:
                access = DesiSchoolAccess.objects.get(school_state_id=school_state_id)
                if not access.teachers_can_edit:
                    return False
            except DesiSchoolAccess.DoesNotExist:
                pass
        return True

    if any(r in {'School View', 'School Gr View'} for r in role_names):
        return False

    return False


def _get_student_field_options():
    fields_to_pull = [
        'grade', 'gender', 'race', 'ell', 'sed', 'foster', 
        'homeless', 'sped', 'gate', 'in_504', 'dli'
    ]
    student_field_options = {}
    for field in fields_to_pull:
        vals = CurrentStudent.objects.values_list(field, flat=True).distinct().order_by()
        cleaned_vals = sorted(list(set(v for v in vals if v is not None and str(v).strip() != "")))
        student_field_options[field] = cleaned_vals
    import json
    return json.dumps(student_field_options)


def get_visible_students(user, active_school=None):
    """
    Enforces role-based and school-context data visibility constraints.
    - Teachers can only see students in their schedule classes.
    - Admins see students within their permitted schools (or all if unrestricted).
    """
    # 1. Row-level teacher filter
    if hasattr(user, 'get_accessible_student_keys'):
        accessible_keys = user.get_accessible_student_keys()
        if accessible_keys is not None:
            # If teacher has no students, return empty
            if not accessible_keys:
                return CurrentStudent.objects.none()
            return CurrentStudent.objects.filter(stu_annual_key__in=accessible_keys)

    # 2. School-context filter (if unrestricted role)
    if active_school:
        return CurrentStudent.objects.filter(school_state_id=active_school.state_id)
        
    user_schools = getattr(user, 'schools', None)
    if isinstance(user_schools, list) and user_schools:
        return CurrentStudent.objects.filter(school_state_id__in=user_schools)

    # Superusers / Admins with no school constraints see everything
    return CurrentStudent.objects.all()


def _normalize_demographic_value(field_name, raw_value):
    """Normalize student/rule values for consistent comparisons (e.g. grade 4 vs 04)."""
    if raw_value is None:
        return ""
    text = str(raw_value).strip().lower()
    if field_name == 'grade' and text.isdigit():
        return text.zfill(2)
    return text


def _normalize_result_value(value):
    """Normalize a stored result value (PL / scale score) for comparison."""
    if value is None:
        return ''
    return str(value).strip()


# Import placeholders (NaN, NS, N/A, …) mean no usable score — same as blank.
_RESULT_SCORE_SENTINELS = frozenset({
    'nan', 'ns', 'n/a', 'na', 'n/s', 'null', 'none',
    'inf', '-inf', 'infinity', '-infinity',
})


def _result_value_is_present(value):
    """True when a result field holds a real score, not missing or a sentinel."""
    text = _normalize_result_value(value)
    if not text:
        return False
    return text.lower() not in _RESULT_SCORE_SENTINELS


def _result_to_float(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _result_criterion_test_keys(criterion):
    """Resolve ``Test`` rows for a result-type criterion to ``test_group_key`` values."""
    tests = Test.objects.all()
    if criterion.test_name:
        tests = tests.filter(test_name__iexact=criterion.test_name.strip())
    if criterion.test_subject:
        tests = tests.filter(subject__iexact=criterion.test_subject.strip())
    if criterion.test_window:
        tests = tests.filter(test_window__iexact=criterion.test_window.strip())
    if criterion.school_year:
        tests = tests.filter(school_year=criterion.school_year.strip())
    return list(tests.values_list('test_group_key', flat=True))


def _result_values_for_student(criterion, student, test_keys):
    """Collect normalized result field values for one student and test key set."""
    ssid = getattr(student, 'ssid', None)
    if not ssid or not test_keys:
        return []

    field = criterion.result_field or 'pl'
    oi_key = (criterion.result_other_info_key or '').strip()
    if field == 'additional_info' and not oi_key:
        return []

    results = Result.objects.filter(ssid=ssid, test_group_key__in=test_keys)
    if criterion.school_year:
        results = results.filter(school_year=criterion.school_year.strip())
    if field == 'additional_info':
        values = []
        for info in results.values_list('other_info', flat=True):
            raw_v = info.get(oi_key) if isinstance(info, dict) else None
            if isinstance(raw_v, (dict, list)):
                continue
            normalized = _normalize_result_value(raw_v)
            if _result_value_is_present(normalized):
                values.append(normalized)
        return values

    return [
        _normalize_result_value(v)
        for v in results.values_list(field, flat=True)
        if _result_value_is_present(v)
    ]


_RESULT_OPS_WITHOUT_VALUE = frozenset({'is_empty', 'is_not_empty'})


def _wanted_values_are_blank_sentinels(wanted):
    """True when every wanted value is an import placeholder (NS, NaN, …)."""
    if not wanted:
        return False
    return all(w.lower() in _RESULT_SCORE_SENTINELS for w in wanted)


def _match_result_values(criterion, values):
    """Return whether ``values`` satisfy the criterion's result operator."""
    op = criterion.result_operator or 'in'
    raw = (criterion.result_value or '').strip()
    if op == 'is_empty':
        return not values
    if op == 'is_not_empty':
        return bool(values)
    if op == 'in':
        wanted = {_normalize_result_value(v) for v in raw.split(',') if v.strip()}
        if not wanted:
            return False
        # Missing/blank scores match In List when the list is only NS/NaN-style sentinels.
        if not values and _wanted_values_are_blank_sentinels(wanted):
            return True
        wanted_fold = {w.lower() for w in wanted}
        return any(
            v in wanted or _normalize_result_value(v).lower() in wanted_fold
            for v in values
        )
    if op == 'not_in':
        wanted = {_normalize_result_value(v) for v in raw.split(',') if v.strip()}
        if not values:
            return not _wanted_values_are_blank_sentinels(wanted)
        wanted_fold = {w.lower() for w in wanted}
        return all(
            v not in wanted and _normalize_result_value(v).lower() not in wanted_fold
            for v in values
        )
    if op == 'is':
        return any(v == _normalize_result_value(raw) for v in values)
    if op == 'is_not':
        return bool(values) and all(v != _normalize_result_value(raw) for v in values)
    if op == 'between':
        low, _, high = raw.partition('-')
        low_f, high_f = _result_to_float(low), _result_to_float(high)
        if low_f is not None and high_f is not None:
            return any(
                f is not None and low_f <= f <= high_f
                for f in (_result_to_float(v) for v in values)
            )
        return False
    if op == 'gt':
        threshold = _result_to_float(raw)
        return threshold is not None and any(
            f is not None and f > threshold for f in (_result_to_float(v) for v in values)
        )
    if op == 'gte':
        threshold = _result_to_float(raw)
        return threshold is not None and any(
            f is not None and f >= threshold for f in (_result_to_float(v) for v in values)
        )
    if op == 'lt':
        threshold = _result_to_float(raw)
        return threshold is not None and any(
            f is not None and f < threshold for f in (_result_to_float(v) for v in values)
        )
    if op == 'lte':
        threshold = _result_to_float(raw)
        return threshold is not None and any(
            f is not None and f <= threshold for f in (_result_to_float(v) for v in values)
        )
    return False


def _eval_result_criterion(criterion, student, eval_context=None):
    """
    Evaluate an assessment-result criterion against a student's results.

    The criterion names a test (program/subject/window/school year) and compares
    the student's performance level or scale score. Returns ``(match, reason)``.
    """
    ssid = getattr(student, 'ssid', None)
    label = f"{criterion.test_name or 'Result'}"
    if criterion.test_subject:
        label += f" {criterion.test_subject}"
    if not ssid:
        return False, f"{label}: no SSID on student"

    field = criterion.result_field or 'pl'
    oi_key = (criterion.result_other_info_key or '').strip()
    if field == 'additional_info' and not oi_key:
        return False, f"{label}: no additional-info category selected"
    field_label = criterion.get_result_field_display()
    if field == 'additional_info':
        field_label = f"Additional Info ({oi_key})"

    if eval_context is not None:
        values = eval_context.result_values(criterion, student)
    else:
        test_keys = _result_criterion_test_keys(criterion)
        values = _result_values_for_student(criterion, student, test_keys)

    raw = (criterion.result_value or '').strip()
    op = criterion.result_operator or 'in'
    match = _match_result_values(criterion, values)
    if match:
        reason = None
    elif op in _RESULT_OPS_WITHOUT_VALUE:
        reason = (
            f"{label} {field_label} must be "
            f"{criterion.get_result_operator_display()} "
            f"(found: {', '.join(values) if values else '(none)'})"
        )
    else:
        reason = (
            f"{label} {field_label} must be "
            f"{criterion.get_result_operator_display()} '{raw}' "
            f"(found: {', '.join(values) if values else '(none)'})"
        )
    return match, reason


def _eval_schedule_criterion(criterion, student, eval_context=None):
    """
    Evaluate a schedule/class criterion: school scope, teacher, and/or period.

    School-only matches every student in the school. Adding a teacher matches
    that teacher's students; adding a period narrows to that class period.
    Returns ``(match, reason)``.
    """
    school = (criterion.school_state_id or '').strip()
    staff = (criterion.staff_name or '').strip()
    period = (criterion.period or '').strip()
    if not (school or staff or period):
        return True, None
    if school and (getattr(student, 'school_state_id', '') or '').strip() != school:
        return False, f"Student's school is not {school}"
    if not staff and not period:
        # School-level scope: everyone in the school matches.
        return True, None

    stu_key = getattr(student, 'stu_annual_key', None)
    if not stu_key:
        return False, "Student has no schedule identity"
    if eval_context is not None:
        match = eval_context.schedule_matches(criterion, student)
    else:
        try:
            with transaction.atomic():
                scheduled = Schedule.objects.filter(stu_annual_key=stu_key)
                year = (getattr(student, 'school_year', '') or '').strip()
                if year:
                    scheduled = scheduled.filter(school_year=year)
                if school:
                    scheduled = scheduled.filter(state_school_id=school)
                if staff:
                    scheduled = scheduled.filter(staff_name__iexact=staff)
                if period:
                    scheduled = scheduled.filter(period=period)
                match = scheduled.exists()
        except Exception:
            return False, "Schedule data unavailable"

    label = staff or 'the teacher'
    if period:
        label = f"{label} period {period}"
    reason = None if match else f"Student is not scheduled with {label}"
    return match, reason


def check_criteria(criteria_list, student, eval_context=None):
    """
    Dynamically evaluates a list of AssessmentCriteria, SupportRuleCriteria or
    SupportDefaultRuleCriteria against a student, supporting 'AND' and 'OR'
    connectors. Result-type criteria compare assessment results; schedule-type
    criteria match the student's class schedule.
    Returns (is_eligible: bool, failed_reasons: list of str).
    """
    def _eval_criterion(criterion, stu):
        criterion_type = getattr(criterion, 'criterion_type', '')
        if criterion_type == 'result':
            return _eval_result_criterion(criterion, stu, eval_context)
        if criterion_type == 'schedule':
            return _eval_schedule_criterion(criterion, stu, eval_context)

        field_name = criterion.field_name

        # Resolve value from student attributes or add_data dict
        if hasattr(stu, field_name):
            student_value = getattr(stu, field_name)
        elif stu.add_data and isinstance(stu.add_data, dict) and field_name in stu.add_data:
            student_value = stu.add_data.get(field_name)
        else:
            student_value = None

        stu_val_str = _normalize_demographic_value(field_name, student_value)
        crit_val_str = _normalize_demographic_value(field_name, criterion.value)
        crit_list_vals = [
            _normalize_demographic_value(field_name, v)
            for v in criterion.value.split(',')
            if v.strip()
        ]

        match = False
        op = criterion.operator
        if op == 'is':
            match = (stu_val_str == crit_val_str)
        elif op == 'is_not':
            match = (stu_val_str != crit_val_str)
        elif op == 'in':
            match = (stu_val_str in crit_list_vals)
        elif op == 'not_in':
            match = (stu_val_str not in crit_list_vals)

        failure_reason = None
        if not match:
            display_field = criterion.get_field_name_display()
            display_operator = criterion.get_operator_display()
            current_display = f"'{student_value}'" if student_value is not None else "(Not Set)"
            failure_reason = f"{display_field} must be {display_operator} '{criterion.value}' (current value: {current_display})"

        return match, failure_reason

    # Group criteria into conjunction groups separated by OR (Disjunctive Normal Form)
    groups = []
    current_group = []
    for idx, criterion in enumerate(criteria_list):
        logic_op = getattr(criterion, 'logic_operator', 'AND') or 'AND'
        if idx > 0 and logic_op == 'OR':
            if current_group:
                groups.append(current_group)
            current_group = [criterion]
        else:
            current_group.append(criterion)
    if current_group:
        groups.append(current_group)

    if not groups:
        return True, []

    # If all criteria are connected by AND (only 1 group), preserve exact existing behavior:
    if len(groups) == 1:
        failed_reasons = []
        for crit in groups[0]:
            match, reason = _eval_criterion(crit, student)
            if not match and reason:
                failed_reasons.append(reason)
        return len(failed_reasons) == 0, failed_reasons

    # When OR is used, the student is eligible if ANY conjunction group passes
    all_group_failed_reasons = []
    for group in groups:
        group_failed = []
        for crit in group:
            match, reason = _eval_criterion(crit, student)
            if not match and reason:
                group_failed.append(reason)
        if not group_failed:
            # This entire AND-group matched, so the rule is satisfied!
            return True, []
        all_group_failed_reasons.append(group_failed)

    # If we reached here, NO group matched. Collect failure reasons across groups.
    flattened_reasons = []
    for group_failed in all_group_failed_reasons:
        for r in group_failed:
            if r not in flattened_reasons:
                flattened_reasons.append(r)
    return False, flattened_reasons


def _is_caa_assessment(assessment):
    """Whether ``assessment`` is an alternate (CAA) assessment."""
    name = (getattr(assessment, 'name', '') or '').strip().lower()
    return name == 'caa' or name.startswith('caa ') or name.startswith('caa-')


def _caaspp_source_assessment(caa_assessment, all_assessments):
    """
    The CAASPP (non-CAA) assessment whose grade rules a CAA test follows.

    Matched by subject (e.g. CAA math -> Smarter Math, CAA science -> CAST),
    preferring the variant that matches the CAA name's "(nonwriting)" suffix,
    then active assessments, then the simplest name.
    """
    subject = (getattr(caa_assessment, 'subject', '') or '').strip().lower()
    wants_nonwriting = 'nonwriting' in (getattr(caa_assessment, 'name', '') or '').lower()
    candidates = [
        ast for ast in all_assessments
        if not _is_caa_assessment(ast)
        and (getattr(ast, 'subject', '') or '').strip().lower() == subject
    ]
    if not candidates:
        return None

    def sort_key(ast):
        name = (getattr(ast, 'name', '') or '').strip().lower()
        is_nonwriting = 'nonwriting' in name
        return (
            is_nonwriting == wants_nonwriting,
            bool(getattr(ast, 'is_active', False)),
            -len(name),
        )

    return max(candidates, key=sort_key)


def build_effective_assessment_criteria(assessment, all_assessments):
    """
    Criteria to evaluate for an assessment's eligibility.

    CAA (alternate) assessments follow the same grade rules as their
    corresponding CAASPP assessment: the CAA's own grade criteria are dropped
    and replaced with the matching CAASPP assessment's grade criteria, while
    every non-grade CAA criterion (e.g. SPED = 'Y') is preserved.
    """
    criteria = list(assessment.criteria.all())
    if not _is_caa_assessment(assessment):
        return criteria

    source = _caaspp_source_assessment(assessment, all_assessments)
    if source is None:
        return criteria

    source_grade = [c for c in source.criteria.all() if c.field_name == 'grade']
    if not source_grade:
        return criteria

    own_non_grade = [c for c in criteria if c.field_name != 'grade']
    return own_non_grade + source_grade


def filter_assessments_by_grade(assessments, all_assessments, student):
    """
    Drop assessments whose (effective) grade rules the student fails.

    SEIS-assigned tests are authoritative, but must still respect the same
    grade restrictions applied to non-SEIS test assignments. Assessments with
    no grade rule are always kept.
    """
    kept = []
    for ast in assessments:
        criteria = build_effective_assessment_criteria(ast, all_assessments)
        grade_criteria = [c for c in criteria if c.field_name == 'grade']
        if not grade_criteria:
            kept.append(ast)
            continue
        eligible, _ = check_criteria(grade_criteria, student)
        if eligible:
            kept.append(ast)
    return kept


def hidden_from_student_list_ids():
    """Designated supports hidden from the student workspace by project admin."""
    return set(
        Accommodation.objects.filter(hide_from_student_list=True).values_list('id', flat=True)
    )


def hidden_support_ids(student):
    """
    Designated supports that should be hidden for this student.

    A support is hidden when at least one active SupportRule attached to it has
    demographic criteria that the student does NOT meet. Returns a set of
    Accommodation ids.
    """
    hidden = set()
    criteria_qs = SupportRuleCriteria.objects.order_by('order', 'id')
    rules = (
        SupportRule.objects.filter(is_active=True)
        .prefetch_related(
            Prefetch('criteria', queryset=criteria_qs),
            'supports',
        )
    )
    for rule in rules:
        criteria = list(rule.criteria.all())
        if not criteria:
            continue
        eligible, _failed = check_criteria(criteria, student)
        if not eligible:
            hidden.update(rule.supports.values_list('id', flat=True))
    return hidden


class DefaultRuleEvalContext:
    """Preloaded result and schedule data for batch default-rule evaluation."""

    def __init__(self, test_keys_by_criterion_id, results_by_ssid, schedules_by_key):
        self.test_keys_by_criterion_id = test_keys_by_criterion_id
        self.results_by_ssid = results_by_ssid
        self.schedules_by_key = schedules_by_key

    @classmethod
    def for_students(cls, students, rules_by_support):
        result_criteria = []
        needs_schedule = False
        for rules in rules_by_support.values():
            for rule in rules:
                if rule.scope != 'criteria':
                    continue
                for crit in rule.criteria.all():
                    if getattr(crit, 'criterion_type', '') == 'result':
                        result_criteria.append(crit)
                    elif getattr(crit, 'criterion_type', '') == 'schedule':
                        needs_schedule = True

        test_keys_by_criterion_id = {}
        for crit in result_criteria:
            test_keys_by_criterion_id[crit.id] = _result_criterion_test_keys(crit)

        results_by_ssid = {}
        all_test_keys = set()
        for keys in test_keys_by_criterion_id.values():
            all_test_keys.update(keys)
        ssids = [s.ssid for s in students if getattr(s, 'ssid', None)]
        if ssids and all_test_keys:
            for row in Result.objects.filter(
                ssid__in=ssids,
                test_group_key__in=all_test_keys,
            ).values('ssid', 'test_group_key', 'school_year', 'pl', 'ss', 'other_info'):
                results_by_ssid.setdefault(row['ssid'], []).append(row)

        schedules_by_key = {}
        if needs_schedule:
            keys = [s.stu_annual_key for s in students if getattr(s, 'stu_annual_key', None)]
            school_years = {(getattr(s, 'school_year', '') or '').strip() for s in students} - {''}
            qs = Schedule.objects.filter(stu_annual_key__in=keys)
            if len(school_years) == 1:
                qs = qs.filter(school_year=next(iter(school_years)))
            for stu_key, school_id, staff_name, period in qs.values_list(
                'stu_annual_key', 'state_school_id', 'staff_name', 'period'
            ):
                schedules_by_key.setdefault(stu_key, []).append(
                    (
                        (school_id or '').strip(),
                        (staff_name or '').strip().casefold(),
                        (period or '').strip(),
                    )
                )

        return cls(test_keys_by_criterion_id, results_by_ssid, schedules_by_key)

    def result_values(self, criterion, student):
        test_keys = set(self.test_keys_by_criterion_id.get(criterion.id) or ())
        if not test_keys:
            return []
        ssid = getattr(student, 'ssid', None)
        if not ssid:
            return []

        field = criterion.result_field or 'pl'
        oi_key = (criterion.result_other_info_key or '').strip()
        school_year = (criterion.school_year or '').strip()
        rows = self.results_by_ssid.get(ssid, [])
        if school_year:
            rows = [row for row in rows if (row.get('school_year') or '').strip() == school_year]
        rows = [row for row in rows if row.get('test_group_key') in test_keys]

        if field == 'additional_info':
            if not oi_key:
                return []
            values = []
            for row in rows:
                info = row.get('other_info')
                raw_v = info.get(oi_key) if isinstance(info, dict) else None
                if isinstance(raw_v, (dict, list)):
                    continue
                normalized = _normalize_result_value(raw_v)
                if _result_value_is_present(normalized):
                    values.append(normalized)
            return values

        return [
            _normalize_result_value(row.get(field))
            for row in rows
            if _result_value_is_present(row.get(field))
        ]

    def schedule_matches(self, criterion, student):
        school = (criterion.school_state_id or '').strip()
        staff = (criterion.staff_name or '').strip().casefold()
        period = (criterion.period or '').strip()
        stu_key = getattr(student, 'stu_annual_key', None)
        if not stu_key:
            return False
        for row_school, row_staff, row_period in self.schedules_by_key.get(stu_key, ()):
            if school and row_school != school:
                continue
            if staff and row_staff != staff:
                continue
            if period and row_period != period:
                continue
            return True
        return False


def active_default_rules_by_support():
    """Active default-assignment rules grouped by support (for batch export/report)."""
    criteria_qs = SupportDefaultRuleCriteria.objects.order_by('order', 'id')
    rules = (
        SupportDefaultRule.objects.filter(is_active=True)
        .select_related('support')
        .prefetch_related(Prefetch('criteria', queryset=criteria_qs), 'options')
        .order_by('priority', 'id')
    )
    rules_by_support = {}
    for rule in rules:
        rules_by_support.setdefault(rule.support_id, []).append(rule)
    return rules_by_support


def default_support_locks(student, rules_by_support=None, eval_context=None):
    """
    Default options assigned to a student by active ``SupportDefaultRule`` rows.

    Rules are grouped per support and evaluated in ascending ``priority``:
    the **first criteria rule that matches wins** and determines that support's
    option(s). When no criteria rule matches, the support's "Default (all
    students)" rule is used instead. Supports with no matching rule and no
    default are left untouched.

    Pass ``rules_by_support`` from :func:`active_default_rules_by_support` when
    evaluating many students (exports, reports) to avoid repeated DB queries.
    Pass ``eval_context`` from :func:`DefaultRuleEvalContext.for_students` (or
    use :func:`batch_default_support_locks`) when criteria include results or
    schedule lookups.

    Returns::

        {
          'option_ids': set(...),          # option ids to show pre-selected
          'support_ids': set(...),         # support ids that become read-only
          'direct_support_ids': set(...),  # locked supports with no options
          'managers': {support_id: label}, # lock reason (matched rule name)
        }
    """
    locks = {
        'option_ids': set(),
        'support_ids': set(),
        'direct_support_ids': set(),
        'managers': {},
    }
    if rules_by_support is None:
        rules_by_support = active_default_rules_by_support()

    def _matches(rule):
        if rule.scope == 'all':
            return True
        criteria = list(rule.criteria.all())
        if not criteria:
            return False
        matched, _failed = check_criteria(criteria, student, eval_context)
        return matched

    for support_rules in rules_by_support.values():
        default_rule = next((r for r in support_rules if r.scope == 'all'), None)
        chosen = None
        for rule in support_rules:
            if rule.scope == 'all':
                continue
            if _matches(rule):
                chosen = rule
                break
        if chosen is None:
            chosen = default_rule
        if chosen is None:
            continue

        support = chosen.support
        if support is None:
            continue
        locks['support_ids'].add(support.id)
        # The lock tag in the student workspace shows the rule that assigned
        # the option(s), falling back to the support's managed-by label.
        locks['managers'].setdefault(
            support.id,
            chosen.name or support.get_managed_by_display() or 'Managed',
        )
        options = list(chosen.options.all())
        if options:
            locks['option_ids'].update(opt.id for opt in options)
        else:
            locks['direct_support_ids'].add(support.id)
    return locks


_EMPTY_DEFAULT_LOCKS = {
    'option_ids': set(),
    'support_ids': set(),
    'direct_support_ids': set(),
    'managers': {},
}


def batch_default_support_locks(students, rules_by_support=None):
    """
    Evaluate default assignment rules for many students with batched DB reads.

    Returns ``{stu_annual_key: locks_dict}`` in the same shape as
    :func:`default_support_locks`.
    """
    students = list(students)
    if not students:
        return {}
    if rules_by_support is None:
        rules_by_support = active_default_rules_by_support()
    if not rules_by_support:
        return {student.stu_annual_key: dict(_EMPTY_DEFAULT_LOCKS) for student in students}

    has_criteria = False
    for rules in rules_by_support.values():
        for rule in rules:
            if rule.scope == 'criteria' and list(rule.criteria.all()):
                has_criteria = True
                break
        if has_criteria:
            break

    if not has_criteria:
        locks = default_support_locks(students[0], rules_by_support)
        return {student.stu_annual_key: locks for student in students}

    eval_context = DefaultRuleEvalContext.for_students(students, rules_by_support)
    return {
        student.stu_annual_key: default_support_locks(
            student, rules_by_support, eval_context
        )
        for student in students
    }


def _parse_dependency_fields(post_data):
    dependency_support_id = post_data.get('depends_on_accommodation', '').strip()
    dependency_option_id = post_data.get('depends_on_option', '').strip()

    dep_support_id = int(dependency_support_id) if dependency_support_id.isdigit() else None
    dep_option_id = int(dependency_option_id) if dependency_option_id.isdigit() else None
    return dep_support_id, dep_option_id


def _parse_dependency_assessments(post_data):
    return {int(x) for x in post_data.getlist('dependency_assessments') if x.isdigit()}


def _split_option_values(raw_value):
    """Turn one option field into one or more trimmed comma-separated values."""
    return [value.strip() for value in (raw_value or '').split(',') if value.strip()]


def _save_resource_rows(accommodation, post_data):
    """Create/update/delete AccommodationResource rows from dynamic form arrays."""
    ids = post_data.getlist('resource_id[]')
    labels = post_data.getlist('resource_label[]')
    urls = post_data.getlist('resource_url[]')
    kinds = post_data.getlist('resource_kind[]')

    existing = {str(r.id): r for r in accommodation.resources.all()}
    valid_kinds = {kind for kind, _label in AccommodationResource.KIND_CHOICES}
    keep_ids = []

    for index, url in enumerate(urls):
        url = (url or '').strip()
        if not url:
            continue
        posted_id = ids[index].strip() if index < len(ids) else ''
        label = (labels[index].strip() if index < len(labels) else '') or url
        kind = (kinds[index].strip() if index < len(kinds) else '') or 'page'
        if kind not in valid_kinds:
            kind = 'page'

        if posted_id in existing:
            resource = existing[posted_id]
            if resource.url != url or resource.label != label or resource.kind != kind:
                resource.url = url
                resource.label = label
                resource.kind = kind
                resource.save()
            keep_ids.append(resource.id)
        else:
            resource = AccommodationResource.objects.create(
                accommodation=accommodation,
                label=label,
                url=url,
                kind=kind,
            )
            keep_ids.append(resource.id)

    accommodation.resources.exclude(id__in=keep_ids).delete()


def _validate_dependency(accommodation, dep_support_id, dep_option_id):
    if dep_support_id and dep_option_id:
        try:
            parent_support = Accommodation.objects.get(id=dep_support_id)
        except Accommodation.DoesNotExist:
            return None, None, "Selected dependency support was not found."

        try:
            parent_option = AccommodationOption.objects.get(id=dep_option_id)
        except AccommodationOption.DoesNotExist:
            return None, None, "Selected dependency option was not found."

        if parent_option.accommodation_id != parent_support.id:
            return None, None, "Dependency option must belong to the selected dependency support."

        if accommodation and parent_support.id == accommodation.id:
            return None, None, "A designated support cannot depend on itself."

        return parent_support, parent_option, None

    if dep_support_id or dep_option_id:
        return None, None, "Select both dependency support and dependency option, or leave both blank."

    return None, None, None


def _apply_dependency_rules(selected_option_ids, option_to_accommodation, support_contexts, dependency_rules):
    """
    Returns filtered option IDs where supports hidden in all relevant contexts are removed.
    """
    selected = set(selected_option_ids)

    while True:
        hidden_everywhere_support_ids = set()
        for support_id, rule in dependency_rules.items():
            trigger_option_id = rule['trigger_option_id']
            if trigger_option_id not in selected:
                continue

            support_ast_ids = support_contexts.get(support_id, set())
            if not support_ast_ids:
                continue

            scoped_ast_ids = rule['assessment_ids']
            if not scoped_ast_ids:
                affected_ast_ids = support_ast_ids
            else:
                affected_ast_ids = support_ast_ids.intersection(scoped_ast_ids)

            if affected_ast_ids and affected_ast_ids == support_ast_ids:
                hidden_everywhere_support_ids.add(support_id)

        next_selected = {
            opt_id for opt_id in selected
            if option_to_accommodation.get(opt_id) not in hidden_everywhere_support_ids
        }
        if next_selected == selected:
            return next_selected
        selected = next_selected


def _desi_display_school_name(school):
    return (school.short_name or school.school_name or '').strip()


def _desi_schools_for_dropdown(available_schools):
    """School choices for DESI filters: A–Z by displayed name, no Unknown placeholders."""
    rows = list(available_schools) if available_schools else []
    filtered = []
    for school in rows:
        short = (school.short_name or '').strip()
        name = (school.school_name or '').strip()
        if short.casefold() == 'unknown' or name.casefold() == 'unknown':
            continue
        filtered.append(school)
    filtered.sort(
        key=lambda s: (_desi_display_school_name(s).casefold(), getattr(s, 'dw_schoolkey', 0)),
    )
    return filtered


def _teacher_option_rows(school_year, student_keys):
    """
    Distinct ``(staff_name, school_state_id, grade)`` triples for a set of
    students.

    Computed server-side (one query) instead of pulling every teacher-access row
    into Python, which dominated load time for district-wide views. Returns an
    empty list when the teacher-access view is not available.
    """
    keys = list(student_keys or [])
    if not keys:
        return []
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT DISTINCT sl.staff_name, cs.school_state_id, cs.grade
                    FROM schedule_list sl
                    JOIN current_student cs ON cs.stu_annual_key = sl.stu_annual_key
                    WHERE sl.school_year = %s
                      AND cs.school_year = %s
                      AND sl.staff_name IS NOT NULL AND sl.staff_name <> ''
                      AND sl.stu_annual_key = ANY(%s)
                    """,
                    [school_year, school_year, keys],
                )
                return cursor.fetchall()
    except Exception:
        return []


def _is_elementary_school(school):
    """True when the school's group is an elementary school."""
    group = (getattr(school, 'school_group', '') or '').strip().casefold()
    return 'elementary' in group


def _period_sort_key(value):
    """Sort periods numerically when possible ('1' < '2' < '10'), else by text."""
    text = str(value).strip()
    return (0, int(text)) if text.isdigit() else (1, text)


def _teacher_staff_names(user, school_state_id, school_year):
    """Staff names scheduled for this user's ``staff_id`` (for the period filter)."""
    staff_id = getattr(user, 'staff_id', None)
    if not staff_id:
        return []
    try:
        with transaction.atomic():
            qs = Schedule.objects.filter(
                staff_employee_id=staff_id, school_year=school_year
            )
            if school_state_id:
                qs = qs.filter(state_school_id=school_state_id)
            names = {
                str(name).strip()
                for name in qs.exclude(staff_name__isnull=True).exclude(staff_name='')
                .values_list('staff_name', flat=True)
                if str(name).strip()
            }
    except Exception:
        return []
    return sorted(names, key=str.casefold)


def _schedule_periods(school_year, school_state_id, staff_name, student_keys=None):
    """
    Distinct periods from ``schedule_list`` for one school + staff member.

    Used to populate the DESI period filter for non-elementary schools. When
    ``student_keys`` is given the lookup is restricted to those students and can
    use the ``stu_annual_key`` index. Returns an empty list when the input is
    incomplete or the schedule table is not available (some deployments/tests).
    """
    if not school_state_id or not staff_name:
        return []
    try:
        with transaction.atomic():
            qs = Schedule.objects.filter(
                school_year=school_year,
                state_school_id=school_state_id,
                staff_name__iexact=staff_name,
            )
            if student_keys:
                qs = qs.filter(stu_annual_key__in=student_keys)
            values = {
                str(p).strip()
                for p in qs.exclude(period__isnull=True).exclude(period='')
                .values_list('period', flat=True)
                .distinct()
                if str(p).strip()
            }
    except Exception:
        return []
    return sorted(values, key=_period_sort_key)


def _schedule_student_keys(school_year, school_state_id, period, staff_name='', student_keys=None):
    """
    Student annual keys scheduled with the given staff (and ``period`` when set).

    ``period=''`` returns the full roster for the staff across all their periods,
    which is how a classroom teacher's own DESI access is derived (see
    ``User.get_accessible_student_keys``). The coordinator's per-teacher filter
    uses the same source so its counts match what the teacher sees.
    """
    if not school_year or (not period and not staff_name):
        return []
    try:
        with transaction.atomic():
            qs = Schedule.objects.filter(school_year=school_year)
            if school_state_id:
                qs = qs.filter(state_school_id=school_state_id)
            if period:
                qs = qs.filter(period=period)
            if student_keys:
                qs = qs.filter(stu_annual_key__in=student_keys)
            if staff_name:
                qs = qs.filter(staff_name__iexact=staff_name)
            return list(qs.values_list('stu_annual_key', flat=True).distinct())
    except Exception:
        return []


def _get_student_list_context(request):
    try:
        default_year = get_project_config().default_school_year
        if not default_year:
            latest_stu = CurrentStudent.objects.order_by('-school_year').first()
            default_year = latest_stu.school_year if latest_stu else "2025-2026"
    except Exception:
        default_year = "2025-2026"
    
    school_year = request.GET.get('school_year', default_year)
    search_query = request.GET.get('search', '').strip()
    grade_filter = request.GET.get('grade', '').strip()
    teacher_filter = request.GET.get('teacher', '').strip()
    period_filter = request.GET.get('period', '').strip()
    
    global_active_school = getattr(request.user, 'active_school', None)
    active_school = global_active_school
    school_filter_id = request.GET.get('school', '')

    # A user scoped to exactly one school gets it pre-selected in the search, so
    # the student list (and any period filter) is scoped without an extra step.
    # Unrestricted users (superusers, Project/District roles) are never
    # auto-scoped.
    if not school_filter_id and active_school is None:
        user_schools = getattr(request.user, 'schools', None)
        if (
            isinstance(user_schools, list)
            and len(user_schools) == 1
            and user_schools[0]
            and not _is_project_admin(request.user)
            and not _has_district_role(request.user)
        ):
            school_filter_id = user_schools[0]

    if school_filter_id and not active_school:
        user_schools = getattr(request.user, 'schools', None)
        if not user_schools or school_filter_id in user_schools:
            active_school = (
                StudataSchool.objects
                .filter(state_id=school_filter_id)
                .order_by('school_name', 'dw_schoolkey')
                .first()
            )

    students_qs = get_visible_students(request.user, active_school=active_school)
    students_qs = students_qs.filter(school_year=school_year)
    # DESI only works with currently enrolled students.
    students_qs = students_qs.filter(status='Active')

    # Scope to the active/selected school for every role. A teacher's roster is
    # schedule-based and would otherwise ignore the school context, making their
    # count differ from a coordinator filtering to that same teacher.
    scoped_school_id = getattr(active_school, 'state_id', '') or school_filter_id
    if scoped_school_id:
        students_qs = students_qs.filter(school_state_id=scoped_school_id)

    # Build teacher choices from the students visible in the selected school/year,
    # then optionally narrow the student list to that teacher's students.
    teacher_names = []
    teacher_options_by_filter = {}
    teacher_student_keys = []
    try:
        # Wrap in a savepoint: some deployments do not have the teacher-access
        # view/table, and a swallowed DB error would otherwise abort the whole
        # surrounding transaction (PostgreSQL) and break every later query.
        with transaction.atomic():
            student_keys = list(students_qs.values_list('stu_annual_key', flat=True))
            for staff_name, school_key, grade_key in _teacher_option_rows(school_year, student_keys):
                name = (staff_name or '').strip()
                if not name:
                    continue
                school_key = (school_key or '').strip()
                grade_key = (grade_key or '').strip()
                for key in ('::', f'{school_key}::', f'::{grade_key}', f'{school_key}::{grade_key}'):
                    teacher_options_by_filter.setdefault(key, set()).add(name)

            teacher_options_by_filter = {
                key: sorted(names, key=str.casefold)
                for key, names in teacher_options_by_filter.items()
            }
            current_school = school_filter_id or getattr(active_school, 'state_id', '') or ''
            teacher_names = teacher_options_by_filter.get(
                f'{current_school}::{grade_filter}',
                teacher_options_by_filter.get(f'{current_school}::', []) if current_school
                else teacher_options_by_filter.get(f'::{grade_filter}', teacher_options_by_filter.get('::', [])),
            )
            if teacher_filter:
                # Resolve the teacher's roster from the schedule table (the same
                # source the teacher's own DESI access is derived from) instead
                # of the teacher-access view, which can lag the schedule and
                # produce a different count than the teacher sees. The result is
                # materialized to a plain list so the paginator's COUNT/SELECT
                # does not fall back to a slow nested-subquery plan.
                teacher_student_keys = _schedule_student_keys(
                    school_year,
                    current_school,
                    '',
                    teacher_filter,
                    students_qs.values('stu_annual_key'),
                )
                students_qs = students_qs.filter(stu_annual_key__in=teacher_student_keys)
    except Exception:
        # Some deployments do not have the teacher-access view available.
        teacher_names = []
        teacher_student_keys = []
        if teacher_filter:
            students_qs = students_qs.none()

    # Non-elementary schools schedule by period. The period filter is offered
    # only once the school is explicitly selected (via the school filter/dropdown
    # or a locked active school) and the staff member is known:
    #   * a classroom teacher resolves to their own schedule once the school is
    #     chosen (they have no teacher picker);
    #   * a school-wide user (e.g. Testing Coordinator) picks a teacher, and that
    #     staff member's periods are then revealed.
    # A single accessible school is NOT auto-applied: the user must select it.
    period_school = active_school
    if period_school is None and school_filter_id:
        period_school = StudataSchool.objects.filter(state_id=school_filter_id).first()
    selected_school_id = school_filter_id or getattr(period_school, 'state_id', '') or ''

    effective_teacher_name = teacher_filter
    if not effective_teacher_name and _is_roster_teacher(request.user):
        staff_names = _teacher_staff_names(request.user, selected_school_id, school_year)
        effective_teacher_name = staff_names[0] if staff_names else ''

    periods = []
    if selected_school_id and effective_teacher_name and not _is_elementary_school(period_school):
        periods = _schedule_periods(
            school_year, selected_school_id, effective_teacher_name, teacher_student_keys or None
        )
    show_period_filter = bool(periods)

    if period_filter and period_filter not in periods:
        period_filter = ''
    if period_filter:
        period_keys = _schedule_student_keys(
            school_year, selected_school_id, period_filter, effective_teacher_name, teacher_student_keys or None
        )
        students_qs = students_qs.filter(stu_annual_key__in=period_keys)

    if search_query:
        students_qs = students_qs.filter(
            Q(student_name__icontains=search_query) |
            Q(ssid__icontains=search_query) |
            Q(student_id__icontains=search_query)
        )

    if grade_filter:
        students_qs = students_qs.filter(grade=grade_filter)

    paginator = Paginator(students_qs.order_by('student_name'), 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    student_keys = [s.stu_annual_key for s in page_obj]
    
    global_acc_map = {}
    if student_keys:
        acc_records = StudentAccommodation.objects.filter(student_annual_key__in=student_keys).prefetch_related('options__accommodation')
        for rec in acc_records:
            global_acc_map[rec.student_annual_key] = list(rec.options.all())

    completions_map = {}
    if student_keys:
        completions = StudentAssessmentCompletion.objects.filter(
            student_annual_key__in=student_keys,
            is_completed=True
        )
        for c in completions:
            if c.student_annual_key not in completions_map:
                completions_map[c.student_annual_key] = set()
            completions_map[c.student_annual_key].add(c.assessment_id)

    all_assessments = list(Assessment.objects.prefetch_related('criteria'))
    all_year_assessments = [ast for ast in all_assessments if ast.is_active]

    # Students with a SEIS test assignment show only their SEIS-assigned tests
    # (incl. inactive), matching the workspace, instead of the editable list.
    seis_assigned_by_ssid = seis_assigned_assessments_by_ssid(
        [s.ssid for s in page_obj], all_assessments
    )

    for student in page_obj:
        seis_assigned = seis_assigned_by_ssid.get(student.ssid, []) if student.ssid else []
        # SEIS names the tests, but they must also satisfy the same grade rules
        # used for non-SEIS test assignments.
        if seis_assigned:
            seis_assigned = filter_assessments_by_grade(
                seis_assigned, all_assessments, student
            )
        if seis_assigned:
            student.is_seis = True
            student.is_sped = False
            student.eligible_count = 0
            student.completed_count = 0
            student.assessment_statuses = [
                {
                    'assessment': ast,
                    'is_completed': False,
                    'is_seis': True,
                    'is_sped': False,
                }
                for ast in seis_assigned
            ]
        else:
            eligible_ids = []
            for ast in all_year_assessments:
                eligible, _ = check_criteria(
                    build_effective_assessment_criteria(ast, all_assessments), student
                )
                if eligible:
                    eligible_ids.append(ast.id)

            is_sped = _is_sped_student(student)
            student.is_seis = False
            student.is_sped = is_sped
            student.eligible_count = len(eligible_ids)
            student_completed_ids = completions_map.get(student.stu_annual_key, set())
            student.completed_count = len(student_completed_ids.intersection(set(eligible_ids)))
            student.assessment_statuses = [
                {
                    'assessment': ast,
                    'is_completed': ast.id in student_completed_ids,
                    'is_seis': False,
                    'is_sped': is_sped,
                }
                for ast in all_year_assessments
                if ast.id in eligible_ids
            ]
        student.global_accommodations = global_acc_map.get(student.stu_annual_key, [])

    grade_base = CurrentStudent.objects.filter(school_year=school_year, status='Active')
    if school_filter_id:
        grade_base = grade_base.filter(school_state_id=school_filter_id)
    elif active_school:
        grade_base = grade_base.filter(school_state_id=active_school.state_id)
    grades = grade_base.values_list('grade', flat=True).distinct().order_by('grade')
    grades = [g for g in grades if g]

    available_schools = getattr(request.user, 'available_schools', [])
    if not available_schools and request.user.is_superuser:
        available_schools = StudataSchool.objects.all()
    available_schools = _desi_schools_for_dropdown(available_schools)

    has_multiple_schools = len(available_schools) > 1

    grade_options_by_school = {}
    school_ids = [s.state_id for s in available_schools if getattr(s, 'state_id', None)]
    for school_id in school_ids:
        grade_options_by_school[school_id] = list(
            CurrentStudent.objects.filter(
                school_year=school_year, school_state_id=school_id, status='Active'
            )
            .exclude(grade__isnull=True).exclude(grade='')
            .values_list('grade', flat=True).distinct().order_by('grade')
        )

    school_names = {}
    for school in available_schools:
        school_names[school.state_id] = school.short_name or school.school_name
    for student in page_obj:
        student.school_display = school_names.get(student.school_state_id) or student.school or student.school_state_id

    return {
        'page_obj': page_obj,
        'search_query': search_query,
        'grade_filter': grade_filter,
        'teacher_filter': teacher_filter,
        'period_filter': period_filter,
        'periods': periods,
        'show_period_filter': show_period_filter,
        'teachers': teacher_names,
        'teacher_options_by_filter_json': json.dumps(teacher_options_by_filter),
        'school_filter': school_filter_id,
        'school_year': school_year,
        'grades': grades,
        'schools': available_schools,
        'active_school': active_school,
        'global_active_school': global_active_school,
        'school_locked': bool(global_active_school),
        'is_project_admin': _is_project_admin(request.user),
        'show_teacher_filter': not _is_roster_teacher(request.user),
        'students_qs_raw': students_qs,
        'has_multiple_schools': has_multiple_schools,
        'grade_options_by_school_json': json.dumps(grade_options_by_school),
    }


@login_required
def student_list(request):
    """Lists students filtered by search, school, and grade, with active accommodation summary and test completion counts."""
    context = _get_student_list_context(request)
    # Automatically redirect to first student in list if available
    first_student = context['students_qs_raw'].order_by('student_name').first()
    if first_student:
        get_params = request.GET.urlencode()
        url = reverse('desi:assign_accommodations', args=[first_student.stu_annual_key])
        if get_params:
            url = f"{url}?{get_params}"
        return redirect(url)
    return render(request, 'desi/student_list.html', context)


@login_required
def admin_dashboard(request):
    """Admin configuration dashboard for assessments and accommodations."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied. You must be a Project Admin.")
        return redirect('landing:index')

    try:
        default_year = get_project_config().default_school_year
    except Exception:
        default_year = "2025-2026"

    assessments = list(Assessment.objects.prefetch_related('criteria', 'supported_options').order_by('order', 'name', 'id'))

    # SEIS display settings: which assessments surface SEIS settings for
    # students, independent of each assessment's is_active flag.
    from .models import DesiSeisDisplaySettings, SupportAdminPageSettings
    seis_settings = DesiSeisDisplaySettings.objects.first()
    support_admin_settings, _ = SupportAdminPageSettings.objects.get_or_create(pk=1)
    if request.method == 'POST':
        action = request.POST.get('action', '').strip()
        if action == 'save_assessment_order' or 'assessment_order' in request.POST:
            assessment_ids = [
                int(x) for x in request.POST.getlist('assessment_order') if str(x).isdigit()
            ]
            for index, ast_id in enumerate(assessment_ids, start=1):
                Assessment.objects.filter(id=ast_id).update(order=index)
            messages.success(
                request,
                f"Assessment column order updated successfully ({len(assessment_ids)} assessments)."
            )
            return redirect('desi:admin_dashboard')

        if action == 'save_student_list_hidden_supports':
            hidden_ids = {
                int(x) for x in request.POST.getlist('hidden_from_student_list') if str(x).isdigit()
            }
            Accommodation.objects.all().update(hide_from_student_list=False)
            if hidden_ids:
                Accommodation.objects.filter(id__in=hidden_ids).update(hide_from_student_list=True)
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({'ok': True, 'hidden_count': len(hidden_ids)})
            messages.success(
                request,
                f"Student list visibility saved. {len(hidden_ids)} support(s) hidden from the student workspace.",
            )
            return redirect('desi:admin_dashboard')

        if action == 'seis_display_settings' or 'seis_display_assessments' in request.POST:
            seis_settings, _ = DesiSeisDisplaySettings.objects.get_or_create(pk=1)
            selected_assessment_ids = {
                int(x) for x in request.POST.getlist('seis_display_assessments') if x.isdigit()
            }
            seis_settings.assessments.set(
                Assessment.objects.filter(id__in=selected_assessment_ids)
            )
            seis_settings.updated_by = request.user
            seis_settings.save()
            messages.success(
                request,
                "SEIS display settings saved. "
                f"{len(selected_assessment_ids)} assessment(s) will display SEIS settings.",
            )
            return redirect('desi:admin_dashboard')

        if action == 'support_admin_page_settings':
            support_admin_settings.show_school_access = (
                request.POST.get('show_school_access') == 'on'
            )
            support_admin_settings.show_assigned_assessments = (
                request.POST.get('show_assigned_assessments') == 'on'
            )
            support_admin_settings.show_entered_supports = (
                request.POST.get('show_entered_supports') == 'on'
            )
            support_admin_settings.updated_by = request.user
            support_admin_settings.save()
            messages.success(request, "Support Admin page settings saved.")
            return redirect('desi:admin_dashboard')

    seis_selected_assessment_ids = (
        set(seis_settings.assessments.values_list('id', flat=True))
        if seis_settings else set()
    )
    accommodations = list(
        Accommodation.objects.all().prefetch_related('options')
        .annotate(default_rule_count=Count('default_rules'))
        .order_by('name', 'id')
    )

    # Map each accommodation to the assessments connected through its options.
    accommodation_assessments = {}
    for ast in assessments:
        seen_accommodations = set()
        for opt in ast.supported_options.all():
            accommodation_id = opt.accommodation_id
            if accommodation_id in seen_accommodations:
                continue
            seen_accommodations.add(accommodation_id)
            accommodation_assessments.setdefault(accommodation_id, []).append(ast)
    for accommodation in accommodations:
        accommodation.connected_assessments = accommodation_assessments.get(accommodation.id, [])

    # Filter options for the Master Designated Supports Pool.
    pool_type_options = sorted({
        a.category for a in accommodations if a.category
    })
    pool_test_options = sorted({
        ast.name for asts in accommodation_assessments.values() for ast in asts
    })

    context = {
        'assessments': assessments,
        'accommodations': accommodations,
        'school_year': default_year,
        'pool_type_options': pool_type_options,
        'pool_test_options': pool_test_options,
        'seis_settings': seis_settings,
        'seis_selected_assessment_ids': seis_selected_assessment_ids,
        'seis_selection_saved': DesiSeisDisplaySettings.objects.exists(),
        'support_admin_settings': support_admin_settings,
    }
    return render(request, 'desi/admin_dashboard.html', context)


def _section_organization_context():
    """Shared context for the support organization page."""
    order_categories = list(
        AccommodationCategory.objects.all().prefetch_related(
            Prefetch('accommodations', queryset=Accommodation.objects.order_by('order', 'name'))
        )
    )
    uncategorized_supports = list(
        Accommodation.objects.filter(section_category__isnull=True).order_by('order', 'name')
    )
    return {
        'order_categories': order_categories,
        'uncategorized_supports': uncategorized_supports,
    }


@login_required
def support_organization(request):
    """Dedicated page to create/reorder section categories and organize supports."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        if not name:
            messages.error(request, "Section name is required.")
            return redirect('desi:support_organization')

        existing = AccommodationCategory.objects.filter(name__iexact=name).first()
        if existing:
            messages.info(request, f"Section '{existing.name}' already exists.")
            return redirect('desi:support_organization')

        order_val = request.POST.get('order', '').strip()
        try:
            order = int(order_val) if order_val else None
        except ValueError:
            order = None
        if order is None:
            highest = AccommodationCategory.objects.order_by('-order').values_list('order', flat=True).first()
            order = (highest or 0) + 1

        AccommodationCategory.objects.create(name=name, order=order)
        messages.success(request, f"Section '{name}' created.")
        return redirect('desi:support_organization')

    return render(request, 'desi/support_organization.html', _section_organization_context())


@login_required
def delete_section_category(request, id):
    """Delete a section category; any supports in it are moved to non-section (Uncategorized)."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    category = get_object_or_404(AccommodationCategory, id=id)
    name = category.name
    # Explicitly clear section_category from all associated accommodations so they are moved to non-section
    Accommodation.objects.filter(section_category=category).update(section_category=None)
    category.delete()
    messages.success(request, f"Section '{name}' removed. Any supports in that section were moved to Uncategorized.")
    return redirect('desi:support_organization')


@login_required
def save_desi_order(request):
    """Persist the admin drag-and-drop order of section categories and supports."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    if request.method != 'POST':
        return redirect('desi:support_organization')

    # Categories are posted in DOM order via repeated ``category_order`` inputs.
    category_ids = [
        int(x) for x in request.POST.getlist('category_order') if str(x).isdigit()
    ]
    for index, category_id in enumerate(category_ids, start=1):
        AccommodationCategory.objects.filter(id=category_id).update(order=index)

    # Supports are posted per section as ``support_order_<section_id|none>``.
    # The key a support arrives under determines its section, so dragging a
    # support into another list moves it to that section.
    for key in request.POST.keys():
        if not key.startswith('support_order_'):
            continue
        section_key = key[len('support_order_'):]
        section_id = int(section_key) if section_key.isdigit() else None
        support_ids = [
            int(x) for x in request.POST.getlist(key) if str(x).isdigit()
        ]
        for index, support_id in enumerate(support_ids, start=1):
            Accommodation.objects.filter(id=support_id).update(
                order=index,
                section_category_id=section_id,
            )

    messages.success(request, "Support organization saved.")
    return redirect('desi:support_organization')


def _coordinator_allowed_schools_qs(user):
    """Schools the coordinator can manage; all schools for project-level users."""
    school_ids = _coordinator_school_ids(user)
    qs = StudataSchool.objects.order_by('school_name')
    if school_ids is not None:
        qs = qs.filter(state_id__in=school_ids)
    return qs


@login_required
def coordinator_dashboard(request):
    """Testing Coordinator DESI page: school teacher-access settings + reports."""
    allowed = (
        request.user.is_superuser
        or _is_project_admin(request.user)
        or _is_testing_coordinator(request.user)
    )
    if not allowed:
        messages.error(request, "You do not have permission to access DESI coordinator settings.")
        return redirect('landing:index')

    allowed_qs = _coordinator_allowed_schools_qs(request.user)
    allowed_ids = set(allowed_qs.values_list('state_id', flat=True))

    from .models import SupportAdminPageSettings
    support_admin_settings, _ = SupportAdminPageSettings.objects.get_or_create(pk=1)
    support_admin_tabs = {
        'access': support_admin_settings.show_school_access,
        'completion': support_admin_settings.show_assigned_assessments,
        'entered': support_admin_settings.show_entered_supports,
    }
    visible_tabs = [name for name, shown in support_admin_tabs.items() if shown]
    if not visible_tabs:
        visible_tabs = ['access']
        support_admin_tabs['access'] = True

    if request.method == 'POST':
        if not support_admin_tabs.get('access'):
            messages.error(request, "School Access is not available.")
            return redirect(reverse('desi:coordinator_dashboard') + f'?tab={visible_tabs[0]}')
        for school_state_id in request.POST.getlist('school_id'):
            if not school_state_id or school_state_id not in allowed_ids:
                continue
            access_value = request.POST.get(f'teachers_access__{school_state_id}', 'edit')
            can_edit = access_value == 'edit'
            DesiSchoolAccess.objects.update_or_create(
                school_state_id=school_state_id,
                defaults={'teachers_can_edit': can_edit, 'updated_by': request.user},
            )
        messages.success(request, "Teacher access settings saved.")
        return redirect(reverse('desi:coordinator_dashboard') + '?tab=access')

    raw_tab = request.GET.get('tab', visible_tabs[0])
    tab = raw_tab if raw_tab in ('access', 'completion', 'entered') else visible_tabs[0]
    if tab not in visible_tabs:
        query = request.GET.copy()
        query['tab'] = visible_tabs[0]
        return redirect(f"{reverse('desi:coordinator_dashboard')}?{query.urlencode()}")

    schools = list(allowed_qs)

    access_map = {
        a.school_state_id: a
        for a in DesiSchoolAccess.objects.filter(
            school_state_id__in=[s.state_id for s in schools]
        )
    }
    for school in schools:
        school.desi_access = access_map.get(school.state_id)

    default_year = None
    try:
        default_year = get_project_config().default_school_year
    except Exception:
        default_year = None
    if not default_year:
        latest = CurrentStudent.objects.order_by('-school_year').values_list('school_year', flat=True).first()
        default_year = latest or ''

    selected_year = request.GET.get('year', '').strip() or default_year
    school_param = request.GET.get('school', '').strip()
    valid_ids = {s.state_id for s in schools}
    selected_school = next((s for s in schools if s.state_id == school_param), None)
    if selected_school is None and schools:
        active_school = getattr(request.user, 'active_school', None)
        if active_school:
            selected_school = next((s for s in schools if s.state_id == active_school.state_id), schools[0])
        else:
            selected_school = schools[0]

    completion = None
    entered = None
    teacher_options = []
    teacher_options_by_school_json = '{}'
    selected_teacher = ''
    scope = request.GET.get('scope', 'school')
    report_requested = request.GET.get('run') == '1'

    if (
        tab == 'completion'
        and support_admin_tabs.get('completion')
        and report_requested
        and selected_school
        and selected_year
    ):
        from .report_utils import build_school_report
        completion = build_school_report(selected_school.state_id, selected_year)

    entered_report_filter_groups = []
    entered_assessments_all = True
    selected_entered_assessment_ids = []
    entered_supports_filter = {}
    entered_support_checks = {}

    if tab == 'entered' and selected_school and selected_year:
        from .report_utils import (
            active_entered_report_assessments,
            build_entered_support_report_filter_context,
            build_entered_supports_report,
            list_school_teachers,
            parse_entered_support_report_filters,
            teacher_options_by_school,
        )
        school_ids = [s.state_id for s in schools]
        teachers_by_school = teacher_options_by_school(school_ids, selected_year)
        teacher_options_by_school_json = json.dumps(teachers_by_school)
        teacher_options = list_school_teachers(selected_school.state_id, selected_year)
        selected_teacher = request.GET.get('teacher', '').strip()
        if selected_teacher and selected_teacher not in teacher_options:
            selected_teacher = ''

        report_assessment_list = active_entered_report_assessments()
        entered_report_filter_groups = build_entered_support_report_filter_context()
        raw_assessment_params = request.GET.getlist('entered_assessments')
        entered_assessments_all = (
            not raw_assessment_params
            or raw_assessment_params == ['all']
            or 'all' in raw_assessment_params
        )
        column_assessments, entered_supports_filter = parse_entered_support_report_filters(
            request.GET,
            report_assessment_list,
        )
        selected_entered_assessment_ids = [ast.id for ast in column_assessments]
        entered_support_checks = {}
        for ast_id, spec in entered_supports_filter.items():
            if spec == 'all':
                entered_support_checks[ast_id] = {'all': True, 'tokens': []}
            else:
                entered_support_checks[ast_id] = {
                    'all': False,
                    'tokens': [
                        f"{'o' if kind == 'option' else 'a'}{token_id}"
                        for kind, token_id in spec
                    ],
                }

        if report_requested:
            report_kwargs = {
                'column_assessments': column_assessments,
                'supports_filter': entered_supports_filter,
            }
            if scope == 'teacher' and selected_teacher:
                entered = build_entered_supports_report(
                    selected_school.state_id,
                    selected_year,
                    teacher=selected_teacher,
                    **report_kwargs,
                )
            elif scope != 'teacher':
                scope = 'school'
                entered = build_entered_supports_report(
                    selected_school.state_id,
                    selected_year,
                    **report_kwargs,
                )

    context = {
        'tab': tab,
        'schools': schools,
        'report_school': selected_school,
        'report_year': selected_year,
        'report': completion,
        'entered': entered,
        'teacher_options': teacher_options,
        'teacher_options_by_school_json': teacher_options_by_school_json,
        'selected_teacher': selected_teacher,
        'scope': scope,
        'report_requested': report_requested,
        'support_admin_tabs': support_admin_tabs,
        'support_admin_visible_tab_count': len(visible_tabs),
        'entered_report_filter_groups': entered_report_filter_groups,
        'entered_assessments_all': entered_assessments_all,
        'selected_entered_assessment_ids': selected_entered_assessment_ids,
        'entered_supports_filter': entered_supports_filter,
        'entered_support_checks': entered_support_checks,
    }
    return render(request, 'desi/coordinator_dashboard.html', context)


@login_required
def coordinator_report_csv(request):
    """CSV export of the completion report for a school/year."""
    allowed = (
        request.user.is_superuser
        or _is_project_admin(request.user)
        or _is_testing_coordinator(request.user)
    )
    if not allowed:
        return HttpResponseForbidden("Permission denied.")

    allowed_qs = _coordinator_allowed_schools_qs(request.user)
    school_state_id = request.GET.get('school', '').strip()
    if not allowed_qs.filter(state_id=school_state_id).exists():
        return HttpResponseForbidden("Permission denied for this school.")

    report_year = request.GET.get('year', '').strip()
    if not report_year:
        try:
            report_year = get_project_config().default_school_year
        except Exception:
            report_year = ''
    if not report_year:
        return HttpResponseForbidden("Select a school year.")

    from .report_utils import build_report_rows, build_school_report
    report = build_school_report(school_state_id, report_year)

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="desi_completion_report_{school_state_id}_{report_year}.csv"'
    writer = csv.writer(response)
    header = ['SSID', 'Student Name', 'Grade'] + [a.name for a in report['assessments']]
    writer.writerow(header)
    for row in build_report_rows(report):
        writer.writerow([row['ssid'], row['student_name'], row['grade']] + [row[a.id] for a in report['assessments']])
    return response


@login_required
def coordinator_entered_csv(request):
    """CSV export of the supports users have entered, for the whole school or one teacher."""
    allowed = (
        request.user.is_superuser
        or _is_project_admin(request.user)
        or _is_testing_coordinator(request.user)
    )
    if not allowed:
        return HttpResponseForbidden("Permission denied.")

    allowed_qs = _coordinator_allowed_schools_qs(request.user)
    school_state_id = request.GET.get('school', '').strip()
    if not allowed_qs.filter(state_id=school_state_id).exists():
        return HttpResponseForbidden("Permission denied for this school.")

    report_year = request.GET.get('year', '').strip()
    if not report_year:
        try:
            report_year = get_project_config().default_school_year
        except Exception:
            report_year = ''
    if not report_year:
        return HttpResponseForbidden("Select a school year.")

    teacher = request.GET.get('teacher', '').strip()
    if request.GET.get('scope', 'school') == 'teacher' and teacher:
        from .report_utils import list_school_teachers
        if teacher not in list_school_teachers(school_state_id, report_year):
            return HttpResponseForbidden("Teacher not found in this school.")
    else:
        teacher = ''

    from .report_utils import (
        active_entered_report_assessments,
        build_entered_supports_report,
        parse_entered_support_report_filters,
    )
    report_assessment_list = active_entered_report_assessments()
    column_assessments, supports_filter = parse_entered_support_report_filters(
        request.GET,
        report_assessment_list,
    )

    report = build_entered_supports_report(
        school_state_id,
        report_year,
        teacher=teacher,
        column_assessments=column_assessments,
        supports_filter=supports_filter,
    )

    response = HttpResponse(content_type='text/csv')
    suffix = teacher.replace(' ', '_') if teacher else 'entire_school'
    response['Content-Disposition'] = f'attachment; filename="desi_entered_supports_{school_state_id}_{report_year}_{suffix}.csv"'
    writer = csv.writer(response)
    # Semicolon-separated supports per cell for Excel compatibility.
    assessments = report['assessments']
    header = ['SSID', 'Student Name', 'Grade', 'Teachers', 'Updated By', 'Updated At']
    header.extend(
        f"{ast.name}" + (f" ({ast.subject})" if ast.subject else '')
        for ast in assessments
    )
    writer.writerow(header)
    for row in report['rows']:
        line = [
            row['ssid'],
            row['student_name'],
            row['grade'],
            row['teachers'],
            row['updated_by'],
            row['updated_at'],
        ]
        by_ast = row['supports_by_assessment_id']
        for ast in assessments:
            labels = [item['label'] for item in (by_ast.get(ast.id) or [])]
            line.append('; '.join(labels))
        writer.writerow(line)
    return response


def _build_export_columns(selected_assessments):
    columns = []
    for idx, (key, label, group) in enumerate(BASE_EXPORT_COLUMNS, start=1):
        columns.append({
            'key': key,
            'label': label,
            'group': group,
            'default_order': idx,
            'support_id': None,
        })

    support_map = {}
    for ast in selected_assessments:
        for opt in ast.supported_options.all().select_related('accommodation'):
            support = opt.accommodation
            support_map[support.id] = support

    next_order = len(columns) + 1
    for support in sorted(support_map.values(), key=lambda s: (s.order, s.category, s.name)):
        label = support.name
        if support.code:
            label = f"{support.name} ({support.code})"
        columns.append({
            'key': f"support__{support.id}",
            'label': label,
            'group': 'support',
            'default_order': next_order,
            'support_id': support.id,
        })
        next_order += 1

    return columns


def _parse_export_column_config(post_data, available_columns):
    configured = []
    for col in available_columns:
        key = col['key']
        default_label = col['label']
        group = col['group']
        include = post_data.get(f'include__{key}') == 'on'
        header = post_data.get(f'header__{key}', '').strip() or default_label
        raw_order = post_data.get(f'order__{key}', '').strip()
        try:
            order = int(raw_order) if raw_order else col['default_order']
        except ValueError:
            order = col['default_order']
        configured.append({
            'key': key,
            'label': default_label,
            'group': group,
            'include': include,
            'header': header,
            'order': order,
            'support_id': col.get('support_id'),
        })

    included = [c for c in configured if c['include']]
    order_index = {c['key']: idx for idx, c in enumerate(available_columns)}
    included.sort(key=lambda c: (c['order'], order_index.get(c['key'], 9999)))
    return configured, included


def _build_column_config_from_saved_config(available_columns, saved_column_config):
    saved_map = {c.get('key'): c for c in saved_column_config if isinstance(c, dict) and c.get('key')}
    default_include_keys = {'student_name', 'student_id', 'grade', 'school_name', 'assessment_name', 'assessment_completed'}
    configured = []
    for col in available_columns:
        key = col['key']
        saved = saved_map.get(key, {})
        configured.append({
            'key': key,
            'label': col['label'],
            'group': col['group'],
            'include': saved.get('include', key in default_include_keys or key.startswith('support__')),
            'header': saved.get('header', col['label']),
            'order': saved.get('order', col['default_order']),
            'support_id': col.get('support_id'),
        })
    return configured


def _build_export_config_payload(school_year, selected_assessment_ids, only_with_supports, support_value_field, column_config):
    return {
        'school_year': school_year,
        'assessment_ids': [int(x) for x in selected_assessment_ids if str(x).isdigit()],
        'only_with_supports': bool(only_with_supports),
        'support_value_field': support_value_field,
        'column_config': column_config,
    }


def _generate_export_endpoint_auth_token(user):
    return signing.dumps(
        {"uid": user.id, "purpose": "desi_export"},
        salt=EXPORT_ENDPOINT_SIGNING_SALT,
    )


def _resolve_export_endpoint_user(auth_token):
    if not auth_token:
        return None
    try:
        payload = signing.loads(
            auth_token,
            salt=EXPORT_ENDPOINT_SIGNING_SALT,
            max_age=EXPORT_ENDPOINT_MAX_AGE_SECONDS,
        )
    except signing.BadSignature:
        return None

    if payload.get("purpose") != "desi_export":
        return None

    uid = payload.get("uid")
    if not uid:
        return None

    User = get_user_model()
    return User.objects.filter(id=uid, is_active=True).first()


def _build_support_pool(selected_assessments):
    """
    Designated supports available across the selected assessments, each with the
    list of assessment names it applies to (ordered for display in the picker).
    """
    supports = {}
    for ast in selected_assessments:
        for opt in ast.supported_options.all().select_related('accommodation'):
            support = opt.accommodation
            entry = supports.setdefault(support.id, {'support': support, 'assessments': set()})
            entry['assessments'].add(ast.name)

    items = []
    for entry in supports.values():
        support = entry['support']
        items.append({
            'id': support.id,
            'name': support.name,
            'code': support.code or support.column_letter or '',
            'tag': support.tag,
            'category': support.category,
            'assessments': sorted(entry['assessments']),
        })
    items.sort(key=lambda s: (s['name'].casefold(), s['id']))
    return items


def _build_export_rows(
    user,
    school_year,
    selected_assessments,
    selected_assessment_ids,
    available_columns,
    included_columns,
    only_with_supports,
    support_value_field,
    max_students=None,
):
    """Build the export row dictionaries (used by both CSV and the preview)."""
    students_qs = (
        get_visible_students(user)
        .filter(school_year=school_year, status='Active')
        .order_by('student_name')
    )
    if max_students is not None:
        students_qs = students_qs[:max_students]
    students = list(students_qs)
    student_keys = [s.stu_annual_key for s in students]

    student_option_map = {}
    student_direct_support_map = {}
    if student_keys:
        student_acc_records = StudentAccommodation.objects.filter(
            student_annual_key__in=student_keys,
        ).prefetch_related('options__accommodation', 'selected_accommodations')
        for rec in student_acc_records:
            student_option_map[rec.student_annual_key] = list(rec.options.all())
            student_direct_support_map[rec.student_annual_key] = set(
                rec.selected_accommodations.values_list('id', flat=True)
            )

    default_rules_by_support = active_default_rules_by_support()
    default_locks_by_key = batch_default_support_locks(students, default_rules_by_support)

    completion_map = {}
    if student_keys and selected_assessment_ids:
        completions = StudentAssessmentCompletion.objects.filter(
            student_annual_key__in=student_keys,
            assessment_id__in=selected_assessment_ids,
            is_completed=True,
        )
        for comp in completions:
            completion_map[(comp.student_annual_key, comp.assessment_id)] = True

    assessment_supports = {}
    for ast in selected_assessments:
        supports = {}
        for opt in ast.supported_options.all().select_related('accommodation'):
            supports.setdefault(opt.accommodation_id, {'support': opt.accommodation, 'options': []})
            supports[opt.accommodation_id]['options'].append(opt)
        assessment_supports[ast.id] = supports

    rows = []
    for student in students:
        selected_options = student_option_map.get(student.stu_annual_key, [])
        selected_option_ids = {o.id for o in selected_options}
        default_locks = default_locks_by_key.get(student.stu_annual_key, {})
        selected_option_ids |= default_locks.get('option_ids') or set()
        direct_support_ids = (
            student_direct_support_map.get(student.stu_annual_key, set())
            | (default_locks.get('direct_support_ids') or set())
        )

        for ast in selected_assessments:
            base_values = {
                'student_name': student.student_name or '',
                'student_id': student.student_id or '',
                'ssid': student.ssid or '',
                'stu_annual_key': student.stu_annual_key or '',
                'grade': student.grade or '',
                'school_name': getattr(student, 'school', None) or student.school_state_id or '',
                'school_year': student.school_year or '',
                'assessment_name': ast.name or '',
                'assessment_subject': ast.subject or '',
                'assessment_completed': 'Yes' if completion_map.get((student.stu_annual_key, ast.id), False) else 'No',
            }
            supports = assessment_supports.get(ast.id, {})
            row = dict(base_values)
            has_any_support_selected = False
            for col in available_columns:
                support_id = col.get('support_id')
                if not support_id:
                    continue
                support_entry = supports.get(support_id)
                if not support_entry:
                    row[col['key']] = ''
                    continue
                selected_opt = next((o for o in support_entry['options'] if o.id in selected_option_ids), None)
                if not selected_opt:
                    if support_id in direct_support_ids:
                        support = support_entry['support']
                        if support_value_field == 'code':
                            row[col['key']] = support.code or support.column_letter or 'Yes'
                        else:
                            row[col['key']] = support.name or 'Yes'
                        has_any_support_selected = True
                    else:
                        row[col['key']] = ''
                else:
                    row[col['key']] = selected_opt.code if support_value_field == 'code' else (selected_opt.name or '')
                    has_any_support_selected = True
            if only_with_supports and not has_any_support_selected:
                continue
            rows.append(row)

    return rows


def _build_export_csv_response(
    user,
    school_year,
    selected_assessments,
    selected_assessment_ids,
    available_columns,
    included_columns,
    only_with_supports,
    support_value_field,
):
    rows = _build_export_rows(
        user,
        school_year,
        selected_assessments,
        selected_assessment_ids,
        available_columns,
        included_columns,
        only_with_supports,
        support_value_field,
    )

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="desi_export_{school_year}.csv"'
    writer = csv.writer(response)
    writer.writerow([c['header'] for c in included_columns])
    for row in rows:
        writer.writerow([row.get(c['key'], '') for c in included_columns])
    return response


@login_required
def export_data(request):
    """Project-admin export tool for DESI student/support data."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied. You must be a Project Admin.")
        return redirect('landing:index')

    request_data = request.POST if request.method == 'POST' else request.GET
    school_year = request_data.get('school_year', '').strip()
    if not school_year:
        try:
            school_year = get_project_config().default_school_year or "2025-2026"
        except Exception:
            school_year = "2025-2026"

    saved_configs = DesiExportConfiguration.objects.filter(owner=request.user).order_by('-updated_at')
    selected_config = None
    config_id = request.GET.get('config_id', '').strip()
    if config_id.isdigit():
        selected_config = saved_configs.filter(id=int(config_id)).first()

    if selected_config:
        saved_config = selected_config.config
        school_year = saved_config.get('school_year', school_year)
        support_value_field = saved_config.get('support_value_field', 'code').strip().lower()
        if support_value_field not in {'name', 'code'}:
            support_value_field = 'code'
        only_with_supports = bool(saved_config.get('only_with_supports', False))
        selected_assessment_ids = {int(x) for x in saved_config.get('assessment_ids', []) if str(x).isdigit()}
        selected_config_id = selected_config.id
    else:
        support_value_field = request_data.get('support_value_field', 'code').strip().lower()
        if support_value_field not in {'name', 'code'}:
            support_value_field = 'code'
        only_with_supports = request.method == 'POST' and request_data.get('only_with_supports') == 'on'
        selected_assessment_ids = {
            int(x) for x in request_data.getlist('assessment_ids') if str(x).isdigit()
        }
        selected_config_id = None

    assessments = list(
        Assessment.objects.filter(is_active=True)
        .prefetch_related('supported_options__accommodation')
        .order_by('name')
    )
    if selected_config:
        selected_assessment_ids = {int(x) for x in selected_config.config.get('assessment_ids', []) if str(x).isdigit()}
    elif request.method == 'GET' and not selected_assessment_ids:
        selected_assessment_ids = {a.id for a in assessments}
    if selected_assessment_ids:
        assessments = [a for a in assessments if a.id in selected_assessment_ids]
    selected_assessments = [a for a in assessments if a.id in selected_assessment_ids]
    available_columns = _build_export_columns(selected_assessments)
    supports = _build_support_pool(selected_assessments)

    def _render_export_page(column_config, *, preview_rows=None, preview_columns=None):
        """Render the export builder page with the current selections/columns."""
        selected_support_ids = {
            c['support_id'] for c in column_config if c.get('support_id') and c.get('include')
        }
        export_token = _generate_export_endpoint_auth_token(request.user)
        state_school_year = school_year

        def _state_url(view_name):
            base = request.build_absolute_uri(reverse(view_name))
            return f'{base}?auth={export_token}&school_year={state_school_year}'

        state_upload_endpoints = [
            {'label': 'CAASPP + ELPAC (zip)', 'url': _state_url('desi:export_state_upload')},
            {'label': 'CAASPP (.xlsx)', 'url': _state_url('desi:export_state_upload_caaspp')},
            {'label': 'ELPAC (.xlsx)', 'url': _state_url('desi:export_state_upload_elpac')},
        ]
        context = {
            'school_year': school_year,
            'assessments': assessments,
            'selected_assessment_ids': selected_assessment_ids,
            'supports': supports,
            'selected_support_ids': selected_support_ids,
            'column_config': column_config,
            'only_with_supports': only_with_supports,
            'support_value_field': support_value_field,
            'export_endpoint_base_url': request.build_absolute_uri(reverse('desi:export_data_endpoint')),
            'export_endpoint_auth_token': export_token,
            'state_upload_endpoints': state_upload_endpoints,
            'saved_configs': saved_configs,
            'selected_config_id': selected_config_id,
        }
        if preview_rows is not None:
            context['preview_rows'] = preview_rows
            context['preview_columns'] = preview_columns or []
            context['preview_active'] = True
        return render(request, 'desi/export_data.html', context)

    if request.method == 'POST':
        column_config, included_columns = _parse_export_column_config(request.POST, available_columns)

        if request.POST.get('save_configuration') == '1' or request.POST.get('save_configuration_name', '').strip():
            config_name = request.POST.get('save_configuration_name', '').strip()
            if not config_name:
                messages.error(request, "Enter a name to save this export configuration.")
            else:
                payload = _build_export_config_payload(
                    school_year,
                    selected_assessment_ids,
                    only_with_supports,
                    support_value_field,
                    column_config,
                )
                DesiExportConfiguration.objects.create(
                    owner=request.user,
                    name=config_name,
                    description=request.POST.get('save_configuration_description', '').strip(),
                    config=payload,
                )
                messages.success(request, f"Export configuration '{config_name}' saved.")
                saved_configs = DesiExportConfiguration.objects.filter(owner=request.user).order_by('-updated_at')
                selected_config = saved_configs.filter(name=config_name).first()
                selected_config_id = selected_config.id if selected_config else None
            return _render_export_page(column_config)

        if not selected_assessments:
            messages.error(request, "Select at least one assessment to export.")
            return _render_export_page(column_config)

        if not included_columns:
            messages.error(request, "Select at least one column to export.")
            return _render_export_page(column_config)

        previewing = request.POST.get('preview') == '1'
        if previewing:
            rows = _build_export_rows(
                request.user,
                school_year,
                selected_assessments,
                selected_assessment_ids,
                available_columns,
                included_columns,
                only_with_supports,
                support_value_field,
                max_students=100,
            )
            preview_columns = [{'key': c['key'], 'header': c['header']} for c in included_columns]
            return _render_export_page(
                column_config,
                preview_rows=rows[:25],
                preview_columns=preview_columns,
            )

        return _build_export_csv_response(
            request.user,
            school_year,
            selected_assessments,
            selected_assessment_ids,
            available_columns,
            included_columns,
            only_with_supports,
            support_value_field,
        )

    if selected_config:
        column_config = _build_column_config_from_saved_config(available_columns, selected_config.config.get('column_config', []))
    else:
        column_config = []
        for col in available_columns:
            key = col['key']
            label = col['label']
            group = col['group']
            include_by_default = key in {
                'student_name', 'student_id', 'grade', 'school_name',
                'assessment_name', 'assessment_completed'
            } or key.startswith('support__')
            column_config.append({
                'key': key,
                'label': label,
                'group': group,
                'include': include_by_default,
                'header': label,
                'order': col['default_order'],
                'support_id': col.get('support_id'),
            })

    return _render_export_page(column_config)


def _state_upload_user(request):
    """
    Authenticate a state-upload request via the signed ``auth`` token (no login
    required, for external callers) or an authenticated project-admin session.
    Returns the acting user, or ``None`` when unauthorized.
    """
    token = request.GET.get('auth', '').strip()
    if token:
        user = _resolve_export_endpoint_user(token)
        return user if (user is not None and _is_project_admin(user)) else None
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated and _is_project_admin(user):
        return user
    return None


def _state_upload_inputs(request, user):
    """Shared ``(school_year, students)`` setup for the state-upload exports."""
    school_year = request.GET.get('school_year', '').strip()
    if not school_year:
        try:
            school_year = get_project_config().default_school_year or "2025-2026"
        except Exception:
            school_year = "2025-2026"

    students = list(
        get_visible_students(user)
        .filter(school_year=school_year, status='Active')
        .order_by('student_name')
    )
    return school_year, students


def _state_upload_xlsx_response(request, program):
    """Single-program .xlsx download (CAASPP or ELPAC)."""
    from .state_upload_export import build_state_upload_workbook, _workbook_bytes

    user = _state_upload_user(request)
    if user is None:
        return HttpResponseForbidden("Invalid or expired export auth token.")

    school_year, students = _state_upload_inputs(request, user)
    workbook = build_state_upload_workbook(program, students)
    response = HttpResponse(
        _workbook_bytes(workbook),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = (
        f'attachment; filename="{program}_Upload_{school_year}.xlsx"'
    )
    return response


def export_state_upload_caaspp(request):
    """CAASPP TOMS upload workbook (.xlsx). Token via ?auth= or an admin session."""
    return _state_upload_xlsx_response(request, 'CAASPP')


def export_state_upload_elpac(request):
    """ELPAC TOMS upload workbook (.xlsx). Token via ?auth= or an admin session."""
    return _state_upload_xlsx_response(request, 'ELPAC')


def export_state_upload(request):
    """
    Both TOMS student-accommodation upload workbooks in one ZIP.

    Supports come from all configured supports tagged for the program (whether
    or not the underlying assessment is active); DESI-entered options and SEIS
    settings are merged per student. Token via ?auth= or an admin session.
    """
    from .state_upload_export import build_state_upload_zip

    user = _state_upload_user(request)
    if user is None:
        return HttpResponseForbidden("Invalid or expired export auth token.")

    school_year, students = _state_upload_inputs(request, user)
    payload = build_state_upload_zip(school_year, students)
    response = HttpResponse(payload, content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="DESI_State_Upload_{school_year}.zip"'
    return response


def _export_columns_from_saved_config(saved_config):
    """Derive (available_columns, included_columns) from a saved export config."""
    assessments = list(
        Assessment.objects.filter(is_active=True)
        .prefetch_related('supported_options__accommodation')
        .order_by('name')
    )
    selected_assessment_ids = {
        int(x) for x in saved_config.get('assessment_ids', []) if str(x).isdigit()
    }
    selected_assessments = [a for a in assessments if a.id in selected_assessment_ids]
    available_columns = _build_export_columns(selected_assessments)
    configured = _build_column_config_from_saved_config(
        available_columns, saved_config.get('column_config', []) or []
    )
    col_index = {c['key']: i for i, c in enumerate(available_columns)}
    included_columns = [c for c in configured if c['include']]
    included_columns.sort(key=lambda c: (c['order'], col_index.get(c['key'], 9999)))
    return selected_assessment_ids, selected_assessments, available_columns, included_columns


def export_data_endpoint(request):
    """
    Token-authenticated endpoint for external systems to generate the DESI export CSV.

    Accepts the configuration either as a saved ``config_id`` (short URL) or as
    inline parameters via GET/POST. Prefer ``config_id`` — an inline column
    configuration can exceed the web server's request-line limit.
    """
    request_data = request.POST if request.method == 'POST' else request.GET

    auth_token = request_data.get('auth', '').strip()
    token_user = _resolve_export_endpoint_user(auth_token)
    if not token_user:
        return HttpResponseForbidden("Invalid or expired export auth token.")
    if not _is_project_admin(token_user):
        return HttpResponseForbidden("Permission denied.")

    school_year = request_data.get('school_year', '').strip()
    if not school_year:
        try:
            school_year = get_project_config().default_school_year or "2025-2026"
        except Exception:
            school_year = "2025-2026"

    # Preferred path: reference a saved configuration by id (keeps the URL short).
    config_id = request_data.get('config_id', '').strip()
    if config_id.isdigit():
        config = DesiExportConfiguration.objects.filter(
            id=int(config_id), owner=token_user
        ).first()
        if config is None:
            return HttpResponseForbidden("Export configuration not found.")
        saved_config = config.config or {}
        selected_assessment_ids, selected_assessments, available_columns, included_columns = (
            _export_columns_from_saved_config(saved_config)
        )
        if not selected_assessments:
            return HttpResponseForbidden("Select at least one assessment.")
        if not included_columns:
            return HttpResponseForbidden("Select at least one column.")
        support_value_field = str(saved_config.get('support_value_field', 'code')).strip().lower()
        if support_value_field not in {'name', 'code'}:
            support_value_field = 'code'
        return _build_export_csv_response(
            token_user,
            saved_config.get('school_year') or school_year,
            selected_assessments,
            selected_assessment_ids,
            available_columns,
            included_columns,
            bool(saved_config.get('only_with_supports', False)),
            support_value_field,
        )

    assessments = list(
        Assessment.objects.filter(is_active=True)
        .prefetch_related('supported_options__accommodation')
        .order_by('name')
    )
    selected_assessment_ids = {int(x) for x in request_data.getlist('assessment_ids') if x.isdigit()}
    selected_assessments = [a for a in assessments if a.id in selected_assessment_ids]
    if not selected_assessments:
        return HttpResponseForbidden("Select at least one assessment.")

    available_columns = _build_export_columns(selected_assessments)
    _column_config, included_columns = _parse_export_column_config(request_data, available_columns)
    if not included_columns:
        return HttpResponseForbidden("Select at least one column.")

    only_with_supports_raw = request_data.get('only_with_supports', '').strip().lower()
    only_with_supports = only_with_supports_raw in {'on', '1', 'true', 'yes'}
    support_value_field = request_data.get('support_value_field', 'name').strip().lower()
    if support_value_field not in {'name', 'code'}:
        support_value_field = 'name'

    return _build_export_csv_response(
        token_user,
        school_year,
        selected_assessments,
        selected_assessment_ids,
        available_columns,
        included_columns,
        only_with_supports,
        support_value_field,
    )


def _resolve_section_category(request):
    """
    Resolve a support's section category from the form.

    Accepts either an existing ``section_category_id`` or a freshly typed
    ``new_section_category`` name. A new section is created (reusing any
    existing case-insensitive match) and appended to the end of the order.
    Nothing is ever deleted.
    """
    new_name = request.POST.get('new_section_category', '').strip()
    if new_name:
        section = AccommodationCategory.objects.filter(name__iexact=new_name).first()
        if section is None:
            highest = AccommodationCategory.objects.order_by('-order').values_list('order', flat=True).first()
            section = AccommodationCategory.objects.create(name=new_name, order=(highest or 0) + 1)
        return section
    section_id = request.POST.get('section_category_id', '').strip()
    if section_id.isdigit():
        return AccommodationCategory.objects.filter(id=int(section_id)).first()
    return None


@login_required
def create_accommodation(request):
    """Create a new accommodation question and selectively map to assessments and options."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    if not Assessment.objects.exists():
        messages.error(request, "You must create at least one assessment configuration before you can create designated supports.")
        return redirect('desi:admin_dashboard')

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        code = request.POST.get('code', '').strip()
        category = request.POST.get('category', '').strip()
        managed_by = request.POST.get('managed_by', '').strip()
        section_category = _resolve_section_category(request)
        description = request.POST.get('description', '').strip()
        
        order_val = request.POST.get('order', '0').strip() or '0'
        
        bulk_options_text = request.POST.get('bulk_options', '').strip()
        dep_support_id, dep_option_id = _parse_dependency_fields(request.POST)
        dep_assessment_ids = _parse_dependency_assessments(request.POST)

        if not name:
            messages.error(request, "Designated Support name is required.")
            return redirect('desi:create_accommodation')

        try:
            order = int(order_val)
        except ValueError:
            order = 0

        parent_support, parent_option, dep_error = _validate_dependency(
            accommodation=None,
            dep_support_id=dep_support_id,
            dep_option_id=dep_option_id,
        )
        if dep_error:
            messages.error(request, dep_error)
            return redirect('desi:create_accommodation')

        accommodation = Accommodation.objects.create(
            name=name,
            code=code,
            category=category,
            managed_by=managed_by,
            section_category=section_category,
            description=description,
            order=order,
            depends_on_accommodation=parent_support,
            depends_on_option=parent_option,
        )
        if parent_option and dep_assessment_ids:
            accommodation.dependency_assessments.set(Assessment.objects.filter(id__in=dep_assessment_ids))

        # Collect option names/codes to create
        option_names = request.POST.getlist('option_name[]')
        option_codes = request.POST.getlist('option_code[]')
        master_options = []
        for idx, raw_name in enumerate(option_names):
            opt_code = option_codes[idx].strip() if idx < len(option_codes) else ''
            names = _split_option_values(raw_name)
            for opt_name in names:
                master_options.append((opt_name, opt_code if len(names) == 1 else ''))

        if bulk_options_text:
            for raw_name in [x.strip() for x in bulk_options_text.split(',') if x.strip()]:
                master_options.append((raw_name, ''))

        normalized_names = [name.lower() for name, _ in master_options]
        if len(normalized_names) != len(set(normalized_names)):
            messages.error(request, "Option names must be unique within a designated support.")
            return redirect('desi:create_accommodation')

        master_option_names = {name for name, _ in master_options}
        master_option_codes = {name: code for name, code in master_options if code}

        selected_assessment_ids = request.POST.getlist('supported_assessments')
        selected_assessment_ids = [int(x) for x in selected_assessment_ids if x.isdigit()]

        all_names_to_create = set(master_option_names)
        for ast_id in selected_assessment_ids:
            custom_opts_text = request.POST.get(f'assessment_opts_custom_{ast_id}', '').strip()
            if custom_opts_text:
                all_names_to_create.update([x.strip() for x in custom_opts_text.split(',') if x.strip()])

        if not all_names_to_create:
            all_names_to_create.add("Standard")

        # Create all unique AccommodationOption objects
        for opt_name in all_names_to_create:
            opt, _created = AccommodationOption.objects.get_or_create(
                accommodation=accommodation,
                name=opt_name,
                defaults={'code': master_option_codes.get(opt_name, opt_name[:10].upper().replace(" ", ""))}
            )
            desired_code = master_option_codes.get(opt_name)
            if desired_code is not None and opt.code != desired_code:
                opt.code = desired_code
                opt.save(update_fields=['code'])

        # Clear and map options to selected assessments
        all_options = accommodation.options.all()
        for ast_id in selected_assessment_ids:
            try:
                ast = Assessment.objects.get(id=ast_id)
                custom_opts_text = request.POST.get(f'assessment_opts_custom_{ast_id}', '').strip()
                if custom_opts_text:
                    names_to_add = [x.strip() for x in custom_opts_text.split(',') if x.strip()]
                    opts_to_add = all_options.filter(name__in=names_to_add)
                else:
                    opt_names = request.POST.getlist(f'assessment_opts_{ast_id}')
                    if not opt_names:
                        opts_to_add = all_options.filter(name__in=list(master_option_names))
                    else:
                        opts_to_add = all_options.filter(name__in=opt_names)
                ast.supported_options.add(*opts_to_add)
            except Assessment.DoesNotExist:
                pass

        _save_resource_rows(accommodation, request.POST)

        messages.success(request, f"Designated support '{accommodation.name}' created successfully.")
        return redirect('desi:admin_dashboard')

    assessments = Assessment.objects.filter(is_active=True).order_by('name')
    context = {
        'is_edit': False,
        'assessments': assessments,
        'section_categories': AccommodationCategory.objects.all(),
        'managed_by_choices': MANAGED_BY_CHOICES,
        'dependency_supports': Accommodation.objects.all().prefetch_related('options'),
        'selected_dependency_support_id': None,
        'selected_dependency_option_id': None,
        'selected_dependency_assessment_ids': set(),
    }
    return render(request, 'desi/accommodation_form.html', context)


@login_required
def edit_accommodation(request, id):
    """Edit an existing accommodation, options list, and assessment option mappings."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    accommodation = get_object_or_404(Accommodation, id=id)

    if request.method == 'POST':
        accommodation.name = request.POST.get('name', '').strip()
        accommodation.code = request.POST.get('code', '').strip()
        accommodation.category = request.POST.get('category', '').strip()
        accommodation.managed_by = request.POST.get('managed_by', '').strip()
        accommodation.section_category = _resolve_section_category(request)
        accommodation.description = request.POST.get('description', '').strip()
        
        order_val = request.POST.get('order', '0').strip() or '0'
        try:
            accommodation.order = int(order_val)
        except ValueError:
            accommodation.order = 0

        accommodation.save()

        # Update options
        bulk_options_text = request.POST.get('bulk_options', '').strip()
        dep_support_id, dep_option_id = _parse_dependency_fields(request.POST)
        dep_assessment_ids = _parse_dependency_assessments(request.POST)

        option_ids = request.POST.getlist('option_id[]')
        option_names = request.POST.getlist('option_name[]')
        option_codes = request.POST.getlist('option_code[]')
        posted_options = []
        for idx, raw_name in enumerate(option_names):
            opt_code = option_codes[idx].strip() if idx < len(option_codes) else ''
            opt_id = option_ids[idx].strip() if idx < len(option_ids) else ''
            # Existing options already have an id: their display name may
            # legitimately contain commas (e.g. "…Large, Black."), so keep it
            # as one literal value.  Only brand-new rows (no id yet) allow the
            # comma-separated bulk shortcut.
            if opt_id:
                names = [raw_name.strip()] if raw_name.strip() else []
            else:
                names = _split_option_values(raw_name)
            for opt_name in names:
                # A single value can safely retain its existing ID/code;
                # comma-expanded values are new options.
                posted_options.append((opt_id if len(names) == 1 else '', opt_name, opt_code if len(names) == 1 else ''))

        if bulk_options_text:
            for raw_name in [x.strip() for x in bulk_options_text.split(',') if x.strip()]:
                posted_options.append(('', raw_name, ''))

        normalized_names = [name.lower() for _id, name, _code in posted_options]
        if len(normalized_names) != len(set(normalized_names)):
            messages.error(request, "Option names must be unique within a designated support.")
            return redirect('desi:edit_accommodation', id=accommodation.id)

        master_option_names = {name for _id, name, _code in posted_options}

        selected_assessment_ids = request.POST.getlist('supported_assessments')
        selected_assessment_ids = [int(x) for x in selected_assessment_ids if x.isdigit()]

        all_names_to_create = set(master_option_names)
        for ast_id in selected_assessment_ids:
            custom_opts_text = request.POST.get(f'assessment_opts_custom_{ast_id}', '').strip()
            if custom_opts_text:
                all_names_to_create.update([x.strip() for x in custom_opts_text.split(',') if x.strip()])

        if not all_names_to_create:
            all_names_to_create.add("Standard")

        # Capture mappings to NON-ACTIVE assessments so existing (non-deleted)
        # options keep their mappings even though those assessments are not
        # shown in the form.
        mapped_pairs_pre = list(
            Assessment.supported_options.through.objects
            .filter(accommodationoption__accommodation=accommodation)
            .values_list('assessment_id', 'accommodationoption_id')
        )
        inactive_assessment_ids = set(
            Assessment.objects.filter(is_active=False).values_list('id', flat=True)
        )

        # ID-preserving option updates with editable name/code
        existing_opts = {str(opt.id): opt for opt in accommodation.options.all()}
        keep_opt_ids = []
        for posted_id, name, code in posted_options:
            if posted_id and posted_id in existing_opts:
                opt = existing_opts[posted_id]
                if opt.name != name or opt.code != code:
                    opt.name = name
                    opt.code = code
                    opt.save(update_fields=['name', 'code'])
                keep_opt_ids.append(opt.id)
            else:
                new_opt = AccommodationOption.objects.create(
                    accommodation=accommodation,
                    name=name,
                    code=code or name[:10].upper().replace(" ", "")
                )
                keep_opt_ids.append(new_opt.id)

        existing_all_by_name = {opt.name: opt for opt in accommodation.options.all()}
        existing_names = {opt.name for opt in accommodation.options.filter(id__in=keep_opt_ids)}
        for name in all_names_to_create:
            if name in existing_names:
                continue
            existing_opt = existing_all_by_name.get(name)
            if existing_opt:
                keep_opt_ids.append(existing_opt.id)
                existing_names.add(name)
                continue
            new_opt = AccommodationOption.objects.create(
                accommodation=accommodation,
                name=name,
                code=name[:10].upper().replace(" ", "")
            )
            keep_opt_ids.append(new_opt.id)
            existing_names.add(name)

        # Remove any options the admin removed from the list (and their
        # assessment mappings). Options still in the list keep their mappings,
        # including those on assessments not shown in the form.
        accommodation.options.exclude(id__in=keep_opt_ids).delete()

        # ---- Assessment support mapping update ----
        # Default ('replace') updates the mapping for the assessments shown in
        # the form, preserving any mapping on assessments not shown (inactive).
        # With 'merge' nothing is removed; options are only added to the chosen
        # assessments, so the rest of the data is never wiped.
        all_options_list = list(accommodation.options.all())
        mapped_assessment_ids = set(
            Assessment.objects.filter(supported_options__accommodation=accommodation)
            .distinct()
            .values_list('id', flat=True)
        )
        shown_assessment_ids = set(
            Assessment.objects.filter(is_active=True).values_list('id', flat=True)
        )
        selected_assessment_ids_set = set(selected_assessment_ids)
        map_action = (request.POST.get('map_action', '') or '').strip() or 'replace'
        assessments_by_id = {ast.id: ast for ast in Assessment.objects.all()}

        if map_action != 'merge':
            # Remove this support from assessments that were shown in the form
            # but are no longer selected. Assessments not shown keep their map.
            for ast_id in mapped_assessment_ids:
                if ast_id in shown_assessment_ids and ast_id not in selected_assessment_ids_set:
                    ast = assessments_by_id.get(ast_id)
                    if ast:
                        ast.supported_options.remove(*all_options_list)

        # Add options to the selected assessments
        for ast_id in selected_assessment_ids_set:
            ast = assessments_by_id.get(ast_id)
            if ast is None:
                continue
            custom_opts_text = request.POST.get(f'assessment_opts_custom_{ast_id}', '').strip()
            if custom_opts_text:
                names_to_add = [x.strip() for x in custom_opts_text.split(',') if x.strip()]
                opts_to_add = [o for o in all_options_list if o.name in names_to_add]
            else:
                opt_names = request.POST.getlist(f'assessment_opts_{ast_id}')
                if not opt_names:
                    opts_to_add = [o for o in all_options_list if o.name in master_option_names]
                else:
                    opts_to_add = [o for o in all_options_list if o.name in opt_names]
            ast.supported_options.add(*opts_to_add)

        # Re-assure that mappings to non-active assessments captured before the
        # save still exist (they are never intentionally removed by this form).
        for ast_id, opt_id in mapped_pairs_pre:
            if ast_id not in inactive_assessment_ids:
                continue
            ast = assessments_by_id.get(ast_id)
            if ast is None or ast.supported_options.filter(id=opt_id).exists():
                continue
            try:
                opt = AccommodationOption.objects.get(id=opt_id)
            except AccommodationOption.DoesNotExist:
                continue
            ast.supported_options.add(opt)

        parent_support, parent_option, dep_error = _validate_dependency(
            accommodation=accommodation,
            dep_support_id=dep_support_id,
            dep_option_id=dep_option_id,
        )
        if dep_error:
            messages.error(request, dep_error)
            return redirect('desi:edit_accommodation', id=accommodation.id)

        accommodation.depends_on_accommodation = parent_support
        accommodation.depends_on_option = parent_option
        accommodation.save(update_fields=['depends_on_accommodation', 'depends_on_option', 'updated_at'])
        if parent_option:
            accommodation.dependency_assessments.set(Assessment.objects.filter(id__in=dep_assessment_ids))
        else:
            accommodation.dependency_assessments.clear()

        _save_resource_rows(accommodation, request.POST)

        messages.success(request, f"Designated support '{accommodation.name}' updated successfully.")
        return redirect('desi:admin_dashboard')

    # Load active assessments
    assessments = list(Assessment.objects.filter(is_active=True).order_by('name'))
    
    # Pre-resolve selected assessments and options for mapping in view
    assigned_assessment_opts = {}
    assigned_custom_opts = {}
    
    master_option_names = set(accommodation.options.values_list('name', flat=True))
    
    for ast in assessments:
        ast_opts = list(ast.supported_options.filter(accommodation=accommodation))
        if ast_opts:
            opt_names = [o.name for o in ast_opts]
            is_custom = any(name not in master_option_names for name in opt_names)
            if is_custom:
                assigned_custom_opts[ast.id] = ", ".join(opt_names)
            else:
                assigned_assessment_opts[ast.id] = opt_names

    context = {
        'accommodation': accommodation,
        'options': accommodation.options.all(),
        'assessments': assessments,
        'section_categories': AccommodationCategory.objects.all(),
        'managed_by_choices': MANAGED_BY_CHOICES,
        'assigned_assessment_opts': assigned_assessment_opts,
        'assigned_custom_opts': assigned_custom_opts,
        'is_edit': True,
        'dependency_supports': Accommodation.objects.exclude(id=accommodation.id).prefetch_related('options'),
        'selected_dependency_support_id': accommodation.depends_on_accommodation_id,
        'selected_dependency_option_id': accommodation.depends_on_option_id,
        'selected_dependency_assessment_ids': set(accommodation.dependency_assessments.values_list('id', flat=True)),
    }
    return render(request, 'desi/accommodation_form.html', context)


@login_required
def delete_accommodation(request, id):
    """Delete an accommodation configuration."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    accommodation = get_object_or_404(Accommodation, id=id)
    name = accommodation.name
    accommodation.delete()
    messages.success(request, f"Designated support '{name}' deleted successfully.")
    return redirect('desi:admin_dashboard')


@login_required
def support_rule_list(request):
    """List SupportRules that hide supports based on student demographics."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    rules = SupportRule.objects.annotate(
        support_count=Count('supports'),
        criteria_count=Count('criteria'),
    ).order_by('-is_active', '-updated_at')
    return render(request, 'desi/support_rule_list.html', {'rules': rules})


@login_required
def support_rule_form(request, id=None):
    """Create/edit a SupportRule and the supports it affects."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    rule = None
    criteria = []
    selected_support_ids = set()
    if id:
        rule = get_object_or_404(SupportRule, id=id)
        criteria = list(rule.criteria.all())
        selected_support_ids = set(rule.supports.values_list('id', flat=True))

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        if not name:
            messages.error(request, "Rule name is required.")
            return redirect('desi:support_rule_list')

        description = request.POST.get('description', '').strip()
        is_active = request.POST.get('is_active') == 'on'
        support_ids = {int(x) for x in request.POST.getlist('supports') if x.isdigit()}

        if not support_ids:
            messages.error(request, "Select at least one designated support affected by this rule.")
            url = reverse('desi:support_rule_edit', args=[rule.id]) if rule else reverse('desi:support_rule_create')
            return redirect(url)

        if rule:
            rule.name = name
            rule.description = description
            rule.is_active = is_active
            rule.save()
        else:
            rule = SupportRule.objects.create(name=name, description=description, is_active=is_active)

        rule.supports.set(Accommodation.objects.filter(id__in=support_ids))
        rule.criteria.all().delete()

        crit_fields = request.POST.getlist('crit_field[]')
        crit_operators = request.POST.getlist('crit_operator[]')
        crit_values = request.POST.getlist('crit_value[]')
        crit_logics = request.POST.getlist('crit_logic_op[]')
        for idx, (field, op, val) in enumerate(zip(crit_fields, crit_operators, crit_values)):
            if field and op and val:
                logic = crit_logics[idx].strip().upper() if idx < len(crit_logics) else 'AND'
                if logic not in ('AND', 'OR'):
                    logic = 'AND'
                SupportRuleCriteria.objects.create(
                    rule=rule,
                    field_name=field,
                    operator=op,
                    value=val,
                    logic_operator=logic,
                    order=idx,
                )

        messages.success(request, f"Support rule '{rule.name}' saved.")
        return redirect('desi:support_rule_list')

    supports = list(
        Accommodation.objects.order_by('tag', 'category', 'name').select_related()
    )
    field_choices = AssessmentCriteria.FIELD_CHOICES
    operator_choices = AssessmentCriteria.OPERATOR_CHOICES

    context = {
        'rule': rule,
        'criteria': criteria,
        'supports': supports,
        'selected_support_ids': selected_support_ids,
        'field_choices': field_choices,
        'operator_choices': operator_choices,
        'student_field_options_json': _get_student_field_options(),
        'is_edit': bool(rule),
    }
    return render(request, 'desi/support_rule_form.html', context)


@login_required
def delete_support_rule(request, id):
    """Delete a support rule."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    rule = get_object_or_404(SupportRule, id=id)
    name = rule.name
    rule.delete()
    messages.success(request, f"Support rule '{name}' deleted successfully.")
    return redirect('desi:support_rule_list')


@login_required
def support_default_rule_list(request):
    """List default-assignment rules (options assigned + locked for students)."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    rules = (
        SupportDefaultRule.objects.select_related('support')
        .annotate(criteria_count=Count('criteria'), option_count=Count('options'))
        .order_by('-is_active', '-updated_at')
    )
    return render(request, 'desi/support_default_rule_list.html', {'rules': rules})


def _default_rule_manager_context(support):
    """Context for the in-overlay rules manager of one support."""
    return {
        'support': support,
        'rules': (
            support.default_rules.select_related('support')
            .prefetch_related('criteria', 'options')
            .order_by('priority', 'id')
        ),
        'embed': True,
    }


@login_required
def support_default_rule_manage(request, support_id):
    """Return the in-overlay rules manager (list + add/edit/delete) for a support."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    support = get_object_or_404(Accommodation, id=support_id)
    return render(
        request, 'desi/partials/support_default_rule_manager.html',
        _default_rule_manager_context(support),
    )


def _get_test_option_values():
    """Distinct test program / subject / year values for the result-criteria form."""
    def _distinct(field, limit, order):
        try:
            return list(
                Test.objects.exclude(**{f'{field}__isnull': True}).exclude(**{field: ''})
                .values_list(field, flat=True).distinct().order_by(order)[:limit]
            )
        except Exception:
            return []
    return {
        'test_name_options': _distinct('test_name', 300, 'test_name'),
        'test_subject_options': _distinct('subject', 300, 'subject'),
        'test_school_year_options': _distinct('school_year', 50, '-school_year'),
    }


# Result assessments offered in the criteria builder. The subject is chosen
# separately; an empty subject matches all subjects. Only the state assessments
# are offered; their subjects, Additional Info categories, and PL values are
# pulled from the result data for the selected program/year.
RESULT_ASSESSMENT_CHOICES = [
    {'value': 'CAASPP', 'label': 'CAASPP'},
    {'value': 'ELPAC_summative', 'label': 'ELPAC Summative'},
    {'value': 'CAA', 'label': 'CAA'},
]


def _result_subjects_by_assessment():
    """Map each offered assessment to its distinct result subjects."""
    allowed = {c['value'] for c in RESULT_ASSESSMENT_CHOICES}
    mapping = {}
    try:
        rows = (
            Test.objects.exclude(test_name__isnull=True).exclude(test_name='')
            .values_list('test_name', 'subject').distinct()
        )
    except Exception:
        rows = []
    for name, subject in rows:
        name = (name or '').strip()
        subject = (subject or '').strip()
        if name not in allowed:
            continue
        if not subject or subject.lower() == 'nan':
            continue
        mapping.setdefault(name, set()).add(subject)
    return {name: sorted(subjects, key=str.casefold) for name, subjects in mapping.items()}


def _schedule_criteria_options():
    """School dropdown, teachers-by-school, and period options for class criteria."""
    try:
        schools = list(
            StudataSchool.objects.exclude(school_name__iexact='Unknown').order_by('school_name')
        )
    except Exception:
        schools = []

    staff_by_school = {}
    try:
        with transaction.atomic():
            for school_id, staff in (
                Schedule.objects.exclude(staff_name__isnull=True).exclude(staff_name='')
                .values_list('state_school_id', 'staff_name').distinct()
            ):
                name = (staff or '').strip()
                if name:
                    staff_by_school.setdefault(school_id or '', set()).add(name)
        staff_by_school = {k: sorted(v, key=str.casefold) for k, v in staff_by_school.items()}
    except Exception:
        staff_by_school = {}

    periods = []
    try:
        with transaction.atomic():
            periods = sorted(
                {
                    str(p).strip()
                    for p in Schedule.objects.exclude(period__isnull=True).exclude(period='')
                    .values_list('period', flat=True).distinct()
                    if str(p).strip()
                },
                key=_period_sort_key,
            )
    except Exception:
        periods = []

    return schools, staff_by_school, periods


@login_required
def support_default_rule_form(request, id=None):
    """Create/edit a SupportDefaultRule and its criteria (demographic + results)."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    rule = None
    criteria = []
    if id:
        rule = get_object_or_404(SupportDefaultRule, id=id)
        criteria = list(rule.criteria.all())

    embed = request.GET.get('embed') == '1'
    preset_support_id = None
    if not rule:
        support_param = request.GET.get('support', '').strip()
        if support_param.isdigit():
            preset_support_id = int(support_param)

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        support_id = request.POST.get('support_id', '').strip()
        if not name or not support_id.isdigit():
            messages.error(request, "Rule name and designated support are required.")
            url = (reverse('desi:support_default_rule_edit', args=[rule.id]) if rule
                   else reverse('desi:support_default_rule_create'))
            return redirect(url)

        support = get_object_or_404(Accommodation, id=int(support_id))
        description = request.POST.get('description', '').strip()
        scope = request.POST.get('scope', 'criteria')
        if scope not in ('all', 'criteria'):
            scope = 'criteria'
        try:
            priority = int(request.POST.get('priority', '').strip() or 100)
        except ValueError:
            priority = 100
        is_active = request.POST.get('is_active') == 'on'

        if rule:
            rule.name = name
            rule.description = description
            rule.support = support
            rule.scope = scope
            rule.priority = priority
            rule.is_active = is_active
            rule.save()
        else:
            rule = SupportDefaultRule.objects.create(
                name=name, description=description, support=support,
                scope=scope, priority=priority, is_active=is_active,
            )

        option_ids = {int(x) for x in request.POST.getlist('options') if x.isdigit()}
        rule.options.set(
            AccommodationOption.objects.filter(id__in=option_ids, accommodation=support)
        )

        rule.criteria.all().delete()
        crit_types = request.POST.getlist('crit_type[]')
        crit_logics = request.POST.getlist('crit_logic_op[]')
        crit_fields = request.POST.getlist('crit_field[]')
        crit_ops = request.POST.getlist('crit_operator[]')
        crit_vals = request.POST.getlist('crit_value[]')
        r_assessments = request.POST.getlist('crit_assessment[]')
        r_names = request.POST.getlist('crit_test_name[]')
        r_subjects = request.POST.getlist('crit_test_subject[]')
        r_years = request.POST.getlist('crit_school_year[]')
        r_fields = request.POST.getlist('crit_result_field[]')
        r_oi_keys = request.POST.getlist('crit_result_other_info_key[]')
        r_ops = request.POST.getlist('crit_result_operator[]')
        r_vals = request.POST.getlist('crit_result_value[]')
        s_schools = request.POST.getlist('crit_school[]')
        s_staffs = request.POST.getlist('crit_staff[]')
        s_periods = request.POST.getlist('crit_period[]')

        def _at(values, idx):
            return values[idx] if idx < len(values) else ''

        def _assessment_parts(idx):
            """Resolve (test_name, subject) from the assessment dropdown or legacy fields."""
            raw = _at(r_assessments, idx).strip()
            if raw and '|' in raw:
                name, _, subject = raw.partition('|')
                return name.strip(), subject.strip()
            if raw:
                return raw, _at(r_subjects, idx).strip()
            return _at(r_names, idx).strip(), _at(r_subjects, idx).strip()

        db_index = 0
        for idx, ctype in enumerate(crit_types):
            logic = (_at(crit_logics, idx) or 'AND').upper()
            if logic not in ('AND', 'OR'):
                logic = 'AND'
            if ctype == 'result':
                test_name, test_subject = _assessment_parts(idx)
                # The field dropdown uses 'oi:<key>' to select an Additional Info
                # category; PL/SS stay as-is. A separate category input is still
                # accepted for backwards compatibility.
                raw_field = _at(r_fields, idx).strip() or 'pl'
                oi_key = _at(r_oi_keys, idx).strip()
                if raw_field.startswith('oi:'):
                    result_field = 'additional_info'
                    oi_key = raw_field[3:].strip()
                elif raw_field in ('pl', 'ss', 'additional_info'):
                    result_field = raw_field
                else:
                    result_field = 'pl'
                result_op = _at(r_ops, idx).strip() or 'in'
                result_val = _at(r_vals, idx).strip()
                if not test_name:
                    continue
                if result_op not in _RESULT_OPS_WITHOUT_VALUE and not result_val:
                    continue
                if result_field == 'additional_info' and not oi_key:
                    continue
                SupportDefaultRuleCriteria.objects.create(
                    rule=rule, criterion_type='result', logic_operator=logic, order=db_index,
                    test_name=test_name,
                    test_subject=test_subject,
                    school_year=_at(r_years, idx).strip(),
                    result_field=result_field,
                    result_other_info_key=oi_key if result_field == 'additional_info' else '',
                    result_operator=result_op,
                    result_value=result_val,
                )
                db_index += 1
            elif ctype == 'schedule':
                school = _at(s_schools, idx).strip()
                staff = _at(s_staffs, idx).strip()
                period = _at(s_periods, idx).strip()
                if not (school or staff or period):
                    continue
                SupportDefaultRuleCriteria.objects.create(
                    rule=rule, criterion_type='schedule', logic_operator=logic, order=db_index,
                    school_state_id=school, staff_name=staff, period=period,
                )
                db_index += 1
            else:
                field = _at(crit_fields, idx).strip()
                op = _at(crit_ops, idx).strip()
                val = _at(crit_vals, idx).strip()
                if not (field and op and val):
                    continue
                SupportDefaultRuleCriteria.objects.create(
                    rule=rule, criterion_type='demographic', logic_operator=logic, order=db_index,
                    field_name=field, operator=op, value=val,
                )
                db_index += 1

        messages.success(request, f"Default assignment rule '{rule.name}' saved.")
        if embed:
            # In-overlay save: refresh the rules manager for this support.
            return render(
                request, 'desi/partials/support_default_rule_manager.html',
                _default_rule_manager_context(rule.support),
            )
        return redirect('desi:support_default_rule_list')

    supports = list(
        Accommodation.objects.prefetch_related('options').order_by('tag', 'category', 'name')
    )
    resolved_support_id = rule.support_id if rule else preset_support_id
    if embed:
        if rule:
            form_action = reverse('desi:support_default_rule_edit', args=[rule.id]) + '?embed=1'
        else:
            form_action = (
                reverse('desi:support_default_rule_create')
                + f'?support={resolved_support_id or ""}&embed=1'
            )
    else:
        form_action = ''
    context = {
        'rule': rule,
        'criteria': criteria,
        'supports': supports,
        'selected_support_id': resolved_support_id,
        'selected_option_ids': set(rule.options.values_list('id', flat=True)) if rule else set(),
        'field_choices': AssessmentCriteria.FIELD_CHOICES,
        'operator_choices': AssessmentCriteria.OPERATOR_CHOICES,
        'result_field_choices': SupportDefaultRuleCriteria.RESULT_FIELD_CHOICES,
        'result_operator_choices': SupportDefaultRuleCriteria.RESULT_OPERATOR_CHOICES,
        'student_field_options_json': _get_student_field_options(),
        'is_edit': bool(rule),
        'embed': embed,
        'form_action': form_action,
        'result_assessment_choices': RESULT_ASSESSMENT_CHOICES,
        'result_subjects_by_assessment_json': json.dumps(_result_subjects_by_assessment()),
    }
    context.update(_get_test_option_values())
    schools, staff_by_school, periods = _schedule_criteria_options()
    context.update({
        'school_options': schools,
        'staff_by_school_json': json.dumps(staff_by_school),
        'period_options': periods,
    })
    template = ('desi/partials/support_default_rule_body.html' if embed
                else 'desi/support_default_rule_form.html')
    return render(request, template, context)


@login_required
def support_default_rule_result_options(request):
    """
    JSON categories/values for the Additional Info result-criterion dropdowns.

    Categories are the distinct ``results.other_info`` JSON keys for the chosen
    assessment/year; each maps to the distinct non-blank values (its levels).
    """
    if not _is_project_admin(request.user):
        return JsonResponse({'categories': {}, 'pl_values': []}, status=403)

    year = (request.GET.get('year') or '').strip()
    assessment = (request.GET.get('assessment') or '').strip()
    if '|' in assessment:
        test_name, _, subject = assessment.partition('|')
    else:
        test_name, subject = assessment, ''
    test_name = test_name.strip()
    subject = subject.strip() if subject.strip().lower() != 'nan' else ''
    if not test_name:
        return JsonResponse({'categories': {}, 'pl_values': []})

    categories = {}
    pl_values = []
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                where = ["r.other_info IS NOT NULL", "t.test_name = %s"]
                params = [test_name]
                if subject:
                    where.append("t.subject = %s")
                    params.append(subject)
                if year:
                    where.append("r.school_year = %s")
                    params.append(year)
                cursor.execute(
                    f"""
                    SELECT k.key, (r.other_info->>k.key) AS val
                    FROM results r
                    JOIN tests t ON t.test_group_key = r.test_group_key
                    CROSS JOIN LATERAL jsonb_object_keys(r.other_info) AS k(key)
                    WHERE {' AND '.join(where)}
                    """,
                    params,
                )
                for key, val in cursor.fetchall():
                    key = str(key or '').strip()
                    if not key:
                        continue
                    value = str(val).strip() if val is not None else ''
                    if not value:
                        continue
                    categories.setdefault(key, set()).add(value)

                pl_where = ["r.pl IS NOT NULL", "r.pl <> ''", "t.test_name = %s"]
                pl_params = [test_name]
                if subject:
                    pl_where.append("t.subject = %s")
                    pl_params.append(subject)
                if year:
                    pl_where.append("r.school_year = %s")
                    pl_params.append(year)
                cursor.execute(
                    f"""
                    SELECT DISTINCT r.pl
                    FROM results r
                    JOIN tests t ON t.test_group_key = r.test_group_key
                    WHERE {' AND '.join(pl_where)}
                    """,
                    pl_params,
                )
                pl_values = sorted(
                    {str(row[0]).strip() for row in cursor.fetchall() if row[0] is not None and str(row[0]).strip()},
                    key=_period_sort_key,
                )
    except Exception:
        return JsonResponse({'categories': {}, 'pl_values': []})

    # Cap the payload so a wide import (e.g. a benchmark file with 100+ keys)
    # cannot bloat the form response.
    trimmed = {
        key: sorted(vals, key=str.casefold)[:300]
        for key, vals in sorted(categories.items(), key=lambda kv: kv[0].casefold())[:500]
    }
    return JsonResponse({'categories': trimmed, 'pl_values': pl_values})


@login_required
def delete_support_default_rule(request, id):
    """Delete a default-assignment rule."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    rule = get_object_or_404(SupportDefaultRule, id=id)
    name = rule.name
    support = rule.support
    rule.delete()
    messages.success(request, f"Default assignment rule '{name}' deleted successfully.")
    if request.GET.get('embed') == '1':
        return render(
            request, 'desi/partials/support_default_rule_manager.html',
            _default_rule_manager_context(support),
        )
    return redirect('desi:support_default_rule_list')


@login_required
def create_assessment(request):
    """Create a new assessment configuration with criteria."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        subject = request.POST.get('subject', '').strip()
        description = request.POST.get('description', '').strip()
        is_active = request.POST.get('is_active') == 'on'

        if not name:
            messages.error(request, "Assessment name is required.")
            return redirect('desi:create_assessment')

        if Assessment.objects.filter(name=name, subject=subject).exists():
            subject_label = subject or ' no subject'
            messages.error(request, f"An assessment named '{name}' with subject '{subject_label}' already exists.")
            return redirect('desi:create_assessment')

        assessment = Assessment.objects.create(
            name=name,
            subject=subject,
            description=description,
            is_active=is_active
        )

        # Save Criteria
        crit_fields = request.POST.getlist('crit_field[]')
        crit_operators = request.POST.getlist('crit_operator[]')
        crit_values = request.POST.getlist('crit_value[]')

        for field, op, val in zip(crit_fields, crit_operators, crit_values):
            if field and op and val:
                AssessmentCriteria.objects.create(
                    assessment=assessment,
                    field_name=field,
                    operator=op,
                    value=val
                )

        messages.success(request, f"Assessment '{assessment.name}' created successfully.")
        return redirect('desi:admin_dashboard')

    field_choices = AssessmentCriteria.FIELD_CHOICES
    operator_choices = AssessmentCriteria.OPERATOR_CHOICES

    context = {
        'field_choices': field_choices,
        'operator_choices': operator_choices,
        'student_field_options_json': _get_student_field_options(),
        'is_edit': False,
    }
    return render(request, 'desi/assessment_form.html', context)


@login_required
def edit_assessment(request, id):
    """Edit an existing assessment and criteria rules."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    assessment = get_object_or_404(Assessment, id=id)

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        subject = request.POST.get('subject', '').strip()
        if Assessment.objects.filter(name=name, subject=subject).exclude(id=assessment.id).exists():
            messages.error(request, f"An assessment named '{name}' with subject '{subject or 'no subject'}' already exists.")
            return redirect('desi:edit_assessment', id=assessment.id)
        assessment.name = name
        assessment.subject = subject
        assessment.description = request.POST.get('description', '').strip()
        assessment.is_active = request.POST.get('is_active') == 'on'
        assessment.save()

        # Re-save Criteria Rules
        assessment.criteria.all().delete()
        crit_fields = request.POST.getlist('crit_field[]')
        crit_operators = request.POST.getlist('crit_operator[]')
        crit_values = request.POST.getlist('crit_value[]')

        for field, op, val in zip(crit_fields, crit_operators, crit_values):
            if field and op and val:
                AssessmentCriteria.objects.create(
                    assessment=assessment,
                    field_name=field,
                    operator=op,
                    value=val
                )

        messages.success(request, f"Assessment '{assessment.name}' updated successfully.")
        return redirect('desi:admin_dashboard')

    context = {
        'assessment': assessment,
        'criteria': assessment.criteria.all(),
        'field_choices': AssessmentCriteria.FIELD_CHOICES,
        'operator_choices': AssessmentCriteria.OPERATOR_CHOICES,
        'student_field_options_json': _get_student_field_options(),
        'is_edit': True,
    }
    return render(request, 'desi/assessment_form.html', context)


@login_required
def delete_assessment(request, id):
    """Delete an assessment configuration."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    assessment = get_object_or_404(Assessment, id=id)
    name = assessment.name
    assessment.delete()
    messages.success(request, f"Assessment '{name}' deleted successfully.")
    return redirect('desi:admin_dashboard')


@login_required
def clone_assessment(request, id):
    """Clones an assessment and its demographic criteria rules."""
    if not _is_project_admin(request.user):
        messages.error(request, "Permission denied.")
        return redirect('landing:index')

    src = get_object_or_404(Assessment, id=id)
    cloned = Assessment.objects.create(
        name=f"Copy of {src.name}",
        subject=src.subject,
        description=src.description,
        is_active=False
    )
    cloned.supported_options.set(src.supported_options.all())

    # Clone criteria
    for rule in src.criteria.all():
        AssessmentCriteria.objects.create(
            assessment=cloned,
            field_name=rule.field_name,
            operator=rule.operator,
            value=rule.value
        )

    messages.success(request, f"Assessment cloned to '{cloned.name}'. Please edit the name and activate it.")
    return redirect('desi:admin_dashboard')


def _build_assign_accommodations_context(student, stu_annual_key, eligible_assessments, assessments, failed_rules_map, student_option_ids, selected_support_ids=None, can_edit=True, seis_option_map=None, seis_managed_assessments=None, default_locks=None, seis_readonly=False, sped_readonly=False):
    """
    Build workspace context for the DESI accommodation editor.

    ``eligible_assessments`` are the tests that remain editable for this
    student (active + criteria-eligible, and NOT SEIS-managed). When the SEIS
    source assigns the student any test, this list is empty and the workspace is
    read-only.

    ``seis_option_map`` is an optional dict keyed by ``(assessment_id,
    accommodation_id)`` -> ``AccommodationOption`` produced from the read-only
    SEIS source table.

    ``seis_managed_assessments`` lists every assessment the SEIS source assigns
    to this student (including inactive ones). These tests are fully read-only:
    they render as a separate SEIS section that lists ONLY the SEIS supports
    (never the rest of the editable test), and the user cannot edit any part of
    them.

    ``default_locks`` (from ``default_support_locks``) locks supports that are
    assigned by default rules; their options are shown pre-selected and the
    cells are read-only.
    """
    seis_option_map = seis_option_map or {}
    default_locks = default_locks or {}
    locked_support_ids = set(default_locks.get('support_ids') or [])
    default_direct_ids = set(default_locks.get('direct_support_ids') or [])
    lock_managers = default_locks.get('managers') or {}
    selected_support_ids = set(selected_support_ids or [])
    student_option_ids = set(student_option_ids or [])
    hidden_ids = hidden_support_ids(student) | hidden_from_student_list_ids()

    eligible_assessments = list(eligible_assessments)
    seis_managed_assessments = list(seis_managed_assessments or [])
    eligible_ids = {ast.id for ast in eligible_assessments}

    # ---- Columns: editable + SEIS-managed, in the configured column order ----
    # Both editable tests and SEIS-managed tests (which may be inactive) are
    # positioned by the same Assessment Column Order configured in the admin
    # dashboard, rather than always appending SEIS columns to the end.
    columns = []
    for ast in eligible_assessments:
        columns.append({
            'assessment': ast,
            'assessment_id': ast.id,
            'card_color': getattr(ast, 'card_color', 'slate'),
            'is_seis': False,
            'is_active': ast.is_active,
        })
    for ast in seis_managed_assessments:
        if ast.id in eligible_ids:
            continue
        columns.append({
            'assessment': ast,
            'assessment_id': ast.id,
            'card_color': getattr(ast, 'card_color', 'violet'),
            'is_seis': True,
            'is_active': ast.is_active,
        })
    columns.sort(
        key=lambda c: (c['assessment'].order, c['assessment'].name, c['assessment'].id)
    )

    # ---- Gather support -> test -> options, including SEIS ----
    # acc_ast_opts: accommodation_id -> { assessment_id: {options, is_seis, seis_option} }
    acc_ast_opts = {}
    acc_objects = {}

    for ast in eligible_assessments:
        for opt in ast.supported_options.all().select_related('accommodation', 'accommodation__section_category'):
            acc = opt.accommodation
            if acc.id in hidden_ids:
                continue
            acc_objects[acc.id] = acc
            bucket = acc_ast_opts.setdefault(acc.id, {})
            if ast.id not in bucket:
                bucket[ast.id] = {'options': [], 'is_seis': False, 'seis_option': None}
            bucket[ast.id]['options'].append(opt)

    column_by_id = {c['assessment_id']: c for c in columns}
    for (ast_id, acc_id), seis_opt in seis_option_map.items():
        if acc_id in hidden_ids or ast_id not in column_by_id:
            continue
        ast = column_by_id[ast_id]['assessment']
        options = list(ast.supported_options.filter(accommodation_id=acc_id))
        if not options:
            options = [seis_opt]
        acc_objects[acc_id] = seis_opt.accommodation
        acc_ast_opts.setdefault(acc_id, {})[ast_id] = {
            'options': options,
            'is_seis': True,
            'seis_option': seis_opt,
        }

    # ---- Sort supports, then group by section category ----
    def support_sort_key(acc):
        section = acc.section_category if acc.section_category_id else None
        return (
            section.order if section else 10 ** 9,
            (section.name or '').casefold() if section else 'zzzz',
            acc.order,
            acc.name.casefold(),
        )

    sorted_accs = sorted(acc_objects.values(), key=support_sort_key)

    category_groups = []
    group_index = {}
    for acc in sorted_accs:
        section = acc.section_category if acc.section_category_id else None
        key = section.id if section else None
        if key not in group_index:
            group = {'category': section, 'rows': []}
            group_index[key] = group
            category_groups.append(group)

        row_map = acc_ast_opts.get(acc.id, {})
        dependency_scope_ids = set(acc.dependency_assessments.values_list('id', flat=True))

        def dependency_applies(assessment_id):
            if not acc.depends_on_option_id:
                return False
            if not dependency_scope_ids:
                return True
            return assessment_id in dependency_scope_ids

        def cell_signature(assessment_id):
            data = row_map[assessment_id]
            option_ids = tuple(sorted(o.id for o in data['options']))
            seis_id = data['seis_option'].id if data['seis_option'] else None
            return (option_ids, data['is_seis'], dependency_applies(assessment_id), seis_id)

        def build_cell(run):
            representative = row_map[run[0]['assessment_id']]
            options = representative['options']
            is_seis = representative['is_seis']
            seis_option = representative['seis_option']
            is_locked = acc.id in locked_support_ids
            if is_seis:
                selected_option = seis_option
            else:
                selected_option = next((o for o in options if o.id in student_option_ids), None)
            is_multichoice = is_seis or len(options) > 1 or (len(options) == 1 and options[0].name != "Standard")
            return {
                'accommodation': acc,
                'colspan': len(run),
                'test_ids': [c['assessment_id'] for c in run],
                'test_names': [c['assessment'].name for c in run],
                'card_color': run[0]['card_color'],
                'options': options,
                'is_multichoice': is_multichoice,
                'selected_option': selected_option,
                'dependency_option_id': acc.depends_on_option_id if dependency_applies(run[0]['assessment_id']) else None,
                'selected_direct': (acc.id in selected_support_ids) or (acc.id in default_direct_ids),
                'is_seis': is_seis,
                'seis_option': seis_option,
                'readonly': (not can_edit) or is_seis or is_locked,
                'is_locked': is_locked,
                'locked_label': lock_managers.get(acc.id, 'Managed') if is_locked else '',
            }

        # Walk the columns in order, emitting merged cells and filler spans so
        # every row covers all columns exactly once.
        segments = []
        i = 0
        total = len(columns)
        while i < total:
            col_id = columns[i]['assessment_id']
            if col_id not in row_map:
                j = i
                while j < total and columns[j]['assessment_id'] not in row_map:
                    j += 1
                segments.append({'kind': 'filler', 'colspan': j - i})
                i = j
                continue
            signature = cell_signature(col_id)
            j = i + 1
            while j < total:
                nxt_id = columns[j]['assessment_id']
                if nxt_id not in row_map or cell_signature(nxt_id) != signature:
                    break
                j += 1
            segments.append({'kind': 'cell', 'colspan': j - i, 'cell': build_cell(columns[i:j])})
            i = j

        row_dependency = None
        if acc.depends_on_option_id and any(dependency_applies(test_id) for test_id in row_map):
            row_dependency = acc.depends_on_option_id
        group_index[key]['rows'].append({
            'accommodation': acc,
            'segments': segments,
            'dependency_option_id': row_dependency,
        })

    # ---- Completion status per editable column ----
    editable_columns = [c['assessment'] for c in columns if not c['is_seis']]
    completed_assessment_ids = set(
        StudentAssessmentCompletion.objects.filter(
            student_annual_key=stu_annual_key,
            assessment__in=editable_columns,
            is_completed=True,
        ).values_list('assessment_id', flat=True)
    )
    for col in columns:
        col['is_completed'] = col['assessment_id'] in completed_assessment_ids
        col['is_eligible'] = not col['is_seis']

    # ---- Count SEIS cells for the banner ----
    seis_count = 0
    for group in category_groups:
        for row in group['rows']:
            for segment in row['segments']:
                if segment['kind'] == 'cell' and segment['cell']['is_seis']:
                    seis_count += 1

    # Include warning details for ineligible tests in active school year
    ineligible_cards = []
    for ast in assessments:
        if ast not in eligible_assessments:
            ineligible_cards.append({
                'assessment': ast,
                'is_eligible': False,
                'failed_rules': failed_rules_map.get(ast.id, []),
            })

    # Serialisable support details for the selection popover.
    support_info = {}
    for acc in acc_objects.values():
        support_info[acc.id] = {
            'name': acc.name,
            'code': acc.code or '',
            'category': acc.category or '',
            'section_category': acc.section_category.name if acc.section_category_id else '',
            'description': acc.description or '',
            'resources': [
                {
                    'label': res.label or res.get_kind_display(),
                    'url': res.url,
                    'embed_url': res.get_embed_url(),
                    'kind': res.kind,
                }
                for res in acc.resources.all()
            ],
        }

    return {
        'student': student,
        'matrix_columns': columns,
        'category_groups': category_groups,
        'ineligible_cards': ineligible_cards,
        'support_info': support_info,
        'student_option_ids': student_option_ids,
        'can_edit': can_edit,
        'has_seis': bool(seis_count),
        'seis_count': seis_count,
        'seis_readonly': bool(seis_readonly),
        'sped_readonly': bool(sped_readonly),
    }


def _student_annual_keys(student):
    """Find this student's annual records across school years."""
    identity_filter = Q(ssid=student.ssid) if student.ssid else Q(student_id=student.student_id)
    if student.student_id:
        identity_filter |= Q(student_id=student.student_id)
    return list(CurrentStudent.objects.filter(identity_filter).values_list('stu_annual_key', flat=True))


def _get_student_accommodation(student):
    """Load supports by stable student identity, carrying them across years."""
    keys = _student_annual_keys(student)
    records = list(StudentAccommodation.objects.filter(
        student_annual_key__in=keys
    ).prefetch_related('options').order_by('-updated_at'))
    if records:
        record = records[0]
        if record.student_annual_key != student.stu_annual_key:
            current, _ = StudentAccommodation.objects.get_or_create(
                student_annual_key=student.stu_annual_key,
                defaults={'updated_by': record.updated_by},
            )
            current.options.set(record.options.all())
            current.selected_accommodations.set(record.selected_accommodations.all())
            return current, keys
        return record, keys
    record, _ = StudentAccommodation.objects.get_or_create(
        student_annual_key=student.stu_annual_key
    )
    return record, keys


@login_required
def assign_accommodations(request, stu_annual_key):
    """Workspace to check eligibility, group accommodations, select options, and mark tests as completed."""
    student = get_object_or_404(CurrentStudent, stu_annual_key=stu_annual_key)

    active_school = getattr(request.user, 'active_school', None)
    visible_students = get_visible_students(request.user, active_school=active_school)
    if not visible_students.filter(stu_annual_key=stu_annual_key).exists():
        return HttpResponseForbidden("You do not have permission to view or manage this student's data.")

    student_acc, student_annual_keys = _get_student_accommodation(student)

    can_edit = can_edit_desi(request.user, student=student)

    # Options/supports assigned by active default rules (global or criteria).
    # These are shown pre-selected and locked (read-only) in the workspace.
    default_locks = default_support_locks(student)

    # Any student present in the SEIS source is read-only. When the SEIS rows
    # name specific tests, only those tests show (SEIS-authoritative); when they
    # name no test (``No_Test``), the regular tests show but remain read-only.
    #
    # A student marked SPED (``sped`` = 'Y'/'1') is treated the same way even
    # when they have no SEIS rows: they keep their normal test assignments but
    # the workspace is read-only.
    student_in_seis = bool(student.ssid and fetch_seis_rows(student.ssid))
    is_sped = _is_sped_student(student)
    student_readonly = student_in_seis or is_sped
    effective_can_edit = can_edit and not student_readonly

    if request.method == 'POST' and not effective_can_edit:
        if student_in_seis:
            messages.error(
                request,
                "This student's supports are managed in SEIS and are read-only.",
            )
        elif is_sped:
            messages.error(
                request,
                "This student is marked SPED; supports are read-only.",
            )
        else:
            messages.error(
                request,
                "DESI is view-only for this school. You can review supports but cannot save or enter changes.",
            )
        return redirect(reverse('desi:assign_accommodations', args=[stu_annual_key]))

    # Pull active assessments (color-coded consistently per assessment). The
    # full list (including inactive) is kept so CAA tests can resolve their
    # CAASPP grade-rule source.
    all_assessments = list(Assessment.objects.prefetch_related(
        'criteria',
        'supported_options__accommodation__depends_on_option',
        'supported_options__accommodation__dependency_assessments',
        'supported_options__accommodation__resources',
    ).order_by('order', 'name', 'id'))
    assessments = [ast for ast in all_assessments if ast.is_active]
    for index, ast in enumerate(assessments):
        ast.card_color = ASSESSMENT_CARD_COLORS[index % len(ASSESSMENT_CARD_COLORS)]

    # Evaluate dynamic eligibility
    eligible_assessments = []
    failed_rules_map = {}
    for ast in assessments:
        eligible, failed_rules = check_criteria(
            build_effective_assessment_criteria(ast, all_assessments), student
        )
        failed_rules_map[ast.id] = failed_rules
        if eligible:
            eligible_assessments.append(ast)

    # Read-only SEIS settings already configured for this student.
    #
    # The SEIS source table is authoritative. The ``assessments`` JSON on each
    # ``desi_seis`` row lists the tests the student is assigned to; those tests
    # become read-only columns that show ONLY the SEIS supports, regardless of
    # the assessment's ``is_active`` flag, DESI eligibility criteria, or the
    # admin "SEIS display settings" selection. A student whose SEIS rows name
    # no specific test (``No_Test``) has no SEIS assignment and keeps the normal
    # editable test list.
    seis_option_map = {}
    seis_locked_accommodation_ids = set()
    seis_managed_assessments = []
    seis_assigned = []
    if student.ssid:
        seis_assigned = seis_assigned_assessments(student.ssid, all_assessments)
        # SEIS names the tests, but they must still respect the same grade
        # restrictions applied to non-SEIS test assignments.
        seis_assigned = filter_assessments_by_grade(seis_assigned, all_assessments, student)
        if seis_assigned:
            seis_managed_assessments = list(seis_assigned)
            raw_map, _ = build_seis_option_map(student.ssid, seis_assigned)
            seis_option_map = dict(raw_map)
            seis_locked_accommodation_ids = {acc_id for _ast_id, acc_id in seis_option_map}

            # Color code managed assessments (incl. inactive ones) so read-only
            # sections render with a stable accent.
            active_color = {
                ast.id: ast.card_color for ast in assessments if hasattr(ast, 'card_color')
            }
            for index, ast in enumerate(seis_managed_assessments):
                ast.card_color = active_color.get(
                    ast.id,
                    ASSESSMENT_CARD_COLORS[index % len(ASSESSMENT_CARD_COLORS)],
                )

    # SEIS is authoritative: when the student has SEIS-assigned tests, the
    # workspace shows only those read-only columns and nothing is editable.
    # Otherwise, the teacher gets the normal active + criteria-eligible tests.
    if seis_assigned:
        editable_assessments = []
    else:
        managed_ids = {ast.id for ast in seis_managed_assessments}
        editable_assessments = [
            ast for ast in eligible_assessments if ast.id not in managed_ids
        ]

    is_htmx = request.headers.get('HX-Request') == 'true' or request.META.get('HTTP_HX_REQUEST') == 'true'

    if request.method == 'POST':
        # 1. Update Student's global assigned AccommodationOptions
        selected_opt_ids = request.POST.getlist('student_options')
        selected_opt_ids = [int(x) for x in selected_opt_ids if x and str(x).isdigit()]
        selected_support_ids = [int(x) for x in request.POST.getlist('student_supports') if x and str(x).isdigit()]
        selected_options = list(
            AccommodationOption.objects.filter(id__in=selected_opt_ids)
            .select_related('accommodation')
            .prefetch_related('accommodation__dependency_assessments')
        )
        option_to_accommodation = {opt.id: opt.accommodation_id for opt in selected_options}

        dependency_rules = {}
        support_contexts = {}
        for ast in editable_assessments:
            for opt in ast.supported_options.all():
                support = opt.accommodation
                support_contexts.setdefault(support.id, set()).add(ast.id)
                if support.depends_on_option_id:
                    dependency_rules[support.id] = {
                        'trigger_option_id': support.depends_on_option_id,
                        'assessment_ids': set(support.dependency_assessments.values_list('id', flat=True)),
                    }

        for opt in selected_options:
            support = opt.accommodation
            if support.depends_on_option_id:
                dependency_rules[support.id] = {
                    'trigger_option_id': support.depends_on_option_id,
                    'assessment_ids': set(support.dependency_assessments.values_list('id', flat=True)),
                }

        selected_opt_ids = _apply_dependency_rules(
            selected_opt_ids,
            option_to_accommodation,
            support_contexts,
            dependency_rules,
        )
        rule_hidden_ids = hidden_support_ids(student) | hidden_from_student_list_ids()
        if rule_hidden_ids:
            selected_opt_ids = [
                opt_id for opt_id in selected_opt_ids
                if option_to_accommodation.get(opt_id) not in rule_hidden_ids
            ]
            selected_support_ids = [
                sid for sid in selected_support_ids
                if sid not in rule_hidden_ids
            ]
        # SEIS supports are read-only: their controls are disabled so they never
        # post. Keep any option previously stored under a SEIS-locked support so
        # an unrelated save does not silently erase it.
        if seis_locked_accommodation_ids:
            preserved_locked_opt_ids = set(
                student_acc.options
                .filter(accommodation_id__in=seis_locked_accommodation_ids)
                .values_list('id', flat=True)
            )
            selected_opt_ids = list(set(selected_opt_ids) | preserved_locked_opt_ids)
        # A fully SEIS-managed workspace is read-only: no support controls are
        # rendered, so nothing is posted. Preserve every existing selection
        # rather than clearing the student's stored DESI data.
        if not editable_assessments:
            selected_opt_ids = list(
                student_acc.options.values_list('id', flat=True)
            )
            selected_support_ids = list(
                student_acc.selected_accommodations.values_list('id', flat=True)
            )
        # Default-rule options are locked/disabled controls, so they never post.
        # Keep them selected, and keep option-less locked supports checked.
        if default_locks['option_ids']:
            selected_opt_ids = list(set(selected_opt_ids) | default_locks['option_ids'])
        if default_locks['direct_support_ids']:
            selected_support_ids = list(
                set(selected_support_ids) | default_locks['direct_support_ids']
            )
        student_acc.options.set(AccommodationOption.objects.filter(id__in=selected_opt_ids))
        student_acc.selected_accommodations.set(Accommodation.objects.filter(id__in=selected_support_ids))
        student_acc.updated_by = request.user
        student_acc.save()
        # Keep the student's support choices consistent across annual records.
        StudentAccommodation.objects.filter(
            student_annual_key__in=student_annual_keys
        ).exclude(pk=student_acc.pk).update(updated_by=request.user)
        for annual_record in StudentAccommodation.objects.filter(student_annual_key__in=student_annual_keys).exclude(pk=student_acc.pk):
            annual_record.options.set(selected_opt_ids)
            annual_record.selected_accommodations.set(selected_support_ids)

        # 2. Update Assessment completions status
        completed_ids_list = request.POST.getlist('completed_assessments')
        completed_ids = set(int(x) for x in completed_ids_list if x.isdigit())

        for ast in editable_assessments:
            is_comp = ast.id in completed_ids
            comp_record, _ = StudentAssessmentCompletion.objects.get_or_create(
                student_annual_key=stu_annual_key,
                assessment=ast
            )
            comp_record.is_completed = is_comp
            comp_record.updated_by = request.user
            comp_record.save()

        messages.success(request, f"Designated supports for {student.student_name} saved successfully.")

        if is_htmx:
            list_context = _get_student_list_context(request)
            context = _build_assign_accommodations_context(
                student,
                stu_annual_key,
                editable_assessments,
                assessments,
                failed_rules_map,
                selected_opt_ids,
                selected_support_ids,
                can_edit=effective_can_edit,
                seis_option_map=seis_option_map,
                seis_managed_assessments=seis_managed_assessments,
                default_locks=default_locks,
                seis_readonly=student_in_seis,
                sped_readonly=is_sped,
            )
            list_context.update(context)

            selected_student_row = None
            for list_student in list_context.get('page_obj', []):
                if getattr(list_student, 'stu_annual_key', None) == stu_annual_key:
                    selected_student_row = list_student
                    break

            row_fragment = ''
            if selected_student_row:
                row_context = {
                    'student': selected_student_row,
                    'selected_student_key': stu_annual_key,
                    'request': request,
                    'swap_oob': True,
                    'has_multiple_schools': list_context.get('has_multiple_schools', False),
                }
                row_fragment = render_to_string('desi/partials/student_list_item.html', row_context, request=request)

            workspace_html = render_to_string('desi/partials/workspace_form.html', context, request=request)
            return HttpResponse(f"{workspace_html}{row_fragment}")

        get_params = request.GET.urlencode()
        url = reverse('desi:assign_accommodations', args=[stu_annual_key])
        if get_params:
            url = f"{url}?{get_params}"
        return redirect(url)

    # GET logic: Group accommodations into Shared vs Test-Specific
    student_options = list(student_acc.options.all())
    selected_support_ids = set(student_acc.selected_accommodations.values_list('id', flat=True))
    option_to_accommodation = {opt.id: opt.accommodation_id for opt in student_options}
    dependency_rules = {}
    support_contexts = {}
    for ast in editable_assessments:
        for opt in ast.supported_options.all():
            support = opt.accommodation
            support_contexts.setdefault(support.id, set()).add(ast.id)
            if support.depends_on_option_id:
                dependency_rules[support.id] = {
                    'trigger_option_id': support.depends_on_option_id,
                    'assessment_ids': set(support.dependency_assessments.values_list('id', flat=True)),
                }

    student_option_ids = _apply_dependency_rules(
        [o.id for o in student_options],
        option_to_accommodation,
        support_contexts,
        dependency_rules,
    )
    # Keep stored options that belong to SEIS-managed (read-only) supports.
    if seis_locked_accommodation_ids:
        preserved_locked_opt_ids = set(
            student_acc.options
            .filter(accommodation_id__in=seis_locked_accommodation_ids)
            .values_list('id', flat=True)
        )
        student_option_ids = list(set(student_option_ids) | preserved_locked_opt_ids)
    # Default-rule options are shown pre-selected (and locked) in the workspace.
    if default_locks['option_ids']:
        student_option_ids = list(set(student_option_ids) | default_locks['option_ids'])
    selected_support_ids = set(selected_support_ids) | default_locks['direct_support_ids']
    if set(o.id for o in student_options) != student_option_ids:
        student_acc.options.set(AccommodationOption.objects.filter(id__in=student_option_ids))
        student_acc.updated_by = request.user
        student_acc.save()

    context = _build_assign_accommodations_context(
        student,
        stu_annual_key,
        editable_assessments,
        assessments,
        failed_rules_map,
        student_option_ids,
        selected_support_ids,
        can_edit=effective_can_edit,
        seis_option_map=seis_option_map,
        seis_managed_assessments=seis_managed_assessments,
        default_locks=default_locks,
        seis_readonly=student_in_seis,
        sped_readonly=is_sped,
    )

    if is_htmx:
        workspace_html = render_to_string('desi/partials/workspace_form.html', context, request=request)
        return HttpResponse(workspace_html)

    # Pull list context
    list_context = _get_student_list_context(request)
    list_context.update(context)
    return render(request, 'desi/student_list.html', list_context)
