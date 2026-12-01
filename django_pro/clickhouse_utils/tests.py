from django.test import SimpleTestCase
from unittest.mock import Mock, patch
from clickhouse_utils.translator import translate_pg_to_clickhouse
from clickhouse_utils.executor import QueryExecutor


class AnalyticsRoutingTests(SimpleTestCase):
    def test_analytics_executor_does_not_fallback_when_clickhouse_unavailable(self):
        executor = QueryExecutor(analytics=True)
        with patch.object(QueryExecutor, 'ch_client', new=property(lambda _self: None)):
            result = executor.execute('SELECT 1')

        self.assertIn('ClickHouse analytics service is unavailable', result['error'])

    def test_analytics_executor_routes_bare_jsonb_object_keys_to_postgres(self):
        executor = QueryExecutor(analytics=True)
        with patch.object(QueryExecutor, 'ch_client', new=property(lambda _self: object())):
            with patch.object(executor, '_execute_postgres', return_value={'columns': ['key'], 'rows': [], 'row_count': 0, 'error': None}) as postgres:
                with patch.object(executor, '_execute_clickhouse') as clickhouse:
                    sql = "SELECT DISTINCT key FROM (SELECT jsonb_object_keys(r.other_info) AS key FROM results r) sub"
                    executor.execute(sql, [])

        postgres.assert_called_once()
        clickhouse.assert_not_called()

    def test_analytics_executor_routes_cross_join_lateral_jsonb_keys_to_clickhouse(self):
        executor = QueryExecutor(analytics=True)
        with patch.object(QueryExecutor, 'ch_client', new=property(lambda _self: object())):
            with patch.object(executor, '_execute_postgres') as postgres:
                with patch.object(executor, '_execute_clickhouse', return_value={'columns': ['k'], 'rows': [], 'row_count': 0, 'error': None}) as clickhouse:
                    sql = "SELECT k.key FROM results r CROSS JOIN LATERAL jsonb_object_keys(r.other_info) AS k(key)"
                    executor.execute(sql, [])

        clickhouse.assert_called_once()
        postgres.assert_not_called()

    def test_analytics_executor_routes_pg_only_tables_to_postgres(self):
        """Queries referencing tables outside the CH read model run on PG."""
        pg_tables = [
            'elementary_homeroom_teacher',
            'students',
            'dataexploration_studentlistitem',
            'dataLoader_apimportlog',
        ]
        for table in pg_tables:
            executor = QueryExecutor(analytics=True)
            with patch.object(QueryExecutor, 'ch_client', new=property(lambda _self: object())):
                with patch.object(executor, '_execute_postgres', return_value={'columns': ['x'], 'rows': [], 'row_count': 0, 'error': None}) as postgres:
                    with patch.object(executor, '_execute_clickhouse') as clickhouse:
                        executor.execute(f'SELECT eht.x FROM {table} eht')

            postgres.assert_called_once()
            clickhouse.assert_not_called()

    def test_analytics_executor_still_routes_mirrored_tables_to_clickhouse(self):
        """Adding PG-only routing must not hijack normal mirrored-table queries."""
        executor = QueryExecutor(analytics=True)
        with patch.object(QueryExecutor, 'ch_client', new=property(lambda _self: object())):
            with patch.object(executor, '_execute_clickhouse', return_value={'columns': ['a'], 'rows': [], 'row_count': 0, 'error': None}) as clickhouse:
                with patch.object(executor, '_execute_postgres') as postgres:
                    result = executor.execute(
                        'SELECT cs.student_id FROM current_student cs '
                        'INNER JOIN student_enroll se ON se.student_id = cs.student_id'
                    )

        clickhouse.assert_called_once()
        postgres.assert_not_called()
        self.assertIsNone(result['error'])

    def test_analytics_executor_routes_dsusd_fep_filters_to_postgres(self):
        executor = QueryExecutor(analytics=True)
        with patch.object(QueryExecutor, 'ch_client', new=property(lambda _self: object())):
            with patch.object(executor, '_execute_postgres', return_value={'columns': ['ssid'], 'rows': [], 'row_count': 0, 'error': None}) as postgres:
                with patch.object(executor, '_execute_clickhouse') as clickhouse:
                    sql = "SELECT cs.ssid FROM current_student cs WHERE (cs.add_data::jsonb->>'DSUSD_FEP') = ANY(%s)"
                    executor.execute(sql, [['Y']])

        postgres.assert_called_once()
        clickhouse.assert_not_called()
        executor = QueryExecutor(analytics=True)
        with patch.object(QueryExecutor, 'ch_client', new=property(lambda _self: object())):
            with patch.object(executor, '_execute_clickhouse', side_effect=Exception('unsupported syntax')):
                with patch.object(executor, '_execute_postgres') as postgres:
                    result = executor.execute('SELECT 1')

        self.assertEqual(result['error'], 'unsupported syntax')
        postgres.assert_not_called()


