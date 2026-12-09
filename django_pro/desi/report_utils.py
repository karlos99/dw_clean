"""
Aggregate DESI completion report for a school, used by the Testing Coordinator
page. Completion is recorded per assessment (StudentAssessmentCompletion); the
report shows, per assessment, how many eligible students are completed/pending.
"""


def build_school_report(school_state_id, school_year):
    """
    Return per-assessment completion summary and per-student status rows for a
    school/year.

    students: list of dicts {student, statuses: [{assessment, eligible, completed}]}
    pending_by_assessment: {assessment_id: [student, ...]} (eligible, not completed)
    """
    from desi.models import Assessment, StudentAssessmentCompletion
    from desi.views import check_criteria, build_effective_assessment_criteria
    from studata.models import CurrentStudent

    students = list(
        CurrentStudent.objects
        .filter(school_year=school_year, school_state_id=school_state_id)
        .order_by('student_name', 'stu_annual_key')
    )
    all_assessments = list(Assessment.objects.prefetch_related('criteria').order_by('name'))
    assessments = [a for a in all_assessments if a.is_active]

    student_keys = [s.stu_annual_key for s in students]
    completed_pairs = set()
    if student_keys and assessments:
        completed_pairs = {
            (rec.student_annual_key, rec.assessment_id)
            for rec in StudentAssessmentCompletion.objects.filter(
                student_annual_key__in=student_keys,
                assessment__in=assessments,
                is_completed=True,
            )
        }

    assessment_stats = {
        a.id: {'assessment': a, 'eligible': 0, 'completed': 0}
        for a in assessments
    }
    pending_by_assessment = {a.id: [] for a in assessments}

    student_statuses = []
    for student in students:
        statuses = []
        for assessment in assessments:
            eligible, _failed = check_criteria(
                build_effective_assessment_criteria(assessment, all_assessments), student
            )
            is_completed = (student.stu_annual_key, assessment.id) in completed_pairs
            statuses.append({
                'assessment': assessment,
                'eligible': eligible,
                'completed': is_completed,
            })
            if eligible:
                assessment_stats[assessment.id]['eligible'] += 1
                if is_completed:
                    assessment_stats[assessment.id]['completed'] += 1
                else:
                    pending_by_assessment[assessment.id].append(student)
        student_statuses.append({'student': student, 'statuses': statuses})

    summary = []
    for stat in assessment_stats.values():
        assessment = stat['assessment']
        eligible = stat['eligible']
        completed = stat['completed']
        summary.append({
            'assessment': assessment,
            'eligible': eligible,
            'completed': completed,
            'pending': eligible - completed,
            'percent': round((completed / eligible) * 100, 1) if eligible else None,
        })

    return {
        'school_state_id': school_state_id,
        'school_year': school_year,
        'assessments': assessments,
        'summary': summary,
        'students': student_statuses,
        'pending_by_assessment': pending_by_assessment,
        'total_students': len(students),
    }


def build_report_rows(report):
    """
    CSV-friendly per-student rows. Columns: SSID, Student, Grade, then one
    column per assessment with Completed / Pending / '' (not eligible).
    """
    rows = []
    assessments = report['assessments']
    for entry in report['students']:
        student = entry['student']
        status_by_id = {s['assessment'].id: s for s in entry['statuses']}
        row = {
            'ssid': student.ssid or '',
            'student_name': student.student_name or '',
            'grade': student.grade or '',
        }
        for assessment in assessments:
            status = status_by_id[assessment.id]
            if not status['eligible']:
                row[assessment.id] = ''
            else:
                row[assessment.id] = 'Completed' if status['completed'] else 'Pending'
        rows.append(row)
    return rows


