"""Integration tests against the production URL configuration and synthetic database."""
import sqlite3
from unittest.mock import Mock, patch
from uuid import UUID

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.exceptions import SuspiciousOperation
from django.db import DatabaseError, IntegrityError, OperationalError, connection
from django.http import HttpResponse, StreamingHttpResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.test import Client, TestCase, override_settings
from django.urls import resolve, reverse
from rest_framework.response import Response

from apps.core.session_backend import SessionConflict, SessionUnavailable


@override_settings(
    ROOT_URLCONF='config.urls',
    HOMELAB_OWNER_USERNAME='integration-owner',
    ALLOWED_HOSTS=['testserver'],
    DEBUG=True,
)
class APIIntegrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user(username='integration-owner')
        cls.other = users.create_user(username='integration-other')

    def setUp(self):
        self.owner_client = Client(enforce_csrf_checks=True)
        self.owner_client.force_login(self.owner)

    def csrf(self):
        self.assertEqual(self.owner_client.get('/auth/login/').status_code, 200)
        return self.owner_client.cookies['csrftoken'].value

    def test_namespace_mounts_and_desktop_routes_are_distinct(self):
        routes = (
            ('api_v1:food_api:items', '/api/v1/food/items/'),
            ('api_v1:video_api:projects', '/api/v1/video/projects/'),
            ('api_v1:assistant_api_v1:conversations', '/api/v1/assistant/conversations/'),
            ('api_v1:readiness', '/api/v1/readiness/'),
            ('api_v1:version', '/api/v1/version/'),
            ('api_v1:system-monitoring', '/api/v1/system/monitoring/'),
            ('api_v1:system-ollama', '/api/v1/system/ollama/'),
        )
        for name, url in routes:
            with self.subTest(name=name):
                self.assertEqual(reverse(name), url)
                self.assertEqual(resolve(url).view_name, name)
        for url in ('/food/', '/video/', '/assistant/'):
            with self.subTest(url=url):
                self.assertFalse(resolve(url).view_name.startswith('api_v1:'))
        self.assertIn('text/html', self.owner_client.get('/not-a-desktop-route/')['Content-Type'])

    def test_slash_redirects_only_for_safe_methods_and_known_routes(self):
        routes = (
            ('/api/v1/food/items?search=synthetic', '/api/v1/food/items/?search=synthetic'),
            ('/api/v1/video/projects', '/api/v1/video/projects/'),
            ('/api/v1/assistant/conversations', '/api/v1/assistant/conversations/'),
            ('/api/v1/version', '/api/v1/version/'),
        )
        for url, target in routes:
            with self.subTest(url=url):
                response = self.owner_client.get(url)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response['Location'], target)
        head = self.owner_client.head('/api/v1/food/items?x=1')
        self.assertEqual(head.status_code, 301)
        self.assertEqual(head['Location'], '/api/v1/food/items/?x=1')
        missing = self.owner_client.get('/api/v1/food/not-a-route?x=1')
        self.assertEqual(missing.status_code, 404)
        self.assertNotIn('Location', missing)
        self.assertEqual(missing.json()['error']['code'], 'not_found')
        redirect = self.owner_client.get('/api/v1/food/items/1/calculate')
        self.assertEqual(redirect.status_code, 301)
        method_error = self.owner_client.get(redirect['Location'])
        self.assertEqual(method_error.status_code, 405)
        self.assertEqual(method_error.json()['error']['code'], 'method_not_allowed')
        with override_settings(APPEND_SLASH=False):
            self.assertEqual(self.owner_client.get('/api/v1/food/items').status_code, 404)
        token = self.csrf()
        for method in ('post', 'put', 'patch', 'delete'):
            with self.subTest(method=method):
                response = getattr(self.owner_client, method)(
                    '/api/v1/food/items', '{"name":"synthetic"}',
                    content_type='application/json', HTTP_X_CSRFTOKEN=token,
                )
                self.assertEqual(response.status_code, 404)
                self.assertNotIn('Location', response)
        no_csrf = Client(enforce_csrf_checks=True)
        no_csrf.force_login(self.owner)
        self.assertEqual(no_csrf.post('/api/v1/food/items', '{}', content_type='application/json').status_code, 403)

    def test_anonymous_and_nonowner_access_is_json_without_redirect(self):
        routes = (
            '/api/v1/food/items/', '/api/v1/video/projects/',
            '/api/v1/assistant/conversations/', '/api/v1/readiness/',
            '/api/v1/version/', '/api/v1/system/monitoring/',
            '/api/v1/system/ollama/', '/api/v1/missing/',
            '/api/v1/auth/unknown/', '/api/v1/auth/logout/',
        )
        for user, status, code in (
            (None, 401, 'not_authenticated'), (self.other, 403, 'permission_denied'),
        ):
            client = Client(enforce_csrf_checks=True)
            if user:
                client.force_login(user)
            for url in routes:
                for method in ('get', 'post'):
                    with self.subTest(user=user, url=url, method=method):
                        response = getattr(client, method)(url)
                        self.assertEqual(response.status_code, status)
                        self.assertNotIn('Location', response)
                        self.assertEqual(response.json()['error']['code'], code)

    def test_health_readiness_version_and_owner_lists(self):
        health = Client().get('/api/v1/health/')
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json(), {'data': {'status': 'ok', 'api_version': 'v1'}})
        with patch('apps.core.api.views.database_status', return_value={'state': 'available'}):
            readiness = self.owner_client.get('/api/v1/readiness/')
        self.assertEqual(readiness.status_code, 200)
        self.assertEqual(readiness.json(), {
            'data': {'status': 'ready', 'dependencies': {'database': {'state': 'available'}}},
        })
        with patch('apps.core.api.views.database_status', return_value={'state': 'unavailable'}):
            readiness = self.owner_client.get('/api/v1/readiness/')
        self.assertEqual(readiness.status_code, 503)
        self.assertEqual(readiness.json()['data']['status'], 'not_ready')
        self.assertEqual(self.owner_client.get('/api/v1/version/').json(), {
            'data': {'api_version': 'v1'},
        })
        for url in ('/api/v1/food/items/', '/api/v1/video/projects/',
                    '/api/v1/assistant/conversations/'):
            with self.subTest(url=url):
                response = self.owner_client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {'data': [], 'next': None})

    def test_csrf_rejected_and_validated_posts_reach_each_mount(self):
        routes = ('/api/v1/food/items/', '/api/v1/video/projects/',
                  '/api/v1/assistant/conversations/', '/api/v1/unmatched/')
        for url in routes:
            with self.subTest(url=url):
                response = self.owner_client.post(url, '{}', content_type='application/json')
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()['error']['code'], 'permission_denied')
        token = self.csrf()
        for url in routes[:-1]:
            with self.subTest(url=url):
                response = self.owner_client.post(
                    url, '{', content_type='application/json',
                    HTTP_X_CSRFTOKEN=token, HTTP_IDEMPOTENCY_KEY='malformed',
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn('error', response.json())
        response = self.owner_client.post(
            routes[-1], '{}', content_type='application/json', HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['error']['code'], 'not_found')

    def test_food_and_video_idempotency_on_real_mounts(self):
        token = self.csrf()
        cases = (
            ('/api/v1/food/items/', {
                'name': 'Synthetic oats', 'item_type': 'ingredient',
                'nutrition_basis_unit': 'g', 'calories_per_100': '200.00',
            }, 'food-key'),
            ('/api/v1/video/projects/', {
                'name': 'Synthetic project', 'review_mode': 'manual',
                'target_duration_seconds': 60,
            }, 'video-key'),
        )
        for url, body, key in cases:
            with self.subTest(url=url):
                headers = {'HTTP_X_CSRFTOKEN': token, 'HTTP_IDEMPOTENCY_KEY': key}
                missing_key = self.owner_client.post(
                    url, body, content_type='application/json', HTTP_X_CSRFTOKEN=token,
                )
                self.assertEqual(missing_key.status_code, 400)
                self.assertEqual(missing_key.json()['error']['code'], 'invalid_idempotency_key')
                first = self.owner_client.post(url, body, content_type='application/json', **headers)
                replay = self.owner_client.post(url, body, content_type='application/json', **headers)
                self.assertEqual(first.status_code, 201, first.content)
                self.assertEqual(replay.status_code, 201)
                self.assertEqual(replay.json(), first.json())
                changed = self.owner_client.post(
                    url, {**body, 'name': 'Changed'}, content_type='application/json', **headers,
                )
                self.assertEqual(changed.status_code, 409)
                self.assertEqual(len(self.owner_client.get(url).json()['data']), 1)

    def test_json_404_and_405_do_not_swallow_matched_views(self):
        expected = {'error': {
            'code': 'not_found', 'message': 'The requested resource was not found.', 'fields': {},
        }}
        for url in (
            '/api/v1/private-debug-marker/', '/api/v1/food/no-such-route/',
            '/api/v1/video/no-such-route/', '/api/v1/assistant/no-such-route/',
            '/api/v1/auth/unknown/', '/api/v1/food/items/999999/',
            f'/api/v1/video/projects/{UUID(int=1)}/',
        ):
            with self.subTest(url=url):
                response = self.owner_client.get(url)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json(), expected)
        response = self.owner_client.get('/api/v1/food/items/1/calculate/')
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.json()['error']['code'], 'method_not_allowed')
        self.assertIn('POST', response['Allow'])
        token = self.csrf()
        for url in (
            f'/api/v1/video/projects/{UUID(int=1)}/assets/',
            '/api/v1/assistant/profiles/',
        ):
            with self.subTest(url=url):
                response = self.owner_client.post(
                    url, '{}', content_type='application/json', HTTP_X_CSRFTOKEN=token,
                )
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response.json()['error']['code'], 'method_not_allowed')
                self.assertIn('GET', response['Allow'])
        health = Client().post('/api/v1/health/')
        self.assertEqual(health.status_code, 405)
        self.assertEqual(health.json()['error']['code'], 'method_not_allowed')

    def test_unexpected_api_errors_are_sanitized_and_safely_logged(self):
        sentinel = 'private-synthetic-exception-and-provider-data'
        self.owner_client.raise_request_exception = False
        expected = {'error': {
            'code': 'internal_error', 'message': 'The request could not be completed.', 'fields': {},
        }}
        failures = (
            ('apps.food.api.views.page', '/api/v1/food/items/', 'apps.core.api.exceptions'),
            ('apps.core.api.views.resolve', '/api/v1/unmatched', 'apps.core.api.middleware'),
            ('apps.core.owner_auth.is_owner', '/api/v1/version/', 'django.request'),
            ('django.contrib.auth.middleware.AuthenticationMiddleware.process_request',
             '/api/v1/version/', 'django.request'),
        )
        for target, url, logger in failures:
            with self.subTest(target=target), self.assertLogs(logger, level='ERROR') as captured:
                with patch(target, side_effect=RuntimeError(sentinel)):
                    response = self.owner_client.get(url)
                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json(), expected)
                self.assertIn('no-store', response['Cache-Control'])
                self.assertNotIn(sentinel, response.content.decode())
                self.assertNotIn(sentinel, '\n'.join(captured.output))
                self.assertNotIn('Traceback', '\n'.join(captured.output))
                self.assertTrue(any('Unexpected API error.' in line for line in captured.output), captured.output)
                if logger == 'django.request':
                    for record in captured.records:
                        self.assertIsNone(record.exc_info)
                        self.assertIsNone(record.request)
        handler = self.owner_client.handler
        view_middleware = [
            Mock(side_effect=RuntimeError(sentinel))
            if isinstance(getattr(method, '__self__', None), CsrfViewMiddleware) else method
            for method in handler._view_middleware
        ]
        with patch.object(handler, '_view_middleware', view_middleware), \
                self.assertLogs('django.request', level='ERROR') as captured:
            response = self.owner_client.get('/api/v1/version/')
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), expected)
        self.assertNotIn(sentinel, '\n'.join(captured.output))
        self.assertIsNone(captured.records[0].exc_info)
        self.assertIsNone(captured.records[0].request)

    def test_known_500_codes_are_rebuilt_without_trusting_the_response(self):
        sentinel = 'private-synthetic-response'
        cases = (
            (Response({'error': {'code': 'operation_failed', 'message': sentinel, 'fields': {'x': sentinel}},
                       'extra': sentinel}, status=500), 'operation_failed'),
            (Response({'error': {'code': 'transaction_not_durable', 'message': sentinel}}, status=500),
             'transaction_not_durable'),
            (Response({'error': {'code': 'unknown', 'message': sentinel}}, status=500), 'internal_error'),
            (Response({'error': {'code': [sentinel]}}, status=500), 'internal_error'),
            (HttpResponse('{invalid ' + sentinel, status=500, content_type='application/json'), 'internal_error'),
            (HttpResponse('x' * 4097, status=500, content_type='application/json'), 'internal_error'),
            (StreamingHttpResponse(iter([sentinel]), status=500, content_type='application/json'), 'internal_error'),
        )
        with self.assertLogs('apps.core.api.middleware', level='ERROR') as logs:
            for original, code in cases:
                with self.subTest(code=code), patch('apps.food.api.views.page', return_value=original):
                    response = self.owner_client.get('/api/v1/food/items/')
                    self.assertEqual(response.status_code, 500)
                    self.assertEqual(response.json(), {'error': {
                        'code': code, 'message': 'The operation could not be completed.'
                        if code != 'internal_error' else 'The request could not be completed.',
                        'fields': {},
                    }})
                    self.assertNotIn(sentinel, response.content.decode())
        self.assertNotIn(sentinel, '\n'.join(logs.output))

    def test_security_logger_sanitizes_only_api_requests(self):
        sentinel = 'private-synthetic-security-error'
        self.owner_client.raise_request_exception = False
        # Initialize the real middleware before capturing its security logger.
        self.owner_client.get('/api/v1/version/')
        for path, is_versioned in (('/api/v1/version/', True), ('/desktop-missing/', False)):
            with self.subTest(path=path), self.assertLogs(
                'django.security.SuspiciousOperation', level='ERROR',
            ) as logs:
                with patch('apps.core.owner_auth.is_owner', side_effect=SuspiciousOperation(sentinel)):
                    response = self.owner_client.get(path)
                self.assertEqual(response.status_code, 400)
                if is_versioned:
                    self.assertEqual(response.json()['error']['code'], 'invalid_request')
                    self.assertNotIn(sentinel, response.content.decode())
                    self.assertEqual(logs.records[0].getMessage(), 'API security request rejected.')
                    self.assertIsNone(logs.records[0].exc_info)
                    self.assertIsNone(logs.records[0].request)
                else:
                    self.assertEqual(logs.records[0].getMessage(), sentinel)

    def test_pre_view_database_failures_and_conflicts_are_distinct(self):
        self.owner_client.raise_request_exception = False
        busy, locked, nonbusy = self.sqlite_failures()
        cases = (
            ('apps.core.session_backend.SessionStore.load', DatabaseError('private database'),
             503, 'database_unavailable', True),
            ('django.contrib.auth.middleware.AuthenticationMiddleware.process_request',
             DatabaseError('private database'), 503, 'database_unavailable', True),
            ('apps.core.owner_auth.is_owner', IntegrityError('private conflict'), 409, 'state_conflict', False),
            ('apps.core.owner_auth.is_owner', busy, 409, 'database_busy', True),
            ('apps.core.owner_auth.is_owner', locked, 409, 'database_busy', True),
            ('apps.core.owner_auth.is_owner', nonbusy, 503, 'database_unavailable', True),
        )
        for target, exception, status, code, retry in cases:
            with self.subTest(target=target, code=code), self.assertLogs('django.request', level='ERROR') as logs:
                with patch(target, side_effect=exception):
                    response = self.owner_client.get('/api/v1/version/')
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json()['error']['code'], code)
                self.assertNotIn('private', response.content.decode())
                self.assertNotIn('private', '\n'.join(logs.output))
                if retry:
                    self.assertEqual(response['Retry-After'], '1')
                else:
                    self.assertNotIn('Retry-After', response)

    def sqlite_failures(self):
        first = sqlite3.connect('file:api-integration-lock?mode=memory&cache=shared', uri=True)
        second = sqlite3.connect('file:api-integration-lock?mode=memory&cache=shared', uri=True)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        first.execute('CREATE TABLE synthetic (value INTEGER)')
        with self.assertRaises(sqlite3.OperationalError) as nonbusy:
            second.execute('SELECT * FROM synthetic_missing')
        self.assertEqual(nonbusy.exception.sqlite_errorcode & 255, sqlite3.SQLITE_ERROR)
        first.execute('INSERT INTO synthetic VALUES (1)')
        with self.assertRaises(sqlite3.OperationalError) as locked:
            second.execute('INSERT INTO synthetic VALUES (2)')
        self.assertEqual(locked.exception.sqlite_errorcode & 255, sqlite3.SQLITE_LOCKED)
        busy_cause = sqlite3.OperationalError('private busy')
        busy_cause.sqlite_errorcode = sqlite3.SQLITE_BUSY
        results = []
        for cause in (busy_cause, locked.exception, nonbusy.exception):
            wrapped = OperationalError('private database')
            wrapped.__cause__ = cause
            results.append(wrapped)
        return results

    def test_unexpected_drf_failure_rolls_back_atomic_requests(self):
        self.owner_client.raise_request_exception = False
        busy, locked, nonbusy = self.sqlite_failures()
        for exception, status, code, retry in (
            (RuntimeError('private synthetic failure'), 500, 'internal_error', False),
            (DatabaseError('private synthetic database'), 503, 'database_unavailable', True),
            (IntegrityError('private synthetic conflict'), 409, 'state_conflict', False),
            (busy, 409, 'database_busy', True),
            (locked, 409, 'database_busy', True),
            (nonbusy, 503, 'database_unavailable', True),
        ):
            def partial_write(*args, **kwargs):
                get_user_model().objects.filter(pk=self.owner.pk).update(first_name='synthetic partial')
                raise exception

            with self.subTest(status=status), patch.dict(connection.settings_dict, {'ATOMIC_REQUESTS': True}), \
                    patch('apps.food.api.views.page', side_effect=partial_write), \
                    self.assertLogs('apps.core.api.exceptions', level='ERROR'):
                response = self.owner_client.get('/api/v1/food/items/')
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.json()['error']['code'], code)
            self.assertNotIn('private', response.content.decode())
            if retry:
                self.assertEqual(response['Retry-After'], '1')
            else:
                self.assertNotIn('Retry-After', response)
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.first_name, '')

    def test_session_errors_roll_back_atomic_requests_without_saving_session(self):
        session_key = self.owner_client.session.session_key
        original_session = Session.objects.get(session_key=session_key).session_data
        for exception, status, code in (
            (SessionConflict('private synthetic conflict'), 409, 'state_conflict'),
            (SessionUnavailable('private synthetic failure'), 401, 'session_unavailable'),
        ):
            def partial_write(request, *args, **kwargs):
                get_user_model().objects.filter(pk=self.owner.pk).update(first_name='synthetic partial')
                request.session['synthetic_pending'] = 'private synthetic session'
                raise exception

            with self.subTest(code=code), patch.dict(connection.settings_dict, {'ATOMIC_REQUESTS': True}), \
                    patch('apps.food.api.views.page', side_effect=partial_write):
                response = self.owner_client.get('/api/v1/food/items/')
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.json()['error']['code'], code)
            if status == 401:
                self.assertEqual(response['WWW-Authenticate'], 'Session')
            else:
                self.assertNotIn('WWW-Authenticate', response)
            self.assertNotIn('private', response.content.decode())
            self.assertNotIn('sessionid', response.cookies)
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.first_name, '')
            self.assertEqual(Session.objects.get(session_key=session_key).session_data, original_session)

    def test_assistant_session_errors_skip_both_session_snapshots(self):
        from apps.assistant.models import Conversation

        conversation = Conversation.objects.create(owner=self.owner, title='Synthetic title')
        session_key = self.owner_client.session.session_key
        token = self.csrf()
        original_session = Session.objects.get(session_key=session_key).session_data
        for exception, status, code in (
            (SessionConflict('private synthetic conflict'), 409, 'state_conflict'),
            (SessionUnavailable('private synthetic failure'), 401, 'session_unavailable'),
        ):
            def fail_guard(request, fresh):
                self.assertIsNot(request.session, request._request.session)
                self.assertIs(request._request.session, fresh)
                request.session['synthetic_old'] = 'private synthetic session'
                fresh['synthetic_fresh'] = 'private synthetic session'
                raise exception

            with self.subTest(code=code), patch(
                'apps.assistant.services.conversations._guard_session', side_effect=fail_guard,
            ):
                response = self.owner_client.patch(
                    f'/api/v1/assistant/conversations/{conversation.pk}/',
                    '{"title":"Changed title","version":0}',
                    content_type='application/json', HTTP_X_CSRFTOKEN=token,
                )
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.json()['error']['code'], code)
            if status == 401:
                self.assertEqual(response['WWW-Authenticate'], 'Session')
            else:
                self.assertNotIn('WWW-Authenticate', response)
            self.assertNotIn('private', response.content.decode())
            self.assertNotIn('sessionid', response.cookies)
            conversation.refresh_from_db()
            self.assertEqual((conversation.title, conversation.version), ('Synthetic title', 0))
            self.assertEqual(Session.objects.get(session_key=session_key).session_data, original_session)
        retry = self.owner_client.patch(
            f'/api/v1/assistant/conversations/{conversation.pk}/',
            '{"title":"Changed title","version":0}',
            content_type='application/json', HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(retry.status_code, 200)

    def test_replaced_error_responses_close_resources_once_without_streaming(self):
        class NeverIterate:
            def __init__(self):
                self.close = Mock()

            def __iter__(self):
                return self

            def __next__(self):
                raise AssertionError('The error stream must not be consumed.')

        with self.assertLogs('apps.core.api.middleware', level='ERROR'):
            for status in (400, 500):
                for streaming in (False, True):
                    with self.subTest(status=status, streaming=streaming):
                        source = NeverIterate()
                        if streaming:
                            original = StreamingHttpResponse(source, status=status, content_type='text/html')
                        else:
                            original = HttpResponse('private error', status=status, content_type='text/html')
                        closer = Mock()
                        original._resource_closers.append(closer)
                        with patch('apps.food.api.views.page', return_value=original):
                            response = self.owner_client.get('/api/v1/food/items/')
                        self.assertEqual(response.status_code, status)
                        self.assertNotIn('private', response.content.decode())
                        closer.assert_called_once_with()
                        if streaming:
                            source.close.assert_called_once_with()
                        response.close()
                        closer.assert_called_once_with()
                        if streaming:
                            source.close.assert_called_once_with()
