"""Committed owner session API tests with synthetic identities and sessions."""
import json
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.base import CreateError
from django.contrib.sessions.models import Session
from django.db import DatabaseError, transaction
from django.test import Client, TransactionTestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone

from apps.core.api import session_views
from apps.core.session_backend import SessionConflict, SessionStore, SessionUnavailable


@override_settings(
    ROOT_URLCONF='config.urls',
    HOMELAB_OWNER_USERNAME='session-owner',
    ALLOWED_HOSTS=['testserver'],
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
    DEBUG=True,
)
class SessionAPITests(TransactionTestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user('session-owner', password='synthetic-owner-password')
        self.other = users.create_user('session-other', password='synthetic-other-password')
        self.client = Client(enforce_csrf_checks=True, raise_request_exception=False)
        self.credentials = {'username': 'session-owner', 'password': 'synthetic-owner-password'}

    def csrf(self, client=None):
        client = client or self.client
        response = client.get('/api/v1/auth/csrf/')
        self.assertEqual(response.status_code, 200)
        return response.json()['data']['csrf_token']

    def post(self, url, body, token=None, client=None):
        client = client or self.client
        headers = {'HTTP_X_CSRFTOKEN': token} if token else {}
        return client.post(url, json.dumps(body), content_type='application/json', **headers)

    def login(self, token=None, client=None):
        return self.post('/api/v1/auth/login/', self.credentials, token, client)

    def test_exact_public_routes_methods_and_protected_unknowns(self):
        for name, path in (
            ('auth-csrf', '/api/v1/auth/csrf/'), ('auth-login', '/api/v1/auth/login/'),
            ('auth-logout', '/api/v1/auth/logout/'),
        ):
            self.assertEqual(reverse('api_v1:' + name), path)
            self.assertEqual(resolve(path).view_name, 'api_v1:' + name)
        self.assertEqual(self.client.get('/api/v1/auth/csrf/').status_code, 200)
        self.assertEqual(self.client.get('/api/v1/auth/login/').status_code, 405)
        self.assertEqual(self.client.post('/api/v1/auth/csrf/').status_code, 405)
        for path in ('/api/v1/auth/logout/', '/api/v1/auth/unknown/', '/api/v1/auth/recover/',
                     '/api/v1/auth/login/extra/', '/api/v1/auth/csrf/extra/'):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()['error']['code'], 'not_authenticated')
            self.assertNotIn('Location', response)
        self.assertEqual(self.client.get('/api/v1/health/').status_code, 200)

    def test_login_logout_and_same_owner_relogin_rotate_sessions_and_csrf(self):
        token = self.csrf()
        self.assertEqual(self.login().status_code, 403)
        cross_origin = self.client.post(
            '/api/v1/auth/login/', json.dumps(self.credentials), content_type='application/json',
            HTTP_X_CSRFTOKEN=token, HTTP_ORIGIN='https://untrusted.invalid',
        )
        self.assertEqual(cross_origin.status_code, 403)
        self.assertEqual(self.client.get('/api/v1/version/').status_code, 401)
        initial = self.client.session
        initial['assistant_chat_messages'] = ['synthetic']
        initial.save()
        self.client.cookies[settings.SESSION_COOKIE_NAME] = initial.session_key
        old_key = initial.session_key
        response = self.login(token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {'data': {'authenticated': True}})
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        self.assertNotIn('synthetic-owner-password', response.content.decode())
        first_key = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        self.assertNotEqual(first_key, old_key)
        self.assertFalse(Session.objects.filter(session_key=old_key).exists())
        self.assertEqual(SessionStore(first_key)['assistant_chat_messages'], ['synthetic'])
        self.assertEqual(self.client.get('/api/v1/version/').status_code, 200)
        removed = self.client.get('/api/v1/auth/recover/')
        self.assertEqual(removed.status_code, 404)
        self.assertEqual(removed.json()['error']['code'], 'not_found')
        self.assertEqual(self.client.get('/api/v1/auth/logout/').status_code, 405)
        self.assertEqual(self.post('/api/v1/auth/logout/', {}, token).status_code, 403)
        new_token = self.csrf()
        relogin = self.login(new_token)
        self.assertEqual(relogin.status_code, 200)
        second_key = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        self.assertNotEqual(second_key, first_key)
        self.assertFalse(Session.objects.filter(session_key=first_key).exists())
        self.assertEqual(self.post('/api/v1/auth/logout/', {}, new_token).status_code, 403)
        logout = self.post('/api/v1/auth/logout/', {}, self.csrf())
        self.assertEqual(logout.status_code, 200)
        self.assertEqual(logout.json(), {'data': {'authenticated': False}})
        self.assertFalse(Session.objects.filter(session_key=second_key).exists())
        self.assertEqual(logout.cookies[settings.SESSION_COOKIE_NAME]['max-age'], 0)
        self.assertEqual(self.client.get('/api/v1/version/').status_code, 401)
        self.assertEqual(self.client.get('/api/v1/auth/unknown/').status_code, 401)

    def test_invalid_nonowner_and_unsupported_payloads_are_uniform_and_bounded(self):
        token = self.csrf()
        cases = (
            {'username': 'session-owner', 'password': 'wrong'},
            {'username': 'session-other', 'password': 'synthetic-other-password'},
            {'username': 'missing', 'password': 'wrong'},
        )
        responses = [self.post('/api/v1/auth/login/', body, token) for body in cases]
        self.assertEqual([response.status_code for response in responses], [401] * 3)
        self.assertTrue(all(response.json() == responses[0].json() for response in responses))
        self.assertTrue(all(response['WWW-Authenticate'] == 'Session' for response in responses))
        self.assertFalse(Session.objects.exists())
        for body in ('{', '{"username":"a","username":"b","password":"c"}',
                     '{"username":"a","password":"b","extra":true}', '[]'):
            response = self.client.post('/api/v1/auth/login/', body, content_type='application/json',
                                        HTTP_X_CSRFTOKEN=token)
            self.assertEqual(response.status_code, 400)
        with patch.object(session_views.auth, 'authenticate') as authenticate:
            response = self.client.post('/api/v1/auth/login/', 'x' * 8193,
                                        content_type='application/json', HTTP_X_CSRFTOKEN=token)
            self.assertEqual(response.status_code, 413)
            response = self.client.post('/api/v1/auth/login/', {'username': 'session-owner'})
            self.assertEqual(response.status_code, 415)
            authenticate.assert_not_called()
        self.assertFalse(Session.objects.exists())

    def test_nonowner_and_anonymous_cannot_logout(self):
        token = self.csrf()
        self.assertEqual(self.post('/api/v1/auth/logout/', {}, token).status_code, 401)
        self.client.force_login(self.other)
        self.assertEqual(self.post('/api/v1/auth/logout/', {}, token).status_code, 403)
        self.assertEqual(self.client.get('/api/v1/auth/unknown/').status_code, 403)
        self.assertEqual(self.client.get('/api/v1/auth/recover/').status_code, 403)
        self.assertEqual(self.client.get('/api/v1/auth/csrf/').status_code, 200)

    def test_owner_login_replaces_an_existing_nonowner_session(self):
        self.client.force_login(self.other)
        old = self.client.session
        old['assistant_chat_messages'] = ['synthetic nonowner data']
        old.save()
        old_key = old.session_key
        response = self.login(self.csrf())
        self.assertEqual(response.status_code, 200)
        new_key = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        self.assertNotEqual(new_key, old_key)
        self.assertFalse(Session.objects.filter(session_key=old_key).exists())
        self.assertNotIn('assistant_chat_messages', SessionStore(new_key))
        self.assertEqual(self.client.get('/api/v1/version/').status_code, 200)

    def test_failure_does_not_issue_rotated_session_or_csrf_cookies(self):
        token = self.csrf()
        with self.assertLogs('apps.core.api.session_views', level='WARNING') as logs:
            for failure, status in (
                (SessionConflict(), 409), (SessionUnavailable(), 409),
                (DatabaseError('private database'), 503),
            ):
                with self.subTest(status=status), patch.object(SessionStore, 'guarded_save', side_effect=failure):
                    response = self.login(token)
                    self.assertEqual(response.status_code, status)
                    self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
                    self.assertNotIn(settings.CSRF_COOKIE_NAME, response.cookies)
                    self.assertNotIn('private', response.content.decode())
                    self.assertFalse(Session.objects.exists())
        self.assertNotIn('private', '\n'.join(logs.output))
        self.assertTrue(all(record.exc_info is None for record in logs.records))
        with patch.object(transaction.get_connection(), 'commit', side_effect=DatabaseError('private commit')):
            response = self.login(token)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertNotIn(settings.CSRF_COOKIE_NAME, response.cookies)
        self.assertFalse(Session.objects.exists())
        self.assertEqual(self.login(token).status_code, 200)

    def test_repeated_create_errors_fail_closed_without_an_unbounded_retry(self):
        token = self.csrf()
        with patch.object(SessionStore, 'save', side_effect=CreateError('private')) as save:
            response = self.login(token)
        self.assertEqual(save.call_count, 3)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertNotIn(settings.CSRF_COOKIE_NAME, response.cookies)
        self.assertFalse(Session.objects.exists())

    def test_nested_transactions_fail_closed_before_session_changes(self):
        token = self.csrf()
        with transaction.atomic():
            response = self.login(token)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
            self.assertFalse(Session.objects.exists())
        self.assertEqual(self.login(token).status_code, 200)

    def test_stale_session_writes_conflict_before_login_or_logout(self):
        self.assertEqual(self.login(self.csrf()).status_code, 200)
        key = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        original_bounded = session_views.bounded_body
        for path, body in (('/api/v1/auth/login/', self.credentials), ('/api/v1/auth/logout/', {})):
            token = self.csrf()

            def interleave(request):
                result = original_bounded(request)
                request.session.get('assistant_permissions')
                concurrent = SessionStore(key)
                concurrent['assistant_permissions'] = {'synthetic': path}
                concurrent.guarded_save()
                return result

            with self.subTest(path=path), patch.object(session_views, 'bounded_body', side_effect=interleave):
                response = self.post(path, body, token)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()['error']['code'], 'session_conflict')
                self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
                self.assertNotIn(settings.CSRF_COOKIE_NAME, response.cookies)
                self.assertEqual(self.client.cookies[settings.SESSION_COOKIE_NAME].value, key)
                self.assertEqual(SessionStore(key)['assistant_permissions'], {'synthetic': path})
                self.assertEqual(self.client.get('/api/v1/version/').status_code, 200)

    def test_logout_failure_preserves_existing_session_and_cookie(self):
        self.assertEqual(self.login(self.csrf()).status_code, 200)
        key = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        token = self.csrf()
        with patch.object(SessionStore, 'guarded_save', side_effect=DatabaseError('private')):
            response = self.post('/api/v1/auth/logout/', {}, token)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertTrue(Session.objects.filter(session_key=key).exists())
        self.assertEqual(self.client.get('/api/v1/version/').status_code, 200)
        self.assertEqual(self.post('/api/v1/auth/logout/', {}, token).status_code, 200)

    def test_deleted_or_expired_session_requires_external_cookie_removal(self):
        for mode in ('deleted', 'expired'):
            with self.subTest(mode=mode):
                client = Client(enforce_csrf_checks=True)
                self.assertEqual(self.login(self.csrf(client), client).status_code, 200)
                key = client.cookies[settings.SESSION_COOKIE_NAME].value
                token = self.csrf(client)
                if mode == 'deleted':
                    Session.objects.filter(session_key=key).delete()
                else:
                    Session.objects.filter(session_key=key).update(
                        expire_date=timezone.now() - timedelta(seconds=1),
                    )
                response = self.login(token, client)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()['error']['code'], 'session_stale')
                self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
                self.assertNotIn(settings.CSRF_COOKIE_NAME, response.cookies)
                self.assertNotIn('Retry-After', response)
                self.assertIn('no-store', response['Cache-Control'])
                for secret in (key, token, 'synthetic-owner-password'):
                    self.assertNotIn(secret, response.content.decode())
                retry = self.login(token, client)
                self.assertEqual(retry.status_code, 409)
                self.assertNotIn(settings.SESSION_COOKIE_NAME, retry.cookies)
                # This simulates cookie-jar management outside browser JavaScript.
                client.cookies.pop(settings.SESSION_COOKIE_NAME)
                success = self.login(token, client)
                self.assertEqual(success.status_code, 200)
                new_key = client.cookies[settings.SESSION_COOKIE_NAME].value
                self.assertNotEqual(new_key, key)
                client.cookies.update(response.cookies)
                self.assertEqual(client.cookies[settings.SESSION_COOKIE_NAME].value, new_key)
                self.assertEqual(client.get('/api/v1/version/').status_code, 200)
                self.assertEqual(self.post('/api/v1/auth/logout/', {}, token, client).status_code, 403)
                self.assertEqual(self.post('/api/v1/auth/logout/', {}, self.csrf(client), client).status_code, 200)

    def test_failed_logout_commit_does_not_remove_session_or_send_cookie(self):
        self.assertEqual(self.login(self.csrf()).status_code, 200)
        key = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        token = self.csrf()
        with patch.object(transaction.get_connection(), 'commit', side_effect=DatabaseError('private')):
            response = self.post('/api/v1/auth/logout/', {}, token)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertTrue(Session.objects.filter(session_key=key).exists())
        self.assertEqual(self.client.get('/api/v1/version/').status_code, 200)
        self.assertEqual(self.post('/api/v1/auth/logout/', {}, token).status_code, 200)

    @override_settings(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_SAMESITE='Strict')
    def test_session_cookie_settings_and_unsupported_session_csrf_fail_closed(self):
        response = self.login(self.csrf())
        cookie = response.cookies[settings.SESSION_COOKIE_NAME]
        self.assertTrue(cookie['secure'])
        self.assertTrue(cookie['httponly'])
        self.assertEqual(cookie['samesite'], 'Strict')
        with override_settings(CSRF_USE_SESSIONS=True):
            self.assertEqual(self.client.get('/api/v1/auth/csrf/').status_code, 503)
            self.assertEqual(self.login().status_code, 503)