def teacher_options_by_school(school_state_ids, school_year):
    """Map each school state id to sorted teacher names for that school/year."""
    from studata.models import CurrentStudent, Schedule

    school_state_ids = [sid for sid in school_state_ids if sid]
    if not school_state_ids or not school_year:
        return {sid: [] for sid in school_state_ids}

    key_to_school = dict(
        CurrentStudent.objects.filter(
            school_year=school_year,
            school_state_id__in=school_state_ids,
        ).values_list('stu_annual_key', 'school_state_id')
    )
    by_school = {sid: set() for sid in school_state_ids}
    if not key_to_school:
        return {sid: [] for sid in school_state_ids}

    for staff_name, stu_key in Schedule.objects.filter(
        school_year=school_year,
        stu_annual_key__in=key_to_school.keys(),
    ).values_list('staff_name', 'stu_annual_key'):
        name = (staff_name or '').strip()
        school_id = key_to_school.get(stu_key)
        if name and school_id:
            by_school.setdefault(school_id, set()).add(name)

    return {
        sid: sorted(names, key=str.casefold)
        for sid, names in by_school.items()
    }


def list_school_teachers(school_state_id, school_year):
    """Teacher names (from the schedule) with students in the school/year."""
    return teacher_options_by_school([school_state_id], school_year).get(school_state_id, [])


from collections import defaultdict

from django.db import DatabaseError, transaction

def schedule_roster_keys(school_year, school_state_id, staff_name, student_keys=None):
    """
    Student annual keys on a staff member's schedule for a school/year.

    Mirrors the roster a teacher sees in DESI (``User.get_accessible_student_keys``
    is schedule-based), so coordinator teacher filters and reports match the
    teacher's own count instead of the separately-maintained teacher-access view.
    """
    from studata.models import Schedule

    if not school_year or not staff_name:
        return []
    qs = Schedule.objects.filter(school_year=school_year, staff_name__iexact=staff_name)
    if school_state_id:
        qs = qs.filter(state_school_id=school_state_id)
    if student_keys is not None:
        qs = qs.filter(stu_annual_key__in=student_keys)
    return list(qs.values_list('stu_annual_key', flat=True).distinct())


def teachers_for_students(stu_annual_keys, school_year):
    """Map stu_annual_key -> sorted teacher names from the schedule table."""
    from studata.models import Schedule

    keys = [k for k in stu_annual_keys if k]
    if not keys:
        return {}

    by_key = defaultdict(set)
    try:
        with transaction.atomic():
            for staff_name, stu_key in Schedule.objects.filter(
                school_year=school_year,
                stu_annual_key__in=keys,
            ).values_list('staff_name', 'stu_annual_key'):
                name = (staff_name or '').strip()
                if name and stu_key:
                    by_key[stu_key].add(name)
    except DatabaseError:
        # In test environments or unmigrated views, table may not exist
        pass

    return {
        key: sorted(names, key=str.casefold)
        for key, names in by_key.items()
    }


def build_support_filter_groups():
    """
    Support filter dropdown: program (CAASPP / ELPAC), then section category (or
    legacy category), then support / option entries. Values are
    ``program:<TAG>``, ``o<option_id>`` or ``a<accommodation_id>``.
    """
    from desi.models import Accommodation, AccommodationCategory

    groups = [{
        'label': 'Program',
        'options': [
            {'value': 'program:CAASPP', 'label': 'CAASPP'},
            {'value': 'program:ELPAC', 'label': 'ELPAC'},
        ],
    }]
    seen_accommodation_ids = set()

    categories = list(AccommodationCategory.objects.order_by('order', 'name'))
    for category in categories:
        accommodations = list(
            Accommodation.objects.filter(section_category=category)
            .prefetch_related('options')
            .order_by('order', 'name')
        )
        options = []
        for acc in accommodations:
            seen_accommodation_ids.add(acc.id)
            opts = list(acc.options.all().order_by('name'))
            if opts:
                for opt in opts:
                    options.append({
                        'value': f'o{opt.id}',
                        'label': f'{acc.name} — {opt.name}',
                    })
            else:
                options.append({'value': f'a{acc.id}', 'label': acc.name})
        if options:
            groups.append({'label': category.name, 'options': options})

    uncategorized = (
        Accommodation.objects.filter(section_category__isnull=True)
        .prefetch_related('options')
        .order_by('category', 'order', 'name')
    )
    by_legacy_category = {}
    for acc in uncategorized:
        if acc.id in seen_accommodation_ids:
            continue
        seen_accommodation_ids.add(acc.id)
        label = (acc.category or '').strip() or 'Other'
        by_legacy_category.setdefault(label, []).append(acc)

    for cat_label in sorted(by_legacy_category.keys(), key=str.casefold):
        options = []
        for acc in by_legacy_category[cat_label]:
            opts = list(acc.options.all().order_by('name'))
            if opts:
                for opt in opts:
                    options.append({
                        'value': f'o{opt.id}',
                        'label': f'{acc.name} — {opt.name}',
                    })
            else:
                options.append({'value': f'a{acc.id}', 'label': acc.name})
        if options:
            groups.append({'label': cat_label, 'options': options})

    return groups


