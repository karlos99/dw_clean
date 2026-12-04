"""Visual Dataset views: list, canvas builder, save, delete, preview API."""
import csv
import io
import json
import logging
from collections import defaultdict

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse, HttpResponseForbidden
from django.shortcuts import render, redirect
from django.views.decorators.http import require_POST, require_GET
from django.views.generic import TemplateView
from django.db import connection

from dataviz.models import Dataset, DataVizDatasetFolder, SavedChart, DataVizPageSection
from dataviz.utils.dataset_folders import all_dataset_folder_paths, folder_contents_q
from dataviz.utils.page_publish import build_page_tree, folder_path_from_url, collect_folder_paths
from dataviz.utils.compiler import (
    compile_dataset_to_sql, execute_compiled_query,
    generate_column_aliases, apply_column_aliases,
    is_allowed_dataset_column,
)
from dataviz.utils.data_loader import execute_sql_dataset
from dataexploration.column_utils import export_cell
from .mixins import ProjectAdminMixin, is_project_admin

logger = logging.getLogger(__name__)

FORBIDDEN = HttpResponseForbidden('Project Admins only.')


def _is_sql_dataset(data: dict | None = None, dataset: Dataset | None = None) -> bool:
    if data is not None:
        return (data.get('source_type') or Dataset.SOURCE_VISUAL) == Dataset.SOURCE_SQL
    if dataset is not None:
        return (getattr(dataset, 'source_type', None) or Dataset.SOURCE_VISUAL) == Dataset.SOURCE_SQL
    return False


def _apply_sql_dataset_fields(ds: Dataset, data: dict) -> str | None:
    """Populate *ds* from a SQL-mode save payload. Returns an error string or None."""
    source_sql = (data.get('source_sql') or '').strip()
    if not source_sql:
        return 'SQL query is required for custom SQL datasets.'

    columns = data.get('columns') or []
    if not columns:
        preview = execute_sql_dataset(source_sql, limit=1)
        if preview.get('error'):
            return preview['error']
        columns = preview.get('columns') or []
    if not columns:
        return 'SQL query returned no columns.'

    ds.source_type = Dataset.SOURCE_SQL
    ds.source_sql = source_sql
    ds.base_table = '_sql'
    ds.distinct = False
    ds.joins = []
    ds.filters = []
    ds.status_filter = []
    ds.order_by = []
    ds.columns = columns
    user_mappings = data.get('column_mappings', {}) or {}
    ds.column_mappings = generate_column_aliases(columns, user_mappings)
    ds.sql_preview = source_sql
    return None


def _populate_visual_dataset_fields(ds: Dataset, data: dict) -> str | None:
    base_table = data.get('base_table')
    columns = data.get('columns', [])
    if not base_table or not columns:
        return 'Missing required fields (Name, Base Table, Columns)'

    ds.source_type = Dataset.SOURCE_VISUAL
    ds.source_sql = ''
    ds.base_table = base_table
    ds.distinct = data.get('distinct', True)
    ds.joins = data.get('joins', [])
    ds.filters = data.get('filters', [])
    ds.status_filter = data.get('status_filter', []) or []
    ds.columns = columns
    ds.order_by = data.get('order_by', [])
    user_mappings = data.get('column_mappings', {}) or {}
    ds.column_mappings = generate_column_aliases(columns, user_mappings)
    from dataviz.utils.status_filter import dataset_status_value
    sql, _params = compile_dataset_to_sql(ds, user=None, status_filter=dataset_status_value(ds))
    ds.sql_preview = sql
    return None


def _attach_dataset_usage(datasets):
    """Annotate datasets with charts/pages that reference them."""
    dataset_ids = [ds.pk for ds in datasets]
    if not dataset_ids:
        return
    
    charts_using_ds = SavedChart.objects.filter(
        source_type=SavedChart.SOURCE_DATASET,
        source_id__in=dataset_ids
    ).values('id', 'name', 'source_id')
    
    ds_charts = defaultdict(list)
    chart_id_to_ds = {}
    for c in charts_using_ds:
        ds_charts[c['source_id']].append({'id': c['id'], 'name': c['name']})
        chart_id_to_ds[c['id']] = c['source_id']
        
    chart_ids = [c['id'] for c in charts_using_ds]
    sections = DataVizPageSection.objects.filter(
        element_type=DataVizPageSection.TYPE_CHART,
        chart_id__in=chart_ids
    ).select_related('page')
    
    ds_pages = defaultdict(dict)
    for s in sections:
        if s.chart_id in chart_id_to_ds:
            ds_id = chart_id_to_ds[s.chart_id]
            ds_pages[ds_id][s.page.id] = {'id': s.page.id, 'title': s.page.title, 'slug': s.page.slug}
            
    for ds in datasets:
        ds.usage_charts = ds_charts.get(ds.pk, [])
        ds.usage_pages = list(ds_pages.get(ds.pk, {}).values())