class ThreadPoolSizingTests(SimpleTestCase):
    def test_ch_pools_stay_under_clickhouse_concurrency_cap(self):
        from clickhouse_utils.thread_pool import (
            get_chart_pool, get_io_pool, is_in_chart_pool, is_in_io_pool,
        )
        self.assertEqual(get_io_pool()._max_workers, 6)
        self.assertEqual(get_chart_pool()._max_workers, 6)
        # 8 gunicorn workers × (6 chart + 6 io) <= 96 < ClickHouse 100 concurrent query cap
        self.assertLessEqual(8 * (get_io_pool()._max_workers + get_chart_pool()._max_workers), 100)
        self.assertFalse(is_in_io_pool())
        self.assertTrue(get_io_pool().submit(is_in_io_pool).result(timeout=2))
        self.assertTrue(get_chart_pool().submit(is_in_chart_pool).result(timeout=2))

    def test_analytics_sync_version_composes_dataloader_bump(self):
        from clickhouse_utils.client import (
            bump_dataloader_sync_version, get_analytics_sync_version,
        )
        fake_cache = {'analytics:clickhouse_sync_version': '2026-11-24T12:00:00'}
        with patch('django.core.cache.cache.get_many', side_effect=lambda keys: {k: fake_cache.get(k) for k in keys}), \
             patch('django.core.cache.cache.set', side_effect=lambda k, v, t=None: fake_cache.__setitem__(k, v)):
            self.assertEqual(get_analytics_sync_version(), '2026-11-24T12:00:00')
            dl_v = bump_dataloader_sync_version()
            self.assertEqual(get_analytics_sync_version(), f'2026-11-24T12:00:00:dl{dl_v}')

    def test_close_thread_db_connection_calls_default_close(self):
        from unittest.mock import patch
        from clickhouse_utils.thread_pool import close_thread_db_connection

        mock_conn = Mock()
        with patch('django.db.connections', {'default': mock_conn}):
            close_thread_db_connection()
        mock_conn.close.assert_called_once()


class ClickHouseClientHealthTests(SimpleTestCase):
    def tearDown(self):
        from clickhouse_utils import client as ch_client
        for name in ('client', 'last_ping'):
            if hasattr(ch_client._local, name):
                delattr(ch_client._local, name)

    def test_reuses_recent_client_without_network_ping(self):
        from clickhouse_utils import client as ch_client

        fake = Mock()
        ch_client._local.client = fake
        ch_client._local.last_ping = 100.0
        with patch.object(ch_client.time, 'monotonic', return_value=110.0):
            self.assertIs(ch_client.get_clickhouse_client(), fake)
        fake.ping.assert_not_called()

    def test_revalidates_stale_client(self):
        from clickhouse_utils import client as ch_client

        fake = Mock()
        ch_client._local.client = fake
        ch_client._local.last_ping = 100.0
        with patch.object(ch_client.time, 'monotonic', return_value=140.0):
            self.assertIs(ch_client.get_clickhouse_client(), fake)
        fake.ping.assert_called_once_with()

class PostgresOnlyTableRoutingTests(SimpleTestCase):
    def test_schedule_alt_and_catalog_stay_on_postgres(self):
        from clickhouse_utils.executor import _sql_requires_postgres

        preview = (
            "SELECT DISTINCT schedule_table_alt.schedule_id "
            "FROM schedule_table_alt LIMIT 51"
        )
        catalog = "SELECT course_key FROM courses_catalog LIMIT 51"
        self.assertTrue(_sql_requires_postgres(preview))
        self.assertTrue(_sql_requires_postgres(catalog))
        self.assertTrue(_sql_requires_postgres(
            "SELECT s.ssid FROM schedule_table_alt s "
            "INNER JOIN courses_catalog c ON c.course_id = s.course_code"
        ))
        self.assertFalse(_sql_requires_postgres(
            "SELECT schedule_id FROM schedule_list LIMIT 51"
        ))

    def test_official_data_db_stays_on_postgres(self):
        from clickhouse_utils.executor import _non_ch_dataset_tables, _sql_requires_postgres

        preview = (
            'SELECT DISTINCT "official_data_db"."source_id" AS "official_data_db.source_id" '
            'FROM "official_data_db" LIMIT 51'
        )
        self.assertTrue(_sql_requires_postgres(preview))
        self.assertIn('official_data_db', _non_ch_dataset_tables())
        self.assertTrue(_sql_requires_postgres('SELECT cohort FROM student_pathways'))