def parse_support_filter_value(raw_value):
    """
    Return (kind, id) for ``program:<TAG>`` / ``o123`` / ``a456``, or
    (None, None) if invalid.
    """
    raw = (raw_value or '').strip()
    if raw.lower().startswith('program:'):
        program = raw.split(':', 1)[1].strip().upper()
        if program:
            return ('program', program)
        return None, None
    if len(raw) < 2:
        return None, None
    prefix, id_part = raw[0], raw[1:]
    if prefix not in ('o', 'a') or not id_part.isdigit():
        return None, None
    return ('option', int(id_part)) if prefix == 'o' else ('accommodation', int(id_part))


def student_has_support_filter(record, seis_detail, filter_kind, filter_id):
    """Whether a student has the selected support/program (DESI entry and/or SEIS)."""
    if not filter_kind or filter_id is None:
        return True

    seis_detail = seis_detail or {}
    seis_option_ids = seis_detail.get('option_ids') or set()
    seis_acc_ids = seis_detail.get('accommodation_ids') or set()

    if filter_kind == 'program':
        tag = str(filter_id).strip().upper()
        if tag in (seis_detail.get('tags') or set()):
            return True
        if record:
            if record.options.filter(accommodation__tag__iexact=tag).exists():
                return True
            if record.selected_accommodations.filter(tag__iexact=tag).exists():
                return True
        return False

    if filter_kind == 'option':
        if filter_id in seis_option_ids:
            return True
        if record and record.options.filter(id=filter_id).exists():
            return True
        return False

    if filter_kind == 'accommodation':
        if filter_id in seis_acc_ids:
            return True
        if record:
            if record.selected_accommodations.filter(id=filter_id).exists():
                return True
            if record.options.filter(accommodation_id=filter_id).exists():
                return True
        return False

    return True


def active_entered_report_assessments():
    """Active assessments that have at least one supported option (report columns)."""
    from desi.models import Assessment

    assessments = list(
        Assessment.objects.filter(is_active=True)
        .prefetch_related('supported_options__accommodation')
        .order_by('order', 'name', 'id')
    )
    return [ast for ast in assessments if ast.supported_options.exists()]


def build_entered_support_report_filter_context():
    """
    Assessment-grouped support choices for the Entered Supports report filters.
    """
    groups = []
    for ast in active_entered_report_assessments():
        options = []
        seen_option_ids = set()
        accommodations_without_options = {}
        for opt in ast.supported_options.all().select_related('accommodation'):
            acc = opt.accommodation
            if opt.id not in seen_option_ids:
                seen_option_ids.add(opt.id)
                options.append({
                    'value': f'o{opt.id}',
                    'label': f'{acc.name} — {opt.name}',
                })
            accommodations_without_options[acc.id] = acc
        for acc in accommodations_without_options.values():
            if not acc.options.exists():
                options.append({
                    'value': f'a{acc.id}',
                    'label': acc.name,
                })
        groups.append({
            'assessment': ast,
            'assessment_id': ast.id,
            'label': f'{ast.name}' + (f' — {ast.subject}' if ast.subject else ''),
            'options': sorted(options, key=lambda o: o['label'].casefold()),
        })
    return groups


