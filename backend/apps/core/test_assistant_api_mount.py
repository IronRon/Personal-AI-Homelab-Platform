"""Integration checks for the real Core and legacy Assistant URL mounts."""
import json
from unittest.mock import patch
from uuid import UUID

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import resolve, reverse

from apps.assistant.models import Conversation, ConversationMessage


@override_settings(
    ROOT_URLCONF='config.urls',
    HOMELAB_OWNER_USERNAME='mount-owner',
    ALLOWED_HOSTS=['testserver'],
)
class AssistantAPIMountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user(username='mount-owner')
        cls.other = users.create_user(username='mount-other')

    def setUp(self):
        self.owner_client = Client(enforce_csrf_checks=True)
        self.owner_client.force_login(self.owner)
        provider = patch(
            'apps.assistant.services.agent.OllamaService',
            side_effect=AssertionError('Provider must not be called'),
        )
        self.provider = provider.start()
        self.addCleanup(provider.stop)

    def url(self, name, **kwargs):
        return reverse('api_v1:assistant_api_v1:' + name, kwargs=kwargs)

    def post_json(self, client, url, data, **headers):
        return client.post(url, json.dumps(data), content_type='application/json', **headers)

    def test_routing_namespaces_and_existing_health(self):
        cid = UUID(int=1)
        pid = UUID(int=2)
        routes = (
            ('conversations', {}, 'conversations/'),
            ('adopt', {}, 'conversations/adopt/'),
            ('retrieve', {'conversation_id': cid}, f'conversations/{cid}/'),
            ('history', {'conversation_id': cid}, f'conversations/{cid}/history/'),
            ('send', {'conversation_id': cid}, f'conversations/{cid}/send/'),
            ('interrupt', {'conversation_id': cid}, f'conversations/{cid}/interrupt/'),
            ('proposal', {'proposal_id': pid}, f'proposals/{pid}/'),
            ('confirm', {'proposal_id': pid}, f'proposals/{pid}/confirm/'),
            ('reject', {'proposal_id': pid}, f'proposals/{pid}/reject/'),
            ('profiles', {}, 'profiles/'),
            ('tools', {}, 'tools/'),
        )
        for name, kwargs, suffix in routes:
            with self.subTest(name=name):
                versioned = self.url(name, **kwargs)
                legacy = reverse('assistant_persistent:' + name, kwargs=kwargs)
                self.assertEqual(versioned, '/api/v1/assistant/' + suffix)
                self.assertEqual(legacy, '/assistant/api/persistent/' + suffix)
                self.assertEqual(resolve(versioned).view_name, 'api_v1:assistant_api_v1:' + name)
                self.assertEqual(resolve(legacy).view_name, 'assistant_persistent:' + name)
                self.assertIs(resolve(versioned).func, resolve(legacy).func)
        self.assertEqual(reverse('api_v1:health'), '/api/v1/health/')
        self.assertEqual(Client().get('/api/v1/health/').json(), {
            'data': {'status': 'ok', 'api_version': 'v1'},
        })
        self.assertEqual(Client().get('/api/v1/health/extra/').status_code, 401)
        self.assertEqual(Client().get('/api/v1/assistant/health/').status_code, 401)

    def test_create_list_retrieve_history_and_legacy_access(self):
        client = self.owner_client
        self.assertEqual(client.get('/auth/login/').status_code, 200)
        token = client.cookies['csrftoken'].value
        response = self.post_json(
            client, self.url('conversations'), {'title': 'Synthetic archive'},
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 201)
        cid = response.json()['data']['id']
        self.assertEqual(response.json()['data']['title'], 'Synthetic archive')
        self.assertEqual(client.get(self.url('conversations')).json()['data'][0]['id'], cid)
        detail = client.get(self.url('retrieve', conversation_id=cid))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()['data']['id'], cid)
        history = client.get(self.url('history', conversation_id=cid))
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json()['data'], [])
        legacy = client.get(reverse('assistant_persistent:retrieve', kwargs={'conversation_id': cid}))
        self.assertEqual(legacy.status_code, 200)
        for field in ('id', 'title', 'version', 'turn_state', 'proposals'):
            self.assertEqual(legacy.json()['data'][field], detail.json()['data'][field])
        self.assertEqual(client.get(self.url('profiles')).status_code, 200)
        self.assertEqual(client.get(self.url('tools')).status_code, 200)
        self.provider.assert_not_called()

    def test_pagination_and_owner_scoped_conversations(self):
        Conversation.objects.bulk_create([
            Conversation(owner=self.owner, title=f'Archive {number}') for number in range(52)
        ])
        foreign = Conversation.objects.create(owner=self.other, title='Foreign')
        first = self.owner_client.get(self.url('conversations')).json()
        self.assertEqual(len(first['data']), 50)
        self.assertIsNotNone(first['next'])
        second = self.owner_client.get(self.url('conversations'), {'before': first['next']}).json()
        ids = [row['id'] for row in first['data'] + second['data']]
        self.assertEqual(len(ids), 52)
        self.assertEqual(len(set(ids)), 52)
        self.assertNotIn(str(foreign.pk), ids)
        self.assertIsNone(second['next'])
        self.assertEqual(self.owner_client.get(self.url('conversations'), {
            'before': str(foreign.pk),
        }).status_code, 400)
        for name in ('retrieve', 'history'):
            self.assertEqual(self.owner_client.get(
                self.url(name, conversation_id=foreign.pk),
            ).status_code, 404)

        conversation = Conversation.objects.filter(owner=self.owner).first()
        ConversationMessage.objects.bulk_create([
            ConversationMessage(conversation=conversation, sequence=n, role='user', content=f'Message {n}')
            for n in range(1, 206)
        ])
        url = self.url('history', conversation_id=conversation.pk)
        page1 = self.owner_client.get(url).json()
        page2 = self.owner_client.get(url, {'after': page1['next']}).json()
        self.assertEqual([m['sequence'] for m in page1['data']], list(range(1, 201)))
        self.assertEqual(page1['next'], 200)
        self.assertEqual([m['sequence'] for m in page2['data']], list(range(201, 206)))
        self.assertIsNone(page2['next'])
        self.provider.assert_not_called()

    def test_anonymous_and_nonowner_cannot_access_either_mount(self):
        conversation = Conversation.objects.create(owner=self.owner)
        cid = conversation.pk
        pid = UUID(int=2)
        routes = (
            ('conversations', {}), ('retrieve', {'conversation_id': cid}),
            ('history', {'conversation_id': cid}), ('proposal', {'proposal_id': pid}),
            ('profiles', {}), ('tools', {}),
        )
        mutations = (
            ('conversations', {}), ('adopt', {}), ('send', {'conversation_id': cid}),
            ('interrupt', {'conversation_id': cid}), ('confirm', {'proposal_id': pid}),
            ('reject', {'proposal_id': pid}),
        )
        for user, status in ((None, 401), (self.other, 403)):
            client = Client(enforce_csrf_checks=True)
            if user:
                client.force_login(user)
            for namespace in ('api_v1:assistant_api_v1:', 'assistant_persistent:'):
                for name, kwargs in routes:
                    with self.subTest(user=user, namespace=namespace, name=name):
                        response = client.get(reverse(namespace + name, kwargs=kwargs))
                        self.assertEqual(response.status_code, status)
                        self.assertIn('error', response.json())
                for name, kwargs in mutations:
                    with self.subTest(user=user, namespace=namespace, mutation=name):
                        response = self.post_json(client, reverse(namespace + name, kwargs=kwargs), {})
                        self.assertEqual(response.status_code, status)
        self.assertEqual(Conversation.objects.count(), 1)
        self.provider.assert_not_called()

    def test_owner_mutations_require_csrf_on_both_mounts(self):
        cid, pid = UUID(int=1), UUID(int=2)
        mutations = (
            ('conversations', {}), ('adopt', {}), ('send', {'conversation_id': cid}),
            ('interrupt', {'conversation_id': cid}), ('confirm', {'proposal_id': pid}),
            ('reject', {'proposal_id': pid}),
        )
        for namespace in ('api_v1:assistant_api_v1:', 'assistant_persistent:'):
            for name, kwargs in mutations:
                with self.subTest(namespace=namespace, name=name):
                    response = self.post_json(self.owner_client, reverse(namespace + name, kwargs=kwargs), {})
                    self.assertEqual(response.status_code, 403)
        self.assertFalse(Conversation.objects.exists())
        self.provider.assert_not_called()