class SQLTranslatorTests(SimpleTestCase):
    def test_translate_cross_join_lateral_jsonb_object_keys(self):
        sql = """
            SELECT DISTINCT r.school_year, t.test_name, t.subject, k.key
            FROM results r
            INNER JOIN tests t ON r.test_group_key = t.test_group_key
            CROSS JOIN LATERAL jsonb_object_keys(r.other_info) AS k(key)
            WHERE r.other_info IS NOT NULL
            ORDER BY r.school_year DESC, k.key
        """
        translated, _params = translate_pg_to_clickhouse(sql, [])
        self.assertIn('ARRAY JOIN JSONExtractKeys(assumeNotNull(r.other_info)) AS k', translated)
        self.assertNotIn('CROSS JOIN LATERAL', translated)
        self.assertNotIn('jsonb_object_keys', translated)
        self.assertIn('r.school_year, t.test_name, t.subject, k', translated)
        self.assertIn('ORDER BY r.school_year DESC, k', translated)

    def test_translate_any_placeholder_with_preceding_placeholder(self):
        sql = """
            SELECT r.local_student_id, (r.other_info ->> %s)
            FROM results r
            INNER JOIN tests t ON r.test_group_key = t.test_group_key
            WHERE r.local_student_id = ANY(%s)
            AND r.school_year = %s
            AND t.test_name ILIKE %s
            AND t.subject ILIKE %s
        """
        params = [
            'some_key',
            ['student_a', 'student_b'],
            '2025-2026',
            '%Smarter Balanced%',
            'Mathematics'
        ]
        translated_sql, ch_params = translate_pg_to_clickhouse(sql, params)

        self.assertIn('JSONExtractString(r.other_info, %(p0)s)', translated_sql)
        self.assertNotIn('->>', translated_sql)
        self.assertIn('%(p0)s', translated_sql)
        self.assertIn('IN (%(p1)s, %(p2)s)', translated_sql)
        self.assertIn('%(p3)s', translated_sql)
        self.assertIn('%(p4)s', translated_sql)
        self.assertIn('%(p5)s', translated_sql)

        self.assertEqual(ch_params['p0'], 'some_key')
        self.assertEqual(ch_params['p1'], 'student_a')
        self.assertEqual(ch_params['p2'], 'student_b')
        self.assertEqual(ch_params['p3'], '2025-2026')
        self.assertEqual(ch_params['p4'], '%smarter balanced%')  # ILIKE is lowered if it contains '%'
        self.assertEqual(ch_params['p5'], 'Mathematics')

    def test_schema_includes_results_with_tests(self):
        from clickhouse_utils.schema import get_all_ddl, CREATE_RESULTS_WITH_TESTS
        ddl = get_all_ddl()
        self.assertIn(CREATE_RESULTS_WITH_TESTS, ddl)
        combined = '\n'.join(ddl)
        self.assertIn('results_with_tests', combined)       # ILIKE is not lowered by python if it doesn't contain '%'

    def test_translate_any_with_empty_collections(self):
        sql = "SELECT * FROM students WHERE ssid = ANY(%s)"
        
        # Test empty list
        sql_list, params_list = translate_pg_to_clickhouse(sql, [[]])
        self.assertIn('IN (NULL)', sql_list)
        self.assertEqual(params_list, {})

        # Test empty tuple
        sql_tuple, params_tuple = translate_pg_to_clickhouse(sql, [()])
        self.assertIn('IN (NULL)', sql_tuple)
        self.assertEqual(params_tuple, {})

        # Test empty set
        sql_set, params_set = translate_pg_to_clickhouse(sql, [set()])
        self.assertIn('IN (NULL)', sql_set)
        self.assertEqual(params_set, {})

    def test_translate_tuple_and_set_parameters_to_list(self):
        sql = "SELECT * FROM students WHERE grade = %s AND school = %s"
        params = [('04', '05'), {'school_a', 'school_b'}]
        
        translated_sql, ch_params = translate_pg_to_clickhouse(sql, params)
        
        # Assert type conversion
        self.assertIsInstance(ch_params['p0'], list)
        self.assertIsInstance(ch_params['p1'], list)
        
        # Verify values
        self.assertEqual(ch_params['p0'], ['04', '05'])
        self.assertEqual(sorted(ch_params['p1']), ['school_a', 'school_b'])

    def test_translate_ilike_string_literal(self):
        sql = "SELECT 1 WHERE t.test_name ILIKE 'ELPAC' AND t.subject ILIKE 'summative'"
        translated_sql, _params = translate_pg_to_clickhouse(sql, [])
        self.assertIn("lower(t.test_name) LIKE lower('ELPAC')", translated_sql)
        self.assertIn("lower(t.subject) LIKE lower('summative')", translated_sql)

    def test_translate_ilike_or_group_does_not_wrap_boolean(self):
        sql = (
            "SELECT cs.student_name FROM current_student cs "
            "WHERE (cs.student_name ILIKE %s OR cs.ssid ILIKE %s OR cs.student_id ILIKE %s) "
            "AND cs.school_year = %s LIMIT %s OFFSET %s"
        )
        params = ['%8037020790%', '%8037020790%', '%8037020790%', '2025-2026', 50, 0]
        translated_sql, ch_params = translate_pg_to_clickhouse(sql, params)

        self.assertNotIn('lower((cs.student_name) LIKE', translated_sql)
        self.assertIn('lower(cs.student_name) LIKE LOWER(%(p0)s)', translated_sql)
        self.assertIn('lower(cs.ssid) LIKE LOWER(%(p1)s)', translated_sql)
        self.assertIn('lower(cs.student_id) LIKE LOWER(%(p2)s)', translated_sql)
        self.assertEqual(ch_params['p0'], '%8037020790%')

    def test_translate_race_list_display_and_overlap(self):
        from dataexploration.view_modules.column_management import (
            race_list_display_expr,
            race_list_overlap_sql,
            race_list_unnest_select_expr,
            race_list_blank_sql,
        )
        display = race_list_display_expr('cs')
        overlap = race_list_overlap_sql('cs')
        unnest = race_list_unnest_select_expr('cs')
        blank = race_list_blank_sql('cs')

        sql = f"SELECT {display} AS race_list FROM current_student cs WHERE {overlap} OR {blank}"
        translated, ch_params = translate_pg_to_clickhouse(sql, [['Asian', 'White']])

        self.assertIn("arrayStringConcat(", translated)
        self.assertIn("JSONExtract(ifNull(cs.add_data, '{}'), 'l_race', 'Array(String)')", translated)
        self.assertIn("hasAny(", translated)
        self.assertIn("[%(p0)s, %(p1)s]", translated)
        self.assertNotIn('__HASANY_ARR__', translated)
        self.assertNotIn('assumeNotNull', translated)
        self.assertNotIn('jsonb_array_elements_text', translated)
        self.assertNotIn('regexp_split_to_array', translated)
        self.assertEqual(ch_params.get('p0'), 'Asian')
        self.assertEqual(ch_params.get('p1'), 'White')

        unnest_sql = f"SELECT DISTINCT v FROM (SELECT {unnest} AS v FROM current_student cs) t"
        unnest_translated, _ = translate_pg_to_clickhouse(unnest_sql, [])
        self.assertIn("arrayJoin(", unnest_translated)
        self.assertNotIn('unnest(', unnest_translated.lower().replace('arrayjoin', ''))

    def test_translate_pg_sort_scalars_and_like_percents(self):
        from dataexploration.column_utils import SS_SORT_SQL, PL_SORT_SQL

        sql = (
            f"SELECT any({SS_SORT_SQL}) AS v FROM analytics_student_results r "
            f"WHERE 1=1 AND ({PL_SORT_SQL}) IS NOT NULL"
        )
        translated, _ = translate_pg_to_clickhouse(sql, [])
        self.assertNotIn('btrim', translated.lower())
        self.assertNotIn('regexp_replace', translated.lower())
        self.assertNotIn('NUMERIC', translated.upper().replace('NULLABLE(FLOAT64)', ''))
        self.assertIn('replaceRegexpAll', translated)
        self.assertIn('AS Nullable(Float64)', translated)
        self.assertIn("LIKE 'novice%'", translated)
        self.assertNotIn('novice%%', translated)

        join_sql = (
            "SELECT cs.ssid FROM current_student cs"
            " LEFT JOIN (SELECT r.ssid AS _k, any(" + SS_SORT_SQL + ") AS _v"
            " FROM analytics_student_results r"
            " WHERE r.school_year = %s GROUP BY r.ssid) _sort_ssid ON _sort_ssid._k = cs.ssid"
            " ORDER BY coalesce(_sort_ssid._v, NULL) ASC, cs.stu_annual_key ASC LIMIT %s"
        )
        translated_join, params = translate_pg_to_clickhouse(join_sql, ['2025-2026', 50])
        self.assertNotIn('WHERE r.ssid = cs.ssid', translated_join)
        self.assertIn('_sort_ssid', translated_join)
        self.assertEqual(params['p0'], '2025-2026')
        self.assertEqual(params['p1'], 50)

    def test_translate_distinct_on_join_exposes_columns(self):
        sql = (
            "SELECT cs.ssid, se.ell FROM current_student cs"
            " LEFT JOIN ("
            " SELECT DISTINCT ON (student_id, school_year) *"
            " FROM student_enroll"
            " ORDER BY student_id, school_year, enter_date DESC NULLS LAST"
            " ) se ON se.student_id = cs.student_id AND se.school_year = cs.school_year"
            " LIMIT %s"
        )
        translated, _ = translate_pg_to_clickhouse(sql, [50])
        self.assertIn('QUALIFY', translated)
        self.assertIn('se.ell', translated)
        self.assertNotIn('AS _rn', translated)
        self.assertNotIn('DISTINCT ON', translated.upper())