@login_required
def dataset_index(request):
    """List visual datasets in a folder tree."""
    if not is_project_admin(request.user):
        return HttpResponseForbidden('Project Admins only.')

    current_path = request.GET.get('folder', '').strip().strip('/')

    datasets_qs = Dataset.objects.all().order_by('-updated_at')[:500]
    datasets_all = list(datasets_qs)
    extra_paths = list(DataVizDatasetFolder.objects.values_list('path', flat=True))
    root = build_page_tree(datasets_all, extra_folder_paths=extra_paths)

    path_parts = [p for p in current_path.split('/') if p]
    display_curr = root
    breadcrumbs = []
    running_path = []
    for part in path_parts:
        if part in display_curr['folders']:
            running_path.append(part)
            display_curr = display_curr['folders'][part]
            breadcrumbs.append({'name': part, 'path': '/'.join(running_path)})
        else:
            display_curr = root
            breadcrumbs = []
            current_path = ''
            break

    folder_datasets = list(display_curr['pages'])
    _attach_dataset_usage(folder_datasets)

    parent_folder = folder_path_from_url(current_path)
    subfolder_items = []
    for name in sorted(display_curr['folders'].keys()):
        full_path = f"{parent_folder} / {name}".strip(' / ') if parent_folder else name
        url_path = f"{current_path}/{name}" if current_path else name
        ds_count = Dataset.objects.filter(folder_contents_q('folder', full_path)).count()
        subfolder_items.append({
            'name': name,
            'full_path': full_path,
            'url_path': url_path,
            'dataset_count': ds_count,
        })

    all_folders = sorted(set(collect_folder_paths(root)) | set(all_dataset_folder_paths()))

    def _folder_qs():
        return f'?folder={current_path}' if current_path else ''

    return render(request, 'dataviz/datasets/index.html', {
        'datasets': folder_datasets,
        'subfolder_items': subfolder_items,
        'all_folders': all_folders,
        'all_folders_json': json.dumps(all_folders),
        'current_path': current_path,
        'current_folder_label': parent_folder,
        'breadcrumbs': breadcrumbs,
        'folder_query': _folder_qs(),
        'total_count': len(datasets_all),
    })


class DatasetBuilderView(ProjectAdminMixin, TemplateView):
    """Create or edit a visual dataset with the join canvas."""
    template_name = 'dataviz/datasets/builder.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        dataset_id = self.kwargs.get('dataset_id')

        existing_dataset = None
        if dataset_id:
            from django.shortcuts import get_object_or_404
            existing_dataset = get_object_or_404(Dataset, pk=dataset_id)

        # Schema metadata for the frontend column/table pickers
        from django.core.cache import cache
        from dataviz.utils.compiler import get_allowed_dataset_tables, get_columns_for_table
        from dataexploration.constants import COLUMN_DEFINITIONS, COLUMN_CATEGORIES

        allowed_tables = get_allowed_dataset_tables(for_dataset_builder=True)
        tables = sorted(list(allowed_tables.keys()))

        try:
            schema_json = cache.get('dataviz:schema_json')
        except Exception:
            schema_json = None

        if schema_json is None:
            schema_json = {table: sorted(list(get_columns_for_table(table))) for table in tables}
            try:
                cache.set('dataviz:schema_json', schema_json, 3600)
            except Exception:
                pass

        from dataexploration.view_modules.column_management import known_add_data_json_paths
        if isinstance(schema_json, dict) and 'current_student' in schema_json:
            cs_cols = set(schema_json['current_student'])
            cs_cols.update(known_add_data_json_paths())
            schema_json['current_student'] = sorted(cs_cols)

        # Build a flat list of explorer column options grouped by category
        explorer_groups = [
            {
                'title': cat['title'],
                'columns': [
                    {'key': k, 'label': COLUMN_DEFINITIONS.get(k, k)}
                    for k in cat['columns']
                    if k in COLUMN_DEFINITIONS
                ],
            }
            for cat in COLUMN_CATEGORIES.values()
        ]

        # Add dynamic assessment columns (test_* and mark_*)
        try:
            from dataexploration.column_utils import get_test_columns, get_mark_columns

            test_cols = get_test_columns()
            for year in sorted(test_cols.keys(), reverse=True):
                for assessment_name, assess_data in sorted(test_cols[year].items()):
                    cols = []
                    windows = assess_data.get('windows', {})
                    for window_name, subjects in sorted(windows.items()):
                        for testing_name, metrics in sorted(subjects.items()):
                            ss_key = metrics.get('SS')
                            pl_key = metrics.get('PL')
                            label_prefix = f"{testing_name} {window_name}".strip() if window_name else testing_name
                            if ss_key:
                                cols.append({'key': ss_key, 'label': f"{label_prefix} SS"})
                            if pl_key:
                                cols.append({'key': pl_key, 'label': f"{label_prefix} PL"})
                    add_info = assess_data.get('additional_info', {})
                    for window_name, subjects in sorted(add_info.items()):
                        for testing_name, entries in sorted(subjects.items()):
                            for entry in (entries or []):
                                cols.append({'key': entry['key'], 'label': entry['label']})
                    if cols:
                        explorer_groups.append({'title': f"{assessment_name} ({year})", 'columns': cols})

            mark_cols = get_mark_columns()
            # Marks can be very numerous; include only the most recent year, capped at 500.
            recent_mark_years = sorted(mark_cols.keys(), reverse=True)[:1]
            for year in recent_mark_years:
                cols = []
                for subject, courses in sorted(mark_cols[year].items()):
                    for course, periods in sorted(courses.items()):
                        for period, key in sorted(periods.items()):
                            cols.append({'key': key, 'label': f"{course} ({subject}) {period}"})
                            if len(cols) >= 500:
                                break
                        if len(cols) >= 500:
                            break
                    if len(cols) >= 500:
                        break
                if cols:
                    explorer_groups.append({'title': f"Marks ({year})", 'columns': cols})
        except Exception:
            logger.exception("Failed to load assessment columns for dataset builder")

        initial_folder = ''
        if existing_dataset:
            initial_folder = existing_dataset.folder or ''
        else:
            from dataviz.utils.page_publish import folder_path_from_url
            initial_folder = folder_path_from_url(self.request.GET.get('folder', '').strip())

        context.update({
            'dataset': existing_dataset,
            'initial_folder': initial_folder,
            'schema_json': json.dumps(schema_json),
            'tables': tables,
            'explorer_groups_json': json.dumps(explorer_groups),
            'initial_source_mode': (
                existing_dataset.source_type if existing_dataset
                else ('sql' if self.request.GET.get('mode') == 'sql' else 'visual')
            ),
        })
        return context


