"""Synthetic-only command settings; never point commands at the live database."""
from config.settings import *  # noqa: F403

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
ROOT_URLCONF = "apps.assistant.test_persistent_urls"