class AnalyticsReadModelTests(SimpleTestCase):
    def test_schema_includes_analytics_read_models(self):
        from clickhouse_utils.schema import (
            ANALYTICS_TABLE_NAMES,
            CREATE_ANALYTICS_STUDENT_MARKS,
            CREATE_ANALYTICS_STUDENT_PROFILE,
            CREATE_ANALYTICS_STUDENT_RESULTS,
            get_all_ddl,
        )
        ddl = '\n'.join(get_all_ddl())
        self.assertIn(CREATE_ANALYTICS_STUDENT_PROFILE, get_all_ddl())
        self.assertIn(CREATE_ANALYTICS_STUDENT_RESULTS, get_all_ddl())
        self.assertIn(CREATE_ANALYTICS_STUDENT_MARKS, get_all_ddl())
        for name in ANALYTICS_TABLE_NAMES:
            self.assertIn(name, ddl)


class KeysetPaginationTests(SimpleTestCase):
    def test_cursor_roundtrip_and_legacy_payload(self):
        from clickhouse_utils.pagination import (
            decode_cursor, encode_cursor, keyset_clause, cursor_from_row,
        )
        encoded = encode_cursor('student_name', 'Ada', 'sak-1', 'asc')
        decoded = decode_cursor(encoded)
        self.assertEqual(decoded['k'], 'student_name')
        self.assertEqual(decoded['v'], 'Ada')
        self.assertEqual(decoded['sak'], 'sak-1')

        import base64, json
        legacy = base64.urlsafe_b64encode(
            json.dumps({'name': 'Ada', 'sak': 'sak-1'}).encode()
        ).decode()
        legacy_decoded = decode_cursor(legacy)
        self.assertEqual(legacy_decoded['k'], 'student_name')
        self.assertEqual(legacy_decoded['v'], 'Ada')

        clause = keyset_clause('cs.student_name', 'asc')
        self.assertIn('cs.student_name > %s', clause)
        self.assertIn('cs.stu_annual_key > %s', clause)
        self.assertEqual(
            cursor_from_row(
                {'student_name': 'Ada', 'stu_annual_key': 'sak-1'},
                'student_name',
            ),
            encoded,
        )


