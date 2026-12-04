"""Helpers for page-level filter keys.

Standard page filters use ``pf_<column>``.  Filters sourced from a custom
dataset are scoped to that dataset (``pf_ds<id>__<column>``) so a dataset
column can coexist with a standard column of the same name.
"""
import re

_DATASET_KEY_RE = re.compile(r'^ds(\d+)__(.+)$')


def page_filter_key(source_col, dataset_id=None):
    """Return the query-string key (without the ``pf_`` prefix) for a filter."""
    if dataset_id:
        return f'ds{int(dataset_id)}__{source_col}'
    return source_col


def resolve_page_filters_for_chart(filters, chart):
    """Drop dataset-scoped filters that do not target *chart*'s dataset.

    Generic filters are applied first, then dataset-scoped filters, so a
    dataset-specific value overrides a generic same-name filter for the chart
    that uses that dataset.
    """
    generic = {}
    scoped = {}
    chart_ds_id = None
    if chart is not None and getattr(chart, 'source_type', None) == 'dataset':
        chart_ds_id = getattr(chart, 'source_id', None)

    for key, val in (filters or {}).items():
        match = _DATASET_KEY_RE.match(str(key))
        if not match:
            generic[key] = val
            continue
        if chart_ds_id is not None and str(chart_ds_id) == match.group(1):
            scoped[match.group(2)] = val

    generic.update(scoped)
    return generic