dataset_builder = DatasetBuilderView.as_view()


# ── API endpoints ────────────────────────────────────────────────────────────────

@login_required
@require_POST
def dataset_save_api(request):
    """Create or update a visual dataset (JSON POST body)."""
    if not is_project_admin(request.user):
        return JsonResponse({'success': False, 'error': 'Access Denied.'}, status=403)

    try:
        data = json.loads(request.body)
        name = data.get('name')
        description = data.get('description', '')

        if not name:
            return JsonResponse({'success': False, 'error': 'Dataset name is required.'}, status=400)

        from dataviz.utils.page_publish import normalize_page_folder

        ds = Dataset(owner=request.user)
        ds.name = name
        ds.description = description
        ds.folder = normalize_page_folder(data.get('folder', ''))

        if _is_sql_dataset(data):
            err = _apply_sql_dataset_fields(ds, data)
        else:
            err = _populate_visual_dataset_fields(ds, data)
        if err:
            return JsonResponse({'success': False, 'error': err}, status=400)

        if ds.folder:
            DataVizDatasetFolder.objects.get_or_create(path=ds.folder)
        ds.save()
        return JsonResponse({'success': True, 'id': ds.pk, 'column_mappings': ds.column_mappings})
    except Exception as e:
        logger.exception("Error saving dataset")
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@login_required
def dataset_detail_api(request, dataset_id):
    """GET a dataset's full dict; PUT to update; DELETE to remove."""
    if not is_project_admin(request.user):
        return FORBIDDEN

    from django.shortcuts import get_object_or_404 as g4
    ds = g4(Dataset, pk=dataset_id)

    if request.method == 'GET':
        return JsonResponse(ds.to_dict())

    if request.method == 'DELETE':
        ds.delete()
        return JsonResponse({'success': True})

    if request.method in ('POST', 'PUT'):
        try:
            data = json.loads(request.body)
            name = data.get('name')
            description = data.get('description', '')

            if not name:
                return JsonResponse({'success': False, 'error': 'Dataset name is required.'}, status=400)

            from dataviz.utils.page_publish import normalize_page_folder

            ds.name = name
            ds.description = description
            if 'folder' in data:
                ds.folder = normalize_page_folder(data.get('folder', ''))

            if _is_sql_dataset(data):
                err = _apply_sql_dataset_fields(ds, data)
            else:
                err = _populate_visual_dataset_fields(ds, data)
            if err:
                return JsonResponse({'success': False, 'error': err}, status=400)

            if ds.folder:
                DataVizDatasetFolder.objects.get_or_create(path=ds.folder)
            ds.save()
            return JsonResponse({'success': True, 'id': ds.pk, 'column_mappings': ds.column_mappings})
        except Exception as e:
            logger.exception("Error updating dataset")
            return JsonResponse({'success': False, 'error': str(e)}, status=400)

    return JsonResponse({'error': 'Method not allowed'}, status=405)


@login_required
@require_GET
def dataset_data_preview_api(request, dataset_id):
    """Return first 5 rows + columns for a Dataset as JSON."""
    if not is_project_admin(request.user):
        return FORBIDDEN
    from django.shortcuts import get_object_or_404 as g4
    ds = g4(Dataset, pk=dataset_id)
    from dataviz.utils.compiler import load_dataset_result
    res = load_dataset_result(ds, limit=5, apply_aliases=True)
    if res.get('error'):
        return JsonResponse({'error': res['error']}, status=400)
    rows = res.get('rows', [])
    col_mappings = ds.column_mappings or {}
    cols = list(rows[0].keys()) if rows else [col_mappings.get(c, c.split('.')[-1]) for c in (ds.columns or [])]
    return JsonResponse({
        'columns': cols,
        'rows': rows,
        'row_count': res.get('row_count', len(rows)),
        'success': True,
    })


@login_required
@require_GET
def dataset_list_api(request):
    """List datasets as JSON for pickers."""
    if not is_project_admin(request.user):
        return FORBIDDEN

    datasets = Dataset.objects.all().order_by('name')[:200]
    return JsonResponse({'datasets': [ds.to_dict() for ds in datasets]})