def parse_entered_support_report_filters(query_params, report_assessments):
    """
    Parse GET parameters for the assessment-grouped entered supports report.

    ``entered_assessments``: repeated assessment ids or ``all``.
    Per assessment ``a<id>_supports``: ``all`` or repeated ``o*`` / ``a*`` tokens.
  """
    available_ids = {ast.id for ast in report_assessments}
    id_by_ast = {ast.id: ast for ast in report_assessments}
    raw_assessments = query_params.getlist('entered_assessments')

    if not raw_assessments or raw_assessments == ['all'] or 'all' in raw_assessments:
        assessment_ids = [ast.id for ast in report_assessments]
    else:
        assessment_ids = []
        for raw in raw_assessments:
            if str(raw).isdigit():
                ast_id = int(raw)
                if ast_id in available_ids:
                    assessment_ids.append(ast_id)

    supports_by_assessment = {}
    for ast_id in assessment_ids:
        param = f'a{ast_id}_supports'
        vals = query_params.getlist(param)
        if 'all' in vals or not vals:
            supports_by_assessment[ast_id] = 'all'
            continue
        tokens = set()
        for raw in vals:
            kind, token_id = parse_support_filter_value(raw)
            if kind in ('option', 'accommodation'):
                tokens.add((kind, token_id))
        supports_by_assessment[ast_id] = tokens if tokens else 'all'

    column_assessments = [id_by_ast[i] for i in assessment_ids if i in id_by_ast]
    return column_assessments, supports_by_assessment


def _student_matches_entered_support_filter(supports_by_assessment_id, supports_filter):
    """True if the student has a selected support on at least one filtered assessment."""
    for ast_id, filter_spec in supports_filter.items():
        items = supports_by_assessment_id.get(ast_id) or []
        if filter_spec == 'all':
            if items:
                return True
            continue
        for item in items:
            if (item['kind'], item['id']) in filter_spec:
                return True
    return False


def _effective_support_items_for_assessment(
    student,
    assessment,
    all_assessments,
    record,
    default_locks,
    hidden_ids,
    seis_option_map,
):
    """
    Supports effectively selected for one student on one assessment (workspace/export rules).
    """
    from desi.views import build_effective_assessment_criteria, check_criteria

    eligible, _failed = check_criteria(
        build_effective_assessment_criteria(assessment, all_assessments),
        student,
    )
    if not eligible:
        return []

    selected_option_ids = set()
    direct_support_ids = set()
    if record:
        selected_option_ids.update(record.options.values_list('id', flat=True))
        direct_support_ids.update(record.selected_accommodations.values_list('id', flat=True))
    selected_option_ids.update(default_locks.get('option_ids') or set())
    direct_support_ids.update(default_locks.get('direct_support_ids') or set())

    for (ast_id, _acc_id), opt in (seis_option_map or {}).items():
        if ast_id == assessment.id:
            selected_option_ids.add(opt.id)

    supports = {}
    for opt in assessment.supported_options.all().select_related('accommodation'):
        acc = opt.accommodation
        if acc.id in hidden_ids:
            continue
        supports.setdefault(acc.id, {'support': acc, 'options': []})
        supports[acc.id]['options'].append(opt)

    items = []
    seen = set()
    for acc_id, entry in supports.items():
        support = entry['support']
        selected_opt = next((o for o in entry['options'] if o.id in selected_option_ids), None)
        if selected_opt:
            prefix = f'{support.name}: ' if support.name else ''
            label = f'{prefix}{selected_opt.name}'
            key = ('option', selected_opt.id)
        elif acc_id in direct_support_ids:
            label = support.name or ''
            key = ('accommodation', acc_id)
        else:
            continue
        label_key = label.casefold()
        if label_key in seen:
            continue
        seen.add(label_key)
        items.append({'kind': key[0], 'id': key[1], 'label': label})

    items.sort(key=lambda x: x['label'].casefold())
    return items


