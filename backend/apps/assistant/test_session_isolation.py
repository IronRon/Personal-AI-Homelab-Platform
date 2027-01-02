import json
import threading
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.food.models import FoodItem
from apps.assistant.services.ollama import OllamaTimeoutError
from apps.assistant.services.food_write_tools import validate_food_write_tool
from apps.core.session_backend import SessionStore
from apps.core.owner_test_support import OwnerClient as Client, OwnerTransactionTestCase


class AssistantIsolationTests(OwnerTransactionTestCase):
    def setUp(self):
        self.client = Client()
        session = self.client.session
        session["assistant_permissions"] = {
            "read_enabled": True, "write_enabled": True,
            "read_tools": [], "write_tools": ["create_food_item"],
        }
        session["assistant_pending_food_action"] = {
            "proposal_id": "proposal-a", "name": "create_food_item",
            "arguments": {"name": "Synthetic item", "item_type": "ingredient", "nutrition_basis_unit": "g"},
            "preview": validate_food_write_tool("create_food_item", {
                "name": "Synthetic item", "item_type": "ingredient", "nutrition_basis_unit": "g",
            }),
        }
        session.save()

    def post_id(self, proposal_id):
        return self.client.post(
            reverse("assistant_confirm_food_action"),
            data=json.dumps({"proposal_id": proposal_id}),
            content_type="application/json",
        )

    def test_confirm_consumes_exact_proposal_once(self):
        self.assertEqual(self.post_id("other-proposal").status_code, 409)
        self.assertEqual(self.client.post(reverse("assistant_confirm_food_action")).status_code, 409)
        self.assertFalse(FoodItem.objects.filter(name="Synthetic item").exists())
        response = self.post_id("proposal-a")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.post_id("proposal-a").status_code, 409)
        self.assertEqual(FoodItem.objects.filter(name="Synthetic item").count(), 1)

    def test_validation_failure_rolls_back_consumption(self):
        session = self.client.session
        pending = session["assistant_pending_food_action"]
        pending["arguments"]["name"] = ""
        session["assistant_pending_food_action"] = pending
        session.save()
        self.assertEqual(self.post_id("proposal-a").status_code, 400)
        self.assertEqual(self.client.session["assistant_pending_food_action"]["proposal_id"], "proposal-a")

    def test_conflict_after_food_write_rolls_back_both_changes(self):
        from apps.core.session_backend import SessionConflict, SessionStore

        original = SessionStore.guarded_save
        calls = 0

        def guarded(store):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise SessionConflict
            return original(store)

        with patch.object(SessionStore, "guarded_save", guarded):
            self.assertEqual(self.post_id("proposal-a").status_code, 409)
        self.assertFalse(FoodItem.objects.filter(name="Synthetic item").exists())
        self.assertEqual(self.client.session["assistant_pending_food_action"]["proposal_id"], "proposal-a")

    def test_read_permission_change_preserves_pending_proposal(self):
        response = self.client.post(
            reverse("assistant_settings_api"),
            data=json.dumps({"read_enabled": False}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session["assistant_pending_food_action"]["proposal_id"], "proposal-a")
        self.assertContains(self.client.get(reverse("assistant_chat")), "Synthetic item")
        self.assertEqual(self.post_id("proposal-a").status_code, 200)

    def test_disabling_writes_keeps_proposal_visible_but_cannot_confirm(self):
        response = self.client.post(
            reverse("assistant_settings_api"),
            data=json.dumps({"write_enabled": False}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session["assistant_pending_food_action"]["proposal_id"], "proposal-a")
        self.assertContains(self.client.get(reverse("assistant_chat")), "Synthetic item")
        self.assertEqual(self.post_id("proposal-a").status_code, 403)
        self.assertFalse(FoodItem.objects.filter(name="Synthetic item").exists())
        response = self.client.post(
            reverse("assistant_settings_api"),
            data=json.dumps({"write_enabled": True}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.post_id("proposal-a").status_code, 200)

    def test_cancel_cannot_remove_a_different_proposal(self):
        response = self.client.post(
            reverse("assistant_cancel_food_action"),
            data=json.dumps({"proposal_id": "old-proposal"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.client.session["assistant_pending_food_action"]["proposal_id"], "proposal-a")

    def test_confirmation_still_requires_csrf(self):
        client = Client(enforce_csrf_checks=True, authenticate=False)
        client.cookies[settings.SESSION_COOKIE_NAME] = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        response = client.post(
            reverse("assistant_confirm_food_action"),
            data=json.dumps({"proposal_id": "proposal-a"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(FoodItem.objects.filter(name="Synthetic item").exists())

    def test_two_simultaneous_confirmations_execute_once(self):
        from apps.core.session_backend import SessionStore

        barrier = threading.Barrier(2)
        original = SessionStore.guarded_save
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        responses = []

        def guarded(store):
            if "assistant_pending_food_action" not in store._session:
                barrier.wait(timeout=10)
            return original(store)

        def confirm():
            client = Client(authenticate=False)
            client.cookies[settings.SESSION_COOKIE_NAME] = cookie
            responses.append(client.post(
                reverse("assistant_confirm_food_action"),
                data=json.dumps({"proposal_id": "proposal-a"}),
                content_type="application/json",
            ).status_code)

        # Synchronize only the first guarded write, not the transcript update.
        local = threading.local()
        def first_guard(store):
            if not getattr(local, "seen", False):
                local.seen = True
                return guarded(store)
            return original(store)

        with patch.object(SessionStore, "guarded_save", first_guard):
            threads = [threading.Thread(target=confirm) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertCountEqual(responses, [200, 409])
        self.assertEqual(FoodItem.objects.filter(name="Synthetic item").count(), 1)

    def test_legacy_proposal_is_assigned_identity_on_page_load(self):
        session = self.client.session
        pending = session["assistant_pending_food_action"]
        del pending["proposal_id"]
        session["assistant_pending_food_action"] = pending
        session.save()
        self.assertEqual(self.client.get(reverse("assistant_chat")).status_code, 200)
        self.assertTrue(self.client.session["assistant_pending_food_action"]["proposal_id"])

    def test_reset_during_inference_rejects_stale_result(self):
        session = self.client.session
        session.pop("assistant_pending_food_action")
        session.save()
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        entered = threading.Event()
        release = threading.Event()
        responses = []

        def fake_turn(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError("inference was not released")
            return {"content": "stale", "thinking": "", "tools_used": []}

        def run_chat():
            client = Client(authenticate=False)
            client.cookies[settings.SESSION_COOKIE_NAME] = cookie
            responses.append(client.post(
                reverse("assistant_chat_api"),
                data=json.dumps({"message": "Synthetic message"}),
                content_type="application/json",
            ))

        with patch("apps.assistant.views.run_assistant_turn", side_effect=fake_turn):
            thread = threading.Thread(target=run_chat)
            thread.start()
            self.assertTrue(entered.wait(10))
            self.assertEqual(self.client.post(reverse("assistant_new_conversation")).status_code, 200)
            release.set()
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(responses[0].status_code, 409)
        self.assertNotIn("assistant_chat_messages", self.client.session)

    def test_permission_change_during_inference_rejects_stale_result(self):
        session = self.client.session
        session.pop("assistant_pending_food_action")
        session.save()
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        entered = threading.Event()
        release = threading.Event()
        responses = []

        def fake_turn(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError("inference was not released")
            return {"content": "stale", "thinking": "", "tools_used": [], "pending_action": {
                "name": "create_food_item", "arguments": {}, "preview": {},
            }}

        def run_chat():
            client = Client(authenticate=False)
            client.cookies[settings.SESSION_COOKIE_NAME] = cookie
            responses.append(client.post(
                reverse("assistant_chat_api"),
                data=json.dumps({"message": "Synthetic message"}),
                content_type="application/json",
            ))

        with patch("apps.assistant.views.run_assistant_turn", side_effect=fake_turn):
            thread = threading.Thread(target=run_chat)
            thread.start()
            self.assertTrue(entered.wait(10))
            settings_response = self.client.post(
                reverse("assistant_settings_api"),
                data=json.dumps({"write_enabled": False}),
                content_type="application/json",
            )
            self.assertEqual(settings_response.status_code, 200)
            release.set()
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(responses[0].status_code, 409)
        self.assertNotIn("assistant_pending_food_action", self.client.session)
        self.assertFalse(self.client.session["assistant_permissions"]["write_enabled"])

    def _without_pending(self):
        session = self.client.session
        session.pop("assistant_pending_food_action")
        session["other_module"] = "before"
        session.save()
        return session.session_key

    def _chat(self):
        return self.client.post(
            reverse("assistant_chat_api"),
            data=json.dumps({"message": "Synthetic message"}),
            content_type="application/json",
        )

    def test_timeout_after_unrelated_update_releases_only_own_turn(self):
        key = self._without_pending()

        def timeout(*args, **kwargs):
            other = SessionStore(key)
            other["other_module"] = "concurrent"
            other.save()
            raise OllamaTimeoutError()

        with patch("apps.assistant.views.run_assistant_turn", side_effect=timeout):
            self.assertEqual(self._chat().status_code, 504)
        latest = SessionStore(key)
        self.assertEqual(latest["other_module"], "concurrent")
        self.assertNotIn("assistant_active_turn", latest)
        with patch("apps.assistant.views.run_assistant_turn", return_value={
            "content": "ok", "thinking": "", "tools_used": [],
        }):
            self.assertEqual(self._chat().status_code, 200)

    def test_late_success_after_unrelated_update_discards_result_and_releases_turn(self):
        key = self._without_pending()

        def finish(*args, **kwargs):
            other = SessionStore(key)
            other["other_module"] = "concurrent"
            other.save()
            return {"content": "stale", "thinking": "", "tools_used": [], "pending_action": {
                "name": "create_food_item", "arguments": {}, "preview": {},
            }}

        with patch("apps.assistant.views.run_assistant_turn", side_effect=finish):
            self.assertEqual(self._chat().status_code, 409)
        latest = SessionStore(key)
        self.assertEqual(latest["other_module"], "concurrent")
        self.assertNotIn("assistant_active_turn", latest)
        self.assertNotIn("assistant_chat_messages", latest)
        self.assertNotIn("assistant_pending_food_action", latest)

    def test_timeout_does_not_clear_newer_turn(self):
        key = self._without_pending()

        def timeout(*args, **kwargs):
            other = SessionStore(key)
            other["assistant_active_turn"] = {"id": "newer", "expires": 9999999999}
            other.guarded_save()
            raise OllamaTimeoutError()

        with patch("apps.assistant.views.run_assistant_turn", side_effect=timeout):
            self.assertEqual(self._chat().status_code, 504)
        self.assertEqual(SessionStore(key)["assistant_active_turn"]["id"], "newer")

    def test_timeout_does_not_resurrect_expired_session(self):
        key = self._without_pending()
        model = SessionStore(key).model

        def timeout(*args, **kwargs):
            model.objects.filter(session_key=key).update(
                expire_date=timezone.now() - timedelta(seconds=1)
            )
            raise OllamaTimeoutError()

        with patch("apps.assistant.views.run_assistant_turn", side_effect=timeout):
            response = self._chat()
        self.assertEqual(response.status_code, 504)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertEqual(model.objects.filter(session_key=key).count(), 1)
        self.assertLess(model.objects.get(session_key=key).expire_date, timezone.now())

    def test_release_retries_only_cleanup_after_a_fresh_conflict(self):
        key = self._without_pending()
        original = SessionStore.guarded_save
        interrupted = False

        def guarded(store):
            nonlocal interrupted
            if not interrupted and "assistant_active_turn" not in store._session:
                interrupted = True
                other = SessionStore(key)
                other["other_module"] = "concurrent"
                other.save()
            return original(store)

        with (
            patch.object(SessionStore, "guarded_save", guarded),
            patch("apps.assistant.views.run_assistant_turn", side_effect=OllamaTimeoutError()),
        ):
            self.assertEqual(self._chat().status_code, 504)
        self.assertTrue(interrupted)
        latest = SessionStore(key)
        self.assertEqual(latest["other_module"], "concurrent")
        self.assertNotIn("assistant_active_turn", latest)

    def test_cleanup_exhaustion_reports_recovery_without_overwriting_other_state(self):
        from apps.core.session_backend import SessionConflict
        key = self._without_pending()
        original = SessionStore.guarded_save
        attempts = 0

        def guarded(store):
            nonlocal attempts
            if "assistant_active_turn" not in store._session:
                attempts += 1
                raise SessionConflict
            return original(store)

        with (
            patch.object(SessionStore, "guarded_save", guarded),
            patch("apps.assistant.views.run_assistant_turn", side_effect=OllamaTimeoutError()),
        ):
            response = self._chat()
        self.assertEqual(response.status_code, 504)
        self.assertIn("could not be released", response.json()["error"])
        self.assertEqual(attempts, 3)
        latest = SessionStore(key)
        self.assertEqual(latest["other_module"], "before")
        self.assertIn("assistant_active_turn", latest)

    def test_timeout_after_rotation_does_not_recreate_old_session(self):
        key = self._without_pending()
        model = SessionStore(key).model

        def timeout(*args, **kwargs):
            other = SessionStore(key)
            other.cycle_key()
            raise OllamaTimeoutError()

        with patch("apps.assistant.views.run_assistant_turn", side_effect=timeout):
            response = self._chat()
        self.assertEqual(response.status_code, 504)
        self.assertFalse(model.objects.filter(session_key=key).exists())
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)

    def test_late_success_reports_cleanup_exhaustion(self):
        from apps.core.session_backend import SessionConflict
        key = self._without_pending()
        original = SessionStore.guarded_save
        attempts = 0

        def finish(*args, **kwargs):
            other = SessionStore(key)
            other["other_module"] = "concurrent"
            other.save()
            return {"content": "stale", "thinking": "", "tools_used": []}

        def guarded(store):
            nonlocal attempts
            if "assistant_active_turn" not in store._session:
                attempts += 1
                if attempts > 1:
                    raise SessionConflict
            return original(store)

        with (
            patch.object(SessionStore, "guarded_save", guarded),
            patch("apps.assistant.views.run_assistant_turn", side_effect=finish),
        ):
            response = self._chat()
        self.assertEqual(response.status_code, 409)
        self.assertIn("could not be released", response.json()["error"])
        self.assertEqual(attempts, 4)
        latest = SessionStore(key)
        self.assertEqual(latest["other_module"], "concurrent")
        self.assertIn("assistant_active_turn", latest)
        self.assertNotIn("assistant_chat_messages", latest)
