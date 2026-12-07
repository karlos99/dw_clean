from django.conf import settings
from django.shortcuts import render, redirect
from django.contrib import messages
from django.db import connection
from django.core.cache import cache
from dataexploration.models import SavedQuery
import json


# Create your views here.
def index(request):
    if request.user.is_authenticated:
        from landing.utils import get_project_config
        cfg = get_project_config()
        home_charts_enabled = bool(getattr(cfg, 'enable_home_charts', True))

        HOME_PAGE_WIDTH_CLASSES = {
            'standard': 'max-w-7xl',
            'wide': 'max-w-screen-2xl',
            'extra_wide': 'max-w-[1800px]',
            'full': 'max-w-full',
        }
        home_page_width = getattr(cfg, 'home_page_width', 'standard') or 'standard'
        home_page_width_class = HOME_PAGE_WIDTH_CLASSES.get(home_page_width, 'max-w-7xl')

        home_dashboard_json = 'null'
        home_slots_json = '[]'
        slots = []
        home_max_charts = 0
        home_forced_chart_ids = []
        active_school = getattr(request.user, 'active_school', None)
        active_school_id = active_school.state_id if active_school else ''
        if home_charts_enabled:
            # Sync system-forced charts so they appear (and render) server-side,
            # just like charts the user added themselves.
            from dataviz.views.api.dashboard_api import sync_home_dashboard
            home_dashboard, home_cfg = sync_home_dashboard(request.user)
            home_max_charts = int(getattr(home_cfg, 'home_max_charts', 0) or 0)
            home_forced_chart_ids = [int(c) for c in (home_cfg.home_forced_charts or [])]
            slots = list(home_dashboard.chart_slots.select_related('chart').order_by('position'))

            # Hybrid SSR + Async Fallback: check Redis in one MGET so warm home
            # charts render inline with 0ms paint, while cold cache misses render
            # shimmer skeletons immediately (never blocking `/` TTFB on ClickHouse)
            # and load asynchronously via /dataviz/api/charts/batch-render/.
            from clickhouse_utils.client import get_analytics_sync_version
            from dataviz.views.api.chart_api import (
                build_chart_render_cache_key, _chart_data_scope,
            )

            sync_version = get_analytics_sync_version()
            _, scope_suffix = _chart_data_scope(request)
            slot_cache_keys = {}

            for slot in slots:
                slot.rendered_html = ''
                slot.render_error = None
                slot.needs_async_load = False
                if slot.chart:
                    parts = [p.strip() for p in (slot.chart.name or '').replace('\\', '/').split('/') if p.strip()]
                    if len(parts) > 1:
                        slot.chart_last_directory = parts[-2]
                        slot.chart_display_name = parts[-1]
                        slot.chart_short_location = f"{parts[-2]} / {parts[-1]}"
                    else:
                        slot.chart_last_directory = ""
                        slot.chart_display_name = parts[0] if parts else slot.chart.name
                        slot.chart_short_location = slot.chart.name
                    if slot.element_type == 'chart':
                        rkey, _, _, _, _, _ = build_chart_render_cache_key(
                            slot.chart, {},
                            is_embed=True,
                            sync_version=sync_version,
                            scope_suffix=scope_suffix,
                            school_id=active_school_id,
                        )
                        slot_cache_keys[slot.pk] = rkey
                else:
                    slot.chart_last_directory = ""
                    slot.chart_display_name = "Chart"
                    slot.chart_short_location = "Chart"

            warm_html_map = cache.get_many(list(slot_cache_keys.values())) if slot_cache_keys else {}
            for slot in slots:
                if slot.pk in slot_cache_keys:
                    cached_html = warm_html_map.get(slot_cache_keys[slot.pk])
                    if cached_html is not None:
                        slot.rendered_html = cached_html
                    else:
                        slot.needs_async_load = True

            home_dashboard_json = json.dumps(home_dashboard.to_dict())
            home_slots_json = json.dumps([s.to_dict() for s in slots])

        # Schools the user can filter home charts by
        from dataexploration.utils import is_unrestricted
        from studata.models import School as StudataSchool

        if is_unrestricted(request.user):
            user_schools = list(
                StudataSchool.objects
                .order_by('school_name')
                .values('state_id', 'school_name', 'short_name')
            )
            school_count = len(user_schools)
        else:
            user_school_ids = request.user.schools if isinstance(request.user.schools, list) else []
            user_schools = []
            if user_school_ids:
                user_schools = list(
                    StudataSchool.objects
                    .filter(state_id__in=user_school_ids)
                    .order_by('school_name')
                    .values('state_id', 'school_name', 'short_name')
                )
            school_count = len(user_school_ids)

        # Hide already-placed charts (incl. forced) from the dock so users only
        # see charts they can actually add.
        dock_charts = None
        if home_charts_enabled:
            try:
                from users.context_processors import _user_charts
                placed_ids = {s.chart_id for s in slots if s.chart_id}
                raw_charts = [c for c in _user_charts() if c['id'] not in placed_ids]
                dock_charts = []
                for c in raw_charts:
                    chart_item = dict(c)
                    name = chart_item.get('name') or ''
                    parts = [p.strip() for p in name.replace('\\', '/').split('/') if p.strip()]
                    if len(parts) > 1:
                        chart_item['last_directory'] = parts[-2]
                        chart_item['display_name'] = parts[-1]
                        chart_item['short_location'] = f"{parts[-2]} / {parts[-1]}"
                    else:
                        chart_item['last_directory'] = ""
                        chart_item['display_name'] = parts[0] if parts else name
                        chart_item['short_location'] = name
                    dock_charts.append(chart_item)
            except Exception:
                dock_charts = None

        context = {
            'saved_queries': SavedQuery.objects.filter(owner=request.user).order_by('-updated_at')[:5],
            'shared_queries': SavedQuery.objects.filter(shares__shared_with=request.user).order_by('-updated_at')[:5],
            'school_count': school_count,
            'home_charts_enabled': home_charts_enabled,
            'home_dashboard_json': home_dashboard_json,
            'home_slots_json': home_slots_json,
            'home_slots': slots,
            'home_max_charts': home_max_charts,
            'home_forced_chart_ids': home_forced_chart_ids,
            'home_forced_chart_ids_json': json.dumps(home_forced_chart_ids),
            'home_show_chart_location': bool(getattr(cfg, 'home_show_chart_location', True)),
            'home_page_width': home_page_width,
            'home_page_width_class': home_page_width_class,
            'user_schools': user_schools,
            'active_school_id': active_school_id,
            'active_school_name': active_school.school_name if active_school else '',
        }
        if dock_charts is not None:
            context['user_charts'] = dock_charts
        return render(request, 'landing_dashboard.html', context)

    return render(request, 'landing.html')