@login_required
@require_POST
def dataset_duplicate_api(request, dataset_id):
    """Duplicate a saved dataset."""
    if not is_project_admin(request.user):
        return FORBIDDEN

    from django.shortcuts import get_object_or_404
    ds = get_object_or_404(Dataset, pk=dataset_id)
    
    ds.pk = None
    ds.id = None
    ds.name = f"{ds.name} (Copy)"
    ds.save()
    
    return JsonResponse({'dataset': ds.to_dict(), 'success': True})


@login_required
@require_POST
def dataset_preview_api(request):
    """Compile a transient dataset and return an HTML table preview."""
    if not is_project_admin(request.user):
        return HttpResponseForbidden("Access Denied.")

    try:
        data = json.loads(request.body)

        if _is_sql_dataset(data):
            source_sql = (data.get('source_sql') or '').strip()
            if not source_sql:
                return render(request, 'dataviz/partials/error.html', {'error': 'No SQL provided.'})
            res = execute_sql_dataset(source_sql)
            if res.get('error'):
                return render(request, 'dataviz/partials/error.html', {'error': res['error']})
            rows = res.get('rows', [])
            columns = res.get('columns', [])
            total_rows = res.get('total_rows', len(rows))
            has_more = res.get('has_more', False)
        else:
            dataset = Dataset(
                base_table=data.get('base_table'),
                distinct=data.get('distinct', True),
                joins=data.get('joins', []),
                filters=data.get('filters', []),
                status_filter=data.get('status_filter', []) or [],
                columns=data.get('columns', []),
                order_by=data.get('order_by', []),
            )
            from dataviz.utils.status_filter import dataset_status_value
            active_tables = {dataset.base_table} | {
                j['table'] for j in (dataset.joins or []) if j.get('table')
            }
            sql, params = compile_dataset_to_sql(dataset, user=request.user, limit=51, status_filter=dataset_status_value(dataset))
            res = execute_compiled_query(sql, params, active_tables=active_tables)

            if res.get('error'):
                return render(request, 'dataviz/partials/error.html', {'error': res['error']})

            rows = res.get('rows', [])[:50]
            columns = res.get('columns', [])
            total_rows = res.get('row_count', 0)
            has_more = total_rows > 50

        context = {
            'columns': columns,
            'rows': rows,
            'total_rows': total_rows,
            'has_more': has_more,
        }
        return render(request, 'dataviz/datasets/partials/preview_table.html', context)
    except Exception as e:
        return render(request, 'dataviz/partials/error.html', {'error': str(e)})


