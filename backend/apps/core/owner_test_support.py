"""Authenticated synthetic clients for pre-authentication workflow regressions.

This fixture never disables middleware or CSRF. Access-policy tests must use
ordinary Django clients instead. Initialization logs in once, so expiry, logout
and concurrent session changes remain observable rather than auto-repaired.
"""
from django.contrib.auth import get_user_model
from django.conf import settings
from django.test import Client as DjangoClient, TestCase as DjangoTestCase
from django.test import TransactionTestCase as DjangoTransactionTestCase, override_settings

USERNAME = 'synthetic-workflow-owner'


class OwnerClient(DjangoClient):
    def __init__(self, *args, authenticate=True, **kwargs):
        super().__init__(*args, **kwargs)
        if authenticate:
            owner, _ = get_user_model().objects.get_or_create(username=USERNAME)
            self.force_login(owner)

    def request(self, **request):
        if settings.HOMELAB_OWNER_USERNAME == USERNAME:
            return super().request(**request)
        with override_settings(HOMELAB_OWNER_USERNAME=USERNAME):
            return super().request(**request)


@override_settings(HOMELAB_OWNER_USERNAME=USERNAME)
class OwnerTestCase(DjangoTestCase):
    client_class = OwnerClient


@override_settings(HOMELAB_OWNER_USERNAME=USERNAME)
class OwnerTransactionTestCase(DjangoTransactionTestCase):
    client_class = OwnerClient
