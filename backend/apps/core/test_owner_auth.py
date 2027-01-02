"""Real-client checks against the complete URL tree, with synthetic users only."""
import re
from uuid import UUID

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.test import Client, TestCase, override_settings
from django.urls import URLResolver, get_resolver, path
from django.http import JsonResponse
from django.middleware.csrf import get_token

from .owner_auth import is_owner
from apps.food.models import FoodItem


def route_inventory(patterns=None, prefix=''):
    for pattern in patterns or get_resolver().url_patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from route_inventory(pattern.url_patterns, route)
        else:
            # Admin uses regex patterns; its representative boundary is tested separately.
            if route.startswith('admin/'):
                continue
            concrete = re.sub(
                r'<(?:(\w+):)?(\w+)>',
                lambda m: str(UUID(int=1)) if m[1] == 'uuid' else
                '1' if m[1] == 'int' else 'test',
                route,
            )
            yield '/' + concrete, pattern.name


@override_settings(HOMELAB_OWNER_USERNAME='owner', ALLOWED_HOSTS=['testserver'])
class OwnerAuthenticationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('owner', password='synthetic-owner-password')
        cls.other = users.create_user('other', password='synthetic-other-password')
        cls.staff = users.create_user('staff', password='synthetic-staff-password', is_staff=True)
        cls.superuser = users.create_superuser('root', password='synthetic-root-password')
        cls.inactive = users.create_user('disabled', is_active=False)
        cls.inactive_staff = users.create_user('disabled-staff', is_active=False, is_staff=True)

    def assert_denied(self, client, path, status=None):
        for method in ('get', 'post'):
            response = getattr(client, method)(path)
            with self.subTest(path=path, method=method):
                if status:
                    self.assertEqual(response.status_code, status)
                else:
                    self.assertIn(response.status_code, (302, 401))
                self.assertIn('no-store', response['Cache-Control'])
                self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
                if response.status_code == 302:
                    self.assertTrue(response['Location'].startswith('/auth/login/?next='))
                elif response.headers.get('Content-Type', '').startswith('application/json'):
                    self.assertEqual(set(response.json()), {'error'})
                    self.assertEqual(set(response.json()['error']), {'code', 'message', 'fields'})

    def test_every_existing_route_is_private_except_exact_login_and_health(self):
        routes = list(route_inventory())
        self.assertGreater(len(routes), 60)
        for path, name in routes:
            if name in ('owner_login', 'api_v1:health', 'health') or path in (
                '/api/v1/auth/csrf/', '/api/v1/auth/login/',
            ):
                continue
            self.assert_denied(Client(enforce_csrf_checks=True), path)
        for path in ('/admin/', '/admin/logout/', '/admin/auth/user/', '/admin/password_change/'):
            self.assert_denied(Client(enforce_csrf_checks=True), path)

    def test_other_users_cannot_read_or_mutate_any_private_route(self):
        for user in (self.other, self.staff, self.superuser):
            client = Client(enforce_csrf_checks=True)
            client.force_login(user)
            for path, name in route_inventory():
                if name not in ('owner_login', 'health') and path not in (
                    '/api/v1/auth/csrf/', '/api/v1/auth/login/',
                ):
                    self.assert_denied(client, path, 403)
            self.assert_denied(client, '/admin/', 403)

    def test_owner_can_read_existing_manual_pages(self):
        self.client.force_login(self.owner)
        for path in ('/', '/food/', '/food/catalogue/', '/food/new/', '/assistant/', '/video/', '/video/new/'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)
        # Owner alone does not imply staff or diagnostics superuser permissions.
        self.assertEqual(self.client.get('/admin/').status_code, 302)
        self.assertEqual(self.client.get('/diagnostics/').status_code, 403)
        get_user_model().objects.filter(pk=self.owner.pk).update(is_staff=True, is_superuser=True)
        self.assertEqual(self.client.get('/admin/').status_code, 200)

    def test_json_endpoints_fail_without_redirects(self):
        for path in ('/api/v1/future/', '/assistant/api/chat/',
                     f'/video/{UUID(int=1)}/guided/{UUID(int=2)}/status/'):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()['error']['code'], 'not_authenticated')
            self.assertEqual(response['WWW-Authenticate'], 'Session')
        for headers in ({'HTTP_ACCEPT': 'application/json'},
                        {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}):
            self.assertEqual(self.client.get('/food/', **headers).status_code, 401)
        self.assertEqual(self.client.post('/future/', '{}', content_type='application/json').status_code, 401)

    def test_future_unknown_and_prefix_lookalike_paths_are_not_public(self):
        for path in ('/future/', '/api/v1/health/extra/', '/auth/login/extra/',
                     '/admin/login/extra/', '/static/private/', '/media/private/',
                     '/api/v10/health/', '/assistant/apiary/', '/auth//login/'):
            self.assert_denied(self.client, path)

    @override_settings(DEBUG=False)
    def test_network_headers_and_debug_do_not_grant_access(self):
        response = self.client.get('/', HTTP_X_FORWARDED_FOR='127.0.0.1',
                                   HTTP_X_FORWARDED_USER='owner', REMOTE_ADDR='100.64.0.1')
        self.assertEqual(response.status_code, 302)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get('/').status_code, 200)

    def test_inactive_users_never_read_or_mutate_private_routes(self):
        for user in (self.inactive, self.inactive_staff):
            client = Client(enforce_csrf_checks=True)
            client.force_login(user)
            for path in ('/', '/food/new/', '/assistant/api/food-action/confirm/', '/admin/'):
                self.assert_denied(client, path)

    def test_missing_unknown_renamed_and_disabled_owner_fail_closed(self):
        self.client.force_login(self.owner)
        for username in ('', 'not-present'):
            with override_settings(HOMELAB_OWNER_USERNAME=username):
                self.assertEqual(self.client.get('/').status_code, 403)
                self.assertEqual(self.client.get('/api/v1/future/').status_code, 403)
                self.assertEqual(self.client.get('/api/v1/health/').status_code, 200)
        get_user_model().objects.filter(pk=self.owner.pk).update(username='renamed')
        self.assertEqual(self.client.get('/').status_code, 403)
        get_user_model().objects.filter(pk=self.owner.pk).update(username='owner', is_active=False)
        self.assertIn(self.client.get('/').status_code, (302, 403))
        self.assertEqual(self.client.get('/assistant/api/settings/').status_code, 401)
        with override_settings(HOMELAB_OWNER_USERNAME='disabled'):
            self.assertFalse(is_owner(self.inactive))

    def test_public_login_and_health_and_nonowner_login_rejection(self):
        for path in ('/auth/login/', '/admin/login/'):
            self.assertEqual(self.client.get(path).status_code, 200)
            for user in (self.other, self.staff, self.superuser):
                response = self.client.post(path, {'username': user.username,
                                                   'password': f'synthetic-{user.username}-password'})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(self.client.get('/api/v1/health/').json(),
                         {'data': {'status': 'ok', 'api_version': 'v1'}})
        self.assertEqual(self.client.post('/api/v1/health/').status_code, 405)
        with override_settings(HOMELAB_OWNER_USERNAME=''):
            self.assertEqual(self.client.post('/auth/login/', {
                'username': 'owner', 'password': 'synthetic-owner-password',
            }).status_code, 200)
            self.assertNotIn('_auth_user_id', self.client.session)

    def test_login_csrf_rotation_and_safe_next(self):
        for target, expected in (
            ('/food/', '/food/'), ('https://evil.invalid/', '/'),
            ('//evil.invalid/', '/'), ('\\\\evil.invalid/', '/'),
            ('http://testserver/food/', 'http://testserver/food/'),
        ):
            client = Client(enforce_csrf_checks=True)
            session = client.session
            session['assistant_chat_messages'] = [{'role': 'user', 'content': 'synthetic'}]
            session.save()
            old_key = session.session_key
            login = client.get('/auth/login/')
            self.assertEqual(login.status_code, 200)
            token = client.cookies['csrftoken'].value
            credentials = {'username': 'owner', 'password': 'synthetic-owner-password', 'next': target}
            self.assertEqual(client.post('/auth/login/', credentials).status_code, 403)
            response = client.post('/auth/login/', credentials, HTTP_X_CSRFTOKEN=token)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response['Location'], expected)
            self.assertNotEqual(client.session.session_key, old_key)
            self.assertFalse(Session.objects.filter(session_key=old_key).exists())
            self.assertNotEqual(client.cookies['csrftoken'].value, token)
            self.assertEqual(client.session['assistant_chat_messages'][0]['content'], 'synthetic')
            self.assertEqual(client.get('/').status_code, 200)

    def test_logout_is_post_csrf_protected_and_flushes_session(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        client.get('/auth/login/')
        key = client.session.session_key
        self.assertEqual(client.get('/auth/logout/').status_code, 405)
        self.assertEqual(client.post('/auth/logout/').status_code, 403)
        self.assertEqual(client.get('/').status_code, 200)
        response = client.post('/auth/logout/', {'next': 'https://evil.invalid'},
                               HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)
        self.assertEqual(response['Location'], '/auth/login/')
        self.assertFalse(Session.objects.filter(session_key=key).exists())
        self.assertNotIn('_auth_user_id', client.session)
        self.assert_denied(client, '/food/')

    def test_nonstaff_owner_can_sign_out_using_navigation_form(self):
        self.assertFalse(self.owner.is_staff)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        response = client.get('/')
        self.assertContains(response, '<form method="post" action="/auth/logout/">', count=1)
        self.assertContains(response, '<button type="submit" class="button secondary">Sign out</button>')
        form = re.search(
            r'<form method="post" action="/auth/logout/">(.*?)</form>',
            response.content.decode(), re.S,
        )
        token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', form[1])
        self.assertIsNotNone(token)
        self.assertIn('csrftoken', client.cookies)
        response = client.post('/auth/logout/', {'csrfmiddlewaretoken': token[1]})
        self.assertRedirects(response, '/auth/login/')
        self.assertNotIn('_auth_user_id', client.session)
        self.assert_denied(client, '/')

    def test_anonymous_and_nonowners_do_not_receive_navigation_logout_form(self):
        users = (None, self.other, self.staff, self.superuser, self.inactive)
        for user in users:
            with self.subTest(user=user):
                client = Client(enforce_csrf_checks=True)
                if user is not None:
                    client.force_login(user)
                for path in ('/', '/auth/login/'):
                    response = client.get(path, follow=True)
                    self.assertNotContains(response, 'action="/auth/logout/"',
                                           status_code=response.status_code)
                    self.assertNotContains(response, '>Sign out</button>',
                                           status_code=response.status_code)

    def test_owner_mutations_require_csrf_including_legacy_json(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        client.get('/food/new/')
        for path in ('/food/new/', '/assistant/api/settings/',
                     f'/video/{UUID(int=1)}/guided/{UUID(int=2)}/decision/'):
            response = client.post(path)
            self.assertEqual(response.status_code, 403)
        response = client.post('/assistant/api/settings/')
        self.assertEqual(response.json()['error']['code'], 'permission_denied')
        accepted = client.post('/food/new/', {'name': 'Synthetic owner food', 'item_type': 'ingredient',
                                             'nutrition_basis_unit': 'g'},
                               HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)
        self.assertEqual(accepted.status_code, 302)
        self.assertTrue(FoodItem.objects.filter(name='Synthetic owner food').exists())
        for path in ('/assistant/api/settings/',
                     f'/video/{UUID(int=1)}/guided/{UUID(int=2)}/decision/'):
            response = client.post(path, '{}', content_type='application/json',
                                   HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)
            self.assertIn(response.status_code, (200, 404))

    def test_admin_login_uses_owner_form_and_admin_logout_requires_csrf(self):
        get_user_model().objects.filter(pk=self.owner.pk).update(is_staff=True, is_superuser=True)
        client = Client(enforce_csrf_checks=True)
        client.get('/admin/login/')
        response = client.post('/admin/login/', {
            'username': 'owner', 'password': 'synthetic-owner-password', 'next': '/admin/',
        }, HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)
        self.assertEqual(response['Location'], '/admin/')
        self.assertEqual(client.get('/admin/').status_code, 200)
        self.assertEqual(client.get('/admin/logout/').status_code, 405)
        self.assertEqual(client.post('/admin/logout/').status_code, 403)
        self.assertEqual(client.post('/admin/logout/', HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value).status_code, 200)
        self.assertNotIn('_auth_user_id', client.session)


def future_view(request):
    return JsonResponse({'token': get_token(request)})


urlpatterns = [path('future/', future_view)]


@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME='future-owner')
class FutureRouteAuthenticationTests(TestCase):
    def test_new_route_is_automatically_protected(self):
        self.assertEqual(self.client.get('/future/').status_code, 302)
        owner = get_user_model().objects.create_user('future-owner')
        self.client.force_login(owner)
        self.assertEqual(self.client.get('/future/').status_code, 200)