def build_entered_supports_report(
    school_state_id,
    school_year,
    teacher=None,
    *,
    column_assessments=None,
    supports_filter=None,
):
    """
    Per-student supports for the Support Admin Entered Supports report, grouped
    by assessment. Only students matching the assessment/support filter are
    included. Optionally scoped to a teacher's roster.
    """
    from desi.models import Assessment, StudentAccommodation
    from desi.seis_data import _filtered_seis_option_map
    from desi.views import (
        active_default_rules_by_support,
        batch_default_support_locks,
        hidden_from_student_list_ids,
        hidden_support_ids,
    )
    from studata.models import CurrentStudent

    report_assessments = list(column_assessments or active_entered_report_assessments())
    supports_filter = supports_filter or {
        ast.id: 'all' for ast in report_assessments
    }

    empty = {
        'students': [],
        'rows': [],
        'total': 0,
        'assessments': report_assessments,
    }

    students_qs = CurrentStudent.objects.filter(
        school_year=school_year,
        school_state_id=school_state_id,
    ).order_by('student_name', 'stu_annual_key')

    if teacher:
        roster_keys = set(
            schedule_roster_keys(
                school_year, school_state_id, teacher,
                students_qs.values('stu_annual_key'),
            )
        )
        if not roster_keys:
            return empty
        students_qs = students_qs.filter(stu_annual_key__in=roster_keys)

    students = list(students_qs)
    keys = [s.stu_annual_key for s in students]
    teacher_map = teachers_for_students(keys, school_year)

    records = {
        rec.student_annual_key: rec
        for rec in StudentAccommodation.objects.filter(student_annual_key__in=keys)
        .select_related('updated_by')
        .prefetch_related(
            'options__accommodation',
            'selected_accommodations',
        )
    }

    all_assessments = list(Assessment.objects.prefetch_related('criteria', 'supported_options'))
    default_rules_by_support = active_default_rules_by_support()
    default_locks_by_key = batch_default_support_locks(students, default_rules_by_support)
    list_hidden_from_list = hidden_from_student_list_ids()

    rows = []
    for student in students:
        record = records.get(student.stu_annual_key)
        default_locks = default_locks_by_key.get(student.stu_annual_key, {})
        hidden_ids = hidden_support_ids(student) | list_hidden_from_list
        seis_option_map = _filtered_seis_option_map(student)

        supports_by_assessment_id = {}
        for assessment in report_assessments:
            items = _effective_support_items_for_assessment(
                student,
                assessment,
                all_assessments,
                record,
                default_locks,
                hidden_ids,
                seis_option_map,
            )
            supports_by_assessment_id[assessment.id] = items

        if not _student_matches_entered_support_filter(
            supports_by_assessment_id,
            supports_filter,
        ):
            continue

        updater = record.updated_by if record else None
        teacher_names = teacher_map.get(student.stu_annual_key, [])
        rows.append({
            'stu_annual_key': student.stu_annual_key,
            'ssid': student.ssid or '',
            'student_name': student.student_name or '',
            'grade': student.grade or '',
            'teachers': ', '.join(teacher_names),
            'supports_by_assessment_id': supports_by_assessment_id,
            'updated_by': (updater.name or updater.email) if updater else '',
            'updated_at': (
                record.updated_at.strftime('%Y-%m-%d %H:%M')
                if record and record.updated_at else ''
            ),
        })

    return {
        'students': students,
        'rows': rows,
        'total': len(rows),
        'assessments': report_assessments,
    }
