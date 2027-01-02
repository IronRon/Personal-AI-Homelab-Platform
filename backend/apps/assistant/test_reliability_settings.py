"""Synthetic test database without applying Assistant migrations."""
from .test_persistent_settings import *  # noqa: F403

MIGRATION_MODULES = {"assistant": None}
