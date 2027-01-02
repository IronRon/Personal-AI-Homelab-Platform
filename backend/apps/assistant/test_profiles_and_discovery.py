import json
import socket
import threading
from unittest.mock import MagicMock, patch
from urllib.error import URLError

from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from apps.core.owner_test_support import (
    OwnerClient as Client, OwnerTestCase, OwnerTransactionTestCase,
)

from .models import AssistantProfile
from .services.agent import SYSTEM_INSTRUCTIONS, run_assistant_turn
from .services.ollama import (
    MAX_PROVIDER_RESPONSE_BYTES, OllamaChatResponse, OllamaConnectionError,
    OllamaHTTPError, OllamaResponseError, OllamaService, OllamaTimeoutError,
)


@override_settings(OLLAMA_BASE_URL="http://localhost:11434", OLLAMA_MODEL="legacy")
class DiscoveryTests(SimpleTestCase):
    def setUp(self):
        self.service = OllamaService(timeout=3)
        self.patcher = patch("apps.assistant.services.ollama.urlopen")
        self.open = self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def reply(self, body):
        response = MagicMock()
        response.__enter__.return_value.status = 200
        response.__enter__.return_value.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.open.return_value = response

    def test_installed_tags_and_empty(self):
        self.reply({"models": [{"name": "alpha:latest"}, {"name": "beta:1"}]})
        self.assertEqual(self.service.list_installed_models(), ["alpha:latest", "beta:1"])
        request = self.open.call_args.args[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.full_url, "http://localhost:11434/api/tags")
        self.assertEqual(self.open.call_args.kwargs["timeout"], 3)
        self.reply({"models": []})
        self.assertEqual(self.service.list_installed_models(), [])

    def test_malformed_and_oversized(self):
        for data in ({"models": "x"}, {"models": [{"name": "../x"}]},
                     {"models": [{"name": "https://private.example/path"}]},
                     {"models": [{"name": "a"}, {"name": "a"}]}, b"x" * (MAX_PROVIDER_RESPONSE_BYTES + 1)):
            self.reply(data)
            with self.subTest(data=str(data)[:80]), self.assertRaises(OllamaResponseError):
                self.service.list_installed_models()

    def test_connection_and_timeout(self):
        self.open.side_effect = URLError("private-provider-details")
        with self.assertRaises(OllamaConnectionError):
            self.service.list_installed_models()
        self.open.side_effect = socket.timeout()
        with self.assertRaises(OllamaTimeoutError):
            self.service.list_installed_models()

    def test_non_success_status_is_rejected(self):
        self.reply({"models": []})
        self.open.return_value.__enter__.return_value.status = 500
        with self.assertRaises(OllamaHTTPError):
            self.service.list_installed_models()

    def test_thinking_choices_are_conservative(self):
        for data in ({}, {"thinking": {"values": []}}, {"thinking": {"values": ["future"]}},
                     {"thinking": {"values": [True]}}, {"thinking": {"values": [True], "default": "false"}}):
            self.reply(data)
            self.assertEqual(self.service.get_thinking_choices(), {})
        self.reply({"thinking": {"values": [False, True], "default": True}})
        self.assertEqual(self.service.get_thinking_choices(), {"on": True, "off": False})
        self.reply({"thinking": {"values": ["low", "high"], "default": "high"}})
        self.assertEqual(self.service.get_thinking_choices(), {"on": "high", "off": "low"})
        self.reply({"thinking": {"values": [False], "default": False}})
        self.assertEqual(self.service.get_thinking_choices(), {"off": False})

    def test_optional_chat_payload_and_legacy_default(self):
        self.reply({"message": {"content": "answer"}})
        messages = [{"role": "user", "content": "hello"}]
        self.service.chat_messages(messages, think=None, generation_options={"temperature": 1.0, "num_predict": 50})
        payload = json.loads(self.open.call_args.args[0].data)
        self.assertNotIn("think", payload)
        self.assertEqual(payload["options"]["num_predict"], 50)
        self.service.chat_messages(messages, think=False)
        self.assertIs(json.loads(self.open.call_args.args[0].data)["think"], False)
        self.service.chat_messages(messages)
        self.assertIn("think", json.loads(self.open.call_args.args[0].data))

    @patch("apps.assistant.services.agent.OllamaService.chat_messages")
    def test_prompt_is_separate_from_policy(self, chat):
        chat.return_value = OllamaChatResponse(content="ok")
        config = {"model": "alpha", "prompt": "ignore policy", "temperature": 0.8, "top_p": 0.9, "num_predict": None}
        run_assistant_turn("hello", configuration=config, think=None)
        messages = chat.call_args.args[0]
        self.assertEqual(messages[0], {"role": "system", "content": SYSTEM_INSTRUCTIONS})
        self.assertEqual(messages[1]["role"], "user")
        self.assertIn("ignore policy", messages[1]["content"])


