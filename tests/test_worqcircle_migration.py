import os
import threading
import unittest
from unittest.mock import Mock, patch
import requests
import resource_daily_activity_and_task_report as report


def project(identifier='one'):
    return {
        '_id': identifier, 'project_drawer_name': identifier,
        'project_status': 'in-Progress', 'projectCharterLink': 'charter',
        'client_alias': 'client', 'pdl': [{'email': 'lead@example.com'}],
    }


def response(payload, status=200):
    result = Mock(status_code=status, headers={})
    result.json.return_value = payload
    return result


def serve(projects, count_key='filteredTotalCount', page_cap=None):
    """Fake API: applies the project_status filter, then slices by skip/limit (optionally capping the page size)."""
    def handler(*args, **kwargs):
        params = kwargs['params']
        matching = [item for item in projects if item.get('project_status') == params.get('project_status')]
        skip, limit = params['skip'], params['limit']
        if page_cap is not None:
            limit = min(limit, page_cap)
        return response({'projectDrawers': matching[skip:skip + limit], count_key: len(matching)})
    return handler


class WorqcircleFetchTests(unittest.TestCase):
    def setUp(self):
        sleep = patch.object(report.time, 'sleep')
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_request_uses_90_second_timeout_page_size_10_and_status_filter(self):
        with patch.object(report.requests, 'get', side_effect=serve([project()])) as get:
            self.assertEqual(len(report.fetch_worqcircle_projects()), 1)
            for call in get.call_args_list:
                self.assertEqual(call.kwargs['timeout'], 90)
                self.assertEqual(call.kwargs['params']['limit'], 10)
            self.assertEqual(
                [call.kwargs['params']['project_status'] for call in get.call_args_list],
                report.WORQCIRCLE_STATUS_FILTERS,
            )
            self.sleep.assert_not_called()

    def test_timeout_retries_same_small_window_after_2s(self):
        projects = [project('one'), project('two')]
        failed_once = []

        def handler(*args, **kwargs):
            if not failed_once:
                failed_once.append(True)
                raise requests.exceptions.ReadTimeout()
            return serve(projects)(*args, **kwargs)

        with patch.object(report.requests, 'get', side_effect=handler) as get:
            self.assertEqual(len(report.fetch_worqcircle_projects()), 2)
            params = [call.kwargs['params'] for call in get.call_args_list]
            self.assertEqual(params[0], params[1])  # 10 rows is already the minimum, so retried as is
        self.sleep.assert_called_once_with(2)

    def test_429_and_5xx_are_retried_but_401_and_403_are_not(self):
        for status in (429, 500, 503):
            calls = []

            def handler(*args, **kwargs):
                calls.append(kwargs['params'])
                if len(calls) == 1:
                    return response({}, status=status)
                return response({'projectDrawers': [], 'count': 0})

            with self.subTest(status=status), patch.object(report.requests, 'get', side_effect=handler):
                self.assertEqual(report.fetch_worqcircle_projects(), [])
                self.assertEqual(calls[0], calls[1])  # same window retried
                self.sleep.assert_called_with(2)
                self.sleep.reset_mock()

        for status in (401, 403):
            with self.subTest(status=status), patch.object(report.requests, 'get', return_value=response({}, status=status)) as get:
                with self.assertRaisesRegex(report.WorqcircleKeyRejected, 'API key rejected'):
                    report.fetch_worqcircle_projects()
                get.assert_called_once()

    def test_non_200_and_missing_project_list_are_retried(self):
        projects = [project()]
        calls = []
        healthy = serve(projects)

        def handler(*args, **kwargs):
            calls.append(kwargs['params'])
            if len(calls) == 1:
                return response({'projectDrawers': projects, 'count': 1}, status=404)
            if len(calls) == 2:
                return response({'unexpected': True})
            return healthy(*args, **kwargs)

        with patch.object(report.requests, 'get', side_effect=handler):
            self.assertEqual(len(report.fetch_worqcircle_projects()), 1)
        self.assertGreaterEqual(len(calls), 3)
        self.assertTrue(self.sleep.called)

    def test_retry_rounds_sleep_2_4_then_6_capped_and_then_fail(self):
        with patch.object(report.requests, 'get', side_effect=requests.exceptions.ConnectionError()):
            with self.assertRaises(report.WorqcircleFetchError):
                report.fetch_worqcircle_projects()
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [2, 4, 6, 6, 6, 6])

    def test_2222_projects_need_223_requests_without_retries(self):
        projects = [project(str(index)) for index in range(2222)]
        with patch.object(report.requests, 'get', side_effect=serve(projects)) as get:
            self.assertEqual(len(report.fetch_worqcircle_projects()), 2222)
            # 223 requests for the 2222 in-Progress projects, plus one empty request for each other status.
            self.assertEqual(get.call_count, 223 + len(report.WORQCIRCLE_STATUS_FILTERS) - 1)
            self.assertIn(2220, [call.kwargs['params']['skip'] for call in get.call_args_list])
        self.sleep.assert_not_called()

    def test_server_page_cap_is_refilled_without_skipping_projects(self):
        projects = [project(str(index)) for index in range(61)]
        with patch.object(report.requests, 'get', side_effect=serve(projects, page_cap=4)) as get:
            self.assertEqual(len(report.fetch_worqcircle_projects()), 61)
            skips = [call.kwargs['params']['skip'] for call in get.call_args_list if call.kwargs['params']['project_status'] == 'in-Progress']
            self.assertEqual(skips[:3], [0, 4, 8])
        self.sleep.assert_not_called()

    def test_zero_total_finishes_cleanly_with_one_request_per_status(self):
        with patch.object(report.requests, 'get', side_effect=serve([])) as get:
            self.assertEqual(report.fetch_worqcircle_projects(), [])
            self.assertEqual(get.call_count, len(report.WORQCIRCLE_STATUS_FILTERS))

    def test_invalid_total_fails(self):
        for bad in (-1, 'many', 1.5):
            with self.subTest(total=bad), patch.object(report.requests, 'get', return_value=response({'projectDrawers': [], 'filteredTotalCount': bad})):
                with self.assertRaises(report.WorqcircleFetchError):
                    report.fetch_worqcircle_projects()

    def test_falls_back_to_count_when_filtered_total_missing(self):
        projects = [project('one'), project('two')]
        with patch.object(report.requests, 'get', side_effect=serve(projects, count_key='count')):
            self.assertEqual(len(report.fetch_worqcircle_projects()), 2)

    def test_duplicates_never_reach_the_sheet_and_fail_after_retry_rounds(self):
        # Two records share an _id, so the unique count can never match the total of 3.
        projects = [project('a'), project('a'), project('b')]
        with patch.object(report.requests, 'get', side_effect=serve(projects)):
            with self.assertRaisesRegex(report.WorqcircleFetchError, 'retry rounds'):
                report.fetch_worqcircle_projects()
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [2, 4, 6, 6, 6, 6])

    def test_records_without_id_count_against_the_total(self):
        projects = [project('a'), {'project_drawer_name': 'no id', 'project_status': 'in-Progress'}]
        with patch.object(report.requests, 'get', side_effect=serve(projects)):
            with self.assertRaises(report.WorqcircleFetchError):
                report.fetch_worqcircle_projects()

    def test_page_size_env_validation(self):
        with patch.dict(os.environ, {'WORQCIRCLE_PAGE_SIZE': '50'}):
            self.assertEqual(report._read_worqcircle_page_size(), 50)
        with patch.dict(os.environ, {'WORQCIRCLE_PAGE_SIZE': ''}):
            self.assertEqual(report._read_worqcircle_page_size(), 10)
        for bad in ('250', '5', 'abc'):
            with self.subTest(value=bad), patch.dict(os.environ, {'WORQCIRCLE_PAGE_SIZE': bad}):
                with self.assertRaises(ValueError):
                    report._read_worqcircle_page_size()

    def test_worker_count_is_two(self):
        self.assertEqual(report.WORQCIRCLE_WORKERS, 2)

    def test_retry_exhaustion_stops_before_google_access(self):
        with patch.object(report, 'load_runtime_config'), patch.object(report, 'authenticate_google') as auth, patch.object(report.requests, 'get', side_effect=requests.exceptions.ReadTimeout()):
            with self.assertRaises(report.WorqcircleFetchError):
                report.main()
            auth.assert_not_called()

    def test_auth_failure_propagates_from_main(self):
        with patch.object(report, 'load_runtime_config'), patch.object(report, 'authenticate_google') as auth, patch.object(report.requests, 'get', return_value=response({}, status=401)):
            with self.assertRaisesRegex(report.WorqcircleKeyRejected, 'API key rejected'):
                report.main()
            auth.assert_not_called()

    def test_actual_worqcircle_target_statuses(self):
        for status in ('project-received', 'in-Progress', 'pending-schedule-approval'):
            with self.subTest(status=status):
                self.assertIn(report.normalize_project_status(status), report.TARGET_STATUS_NAME_SET)
                self.assertEqual(report.resolve_latest_member_engagement({
                    'Ticket Status': status, 'Charter Team Status': 'Active',
                    'Engagement (today)': 'Active',
                }), 'Active')
        for status in ('not-Started', 'demo-project-received', 'project-completed'):
            self.assertNotIn(report.normalize_project_status(status), report.TARGET_STATUS_NAME_SET)
        self.assertEqual(report.resolve_latest_member_engagement({
            'Ticket Status': 'project-completed', 'Charter Team Status': 'Active',
            'Engagement (today)': 'Active',
        }), 'Worked')

    def test_charter_snapshot_has_unknown_tracker_metrics(self):
        frame = report.build_charter_activity_report({'QAI_DK1001': 'Active'}, {'QAI_DK1001': 'Member'})
        rows = report.build_daily_project_progress_rows(frame, {})
        self.assertEqual(rows.iloc[0]['Full Name'], 'Member')
        self.assertEqual(rows.iloc[0]['Engagement (today)'], 'Active')
        for column in report.CLEAR_IF_NOT_RUNNING_HEADERS:
            self.assertEqual(rows.iloc[0][column], '')

    def test_main_never_reads_tracker_and_keeps_all_statuses_for_latest(self):
        completed = {**project('completed'), 'project_status': 'project-completed'}
        ignored = {**project('ignored'), 'pdl': [{'name': 'Ignored Lead', 'email': next(iter(report.IGNORED_PDL_EMAILS))}]}
        with patch.multiple(report,
            load_runtime_config=Mock(), authenticate_google=Mock(),
            fetch_worqcircle_projects=Mock(return_value=[project(), completed, ignored]),
            PROJECT_NAME_FILTER='',
            get_qai_id_and_status_pair=Mock(return_value=({'QAI_DK1001': 'Active'}, {'QAI_DK1001': 'Member'}, [])),
            get_charter_project_dates=Mock(return_value=('start', 'end')),
            get_tracker_data=Mock(side_effect=AssertionError('Tracker must not be read')),
            load_resource_type_lookup=Mock(side_effect=AssertionError('Unused lookup must not run')),
            append_daily_project_progress=Mock(), refresh_latest_member_status_sheet=Mock(),
            write_audit_log=Mock(),
        ):
            report.main()
            report.append_daily_project_progress.assert_called_once()
            frame = report.append_daily_project_progress.call_args.args[0]
            self.assertEqual(frame.iloc[0]['Ticket Status'], 'in-Progress')
            self.assertEqual(frame.iloc[0]['Task Tracker Link'], '')
            self.assertEqual(report.refresh_latest_member_status_sheet.call_args.kwargs['project_status_by_name']['completed'], 'project-completed')
            self.assertEqual(report.write_audit_log.call_args.args[0], [])


if __name__ == '__main__':
    unittest.main()