class StudentMarksAltSourceTests(SimpleTestCase):
    def test_marks_select_reads_student_marks_table_alt(self):
        from clickhouse_utils.marks_source_sql import STUDENT_MARKS_FROM_ALT_SELECT

        self.assertIn('student_marks_table_alt', STUDENT_MARKS_FROM_ALT_SELECT)
        self.assertNotIn('student_marks_list', STUDENT_MARKS_FROM_ALT_SELECT)

    def test_pg_fallback_rewrites_analytics_marks_to_alt_subquery(self):
        from clickhouse_utils.marks_source_sql import pg_sql_from_ch_marks_sql

        ch_sql = (
            "SELECT sm.ssid FROM analytics_student_marks sm "
            "WHERE sm.school_year = %s"
        )
        pg_sql = pg_sql_from_ch_marks_sql(ch_sql)
        self.assertNotIn('analytics_student_marks', pg_sql)
        self.assertIn('student_marks_table_alt', pg_sql)
        self.assertIn('FROM (', pg_sql)


class IncrementalSyncDecisionTests(SimpleTestCase):
    def test_choose_sync_mode_skips_unchanged_timestamped_tables(self):
        from clickhouse_utils.management.commands.sync_to_clickhouse import (
            choose_sync_mode,
        )
        self.assertEqual(
            choose_sync_mode('schedule_list', '2026-01-01', 100, 100, 0),
            'skip',
        )
        self.assertEqual(
            choose_sync_mode('schedule_list', '2026-01-01', 100, 90, 0),
            'full',
        )
        self.assertEqual(
            choose_sync_mode('schedule_list', '2026-01-01', 100, 100, 5),
            'incremental',
        )
        self.assertEqual(
            choose_sync_mode('schedule_list', '2026-01-01', 100, 100, 50),
            'full',
        )
        self.assertEqual(
            choose_sync_mode('current_student', None, 100, 100, 0),
            'full',
        )


