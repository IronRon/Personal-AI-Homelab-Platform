import json
import threading
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore as StockSessionStore
from django.http import HttpResponse, JsonResponse
from django.test import Client, RequestFactory, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from datetime import timedelta

from apps.food.models import FoodItem

from .session_backend import NOTICE_COOKIE, NOTICE_TEXT, SessionConflict, SessionMiddleware, SessionStore
from .owner_test_support import OwnerClient


class SharedSessionTests(TransactionTestCase):
    def test_stock_signed_session_and_key_rotation(self):
        old = StockSessionStore()
        old["assistant_chat_messages"] = [{"role": "user", "content": "kept"}]
        old.save()
        session = SessionStore(old.session_key)
        self.assertEqual(session["assistant_chat_messages"][0]["content"], "kept")
        key = session.session_key
        session.cycle_key()
        session.save()
        self.assertNotEqual(session.session_key, key)
        self.assertFalse(StockSessionStore().exists(key))
        self.assertEqual(StockSessionStore(session.session_key)["assistant_chat_messages"][0]["content"], "kept")
        session.flush()
        self.assertIsNone(session.session_key)

    def test_guard_rejects_stale_snapshot_and_aba(self):
        session = SessionStore()
        session["assistant_permissions"] = {"write_enabled": False}
        session.save()
        first = SessionStore(session.session_key)
        second = SessionStore(session.session_key)
        first["assistant_permissions"]
        second["assistant_permissions"] = {"write_enabled": True}
        second.guarded_save()
        second["assistant_permissions"] = {"write_enabled": False}
        second.guarded_save()
        first["assistant_chat_messages"] = ["stale"]
        with self.assertRaises(SessionConflict):
            first.guarded_save()

    def test_unrelated_response_preserves_new_assistant_state(self):
        initial = SessionStore()
        initial["assistant_chat_messages"] = ["old"]
        initial.save()
        unrelated = SessionStore(initial.session_key)
        unrelated["assistant_chat_messages"]
        unrelated["other_module"] = "saved"
        changed = SessionStore(initial.session_key)
        changed["assistant_chat_messages"] = ["new"]
        changed.guarded_save()
        unrelated.save()
        latest = SessionStore(initial.session_key)
        self.assertEqual(latest["other_module"], "saved")
        self.assertEqual(latest["assistant_chat_messages"], ["new"])

    def test_rotated_session_does_not_replace_cookie_on_late_response(self):
        initial = SessionStore()
        initial["assistant_chat_messages"] = ["retained"]
        initial.save()
        request = RequestFactory().get("/", HTTP_COOKIE=f"{settings.SESSION_COOKIE_NAME}={initial.session_key}")
        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(request)
        request.session["assistant_chat_messages"]
        request.session["other_module"] = "changed"
        login = SessionStore(initial.session_key)
        login.cycle_key()
        login.save()
        with self.assertLogs("apps.core.session_backend", level="WARNING") as logs:
            response = middleware.process_response(request, HttpResponse("domain action succeeded"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, NOTICE_TEXT)
        self.assertContains(response, 'role="alert"')
        self.assertNotIn(initial.session_key, " ".join(logs.output))
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertEqual(response["X-Session-Update-Discarded"], "expired-or-rotated")
        self.assertEqual(SessionStore(login.session_key)["assistant_chat_messages"], ["retained"])

    def test_expired_session_is_not_resurrected(self):
        session = SessionStore()
        session["other_module"] = "before"
        session.save()
        stale = SessionStore(session.session_key)
        self.assertEqual(stale["other_module"], "before")
        stale["other_module"] = "after"
        session.model.objects.filter(session_key=session.session_key).update(expire_date=timezone.now() - timedelta(seconds=1))
        request = RequestFactory().get("/", HTTP_COOKIE=f"{settings.SESSION_COOKIE_NAME}={session.session_key}")
        request.session = stale
        response = SessionMiddleware(lambda request: HttpResponse()).process_response(request, HttpResponse())
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertEqual(response["X-Session-Update-Discarded"], "expired-or-rotated")

    def test_separate_connections_reject_one_guarded_writer(self):
        session = SessionStore()
        session["assistant_permissions"] = {}
        session.save()
        barrier = threading.Barrier(2)
        results = []

        def writer(value):
            local = SessionStore(session.session_key)
            local["assistant_permissions"]
            barrier.wait(timeout=10)
            local["assistant_permissions"] = {"value": value}
            try:
                local.guarded_save()
                results.append("saved")
            except SessionConflict:
                results.append("conflict")

        threads = [threading.Thread(target=writer, args=(value,)) for value in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertCountEqual(results, ["saved", "conflict"])

    @override_settings(MESSAGE_STORAGE="django.contrib.messages.storage.session.SessionStorage")
    def test_food_write_response_merges_an_independent_session_change(self):
        client = OwnerClient()
        session = client.session
        session["assistant_chat_messages"] = ["old"]
        session.save()
        original = SessionMiddleware.process_request

        def interleave(middleware, request):
            original(middleware, request)
            request.session.get("assistant_chat_messages")
            other = SessionStore(request.session.session_key)
            other["assistant_chat_messages"] = ["new"]
            other.guarded_save()

        with patch.object(SessionMiddleware, "process_request", interleave):
            response = client.post(reverse("food_item_create"), {
                "name": "Synthetic food", "item_type": "ingredient",
                "nutrition_basis_unit": "g",
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(FoodItem.objects.filter(name="Synthetic food").count(), 1)
        self.assertEqual(client.session["assistant_chat_messages"], ["new"])
        self.assertIn("_messages", client.session)

    def test_login_rotates_key_and_retains_conversation(self):
        client = Client()
        session = client.session
        session["assistant_chat_messages"] = ["anonymous history"]
        session.save()
        original_key = session.session_key
        user = get_user_model().objects.create_user(username="synthetic-user", password="unused")
        client.force_login(user)
        self.assertNotEqual(client.session.session_key, original_key)
        self.assertEqual(client.session["assistant_chat_messages"], ["anonymous history"])
        client.logout()
        self.assertNotIn("assistant_chat_messages", client.session)

    @override_settings(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict")
    def test_cookie_flags_are_preserved(self):
        request = RequestFactory().get("/")
        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(request)
        request.session["other_module"] = "value"
        response = middleware.process_response(request, HttpResponse())
        cookie = response.cookies[settings.SESSION_COOKIE_NAME]
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")

    def test_unrelated_response_is_not_changed_to_conflict_when_rebase_exhausts(self):
        initial = SessionStore()
        initial["assistant_chat_messages"] = ["retained"]
        initial.save()
        request = RequestFactory().get("/", HTTP_COOKIE=f"{settings.SESSION_COOKIE_NAME}={initial.session_key}")
        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(request)
        request.session["other_module"] = "value"
        with patch.object(SessionStore, "_write", return_value=False), patch("apps.core.session_backend.time.sleep"):
            response = middleware.process_response(request, HttpResponse("already committed"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Session-Update-Discarded"], "concurrent-update")
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertContains(response, NOTICE_TEXT)
        self.assertEqual(SessionStore(initial.session_key)["assistant_chat_messages"], ["retained"])

    @override_settings(MESSAGE_STORAGE="django.contrib.messages.storage.session.SessionStorage")
    def test_committed_food_redirect_surfaces_warning_on_landing_page(self):
        client = OwnerClient()
        session = client.session
        session["assistant_chat_messages"] = ["retained"]
        session.save()
        original_key = session.session_key
        with (
            patch.object(SessionStore, "_write", return_value=False),
            patch("apps.core.session_backend.time.sleep"),
            self.assertLogs("apps.core.session_backend", level="WARNING") as logs,
        ):
            response = client.post(reverse("food_item_create"), {
                "name": "Saved despite contention", "item_type": "ingredient",
                "nutrition_basis_unit": "g",
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(FoodItem.objects.filter(name="Saved despite contention").count(), 1)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertEqual(response.cookies[NOTICE_COOKIE].value, "1")
        self.assertNotIn(original_key, " ".join(logs.output))
        landing = client.get(response["Location"])
        self.assertEqual(landing.status_code, 200)
        self.assertContains(landing, '<div role="alert" class="warning" style="margin:1rem">')
        self.assertContains(landing, NOTICE_TEXT)
        self.assertEqual(landing["X-Session-Update-Discarded"], "previous-update")
        self.assertEqual(landing.cookies[NOTICE_COOKIE]["max-age"], 0)
        self.assertEqual(client.session.session_key, original_key)
        self.assertEqual(client.session["assistant_chat_messages"], ["retained"])
        self.assertNotContains(client.get(response["Location"]), '<div role="alert" class="warning" style="margin:1rem">')

    def test_late_rotated_redirect_warns_without_overwriting_new_login(self):
        client = OwnerClient()
        initial = client.session
        initial["assistant_chat_messages"] = ["kept"]
        initial.save()
        request = RequestFactory().post("/", HTTP_COOKIE=f"{settings.SESSION_COOKIE_NAME}={initial.session_key}")
        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(request)
        request.session["other_module"] = "unsaved"
        rotated = SessionStore(initial.session_key)
        rotated.cycle_key()
        rotated.save()
        response = middleware.process_response(request, HttpResponse(status=302, headers={"Location": reverse("food_today")}))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        client.cookies[settings.SESSION_COOKIE_NAME] = rotated.session_key
        client.cookies[NOTICE_COOKIE] = response.cookies[NOTICE_COOKIE].value
        landing = client.get(response["Location"])
        self.assertContains(landing, '<div role="alert" class="warning" style="margin:1rem">')
        self.assertEqual(client.session.session_key, rotated.session_key)
        self.assertEqual(client.session["assistant_chat_messages"], ["kept"])

    @override_settings(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_SAMESITE="Strict")
    def test_notice_cookie_is_not_a_session_cookie_and_uses_secure_flags(self):
        initial = SessionStore()
        initial["other"] = "value"
        initial.save()
        request = RequestFactory().post("/", HTTP_COOKIE=f"{settings.SESSION_COOKIE_NAME}={initial.session_key}")
        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(request)
        request.session["other"] = "unsaved"
        with patch.object(SessionStore, "_write", return_value=False), patch("apps.core.session_backend.time.sleep"):
            response = middleware.process_response(request, HttpResponse(status=302))
        cookie = response.cookies[NOTICE_COOKIE]
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)

    def test_notice_survives_an_additional_redirect(self):
        request = RequestFactory().get("/", HTTP_COOKIE=f"{NOTICE_COOKIE}=1")
        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(request)
        response = middleware.process_response(request, HttpResponse(status=302))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(NOTICE_COOKIE, response.cookies)
        self.assertEqual(response["X-Session-Update-Discarded"], "previous-update")

    def test_json_response_exposes_warning_for_fetch_without_rewriting_payload(self):
        initial = SessionStore()
        initial["assistant_chat_messages"] = ["kept"]
        initial.save()
        request = RequestFactory().post("/", HTTP_COOKIE=f"{settings.SESSION_COOKIE_NAME}={initial.session_key}")
        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(request)
        request.session["other_module"] = "unsaved"
        with patch.object(SessionStore, "_write", return_value=False), patch("apps.core.session_backend.time.sleep"):
            response = middleware.process_response(request, JsonResponse({"ok": True}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {"ok": True})
        self.assertEqual(response["X-Session-Update-Warning"], NOTICE_TEXT)
        self.assertEqual(response["X-Session-Update-Discarded"], "concurrent-update")
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertTrue(response.cookies[NOTICE_COOKIE]["httponly"])
        page = OwnerClient().get(reverse("assistant_chat"))
        self.assertContains(page, 'id="session-save-warning"')
        self.assertContains(page, "response.headers.get('X-Session-Update-Discarded')")
        self.assertContains(page, 'aria-live="assertive"')
