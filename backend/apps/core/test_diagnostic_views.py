import io
import json
import re
import tempfile
from datetime import date, timedelta
from html import unescape
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse

from apps.video_editor.models import VideoProject, VideoRun, VideoRunPhase
from . import diagnostic_views, diagnostics


class DiagnosticViewsTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='diagnostic-ui-')
        self.addCleanup(temp.cleanup)
        override = override_settings(
            DIAGNOSTICS_DIR=temp.name, DIAGNOSTICS_MAX_BYTES=1024 * 1024,
            DIAGNOSTICS_BACKUP_COUNT=0, DIAGNOSTICS_LOCK_WAIT_MS=250,
            ALLOWED_HOSTS=['testserver'], VIDEO_EDITOR_STORAGE_ROOT=temp.name,
            HOMELAB_OWNER_USERNAME='root',
        )
        override.enable()
        self.addCleanup(override.disable)
        users = get_user_model().objects
        self.admin = users.create_superuser('root', 'root@example.invalid', 'password')
        self.user = users.create_user('ordinary', password='password')
        self.staff = users.create_user('staff', password='password', is_staff=True)
        self.inactive = users.create_user('inactive', password='password', is_active=False, is_superuser=True)
        self.project = VideoProject.objects.create(name='private project filename.mp4')
        self.other_project = VideoProject.objects.create(name='other')
        self.run = VideoRun.objects.create(project=self.project, idempotency_key='one',
                                           safe_error='SECRET /private/error',
                                           warnings=['SECRET warning'],
                                           input_snapshot=['SECRET filename.mp4'])
        self.other = VideoRun.objects.create(project=self.other_project, idempotency_key='two')
        self.phase = VideoRunPhase.objects.create(run=self.run, name='import', position=0,
                                                  safe_error='SECRET /private/phase',
                                                  checkpoint={'secret': 'SECRET token'})
        self.urls = [
            reverse('diagnostics_system'),
            reverse('diagnostics_run', args=[self.run.pk]),
            reverse('diagnostics_export', args=[self.run.pk]),
        ]

    def assert_private(self, response):
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')

    def test_authentication_all_endpoints(self):
        for user, expected in [(None, 302), (self.user, 403), (self.staff, 403),
                               (self.inactive, 302)]:
            client = Client(enforce_csrf_checks=True)
            if user:
                client.force_login(user)
            for url in self.urls:
                for method in ('get', 'post'):
                    with self.subTest(user=user, url=url, method=method):
                        response = getattr(client, method)(url)
                        self.assertEqual(response.status_code, expected)
                        self.assert_private(response)
                        if expected == 302:
                            self.assertTrue(response['Location'].startswith('/auth/login/?next='))
        # A custom backend may return an authenticated but inactive user.
        request = RequestFactory().get('/')
        request.user = self.inactive
        for view, kwargs in [(diagnostic_views.system, {}),
                             (diagnostic_views.run, {'run_id': self.run.pk}),
                             (diagnostic_views.export, {'run_id': self.run.pk})]:
            response = view(request, **kwargs)
            self.assertEqual(response.status_code, 403)
            self.assert_private(response)

    def test_superuser_csrf_and_methods(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        for url in self.urls[:2]:
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assert_private(response)
        denied = client.post(self.urls[2])
        self.assertEqual(denied.status_code, 403)
        self.assert_private(denied)
        response = client.post(self.urls[2], HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)
        self.assertEqual(response.status_code, 200)
        self.assert_private(response)
        self.assertEqual(client.get(self.urls[2]).status_code, 405)
        missing = client.get(reverse('diagnostics_run', args=[uuid4()]))
        self.assertEqual(missing.status_code, 404)
        self.assert_private(missing)
        with patch.object(diagnostic_views, '_run_metadata', side_effect=RuntimeError('SECRET')):
            failed = client.get(self.urls[1])
        self.assertEqual(failed.status_code, 500)
        self.assert_private(failed)
        self.assertNotContains(failed, 'SECRET', status_code=500)

    def test_monitoring_is_superuser_only(self):
        client = Client()
        minimal = {
            'snapshot_at': '2026-01-31T12:00:00+00:00', 'start_at': None,
            'lookback_days': 90, 'lookback_config': 'configured',
            'max_lookback_days': 366, 'max_rows_per_cohort': 10_000,
            'availability': 'complete',
            'runs': {'availability': 'complete', 'rows_examined': 0, 'groups': []},
            'jobs': {'availability': 'complete', 'rows_examined': 0, 'groups': []},
        }
        observation = {
            'label': 'last recorded activity', 'checked_at': '2026-01-31T12:00:00+00:00',
            'availability': 'unknown', 'truncated': False, 'event_type': None,
            'observed_at': None, 'freshness': 'unknown', 'stale_after_seconds': 86_400,
        }
        with patch.object(diagnostic_views.monitoring, 'aggregate_snapshot', return_value=minimal) as aggregate, \
             patch.object(diagnostic_views.monitoring, 'worker_observation', return_value=observation) as worker:
            for user, expected in [(None, 302), (self.user, 403), (self.staff, 403), (self.admin, 200)]:
                if user:
                    client.force_login(user)
                response = client.get(self.urls[0])
                self.assertEqual(response.status_code, expected)
                self.assert_private(response)
            aggregate.assert_called_once_with()
            worker.assert_called_once_with()

    def test_overview_navigation_and_invalid_filter_targets(self):
        self.client.force_login(self.admin)
        response = self.client.get(self.urls[0])
        self.assertContains(response, '<body class="diag-overview">')
        self.assertContains(response, 'href="#main-content"')
        self.assertContains(response, 'id="main-content" tabindex="-1"')
        self.assertContains(response, 'href="#filter-heading"')
        self.assertContains(response, 'href="#events-heading"')
        self.assertContains(response, 'id="events-heading"')
        self.assertContains(response, f'href="{reverse("diagnostics_system")}" aria-current="page"')
        for route in ('food_today', 'video_project_list', 'assistant_chat'):
            self.assertContains(response, f'href="{reverse(route)}"')

        invalid = self.client.get(self.urls[0], {'component': 'bad'})
        self.assertEqual(invalid.status_code, 400)
        self.assertContains(invalid, 'href="#filter-heading"', status_code=400)
        self.assertContains(invalid, 'workspace--no-results', status_code=400)
        self.assertNotContains(invalid, 'href="#events-heading"', status_code=400)
        self.assertNotContains(invalid, 'id="events-heading"', status_code=400)

    def test_overview_run_and_home_share_navigation(self):
        self.client.force_login(self.admin)
        run = self.client.get(self.urls[1])
        self.assertContains(run, 'aria-label="Main navigation"', count=1)
        self.assertContains(run, f'href="{self.urls[0]}" aria-current="location"')
        self.assertContains(run, f'action="{self.urls[2]}"')
        self.assertContains(run, 'name="csrfmiddlewaretoken"')
        self.assertNotContains(run, 'class="diag-overview"')
        home = self.client.get('/')
        self.assertContains(home, 'class="platform-header"')
        self.assertContains(home, 'aria-label="Main navigation"', count=1)
        self.assertNotContains(home, 'class="diag-overview"')

    def test_shared_navigation_destinations_on_both_shells(self):
        self.client.force_login(self.admin)
        destinations = []
        for url in self.urls[:2]:
            response = self.client.get(url)
            html = response.content.decode()
            self.assertEqual(html.count('aria-label="Main navigation"'), 1)
            self.assertEqual(html.count('class="skip-link"'), 1)
            self.assertEqual(html.count('<main '), 1)
            self.assertIn('id="main-content" tabindex="-1"', html)
            nav = html.split('<nav class="command-navigation', 1)[1].split('</nav>', 1)[0]
            destinations.append(re.findall(r'<a href="([^"]+)"', nav))
        self.assertEqual(destinations[0], destinations[1])
        self.assertEqual(destinations[0], [
            '/', reverse('food_today'), reverse('video_project_list'),
            reverse('assistant_chat'), self.urls[0],
        ])

    def test_event_context_and_native_disclosure_on_both_pages(self):
        self.client.force_login(self.admin)
        request_id = str(uuid4())
        event = {
            'event_type': 'run.failed', 'severity': 'ERROR', 'component': 'worker',
            'timestamp': '2026-01-01T12:34:56+00:00',
            'project_id': str(self.project.pk), 'run_id': str(self.run.pk),
            'phase_id': str(self.phase.pk), 'job_id': 123, 'request_id': request_id,
            'fields': {'error_category': 'unknown', 'outcome': 'failure',
                       'status': 'failed', 'http_status': 500, 'attempt': 0},
            'exception': {'class': 'ValueError', 'frames': [
                {'file': 'apps/core/views.py', 'line': 17, 'function': 'home'}]},
        }
        for url in self.urls[:2]:
            # The overview adds a link to the returned DTO in place.
            result = {'events': [dict(event)], 'unavailable': False,
                      'truncated': False, 'next_offset': None}
            with self.subTest(url=url), patch.object(diagnostic_views, 'read_events', return_value=result):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                timeline = response.content.decode().split('<ol class="event-list">', 1)[1].split('</ol>', 1)[0]
                visible, disclosure = timeline.split('<details class="event-details">', 1)
                for text in ('run.failed', 'Severity: ERROR', 'Component: worker',
                             '2026-01-01T12:34:56+00:00', 'Exception class: ValueError',
                             'Error category: unknown', 'Outcome: failure', 'Status: failed',
                             'HTTP status: 500'):
                    self.assertIn(text, visible)
                self.assertIn('<summary>Event details', disclosure)
                self.assertIn('for event 1: run.failed at', disclosure)
                for text in (f'Project ID: {self.project.pk}', f'Run ID: {self.run.pk}',
                             f'Phase ID: {self.phase.pk}', 'Job ID: 123',
                             f'Request ID: {request_id}', 'error_category: unknown',
                             'outcome: failure', 'status: failed', 'http_status: 500',
                             'attempt: 0', 'Exception class: ValueError',
                             'Sanitized frame: apps/core/views.py:17 (home)'):
                    self.assertIn(text, disclosure)
                if url == self.urls[0]:
                    self.assertIn(f'href="{self.urls[1]}"', visible)
                    self.assertIn('Open run details<span class="visually-hidden">', visible)

    def test_http_status_only_context_on_both_pages(self):
        self.client.force_login(self.admin)
        for url in self.urls[:2]:
            for status in (403, 500):
                event = {
                    'event_type': 'request.failed', 'severity': 'ERROR', 'component': 'core',
                    'timestamp': '2026-01-01T12:34:56+00:00',
                    'run_id': str(self.run.pk), 'fields': {'http_status': status},
                }
                result = {'events': [event], 'unavailable': False,
                          'truncated': False, 'next_offset': None}
                with self.subTest(url=url, status=status), \
                     patch.object(diagnostic_views, 'read_events', return_value=result):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    timeline = response.content.decode().split('<ol class="event-list">', 1)[1].split('</ol>', 1)[0]
                    visible, disclosure = timeline.split('<details class="event-details">', 1)
                    self.assertIn(f'HTTP status: {status}', visible)
                    self.assertIn(f'http_status: {status}', disclosure)

    def test_exception_only_event_has_closed_details(self):
        self.client.force_login(self.admin)
        event = {
            'event_type': 'request.failed', 'severity': 'ERROR', 'component': 'core',
            'timestamp': '2026-01-01T12:34:56+00:00',
            'exception': {'class': 'ValueError', 'frames': []},
        }
        result = {'events': [event], 'unavailable': False,
                  'truncated': False, 'next_offset': None}
        with patch.object(diagnostic_views, 'read_events', return_value=result):
            response = self.client.get(self.urls[0])
        self.assertEqual(response.status_code, 200)
        timeline = response.content.decode().split('<ol class="event-list">', 1)[1].split('</ol>', 1)[0]
        visible, disclosure = timeline.split('<details class="event-details">', 1)
        self.assertIn('Exception class: ValueError', visible)
        self.assertIn('Exception class: ValueError', disclosure)
        self.assertIn('<summary>Event details', disclosure)
        self.assertIn('</details>', disclosure)
        self.assertNotIn('Sanitized frame:', disclosure)
        self.assertNotIn('Open run details', timeline)

    def test_pagination_links_preserve_filters(self):
        self.client.force_login(self.admin)
        for attempt in range(51):
            self.assertTrue(diagnostics.log_event(
                'phase.started', 'worker', run_id=self.run.pk, fields={'attempt': attempt},
            ))
        filters = {'event_type': 'phase.started', 'run_id': str(self.run.pk)}
        first = self.client.get(self.urls[0], filters)
        next_href = unescape(re.search(r'<a href="([^"]+)">Next page</a>',
                                       first.content.decode()).group(1))
        self.assertEqual(parse_qs(urlsplit(next_href).query),
                         {**{key: [value] for key, value in filters.items()}, 'offset': ['50']})
        second = self.client.get(self.urls[0] + next_href)
        self.assertContains(second, 'attempt: 0')
        previous_href = unescape(re.search(r'<a href="([^"]+)">Previous page</a>',
                                           second.content.decode()).group(1))
        self.assertEqual(parse_qs(urlsplit(previous_href).query),
                         {**{key: [value] for key, value in filters.items()}, 'offset': ['0']})

    def test_dashboard_renders_complete_snapshots_and_worker_observation(self):
        self.client.force_login(self.admin)
        groups = [
            {'utc_day': (date(2025, 11, 2) + timedelta(days=day % 90)).isoformat(),
             'status': 'failed' if day >= 90 else 'completed', 'count': 1,
             'duration_sample_size': 1, 'mean_duration_seconds': 12.5}
            for day in range(1, diagnostic_views.SNAPSHOT_GROUP_LIMIT + 2)
        ]
        groups.sort(key=lambda group: (group['utc_day'], group['status']))
        aggregate = {
            'snapshot_at': '2026-01-31T12:00:00+00:00',
            'start_at': '2025-11-02T12:00:00+00:00',
            'lookback_days': 90, 'lookback_config': 'configured',
            'max_lookback_days': 366, 'max_rows_per_cohort': 10_000,
            'availability': 'complete',
            'runs': {'availability': 'complete', 'rows_examined': 101, 'groups': groups},
            'jobs': {'availability': 'complete', 'rows_examined': 0, 'groups': []},
        }
        worker = {
            'label': 'last recorded activity', 'checked_at': '2026-01-31T12:00:00+00:00',
            'availability': 'available', 'truncated': False,
            'event_type': 'worker.completed', 'observed_at': '2026-01-31T11:59:00+00:00',
            'freshness': 'recent', 'stale_after_seconds': 86_400,
        }
        with patch.object(diagnostic_views.monitoring, 'aggregate_snapshot', return_value=aggregate), \
             patch.object(diagnostic_views.monitoring, 'worker_observation', return_value=worker):
            response = self.client.get(self.urls[0])
        self.assertEqual(response.status_code, 200)
        self.assert_private(response)
        self.assertContains(response, 'Run and job creation cohorts')
        self.assertContains(response, 'independent cohorts')
        self.assertContains(response, 'not historical')
        self.assertContains(response, '2026-01-31T12:00:00+00:00')
        self.assertContains(response, '12.5 seconds · n=1')
        self.assertContains(response, '1 older day/status groups are not shown.')
        self.assertContains(response, 'completed · 1')
        self.assertContains(
            response,
            'No matching records were found for this cohort in the stated creation window.',
        )
        self.assertContains(response, 'Freshness: recent')
        self.assertContains(response, 'does not establish worker health')
        self.assertNotContains(response, 'SECRET')

    def test_dashboard_incomplete_unavailable_and_unknown_are_explicit(self):
        self.client.force_login(self.admin)
        partial = {
            'snapshot_at': '2026-01-31T12:00:00+00:00',
            'start_at': '2025-11-02T12:00:00+00:00',
            'lookback_days': 90, 'lookback_config': 'configured',
            'max_lookback_days': 366, 'max_rows_per_cohort': 10_000,
            'availability': 'incomplete',
            'runs': {'availability': 'incomplete', 'rows_examined': 10_000,
                     'groups': [{'utc_day': '2026-01-31', 'status': 'unknown', 'count': 4,
                                 'duration_sample_size': 0, 'mean_duration_seconds': None}]},
            'jobs': {'availability': 'unavailable', 'rows_examined': None, 'groups': []},
        }
        observation = {
            'label': 'last recorded activity', 'checked_at': '2026-01-31T12:00:00+00:00',
            'availability': 'truncated', 'truncated': True,
            'event_type': 'worker.started', 'observed_at': '2026-01-29T12:00:00+00:00',
            'freshness': 'stale', 'stale_after_seconds': 86_400,
        }
        with patch.object(diagnostic_views.monitoring, 'aggregate_snapshot', return_value=partial), \
             patch.object(diagnostic_views.monitoring, 'worker_observation', return_value=observation):
            response = self.client.get(self.urls[0])
        self.assertContains(response, 'Data: incomplete')
        self.assertContains(response, 'Counts and duration samples shown here may be incomplete.')
        self.assertContains(response, 'unknown · 4')
        self.assertContains(response, 'Unknown · n=0 (no valid duration samples)')
        self.assertContains(response, 'Data: unavailable')
        self.assertContains(response, 'Freshness: stale')
        self.assertContains(response, 'The scan was truncated')

        unavailable_worker = {**observation, 'availability': 'unavailable', 'truncated': None,
                              'event_type': None, 'observed_at': None, 'freshness': 'unknown'}
        with patch.object(diagnostic_views.monitoring, 'aggregate_snapshot',
                          side_effect=RuntimeError('private failure')), \
             patch.object(diagnostic_views.monitoring, 'worker_observation', return_value=unavailable_worker):
            response = self.client.get(self.urls[0])
        self.assertContains(response, 'Aggregate snapshot is unavailable; no counts are inferred.')
        self.assertContains(response, 'No usable last-activity timestamp is available.')
        self.assertContains(response, 'Scan truncation could not be determined.')
        self.assertNotContains(response, 'private failure')

    def test_guided_link_only_for_active_superuser(self):
        url = reverse('video_guided_run', args=[self.project.pk, self.run.pk])
        target = self.urls[1]
        for user, visible in [(self.user, False), (self.staff, False),
                              (self.admin, True)]:
            client = Client()
            client.force_login(user)
            # Link presentation remains role-sensitive within the owner boundary.
            with override_settings(HOMELAB_OWNER_USERNAME=user.username):
                response = client.get(url)
            self.assertEqual(response.status_code, 200)
            if visible:
                self.assertContains(response, f'href="{target}"')
            else:
                self.assertNotContains(response, f'href="{target}"')

    def test_filters_pagination_and_validation(self):
        self.client.force_login(self.admin)
        for i in range(55):
            self.assertTrue(diagnostics.log_event('phase.started', 'worker', run_id=self.run.pk,
                                                  phase_id=self.phase.pk, fields={'attempt': i}))
        first = self.client.get(self.urls[0], {'event_type': 'phase.started', 'run_id': str(self.run.pk)})
        self.assertContains(first, 'Next page')
        self.assertContains(first, 'attempt: 54')
        self.assertContains(first, 'Open run details')
        self.assertNotContains(first, 'attempt: 0')
        next_page = self.client.get(self.urls[0], {'event_type': 'phase.started',
                                                   'run_id': str(self.run.pk), 'offset': 50})
        self.assertContains(next_page, 'Previous page')
        self.assertContains(next_page, 'attempt: 4')
        for query in ({'offset': 1001}, {'offset': '-1'}, {'component': 'bad'},
                      {'job_id': 'secret'}, {'run_id': '0'}, {'severity': 'bad'},
                      {'since': '2030-01-01', 'until': '2020-01-01'}):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(self.urls[0], query).status_code, 400)
        self.assertEqual(self.client.get(self.urls[1], {'offset': 1001}).status_code, 400)
        with patch.object(diagnostic_views, 'read_events', side_effect=ValueError('secret')):
            response = self.client.get(self.urls[0])
            self.assertContains(response, 'unavailable')
            self.assertNotContains(response, 'secret')

    def test_correlation_export_and_sensitive_database_exclusion(self):
        self.client.force_login(self.admin)
        diagnostics.log_event('run.started', 'worker', project_id=self.project.pk, run_id=self.run.pk)
        diagnostics.log_event('run.failed', 'worker', project_id=self.other_project.pk, run_id=self.other.pk)
        diagnostics.log_event('run.failed', 'worker', project_id=self.other_project.pk, run_id=self.run.pk)
        response = self.client.get(self.urls[1])
        self.assertContains(response, 'run.started')
        self.assertNotContains(response, 'run.failed')
        self.assertNotContains(response, 'SECRET')
        self.assertNotContains(response, 'filename.mp4')
        export = self.client.post(self.urls[2])
        self.assertEqual(export.status_code, 200)
        self.assertEqual(export['Content-Type'], 'application/zip')
        with ZipFile(io.BytesIO(export.content)) as archive:
            self.assertEqual(archive.namelist(), ['diagnostics.json'])
            raw = archive.read('diagnostics.json')
            data = json.loads(raw)
        self.assertLess(len(raw), diagnostic_views.EXPORT_MAX_BYTES)
        self.assertNotIn(b'SECRET', raw)
        self.assertNotIn(b'filename.mp4', raw)
        self.assertEqual([x['event_type'] for x in data['events']], ['run.started'])
        self.assertNotIn(str(self.other.pk).encode(), raw)
        self.assertEqual(data['phases'][0]['name'], 'import')

    def test_empty_unavailable_truncated_unknown_and_escaping(self):
        self.client.force_login(self.admin)
        empty = self.client.get(self.urls[1])
        self.assertContains(empty, 'No matching retained events')
        self.assertContains(empty, 'unknown')
        VideoRunPhase.objects.filter(pk=self.phase.pk).update(name='<script>secret</script>')
        self.assertNotContains(self.client.get(self.urls[1]), '<script>secret</script>')
        result = {'events': [{'event_type': '<script>escaped</script>', 'component': 'core',
                              'severity': 'INFO', 'timestamp': 'now'}],
                  'unavailable': False, 'truncated': True, 'next_offset': None}
        with patch.object(diagnostic_views, 'read_events', return_value=result):
            response = self.client.get(self.urls[0])
            self.assertContains(response, '&lt;script&gt;escaped&lt;/script&gt;', html=False)
            self.assertContains(response, 'scan was truncated')
        result.update(unavailable=True, events=[], truncated=False)
        with patch.object(diagnostic_views, 'read_events', return_value=result):
            self.assertContains(self.client.get(self.urls[1]), 'unavailable')
            self.assertContains(self.client.get(self.urls[0]), 'unavailable')
            response = self.client.post(self.urls[2])
            with ZipFile(io.BytesIO(response.content)) as archive:
                data = json.loads(archive.read('diagnostics.json'))
            self.assertTrue(data['events_unavailable'])
            self.assertEqual(data['events'], [])

    def test_export_removes_sanitized_frame_paths_and_is_bounded(self):
        self.client.force_login(self.admin)
        event = {'event_type': 'run.failed', 'timestamp': '2026-01-01T00:00:00+00:00',
                 'component': 'worker', 'severity': 'ERROR', 'run_id': str(self.run.pk),
                 'exception': {'class': 'ValueError', 'frames': [
                     {'file': 'apps/core/views.py', 'line': 1, 'function': 'home'}]}}
        result = {'events': [event], 'unavailable': False, 'truncated': False, 'next_offset': 100}
        with patch.object(diagnostic_views, 'read_events', return_value=result):
            response = self.client.post(self.urls[2])
        with ZipFile(io.BytesIO(response.content)) as archive:
            raw = archive.read('diagnostics.json')
            self.assertNotIn(b'apps/core/views.py', raw)
            self.assertTrue(json.loads(raw)['events_truncated'])
        with patch.object(diagnostic_views, 'EXPORT_MAX_BYTES', 10):
            self.assertEqual(self.client.post(self.urls[2]).status_code, 503)

    def test_run_paging_and_export_entry_limit(self):
        self.client.force_login(self.admin)
        for i in range(105):
            self.assertTrue(diagnostics.log_event('run.started', 'worker', run_id=self.run.pk,
                                                  fields={'attempt': i}))
        page = self.client.get(self.urls[1])
        self.assertContains(page, 'Next page')
        self.assertContains(page, 'attempt: 104')
        self.assertNotContains(page, 'attempt: 0')
        page = self.client.get(self.urls[1], {'offset': 100})
        self.assertContains(page, 'Previous page')
        self.assertContains(page, 'attempt: 0')
        response = self.client.post(self.urls[2])
        with ZipFile(io.BytesIO(response.content)) as archive:
            data = json.loads(archive.read('diagnostics.json'))
        self.assertEqual(len(data['events']), diagnostic_views.EXPORT_LIMIT)
        self.assertTrue(data['events_truncated'])

    def test_get_does_not_call_media_or_provider(self):
        self.client.force_login(self.admin)
        with patch('apps.video_editor.services.automated_run.probe_media', side_effect=AssertionError), \
             patch('apps.video_editor.services.automated_run.OllamaService', side_effect=AssertionError):
            self.assertEqual(self.client.get(self.urls[0]).status_code, 200)
            self.assertEqual(self.client.get(self.urls[1]).status_code, 200)