class RemainingAnalyticsTests(SimpleTestCase):
    def test_schema_includes_ap_survey_and_projections(self):
        from clickhouse_utils.schema import (
            CREATE_ANALYTICS_AP_AWARDS,
            CREATE_ANALYTICS_AP_RESULTS,
            CREATE_ANALYTICS_SURVEY_RESPONSES,
            PROJECTION_DDL,
            get_all_ddl,
        )
        ddl = '\n'.join(get_all_ddl())
        self.assertIn(CREATE_ANALYTICS_AP_RESULTS, get_all_ddl())
        self.assertIn(CREATE_ANALYTICS_AP_AWARDS, get_all_ddl())
        self.assertIn(CREATE_ANALYTICS_SURVEY_RESPONSES, get_all_ddl())
        self.assertIn('analytics_ap_results', ddl)
        self.assertIn('analytics_survey_responses', ddl)
        self.assertNotIn('dbuilder', CREATE_ANALYTICS_AP_RESULTS)
        self.assertNotIn('dbuilder', CREATE_ANALYTICS_SURVEY_RESPONSES)
        self.assertIn('exam_grade Nullable(String)', CREATE_ANALYTICS_AP_RESULTS)
        self.assertTrue(PROJECTION_DDL)
        self.assertIn('ADD PROJECTION', PROJECTION_DDL[0])

    def test_dbuilder_tables_are_new_clickhouse_read_models(self):
        from clickhouse_utils.executor import CLICKHOUSE_SYNCED_TABLES
        from clickhouse_utils.management.commands.sync_to_clickhouse import Command
        from clickhouse_utils.schema import (
            ANALYTICS_TABLE_NAMES,
            CREATE_ANALYTICS_DBUILDER_AP_RESULTS,
            CREATE_ANALYTICS_DBUILDER_PANORAMA_SURVEY,
            get_all_ddl,
        )
        from dataviz.utils.compiler import COLUMN_WHITELIST, TABLE_WHITELIST

        ddl = get_all_ddl()
        self.assertIn(CREATE_ANALYTICS_DBUILDER_AP_RESULTS, ddl)
        self.assertIn(CREATE_ANALYTICS_DBUILDER_PANORAMA_SURVEY, ddl)
        self.assertIn('analytics_dbuilder_ap_results', ANALYTICS_TABLE_NAMES)
        self.assertIn('analytics_dbuilder_panorama_survey', ANALYTICS_TABLE_NAMES)
        self.assertIn('ORDER BY (school_year, exam_name, ssid)', CREATE_ANALYTICS_DBUILDER_AP_RESULTS)
        self.assertIn(
            'ORDER BY (school_year, survey_window, school, ssid)',
            CREATE_ANALYTICS_DBUILDER_PANORAMA_SURVEY,
        )
        self.assertNotIn('Nullable', CREATE_ANALYTICS_DBUILDER_AP_RESULTS)
        self.assertIn('response_value Nullable(UInt8)', CREATE_ANALYTICS_DBUILDER_PANORAMA_SURVEY)

        for name in ('analytics_dbuilder_ap_results', 'analytics_dbuilder_panorama_survey'):
            self.assertIn(name, TABLE_WHITELIST)
            self.assertIn(name, CLICKHOUSE_SYNCED_TABLES)

        self.assertIn('official_data_db', TABLE_WHITELIST)
        self.assertNotIn('official_data_db', CLICKHOUSE_SYNCED_TABLES)

        self.assertEqual(
            COLUMN_WHITELIST['analytics_dbuilder_ap_results'],
            {'ssid', 'school_year', 'exam_name', 'exam_grade'},
        )
        self.assertEqual(
            COLUMN_WHITELIST['analytics_dbuilder_panorama_survey'],
            {'ssid', 'school', 'category', 'question', 'response', 'response_value', 'school_year', 'survey_window'},
        )

        pg = dict(pg_host='h', pg_port='5432', pg_db='db', pg_user='u', pg_password='p')
        cmd = Command()
        ap_sql = cmd._derived_insert_sql('ch', 'analytics_dbuilder_ap_results', 't', pg)
        self.assertIn('dataLoader_apexamresult', ap_sql)
        self.assertIn('dataLoader_apexamcode', ap_sql)
        self.assertIn('toUInt8(il.is_published) = 1', ap_sql)
        self.assertIn('r.admin_year', ap_sql)

        survey_sql = cmd._derived_insert_sql('ch', 'analytics_dbuilder_panorama_survey', 't', pg)
        self.assertIn('dataLoader_surveytopic', survey_sql)
        self.assertIn('dataLoader_responsescalelabel', survey_sql)
        self.assertIn("sd.source_system = 'Panorama'", survey_sql)
        self.assertIn("'Fall'", survey_sql)
        self.assertIn('question_text', survey_sql)
        self.assertIn('CAST(sr.value AS Nullable(UInt8))', survey_sql)

        old_survey = cmd._derived_insert_sql('ch', 'analytics_survey_responses', 't', pg)
        self.assertNotIn('question_text', old_survey)
        self.assertNotIn('dbuilder', old_survey)

    def test_timed_fn_preserves_name_and_sets_request_id(self):
        from clickhouse_utils.timing import current_request_id, timed_fn

        @timed_fn('unit_op')
        def sample():
            return current_request_id()

        self.assertEqual(sample.__name__, 'sample')
        self.assertTrue(sample())

    def test_dataset_sql_paginate_skips_one_per_sak_and_bare_sort(self):
        from types import SimpleNamespace
        from dataviz.utils.drill_through import _can_sql_paginate_drill

        chart = SimpleNamespace(source_type='dataset', chart_type='pie', config={})
        self.assertTrue(_can_sql_paginate_drill(chart, {}, ''))
        chart.config = {'one_row_per_stu_annual_key': True}
        self.assertFalse(_can_sql_paginate_drill(chart, {}, ''))
        chart.config = {}
        self.assertFalse(_can_sql_paginate_drill(chart, {}, 'student_name'))
        self.assertTrue(_can_sql_paginate_drill(chart, {}, 'current_student.student_name'))