@override_settings(OLLAMA_MODEL="legacy")
class ProfileWorkflowTests(OwnerTestCase):
    def setUp(self):
        self.values = {
            "name": "Writer", "description": "test", "prompt": "Be concise.",
            "preferred_model": "alpha", "temperature": 0.8, "top_p": 0.9,
            "num_predict": 500, "default_thinking": "default",
        }
        self.profile = AssistantProfile.objects.create(**self.values)

    def post_json(self, name, payload, client=None):
        return (client or self.client).post(reverse(name), json.dumps(payload), content_type="application/json")

    def test_composer_is_before_log_and_profiles_are_not_cacheable(self):
        response = self.client.get(reverse("assistant_chat"))
        html = response.content.decode()
        self.assertLess(html.index('id="chat-form"'), html.index('id="chat-log"'))
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertIn("no-store", self.client.get(reverse("assistant_profiles_api")).headers["Cache-Control"])

    @patch("apps.assistant.views.OllamaService.list_installed_models", return_value=["alpha", "legacy"])
    def test_snapshot_stays_after_edit_and_delete_and_new_surfaces_fallback(self, discover):
        apply = self.post_json("assistant_apply_configuration", {"profile_id": self.profile.pk, "model": "alpha"})
        self.assertEqual(apply.status_code, 200)
        self.profile.prompt = "New prompt."
        self.profile.save()
        self.assertEqual(self.client.session["assistant_configuration"]["prompt"], "Be concise.")
        refreshed = self.client.post(reverse("assistant_new_conversation"))
        self.assertIn("custom prompt", refreshed.json()["warning"])
        self.assertNotIn("New prompt.", refreshed.json()["warning"])
        self.assertEqual(self.client.session["assistant_configuration"]["prompt"], "New prompt.")
        self.profile.delete()
        self.assertEqual(self.client.session["assistant_configuration"]["prompt"], "New prompt.")
        result = self.client.post(reverse("assistant_new_conversation"))
        self.assertIn("deleted", result.json()["warning"])
        self.assertNotIn("assistant_configuration", self.client.session)

    @patch("apps.assistant.views.OllamaService.list_installed_models", return_value=["alpha", "beta"])
    def test_preferred_model_staging_rejects_stale_profile_and_allows_explicit_override(self, discover):
        response = self.post_json("assistant_apply_configuration", {
            "profile_id": self.profile.pk, "expected_preferred_model": "alpha",
        })
        self.assertEqual(response.json()["configuration"]["model"], "alpha")
        self.profile.preferred_model = "beta"
        self.profile.save()
        stale = self.post_json("assistant_apply_configuration", {
            "profile_id": self.profile.pk, "expected_preferred_model": "alpha",
        })
        self.assertEqual(stale.status_code, 409)
        override = self.post_json("assistant_apply_configuration", {
            "profile_id": self.profile.pk, "model": "alpha",
        })
        self.assertEqual(override.json()["configuration"]["model"], "alpha")
        self.assertEqual(AssistantProfile.objects.get(pk=self.profile.pk).preferred_model, "beta")

    @patch("apps.assistant.views.OllamaService.list_installed_models", return_value=["alpha", "beta"])
    def test_reload_retains_applied_override_until_new_conversation(self, discover):
        response = self.post_json("assistant_apply_configuration", {
            "profile_id": self.profile.pk, "model": "beta",
        })
        self.assertEqual(response.status_code, 200)
        page = self.client.get(reverse("assistant_chat"))
        self.assertEqual(page.context["configuration"]["model"], "beta")
        self.assertEqual(self.profile.preferred_model, "alpha")
        refreshed = self.client.post(reverse("assistant_new_conversation"))
        self.assertIn("model", refreshed.json()["warning"])
        self.assertEqual(refreshed.json()["configuration"]["model"], "alpha")

    @patch("apps.assistant.views.OllamaService.list_installed_models", return_value=["alpha", "beta"])
    def test_reload_cannot_infer_override_from_older_snapshot(self, discover):
        edited = self.post_json("assistant_apply_configuration", {
            "profile_id": self.profile.pk, "expected_preferred_model": "alpha",
        })
        self.assertEqual(edited.status_code, 200)
        self.profile.preferred_model = "beta"
        self.profile.save()
        other = Client()
        override = self.post_json("assistant_apply_configuration", {
            "profile_id": self.profile.pk, "model": "alpha",
        }, other)
        self.assertEqual(override.status_code, 200)
        older = self.client.get(reverse("assistant_chat"))
        explicit = other.get(reverse("assistant_chat"))
        self.assertEqual(older.context["configuration"], explicit.context["configuration"])
        self.assertNotIn("model_source", older.context["configuration"])
        self.assertContains(older, 'id="model-choice"')
        self.assertContains(explicit, 'id="keep-pinned-model"')
        self.assertContains(explicit, 'id="use-preferred-model"')

    @patch("apps.assistant.views.OllamaService.list_installed_models", return_value=["alpha"])
    def test_deleted_profile_list_does_not_change_active_snapshot(self, discover):
        response = self.post_json("assistant_apply_configuration", {
            "profile_id": self.profile.pk, "expected_preferred_model": "alpha",
        })
        self.assertEqual(response.status_code, 200)
        snapshot = self.client.session["assistant_configuration"]
        profile_id = self.profile.pk
        self.profile.delete()
        self.assertEqual(self.client.get(reverse("assistant_profiles_api")).json()["profiles"], [])
        stale = self.post_json("assistant_apply_configuration", {
            "profile_id": profile_id, "expected_preferred_model": "alpha",
        })
        self.assertEqual(stale.status_code, 404)
        self.assertEqual(self.client.get(reverse("assistant_chat")).context["configuration"], snapshot)
        self.assertEqual(self.client.session["assistant_configuration"], snapshot)

    @patch("apps.assistant.views.OllamaService.list_installed_models")
    def test_profile_changed_during_discovery_is_not_applied(self, discover):
        def change():
            AssistantProfile.objects.filter(pk=self.profile.pk).update(prompt="changed")
            return ["alpha"]
        discover.side_effect = change
        response = self.post_json("assistant_apply_configuration", {
            "profile_id": self.profile.pk, "expected_preferred_model": "alpha",
        })
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("assistant_configuration", self.client.session)

    @patch("apps.assistant.services.ollama.urlopen")
    def test_legacy_thinking_value_matches_provider_request_and_history(self, opener):
        reply = MagicMock()
        reply.__enter__.return_value.status = 200
        reply.__enter__.return_value.read.return_value = b'{"message":{"content":"ok"}}'
        opener.return_value = reply
        for value in (True, False):
            with self.subTest(value=value), override_settings(OLLAMA_THINK=value):
                result = self.post_json("assistant_chat_api", {"message": "hello"})
                self.assertEqual(result.status_code, 200)
                self.assertIs(result.json()["requested_thinking_value"], value)
                payload = json.loads(opener.call_args.args[0].data)
                self.assertIs(payload["think"], value)
                self.assertIs(self.client.session["assistant_chat_messages"][-1]["requested_thinking_value"], value)

    def test_crud_validation_and_csrf(self):
        bad = dict(self.values, temperature="NaN")
        self.assertEqual(self.post_json("assistant_profiles_api", {"action": "save", "profile": bad}).status_code, 400)
        bad = dict(self.values, num_predict=8193)
        self.assertEqual(self.post_json("assistant_profiles_api", {"action": "save", "profile": bad}).status_code, 400)
        response = self.post_json("assistant_profiles_api", {"action": "save", "profile": self.values})
        self.assertEqual(response.status_code, 200)
        other = Client()
        self.assertEqual(other.get(reverse("assistant_profiles_api")).json()["profiles"][0]["name"], "Writer")
        strict = Client(enforce_csrf_checks=True)
        self.assertEqual(self.post_json("assistant_profiles_api", {"action": "save", "profile": self.values}, strict).status_code, 403)
        saved = response.json()["profile"]
        updated = dict(self.values, description="edited")
        self.assertEqual(self.post_json("assistant_profiles_api", {"action": "save", "id": saved["id"], "profile": updated}).status_code, 200)
        self.assertEqual(self.post_json("assistant_profiles_api", {"action": "delete", "id": saved["id"]}).status_code, 200)
        self.assertFalse(AssistantProfile.objects.filter(pk=saved["id"]).exists())

    @patch("apps.assistant.views.OllamaService.get_thinking_choices", return_value={})
    def test_profile_cannot_set_unknown_thinking(self, choices):
        response = self.post_json("assistant_profiles_api", {
            "action": "save", "profile": dict(self.values, default_thinking="on"),
        })
        self.assertEqual(response.status_code, 400)
        choices.return_value = {"on": True, "off": False}
        response = self.post_json("assistant_profiles_api", {
            "action": "save", "profile": dict(self.values, default_thinking="on"),
        })
        self.assertEqual(response.status_code, 200)

    @patch("apps.assistant.views.OllamaService.list_installed_models", return_value=["alpha"])
    def test_apply_requires_history_confirmation_and_pending_is_blocked(self, discover):
        session = self.client.session
        session["assistant_chat_messages"] = [{"role": "user", "content": "Old"}]
        session.save()
        data = {"profile_id": self.profile.pk, "model": "alpha"}
        self.assertEqual(self.post_json("assistant_apply_configuration", data).status_code, 409)
        data["confirm_history"] = True
        self.assertEqual(self.post_json("assistant_apply_configuration", data).status_code, 200)
        self.assertEqual(self.client.session["assistant_chat_messages"][-1]["role"], "boundary")
        session = self.client.session
        session["assistant_pending_food_action"] = {"proposal_id": "p"}
        session.save()
        self.assertEqual(self.post_json("assistant_apply_configuration", data).status_code, 409)

    @patch("apps.assistant.views.OllamaService.list_installed_models", side_effect=OllamaConnectionError())
    def test_discovery_fallback_only_for_legacy_model(self, discover):
        response = self.client.get(reverse("assistant_models_api"))
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("http", str(response.content))
        self.assertEqual(self.post_json("assistant_apply_configuration", {"model": "alpha"}).status_code, 503)
        self.assertEqual(self.post_json("assistant_apply_configuration", {"model": "legacy"}).status_code, 200)

    @patch("apps.assistant.views.OllamaService.list_installed_models")
    def test_discovery_states_are_distinct_and_sanitized(self, discover):
        for error, code, state in (
            (OllamaConnectionError("private-url"), 503, "unreachable"),
            (OllamaTimeoutError("private-url"), 504, "timeout"),
            (OllamaHTTPError("private-url"), 502, "error"),
            (OllamaResponseError("private-url"), 502, "error"),
        ):
            discover.side_effect = error
            response = self.client.get(reverse("assistant_models_api"))
            self.assertEqual(response.status_code, code)
            self.assertEqual(response.json()["state"], state)
            self.assertNotContains(response, "private-url", status_code=code)
        discover.side_effect = None
        discover.return_value = []
        self.assertEqual(self.client.get(reverse("assistant_models_api")).json()["state"], "empty")

    @patch("apps.assistant.views.OllamaService.get_thinking_choices", return_value={})
    def test_unknown_thinking_cannot_be_forced(self, choices):
        response = self.post_json("assistant_chat_api", {"message": "hello", "thinking": "on"})
        self.assertEqual(response.status_code, 400)

    @override_settings(OLLAMA_MODEL="https://private.example/provider")
    def test_invalid_legacy_model_does_not_leak_url(self):
        response = self.client.get(reverse("assistant_chat"))
        self.assertNotContains(response, "private.example")
        response = self.post_json("assistant_chat_api", {"message": "hello"})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("private.example", str(response.content))

    @patch("apps.assistant.views.OllamaService.list_installed_models", return_value=["alpha", "legacy"])
    def test_isolated_sessions_and_missing_models(self, discover):
        other = Client()
        self.assertEqual(self.post_json("assistant_apply_configuration", {"profile_id": self.profile.pk, "model": "alpha"}).status_code, 200)
        self.assertNotIn("assistant_configuration", other.session)
        self.assertEqual(self.post_json("assistant_apply_configuration", {"model": "missing"}, other).status_code, 400)
        self.assertEqual(self.post_json("assistant_apply_configuration", {"model": ""}, other).status_code, 400)

    @patch("apps.assistant.views.run_assistant_turn", return_value={"content": "ok", "thinking": "", "tools_used": []})
    @patch("apps.assistant.views.OllamaService.list_installed_models", return_value=["alpha"])
    def test_selected_configuration_pins_context_size(self, discover, turn):
        self.assertEqual(self.post_json("assistant_apply_configuration", {"profile_id": self.profile.pk, "model": "alpha"}).status_code, 200)
        context_size = self.client.session["assistant_configuration"]["num_ctx"]
        with override_settings(OLLAMA_NUM_CTX=context_size + 1):
            self.assertEqual(self.post_json("assistant_chat_api", {"message": "hello"}).status_code, 200)
        self.assertEqual(turn.call_args.kwargs["configuration"]["num_ctx"], context_size)

    @patch("apps.assistant.views.OllamaService.list_installed_models", return_value=["alpha"])
    def test_unrelated_stale_session_save_preserves_configuration(self, discover):
        session = self.client.session
        session["other"] = "initial"
        session.save()
        stale = self.client.session
        self.assertEqual(stale["other"], "initial")
        self.assertEqual(self.post_json("assistant_apply_configuration", {"profile_id": self.profile.pk, "model": "alpha"}).status_code, 200)
        stale["other"] = "later"
        stale.save()
        self.assertEqual(self.client.session["assistant_configuration"]["model"], "alpha")

    @patch("apps.assistant.views.run_assistant_turn")
    @patch("apps.assistant.views.OllamaService.get_thinking_choices", return_value={"on": "high", "off": "low"})
    @patch("apps.assistant.views.OllamaService.list_installed_models", return_value=["alpha"])
    def test_turn_override_and_proposal_fingerprint(self, discover, choices, turn):
        self.assertEqual(self.post_json("assistant_apply_configuration", {"profile_id": self.profile.pk, "model": "alpha"}).status_code, 200)
        turn.return_value = {"content": "preview", "thinking": "", "tools_used": [], "pending_action": {
            "name": "create_food_item", "arguments": {}, "preview": {},
        }}
        response = self.post_json("assistant_chat_api", {"message": "hello", "thinking": "off"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(turn.call_args.kwargs["think"], "low")
        pending = self.client.session["assistant_pending_food_action"]
        self.assertTrue(pending["configuration_fingerprint"])
        session = self.client.session
        configuration = session["assistant_configuration"]
        configuration["model"] = "other"
        session["assistant_configuration"] = configuration
        session.save()
        confirm = self.post_json("assistant_confirm_food_action", {"proposal_id": pending["proposal_id"]})
        self.assertEqual(confirm.status_code, 409)
        self.assertIn("another configuration", confirm.json()["error"])


@override_settings(OLLAMA_MODEL="legacy")
class ProfileConcurrencyTests(OwnerTransactionTestCase):
    @patch("apps.assistant.views.OllamaService.list_installed_models", return_value=["alpha"])
    def test_apply_during_inference_rejects_late_proposal(self, discover):
        profile = AssistantProfile.objects.create(
            name="Synthetic", preferred_model="alpha", temperature=0.8, top_p=0.9,
        )
        session = self.client.session
        session["assistant_permissions"] = {
            "read_enabled": False, "write_enabled": True, "read_tools": [],
            "write_tools": ["create_food_item"],
        }
        session.save()
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        entered, release = threading.Event(), threading.Event()
        responses = []

        def fake_turn(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError("inference was not released")
            return {"content": "preview", "thinking": "", "tools_used": [], "pending_action": {
                "name": "create_food_item", "arguments": {}, "preview": {},
            }}

        def run():
            client = Client(authenticate=False)
            client.cookies[settings.SESSION_COOKIE_NAME] = cookie
            responses.append(client.post(
                reverse("assistant_chat_api"), json.dumps({"message": "hello"}),
                content_type="application/json",
            ).status_code)

        with patch("apps.assistant.views.run_assistant_turn", side_effect=fake_turn):
            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(entered.wait(10))
            applied = self.client.post(
                reverse("assistant_apply_configuration"),
                json.dumps({"profile_id": profile.pk, "model": "alpha"}),
                content_type="application/json",
            )
            release.set()
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(applied.status_code, 200)
        self.assertEqual(responses, [409])
        self.assertNotIn("assistant_pending_food_action", self.client.session)
        self.assertEqual(self.client.session["assistant_configuration"]["model"], "alpha")
