"""
drill_through.py — Build drill-through filters from ECharts click params
and execute the resulting query for the drill-through data table.
"""
import hashlib
import json
import re

from django.core.cache import cache

from clickhouse_utils.timing import timed_fn
from .data_loader import run_saved_query, run_raw_sql, run_column_query, enrich_drill_rows
from .page_filters import resolve_page_filters_for_chart


DRILL_CACHE_TTL = 300


def _drill_user_part(user) -> str:
    if not user:
        return ''
    user_role = getattr(user, 'active_role', None)
    role_name = user_role.name if user_role else 'None'
    active_school = getattr(user, 'active_school', None)
    school_id = active_school.state_id if active_school else 'All'
    user_id = getattr(user, 'pk', None) or getattr(user, 'id', None)
    if user_id is None:
        # Test doubles and lightweight service callers may not expose a
        # database identity; keep their cache entries isolated by instance.
        user_id = f'obj{id(user)}'
    caseload_part = ''
    if getattr(user, 'active_caseload', False) and hasattr(user, 'get_accessible_student_keys'):
        keys = user.get_accessible_student_keys() or []
        key_hash = hashlib.md5(
            json.dumps(list(keys), sort_keys=True).encode()
        ).hexdigest()[:12]
        caseload_part = f":c{key_hash}"
    return f":u{user_id}:r{role_name}:s{school_id}{caseload_part}"