class CourseProgramSyncTests(SimpleTestCase):
    def test_matched_temp_includes_historical_completed_schedules(self):
        from clickhouse_utils.course_program_sync import CREATE_MATCHED_TEMP_SQL

        self.assertIn("schedule_status IN ('Active', 'Completed')", CREATE_MATCHED_TEMP_SQL)
        self.assertNotIn("schedule_status = 'Active'", CREATE_MATCHED_TEMP_SQL)

    def test_matched_temp_excludes_pending(self):
        from clickhouse_utils.course_program_sync import CREATE_MATCHED_TEMP_SQL

        self.assertNotIn('Pending', CREATE_MATCHED_TEMP_SQL)

    def test_refresh_skipped_when_clickhouse_analytics_off(self):
        from django.test import override_settings

        from clickhouse_utils.course_program_sync import (
            _course_program_sync_requested,
            schedule_course_program_refresh,
        )

        _course_program_sync_requested.clear()
        with override_settings(USE_CLICKHOUSE_ANALYTICS=False):
            schedule_course_program_refresh()
        self.assertFalse(_course_program_sync_requested.is_set())


class StudentIncidentsSyncTests(SimpleTestCase):
    def test_pg_select_casts_incidents_to_text(self):
        from clickhouse_utils.student_incidents_sync import STUDENT_INCIDENTS_PG_SELECT

        self.assertIn('incidents::text', STUDENT_INCIDENTS_PG_SELECT)
        self.assertIn('current_student', STUDENT_INCIDENTS_PG_SELECT)

    def test_sync_select_joins_current_student_when_no_annual_key(self):
        from clickhouse_utils import student_incidents_sync as mod

        mod.clear_pg_student_incidents_columns_cache()
        with patch.object(
            mod,
            'pg_student_incidents_columns',
            return_value=frozenset({'ssid', 'school_year', 'incidents', 'updated_at'}),
        ):
            sql = mod._sync_select_sql()
        self.assertIn('INNER JOIN current_student cs', sql)
        self.assertIn('cs.stu_annual_key', sql)
        self.assertNotIn('si.stu_annual_key', sql)

    def test_sanitize_incident_row_coerces_strings(self):
        from clickhouse_utils.student_incidents_sync import sanitize_incident_row

        row = sanitize_incident_row(('key1', 'ssid1', 99, {'Major': {}}, None))
        self.assertEqual(row[0], 'key1')
        self.assertEqual(row[1], 'ssid1')
        self.assertEqual(row[2], 99)
        self.assertIn('Major', row[3])
        self.assertEqual(row[4], None)