@login_required
@require_POST
def dataset_export_csv_api(request):
    """Compile a transient dataset and return all rows as a streamed CSV download."""
    if not is_project_admin(request.user):
        return HttpResponseForbidden("Access Denied.")

    try:
        data = json.loads(request.body)

        if _is_sql_dataset(data):
            source_sql = (data.get('source_sql') or '').strip()
            if not source_sql:
                from django.http import HttpResponse
                return HttpResponse('No SQL provided.', status=400)
            res = execute_sql_dataset(source_sql, limit=None)
            if res.get('error'):
                from django.http import HttpResponse
                return HttpResponse(res['error'], status=400)
            rows = res.get('rows', [])
            columns = res.get('columns', [])
        else:
            dataset = Dataset(
                base_table=data.get('base_table'),
                distinct=data.get('distinct', True),
                joins=data.get('joins', []),
                filters=data.get('filters', []),
                status_filter=data.get('status_filter', []) or [],
                columns=data.get('columns', []),
                order_by=data.get('order_by', []),
            )
            from dataviz.utils.status_filter import dataset_status_value
            active_tables = {dataset.base_table} | {
                j['table'] for j in (dataset.joins or []) if j.get('table')
            }
            sql, params = compile_dataset_to_sql(dataset, user=request.user, limit=None, status_filter=dataset_status_value(dataset))
            res = execute_compiled_query(sql, params, active_tables=active_tables)

            if res.get('error'):
                from django.http import HttpResponse
                return HttpResponse(res['error'], status=400)

            rows = res.get('rows', [])
            columns = res.get('columns', [])

        from django.http import StreamingHttpResponse
        def stream_csv():
            buffer = io.StringIO()
            writer = csv.writer(buffer, quoting=csv.QUOTE_ALL, lineterminator='\n')
            writer.writerow(columns)
            yield buffer.getvalue()
            for row in rows:
                buffer.seek(0)
                buffer.truncate(0)
                writer.writerow([export_cell(row.get(c)) for c in columns])
                yield buffer.getvalue()

        response = StreamingHttpResponse(stream_csv(), content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="dataset_export.csv"'
        return response
    except Exception as e:
        from django.http import HttpResponse
        return HttpResponse(str(e), status=400)


@login_required
@require_GET
def api_column_unique_values(request):
    """Returns JSON list of unique values for a given table.column."""
    if not is_project_admin(request.user):
        return HttpResponseForbidden("Access Denied.")

    column_str = request.GET.get('column')
    if not column_str:
        return JsonResponse({'values': []})

    try:
        parts = column_str.split('.')
        if len(parts) != 2:
            return JsonResponse({'values': []}, status=400)

        table_name, col_name = parts
        if not is_allowed_dataset_column(table_name, col_name):
            return JsonResponse({'values': []}, status=400)

        from django.core.cache import cache
        cache_key = f'dataviz:unique_vals:{table_name}.{col_name}'
        try:
            values = cache.get(cache_key)
        except Exception:
            values = None

        if values is None:
            sql = f'SELECT DISTINCT "{col_name}" FROM "{table_name}" WHERE "{col_name}" IS NOT NULL AND "{col_name}" != %s ORDER BY "{col_name}"'
            from clickhouse_utils.executor import QueryExecutor, CLICKHOUSE_SYNCED_TABLES
            if table_name in CLICKHOUSE_SYNCED_TABLES:
                with QueryExecutor(analytics=True).cursor() as cursor:
                    cursor.execute(sql, [''])
                    rows = cursor.fetchall()
            else:
                with connection.cursor() as cursor:
                    cursor.execute("BEGIN READ ONLY")
                    try:
                        cursor.execute(sql, [''])
                        rows = cursor.fetchall()
                    finally:
                        cursor.execute("COMMIT")

            values = [str(r[0]) for r in rows if r[0] is not None]
            try:
                cache.set(cache_key, values, 300)
            except Exception:
                pass

        return JsonResponse({'values': values})
    except Exception as e:
        logger.exception("Error fetching unique values")
        return JsonResponse({'values': [], 'error': str(e)}, status=500)


def compute_dataset_filter_options(ds, user=None, current_filters=None):
    """Return filter options ({column: [values], labels: {column: label}}) for a dataset.

    Compiles and runs the dataset SQL (with any active current_filters applied)
    and extracts distinct values per aliased column from the result rows.
    This correctly handles JSONB columns and respects dataset joins/filters.
    """
    from django.core.cache import cache
    import hashlib
    from dataviz.utils.compiler import (
        compile_dataset_to_sql, execute_compiled_query,
        apply_column_aliases, generate_column_aliases,
    )
    from dataviz.utils.status_filter import prepare_interactive_filters

    if getattr(ds, 'source_type', Dataset.SOURCE_VISUAL) == Dataset.SOURCE_SQL:
        col_mappings = ds.column_mappings or generate_column_aliases(ds.columns or [], {})
        res = execute_sql_dataset(ds.source_sql or '', limit=500)
        if res.get('error'):
            return {'filter_options': {}, 'filter_labels': col_mappings, 'options': {}, 'labels': col_mappings, 'error': res['error']}
        rows = res.get('rows') or []
        options = {}
        for col in (ds.columns or res.get('columns') or []):
            vals = sorted({str(r.get(col)).strip() for r in rows if r.get(col) not in (None, '')})
            if vals:
                options[col_mappings.get(col, col)] = vals[:200]
        return {'filter_options': options, 'filter_labels': col_mappings, 'options': options, 'labels': col_mappings}

    current_filters = current_filters or {}
    active_tables = {ds.base_table} | {j['table'] for j in (ds.joins or []) if j.get('table')}
    resolved_filters, status_val = prepare_interactive_filters(current_filters, ds, active_tables)

    # Cache key: dataset id + updated_at + resolved filters hash
    filters_hash = hashlib.md5(json.dumps(resolved_filters, sort_keys=True).encode()).hexdigest()[:10]
    updated_ts = int(ds.updated_at.timestamp()) if ds.updated_at else 0
    cache_key = f'dataviz:ds_filter_opts:{ds.pk}:{updated_ts}:{filters_hash}'
    try:
        cached = cache.get(cache_key)
    except Exception:
        cached = None
    if cached is not None:
        return cached

    try:
        col_mappings = ds.column_mappings or generate_column_aliases(ds.columns or [], {})
        _SKIP = frozenset({'ssid', 'student_id', 'stu_annual_key', 'student_name'})

        # Use the ClickHouse-aware executor only when every table this dataset
        # touches is actually mirrored into ClickHouse — otherwise the data
        # simply isn't there and Postgres remains the correct source.
        from clickhouse_utils.executor import QueryExecutor, CLICKHOUSE_SYNCED_TABLES
        use_ch = active_tables <= CLICKHOUSE_SYNCED_TABLES
        cursor_ctx = QueryExecutor(analytics=True).cursor() if use_ch else connection.cursor()

        filter_options = {}
        with cursor_ctx as cur:
            # Group columns by active col_filters so we can batch them in ClickHouse
            from collections import defaultdict
            filter_groups = defaultdict(list)
            for sql_col, alias in col_mappings.items():
                if alias in _SKIP:
                    continue
                col_filters = {
                    fk: fval for fk, fval in resolved_filters.items()
                    if not (fk == sql_col or fk.startswith(sql_col + '->'))
                }
                group_key = tuple(sorted((k, tuple(v) if isinstance(v, list) else v) for k, v in col_filters.items()))
                filter_groups[group_key].append((sql_col, alias, col_filters))

            for group_key, cols in filter_groups.items():
                _, _, sample_col_filters = cols[0]
                sql, params = compile_dataset_to_sql(
                    ds, user=user, interactive_filters=sample_col_filters,
                    limit=1, status_filter=status_val,
                )
                sql_base = sql.rsplit(' LIMIT ', 1)[0]

                if use_ch:
                    select_exprs = []
                    col_meta = []
                    for sql_col, alias, _ in cols:
                        quoted = f'"{sql_col}"'
                        col_name = alias.split('.')[-1].lower()
                        is_date = col_name.endswith('_date') or col_name.endswith('_at') or col_name == 'date' or 'date' in col_name
                        is_numeric = col_name == 'atendace_rate' or col_name.endswith('_ss') or col_name.endswith('_rate')
                        if is_date or is_numeric:
                            select_exprs.append(f'CAST(MIN({quoted}) AS String), CAST(MAX({quoted}) AS String)')
                            col_meta.append((alias, 'range'))
                        else:
                            select_exprs.append(f'groupUniqArray(100)({quoted})')
                            col_meta.append((alias, 'distinct'))

                    try:
                        batch_sql = f'SELECT {", ".join(select_exprs)} FROM ({sql_base}) _q'
                        cur.execute(batch_sql, params)
                        batch_row = cur.fetchone()
                        idx = 0
                        for alias, kind in col_meta:
                            if kind == 'range':
                                min_v, max_v = batch_row[idx], batch_row[idx + 1]
                                idx += 2
                                vals = [str(v) for v in (min_v, max_v) if v is not None and v != '']
                            else:
                                raw_vals = batch_row[idx]
                                idx += 1
                                vals = sorted([str(v) for v in (raw_vals or []) if v is not None and v != ''])
                            if vals:
                                filter_options[alias] = vals
                    except Exception:
                        logger.warning("Batch ClickHouse filter extraction failed, falling back to sequential", exc_info=True)
                        for sql_col, alias, _ in cols:
                            quoted = f'"{sql_col}"'
                            col_name = alias.split('.')[-1].lower()
                            is_date = col_name.endswith('_date') or col_name.endswith('_at') or col_name == 'date' or 'date' in col_name
                            is_numeric = col_name == 'atendace_rate' or col_name.endswith('_ss') or col_name.endswith('_rate')
                            if is_date or is_numeric:
                                q = f'SELECT CAST(MIN({quoted}) AS TEXT), CAST(MAX({quoted}) AS TEXT) FROM ({sql_base}) _q WHERE {quoted} IS NOT NULL'
                            else:
                                q = f'SELECT DISTINCT {quoted} FROM ({sql_base}) _q WHERE {quoted} IS NOT NULL AND CAST({quoted} AS TEXT) != \'\' ORDER BY 1 LIMIT 100'
                            try:
                                cur.execute(q, params)
                                if is_date or is_numeric:
                                    r = cur.fetchone()
                                    vals = [str(v) for v in r if v is not None] if r else []
                                else:
                                    vals = [str(r[0]) for r in cur.fetchall() if r[0] is not None]
                                if vals:
                                    filter_options[alias] = vals
                            except Exception:
                                pass
                else:
                    for sql_col, alias, _ in cols:
                        quoted = f'"{sql_col}"'
                        col_name = alias.split('.')[-1].lower()
                        is_date = col_name.endswith('_date') or col_name.endswith('_at') or col_name == 'date' or 'date' in col_name
                        is_numeric = col_name == 'atendace_rate' or col_name.endswith('_ss') or col_name.endswith('_rate')
                        if is_date or is_numeric:
                            q = f'SELECT CAST(MIN({quoted}) AS TEXT), CAST(MAX({quoted}) AS TEXT) FROM ({sql_base}) _q WHERE {quoted} IS NOT NULL'
                        else:
                            q = f'SELECT DISTINCT {quoted} FROM ({sql_base}) _q WHERE {quoted} IS NOT NULL AND CAST({quoted} AS TEXT) != \'\' ORDER BY 1 LIMIT 100'
                        try:
                            cur.execute(q, params)
                            if is_date or is_numeric:
                                r = cur.fetchone()
                                vals = [str(v) for v in r if v is not None] if r else []
                            else:
                                vals = [str(r[0]) for r in cur.fetchall() if r[0] is not None]
                            if vals:
                                filter_options[alias] = vals
                        except Exception:
                            pass

            # Always expose standard demographic range filters for chart builder.
            _STANDARD_RANGE_FILTERS = {
                'fep_date': (
                    " LEFT JOIN ("
                    " SELECT DISTINCT ON (student_id, school_year) *"
                    " FROM student_enroll"
                    " ORDER BY student_id, school_year, enter_date DESC NULLS LAST, leave_date DESC NULLS LAST"
                    ") se ON se.student_id = cs.student_id AND se.school_year = cs.school_year",
                    'se.fep_date',
                ),
                'birth_date': (
                    " LEFT JOIN ("
                    " SELECT DISTINCT ON (student_id, school_year) *"
                    " FROM student_enroll"
                    " ORDER BY student_id, school_year, enter_date DESC NULLS LAST, leave_date DESC NULLS LAST"
                    ") se ON se.student_id = cs.student_id AND se.school_year = cs.school_year",
                    'se.birth_date',
                ),
                'us_enter_date': (
                    " LEFT JOIN ("
                    " SELECT DISTINCT ON (student_id, school_year) *"
                    " FROM student_enroll"
                    " ORDER BY student_id, school_year, enter_date DESC NULLS LAST, leave_date DESC NULLS LAST"
                    ") se ON se.student_id = cs.student_id AND se.school_year = cs.school_year",
                    'se.us_enter_date',
                ),
                'atendace_rate': ('', 'cs.atendace_rate'),
            }
            for alias, (join_sql, expr) in _STANDARD_RANGE_FILTERS.items():
                if alias in filter_options:
                    continue
                try:
                    cur.execute(
                        f'SELECT CAST(MIN({expr}) AS TEXT), CAST(MAX({expr}) AS TEXT) '
                        f'FROM current_student cs{join_sql} WHERE {expr} IS NOT NULL'
                    )
                    row = cur.fetchone()
                    vals = [str(v) for v in row if v is not None] if row else []
                    if vals:
                        filter_options[alias] = vals
                except Exception:
                    pass

        filter_labels = {k: k for k in filter_options}
        # Expose the relative school-year aliases (This/Last/Two Years Prior…)
        # as filter options, matching the query/columns sources. These resolve
        # against the admin's current school year when the filter is applied.
        from dataviz.views.api.query_api import (
            _inject_school_year_aliases, _inject_relative_year_labels,
        )
        _inject_school_year_aliases(filter_options, filter_labels)
        # Always offer every relative-year label, even for years with no data
        # yet, so the options survive a data rollover to a new current year.
        _inject_relative_year_labels(filter_options)
        result = {'filter_options': filter_options, 'filter_labels': filter_labels, 'options': filter_options, 'labels': filter_labels}
        try:
            cache.set(cache_key, result, 300)
        except Exception:
            pass
        return result
    except Exception:
        logger.exception("Error computing dataset filter options")
        return {'filter_options': {}, 'filter_labels': {}}


@login_required
@require_GET
def dataset_filter_options_api(request, dataset_id):
    """Return filter options for a dataset; accepts ?current_filters=<JSON>."""
    if not is_project_admin(request.user):
        return FORBIDDEN

    from django.shortcuts import get_object_or_404 as g4

    ds = g4(Dataset, pk=dataset_id)
    current_filters_raw = request.GET.get('current_filters', '')
    current_filters = {}
    if current_filters_raw:
        try:
            current_filters = json.loads(current_filters_raw)
        except (json.JSONDecodeError, ValueError):
            pass

    result = compute_dataset_filter_options(ds, user=request.user, current_filters=current_filters)
    status = 400 if result.get('error') else 200
    return JsonResponse(result, status=status)


# ── Legacy per-column endpoint (kept for backward compat) ────────────────────

@login_required
@require_GET
def _dataset_filter_options_legacy(request, dataset_id):
    """Legacy per-column filter-options implementation (kept but no longer used)."""
    if not is_project_admin(request.user):
        return FORBIDDEN

    from django.shortcuts import get_object_or_404 as g4
    ds = g4(Dataset, pk=dataset_id)

    # Parse optional current filter context
    current_filters_raw = request.GET.get('current_filters', '')
    current_filters = {}
    if current_filters_raw:
        try:
            current_filters = json.loads(current_filters_raw)
        except (json.JSONDecodeError, ValueError):
            pass

    filter_options = {}
    filter_labels = {}

    for col_str in ds.columns or []:
        parts = col_str.split('.')
        if len(parts) != 2:
            continue
        table_name, col_name = parts
        if not is_allowed_dataset_column(table_name, col_name):
            continue

        from django.core.cache import cache
        import hashlib
        filter_hash = hashlib.md5(json.dumps(current_filters, sort_keys=True).encode()).hexdigest()[:8] if current_filters else ''
        cache_key = f'dataviz:unique_vals:{table_name}.{col_name}:{filter_hash}'
        try:
            values = cache.get(cache_key)
        except Exception:
            values = None

        if values is None:
            try:
                where_parts = []
                where_params = []
                # Apply current active filters to scope the distinct values
                for fcol, fval in current_filters.items():
                    if not fval:
                        continue
                    if fcol == col_str:
                        continue
                    fparts = fcol.split('.')
                    if len(fparts) != 2:
                        continue
                    ftbl, fname = fparts
                    if ftbl != table_name:
                        continue
                    if not is_allowed_dataset_column(ftbl, fname):
                        continue
                    if isinstance(fval, dict):
                        gte = fval.get('gte')
                        lte = fval.get('lte')
                        exclude = fval.get('exclude')
                        if exclude:
                            conds = []
                            if gte:
                                conds.append(f'"{ftbl}"."{fname}" < %s')
                                where_params.append(gte)
                            if lte:
                                conds.append(f'"{ftbl}"."{fname}" > %s')
                                where_params.append(lte)
                            if conds:
                                where_parts.append(f"({' OR '.join(conds)} OR \"{ftbl}\".\"{fname}\" IS NULL)")
                        else:
                            if gte:
                                where_parts.append(f'"{ftbl}"."{fname}" >= %s')
                                where_params.append(gte)
                            if lte:
                                where_parts.append(f'"{ftbl}"."{fname}" <= %s')
                                where_params.append(lte)
                    elif isinstance(fval, list):
                        vals = [v for v in fval if v]
                        if not vals:
                            continue
                        has_blank = '(Blank)' in vals
                        others = [v for v in vals if v != '(Blank)']
                        parts_list = []
                        if others:
                            ph = ', '.join(['%s'] * len(others))
                            parts_list.append(f'"{ftbl}"."{fname}" IN ({ph})')
                            where_params.extend(others)
                        if has_blank:
                            parts_list.append(f'("{ftbl}"."{fname}" IS NULL OR "{ftbl}"."{fname}" = \'\')')
                        if len(parts_list) > 1:
                            where_parts.append(f"({' OR '.join(parts_list)})")
                        elif parts_list:
                            where_parts.append(parts_list[0])
                    else:
                        if fval == '(Blank)':
                            where_parts.append(f'("{ftbl}"."{fname}" IS NULL OR "{ftbl}"."{fname}" = \'\')')
                        else:
                            where_parts.append(f'"{ftbl}"."{fname}" = %s')
                            where_params.append(fval)

                if where_parts:
                    where_sql = 'WHERE ' + ' AND '.join(where_parts) + ' AND'
                else:
                    where_sql = 'WHERE'

                sql = f'SELECT DISTINCT "{col_name}" FROM "{table_name}" {where_sql} "{col_name}" IS NOT NULL AND "{col_name}" != %s ORDER BY "{col_name}"'
                all_params = where_params + ['']
                with connection.cursor() as cursor:
                    cursor.execute("BEGIN READ ONLY")
                    try:
                        cursor.execute(sql, all_params)
                        rows = cursor.fetchall()
                    finally:
                        cursor.execute("COMMIT")
                values = [str(r[0]) for r in rows if r[0] is not None]
            except Exception:
                values = []
            try:
                cache.set(cache_key, values, 300)
            except Exception:
                pass

        filter_options[col_str] = values
        filter_labels[col_str] = col_str

    return JsonResponse({'filter_options': filter_options, 'filter_labels': filter_labels})


@login_required
@require_GET
def dataloader_links_catalog_api(request):
    """Published DataLoader sources attachable from the dataset builder."""
    if not is_project_admin(request.user):
        return FORBIDDEN

    from dataviz.utils.dataloader_links import (
        catalog,
        build_drag_toolbox_items,
        build_survey_toolbox_groups,
        build_fixed_loader_toolbox_items,
    )
    from dataviz.utils.compiler import get_allowed_dataset_tables

    allowed = get_allowed_dataset_tables(for_dataset_builder=True)
    data = catalog()
    drag_items = build_drag_toolbox_items(data)
    survey_groups = build_survey_toolbox_groups(data.get('surveys') or [])
    fixed_loader_items = build_fixed_loader_toolbox_items(data)
    blocked = []
    for key in ('ap_results', 'ap_awards', 'sat_results'):
        entry = data.get(key) or {}
        tbl = entry.get('table')
        if tbl and tbl not in allowed:
            blocked.append(tbl)
    if 'analytics_survey_responses' not in allowed:
        blocked.append('analytics_survey_responses')

    return JsonResponse({
        'catalog': data,
        'drag_items': drag_items,
        'survey_groups': survey_groups,
        'fixed_loader_items': fixed_loader_items,
        'allowed_tables': sorted(allowed.keys()),
        'blocked_tables': sorted(set(blocked)),
    })


@login_required
@require_POST
def dataloader_links_preview_api(request):
    """Suggest join JSON and qualified columns for a DataLoader attachment."""
    if not is_project_admin(request.user):
        return FORBIDDEN

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON.'}, status=400)

    from dataviz.utils.dataloader_links import (
        suggest_attach_payload,
        check_link_allowed,
        LINK_TYPE_SURVEY,
    )
    from dataviz.utils.compiler import get_allowed_dataset_tables

    link_type = (data.get('link_type') or '').strip()
    base_table = (data.get('base_table') or '').strip()
    if not link_type or not base_table:
        return JsonResponse({'error': 'link_type and base_table are required.'}, status=400)

    allowed = get_allowed_dataset_tables(for_dataset_builder=True)
    if base_table not in allowed:
        return JsonResponse({'error': f'Base table {base_table!r} is not allowed.'}, status=400)

    link_err = check_link_allowed(link_type, allowed)
    if link_err:
        return JsonResponse({'error': link_err}, status=400)

    selected = data.get('columns') or data.get('selected_columns') or []
    try:
        payload = suggest_attach_payload(
            link_type,
            base_table,
            link_id=data.get('link_id') or '',
            selected_columns=list(selected),
            join_type=data.get('join_type') or 'left',
            school_year_join=data.get('school_year_join'),
        )
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)

    column_aliases = {}
    if link_type == LINK_TYPE_SURVEY:
        from dataexploration.survey_utils import get_survey_columns
        definitions = get_survey_columns().get('definitions') or {}
        for col in payload.get('columns') or []:
            bare = col.split('.', 1)[-1]
            if bare in definitions:
                column_aliases[col] = definitions[bare]

    return JsonResponse({**payload, 'column_aliases': column_aliases})