def project_settings(request):
    """Project-admin-only: configure default school year and column settings."""
    from dataviz.views.mixins import is_project_admin

    if not request.user.is_authenticated or not is_project_admin(request.user):
        return redirect('landing:index')

    import json as _json
    from landing.models import ProjectConfig
    from dataexploration.constants import COLUMN_DEFINITIONS, COLUMN_CATEGORIES, DEFAULT_COLUMNS
    from dataexploration.catalog_columns import merge_course_program_columns

    cfg = ProjectConfig.get()

    # Fetch available school years from DB for the dropdown
    school_years = cache.get('dataexp:school_years')
    if not school_years:
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT DISTINCT school_year FROM current_student "
                    "WHERE school_year IS NOT NULL ORDER BY school_year DESC"
                )
                school_years = [row[0] for row in cursor.fetchall()]
                cache.set('dataexp:school_years', school_years, 3600)
        except Exception:
            school_years = []

    if request.method == 'POST':
        default_sy = request.POST.get('default_school_year', '').strip()

        raw_default_cols = request.POST.get('default_columns_json', '')
        raw_enabled_cols = request.POST.get('enabled_columns_json', '')
        enabled_tables = request.POST.getlist('enabled_dataset_tables')

        try:
            default_columns = _json.loads(raw_default_cols) if raw_default_cols.strip() else None
        except (ValueError, TypeError):
            default_columns = None

        try:
            enabled_columns = _json.loads(raw_enabled_cols) if raw_enabled_cols.strip() else None
        except (ValueError, TypeError):
            enabled_columns = None

        cfg.default_school_year = default_sy
        cfg.default_columns = default_columns if default_columns else None
        cfg.enabled_columns = enabled_columns if enabled_columns else None
        cfg.enabled_dataset_tables = enabled_tables if enabled_tables else None
        cfg.enable_home_charts = request.POST.get('enable_home_charts') == 'on'
        home_page_width = request.POST.get('home_page_width', 'standard')
        if home_page_width in ('standard', 'wide', 'extra_wide', 'full'):
            cfg.home_page_width = home_page_width
        cfg.home_show_chart_location = request.POST.get('home_show_chart_location') == 'on'
        cfg.disabled_school_years = request.POST.getlist('disabled_school_years')

        from ca_dash.config_helpers import discover_reporting_years_in_data

        ca_dash_all_years = discover_reporting_years_in_data()
        ca_selected = []
        for raw_y in request.POST.getlist('ca_dash_enabled_reporting_years'):
            try:
                ca_selected.append(int(raw_y))
            except (TypeError, ValueError):
                continue
        ca_selected = sorted({y for y in ca_selected if y in ca_dash_all_years})
        if not ca_selected or set(ca_selected) >= set(ca_dash_all_years):
            cfg.ca_dash_enabled_reporting_years = []
        else:
            cfg.ca_dash_enabled_reporting_years = ca_selected

        cfg.ca_dash_district_cds = request.POST.get('ca_dash_district_cds', '').strip()
        cfg.ca_dash_district_short_name = request.POST.get('ca_dash_district_short_name', '').strip()
        cfg.ca_dash_district_full_name = request.POST.get('ca_dash_district_full_name', '').strip()

        raw_forced = request.POST.get('home_forced_charts_json', '')
        try:
            forced = _json.loads(raw_forced) if raw_forced.strip() else []
        except (ValueError, TypeError):
            forced = []
        cfg.home_forced_charts = [int(c) for c in forced if str(c).strip()]
        try:
            cfg.home_max_charts = max(0, int(request.POST.get('home_max_charts') or 0))
        except (TypeError, ValueError):
            cfg.home_max_charts = 0
        cfg.enable_course_program_columns = request.POST.get('enable_course_program_columns') == 'on'

        # Student summary access rules (Option 1: Explicit Access Policies)
        raw_access_rules = request.POST.get('summary_access_rules_json', '')
        try:
            access_rules = _json.loads(raw_access_rules) if raw_access_rules.strip() else {}
        except (ValueError, TypeError):
            access_rules = {}

        if isinstance(access_rules, dict) and access_rules:
            # Clean roles and emails for each module
            cleaned_rules = {}
            for key in ('tests', 'grades', 'diploma', 'ag', 'on_track', 'cte', 'behavior', 'attendance', 'recognition', 'flags'):
                r = access_rules.get(key)
                if isinstance(r, dict):
                    mode = r.get('mode', 'all')
                    if mode not in ('all', 'restricted', 'disabled'):
                        mode = 'all'
                    roles = [str(role).strip() for role in r.get('roles', []) if str(role).strip()]
                    emails = [str(em).strip().lower() for em in r.get('emails', []) if str(em).strip()]
                    cleaned_rules[key] = {
                        'mode': mode,
                        'roles': roles,
                        'emails': emails,
                    }
            cfg.summary_access_rules = cleaned_rules
        else:
            cfg.summary_access_rules = {}

        # Keep legacy boolean fields synchronized
        from landing.utils import SUMMARY_SECTION_FIELDS
        for key, field in SUMMARY_SECTION_FIELDS.items():
            rule = cfg.summary_access_rules.get(key) if cfg.summary_access_rules else None
            if rule and isinstance(rule, dict) and 'mode' in rule:
                setattr(cfg, field, rule.get('mode') != 'disabled')
            else:
                setattr(cfg, field, request.POST.get(field) == 'on')

        # Diploma on-track expected credits per subject per grade
        from dataexploration.view_modules.student_data_utils import DIPLOMA_ON_TRACK_SUBJECTS
        expected_credits = {}
        for index, subject in enumerate(DIPLOMA_ON_TRACK_SUBJECTS):
            years = []
            for year in range(4):
                raw = request.POST.get(f'de_{index}_{year}')
                try:
                    years.append(max(0, int(round(float(raw)))))
                except (TypeError, ValueError):
                    years.append(0)
            expected_credits[subject] = years
        cfg.diploma_expected_credits = expected_credits or None

        # Inactivity logout: blank minutes falls back to IDLE_SESSION_TIMEOUT_SECONDS.
        raw_idle_minutes = (request.POST.get('idle_logout_timeout_minutes') or '').strip()
        try:
            idle_minutes = int(raw_idle_minutes)
        except (TypeError, ValueError):
            idle_minutes = None
        cfg.idle_logout_timeout_minutes = (
            idle_minutes if idle_minutes and idle_minutes > 0 else None
        )

        from users.models import Role
        valid_roles = set(Role.objects.values_list('name', flat=True))
        cfg.idle_logout_excluded_roles = [
            role for role in request.POST.getlist('idle_logout_excluded_roles')
            if role in valid_roles
        ]

        cfg.updated_by = request.user
        cfg.save()

        messages.success(request, 'Project settings saved.')
        return redirect('landing:project_settings')

    active_default = cfg.default_columns or DEFAULT_COLUMNS
    active_enabled = cfg.enabled_columns  # None = all enabled
    settings_defs, settings_cats = merge_course_program_columns(COLUMN_DEFINITIONS, COLUMN_CATEGORIES)
    all_col_keys = list(settings_defs.keys())

    from dataviz.utils.compiler import dataset_table_choices
    TABLE_CHOICES = dataset_table_choices()

    from dataviz.models import SavedChart
    chart_choices = list(
        SavedChart.objects.order_by('name').values('id', 'name', 'chart_type', 'is_user_menu')
    )
    home_forced = [int(c) for c in (cfg.home_forced_charts or [])]

    from dataexploration.view_modules.student_data_utils import (
        DIPLOMA_ON_TRACK_SUBJECTS, default_diploma_expected_credits,
    )
    _expected_defaults = default_diploma_expected_credits()
    _expected_configured = cfg.diploma_expected_credits or {}
    diploma_expected_rows = []
    for index, subject in enumerate(DIPLOMA_ON_TRACK_SUBJECTS):
        years = _expected_configured.get(subject) or _expected_defaults.get(subject) or [0, 0, 0, 0]
        years = (list(years) + [0, 0, 0, 0])[:4]
        row_years = []
        for value in years:
            try:
                row_years.append(max(0, int(round(float(value)))))
            except (TypeError, ValueError):
                row_years.append(0)
        diploma_expected_rows.append({'index': index, 'subject': subject, 'years': row_years})

    from users.models import Role
    available_roles = list(Role.objects.values_list('name', flat=True).order_by('name'))

    MODULE_INFO = [
        ('tests', 'Tests', 'Assessment records (state tests, SAT, AP, …).', 'Content tabs'),
        ('grades', 'Grades', 'Course grades / marks by year and semester.', 'Content tabs'),
        ('diploma', 'Diploma', 'DSUSD diploma requirements and progress.', 'Content tabs'),
        ('ag', 'UC/CSU A-G', 'A-G course requirements.', 'Content tabs'),
        ('on_track', 'On Track', 'Grade-level A-G and diploma progress benchmarks (grades 9–11).', 'Content tabs'),
        ('cte', 'CTE Pathways', 'Career & technical education pathways.', 'Content tabs'),
        ('behavior', 'Behavior', 'Discipline incidents (major/minor) by school year.', 'Content tabs'),
        ('attendance', 'Attendance', 'Absences by type and tardies by school year.', 'Content tabs'),
        ('recognition', 'Academic recognition', 'Summa / Magna / Cum Laude badge from unweighted GPA.', 'Header indicators'),
        ('flags', 'Support flags', 'SPED, 504, ELL, GATE, foster, homeless, … badges.', 'Header indicators'),
    ]

    configured_rules = cfg.summary_access_rules or {}
    summary_modules = []
    summary_rules_data = {}

    for key, label, help_text, group in MODULE_INFO:
        rule = configured_rules.get(key)
        if isinstance(rule, dict) and 'mode' in rule:
            mode = rule.get('mode', 'all')
            roles = rule.get('roles', [])
            emails = rule.get('emails', [])
        else:
            legacy_val = getattr(cfg, f'summary_show_{key}', True)
            mode = 'all' if legacy_val else 'disabled'
            roles = []
            emails = []

        summary_rules_data[key] = {
            'mode': mode,
            'roles': roles,
            'emails': emails,
        }
        summary_modules.append({
            'key': key,
            'label': label,
            'help': help_text,
            'group': group,
        })

    from ca_dash.config_helpers import discover_reporting_years_in_data

    ca_dash_data_years = discover_reporting_years_in_data()
    ca_dash_enabled_years = [int(y) for y in (cfg.ca_dash_enabled_reporting_years or [])]
    ca_dash_all_reporting_years_enabled = not ca_dash_enabled_years

    context = {
        'cfg': cfg,
        'school_years': school_years,
        'ca_dash_data_years': ca_dash_data_years,
        'ca_dash_enabled_years': ca_dash_enabled_years,
        'ca_dash_all_reporting_years_enabled': ca_dash_all_reporting_years_enabled,
        'column_definitions': settings_defs,
        'column_categories': settings_cats,
        'enable_course_program_columns': cfg.enable_course_program_columns,
        # JSON-safe strings for use in <script> blocks
        'active_default_columns_json': _json.dumps(active_default),
        'active_enabled_columns_json': _json.dumps(active_enabled),
        'all_column_keys_json':        _json.dumps(all_col_keys),
        'column_labels_json':          _json.dumps(settings_defs),
        'dataset_tables':              TABLE_CHOICES,
        'enabled_dataset_tables':      cfg.enabled_dataset_tables or [],
        'enable_home_charts':          cfg.enable_home_charts,
        'home_page_width':             getattr(cfg, 'home_page_width', 'standard') or 'standard',
        'home_show_chart_location':    bool(getattr(cfg, 'home_show_chart_location', True)),
        'disabled_school_years':       [str(sy) for sy in (cfg.disabled_school_years or [])],
        'chart_choices':               chart_choices,
        'chart_choices_json':          _json.dumps(chart_choices),
        'home_forced_charts':          home_forced,
        'home_forced_charts_json':     _json.dumps(home_forced),
        'home_max_charts':             int(cfg.home_max_charts or 0),
        'summary_modules':             summary_modules,
        'summary_access_rules_json':   _json.dumps(summary_rules_data),
        'available_roles':             available_roles,
        'available_roles_json':        _json.dumps(available_roles),
        'diploma_expected_rows':       diploma_expected_rows,
        'idle_logout_timeout_minutes': cfg.idle_logout_timeout_minutes,
        'idle_logout_excluded_roles':  [str(r) for r in (cfg.idle_logout_excluded_roles or [])],
        'idle_session_default_minutes': max(
            1, round(getattr(settings, 'IDLE_SESSION_TIMEOUT_SECONDS', 300) / 60)
        ),
    }
    return render(request, 'landing/project_settings.html', context)