def _drill_fetch_hash(chart, drill_filters: dict, extra_columns: list | None) -> str:
    payload = {
        'f': drill_filters,
        'sf': chart.source_filters or {},
        'sid': chart.source_id,
        'ec': sorted(extra_columns) if extra_columns else None,
        'one_per_sak': bool((chart.config or {}).get('one_row_per_stu_annual_key')),
    }
    return hashlib.md5(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _drill_post_cfg_sig(chart) -> str:
    cfg = chart.config or {}
    relevant = {}
    for k, v in cfg.items():
        if k.startswith(('pg_', 'ds_', 'dyn_', 'st_')) or k in ('agg', 'one_row_per_stu_annual_key'):
            relevant[k] = v
    return hashlib.md5(json.dumps(relevant, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _drill_post_hash(chart, fetch_hash: str) -> str:
    payload = {
        'fetch_hash': fetch_hash,
        'ct': chart.chart_type,
        'cfg_sig': _drill_post_cfg_sig(chart),
    }
    return hashlib.md5(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _drill_needs_post_filter_cache(chart, drill_filters: dict) -> bool:
    if chart.chart_type in ('progress_growth', 'date_series', 'dynamic_summary_table', 'summary_table'):
        return True
    if (chart.config or {}).get('one_row_per_stu_annual_key'):
        return True
    if chart.chart_type in ('bar', 'grouped_bar', 'stacked_bar') and (chart.config or {}).get('agg', 'count') == 'count':
        return True
    for fkey in drill_filters:
        bare = fkey.split('.')[-1]
        if bare.startswith(('test_', 'mark_')):
            return True
    return False


def _can_sql_paginate_drill(chart, drill_filters: dict, sort_by: str) -> bool:
    if _drill_needs_post_filter_cache(chart, drill_filters):
        return False
    if chart.source_type not in ('query', 'columns', 'dataset'):
        return False
    if chart.source_type == 'dataset' and (chart.config or {}).get('one_row_per_stu_annual_key'):
        return False
    if sort_by:
        bare = sort_by.split('.')[-1]
        if bare.startswith(('test_', 'mark_')):
            return False
        if chart.source_type == 'dataset' and '.' not in sort_by:
            return False
    return True


def split_composite_value(val: str, expected_len: int) -> list:
    """
    Split a composite category/series value by common separators.
    First normalizes whitespace (like non-breaking spaces).
    Returns list of parts, stripped. If splitting doesn't yield the
    expected number of parts, returns a list containing just the original val.
    """
    if not val:
        return []
    
    # Normalize non-breaking spaces and other weird whitespace
    normalized = val.replace('\xa0', ' ').replace('\u200b', '').strip()
    
    # Try different separators in order of preference.
    separators = ['\n', ' · ', ' • ', ' — ', ' - ', ' | ', '·', '•', '—', '-', '|']
    for sep in separators:
        if sep in normalized:
            parts = [p.strip() for p in normalized.split(sep)]
            if len(parts) == expected_len:
                return parts
            # Try filtering out empty parts
            filtered = [p for p in parts if p]
            if len(filtered) == expected_len:
                return filtered
                
    return [normalized]


def _find_id_col(row_dict):
    """Find student identifier column in row_dict, prioritizing ssid, then student_id, then stu_annual_key."""
    if not row_dict:
        return None
    for target in ('ssid', 'student_id', 'stu_annual_key'):
        match = next((k for k in row_dict if k == target or k.split('.')[-1].lower() == target), None)
        if match:
            return match
    return None


def _deduplicate_count_drill_rows(rows, chart):
    """Keep one drill row per student for row-count bar charts.

    Drill queries add identifier/extra columns to the chart query. For joined
    datasets those columns can make otherwise identical rows distinct, even
    though the chart count was calculated from one row per student. Numeric
    and occurrence aggregations intentionally retain their source rows.

    When the chart uses ``one_row_per_stu_annual_key``, always collapse on
    ``stu_annual_key`` so drill matches the dataset chart row set.
    """
    if not rows:
        return rows

    if (chart.config or {}).get('drill_show_detail_rows'):
        return rows

    if (chart.config or {}).get('one_row_per_stu_annual_key'):
        from dataviz.utils.compiler import dedupe_rows_by_stu_annual_key
        return dedupe_rows_by_stu_annual_key(rows)

    if chart.chart_type not in ('bar', 'grouped_bar', 'stacked_bar'):
        return rows
    # count_unique counts one point per distinct student; make the drill show
    # one row per student too (count charts already dedupe joined rows).
    if (chart.config or {}).get('agg', 'count') not in ('count', 'count_unique'):
        return rows

    id_col = _find_id_col(rows[0])
    if not id_col:
        return rows

    seen = set()
    deduped = []
    for row in rows:
        key = row.get(id_col)
        if key is None or not str(key).strip():
            deduped.append(row)
            continue
        if key not in seen:
            seen.add(key)
            deduped.append(row)
    return deduped


def _dyn_calc_label(calc, col_defs=None):
    fn = calc.get('agg_func', 'count')
    vc = calc.get('value_col', '')
    lbl = (calc.get('label') or '').strip()
    if lbl:
        return lbl
    vc_lbl = (col_defs or {}).get(vc, vc) if vc else vc
    return f"{fn.capitalize()} of {vc_lbl}" if vc else fn.capitalize()


def _dyn_calc_thresholds(calc):
    thresholds = []
    filters = calc.get('filters') if isinstance(calc.get('filters'), list) else [calc.get('filter')]
    for f in filters:
        if isinstance(f, dict) and f.get('col') and f.get('op'):
            thresholds.append({
                'col': f['col'],
                'op': f['op'],
                'val': f.get('val'),
                'logic': f.get('logic', 'and'),
            })
    return thresholds


def _resolve_dyn_drill_calc(calc, calc_by_id, col_defs=None, seen=None):
    """Map a clicked calculation to (value_col, thresholds) for drill filtering."""
    seen = seen or set()
    cid = str(calc.get('id') or '')
    if cid in seen:
        return '', []
    seen.add(cid)

    ctype = calc.get('calc_type')
    if ctype not in ('base', 'derived'):
        ctype = 'derived' if calc.get('op') and (calc.get('ref_a') is not None or calc.get('ref_b') is not None) else 'base'

    if ctype == 'derived':
        op = calc.get('op', '')
        ref_a = calc_by_id.get(str(calc.get('ref_a') or ''))
        ref_b = calc_by_id.get(str(calc.get('ref_b') or ''))
        if op in ('divide', 'subtract') and ref_a:
            vc, th = _resolve_dyn_drill_calc(ref_a, calc_by_id, col_defs, seen)
            return vc, th + _dyn_calc_thresholds(calc)
        for ref in (ref_a, ref_b):
            if ref:
                vc, th = _resolve_dyn_drill_calc(ref, calc_by_id, col_defs, seen)
                if vc or th:
                    return vc, th + _dyn_calc_thresholds(calc)
        return '', _dyn_calc_thresholds(calc)

    thresholds = _dyn_calc_thresholds(calc)
    agg = calc.get('agg_func', 'count')
    vc = calc.get('value_col', '')
    if vc and agg != 'count':
        return vc, thresholds
    return '', thresholds


def _match_dyn_calc(col_val, dyn_calc_id, selected_calc_id, calc_by_id, col_defs=None):
    if dyn_calc_id and dyn_calc_id in calc_by_id:
        return calc_by_id[dyn_calc_id]
    if selected_calc_id and selected_calc_id in calc_by_id:
        return calc_by_id[selected_calc_id]
    if col_val:
        sep = ' \u25b8 '
        if sep in col_val:
            prefix = col_val.split(sep, 1)[0]
            if prefix in calc_by_id:
                return calc_by_id[prefix]
        if col_val in calc_by_id:
            return calc_by_id[col_val]
        for calc in calc_by_id.values():
            if _dyn_calc_label(calc, col_defs) == col_val:
                return calc
    return None


def _apply_dyn_calc_threshold_rows(rows, thresholds, resolve_col):
    if not rows or not thresholds:
        return rows

    _DRILL_THRESH_OPS = {'lt', 'lte', 'gt', 'gte', 'eq', 'neq', 'in', 'nin'}

    def _th_num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _strip_th(v):
        if v is None:
            return ''
        return str(v).strip()

    _th_cmp = {
        'lt': lambda a, b: a < b,
        'lte': lambda a, b: a <= b,
        'gt': lambda a, b: a > b,
        'gte': lambda a, b: a >= b,
    }

    def _passes(row, threshold):
        tcol = resolve_col(threshold.get('col', ''))
        top = threshold.get('op')
        if not tcol or top not in _DRILL_THRESH_OPS:
            return True
        raw = row.get(tcol)
        if top in ('in', 'nin'):
            raw_val = threshold.get('val')
            if isinstance(raw_val, (list, tuple, set)):
                wanted = [str(v).strip() for v in raw_val if v is not None and str(v).strip() != '']
            elif raw_val is not None and str(raw_val).strip():
                wanted = [p.strip() for p in str(raw_val).split(',') if p.strip()]
            else:
                wanted = []
            if not wanted:
                return top != 'in'
            from dataviz.utils.chart_builder.tables import _in_match_vals
            wanted = _in_match_vals(wanted)
            norm = _strip_th(raw)
            return (norm in wanted) if top == 'in' else (norm not in wanted)
        if top in ('eq', 'neq'):
            tval = str(threshold.get('val') or '').strip()
            if tval == '':
                return True
            norm = _strip_th(raw)
            return norm == tval if top == 'eq' else norm != tval
        tval = _th_num(threshold.get('val'))
        if tval is None:
            return True
        num = _th_num(raw)
        return num is not None and _th_cmp[top](num, tval)

    filtered = []
    for row in rows:
        if not thresholds:
            filtered.append(row)
            continue
        result = _passes(row, thresholds[0])
        for idx in range(1, len(thresholds)):
            logic = str(thresholds[idx].get('logic', 'and')).lower()
            current = _passes(row, thresholds[idx])
            result = (result or current) if logic == 'or' else (result and current)
        if result:
            filtered.append(row)
    return filtered


def _resolve_drill_row_col(col, row_keys):
    """Map a config/SQL column name to the key present in drill result rows."""
    if not col or not row_keys:
        return col or ''
    from dataexploration.school_year_utils import resolve_relative_column_key

    def _norm(c):
        return str(c).replace('-', '_').replace(' ', '_').lower()

    key_map = {_norm(k): k for k in row_keys}
    norm = _norm(col)
    if norm in key_map:
        return key_map[norm]
    resolved = resolve_relative_column_key(col)
    norm_res = _norm(resolved)
    if norm_res in key_map:
        return key_map[norm_res]
    clean = col.split('.')[-1]
    norm_clean = _norm(clean)
    if norm_clean in key_map:
        return key_map[norm_clean]
    for rk in row_keys:
        if rk.split('.')[-1].lower() == clean.lower():
            return rk
    return col


def _apply_drill_row_filters(rows, drill_filters):
    """Apply click-derived equality filters in Python (SQL-source charts, alias fallback)."""
    if not rows or not drill_filters:
        return rows
    row_keys = list(rows[0].keys())
    _blank = {'', '-', '\u2014', '\u2013', 'N/A', 'n/a', 'None', 'null', 'NULL'}

    for fkey, fval in drill_filters.items():
        col = _resolve_drill_row_col(fkey, row_keys)
        if not col or col not in row_keys:
            continue
        if isinstance(fval, dict):
            gte = fval.get('gte')
            lte = fval.get('lte')
            exclude = bool(fval.get('exclude'))

            def _val_passes(rv):
                if rv is None or str(rv).strip() in _blank:
                    return exclude
                try:
                    num = float(rv)
                    res = True
                    if gte is not None and num < float(gte):
                        res = False
                    if lte is not None and num > float(lte):
                        res = False
                    return not res if exclude else res
                except (ValueError, TypeError):
                    s = str(rv).strip()
                    res = True
                    if gte is not None and s < str(gte):
                        res = False
                    if lte is not None and s > str(lte):
                        res = False
                    return not res if exclude else res

            rows = [r for r in rows if _val_passes(r.get(col))]
        elif isinstance(fval, list):
            allowed = {str(v).strip() for v in fval}
            rows = [
                r for r in rows
                if str(r.get(col) or '').strip() in allowed
                or ('(Blank)' in allowed and (not r.get(col) or str(r.get(col)).strip() in _blank))
            ]
        else:
            target = str(fval).strip()
            if target == '(Blank)':
                rows = [r for r in rows if not r.get(col) or str(r.get(col)).strip() in _blank]
            else:
                rows = [r for r in rows if str(r.get(col) or '').strip() == target]
    return rows


def extract_page_filters(chart, params) -> dict:
    """Collect ``pf_*`` drill params, honoring the chart's skip_page_filters.

    Trend charts deliberately ignore page-level year filters when rendering
    (``config.skip_page_filters``). The drill must ignore the same filters,
    otherwise clicking a 2023-24 bar while the page defaults to 2025-26 drills
    into a contradictory (often empty) row set.
    """
    if not params:
        return {}
    skip = {
        str(k) for k in ((chart.config or {}).get('skip_page_filters') or [])
    }
    filters = {}
    for key in params:
        if not isinstance(key, str) or not key.startswith('pf_'):
            continue
        col = key[3:]
        if not col or col in skip:
            continue
        if hasattr(params, 'getlist'):
            vals = [v for v in params.getlist(key) if v]
        else:
            raw = params.get(key)
            vals = list(raw) if isinstance(raw, (list, tuple)) else [raw]
            vals = [v for v in vals if v]
        if vals:
            filters[col] = vals if len(vals) > 1 else vals[0]
    filters = resolve_page_filters_for_chart(filters, chart)
    return {k: v for k, v in filters.items() if k not in skip}


def build_drill_filter(chart, params: dict) -> dict:
    """
    Translate an ECharts click event params dict into dataexploration filter dict.

    ``params`` is the JS params object forwarded via query-string:
      x_val      — the category / x-axis value clicked
      series_val — the series name clicked (stack column value), if any
      drill_col  — (assessment_compare) the specific PL column for this bar

    ``chart.drill_through_filter_map`` defines the column-key mapping, e.g.:
      {'x_col': 'grade', 'series_col': 'race'}

    Returns a dict suitable for merging into a SavedQuery filter config.
    """
    fmap = chart.drill_through_filter_map or {}
    filters = {}

    # summary_table: row_val + col_val map directly to the two selected columns.
    if chart.chart_type == 'summary_table':
        row_col = chart.config.get('st_row_col', '')
        col_col = chart.config.get('st_col_col', '')
        row_val = params.get('st_row_val', '') or params.get('x_val', '')
        col_val = params.get('st_col_val', '') or params.get('series_val', '')
        if row_col and row_val:
            filters[row_col] = row_val
        if col_col and col_val:
            if chart.config.get('st_col_mode') == 'columns':
                st_col_cols = chart.config.get('st_col_cols', [])
                col_defs = chart.column_defs or {}
                matched_col = None
                for cc in st_col_cols:
                    lbl = col_defs.get(cc, cc) if col_defs else cc
                    if cc == col_val or lbl == col_val:
                        matched_col = cc
                        break
                if matched_col:
                    filters['dyn_calc_value_col'] = matched_col
            else:
                filters[col_col] = col_val
        return filters

    # dynamic_summary_table: multi-dimension drill — each row/col dimension
    # is a composite key separated by ▸.  Split and map to individual columns.
    # Multi-column mode: st_col_val is "col_name ▸ value" per clicked cell group.
    if chart.chart_type == 'dynamic_summary_table':
        _SEP = ' \u25b8 '
        row_cols = chart.config.get('dyn_row_cols')
        if row_cols is None:
            row_cols = chart.config.get('st_row_cols', [])
        col_cols = chart.config.get('dyn_col_cols')
        if col_cols is None:
            col_cols = chart.config.get('st_col_cols', [])
        row_val = params.get('st_row_val', '') or params.get('x_val', '')
        col_val = params.get('st_col_val', '') or params.get('series_val', '')

        # Calculations mode: map the clicked column back to its calculation
        # definition and apply the same row/threshold filters the cell used.
        dyn_calcs = chart.config.get('dyn_calculations') or []
        is_calc_mode = chart.config.get('dyn_col_mode') == 'calculations' or bool(dyn_calcs)
        if is_calc_mode and (col_val or params.get('dyn_calc_id')):
            col_defs = chart.column_defs or {}
            calc_by_id = {}
            for _idx, _c in enumerate(dyn_calcs):
                if isinstance(_c, dict):
                    calc_by_id[str(_c.get('id') or f'c{_idx}')] = _c

            selected_calc_id = str(chart.config.get('dyn_drill_calc') or params.get('dyn_calc_id') or '')
            matched = _match_dyn_calc(
                col_val,
                str(params.get('dyn_calc_id') or ''),
                selected_calc_id,
                calc_by_id,
                col_defs,
            )
            if matched:
                vc, thresholds = _resolve_dyn_drill_calc(matched, calc_by_id, col_defs)
                if vc:
                    filters['dyn_calc_value_col'] = vc
                if thresholds:
                    filters['dyn_calc_thresholds'] = thresholds
            if row_val and row_cols:
                parts = row_val.split(_SEP)
                for i, col in enumerate(row_cols):
                    if i < len(parts):
                        filters[col] = parts[i]
            return filters

        # Multi-column mode: st_col_val encodes "col_name ▸ cell_value"
        if col_val and _SEP in col_val and len(col_cols) > 1:
            parts = col_val.split(_SEP, 1)
            if len(parts) == 2 and parts[0] in col_cols:
                filters[parts[0]] = parts[1]
        elif col_val and col_cols:
            # Standard mode: st_col_val is the cell value or ▸-separated composite
            parts = col_val.split(_SEP)
            for i, col in enumerate(col_cols):
                if i < len(parts):
                    filters[col] = parts[i]
        if row_val and row_cols:
            parts = row_val.split(_SEP)
            for i, col in enumerate(row_cols):
                if i < len(parts):
                    filters[col] = parts[i]
        return filters

    # progress_growth: series classification is derived (Growth/Sliders/Stickers),
    # not a real column value.  Apply the x-group filter and store the pg
    # category as a sentinel key for post-fetch Python filtering.
    if chart.chart_type == 'progress_growth':
        # Matrix mode: before_val + after_val pinpoint the exact cell transition.
        before_val = params.get('before_val', '')
        after_val  = params.get('after_val', '')
        if before_val and after_val:
            filters['pg_before_val'] = before_val
            filters['pg_after_val']  = after_val
            return filters

        pg_display = chart.config.get('pg_display', '')
        # x_col only groups rows in the bar display modes — donut/pie
        # classify across the whole dataset, so an x_col left over from a
        # previous edit must not be applied as a filter here.
        x_col = fmap.get('x_col', chart.config.get('x_col', '')) if pg_display in ('stacked_bar', 'grouped_bar') else ''
        series_val = params.get('series_val', '')
        x_val = params.get('x_val', '')
        _PG_CATS = frozenset({'Growth', 'Sliders', 'Stickers'})
        if series_val in _PG_CATS:
            # Stacked/grouped bar with x grouping — x_val is the group category.
            # "(Blank)" is a synthetic bucket the chart uses for rows with no
            # x_col value — it is not a literal database value, so sending it
            # as a SQL equality filter would match zero rows.  Leave x_col
            # unfiltered and let execute_drill_query's post-fetch pg_cat
            # classifier select the blank-x_col rows instead.
            if x_col and x_val and x_val != '(Blank)':
                filters[x_col] = x_val
            elif x_col and x_val == '(Blank)':
                filters['pg_x_blank'] = x_col
            filters['pg_cat'] = series_val
        elif x_val in _PG_CATS:
            # Donut/pie or overall bar — x_val IS the pg category
            filters['pg_cat'] = x_val
        return filters

    # date_series (Dates chart): x_val is a bucketed date label (e.g. a whole
    # week/month), not a literal value in the date column, so it can't be a
    # SQL equality filter — store it as a sentinel for post-fetch bucketing.
    # series_val is the clicked line's label; carry over that line's own
    # value column / filters so the drill matches exactly what the line
    # counted. Calc lines (derived by +/- of two other lines) have no rows
    # of their own, so only the date sentinel is set for those.
    if chart.chart_type == 'date_series':
        x_val = params.get('x_val', '')
        series_val = params.get('series_val', '')
        if x_val:
            filters['ds_date_val'] = x_val
        ds_lines = chart.config.get('ds_lines', [])
        line = next((l for l in ds_lines if (l.get('label') or l.get('id')) == series_val), None)
        line_type = line.get('line_type', 'base') if line else None
        if line and line_type == 'active_range':
            # No single column to require non-blank — the drill instead needs
            # to re-run the enter/leave overlap test against the bucket's
            # date range, done post-fetch in execute_drill_query.
            filters['ds_active_line_id'] = line.get('id') or line.get('label')
        elif line and line_type != 'calc':
            value_col = line.get('value_col', '')
            if value_col:
                filters['ds_value_col_required'] = value_col
            line_filters = line.get('filters') or {}
            if isinstance(line_filters, dict):
                for fcol, fval in line_filters.items():
                    if fcol:
                        filters[fcol] = fval
        return filters

    # ── Handle multiple X-axis composite columns ──
    x_col_raw = fmap.get('x_col') or chart.config.get('x_col') or chart.config.get('x_cols') or ''
    x_cols_list = []
    if isinstance(x_col_raw, str) and x_col_raw:
        x_cols_list = [c.strip() for c in x_col_raw.split(',') if c.strip()]
    elif isinstance(x_col_raw, list):
        for item in x_col_raw:
            if isinstance(item, str):
                x_cols_list.extend([c.strip() for c in item.split(',') if c.strip()])
            elif item:
                x_cols_list.append(str(item).strip())

    x_val = params.get('x_val', '')
    if x_val:
        if len(x_cols_list) > 1:
            parts = split_composite_value(x_val, len(x_cols_list))
            if len(parts) == len(x_cols_list):
                cfg = chart.config or {}
                total_label = str(cfg.get('group_total_label', '') or 'Total')
                is_total = bool(cfg.get('show_group_total')) and parts[0] == total_label
                for i, (col_name, part_val) in enumerate(zip(x_cols_list, parts)):
                    if col_name:
                        # A Total category aggregates across the first x column —
                        # only the remaining dimension filters apply (e.g. the
                        # school year is kept, the grade is not).
                        if is_total and i == 0:
                            continue
                        filters[col_name] = part_val
            else:
                # ECharts did not concatenate or splitting didn't match (single value clicked)
                # Apply our heuristic to map x_val and series_val to the two columns
                if len(x_cols_list) == 2:
                    # If there is a stack/series column configured on the chart,
                    # then series_val belongs to that column, not the X-axis.
                    has_stack = bool(fmap.get('series_col') or chart.config.get('stack_col') or chart.config.get('series_col'))
                    val_a = '' if has_stack else params.get('series_val', '')
                    val_b = x_val
                    col_a, col_b = x_cols_list[0], x_cols_list[1]
                    
                    if val_a and val_b:
                        grades_set = {'K', 'KN', 'TK', 'PK', 'PK-4', 'PK-3', 'PK-5', '01', '02', '03', '04', '05', '06', '07', '08', '09', '10', '11', '12'}
                        is_a_grade = val_a in grades_set or val_a.isdigit()
                        is_b_grade = val_b in grades_set or val_b.isdigit()
                        
                        is_col_a_grade = 'grade' in col_a.lower()
                        is_col_b_grade = 'grade' in col_b.lower()
                        
                        if is_col_a_grade and is_b_grade:
                            filters[col_a] = val_b
                            filters[col_b] = val_a
                        elif is_col_b_grade and is_a_grade:
                            filters[col_a] = val_b
                            filters[col_b] = val_a
                        else:
                            filters[col_a] = val_a
                            filters[col_b] = val_b
                    else:
                        target_col = col_b
                        if val_b:
                            grades_set = {'K', 'KN', 'TK', 'PK', 'PK-4', 'PK-3', 'PK-5', '01', '02', '03', '04', '05', '06', '07', '08', '09', '10', '11', '12'}
                            is_b_grade = val_b in grades_set or val_b.isdigit()
                            is_col_a_grade = 'grade' in col_a.lower()
                            is_col_b_grade = 'grade' in col_b.lower()
                            if is_col_a_grade and is_b_grade:
                                target_col = col_a
                            elif is_col_b_grade and not is_b_grade:
                                target_col = col_a
                        filters[target_col] = val_b
                else:
                    for c in x_cols_list:
                        filters[c] = x_val
        else:
            col_name = x_cols_list[0] if x_cols_list else (x_col_raw if isinstance(x_col_raw, str) else '')
            if col_name:
                filters[col_name] = x_val

    # assessment_compare: drill_col is the specific PL column (e.g.
    # test_2025_2026_Dibels_Reading_BOY_PL).  The series_val is the PL value
    # ("Above Benchmark").  Filter that column directly — it already encodes
    # the test, subject, window, and year so no extra filters are needed.
    drill_col = params.get('drill_col', '')
    series_val = params.get('series_val', '')
    if drill_col and series_val:
        filters[drill_col] = series_val
    elif series_val:
        group_col = chart.config.get('group_col', '')
        series_col = fmap.get('series_col', chart.config.get('stack_col', ''))
        
        # Check if it's a grouped + stacked chart series value (e.g. "Group — Stack")
        split_success = False
        if group_col and series_col:
            parts = split_composite_value(series_val, 2)
            if len(parts) == 2:
                cfg = chart.config or {}
                total_label = str(cfg.get('group_total_label', '') or 'Total')
                if cfg.get('show_group_total') and parts[0] == total_label:
                    # Total group aggregates across the stack column — drill into
                    # every stack value for the clicked group value (e.g. all
                    # grades for the clicked school year).
                    filters[group_col] = parts[1]
                else:
                    filters[group_col] = parts[0]
                    filters[series_col] = parts[1]
                split_success = True
        
        if not split_success and series_col:
            filters[series_col] = series_val

    # Post-process filters to ensure no keys contain commas (safety net split)
    final_filters = {}
    for key, val in filters.items():
        if isinstance(key, str) and ',' in key:
            sub_keys = [k.strip() for k in key.split(',') if k.strip()]
            if isinstance(val, str):
                sub_vals = split_composite_value(val, len(sub_keys))
                if len(sub_vals) == len(sub_keys):
                    for sk, sv in zip(sub_keys, sub_vals):
                        if sk:
                            final_filters[sk] = sv
                else:
                    # Try heuristic if 2 keys
                    if len(sub_keys) == 2:
                        col_a, col_b = sub_keys[0], sub_keys[1]
                        grades_set = {'K', 'KN', 'TK', 'PK', 'PK-4', 'PK-3', 'PK-5', '01', '02', '03', '04', '05', '06', '07', '08', '09', '10', '11', '12'}
                        is_val_grade = val in grades_set or str(val).isdigit()
                        is_col_a_grade = 'grade' in col_a.lower()
                        is_col_b_grade = 'grade' in col_b.lower()
                        if is_col_a_grade and is_val_grade:
                            final_filters[col_a] = val
                        elif is_col_b_grade and is_val_grade:
                            final_filters[col_b] = val
                        else:
                            for sk in sub_keys:
                                final_filters[sk] = val
                    else:
                        for sk in sub_keys:
                            final_filters[sk] = val
        else:
            final_filters[key] = val

    return final_filters


def _apply_user_access_filter(rows, cols, user):
    """Post-fetch filter: remove rows the user should not see.
    Only applies to non-admin users; checks for accessible student keys
    or permitted schools in the result columns.
    Returns (filtered_rows, cols).
    """
    if user.is_superuser:
        return rows, cols
    if getattr(user, 'is_project_admin', False):
        return rows, cols
    # Check all user roles for District/Admin access (not just active_role)
    user_roles = [r.name for r in user.roles.all()]
    unrestricted_names = {'Project Admin', 'District Admin', 'District View'}
    if any(name in unrestricted_names or 'District' in name for name in user_roles):
        return rows, cols

    # Try to match student identifiers in the columns
    def _bare(col):
        return str(col).split('.')[-1]

    key_cols = [c for c in cols if _bare(c) == 'stu_annual_key']
    ssid_cols = [c for c in cols if _bare(c) == 'ssid']
    local_id_cols = [c for c in cols if _bare(c) in ('student_id', 'local_student_id')]
    if not (key_cols or ssid_cols or local_id_cols):
        return rows, cols  # No student columns found — can't filter

    # Get accessible student keys
    accessible_keys = None
    has_accessible_method = hasattr(user, 'get_accessible_student_keys')
    if has_accessible_method:
        keys = user.get_accessible_student_keys()
        if keys is not None:
            accessible_keys = set(keys)

    caseload_ssids = set()
    caseload_student_ids = set()
    if getattr(user, 'active_caseload', False) and hasattr(
        user, 'get_counselor_caseload_identifiers'
    ):
        caseload_ssids, caseload_student_ids = user.get_counselor_caseload_identifiers()
        caseload_ssids = set(caseload_ssids or [])
        caseload_student_ids = set(caseload_student_ids or [])

    # Get permitted school IDs for school-level filtering
    permitted_schools = None
    has_school_filter = False
    if hasattr(user, 'active_school') and user.active_school:
        permitted_schools = {user.active_school.state_id}
        has_school_filter = True
    elif hasattr(user, 'schools') and isinstance(user.schools, list) and user.schools:
        permitted_schools = set(user.schools)
        has_school_filter = True
    else:
        # No schools assigned → user should see nothing (deny-by-default)
        has_school_filter = True

    school_id_cols = [c for c in cols if c in ('school_state_id', 'school_code', 'state_school_id')
                      or c.endswith('.school_state_id') or c.endswith('.school_code')]

    filtered = []
    for row in rows:
        # Check student key access (teacher-level / counselor caseload)
        if accessible_keys is not None:
            matched = False
            for col in key_cols:
                val = str(row.get(col, '')).strip()
                if val and val in accessible_keys:
                    matched = True
                    break
            if not matched and getattr(user, 'active_caseload', False):
                for col in ssid_cols:
                    val = str(row.get(col, '')).strip()
                    if val and val in caseload_ssids:
                        matched = True
                        break
                if not matched:
                    for col in local_id_cols:
                        val = str(row.get(col, '')).strip()
                        if val and val in caseload_student_ids:
                            matched = True
                            break
            if not matched:
                continue  # Skip — student not in the user's allowed roster

        # Check school access (school-level).  If permitted_schools is
        # None the user is truly unrestricted (already returned above).
        # An empty set means deny-all (no schools assigned).
        if has_school_filter:
            if not permitted_schools:
                continue  # Empty set → deny all
            if school_id_cols:
                matched = False
                for col in school_id_cols:
                    val = str(row.get(col, '')).strip()
                    if val and val in permitted_schools:
                        matched = True
                        break
                if not matched:
                    continue  # Skip — not in permitted school
            # If no school_id_cols found but has_school_filter, we can't
            # verify school membership.  Allow through (lenient).

        filtered.append(row)

    return filtered, cols


def _user_has_unrestricted_drill_access(user) -> bool:
    """True when _apply_user_access_filter() would be a no-op."""
    if not user:
        return True
    if getattr(user, 'is_superuser', False) or getattr(user, 'is_project_admin', False):
        return True
    try:
        roles = [r.name for r in user.roles.all()]
    except Exception:
        return False
    unrestricted = {'Project Admin', 'District Admin', 'District View'}
    return any(name in unrestricted or 'District' in name for name in roles)


def _drill_sql_string(value) -> str:
    text = str(value).replace('\\', '\\\\').replace("'", "''")
    return f"'{text}'"


def _try_sql_dataset_filtered_fetch(chart, ds, drill_filters, user):
    """Filter a custom-SQL dataset in ClickHouse before fetching rows.

    SQL-backed datasets are otherwise fetched in full and filtered in Python.
    That is prohibitively slow for large datasets such as iReady (~170k rows)
    and is even worse for the long-format program datasets. This fast path is
    limited to unrestricted users so row-level access control is never skipped.
    Returns ``(rows, columns, error)`` or ``None`` to use the standard path.
    """
    if not _user_has_unrestricted_drill_access(user):
        return None
    if not getattr(ds, 'source_sql', ''):
        return None
    if (chart.config or {}).get('one_row_per_stu_annual_key'):
        return None
    if chart.chart_type in ('progress_growth', 'date_series', 'dynamic_summary_table'):
        return None

    mappings = ds.column_mappings or {}
    alias_to_src = {}
    for src, alias in mappings.items():
        if isinstance(src, str) and isinstance(alias, str):
            alias_to_src[alias] = src
    for col in (ds.columns or []):
        if isinstance(col, str):
            alias_to_src.setdefault(col, col)

    filters = {
        k: v for k, v in (chart.source_filters or {}).items()
        if k not in set((chart.config or {}).get('drill_skip_source_filters') or [])
    }
    filters.update(drill_filters or {})
    if 'grade' in filters and 'grade_label' not in filters and 'grade_label' in alias_to_src:
        filters['grade_label'] = filters.pop('grade')

    conditions = []
    for key, value in filters.items():
        if not isinstance(key, str):
            continue
        src = alias_to_src.get(key)
        if not src:
            return None
        if isinstance(value, dict):
            return None
        values = value if isinstance(value, (list, tuple, set)) else [value]
        values = [str(v) for v in values if v is not None and str(v).strip() != '']
        if not values:
            continue
        if any(v == '(Blank)' for v in values):
            return None
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', src):
            return None
        literals = ', '.join(_drill_sql_string(v) for v in values)
        conditions.append(f'__drill_src."{src}" IN ({literals})')

    from dataviz.utils.compiler import apply_column_aliases, execute_compiled_query
    from dataviz.utils.data_loader import resolve_sql_year_placeholders

    source_sql, placeholder_err = resolve_sql_year_placeholders(ds.source_sql or '')
    if placeholder_err or not source_sql.strip():
        return None
    source_sql = source_sql.strip().rstrip(';')
    sql = f'SELECT * FROM ({source_sql}) AS __drill_src'
    if conditions:
        sql += ' WHERE ' + ' AND '.join(f'({c})' for c in conditions)
    try:
        result = execute_compiled_query(sql, [])
    except Exception:
        return None
    if result.get('error'):
        return None
    rows = apply_column_aliases(result.get('rows') or [], mappings)
    cols = list(rows[0].keys()) if rows else list(result.get('columns') or [])
    return rows, cols, None


@timed_fn('execute_drill_query')
def execute_drill_query(
    chart,
    drill_filters: dict,
    columns: list,
    user,
    page: int = 1,
    per_page: int = 50,
    sort_by: str = '',
    sort_dir: str = 'asc',
    column_filters: dict | None = None,
    extra_columns: list | None = None,
    cursor: str | None = None,
    export_all: bool = False,
) -> dict:
    """
    Run the chart's underlying query with drill_filters merged in.
    Supports sorting, per-column filtering, pagination, and extra columns
    beyond the original query.

    Returns {'rows', 'columns', 'all_columns', 'total_rows', 'page',
             'per_page', 'error'}.
    """
    # Optional student-level dataset for drill rows while the chart itself
    # renders from a pre-aggregated dataset.
    drill_dataset_id = (chart.config or {}).get('drill_dataset_id')
    if drill_dataset_id and chart.source_type == 'dataset':
        import copy as _copy
        chart = _copy.copy(chart)
        chart.source_id = int(drill_dataset_id)

    # dynamic_summary_table (calculations mode): extract calc sentinels before
    # they leak into SQL filters; fetch value/threshold columns for post-filter.
    dyn_calc_value_col = None
    dyn_calc_thresholds = None
    if chart.chart_type in ('dynamic_summary_table', 'summary_table') and (
        'dyn_calc_value_col' in drill_filters or 'dyn_calc_thresholds' in drill_filters
    ):
        drill_filters = dict(drill_filters)
        dyn_calc_value_col = drill_filters.pop('dyn_calc_value_col', None)
        dyn_calc_thresholds = drill_filters.pop('dyn_calc_thresholds', None)
        extra_columns = list(extra_columns or [])
        if dyn_calc_value_col and dyn_calc_value_col not in extra_columns:
            extra_columns.append(dyn_calc_value_col)
        if isinstance(dyn_calc_thresholds, list):
            for _t in dyn_calc_thresholds:
                _tc = _t.get('col') if isinstance(_t, dict) else None
                if _tc and _tc not in extra_columns:
                    extra_columns.append(_tc)

    # date_series (Dates chart): extract the bucketed-date + value-col /
    # active-range sentinels before they leak into SQL filters, and ensure
    # the columns they need are fetched for the post-fetch filtering below.
    ds_date_val = None
    ds_value_col_required = None
    ds_active_enter_col = None
    ds_active_leave_col = None
    if chart.chart_type == 'date_series' and (
        'ds_date_val' in drill_filters or 'ds_value_col_required' in drill_filters or 'ds_active_line_id' in drill_filters
    ):
        drill_filters = dict(drill_filters)
        ds_date_val = drill_filters.pop('ds_date_val', None)
        ds_value_col_required = drill_filters.pop('ds_value_col_required', None)
        ds_active_line_id = drill_filters.pop('ds_active_line_id', None)
        cfg = chart.config
        extra_columns = list(extra_columns or [])
        if ds_active_line_id:
            _line = next(
                (l for l in cfg.get('ds_lines', []) if (l.get('id') or l.get('label')) == ds_active_line_id),
                None,
            )
            if _line:
                ds_active_enter_col = _line.get('enter_col', '')
                ds_active_leave_col = _line.get('leave_col', '')
        for fk in (cfg.get('ds_date_col', ''), ds_value_col_required or '', ds_active_enter_col or '', ds_active_leave_col or ''):
            if fk and fk not in extra_columns:
                extra_columns.append(fk)

    # progress_growth: extract the pg_cat sentinel before it leaks into SQL
    # filters, and ensure the before/after PL columns are fetched.
    pg_cat_filter = None
    pg_x_blank_col = None
    if 'pg_cat' in drill_filters and chart.chart_type == 'progress_growth':
        drill_filters = dict(drill_filters)          # don't mutate caller's dict
        pg_cat_filter = drill_filters.pop('pg_cat')
        pg_x_blank_col = drill_filters.pop('pg_x_blank', None)
        cfg = chart.config
        extra_columns = list(extra_columns or [])
        for fk in (cfg.get('pg_before_col', ''), cfg.get('pg_after_col', ''), pg_x_blank_col or ''):
            if fk and fk not in extra_columns:
                extra_columns.append(fk)

    # Matrix mode: before_val + after_val = exact cell transition filter.
    pg_before_val = None
    pg_after_val  = None
    if 'pg_before_val' in drill_filters and chart.chart_type == 'progress_growth':
        drill_filters = dict(drill_filters)
        pg_before_val = drill_filters.pop('pg_before_val')
        pg_after_val  = drill_filters.pop('pg_after_val', '')
        cfg = chart.config
        extra_columns = list(extra_columns or [])
        for fk in (cfg.get('pg_before_col', ''), cfg.get('pg_after_col', '')):
            if fk and fk not in extra_columns:
                extra_columns.append(fk)

    # Cache the raw fetch (everything above this point only affects which
    # filters/extra_columns we fetch with — already baked into the key below).
    # Scoped per-user exactly like data_loader.py:_run_saved_query_sql, since
    # drill-through (unlike chart rendering) applies row-level access control
    # — role, school, and even per-teacher restrictions can change the rows
    # returned for the same chart+filters.
    user_part = _drill_user_part(user)
    raw_dataset_source = False
    if chart.source_type == 'dataset' and chart.source_id:
        # Preserve the source-type decision across fetch-cache hits so
        # SQL-backed datasets still receive their post-fetch click filters.
        from dataviz.models import Dataset as _Dataset
        raw_dataset_source = _Dataset.objects.filter(
            pk=chart.source_id,
        ).values_list('source_type', flat=True).first() == _Dataset.SOURCE_SQL
    _fetch_hash = _drill_fetch_hash(chart, drill_filters, extra_columns)
    sql_paginate = _can_sql_paginate_drill(chart, drill_filters, sort_by) and not export_all
    if sql_paginate:
        _fetch_hash = f"{_fetch_hash}:p{page}:c{cursor or ''}:n{per_page}:s{sort_by}:{sort_dir}"
    updated_ts = int(chart.updated_at.timestamp())
    sync_v = cache.get('analytics:clickhouse_sync_version', 'legacy')
    _drill_cache_key = f"drill_fetch:{sync_v}:{chart.pk}:{updated_ts}:{chart.source_type}:{_fetch_hash}{user_part}"
    _cached_fetch = cache.get(_drill_cache_key)
    sql_total_rows = None

    if _cached_fetch is not None:
        rows, cols, error = _cached_fetch
    elif chart.source_type == 'sql':
        result = run_raw_sql(chart.source_sql)
        rows = result.get('rows', [])
        cols = result.get('columns', [])
        error = result.get('error')
        # Post-fetch user access filtering for SQL-source charts
        if user and rows and not error:
            rows, cols = _apply_user_access_filter(rows, cols, user)
    elif chart.source_type == 'columns':
        # Column Picker source: merge source_filters + drill_filters
        merged_filters = dict(chart.source_filters or {})
        merged_filters.update(drill_filters)
        selected_columns = chart.config.get('selected_columns', [])
        # Append extra columns for drill table
        if extra_columns:
            sel_set = set(selected_columns)
            for c in extra_columns:
                if c not in sel_set:
                    selected_columns.append(c)
                    sel_set.add(c)
        result = run_column_query(
            selected_columns, merged_filters, user=user, apply_user_filters=True,
            limit=per_page if _can_sql_paginate_drill(chart, drill_filters, sort_by) else None,
            offset=(page - 1) * per_page if _can_sql_paginate_drill(chart, drill_filters, sort_by) and not cursor else None,
            order_by=sort_by if _can_sql_paginate_drill(chart, drill_filters, sort_by) and sort_by else None,
            cursor=cursor if _can_sql_paginate_drill(chart, drill_filters, sort_by) else None,
        )
        rows = result.get('rows', [])
        cols = result.get('columns', [])
        error = result.get('error')
        if result.get('total_rows') is not None:
            sql_total_rows = result.get('total_rows')
    elif chart.source_type == 'dataset':
        from dataviz.models import Dataset
        from dataviz.utils.compiler import compile_dataset_to_sql, execute_compiled_query, execute_compiled_query_aliased, COLUMN_WHITELIST, get_columns_for_table, generate_column_aliases
        from dataviz.utils.data_loader import enrich_drill_rows as _enrich_drill_rows
        try:
            ds = Dataset.objects.get(pk=chart.source_id)
        except Dataset.DoesNotExist:
            rows = []
            cols = []
            error = 'Dataset not found'
        else:
            one_per_sak = bool((chart.config or {}).get('one_row_per_stu_annual_key'))
            if getattr(ds, 'source_type', Dataset.SOURCE_VISUAL) == Dataset.SOURCE_SQL:
                from dataviz.utils.compiler import load_dataset_result
                fast = _try_sql_dataset_filtered_fetch(chart, ds, drill_filters, user)
                if fast is not None:
                    rows, cols, error = fast
                else:
                    # SQL-backed datasets are intentionally fetched without an
                    # application LIMIT: the authored SQL defines the source
                    # population, and drill filters must be applied to that full
                    # result before row pagination below.
                    ds_result = load_dataset_result(ds, apply_aliases=True, one_per_sak=one_per_sak)
                    error = ds_result.get('error')
                    if error:
                        rows = []
                        cols = []
                    else:
                        rows = ds_result.get('rows', [])
                        cols = list(rows[0].keys()) if rows else (ds_result.get('columns') or [])
                        if user and rows:
                            rows, cols = _apply_user_access_filter(rows, cols, user)
            else:
                merged_filters = dict(chart.source_filters or {})
                merged_filters.update(drill_filters)

                # Map standard keys in merged_filters to "table.column" format for compile_dataset_to_sql
                active_tables = {ds.base_table}
                for j in (ds.joins or []):
                    if j.get('table'):
                        active_tables.add(j['table'])

                def _allowed_columns(tbl: str) -> set:
                    return set(get_columns_for_table(tbl)) | set(COLUMN_WHITELIST.get(tbl, set()))

                # Resolve all filter keys (bare exploration names, JSONB key suffixes,
                # clean aliases from column_mappings, or already-qualified table.column)
                # into the table.column format required by compile_dataset_to_sql.
                from dataviz.utils.compiler import resolve_dataset_filters as _resolve_filters
                from dataviz.utils.status_filter import prepare_interactive_filters
                dataset_filters, status_val = prepare_interactive_filters(merged_filters, ds, active_tables)

                # Extract school_year for the explorer fallback (used below when yr_col
                # is absent from the dataset columns).
                school_year = None
                for fk, fval in merged_filters.items():
                    if fk.split('.')[-1] == 'school_year':
                        school_year = fval
                        break
            
                # Find the best student identifier, year, and annual key columns whitelisted in active tables
                student_identifier_col = None
                for tbl in ['current_student', 'student_enroll', 'results', 'student_marks_list', 'schedule_list']:
                    if tbl in active_tables and 'ssid' in COLUMN_WHITELIST.get(tbl, {}):
                        student_identifier_col = f"{tbl}.ssid"
                        break
                if not student_identifier_col and 'ssid' in COLUMN_WHITELIST.get(ds.base_table, {}):
                    student_identifier_col = f"{ds.base_table}.ssid"
            
                if not student_identifier_col:
                    for tbl in ['current_student', 'student_enroll', 'schedule_list', 'student_marks_list', 'results']:
                        if tbl in active_tables and 'student_id' in COLUMN_WHITELIST.get(tbl, {}):
                            student_identifier_col = f"{tbl}.student_id"
                            break
                    if not student_identifier_col and 'student_id' in COLUMN_WHITELIST.get(ds.base_table, {}):
                        student_identifier_col = f"{ds.base_table}.student_id"

                if not student_identifier_col:
                    student_identifier_col = f"{ds.base_table}.ssid"

                key_col = None
                for tbl in ['current_student', 'student_enroll', 'schedule_list', 'student_marks_list']:
                    if tbl in active_tables and 'stu_annual_key' in COLUMN_WHITELIST.get(tbl, {}):
                        key_col = f"{tbl}.stu_annual_key"
                        break
                if not key_col and 'stu_annual_key' in COLUMN_WHITELIST.get(ds.base_table, {}):
                    key_col = f"{ds.base_table}.stu_annual_key"

                yr_col = None
                for tbl in ['current_student', 'student_enroll', 'results', 'schedule_list', 'student_marks_list', 'tests']:
                    if tbl in active_tables and 'school_year' in COLUMN_WHITELIST.get(tbl, {}):
                        yr_col = f"{tbl}.school_year"
                        break
                if not yr_col and 'school_year' in COLUMN_WHITELIST.get(ds.base_table, {}):
                    yr_col = f"{ds.base_table}.school_year"

                dataset_columns = list(ds.columns or [])
                if student_identifier_col not in dataset_columns:
                    dataset_columns.append(student_identifier_col)
                if key_col and key_col not in dataset_columns:
                    dataset_columns.append(key_col)
                if yr_col and yr_col not in dataset_columns:
                    dataset_columns.append(yr_col)

                # Ensure base student columns from current_student are included upfront
                # so ClickHouse fetches them in a single query and eliminates secondary enrichment queries
                if 'current_student' in active_tables:
                    for base_col in ['student_id', 'student_name', 'grade', 'school']:
                        base_ref = f"current_student.{base_col}"
                        if base_ref not in dataset_columns and base_col not in dataset_columns:
                            dataset_columns.append(base_ref)

                # Dynamically select any filtered dataset columns so they are returned in the rows
                for fk in dataset_filters:
                    if fk not in dataset_columns:
                        parts = fk.split('.', 1)
                        if len(parts) == 2:
                            tbl, col = parts
                            if tbl in active_tables and (col in _allowed_columns(tbl) or col.split('->', 1)[0] in _allowed_columns(tbl)):
                                dataset_columns.append(fk)

                class MockDataset:
                    def __init__(self, original, columns):
                        self.base_table = original.base_table
                        self.distinct = original.distinct
                        self.joins = original.joins
                        self.filters = original.filters
                        self.status_filter = getattr(original, 'status_filter', None)
                        self.columns = columns
                        orig_mappings = getattr(original, 'column_mappings', None) or {}
                        self.column_mappings = generate_column_aliases(columns, orig_mappings)
                        self.updated_at = getattr(original, 'updated_at', None)
            
                mock_ds = MockDataset(ds, dataset_columns)
                one_per_sak = bool((chart.config or {}).get('one_row_per_stu_annual_key'))
                ds_page = sql_paginate and not one_per_sak
                ds_order = None
                if ds_page and sort_by and '.' in sort_by:
                    ds_order = [{'column': sort_by, 'direction': (sort_dir or 'asc')}]
                if ds_page:
                    count_sql, count_params = compile_dataset_to_sql(
                        mock_ds, user=user, interactive_filters=dataset_filters,
                        limit=None, status_filter=status_val,
                        one_row_per_stu_annual_key=False, order_by=ds_order,
                    )
                    count_result = execute_compiled_query(
                        f'SELECT COUNT(*) AS n FROM ({count_sql}) AS _drill_cnt',
                        count_params,
                    )
                    if count_result.get('error') or not count_result.get('rows'):
                        ds_page = False
                    else:
                        sql_total_rows = int(next(iter(count_result['rows'][0].values())) or 0)
                sql, params = compile_dataset_to_sql(
                    mock_ds, user=user, interactive_filters=dataset_filters,
                    limit=per_page if ds_page else None,
                    offset=(page - 1) * per_page if ds_page else None,
                    status_filter=status_val,
                    one_row_per_stu_annual_key=one_per_sak,
                    order_by=ds_order,
                )
                # Use aliased executor so column_mappings are applied to result keys
                _col_mappings = getattr(mock_ds, 'column_mappings', {}) or {}
                ds_result = execute_compiled_query_aliased(sql, params, _col_mappings)
                if one_per_sak and not ds_result.get('error') and ds_result.get('rows'):
                    from dataviz.utils.compiler import dedupe_rows_by_stu_annual_key
                    ds_result = dict(ds_result)
                    ds_result['rows'] = dedupe_rows_by_stu_annual_key(ds_result['rows'])
                    ds_result['row_count'] = len(ds_result['rows'])
            
                error = ds_result.get('error')
                if error:
                    rows = []
                    cols = []
                else:
                    ds_rows = ds_result.get('rows', [])
                    keys = []
                    if key_col:
                        _key_alias = _col_mappings.get(key_col, key_col.split('.')[-1])
                        keys = list(set(str(r.get(_key_alias) or '').strip() for r in ds_rows))
                        keys = [k for k in keys if k]
                
                    ssids = []
                    if student_identifier_col:
                        _sid_alias = _col_mappings.get(student_identifier_col, student_identifier_col.split('.')[-1])
                        ssids = list(set(str(r.get(_sid_alias) or '').strip() for r in ds_rows))
                        ssids = [s for s in ssids if s]

                    # Determine default columns from the dataset columns if none are requested
                    if not extra_columns:
                        ds_cols = []
                        for c in (ds.columns or []):
                            col_name = _col_mappings.get(c, c.split('.')[-1])
                            if col_name not in ds_cols:
                                ds_cols.append(col_name)
                        for base_col in ['student_id', 'student_name', 'grade', 'school', 'school_year']:
                            if base_col not in ds_cols:
                                ds_cols.append(base_col)
                        # Include all column_mappings aliases so the explorer
                        # fetches assessment scores via its results/tests join logic.
                        for alias in (ds.column_mappings or {}).values():
                            if alias and alias not in ds_cols:
                                ds_cols.append(alias)
                        extra_columns = ds_cols
                    else:
                        # Map any prefixed columns in extra_columns to clean column names
                        clean_extra_cols = []
                        for c in extra_columns:
                            clean_col = c.split('.')[-1]
                            if clean_col not in clean_extra_cols:
                                clean_extra_cols.append(clean_col)
                        extra_columns = clean_extra_cols
                
                    if not ssids and not keys:
                        rows = []
                        cols = extra_columns or []
                    else:
                        explorer_filters = {}
                        if status_val is None:
                            explorer_filters['status'] = []
                        elif status_val != 'Active':
                            explorer_filters['status'] = status_val

                        if yr_col:
                            _yr_alias = _col_mappings.get(yr_col, yr_col.split('.')[-1])
                            years = list(set(str(r.get(_yr_alias) or '').strip() for r in ds_rows))
                            years = [y for y in years if y]
                            if years:
                                explorer_filters['school_year'] = years
                        elif school_year:
                            explorer_filters['school_year'] = school_year

                        rows = [dict(r) for r in ds_rows]
                        rows, cols, error = _enrich_drill_rows(
                            rows, extra_columns or [], explorer_filters, user=user,
                        )
                        if not error:
                            ordered_cols = []
                            for c in dataset_columns:
                                clean_c = _col_mappings.get(c, c.split('.')[-1])
                                if clean_c not in ordered_cols:
                                    ordered_cols.append(clean_c)
                            for c in cols:
                                if c not in ordered_cols:
                                    ordered_cols.append(c)
                            cols = ordered_cols
    else:
        # Merge saved source_filters with the click-derived drill_filters
        merged_filters = dict(chart.source_filters or {})
        merged_filters.update(drill_filters)
        result = run_saved_query(
            chart.source_id, merged_filters, user,
            extra_columns=extra_columns,
            apply_user_filters=True,
            limit=per_page if _can_sql_paginate_drill(chart, drill_filters, sort_by) else None,
            offset=(page - 1) * per_page if _can_sql_paginate_drill(chart, drill_filters, sort_by) and not cursor else None,
            order_by=sort_by if _can_sql_paginate_drill(chart, drill_filters, sort_by) and sort_by else None,
            cursor=cursor if _can_sql_paginate_drill(chart, drill_filters, sort_by) else None,
        )
        rows = result.get('rows', [])
        cols = result.get('columns', [])
        error = result.get('error')
        if result.get('total_rows') is not None:
            sql_total_rows = result.get('total_rows')

    if _cached_fetch is None and not error:
        cache.set(_drill_cache_key, (rows, cols, error), DRILL_CACHE_TTL)

    # Tier-2 cache: post-filtered row set (before UI column_filters / sort / page)
    _post_hash = _drill_post_hash(chart, _fetch_hash)
    _drill_post_key = f"drill_post:{sync_v}:{chart.pk}:{updated_ts}:{_post_hash}{user_part}"
    _cached_post = cache.get(_drill_post_key)

    if _cached_post is not None:
        rows, cols, all_columns = _cached_post
    else:
        # Post-fetch filtering for dynamic columns (test_* / mark_*).
        # The SQL data_loader skips these at the SQL level because the data
        # is fetched in a separate bulk phase.  We apply them here in Python.
        if rows and drill_filters:
            for fkey, fval in drill_filters.items():
                col_name = fkey.split('.')[-1]
                if not col_name.startswith(('test_', 'mark_')):
                    continue
                if isinstance(fval, list):
                    vals = set(str(v) for v in fval)
                    rows = [r for r in rows if str(r.get(col_name) or '\u2014').strip() in vals or
                            ('(Blank)' in vals and (not r.get(col_name) or r.get(col_name) == '\u2014'))]
                else:
                    target = str(fval).strip()
                    if target == '(Blank)':
                        rows = [r for r in rows if not r.get(col_name) or r.get(col_name) == '\u2014']
                    else:
                        rows = [r for r in rows if str(r.get(col_name) or '').strip() == target]

        # Raw SQL sources cannot receive safe predicates from the generic
        # compiler. Apply their click-derived equality filters and chart source filters
        # after the full source result is fetched, then paginate the filtered rows below.
        if rows and (drill_filters or getattr(chart, 'source_filters', None)) and (chart.source_type == 'sql' or raw_dataset_source):
            _skip_sf = set((chart.config or {}).get('drill_skip_source_filters') or [])
            combined_sf = {
                k: v for k, v in (getattr(chart, 'source_filters', None) or {}).items()
                if k not in _skip_sf
            }
            combined_sf.update(drill_filters)
            rows = _apply_drill_row_filters(rows, combined_sf)

        if rows and drill_filters and chart.chart_type in ('summary_table', 'dynamic_summary_table'):
            rows = _apply_drill_row_filters(rows, drill_filters)

        if rows and chart.chart_type in ('summary_table', 'dynamic_summary_table') and not (dyn_calc_value_col or dyn_calc_thresholds):
            _id_col = _find_id_col(rows[0])
            if _id_col:
                _seen: set = set()
                _deduped: list = []
                for _r in rows:
                    _k = _r.get(_id_col)
                    if _k not in _seen:
                        _seen.add(_k)
                        _deduped.append(_r)
                rows = _deduped

        rows = _deduplicate_count_drill_rows(rows, chart)

        if dyn_calc_value_col and rows:
            row_keys = list(rows[0].keys())
            calc_target_col = _resolve_drill_row_col(dyn_calc_value_col, row_keys)

            def _has_calc_value(v):
                if v is None:
                    return False
                s = str(v).strip()
                if not s or s in {'-', '\u2014', '\u2013', 'N/A', 'n/a', 'None', 'null', 'NULL'}:
                    return False
                return True

            rows = [r for r in rows if _has_calc_value(r.get(calc_target_col))]

        # A calculation column can carry numeric threshold filters (e.g.
        # "count of students with attendance_rate < 85").  Those rows were
        # already restricted by the row-group filter above; apply the
        # thresholds in Python so the drill matches exactly what the cell
        # counted, not the whole row group.
        if dyn_calc_thresholds and rows:
            row_keys = list(rows[0].keys())

            def _resolve_th_col(col):
                return _resolve_drill_row_col(col, row_keys)

            rows = _apply_dyn_calc_threshold_rows(rows, dyn_calc_thresholds, _resolve_th_col)

        # A calculation filter must be applied before collapsing joined rows;
        # otherwise an unmatched duplicate can hide the student record that
        # actually contributed to the calculation.
        if (dyn_calc_value_col or dyn_calc_thresholds) and rows and chart.chart_type in ('summary_table', 'dynamic_summary_table'):
            _id_col = _find_id_col(rows[0])
            if _id_col:
                _seen = set()
                _deduped = []
                for _r in rows:
                    _key = _r.get(_id_col)
                    if _key not in _seen:
                        _seen.add(_key)
                        _deduped.append(_r)
                rows = _deduped

        if rows and chart.chart_type == 'date_series' and (ds_date_val or ds_value_col_required or ds_active_enter_col):
            row_keys = list(rows[0].keys())
            from dataexploration.school_year_utils import resolve_relative_column_key

            def _norm_ds_col(c):
                return str(c).replace('-', '_').lower()

            _ds_key_map = {_norm_ds_col(k): k for k in row_keys}

            def _resolve_ds_col(col):
                if not col:
                    return col
                norm = _norm_ds_col(col)
                if norm in _ds_key_map:
                    return _ds_key_map[norm]
                resolved = resolve_relative_column_key(col)
                norm_res = _norm_ds_col(resolved)
                if norm_res in _ds_key_map:
                    return _ds_key_map[norm_res]
                clean = col.split('.')[-1]
                norm_clean = _norm_ds_col(clean)
                if norm_clean in _ds_key_map:
                    return _ds_key_map[norm_clean]
                return col

            if ds_active_enter_col:
                import pandas as pd
                from dataviz.utils.chart_builder import _ds_bucket_label_range
                date_bucket = (chart.config.get('ds_date_bucket') or 'day').strip().lower()
                start, end = _ds_bucket_label_range(ds_date_val, date_bucket) if ds_date_val else (None, None)
                enter_col = _resolve_ds_col(ds_active_enter_col)
                leave_col = _resolve_ds_col(ds_active_leave_col) if ds_active_leave_col else None
                if start is not None and enter_col:
                    # Pandas 2.3+ uses datetime64 series for parsed dates;
                    # normalize Python date boundaries before comparison.
                    start = pd.Timestamp(start)
                    end = pd.Timestamp(end)
                    enter_dt = pd.Series([r.get(enter_col) for r in rows])
                    enter_dt = pd.to_datetime(enter_dt, errors='coerce')
                    if leave_col:
                        leave_dt = pd.to_datetime(pd.Series([r.get(leave_col) for r in rows]), errors='coerce')
                    else:
                        leave_dt = pd.Series(pd.NaT, index=enter_dt.index)
                    mask = enter_dt.notna() & (enter_dt <= end) & (leave_dt.isna() | (leave_dt >= start))
                    rows = [r for r, keep in zip(rows, mask.tolist()) if keep]

                _id_col = _find_id_col(rows[0]) if rows else None
                if _id_col:
                    _seen: set = set()
                    _deduped: list = []
                    for _r in rows:
                        _k = _r.get(_id_col)
                        if _k not in _seen:
                            _seen.add(_k)
                            _deduped.append(_r)
                    rows = _deduped

            if ds_date_val and not ds_active_enter_col:
                date_col = _resolve_ds_col(chart.config.get('ds_date_col', ''))
                if date_col:
                    import pandas as pd
                    from dataviz.utils.chart_builder import _bucket_date_column
                    date_bucket = (chart.config.get('ds_date_bucket') or 'day').strip().lower()
                    bucketed = _bucket_date_column(pd.Series([r.get(date_col) for r in rows]), date_bucket)
                    rows = [r for r, b in zip(rows, bucketed) if b == ds_date_val]

            if ds_value_col_required and rows:
                value_col = _resolve_ds_col(ds_value_col_required)

                def _has_ds_value(v):
                    if v is None:
                        return False
                    s = str(v).strip()
                    if not s or s in {'-', '—', '–', 'N/A', 'n/a', 'None', 'null', 'NULL'}:
                        return False
                    return True

                rows = [r for r in rows if _has_ds_value(r.get(value_col))]

        if rows and chart.chart_type == 'progress_growth' and (pg_cat_filter or pg_before_val):
            cfg = chart.config
            before_col = cfg.get('pg_before_col', '')
            after_col = cfg.get('pg_after_col', '')
            pl_scale = cfg.get('pl_scale', [])
            if before_col and after_col:
                from dataviz.utils.chart_builder import (
                    _BLANK_PL_VALS,
                    _resolve_row_column,
                    classify_progress_growth_row,
                    filter_progress_growth_matrix_rows,
                    prepare_progress_growth_rows,
                )

                if pg_before_val:
                    rows, before_col, after_col = filter_progress_growth_matrix_rows(
                        rows, before_col, after_col, pg_before_val, pg_after_val,
                    )
                else:
                    rows, before_col, after_col, rank = prepare_progress_growth_rows(
                        rows, before_col, after_col, pl_scale=pl_scale or None,
                    )

                pg_display = cfg.get('pg_display', '')
                x_col = cfg.get('x_col', '') if pg_display in ('stacked_bar', 'grouped_bar') else ''
                if pg_x_blank_col:
                    blank_col = _resolve_row_column(list(rows[0].keys()) if rows else [], pg_x_blank_col)
                    rows = [r for r in rows if str(r.get(blank_col) or '').strip() in _BLANK_PL_VALS]
                elif x_col and x_col not in drill_filters:
                    x_col = _resolve_row_column(list(rows[0].keys()) if rows else [], x_col)
                    rows = [r for r in rows if str(r.get(x_col) or '').strip() not in _BLANK_PL_VALS]

                if pg_cat_filter:
                    rows = [
                        r for r in rows
                        if classify_progress_growth_row(r, before_col, after_col, rank) == pg_cat_filter
                    ]

        all_columns = list(cols)
        if not error:
            cache.set(_drill_post_key, (rows, cols, all_columns), DRILL_CACHE_TTL)

    # Per-column filters (from header filter dropdowns)
    if column_filters and rows:
        row_keys = list(rows[0].keys())
        for fkey, fvals in column_filters.items():
            if not fvals:
                continue
            allowed = set(fvals) if isinstance(fvals, list) else {fvals}
            target_key = _resolve_drill_row_col(fkey, row_keys)
            if not target_key or target_key not in row_keys:
                target_key = next((rk for rk in row_keys if rk.split('.')[-1].lower() == fkey.split('.')[-1].lower()), fkey)
            rows = [
                r for r in rows
                if str(r.get(target_key, '')) in allowed
                or (target_key in r and r.get(target_key) is None and '' in allowed)
            ]

    # Sorting (skip when SQL already ordered the page)
    if sort_by and rows and sql_total_rows is None:
        reverse = sort_dir.lower() == 'desc'

        def _sort_key(row):
            v = row.get(sort_by, '')
            if v is None:
                v = ''
            # Attempt numeric sort
            try:
                return (0, float(v))
            except (ValueError, TypeError):
                return (1, str(v).lower())

        rows.sort(key=_sort_key, reverse=reverse)

    # Apply column selection if provided
    if columns and rows:
        row_keys = list(rows[0].keys())
        col_to_row_key = {}
        for c in columns:
            c_clean = c.split('.')[-1].strip()
            if c in row_keys:
                col_to_row_key[c] = c
            elif c_clean in row_keys:
                col_to_row_key[c] = c_clean
            else:
                match = next((rk for rk in row_keys if rk.split('.')[-1].strip() == c_clean), None)
                if match:
                    col_to_row_key[c] = match

        keep_row_keys = set(col_to_row_key.values())
        for rk in row_keys:
            if rk.split('.')[-1].strip() in ('ssid', 'student_id', 'stu_annual_key'):
                keep_row_keys.add(rk)

        new_rows = []
        for r in rows:
            new_row = {}
            for c in columns:
                rk = col_to_row_key.get(c)
                if rk is not None and rk in r:
                    new_row[c] = r[rk]
            for rk in keep_row_keys:
                if rk in r and rk not in new_row:
                    new_row[rk] = r[rk]
            new_rows.append(new_row)
        rows = new_rows
        cols = [c for c in columns if c in col_to_row_key]

    # Add flat student identifier keys for template ease
    for r in rows:
        for k, v in list(r.items()):
            k_clean = k.split('.')[-1].lower()
            if k_clean in ('ssid', 'student_id', 'stu_annual_key') and k_clean not in r:
                r[k_clean] = v

    # ``stu_annual_key`` is an internal join/dedup key (and still used for
    # cursor pagination below) — never expose it as a drill column.
    cols = [c for c in cols if c.split('.')[-1] != 'stu_annual_key']
    all_columns = [c for c in all_columns if c.split('.')[-1] != 'stu_annual_key']

    total = sql_total_rows if sql_total_rows is not None else len(rows)
    if export_all:
        paged = rows
        total = len(rows)
    elif sql_total_rows is not None:
        paged = rows
    else:
        start = (page - 1) * per_page
        paged = rows[start:start + per_page]

    from clickhouse_utils.pagination import cursor_from_row
    sort_key = (sort_by.split('.')[-1] if sort_by else '') or 'stu_annual_key'
    next_cursor = cursor_from_row(paged[-1], sort_key, sort_dir) if paged else ''

    return {
        'rows': paged,
        'columns': cols,
        'all_columns': all_columns,
        'total_rows': total,
        'page': page,
        'per_page': per_page,
        'next_cursor': next_cursor,
        'error': error,
    }


def get_column_distinct_values(chart, drill_filters: dict, column: str, user) -> list:
    """
    Return the distinct non-empty values for *column* from the drill query
    result set.  Used to populate the header filter dropdowns.
    """
    user_part = _drill_user_part(user)
    _fetch_hash = _drill_fetch_hash(chart, drill_filters, None)
    updated_ts = int(chart.updated_at.timestamp())
    _post_hash = _drill_post_hash(chart, _fetch_hash)
    sync_v = cache.get('analytics:clickhouse_sync_version', 'legacy')
    _drill_post_key = f"drill_post:{sync_v}:{chart.pk}:{updated_ts}:{_post_hash}{user_part}"
    distinct_cache_key = f"drill_distinct:{_drill_post_key}:{column}"
    cached_distinct = cache.get(distinct_cache_key)
    if cached_distinct is not None:
        return cached_distinct

    cached = cache.get(_drill_post_key)
    if cached is None:
        execute_drill_query(chart, drill_filters, columns=[], user=user, page=1, per_page=50)
        cached = cache.get(_drill_post_key)
    rows = cached[0] if cached else []

    seen = set()
    out = []
    for r in rows:
        v = str(r.get(column, ''))
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    out.sort(key=str.lower)
    cache.set(distinct_cache_key, out, DRILL_CACHE_TTL)
    return out


def get_all_available_columns(chart, user) -> list:
    """
    Return the full universe of column keys that can be added to the drill
    table.
    For datasets, this is restricted to the columns defined in the dataset (along
    with their mapped aliases).
    For raw SQL, it is restricted to the columns returned by the query.
    For standard explorer queries, it is the full data exploration column list.
    """
    if chart.source_type == 'dataset' and chart.source_id:
        from dataviz.models import Dataset
        try:
            ds = Dataset.objects.get(pk=chart.source_id)
            cols = []
            # Add dataset columns (cleaned to unqualified)
            for c in (ds.columns or []):
                cols.append(c.split('.')[-1])
            # Add any mapped aliases
            for alias in (ds.column_mappings or {}).values():
                if alias and alias.split('.')[-1] not in cols:
                    cols.append(alias.split('.')[-1])
            # Include standard base columns that are automatically merged in datasets
            for c in ['student_id', 'student_name', 'grade', 'school', 'school_year', 'ssid']:
                if c not in cols:
                    cols.append(c)
            return cols
        except Dataset.DoesNotExist:
            return []
            
    elif chart.source_type == 'sql':
        # For raw SQL, we can't join other tables. The only available columns
        # are those returned by the query.
        from dataviz.utils.data_loader import run_raw_sql
        result = run_raw_sql(chart.source_sql)
        cols = [c.split('.')[-1] for c in result.get('columns', [])]
        return cols

    # Default: data exploration columns
    from dataexploration.constants import COLUMN_DEFINITIONS
    if isinstance(COLUMN_DEFINITIONS, dict):
        base = list(COLUMN_DEFINITIONS.keys())
    else:
        base = [k for k, _v in COLUMN_DEFINITIONS]

    # Dynamic columns from the saved query's config
    dynamic = []
    if chart.source_type == 'query' and chart.source_id:
        from dataexploration.models import SavedQuery
        try:
            sq = SavedQuery.objects.get(pk=chart.source_id)
            for c in (sq.config or {}).get('columns', []):
                if c.startswith(('test_', 'mark_')) and c not in base:
                    dynamic.append(c)
        except SavedQuery.DoesNotExist:
            pass

    return base + dynamic
