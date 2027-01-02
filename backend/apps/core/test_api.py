from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.middleware.csrf import get_token
from django.test import Client, TestCase, override_settings
from django.urls import include, path, reverse
from rest_framework.decorators import api_view
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from apps.core.api import views as core_api_views


@api_view(['GET', 'POST'])
def protected_view(request):
    return Response({'csrf_token': get_token(request._request)})


@api_view(['POST'])
def validation_view(request):
    raise ValidationError({'name': ['This field is required.']})


core_api_urlpatterns = [
    path('health/', core_api_views.health, name='health'),
    path('readiness/', core_api_views.readiness, name='readiness'),
    path('version/', core_api_views.version, name='version'),
]

urlpatterns = [
    path('api/v1/', include((core_api_urlpatterns, 'api_v1'), namespace='api_v1')),
    path('api/v1/protected/', protected_view),
    path('api/v1/validation/', validation_view),
]


@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME='api-test')
class APIFoundationTests(TestCase):
    def test_health_is_anonymous_and_returns_only_liveness(self):
        response = self.client.get(reverse('api_v1:health'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'data': {'status': 'ok', 'api_version': 'v1'}})
        self.assertIn('no-store', response['Cache-Control'])

    def test_health_rejects_mutation_with_a_consistent_error(self):
        response = self.client.post(reverse('api_v1:health'))
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.json(), {
            'error': {
                'code': 'method_not_allowed',
                'message': 'This method is not allowed.',
                'fields': {},
            },
        })
        self.assertIn('GET', response['Allow'])

    def test_readiness_is_owner_only_and_reports_database_state(self):
        anonymous = self.client.get(reverse('api_v1:readiness'))
        self.assertEqual(anonymous.status_code, 401)
        self.assertEqual(anonymous.json()['error']['code'], 'not_authenticated')

        other = get_user_model().objects.create_user(username='other-api-user', password='test-password')
        self.client.force_login(other)
        forbidden = self.client.get(reverse('api_v1:readiness'))
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(forbidden.json()['error']['code'], 'permission_denied')

        owner = get_user_model().objects.create_user(username='api-test', password='test-password')
        self.client.force_login(owner)
        with patch('apps.core.api.views.database_status', return_value={'state': 'available'}):
            response = self.client.get(reverse('api_v1:readiness'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            'data': {
                'status': 'ready',
                'dependencies': {'database': {'state': 'available'}},
            },
        })
        self.assertIn('no-store', response['Cache-Control'])

    def test_readiness_failure_is_sanitized_and_distinct_from_liveness(self):
        owner = get_user_model().objects.create_user(username='api-test', password='test-password')
        self.client.force_login(owner)
        with patch(
            'apps.core.api.views.database_status',
            return_value={'state': 'unavailable'},
        ):
            response = self.client.get(reverse('api_v1:readiness'))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {
            'data': {
                'status': 'not_ready',
                'dependencies': {'database': {'state': 'unavailable'}},
            },
        })
        self.assertEqual(self.client.get(reverse('api_v1:health')).status_code, 200)

    def test_version_is_owner_only_and_reports_api_contract_version(self):
        anonymous = self.client.get(reverse('api_v1:version'))
        self.assertEqual(anonymous.status_code, 401)

        owner = get_user_model().objects.create_user(username='api-test', password='test-password')
        self.client.force_login(owner)
        response = self.client.get(reverse('api_v1:version'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'data': {'api_version': 'v1'}})

    def test_default_permission_requires_authentication(self):
        response = self.client.get('/api/v1/protected/')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error']['code'], 'not_authenticated')

    def test_validation_errors_include_field_details(self):
        user = get_user_model().objects.create_user(username='api-test', password='test-password')
        self.client.force_login(user)
        response = self.client.post('/api/v1/validation/')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {
            'error': {
                'code': 'validation_error',
                'message': 'The request was invalid.',
                'fields': {'name': ['This field is required.']},
            },
        })

    def test_session_authentication_enforces_csrf(self):
        user = get_user_model().objects.create_user(username='api-test', password='test-password')
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)

        rejected = client.post('/api/v1/protected/')
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(rejected.json()['error']['code'], 'permission_denied')

        token = client.get('/api/v1/protected/').json()['csrf_token']
        accepted = client.post('/api/v1/protected/', HTTP_X_CSRFTOKEN=token)
        self.assertEqual(accepted.status_code, 200)
