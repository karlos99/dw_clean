/* chart-builder-preview.js — Alpine component methods: preview, save, save-and-attach, describe, config builder, flash */

function chartBuilderPreviewMethods(urls) {
  // urls injected from the template: { preview, save, saveAndAttach, describe }
  function getCsrf() {
    return document.querySelector('[name=csrfmiddlewaretoken]')?.value || '';
  }

  return {
    _lastPreviewTime: 0,
    _previewAbortCtrl: null,
    drillStatus: null,

    _updateDrillStatus(containerEl) {
      const c = containerEl || this.$refs.previewContainer;
      const cc = c?.querySelector('.chart-container');
      if (cc && window.getChartDrillStatus) {
        this.drillStatus = window.getChartDrillStatus(cc);
      } else {
        this.drillStatus = null;
      }
    },

    _applyPreviewHtml(html) {
      this.previewHtml = html;
      this.previewLoading = false;
      this.$nextTick(() => {
        const c = this.$refs.previewContainer;
        if (!c) return;
        c.innerHTML = html;
        if (this.containerWidth || this.containerHeight) {
          const cc = c.querySelector('.chart-container');
          if (cc) {
            if (this.containerWidth)  cc.style.width  = this.containerWidth  + 'px';
            if (this.containerHeight) cc.style.height = this.containerHeight + 'px';
          }
        }
        if (window.initAllCharts) window.initAllCharts();
        const el = c.querySelector('[data-series-names]');
        if (el) {
          try {
            const names = JSON.parse(el.dataset.seriesNames || '[]');
            this.stackOrderAvail = names;
            if (this.stackOrder.length !== names.length || !names.every(n => this.stackOrder.includes(n))) {
              this.stackOrder = [...names];
            }
          } catch (_) {}
          try {
            const categories = JSON.parse(el.dataset.categoryNames || '[]');
            if (categories.length) {
              this.categoryOrderAvail = categories;
              if (this.categoryOrder.length !== categories.length || !categories.every(c => this.categoryOrder.includes(c))) {
                this.categoryOrder = [...categories];
              }
            } else {
              this.categoryOrderAvail = [];
            }
          } catch (_) {}
          try {
            const aliasKeys = JSON.parse(el.dataset.xAliasKeys || '[]');
            this.xValueAliasAvail = Array.isArray(aliasKeys) ? aliasKeys : [];
          } catch (_) {
            this.xValueAliasAvail = [];
          }
          try {
            const headerKeys = JSON.parse(el.dataset.colHeaderKeys || '[]');
            this.colHeaderAliasAvail = Array.isArray(headerKeys) ? headerKeys.map(String) : [];
          } catch (_) {
            this.colHeaderAliasAvail = [];
          }
          try {
            const availCats = JSON.parse(el.dataset.acAvailCats || '[]');
            const availPl   = JSON.parse(el.dataset.acAvailPl   || '[]');
            if (availCats.length) this.acAvailCats = availCats;
            if (availPl.length)   this.acAvailPl   = availPl;
          } catch (_) {}
          try {
            const queryCols = JSON.parse(el.dataset.queryColumns || '[]');
            this.queryColumns = queryCols.map(c => c.split('.').pop());
          } catch (_) {}
          try {
            const pRows = JSON.parse(el.dataset.previewRows || '[]');
            this.previewTableRows = Array.isArray(pRows) ? pRows : [];
            this.previewRowCount = parseInt(el.dataset.previewRowCount || '0', 10) || this.previewTableRows.length;
            if (this.previewTableRows.length > 0) {
              this.previewTableCols = Object.keys(this.previewTableRows[0]);
            } else {
              this.previewTableCols = [];
            }
          } catch (_) {
            this.previewTableRows = [];
            this.previewTableCols = [];
          }
        }
        if (!c._hasPointListener) {
          c._hasPointListener = true;
          c.addEventListener('chartPointClicked', (e) => {
            this.selectedPreviewPoint = e.detail;
          });
        }
        // initAllCharts is lazy via IntersectionObserver; poll briefly for drill status.
        this._updateDrillStatus(c);
        setTimeout(() => this._updateDrillStatus(c), 120);
      });
    },

    /* ─── Preview ────────────────────────────────────────── */
    async doPreview() {
      if (!this.canPreview) return;
      const now = Date.now();
      if (now - this._lastPreviewTime < 400) {
        clearTimeout(this._autoTimer);
        this._autoTimer = setTimeout(() => {
          if (this.canPreview && !this.previewLoading) this.doPreview();
        }, 400 - (now - this._lastPreviewTime) + 20);
        return;
      }
      this._lastPreviewTime = now;

      // Cancel any in-flight preview request
      if (this._previewAbortCtrl) this._previewAbortCtrl.abort();
      this._previewAbortCtrl = new AbortController();

      // Don't blank previewHtml — keep the old preview visible so the user
      // never sees a flash and the fast style path stays active between fetches.
      this.previewLoading = true;
      try {
        const fd = new FormData(document.getElementById('chart-form'));
        const r = await fetch(urls.preview, {
          method: 'POST',
          headers: { 'X-CSRFToken': getCsrf() },
          body: fd,
          signal: this._previewAbortCtrl.signal,
        });
        const html = await r.text();
        this._applyPreviewHtml(html);
        this.fetchAutoDescription();
        return;
      } catch (e) {
        if (e.name === 'AbortError') { this.previewLoading = false; return; }
        const msg = `<div class="text-red-600 text-sm p-4">Preview failed: ${e.message}</div>`;
        this.previewHtml = msg;
        this.drillStatus = null;
        if (this.$refs.previewContainer) this.$refs.previewContainer.innerHTML = msg;
      }
      this.previewLoading = false;
    },

    /* ─── Save ───────────────────────────────────────────── */
    async doSave() {
      if (!this.name.trim()) { this._flash('Enter a chart name first', true); return; }
      this.saving = true; this.statusMsg = '';
      try {
        const fd = new FormData(document.getElementById('chart-form'));
        const r = await fetch(urls.save, {
          method: 'POST', headers: { 'X-CSRFToken': getCsrf() }, body: fd,
        });
        if (r.ok) {
          this._flash('Saved!', false);
          const text = await r.text();
          try {
            const data = JSON.parse(text);
            if (data.chart?.id) {
              if (!this.chartId) {
                history.replaceState(null, '', `/dataviz/charts/${data.chart.id}/edit/`);
              }
              this.chartId = data.chart.id;
            }
          } catch (_) {
            const m = text.match(/charts\/(\d+)\/edit/);
            if (m) {
              if (!this.chartId) {
                history.replaceState(null, '', `/dataviz/charts/${m[1]}/edit/`);
              }
              this.chartId = parseInt(m[1]);
            }
          }
          if (this.chartId && this.canPreview) {
            await this.doPreview();
          }
        } else {
          this._flash(await r.text() || 'Save failed', true);
        }
      } catch (e) { this._flash('Error: ' + e.message, true); }
      this.saving = false;
    },

    /* ─── Save & Add to Page ─────────────────────────────── */
    async doSaveAndAttach() {
      if (!this.name.trim()) { this._flash('Enter a chart name first', true); return; }
      if (!this.targetPageId) { this._flash('Select a target page', true); return; }
      this.saving = true;
      try {
        const fd = new FormData(document.getElementById('chart-form'));
        const payload = Object.fromEntries(fd.entries());
        payload.target_page_id = this.targetPageId;
        payload.chart_type = this.chartType;
        payload.config = this._buildConfig();
        payload.school_filter_mode = this.schoolFilterMode;
        payload.source_filters = this.cleanSourceFilters();
        payload.source_type = this.sourceType;
        if (this.sourceType === 'columns') payload.selected_columns = this.explorerSelected;
        if (this.chartId) payload.id = this.chartId;
        const r = await fetch(urls.saveAndAttach, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrf() },
          body: JSON.stringify(payload),
        });
        const data = await r.json();
        if (data.success) {
          this._flash('Chart saved and added to page!', false);
          this.saveAndAttachOpen = false;
          this.targetPageId = '';
          if (data.chart?.id) {
            this.chartId = data.chart.id;
            if (!window.location.href.includes('/edit/')) {
              history.replaceState(null, '', `/dataviz/charts/${data.chart.id}/edit/`);
            }
          }
        } else {
          this._flash(data.error || 'Save failed', true);
        }
      } catch (e) {
        this._flash('Error: ' + e.message, true);
      }
      this.saving = false;
    },

    /* ─── Auto Description ───────────────────────────────── */
    async fetchAutoDescription() {
      if (!this.chartType) return;
      // Throttle: only re-fetch description every 30 seconds
      const now = Date.now();
      if (this._lastDescFetch && now - this._lastDescFetch < 30000) return;
      this._lastDescFetch = now;
      try {
        const cfg = this._buildConfig();
        const r = await fetch(urls.describe, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrf() },
          body: JSON.stringify({ chart_config: cfg, column_definitions: {} }),
        });
        const data = await r.json();
        if (data.success) this.autoDescription = data.description;
      } catch (_) {}
    },

    /* ─── Config builder ─────────────────────────────────── */
    _buildConfig() {
      const isSankey = this.chartType === 'sankey';
      const xColStr = isSankey && this.skPathCol ? this.skPathCol : this.xCols.join(',');
      const seriesColStr = this.seriesCols.join(',');
      return {
        chart_type: this.chartType,
        x_col: xColStr,
        x_date_bucket: this.xDateBucket,
        sk_path_col: isSankey ? this.skPathCol : '',
        sk_path_format: this.skPathFormat,
        sk_stages: this.skStagesParsed,
        sk_stage_cols: isSankey ? this.skStageColsParsed : [],
        sk_exclude_hs_from_grade8: !!this.skExcludeHsGrade8,
        sk_stage_labels: this.skStageLabelsParsed,
        sk_colleges_key: this.skCollegesKey,
        sk_college_name_key: this.skCollegeNameKey,
        sk_max_college_steps: Number(this.skMaxCollegeSteps) || 0,
        sk_collapse_college: !!this.skCollapseCollege,
        sk_blank_label: this.skBlankLabel,
        sk_college_types: this.skCollegeTypes,
        sk_college_systems: this.skCollegeSystems,
        sk_college_filter_scope: this.skCollegeFilterScope,
        sk_college_type_source: this.skCollegeTypeSource,
        sk_college_system_source: this.skCollegeSystemSource,
        sk_college_control_source: this.skCollegeControlSource,
        sk_college_state_source: this.skCollegeStateSource,
        sk_min_link_value: Number(this.skMinLinkValue) || 0,
        sk_max_nodes: Number(this.skMaxNodes) || 0,
        sk_node_align: this.skNodeAlign,
        sk_orient: this.skOrient,
        sk_label_mode: this.skLabelMode,
        sk_show_labels: !!this.skShowLabels,
        sk_label_width: Number(this.skLabelWidth) || 0,
        sk_label_box: !!this.skLabelBox,
        sk_label_position: this.skLabelPosition,
        sk_right_padding: Number(this.skRightPadding) || 18,
        sk_curveness: Number(this.skCurveness),
        sk_color_mode: this.skColorMode,
        sk_order_mode: this.skOrderMode,
        sk_link_color_mode: this.skLinkColorMode,
        sk_top_per_stage: this.skGroupSmall ? (Number(this.skTopPerStage) || 18) : 0,
        sk_group_after_stage: Number(this.skGroupAfterStage) || 3,
        sk_other_split_systems: !!this.skOtherSplitSystems,
        sk_label_min_value: Number(this.skLabelMinValue) || 0,
        sk_show_stage_flow: !!this.skShowStageFlow,
        y_col: this.yCol,
        series_col: seriesColStr,
        stack_col: seriesColStr,
        group_col: this.groupCol,
        show_group_total: !!this.groupTotal,
        group_total_label: this.groupTotalLabel,
        compare_pl_cols: this.comparePlCols,
        ac_include_cats: this.acIncludeCats,
        ac_include_pl: this.acIncludePl,
        ac_col_filters: this.acColFilters,
        agg: this.aggFunc,
        agg_decimals: this.aggDecimals,
        pg_before_col: this.pgBeforeCol,
        pg_after_col: this.pgAfterCol,
        pg_before_label: this.pgBeforeLabel,
        pg_after_label: this.pgAfterLabel,
        pl_scale: this.pgScaleParsed,
        pg_display: this.pgDisplay,
        pg_orientation: this.pgOrientation,
        pg_growth_color: this.pgGrowthColor,
        pg_sliders_color: this.pgSlidersColor,
        pg_stickers_color: this.pgStickersColor,
        pg_matrix_x_reverse: this.pgMatrixXReverse,
        pg_matrix_y_reverse: this.pgMatrixYReverse,
        st_row_col: this.stRowCol,
        st_col_col: this.stColCol,
        st_col_mode: this.stColMode,
        st_show_row_totals: this.stShowRowTotals,
        st_show_col_totals: this.stShowColTotals,
        st_show_tooltips: this.stShowTooltips,
        st_col_cols: this.stColCols,
        st_agg_func: this.stAggFunc,
        st_value_col: this.stValueCol,
        st_agg_decimals: this.stAggDecimals,
        dyn_row_cols: this.dynRowCols,
        dyn_col_cols: this.dynColCols,
        dyn_agg_func: this.dynAggFunc,
        dyn_value_col: this.dynValueCol,
        dyn_agg_decimals: this.dynAggDecimals,
        dyn_show_row_totals: this.dynShowRowTotals,
        dyn_show_col_totals: this.dynShowColTotals,
        dyn_show_tooltips: this.dynShowTooltips,
        dyn_col_mode: this.dynColMode,
        dyn_calculations: this.dynCalculations,
        dyn_drill_calc: this.dynDrillCalc,
        dyn_totals_only: this.dynTotalsOnly,
        dyn_display_type: this.dynDisplayType,
        dyn_col_header_wrap: this.dynColHeaderWrap,
        dyn_col_header_width: this.dynColHeaderWidth,
        ds_date_col: this.dsDateCol,
        ds_date_bucket: this.dsDateBucket,
        ds_lines: this.dsLines,
        sort_col: this.sortCol,
        sort_dir: this.sortDir,
        limit: this.limit,
        top_n: this.topN,
        stack_order: this.stackOrder,
        palette: this.palette,
        legend_pos: this.showLegend ? this.legendPos : 'hidden',
        legend_item_gap: this.legendItemGap,
        legend_font_size: this.legendFontSize,
        legend_icon_size: this.legendIconSize,
        legend_offset: this.legendOffset,
        legend_left: this.legendLeft,
        legend_top: this.legendTop,
        show_legend: this.showLegend,
        data_labels: this.showLabels,
        label_position: this.labelPosition,
        label_font_size: this.labelFontSize,
        background: this.background,
        opacity: this.opacity,
        bar_border_radius: this.barBorderRadius,
        show_points: this.showPoints,
        smooth: this.smooth,
        color_map: this.colorMap,
        x_value_map: this.xValueMap,
        col_header_aliases: this.colHeaderAliases,
        show_zoom: this.showZoom,
        show_toolbox: this.showToolbox,
        show_grid: this.showGrid,
        show_axis_labels: this.showAxisLabels,
        show_categories: this.showCategories,
        show_axis_titles: this.showAxisTitles,
        animation: this.enableAnimation,
        show_tooltip: this.showTooltip,
        tooltip_show_pct: this.tooltipShowPct,
        tooltip_show_count: this.tooltipShowCount,
        tooltip_value_pct: this.tooltipValuePct,
        show_percent: this.showPercent,
        show_percent_symbol: this.showPercentSymbol,
        percent_decimals: this.percentDecimals,
        category_order: this.categoryOrder,
        bar_layout: this.barLayout,
        bar_orientation: this.barOrientation,
        bar_radial: this.barRadial,
        bar_polar: this.barPolar,
        line_layout: this.lineLayout,
        line_fill: this.lineFill,
        compare_gap: this.compareGap,
        compare_cat_font_size: this.compareCatFontSize,
        compare_cat_rotation: this.compareCatRotation,
        group_gap_size: Math.round(this.groupGapPct / 100 * 8),
        center_group_labels: this.centerGroupLabels,
        group_gap: this.groupGap,
        x_label_rotation: this.xLabelRotation,
        x_label_font_size: this.xLabelFontSize,
        x_label_max_length: this.xLabelMaxLength,
        force_show_all_labels: this.forceShowAllLabels,
        bar_category_gap: this.barCategoryGap,
        y_axis_min: this.yAxisMin,
        y_axis_max: this.yAxisMax,
        grid_left: this.gridLeft,
        grid_right: this.gridRight,
        grid_top: this.gridTop,
        grid_bottom: this.gridBottom,
        title_left: this.titleLeft,
        title_top: this.titleTop,
        title_font_size: this.titleFontSize,
        label_distance: this.labelDistance,
        container_width: this.containerWidth,
        container_height: this.containerHeight,
        chart_title: this.chartTitle,
        show_title: this.showTitle !== false,
        chart_subtitle: this.chartSubtitle,
        show_subtitle: this.showSubtitle === true,
        stack_order: this.stackOrder,
        parliament_dot_scale: this.parliamentDotScale,
        parliament_shape: this.parliamentShape,
        parliament_rows: this.parliamentRowsAuto ? null : this.parliamentRows,
        parliament_show_ss: this.parliamentShowSS,
        school_filter_mode: this.schoolFilterMode,
        one_row_per_stu_annual_key: !!this.oneRowPerStuAnnualKey,
        source_filters: this.cleanSourceFilters(),
      };
    },

    _flash(msg, isError) {
      this.statusMsg = msg; this.statusError = isError;
      setTimeout(() => { this.statusMsg = ''; }, 4000);
    },
  };
}