class StudentIncidentsAnalyticsTests(SimpleTestCase):
    def test_week_fields_from_dw_cal_lookup(self):
        from clickhouse_utils.student_incidents_analytics import _week_fields_for_date

        lookup = {
            ('2026-2027', '2026-03-05'): {
                'school_week': 28,
                'week_start_date': '2026-03-02',
                'week_end_date': '2026-03-08',
                'week_label': 'Week 28 (03/02/2026–03/08/2026)',
            },
        }
        meta = _week_fields_for_date(lookup, '2026-2027', '2026-03-05')
        self.assertEqual(meta['school_week'], 28)
        self.assertEqual(meta['week_label'], 'Week 28 (03/02/2026–03/08/2026)')

    def test_build_analytics_rows_uses_sample_json(self):
        from unittest.mock import patch
        from clickhouse_utils.student_incidents_analytics import build_analytics_student_incidents_rows

        sample_payload = '{"Major": {"count": 1, "incidents": [{"date": "2026-03-05", "school": "School B", "location": "Classroom", "incident_id": 1, "violations": [{"violation": "Major Defiance", "ed_code": "48900(k)"}], "dispositions": [{"disposition": "Out-of-School Suspension", "duration_days": 3}]}]}, "Minor": {"count": 0, "incidents": []}}'
        fake_row = (
            '111', 'key1', '9001', 'Student A', '10', 'School A', 'SCH1', 'Active',
            '2026-2027', sample_payload,
        )
        lookup = {
            ('2026-2027', '2026-03-05'): {
                'school_week': 28,
                'week_start_date': '2026-03-02',
                'week_end_date': '2026-03-08',
                'week_label': 'Week 28',
            },
        }

        with patch(
            'clickhouse_utils.student_incidents_analytics._fetch_incidents_with_students_sql',
            return_value='SELECT 1',
        ):
            with patch('clickhouse_utils.student_incidents_analytics.connection') as mock_conn:
                mock_conn.cursor.return_value.__enter__.return_value.fetchall.return_value = [fake_row]
                rows = build_analytics_student_incidents_rows(dw_cal_lookup=lookup)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], '111')
        self.assertEqual(rows[0][9], 'Major')
        self.assertEqual(rows[0][16], 3)
        self.assertEqual(rows[0][17], 1)
        self.assertEqual(rows[0][18], 28)
        self.assertEqual(rows[0][22], 'School B')
        self.assertEqual(rows[0][23], 'Classroom')
        self.assertEqual(rows[0][24], 0)
        self.assertEqual(rows[0][25], 0)


class EnrollmentAnalyticsJsonTests(SimpleTestCase):
    def test_segments_from_json_string_payload(self):
        from clickhouse_utils.student_enrollment_analytics import _segments_from_json

        payload = (
            '{"enrollment_segments": [{"segment_seq": 1, "enter_date": "2026-08-19", '
            '"STATE_SCHOOL_CODE": "123", "school": "Example", "grade": "06"}]}'
        )
        segments = _segments_from_json(payload, '2025-2026')
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0]['grade'], '06')
        self.assertEqual(segments[0]['state_school_id'], '123')
