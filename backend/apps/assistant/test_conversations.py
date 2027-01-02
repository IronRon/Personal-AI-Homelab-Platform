import json
import sqlite3
import threading
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import DatabaseError, OperationalError, close_old_connections, connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.core.session_backend import SessionConflict, SessionUnavailable
from apps.food.models import FoodItem
from .models import Conversation, ConversationMessage, ConversationTurn, FoodProposal, ToolExecution
from .services import conversations as state
from .services.food_write_tools import validate_food_write_tool
from .test_food_write_tools import synthetic_write_actions
from .services.ollama import (
    OllamaConnectionError, OllamaTimeoutError, OllamaHTTPError, OllamaResponseError, OllamaChatResponse,
)


@override_settings(HOMELAB_OWNER_USERNAME="persistent-owner", ROOT_URLCONF="apps.assistant.test_persistent_urls")
class ConversationTests(TransactionTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="persistent-owner")
        self.other = get_user_model().objects.create_user(username="not-owner")
        self.client.force_login(self.owner)
        self.second = Client()
        self.second.force_login(self.owner)
        self.provider = patch("apps.assistant.services.agent.OllamaService")
        self.transport = self.provider.start()
        self.addCleanup(self.provider.stop)
        self.transport.return_value.chat_messages.return_value = OllamaChatResponse(
            content="Synthetic answer", thinking="", tool_calls=[],
        )
        self.id = self.post("conversations", {}).json()["data"]["id"]

    def url(self, name, **kwargs):
        return reverse("assistant_api_test:" + name, kwargs=kwargs)

    def post(self, name, body, client=None, **kwargs):
        return (client or self.client).post(
            self.url(name, **kwargs), data=json.dumps(body), content_type="application/json",
        )

    def send(self, message="Synthetic message", version=0, request_id=None, client=None):
        return self.post("send", {"message":message, "version":version,
                                 "request_id":str(request_id or uuid.uuid4())},
                         client=client, conversation_id=self.id)

    def permission(self, client=None, enabled=True):
        session = (client or self.client).session
        session["assistant_permissions"] = {
            "read_enabled":True, "write_enabled":enabled,
            "read_tools":[], "write_tools":["create_food_item", "log_food_consumption"],
        }
        session.save()

    def proposal(self):
        self.permission()
        self.transport.return_value.chat_messages.return_value = OllamaChatResponse(
            content="", thinking="", tool_calls=[{"function":{"name":"create_food_item",
                "arguments":{"name":"Synthetic food", "item_type":"ingredient", "nutrition_basis_unit":"g"}}}],
        )
        response = self.send()
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["data"]["proposals"][0]["id"]

    def decide(self, pid, approve=True, client=None, version=1):
        return self.post("confirm" if approve else "reject",
                         {"conversation_id":self.id, "version":version,
                          **({"confirm":True} if approve else {})},
                         client=client, proposal_id=pid)

    def rename(self, title="New title", version=0, client=None, conversation_id=None):
        return (client or self.client).patch(
            self.url("retrieve", conversation_id=conversation_id or self.id),
            data=json.dumps({"title": title, "version": version}),
            content_type="application/json",
        )

    def poll(self, request_id, client=None, conversation_id=None):
        return (client or self.client).get(self.url(
            "turn-status", conversation_id=conversation_id or self.id, request_id=request_id,
        ))

    def running_turn(self, expires_at):
        turn = ConversationTurn.objects.create(
            conversation_id=self.id, request_id=uuid.uuid4(), request_fingerprint="synthetic",
            version=0, status="running",
        )
        Conversation.objects.filter(pk=self.id).update(
            lease=turn.pk, lease_expires_at=expires_at,
            updated_at=timezone.now() - timedelta(days=1),
        )
        return turn

    def archive(self, version=0, archived=True, client=None, conversation_id=None):
        return self.post("archive" if archived else "unarchive", {"version": version},
                         client=client, conversation_id=conversation_id or self.id)

    def test_archive_unarchive_preserves_all_history_and_terminal_decisions(self):
        pid = self.proposal()
        self.assertEqual(self.decide(pid, approve=False).status_code, 200)
        conversation = Conversation.objects.get(pk=self.id)
        related = [conversation.messages, conversation.turns, conversation.proposals,
                   conversation.tool_executions, FoodProposal.objects.get(pk=pid).events]
        before = [list(manager.order_by("pk").values()) for manager in related]
        response = self.archive(version=2)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNotNone(response.json()["data"]["archived_at"])
        self.assertEqual(response.json()["data"]["version"], 3)
        for name, kwargs in (("retrieve", {"conversation_id": self.id}),
                             ("history", {"conversation_id": self.id}),
                             ("proposal", {"proposal_id": pid})):
            self.assertEqual(self.client.get(self.url(name, **kwargs)).status_code, 200)
        self.assertEqual(self.decide(pid, approve=False).status_code, 200)
        self.assertEqual(self.decide(pid).status_code, 409)
        response = self.archive(version=3, archived=False)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["data"]["archived_at"])
        self.assertEqual(response.json()["data"]["version"], 4)
        self.assertEqual(before, [list(manager.order_by("pk").values()) for manager in related])
        self.assertFalse(FoodItem.objects.exists())

    def test_archive_replays_are_readonly_but_reversed_stale_requests_conflict(self):
        self.assertEqual(self.archive(archived=False).json()["data"]["version"], 0)
        response = self.archive()
        original = response.json()["data"]
        for version in (0, 1):
            self.assertEqual(self.archive(version).json()["data"], original)
        self.assertEqual(self.archive(2).json()["error"]["code"], "version_conflict")
        self.assertEqual(self.archive(0, archived=False).json()["error"]["code"], "version_conflict")
        restored = self.archive(1, archived=False).json()["data"]
        self.assertEqual(restored["version"], 2)
        self.assertEqual(self.archive(0).json()["error"]["code"], "version_conflict")
        self.assertEqual(self.archive(1).json()["error"]["code"], "version_conflict")
        self.assertEqual(self.archive(1, archived=False).json()["data"], restored)
        self.assertEqual(self.archive(2, archived=False).json()["data"], restored)

    def test_archive_replay_cannot_hide_intervening_archive_cycles(self):
        self.assertEqual(self.archive(0).status_code, 200)
        self.assertEqual(self.archive(1, archived=False).status_code, 200)
        newest = self.archive(2).json()["data"]
        self.assertEqual(newest["version"], 3)
        for version in (0, 1):
            response = self.archive(version)
            self.assertEqual((response.status_code, response.json()["error"]["code"]),
                             (409, "version_conflict"))
        for version in (2, 3):
            self.assertEqual(self.archive(version).json()["data"], newest)
        for version in (0, 1, 2):
            self.assertEqual(self.archive(version, archived=False).json()["error"]["code"],
                             "version_conflict")
        conversation = Conversation.objects.get(pk=self.id)
        self.assertEqual((conversation.version, conversation.archive_state_version), (3, 3))
        self.assertIsNotNone(conversation.archived_at)

    def test_unarchive_replay_requires_latest_mutation_to_be_archive_transition(self):
        # No transition occurred in a fresh conversation, even after a rename.
        self.assertEqual(self.rename().status_code, 200)
        self.assertEqual(self.archive(0, archived=False).json()["error"]["code"], "version_conflict")
        self.assertEqual(self.archive(1).status_code, 200)
        self.assertEqual(self.archive(2, archived=False).status_code, 200)
        restored = self.archive(2, archived=False).json()["data"]
        self.assertEqual(restored["version"], 3)
        self.assertEqual(self.rename(version=3).status_code, 200)
        self.assertEqual(self.archive(3, archived=False).json()["error"]["code"], "version_conflict")
        self.assertEqual(self.archive(4, archived=False).json()["data"]["version"], 4)
        self.assertEqual(self.send(version=4).status_code, 200)
        self.assertEqual(self.archive(4, archived=False).json()["error"]["code"], "version_conflict")
        self.assertEqual(self.archive(5, archived=False).json()["data"]["version"], 5)

    def test_archived_send_replays_existing_ids_before_version_and_archive_guards(self):
        succeeded = uuid.uuid4()
        self.assertEqual(self.send(request_id=succeeded).status_code, 200)
        failed = uuid.uuid4()
        with patch.object(state, "run_assistant_turn", side_effect=OllamaTimeoutError("private")):
            self.assertEqual(self.send(version=1, request_id=failed).status_code, 502)
        interrupted = self.running_turn(timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.archive(1).status_code, 200)
        self.transport.reset_mock()
        self.assertEqual(self.send(request_id=succeeded).status_code, 200)
        self.assertEqual(self.send(version=1, request_id=failed).json()["error"]["code"], "request_failed")
        # Use the exact persisted fingerprint to exercise interrupted replay.
        fingerprint = state._digest({"message": "Synthetic message", "version": 1})
        ConversationTurn.objects.filter(pk=interrupted.pk).update(request_fingerprint=fingerprint)
        self.assertEqual(self.send(version=1, request_id=interrupted.request_id)
                         .json()["error"]["code"], "request_interrupted")
        self.assertEqual(self.send().json()["error"]["code"], "version_conflict")
        denied = self.send(version=2)
        self.assertEqual((denied.status_code, denied.json()["error"]["code"]),
                         (409, "conversation_archived"))
        self.assertIs(denied.json()["error"]["terminal"], True)
        self.assertEqual(self.rename(version=2).json()["error"]["code"], "conversation_archived")
        self.assertEqual(self.post("interrupt", {"version": 2}, conversation_id=self.id)
                         .json()["error"]["code"], "conversation_archived")
        self.assertEqual(ConversationMessage.objects.filter(conversation_id=self.id).count(), 2)
        self.assertEqual(ConversationTurn.objects.filter(conversation_id=self.id).count(), 3)
        self.transport.assert_not_called()
        self.assertEqual(self.archive(2, archived=False).status_code, 200)
        self.assertEqual(self.send(version=3).status_code, 200)

    def test_archive_blocks_live_lease_recovers_expiry_and_fences_late_worker(self):
        def change():
            self.assertEqual(self.archive(client=self.client).json()["error"]["code"], "turn_busy")
            Conversation.objects.filter(pk=self.id).update(
                lease_expires_at=timezone.now() - timedelta(seconds=1))
            response = self.archive(client=self.client)
            self.assertEqual(response.status_code, 200, response.content)
        self.delayed_turn(change)
        conversation = Conversation.objects.get(pk=self.id)
        self.assertIsNotNone(conversation.archived_at)
        self.assertIsNone(conversation.lease)
        self.assertEqual(conversation.version, 1)
        turn = conversation.turns.get()
        self.assertEqual((turn.status, turn.outcome), ("interrupted", "lease_expired"))
        self.assertFalse(conversation.messages.exists())

    def test_archive_pending_proposal_blocks_but_expiry_is_audited(self):
        pid = self.proposal()
        self.assertEqual(self.archive(1).json()["error"]["code"], "proposal_pending")
        self.assertEqual(FoodProposal.objects.get(pk=pid).status, "pending")
        FoodProposal.objects.filter(pk=pid).update(expires_at=timezone.now() - timedelta(seconds=1))
        # Recovery persists even when this mutation has a stale version.
        self.assertEqual(self.archive(0).json()["error"]["code"], "version_conflict")
        proposal = FoodProposal.objects.get(pk=pid)
        self.assertEqual((proposal.status, proposal.outcome), ("expired", "expired"))
        self.assertEqual(list(proposal.events.values_list("kind", flat=True)), ["created", "expired"])
        self.assertEqual(self.archive(1).status_code, 200)
        self.assertEqual(self.decide(pid).status_code, 410)
        self.assertFalse(FoodItem.objects.exists())
        self.assertFalse(proposal.events.filter(kind__in=["approved", "rejected"]).exists())

    def test_archive_expired_lease_preserves_unknown_tool_audit_and_fences_callbacks(self):
        turn = self.running_turn(timezone.now() - timedelta(seconds=1))
        audit = ToolExecution.objects.create(
            conversation_id=self.id, turn=turn, name="synthetic", status="started",
        )
        self.assertEqual(self.archive().status_code, 200)
        turn.refresh_from_db()
        audit.refresh_from_db()
        self.assertEqual((turn.status, turn.outcome), ("interrupted", "lease_expired"))
        self.assertEqual((audit.status, audit.outcome), ("interrupted", "unknown"))
        request = SimpleNamespace(user=self.owner)
        recorder = state._TurnAudit(request, self.id, turn.pk)
        for callback in (lambda: recorder.start("synthetic"),
                         lambda: recorder.finish(audit.pk, "succeeded")):
            with self.assertRaises(state.StateError) as raised:
                callback()
            self.assertEqual(raised.exception.code, "turn_interrupted")
        self.assertEqual(ToolExecution.objects.filter(conversation_id=self.id).count(), 1)
        audit.refresh_from_db()
        self.assertEqual((audit.status, audit.outcome), ("interrupted", "unknown"))

    def test_archive_session_conflict_rolls_back_mutation(self):
        with patch.object(state, "_guard_session", side_effect=SessionConflict()):
            response = self.archive()
        self.assertEqual(response.status_code, 409)
        conversation = Conversation.objects.get(pk=self.id)
        self.assertIsNone(conversation.archived_at)
        self.assertEqual(conversation.version, 0)
        self.assertEqual(self.archive().status_code, 200)
        archived_at = Conversation.objects.get(pk=self.id).archived_at
        with patch.object(state, "_guard_session", side_effect=SessionUnavailable()):
            response = self.archive(1, archived=False)
        self.assertEqual(response.status_code, 401)
        conversation.refresh_from_db()
        self.assertEqual((conversation.archived_at, conversation.version), (archived_at, 1))

    def test_archive_send_race_is_fenced(self):
        barrier = threading.Barrier(2)
        original_send, original_archive = state.send, state.set_archived
        def synchronized_send(*args, **kwargs):
            barrier.wait(timeout=10)
            return original_send(*args, **kwargs)
        def synchronized_archive(*args, **kwargs):
            barrier.wait(timeout=10)
            return original_archive(*args, **kwargs)
        with patch.object(state, "send", side_effect=synchronized_send), \
                patch.object(state, "set_archived", side_effect=synchronized_archive):
            thread, outcomes, errors = self.threaded(lambda client: self.send(client=client))
            response = self.archive()
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 1)
        sent = outcomes[0]
        self.assertIn(response.status_code, (200, 409))
        self.assertIn(sent.status_code, (200, 409))
        self.assertFalse(response.status_code == sent.status_code == 200)
        conversation = Conversation.objects.get(pk=self.id)
        if response.status_code == 200:
            self.assertIsNotNone(conversation.archived_at)
            self.assertFalse(conversation.messages.exists())
        elif sent.status_code == 200:
            self.assertIsNone(conversation.archived_at)
            self.assertEqual(conversation.messages.count(), 2)

    def test_concurrent_archive_retries_mutate_state_once(self):
        barrier = threading.Barrier(2)
        original = state.set_archived
        def synchronized(*args, **kwargs):
            barrier.wait(timeout=10)
            return original(*args, **kwargs)
        with patch.object(state, "set_archived", side_effect=synchronized):
            thread, outcomes, errors = self.threaded(lambda client: self.archive(client=client))
            response = self.archive()
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 1)
        responses = [response, outcomes[0]]
        self.assertTrue(any(item.status_code == 200 for item in responses))
        for item in responses:
            self.assertIn(item.status_code, (200, 409))
            if item.status_code == 409:
                self.assertEqual(item.json()["error"]["code"], "database_busy")
                self.assertEqual(item["Retry-After"], "1")
        conversation = Conversation.objects.get(pk=self.id)
        self.assertEqual((conversation.version, conversation.archive_state_version), (1, 1))
        self.assertIsNotNone(conversation.archived_at)
        original = (conversation.version, conversation.archive_state_version,
                    conversation.archived_at, conversation.updated_at)
        for client in (self.client, self.second):
            retry = self.archive(client=client)
            self.assertEqual(retry.status_code, 200)
            self.assertEqual(retry.json()["data"]["version"], 1)
        conversation.refresh_from_db()
        self.assertEqual((conversation.version, conversation.archive_state_version,
                          conversation.archived_at, conversation.updated_at), original)
        self.assertEqual(conversation.turns.count(), 0)
        self.assertEqual(conversation.messages.count(), 0)

    def test_archive_list_filter_and_cursor_survive_archive_state_changes(self):
        Conversation.objects.bulk_create([Conversation(owner=self.owner) for _ in range(51)])
        first = self.client.get(self.url("conversations")).json()
        cursor = first["next"]
        self.assertIsNotNone(cursor)
        before = self.client.get(self.url("conversations"), {"before": cursor}).json()["data"]
        self.assertEqual(self.archive(conversation_id=cursor).status_code, 200)
        after = self.client.get(self.url("conversations"), {"before": cursor})
        self.assertEqual(after.status_code, 200)
        self.assertEqual(before, after.json()["data"])
        active = self.client.get(self.url("conversations"), {"archived": "false"}).json()["data"]
        archived = self.client.get(self.url("conversations"), {"archived": "true"}).json()["data"]
        self.assertNotIn(cursor, [row["id"] for row in active])
        self.assertEqual([row["id"] for row in archived], [cursor])
        self.assertIsNotNone(archived[0]["archived_at"])
        self.assertEqual(self.archive(1, archived=False, conversation_id=cursor).status_code, 200)
        response = self.client.get(self.url("conversations"), {"archived": "true", "before": cursor})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"], [])
        for value in ("", "True", "1", "all"):
            self.assertEqual(self.client.get(self.url("conversations"), {"archived": value}).status_code, 400)
        self.assertEqual(self.client.get(self.url("conversations") + "?archived=true&archived=false")
                         .status_code, 400)
        foreign = Conversation.objects.create(owner=self.other)
        self.assertEqual(self.client.get(self.url("conversations"), {"before": foreign.pk})
                         .status_code, 400)

    def test_archive_auth_csrf_validation_no_owner_leakage_and_legacy_chat(self):
        foreign = Conversation.objects.create(owner=self.other)
        for archived in (True, False):
            for client, expected in ((Client(), 401), (Client(enforce_csrf_checks=True), 403)):
                if expected == 403:
                    client.force_login(self.owner)
                self.assertEqual(self.archive(archived=archived, client=client).status_code, expected)
            nonowner = Client()
            nonowner.force_login(self.other)
            self.assertEqual(self.archive(archived=archived, client=nonowner).status_code, 403)
            for identifier in (foreign.pk, uuid.uuid4()):
                response = self.archive(archived=archived, conversation_id=identifier)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (404, "not_found"))
            for body in ({}, {"version": True}, {"version": -1}, {"version": 0, "delete": True}):
                self.assertEqual(self.post("archive" if archived else "unarchive", body,
                                           conversation_id=self.id).status_code, 400)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.get(reverse("assistant_chat")).status_code, 200)
        response = csrf.post(self.url("archive", conversation_id=self.id), data='{"version":0}',
                             content_type="application/json",
                             HTTP_X_CSRFTOKEN=csrf.cookies[settings.CSRF_COOKIE_NAME].value)
        self.assertEqual(response.status_code, 200)
        legacy = self.client.post(reverse("assistant_chat_api"), data='{"message":"Legacy synthetic"}',
                                  content_type="application/json")
        self.assertEqual(legacy.status_code, 200, legacy.content)
        self.assertEqual(ConversationMessage.objects.filter(conversation_id=self.id).count(), 0)

    def test_repeated_running_and_completed_polls_do_not_touch_conversation(self):
        turn = self.running_turn(timezone.now() + timedelta(minutes=5))
        conversation = Conversation.objects.get(pk=self.id)
        original = (conversation.updated_at, conversation.version)
        for _ in range(2):
            response = self.poll(turn.request_id)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["data"]["status"], "running")
            conversation.refresh_from_db()
            self.assertEqual((conversation.updated_at, conversation.version), original)

        ConversationTurn.objects.filter(pk=turn.pk).update(status="succeeded")
        Conversation.objects.filter(pk=self.id).update(lease=None, lease_expires_at=None)
        for _ in range(2):
            response = self.poll(turn.request_id)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["data"]["status"], "succeeded")
            conversation.refresh_from_db()
            self.assertEqual((conversation.updated_at, conversation.version), original)

    def test_expired_poll_updates_timestamp_once_without_incrementing_version(self):
        turn = self.running_turn(timezone.now() - timedelta(seconds=1))
        execution = ToolExecution.objects.create(
            conversation_id=self.id, turn=turn, name="synthetic", status="started",
        )
        conversation = Conversation.objects.get(pk=self.id)
        original = (conversation.updated_at, conversation.version)
        response = self.poll(turn.request_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["status"], "interrupted")
        conversation.refresh_from_db()
        self.assertGreater(conversation.updated_at, original[0])
        self.assertEqual(conversation.version, original[1])
        self.assertIsNone(conversation.lease)
        self.assertIsNone(conversation.lease_expires_at)
        execution.refresh_from_db()
        self.assertEqual((execution.status, execution.outcome), ("interrupted", "unknown"))
        recovered = conversation.updated_at
        response = self.poll(turn.request_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["status"], "interrupted")
        conversation.refresh_from_db()
        self.assertEqual((conversation.updated_at, conversation.version), (recovered, original[1]))

    def test_concurrent_expired_polls_safely_recover_lease(self):
        turn = self.running_turn(timezone.now() - timedelta(seconds=1))
        barrier = threading.Barrier(2)
        original = state.inspect_turn

        def synchronized(*args, **kwargs):
            barrier.wait(timeout=10)
            return original(*args, **kwargs)

        with patch.object(state, "inspect_turn", side_effect=synchronized):
            thread, outcomes, errors = self.threaded(
                lambda client: self.poll(turn.request_id, client=client))
            response = self.poll(turn.request_id)
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 1)
        responses = [response, outcomes[0]]
        self.assertTrue(any(item.status_code == 200 for item in responses))
        for item in responses:
            self.assertIn(item.status_code, (200, 409))
            if item.status_code == 200:
                self.assertEqual(item.json()["data"]["status"], "interrupted")
            else:
                self.assertEqual(item.json()["error"]["code"], "database_busy")
                self.assertEqual(item["Retry-After"], "1")
        turn.refresh_from_db()
        conversation = Conversation.objects.get(pk=self.id)
        self.assertEqual(turn.status, "interrupted")
        self.assertIsNone(conversation.lease)
        self.assertEqual(conversation.version, 0)
        original = (conversation.version, conversation.archive_state_version,
                    conversation.archived_at, conversation.updated_at)
        for client in (self.client, self.second):
            retry = self.poll(turn.request_id, client=client)
            self.assertEqual(retry.status_code, 200)
            self.assertEqual(retry.json()["data"]["status"], "interrupted")
        conversation.refresh_from_db()
        self.assertEqual((conversation.version, conversation.archive_state_version,
                          conversation.archived_at, conversation.updated_at), original)
        self.assertEqual(conversation.turns.count(), 1)
        self.assertEqual(conversation.messages.count(), 0)

    def test_rename_version_validation_owner_csrf_and_legacy_mount(self):
        self.assertEqual(self.rename("  New title  ").json()["data"]["title"], "New title")
        self.assertEqual(self.rename(version=0).json()["error"]["code"], "version_conflict")
        for title, version in (("", 1), ("x" * 101, 1), ("valid", True)):
            self.assertEqual(self.rename(title, version).status_code, 400)
        foreign = Conversation.objects.create(owner=self.other)
        self.assertEqual(self.rename(version=0, conversation_id=foreign.pk).status_code, 404)
        self.assertEqual(self.rename(version=0, conversation_id=uuid.uuid4()).status_code, 404)
        for user, expected in ((None, 401), (self.other, 403)):
            client = Client()
            if user:
                client.force_login(user)
            self.assertEqual(self.rename(version=1, client=client).status_code, expected)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(self.rename(version=1, client=csrf).status_code, 403)
        self.assertEqual(csrf.get(reverse("assistant_chat")).status_code, 200)
        token = csrf.cookies[settings.CSRF_COOKIE_NAME].value
        legacy = reverse("assistant_persistent:retrieve", kwargs={"conversation_id": self.id})
        response = csrf.patch(legacy, data=json.dumps({"title": "Legacy mount", "version": 1}),
                              content_type="application/json", HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(self.url("retrieve", conversation_id=self.id))
                         .json()["data"]["title"], "Legacy mount")
        self.transport.assert_not_called()

    def test_rename_preserves_pending_proposal_and_history(self):
        pid = self.proposal()
        response = self.rename(version=1)
        self.assertEqual((response.status_code, response.json()["error"]["code"]),
                         (409, "proposal_pending"))
        self.assertEqual(FoodProposal.objects.get(pk=pid).status, "pending")
        self.assertEqual(ConversationMessage.objects.filter(conversation_id=self.id).count(), 2)
        self.assertEqual(self.decide(pid, approve=False).status_code, 200)
        self.assertEqual(self.rename(version=2).status_code, 200)
        self.assertTrue(FoodProposal.objects.get(pk=pid).events.exists())

    def test_rename_session_conflict_rolls_back(self):
        with patch.object(state, "_guard_session", side_effect=SessionConflict()):
            response = self.rename()
        self.assertEqual(response.status_code, 409)
        conversation = Conversation.objects.get(pk=self.id)
        self.assertEqual((conversation.title, conversation.version), ("Saved conversation", 0))

    def test_rename_expires_proposal_with_audit_before_mutation(self):
        pid = self.proposal()
        FoodProposal.objects.filter(pk=pid).update(
            expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.rename(version=1).status_code, 200)
        proposal = FoodProposal.objects.get(pk=pid)
        self.assertEqual(proposal.status, "expired")
        self.assertTrue(proposal.events.filter(kind="expired").exists())
        self.assertFalse(FoodItem.objects.exists())

    def test_poll_terminal_failure_ambiguous_failure_and_replay(self):
        request_id = uuid.uuid4()
        with patch.object(state, "run_assistant_turn", side_effect=OllamaTimeoutError("private secret")):
            response = self.send(request_id=request_id)
        self.assertIs(response.json()["error"]["terminal"], True)
        status = self.poll(request_id)
        self.assertEqual(status.json()["data"]["status"], "failed")
        self.assertEqual(status.json()["data"]["failure_code"], "provider_failed")
        self.assertNotIn("private", status.content.decode())
        self.assertNotIn("outcome", status.json()["data"])
        self.assertNotIn("request_id", status.json()["data"])
        self.assertEqual(self.send(request_id=request_id).json()["error"]["code"], "request_failed")

        self.id = self.post("conversations", {}).json()["data"]["id"]
        request_id = uuid.uuid4()
        with patch.object(state, "_release", side_effect=SessionConflict()):
            with patch.object(state, "run_assistant_turn", side_effect=OllamaTimeoutError("private")):
                response = self.send(request_id=request_id)
        self.assertNotIn("terminal", response.json()["error"])
        running = self.poll(request_id).json()["data"]
        self.assertEqual(running["status"], "running")
        self.assertNotIn("failure_code", running)
        self.assertEqual(self.send(request_id=request_id).json()["error"]["code"], "request_running")
        Conversation.objects.filter(pk=self.id).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1))
        interrupted = self.poll(request_id).json()["data"]
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertEqual(interrupted["failure_code"], "lease_expired")
        self.assertEqual(self.send(request_id=request_id).json()["error"]["code"], "request_interrupted")

    def test_poll_failure_codes_are_status_matched_and_allowlisted(self):
        turn = ConversationTurn.objects.create(
            conversation_id=self.id, request_id=uuid.uuid4(), request_fingerprint="synthetic",
            version=0,
        )
        cases = (
            ("failed", "provider_failed", "provider_failed"),
            ("failed", "turn_failed", "turn_failed"),
            ("interrupted", "turn_interrupted", "turn_interrupted"),
            ("interrupted", "lease_expired", "lease_expired"),
            ("interrupted", "owner_interrupted", "owner_interrupted"),
            ("failed", "owner_interrupted", None),
            ("interrupted", "provider_failed", None),
            ("failed", "private provider exception", None),
            ("interrupted", "private database details", None),
            ("running", "provider_failed", None),
            ("succeeded", "turn_failed", None),
            ("private", "provider_failed", None),
        )
        for status, outcome, expected in cases:
            with self.subTest(status=status, outcome=outcome):
                ConversationTurn.objects.filter(pk=turn.pk).update(status=status, outcome=outcome)
                response = self.poll(turn.request_id)
                self.assertEqual(response.status_code, 200)
                data = response.json()["data"]
                self.assertEqual(data["status"], "unknown" if status == "private" else status)
                if expected is None:
                    self.assertNotIn("failure_code", data)
                else:
                    self.assertEqual(data["failure_code"], expected)
                self.assertNotIn("outcome", data)
                self.assertNotIn("private", response.content.decode())
                self.assertNotIn(str(turn.pk), response.content.decode())

    def test_poll_owner_interrupted_turn(self):
        turn = self.running_turn(timezone.now() + timedelta(minutes=5))
        response = self.post("interrupt", {"version": 0}, conversation_id=self.id)
        self.assertEqual(response.status_code, 200)
        data = self.poll(turn.request_id).json()["data"]
        self.assertEqual((data["status"], data["failure_code"]),
                         ("interrupted", "owner_interrupted"))

    def test_poll_scope_auth_missing_and_successful_retry(self):
        request_id = uuid.uuid4()
        self.assertEqual(self.poll(request_id).status_code, 404)
        self.assertEqual(self.send(request_id=request_id).status_code, 200)
        data = self.poll(request_id).json()["data"]
        self.assertEqual(data["status"], "succeeded")
        self.assertEqual(set(data), {"status", "version", "created_at", "finished_at"})
        turn = ConversationTurn.objects.get(request_id=request_id)
        self.assertNotIn(str(turn.id), json.dumps(data))
        self.assertEqual(self.send(request_id=request_id, client=self.second).status_code, 200)
        self.assertEqual(self.transport.return_value.chat_messages.call_count, 1)
        foreign = Conversation.objects.create(owner=self.other)
        self.assertEqual(self.poll(request_id, conversation_id=foreign.pk).status_code, 404)
        self.assertEqual(self.poll(request_id, conversation_id=uuid.uuid4()).status_code, 404)
        for user, expected in ((None, 401), (self.other, 403)):
            client = Client()
            if user:
                client.force_login(user)
            self.assertEqual(self.poll(request_id, client=client).status_code, expected)
        legacy = reverse("assistant_persistent:turn-status", kwargs={
            "conversation_id": self.id, "request_id": request_id})
        self.assertEqual(self.client.get(legacy).json()["data"]["status"], "succeeded")

    def test_poll_never_returns_internal_status_or_database_error(self):
        request_id = uuid.uuid4()
        self.assertEqual(self.send(request_id=request_id).status_code, 200)
        ConversationTurn.objects.filter(request_id=request_id).update(
            status="private", outcome="private provider details")
        response = self.poll(request_id)
        self.assertEqual(response.json()["data"]["status"], "unknown")
        self.assertNotIn("private", response.content.decode())
        with patch.object(state, "inspect_turn", side_effect=OperationalError("private database")):
            response = self.poll(request_id)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.content.decode())
        self.assertEqual(response.json()["error"]["code"], "database_unavailable")

    def test_running_turn_poll_and_rename_race_do_not_fence_completion(self):
        entered, release = threading.Event(), threading.Event()
        request_id = uuid.uuid4()
        def delayed(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(10))
            return {"content": "Synthetic completion", "tools_used": []}
        with patch.object(state, "run_assistant_turn", side_effect=delayed):
            thread, outcomes, errors = self.threaded(
                lambda client: self.send(request_id=request_id, client=client))
            self.assertTrue(entered.wait(10))
            try:
                self.assertEqual(self.poll(request_id).json()["data"]["status"], "running")
                response = self.rename()
                self.assertEqual((response.status_code, response.json()["error"]["code"]),
                                 (409, "turn_busy"))
            finally:
                release.set()
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(outcomes[0].status_code, 200)
        self.assertEqual(self.poll(request_id).json()["data"]["status"], "succeeded")
        self.assertEqual(Conversation.objects.get(pk=self.id).version, 1)
        self.assertEqual(self.rename(version=1).status_code, 200)

    def test_concurrent_renames_only_one_version_wins(self):
        barrier = threading.Barrier(2)
        original = state.rename_conversation
        def synchronized(*args):
            barrier.wait(timeout=10)
            return original(*args)
        with patch.object(state, "rename_conversation", side_effect=synchronized):
            thread, outcomes, errors = self.threaded(
                lambda client: self.rename("Second", client=client))
            response = self.rename("First")
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sorted([response.status_code, outcomes[0].status_code]), [200, 409])
        self.assertEqual(Conversation.objects.get(pk=self.id).version, 1)

    def test_crud_safe_profiles_tools_and_stable_order(self):
        self.assertEqual(self.client.get(self.url("retrieve", conversation_id=self.id)).status_code, 200)
        for name in ("profiles", "tools", "conversations"):
            self.assertEqual(self.client.get(self.url(name)).status_code, 200)
        self.assertEqual(self.client.get(self.url("history", conversation_id=self.id)).json()["data"], [])
        self.transport.assert_not_called()
        first = self.client.get(self.url("conversations")).json()["data"]
        second = self.client.get(self.url("conversations")).json()["data"]
        self.assertEqual(first, second)

    def test_owner_nonowner_anonymous_and_scoped_ids(self):
        pid = self.proposal()
        intruder_conversation = Conversation.objects.create(owner=self.other)
        self.assertEqual(self.client.get(self.url("retrieve", conversation_id=intruder_conversation.pk)).status_code, 404)
        endpoints = [
            ("conversations", {}), ("retrieve", {"conversation_id":self.id}),
            ("history", {"conversation_id":self.id}), ("proposal", {"proposal_id":pid}),
            ("profiles", {}), ("tools", {}),
        ]
        for authenticated in (False, True):
            client = Client()
            if authenticated:
                client.force_login(self.other)
            for name, kwargs in endpoints:
                self.assertEqual(client.get(self.url(name, **kwargs)).status_code, 403 if authenticated else 401)
            for name, kwargs in (
                ("send", {"conversation_id":self.id}), ("confirm", {"proposal_id":pid}),
                ("reject", {"proposal_id":pid}), ("adopt", {}), ("conversations", {}),
            ):
                self.assertEqual(self.post(name, {}, client=client, **kwargs).status_code, 403 if authenticated else 401)
        self.assertFalse(FoodItem.objects.exists())

    def test_csrf_required_for_every_mutation(self):
        pid = self.proposal()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        for name, kwargs in (
            ("conversations", {}), ("adopt", {}), ("send", {"conversation_id":self.id}),
            ("interrupt", {"conversation_id":self.id}), ("confirm", {"proposal_id":pid}),
            ("reject", {"proposal_id":pid}),
        ):
            self.assertEqual(self.post(name, {}, client=client, **kwargs).status_code, 403)
        page = client.get(reverse("assistant_chat"))
        self.assertEqual(page.status_code, 200)
        token = client.cookies[settings.CSRF_COOKIE_NAME].value
        response = client.post(self.url("conversations"), data="{}", content_type="application/json", HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 201)

    def test_two_owner_sessions_continue_full_history_and_last_40_context(self):
        for n in range(45):
            ConversationMessage.objects.create(
                conversation_id=self.id, sequence=n + 1,
                role="user" if n % 2 == 0 else "assistant", content=f"history {n}",
            )
        response = self.send(client=self.second)
        self.assertEqual(response.status_code, 200, response.content)
        sent = self.transport.return_value.chat_messages.call_args.args[0]
        self.assertEqual(len([m for m in sent if m["role"] != "system"]), 41)
        self.assertEqual(sent[1]["content"], "history 5")
        self.assertEqual(ConversationMessage.objects.filter(conversation_id=self.id).count(), 47)
        history = self.client.get(self.url("history", conversation_id=self.id)).json()["data"]
        self.assertEqual([m["sequence"] for m in history], list(range(1, 48)))
        self.assertEqual(self.send(version=1).status_code, 200)

    def test_history_pagination_no_truncation(self):
        ConversationMessage.objects.bulk_create([
            ConversationMessage(conversation_id=self.id, sequence=n, role="boundary", content=f"Row {n}")
            for n in range(1, 206)
        ])
        first = self.client.get(self.url("history", conversation_id=self.id)).json()
        second = self.client.get(self.url("history", conversation_id=self.id), {"after":first["next"]}).json()
        self.assertEqual(len(first["data"]), 200)
        self.assertEqual(len(second["data"]), 5)
        self.assertIsNone(second["next"])

    def test_duplicate_send_is_idempotent_and_stale_version_conflicts(self):
        request_id = uuid.uuid4()
        self.assertEqual(self.send(request_id=request_id).status_code, 200)
        self.assertEqual(self.send(request_id=request_id, client=self.second).status_code, 200)
        self.assertEqual(self.send(message="Different request", request_id=request_id).status_code, 409)
        self.assertEqual(self.transport.return_value.chat_messages.call_count, 1)
        self.assertEqual(self.send(version=0).status_code, 409)
        self.assertEqual(ConversationMessage.objects.count(), 2)

    def test_isolated_database_never_applied_assistant_0002(self):
        self.assertEqual(connection.settings_dict["ENGINE"], "django.db.backends.sqlite3")
        self.assertIn(settings.DATABASES["default"]["NAME"], (
            ":memory:", "file:memorydb_default?mode=memory&cache=shared",
        ))
        self.assertIsNone(settings.MIGRATION_MODULES["assistant"])
        self.assertFalse(MigrationRecorder(connection).migration_qs.filter(
            app="assistant", name__startswith="0002",
        ).exists())

    def read_call(self):
        self.transport.return_value.chat_messages.return_value = OllamaChatResponse(
            content="", thinking="", tool_calls=[{"function": {
                "name": "get_daily_food_summary", "arguments": {},
            }}],
        )

    def test_crash_after_tool_action_recovers_same_id_and_fences_old_result(self):
        self.read_call()
        request_id = uuid.uuid4()
        with patch("apps.assistant.services.agent.execute_food_tool", return_value={}) as tool:
            with patch.object(state._TurnAudit, "finish", side_effect=SystemExit):
                with self.assertRaises(SystemExit):
                    self.send(request_id=request_id)
        tool.assert_called_once()
        execution = ToolExecution.objects.get()
        self.assertEqual((execution.status, execution.outcome), ("started", "unknown"))
        self.assertEqual(self.send(request_id=request_id, client=self.second).json()["error"]["code"],
                         "request_running")
        self.assertEqual(self.transport.return_value.chat_messages.call_count, 1)
        Conversation.objects.filter(pk=self.id).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1),
        )
        response = self.send(request_id=request_id, client=self.second)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "request_interrupted")
        execution.refresh_from_db()
        self.assertEqual((execution.status, execution.outcome), ("interrupted", "unknown"))
        execution.turn.refresh_from_db()
        self.assertEqual(execution.turn.status, "interrupted")
        self.assertEqual(self.transport.return_value.chat_messages.call_count, 1)
        with self.assertRaises(state.StateError):
            state._TurnAudit(SimpleNamespace(user=self.owner), self.id, execution.turn_id).finish(
                execution.id, "succeeded",
            )
        execution.refresh_from_db()
        self.assertEqual(execution.status, "interrupted")

    def test_crash_during_action_keeps_started_attempt(self):
        self.read_call()
        with patch("apps.assistant.services.agent.execute_food_tool", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.send()
        record = ToolExecution.objects.get()
        self.assertEqual((record.status, record.outcome), ("started", "unknown"))
        Conversation.objects.filter(pk=self.id).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertEqual(self.client.get(self.url("retrieve", conversation_id=self.id)).status_code, 200)
        record.refresh_from_db()
        self.assertEqual((record.status, record.outcome), ("interrupted", "unknown"))

    def test_crash_after_proposal_validation_before_commit_recovers_unknown(self):
        self.permission()
        self.transport.return_value.chat_messages.return_value = OllamaChatResponse(
            content="", thinking="", tool_calls=[{"function": {
                "name": "create_food_item",
                "arguments": {"name": "Synthetic food", "item_type": "ingredient",
                              "nutrition_basis_unit": "g"},
            }}],
        )
        request_id = uuid.uuid4()
        with patch.object(state, "_new_proposal", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.send(request_id=request_id)
        self.assertFalse(FoodProposal.objects.exists())
        self.assertFalse(ConversationMessage.objects.exists())
        record = ToolExecution.objects.get()
        self.assertEqual((record.status, record.outcome, record.proposal_id),
                         ("started", "unknown", None))
        self.assertEqual(record.turn.status, "running")
        self.assertEqual(self.send(request_id=request_id, client=self.second).json()["error"]["code"],
                         "request_running")
        Conversation.objects.filter(pk=self.id).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1),
        )
        response = self.send(request_id=request_id, client=self.second)
        self.assertEqual(response.json()["error"]["code"], "request_interrupted")
        record.refresh_from_db()
        record.turn.refresh_from_db()
        self.assertEqual((record.status, record.outcome, record.proposal_id),
                         ("interrupted", "unknown", None))
        self.assertEqual(record.turn.status, "interrupted")
        self.assertFalse(FoodProposal.objects.exists())
        self.assertEqual(self.transport.return_value.chat_messages.call_count, 1)

    def test_committed_proposal_is_linked_to_proposal_audit(self):
        pid = self.proposal()
        record = ToolExecution.objects.get()
        self.assertEqual((str(record.proposal_id), record.status, record.outcome),
                         (pid, "proposed", ""))
        self.assertEqual(record.turn.status, "succeeded")

    def test_crash_after_proposal_insert_rolls_back_proposal_and_audit_link(self):
        self.permission()
        self.transport.return_value.chat_messages.return_value = OllamaChatResponse(
            content="", thinking="", tool_calls=[{"function": {
                "name": "create_food_item",
                "arguments": {"name": "Synthetic food", "item_type": "ingredient",
                              "nutrition_basis_unit": "g"},
            }}],
        )
        original = state._new_proposal
        def crash(*args, **kwargs):
            proposal = original(*args, **kwargs)
            self.assertTrue(FoodProposal.objects.filter(pk=proposal.pk).exists())
            raise SystemExit
        with patch.object(state, "_new_proposal", side_effect=crash):
            with self.assertRaises(SystemExit):
                self.send()
        self.assertFalse(FoodProposal.objects.exists())
        record = ToolExecution.objects.get()
        self.assertEqual((record.status, record.outcome, record.proposal_id),
                         ("started", "unknown", None))
        self.assertEqual(record.turn.status, "running")

    def test_multiple_tool_attempts_are_recorded_once_each(self):
        self.transport.return_value.chat_messages.side_effect = [
            OllamaChatResponse(content="", thinking="", tool_calls=[
                {"function": {"name": "get_daily_food_summary", "arguments": {}}},
                {"function": {"name": "arbitrary_shell", "arguments": {}}},
            ]),
            OllamaChatResponse(content="Synthetic answer", thinking="", tool_calls=[]),
        ]
        with patch("apps.assistant.services.agent.execute_food_tool", return_value={}):
            self.assertEqual(self.send().status_code, 200)
        self.assertCountEqual(
            list(ToolExecution.objects.values_list("name", "status")),
            [("get_daily_food_summary", "succeeded"), ("unavailable_tool", "failed")],
        )

    def test_audit_unavailable_fails_closed_before_tool(self):
        self.read_call()
        with patch.object(state._TurnAudit, "start", side_effect=DatabaseError("SECRET")):
            with patch("apps.assistant.services.agent.execute_food_tool") as tool:
                response = self.send()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("SECRET", response.content.decode())
        tool.assert_not_called()
        self.assertFalse(ToolExecution.objects.exists())

    def test_audit_outcome_outage_leaves_unknown_until_recovery(self):
        self.read_call()
        request_id = uuid.uuid4()
        with patch.object(state._TurnAudit, "finish", side_effect=DatabaseError("SECRET")):
            with patch("apps.assistant.services.agent.execute_food_tool", return_value={}) as tool:
                response = self.send(request_id=request_id)
        self.assertEqual(response.status_code, 503)
        tool.assert_called_once()
        self.assertEqual(ToolExecution.objects.get().status, "started")
        Conversation.objects.filter(pk=self.id).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertEqual(self.send(request_id=request_id, client=self.second).status_code, 409)
        self.assertEqual(ToolExecution.objects.get().status, "interrupted")

    def test_action_exception_is_recorded_unknown_without_exception_details(self):
        self.read_call()
        with self.assertLogs("apps.assistant.services.conversations", level="WARNING") as logs:
            with patch("apps.assistant.services.agent.execute_food_tool", side_effect=RuntimeError("SECRET")):
                response = self.send()
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("SECRET", response.content.decode())
        self.assertNotIn("SECRET", " ".join(logs.output))
        record = ToolExecution.objects.get()
        self.assertEqual((record.status, record.outcome), ("interrupted", "unknown"))
        self.assertEqual(record.turn.status, "failed")

    def test_owner_interrupt_reconciles_started_audit(self):
        self.read_call()
        def action(*args):
            self.assertEqual(self.post("interrupt", {"version": 0},
                                       conversation_id=self.id).status_code, 200)
            return {}
        with patch("apps.assistant.services.agent.execute_food_tool", side_effect=action):
            response = self.send(client=self.second)
        self.assertEqual(response.status_code, 409)
        record = ToolExecution.objects.get()
        self.assertEqual((record.status, record.outcome), ("interrupted", "unknown"))
        self.assertEqual(record.turn.status, "interrupted")

    def test_database_errors_distinguish_busy_from_unavailable_and_redact(self):
        busy_cause = sqlite3.OperationalError("SECRET busy")
        busy_cause.sqlite_errorcode = sqlite3.SQLITE_BUSY
        busy = OperationalError("SECRET")
        busy.__cause__ = busy_cause
        for exc, expected in ((busy, 409), (OperationalError("SECRET cannot open"), 503),
                              (OperationalError("SECRET no such table"), 503)):
            with self.subTest(expected=expected), patch.object(state, "create_conversation", side_effect=exc):
                response = self.post("conversations", {})
                self.assertEqual(response.status_code, expected)
                self.assertNotIn("SECRET", response.content.decode())
        with patch("apps.core.api.permissions.is_owner", side_effect=DatabaseError("SECRET auth")):
            response = self.client.get(self.url("profiles"))
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("SECRET", response.content.decode())

    def test_legacy_confirmation_database_outage_rolls_back(self):
        args = {"name": "Synthetic legacy", "item_type": "ingredient", "nutrition_basis_unit": "g"}
        self.legacy_proposal("create_food_item", args, validate_food_write_tool("create_food_item", args))
        def failing(*args):
            FoodItem.objects.create(name="Rolled back", item_type="ingredient", nutrition_basis_unit="g")
            raise OperationalError("SECRET")
        with patch("apps.assistant.views.execute_food_write_tool", side_effect=failing):
            response = self.legacy_confirm()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("SECRET", response.content.decode())
        self.assertFalse(FoodItem.objects.exists())
        self.assertEqual(self.client.session["assistant_pending_food_action"]["proposal_id"], "legacy-preview")
        self.assertEqual(self.legacy_confirm().status_code, 200)

    def test_adoption_explicit_idempotent_and_no_other_session_import(self):
        session = self.client.session
        session["assistant_chat_messages"] = [{"role":"user", "content":"Legacy synthetic"}]
        session.save()
        second = self.second.session
        second["assistant_chat_messages"] = [{"role":"user", "content":"Separate synthetic"}]
        second.save()
        self.assertEqual(self.post("adopt", {"confirm":False}).status_code, 400)
        first = self.post("adopt", {"confirm":True}).json()["data"]
        retry = self.post("adopt", {"confirm":True}).json()["data"]
        self.assertEqual(first["id"], retry["id"])
        self.assertEqual(ConversationMessage.objects.count(), 1)
        self.assertNotIn("assistant_chat_messages", self.client.session)
        self.assertIn("assistant_chat_messages", self.second.session)
        self.transport.assert_not_called()

    def test_legacy_pending_proposal_adoption_does_not_execute(self):
        self.permission()
        session = self.client.session
        session["assistant_pending_food_action"] = {
            "proposal_id":"legacy-id", "name":"create_food_item",
            "arguments":{"name":"Legacy food", "item_type":"ingredient", "nutrition_basis_unit":"g"},
            "preview":validate_food_write_tool("create_food_item", {
                "name":"Legacy food", "item_type":"ingredient", "nutrition_basis_unit":"g",
            }),
        }
        session.save()
        response = self.post("adopt", {"confirm":True})
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()["data"]
        self.assertFalse(FoodItem.objects.exists())
        self.assertNotIn("assistant_pending_food_action", self.client.session)
        legacy = self.client.post(reverse("assistant_confirm_food_action"),
                                  data=json.dumps({"proposal_id":"legacy-id"}),
                                  content_type="application/json")
        self.assertEqual(legacy.status_code, 409)
        self.assertFalse(FoodItem.objects.exists())
        self.assertEqual(self.post("adopt", {"confirm":True}).json()["data"]["id"], data["id"])
        self.assertEqual(FoodProposal.objects.count(), 1)
        self.id = data["id"]
        self.permission(self.second)
        self.assertEqual(self.decide(data["proposals"][0]["id"], client=self.second, version=0).status_code, 200)

    def test_current_permission_and_config_across_sessions(self):
        pid = self.proposal()
        self.assertEqual(self.decide(pid, client=self.second).status_code, 403)
        self.permission(self.second)
        session = self.second.session
        session["assistant_configuration"] = {"model":"different"}
        session.save()
        self.assertEqual(self.decide(pid, client=self.second).status_code, 409)
        self.assertFalse(FoodItem.objects.exists())
        session = self.second.session
        session.pop("assistant_configuration")
        session.save()
        self.assertEqual(self.decide(pid, client=self.second).status_code, 200)

    def enable_action(self, name, client=None):
        self.permission(client)
        session = (client or self.client).session
        session["assistant_permissions"]["write_tools"] = [name]
        session.save()

    def legacy_proposal(self, name, args, preview):
        self.enable_action(name)
        session = self.client.session
        pending = {"proposal_id": "legacy-preview", "name": name, "arguments": args, "preview": preview}
        session["assistant_pending_food_action"] = pending
        session.save()
        return pending

    def legacy_confirm(self):
        return self.client.post(reverse("assistant_confirm_food_action"),
                                data=json.dumps({"proposal_id": "legacy-preview"}),
                                content_type="application/json")

    def test_full_fake_provider_previews_execute_every_action(self):
        for name, args in synthetic_write_actions():
            with self.subTest(action=name):
                self.id = self.post("conversations", {}).json()["data"]["id"]
                self.enable_action(name)
                self.transport.return_value.chat_messages.return_value = OllamaChatResponse(
                    content="", thinking="", tool_calls=[{"function": {"name": name, "arguments": args}}],
                )
                response = self.send()
                self.assertEqual(response.status_code, 200, response.content)
                proposal = response.json()["data"]["proposals"][0]
                self.assertEqual(proposal["preview"], validate_food_write_tool(name, args))
                if name == "create_recipe":
                    self.assertEqual(proposal["preview"]["instructions"], args["instructions"].strip())
                    page = self.client.get(reverse("assistant_chat"))
                    self.assertContains(page, 'preview.textContent = JSON.stringify')
                self.assertEqual(self.decide(proposal["id"]).status_code, 200)
                self.assertEqual(FoodProposal.objects.get(pk=proposal["id"]).status, "executed")

    def test_persistent_old_preview_conflicts_stays_pending_and_can_be_rejected_every_action(self):
        for name, args in synthetic_write_actions():
            with self.subTest(action=name):
                self.id = self.post("conversations", {}).json()["data"]["id"]
                self.enable_action(name)
                pending = {"name": name, "arguments": args}
                proposal = state._new_proposal(Conversation.objects.get(pk=self.id), pending, None)
                reviewed = dict(proposal.preview)
                # Simulate a pre-fix record or another incomplete stored preview.
                omitted = {"create_food_item": "nutrition_source", "create_recipe": "instructions"}.get(name)
                del reviewed[omitted or next(iter(reviewed))]
                proposal.preview = reviewed
                proposal.save(update_fields=["preview"])
                with patch.object(state, "execute_food_write_tool") as execute:
                    response = self.decide(str(proposal.id), version=0)
                    self.assertEqual(response.status_code, 409, response.content)
                    self.assertIn("cancel_and_regenerate", response.json()["error"]["code"])
                    execute.assert_not_called()
                proposal.refresh_from_db()
                self.assertEqual(proposal.status, "pending")
                self.assertEqual(proposal.preview, reviewed)
                self.assertEqual(list(proposal.events.values_list("kind", flat=True)), ["created"])
                self.assertFalse(ToolExecution.objects.filter(proposal=proposal).exists())
                self.assertEqual(self.decide(str(proposal.id), approve=False, version=0).status_code, 200)

    def test_legacy_direct_post_old_preview_conflicts_without_page_load_every_action(self):
        for name, args in synthetic_write_actions():
            with self.subTest(action=name):
                preview = validate_food_write_tool(name, args)
                omitted = {"create_food_item": "nutrition_source", "create_recipe": "instructions"}.get(name)
                del preview[omitted or next(iter(preview))]
                pending = self.legacy_proposal(name, args, preview)
                with patch("apps.assistant.views.execute_food_write_tool") as execute:
                    response = self.legacy_confirm()
                    self.assertEqual(response.status_code, 409, response.content)
                    self.assertIn("Cancel", response.json()["error"])
                    execute.assert_not_called()
                self.assertEqual(self.client.session["assistant_pending_food_action"], pending)
                # Disabling permission still takes precedence over preview checks.
                self.permission(enabled=False)
                self.assertEqual(self.legacy_confirm().status_code, 403)
                self.assertEqual(self.client.session["assistant_pending_food_action"], pending)

    def test_legacy_complete_preview_executes_every_action(self):
        for name, args in synthetic_write_actions():
            with self.subTest(action=name):
                self.legacy_proposal(name, args, validate_food_write_tool(name, args))
                self.assertEqual(self.legacy_confirm().status_code, 200)
                self.assertNotIn("assistant_pending_food_action", self.client.session)
                self.assertEqual(self.legacy_confirm().status_code, 409)

    def test_legacy_changed_arguments_or_current_state_conflict(self):
        args = {"name": "Synthetic food", "item_type": "ingredient", "nutrition_basis_unit": "g",
                "nutrition_source": "Reviewed source"}
        preview = validate_food_write_tool("create_food_item", args)
        self.legacy_proposal("create_food_item", {**args, "nutrition_source": "Unreviewed source"}, preview)
        self.assertEqual(self.legacy_confirm().status_code, 409)
        self.assertFalse(FoodItem.objects.exists())
        item = FoodItem.objects.create(name="Original", item_type="ingredient", nutrition_basis_unit="g")
        args = {"food_item_id": item.pk, "quantity": "10", "unit": "g"}
        preview = validate_food_write_tool("log_food_consumption", args)
        self.legacy_proposal("log_food_consumption", args, preview)
        item.name = "Changed"
        item.save()
        self.assertEqual(self.legacy_confirm().status_code, 409)
        self.assertIn("assistant_pending_food_action", self.client.session)

    def test_full_legacy_preview_is_json_escaped_and_rendered_as_text(self):
        args = dict(synthetic_write_actions())["create_recipe"]
        self.legacy_proposal("create_recipe", args, validate_food_write_tool("create_recipe", args))
        page = self.client.get(reverse("assistant_chat"))
        self.assertContains(page, "\\u003Cimg src=x onerror=alert(1)\\u003E")
        self.assertNotContains(page, "<img src=x onerror=alert(1)>")
        self.assertContains(page, "Full instructions.")
        self.assertContains(page, "preview.textContent = JSON.stringify")

    def test_adopting_old_preview_preserves_it_and_cannot_bypass_review(self):
        args = {"name": "Synthetic food", "item_type": "ingredient", "nutrition_basis_unit": "g",
                "nutrition_source": "Previously omitted"}
        reviewed = {"name": "Synthetic food"}
        self.legacy_proposal("create_food_item", args, reviewed)
        response = self.post("adopt", {"confirm": True})
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()["data"]
        self.id = data["id"]
        proposal = data["proposals"][0]
        self.assertEqual(proposal["preview"], reviewed)
        self.assertEqual(self.decide(proposal["id"], version=0).status_code, 409)
        self.assertEqual(FoodProposal.objects.get(pk=proposal["id"]).status, "pending")
        self.assertFalse(FoodItem.objects.exists())
        self.assertEqual(self.decide(proposal["id"], approve=False, version=0).status_code, 200)

    def test_persistent_changed_arguments_conflict_even_with_matching_domain_digest(self):
        pid = self.proposal()
        proposal = FoodProposal.objects.get(pk=pid)
        proposal.arguments["nutrition_source"] = "Never reviewed"
        proposal.domain_fingerprint = state._domain_fingerprint(proposal.name, proposal.arguments)
        proposal.save(update_fields=["arguments", "domain_fingerprint"])
        self.assertEqual(self.decide(pid).status_code, 409)
        self.assertFalse(FoodItem.objects.exists())
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, "pending")

    def test_model_never_approves_and_duplicate_confirm_executes_once(self):
        pid = self.proposal()
        self.assertFalse(FoodItem.objects.exists())
        self.assertEqual(self.post("confirm", {"conversation_id":self.id, "version":1}, proposal_id=pid).status_code, 400)
        self.assertEqual(self.decide(pid).status_code, 200)
        self.permission(self.second)
        self.assertEqual(self.decide(pid, client=self.second).status_code, 200)
        self.assertEqual(FoodItem.objects.count(), 1)
        self.assertEqual(list(FoodProposal.objects.get(pk=pid).events.values_list("kind", flat=True)), ["created", "approved", "succeeded"])
        self.assertEqual(ToolExecution.objects.filter(proposal_id=pid, status="succeeded").count(), 1)

    def test_rejected_and_expired_never_execute(self):
        pid = self.proposal()
        self.assertEqual(self.decide(pid, approve=False).status_code, 200)
        self.assertEqual(self.decide(pid).status_code, 409)
        self.assertFalse(FoodItem.objects.exists())
        self.id = self.post("conversations", {}).json()["data"]["id"]
        pid = self.proposal()
        FoodProposal.objects.filter(pk=pid).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.decide(pid).status_code, 410)
        self.assertEqual(self.decide(pid).status_code, 410)
        self.assertEqual(list(FoodProposal.objects.get(pk=pid).events.values_list("kind", flat=True)), ["created", "expired"])
        self.assertFalse(FoodItem.objects.exists())

    def test_expiry_on_inspection_and_stale_proposal_version(self):
        pid = self.proposal()
        self.assertEqual(self.decide(pid, version=0).status_code, 409)
        self.assertEqual(self.post("interrupt", {"version":1}, conversation_id=self.id).status_code, 200)
        self.assertEqual(self.decide(pid, version=2).status_code, 409)
        FoodProposal.objects.filter(pk=pid).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.get(self.url("proposal", proposal_id=pid)).json()["data"]["status"], "expired")

    def test_domain_revalidation_invalidates_and_records_failure(self):
        pid = self.proposal()
        FoodItem.objects.create(name="Changed synthetic domain", item_type="ingredient", nutrition_basis_unit="g")
        self.assertEqual(self.decide(pid).status_code, 409)
        proposal = FoodProposal.objects.get(pk=pid)
        self.assertEqual(proposal.status, "failed")
        self.assertEqual(list(proposal.events.values_list("kind", flat=True)), ["created", "approved", "failed"])
        self.assertEqual(self.decide(pid).status_code, 409)
        self.assertEqual(FoodItem.objects.count(), 1)

    def test_mutation_savepoint_failure_never_claims_success(self):
        pid = self.proposal()
        def failing(*args):
            FoodItem.objects.create(name="Rolled back synthetic", item_type="ingredient", nutrition_basis_unit="g")
            raise ValueError("private provider body /path")
        with patch.object(state, "execute_food_write_tool", side_effect=failing):
            response = self.decide(pid)
        self.assertEqual(response.status_code, 409)
        self.assertFalse(FoodItem.objects.exists())
        self.assertEqual(FoodProposal.objects.get(pk=pid).status, "failed")
        self.assertNotIn("private", response.content.decode())

    def test_outer_failure_rolls_back_food_and_lifecycle_then_retry_once(self):
        pid = self.proposal()
        with patch.object(state, "_append", side_effect=state.StateError("synthetic_conflict")):
            self.assertEqual(self.decide(pid).status_code, 409)
        self.assertFalse(FoodItem.objects.exists())
        self.assertEqual(FoodProposal.objects.get(pk=pid).status, "pending")
        self.assertEqual(list(FoodProposal.objects.get(pk=pid).events.values_list("kind", flat=True)), ["created"])
        self.assertEqual(self.decide(pid).status_code, 200)
        self.assertEqual(FoodItem.objects.count(), 1)

    def test_database_failure_after_food_write_rolls_back_and_retry_is_once(self):
        pid = self.proposal()
        original_session = dict(self.client.session)
        def failing(*args):
            FoodItem.objects.create(name="Rolled back synthetic", item_type="ingredient",
                                    nutrition_basis_unit="g")
            raise OperationalError("SECRET synthetic outage")
        with patch.object(state, "execute_food_write_tool", side_effect=failing):
            response = self.decide(pid)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("SECRET", response.content.decode())
        self.assertFalse(FoodItem.objects.exists())
        proposal = FoodProposal.objects.get(pk=pid)
        self.assertEqual(proposal.status, "pending")
        self.assertEqual(list(proposal.events.values_list("kind", flat=True)), ["created"])
        self.assertFalse(ToolExecution.objects.filter(proposal=proposal, status="succeeded").exists())
        self.assertEqual(Conversation.objects.get(pk=self.id).version, 1)
        self.assertEqual(dict(self.client.session), original_session)
        self.assertEqual(self.decide(pid).status_code, 200)
        self.assertEqual(self.decide(pid).status_code, 200)
        self.assertEqual(FoodItem.objects.count(), 1)
        self.assertEqual(ToolExecution.objects.filter(proposal=proposal, status="succeeded").count(), 1)

    def test_provider_errors_release_own_lease_and_redact(self):
        for exc in (OllamaConnectionError("private"), OllamaTimeoutError("private"),
                    OllamaResponseError("private"), OllamaHTTPError("private"), ValueError("private")):
            with self.subTest(exc=type(exc).__name__):
                self.transport.return_value.chat_messages.side_effect = exc
                response = self.send()
                self.assertEqual(response.status_code, 502)
                self.assertNotIn("private", response.content.decode())
                self.assertIsNone(Conversation.objects.get(pk=self.id).lease)
                self.assertFalse(ConversationMessage.objects.exists())
                self.assertNotIn("assistant_active_turn", self.client.session)

    def test_safe_output_omits_prompt_thinking_arguments_and_transport(self):
        session = self.client.session
        session["assistant_configuration"] = {"model":"synthetic", "prompt":"PRIVATE CUSTOM PROMPT"}
        session.save()
        self.transport.return_value.chat_messages.return_value = OllamaChatResponse(
            content="Synthetic answer", thinking="PRIVATE TRACE", tool_calls=[],
        )
        response = self.send()
        for marker in ("PRIVATE", "fingerprint", "adoption_key", "configuration", "arguments", "thinking"):
            self.assertNotIn(marker, response.content.decode())
        self.assertEqual(ConversationMessage.objects.count(), 2)

    def test_strict_arguments_and_unknown_proposal(self):
        for data in ({"message":"x", "version":True, "request_id":str(uuid.uuid4())},
                     {"message":"x", "version":0, "request_id":"../private"},
                     {"message":"x", "version":0, "request_id":str(uuid.uuid4()), "approval":True}):
            self.assertEqual(self.post("send", data, conversation_id=self.id).status_code, 400)
        response = self.client.post(self.url("conversations"), data='{"title":"one","title":"two"}',
                                    content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.decide(uuid.uuid4()).status_code, 404)
        self.transport.assert_not_called()

    def threaded(self, fn):
        outcomes, errors = [], []
        def execute():
            close_old_connections()
            try:
                client = Client()
                client.cookies[settings.SESSION_COOKIE_NAME] = self.second.cookies[settings.SESSION_COOKIE_NAME].value
                outcomes.append(fn(client))
            except Exception as exc:
                errors.append(exc)
            finally:
                close_old_connections()
        thread = threading.Thread(target=execute)
        thread.start()
        return thread, outcomes, errors

    def test_concurrent_confirmation_across_sessions_is_fenced(self):
        pid = self.proposal()
        self.permission(self.second)
        barrier = threading.Barrier(2)
        original = state.decide
        def synchronized(*args, **kwargs):
            barrier.wait(timeout=10)
            return original(*args, **kwargs)
        with patch.object(state, "decide", side_effect=synchronized):
            thread, outcomes, errors = self.threaded(lambda client:self.decide(pid, client=client).status_code)
            response = self.decide(pid)
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertIn(response.status_code, (200, 409))
        self.assertEqual(len(outcomes), 1)
        self.assertIn(outcomes[0], (200, 409))
        self.assertEqual(FoodItem.objects.count(), 1)
        self.assertEqual(FoodProposal.objects.get(pk=pid).events.filter(kind="approved").count(), 1)

    def delayed_turn(self, change):
        entered, release = threading.Event(), threading.Event()
        def delayed(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(10))
            return {"content":"STALE RESULT", "tools_used":[], "pending_action":None}
        with patch.object(state, "run_assistant_turn", side_effect=delayed):
            thread, outcomes, errors = self.threaded(lambda client:self.send(client=client))
            self.assertTrue(entered.wait(10))
            try:
                change()
            finally:
                release.set()
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(outcomes[0].status_code, 409, outcomes[0].content)
        self.assertFalse(ConversationMessage.objects.filter(content="STALE RESULT").exists())

    def test_interrupt_and_newer_turn_cannot_be_overwritten(self):
        def change():
            self.assertEqual(self.send().status_code, 409)
            self.assertEqual(self.post("interrupt", {"version":0}, conversation_id=self.id).status_code, 200)
            with patch.object(state, "run_assistant_turn", return_value={"content":"NEW RESULT", "tools_used":[]}):
                self.assertEqual(self.send(version=1).status_code, 200)
        self.delayed_turn(change)
        self.assertEqual(Conversation.objects.get(pk=self.id).version, 2)
        self.assertEqual(ConversationMessage.objects.filter(content="NEW RESULT").count(), 1)

    def test_permission_change_in_origin_session_fences_result(self):
        def change():
            session = self.second.session
            session["assistant_permissions"] = {"read_enabled":False}
            session.pop("assistant_active_turn", None)
            session.save()
        self.delayed_turn(change)

    def test_legacy_reset_in_origin_session_fences_result(self):
        def change():
            response = self.second.post(reverse("assistant_new_conversation"))
            self.assertEqual(response.status_code, 200)
        self.delayed_turn(change)

    def test_configuration_change_in_origin_session_fences_result(self):
        def change():
            session = self.second.session
            session["assistant_configuration"] = {"model":"new", "prompt":"synthetic"}
            session.save()
        self.delayed_turn(change)

    def test_expired_result_cannot_append_even_without_replacement(self):
        def change():
            Conversation.objects.filter(pk=self.id).update(lease_expires_at=timezone.now()-timedelta(seconds=1))
        self.delayed_turn(change)

    def test_stale_proposal_can_be_rejected_not_approved(self):
        pid = self.proposal()
        self.assertEqual(self.post("interrupt", {"version":1}, conversation_id=self.id).status_code, 200)
        self.assertEqual(self.decide(pid, version=2).status_code, 409)
        self.assertEqual(self.decide(pid, approve=False, version=2).status_code, 200)
        self.assertFalse(FoodItem.objects.exists())

    def test_failed_send_retry_same_id_does_not_call_provider_again(self):
        request_id = uuid.uuid4()
        self.transport.return_value.chat_messages.side_effect = OllamaTimeoutError("Synthetic timeout")
        self.assertEqual(self.send(request_id=request_id).status_code, 502)
        self.assertEqual(self.send(request_id=request_id, client=self.second).status_code, 409)
        self.assertEqual(self.transport.return_value.chat_messages.call_count, 1)

    def test_confirmed_terminal_failures_allow_explicit_new_request(self):
        for exc, outcome in ((OllamaTimeoutError("private"), "provider_failed"),
                             (RuntimeError("private"), "turn_failed")):
            with self.subTest(outcome=outcome):
                self.id = self.post("conversations", {}).json()["data"]["id"]
                request_id = uuid.uuid4()
                with patch.object(state, "run_assistant_turn", side_effect=exc):
                    response = self.send(request_id=request_id)
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json()["error"]["code"], outcome)
                self.assertIs(response.json()["error"]["terminal"], True)
                turn = ConversationTurn.objects.get(conversation_id=self.id)
                self.assertEqual((turn.status, turn.outcome), ("failed", outcome))
                polled = self.poll(request_id)
                self.assertEqual(polled.json()["data"]["failure_code"], outcome)
                self.assertNotIn("private", polled.content.decode())
                retry = self.send(request_id=request_id)
                self.assertEqual((retry.status_code, retry.json()["error"]["code"]),
                                 (409, "request_failed"))
                self.assertEqual(self.send(request_id=uuid.uuid4()).status_code, 200)
                self.assertEqual(ConversationTurn.objects.filter(conversation_id=self.id).count(), 2)
                self.assertEqual(ConversationMessage.objects.filter(conversation_id=self.id).count(), 2)

    def test_failure_after_lost_lease_is_not_claimed_terminal(self):
        for exc, outcome in ((OllamaTimeoutError("private"), "provider_failed"),
                             (RuntimeError("private"), "turn_failed")):
            with self.subTest(outcome=outcome):
                self.id = self.post("conversations", {}).json()["data"]["id"]
                client = Client()
                client.force_login(self.owner)
                request_id = uuid.uuid4()
                def fail_after_replacement(*args, **kwargs):
                    Conversation.objects.filter(pk=self.id).update(
                        lease=uuid.uuid4(), lease_expires_at=timezone.now() + timedelta(minutes=10),
                    )
                    raise exc
                with patch.object(state, "run_assistant_turn", side_effect=fail_after_replacement):
                    response = self.send(request_id=request_id, client=client)
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json()["error"]["code"], outcome)
                self.assertNotIn("terminal", response.json()["error"])
                self.assertEqual(ConversationTurn.objects.get(request_id=request_id).status, "running")
                retry = self.send(request_id=request_id, client=client)
                self.assertEqual((retry.status_code, retry.json()["error"]["code"]),
                                 (409, "request_running"))

    def test_terminal_failure_survives_session_cleanup_conflicts(self):
        original_release = state._release
        for error in (SessionConflict(), SessionUnavailable()):
            with self.subTest(error=type(error).__name__):
                self.id = self.post("conversations", {}).json()["data"]["id"]
                client = Client()
                client.force_login(self.owner)
                def release_with_conflict(*args, **kwargs):
                    with patch.object(state, "_session", side_effect=error):
                        return original_release(*args, **kwargs)
                with patch.object(state, "_release", side_effect=release_with_conflict):
                    with patch.object(state, "run_assistant_turn", side_effect=OllamaTimeoutError("private")):
                        response = self.send(client=client)
                self.assertEqual(response.status_code, 502)
                self.assertIs(response.json()["error"]["terminal"], True)
                self.assertEqual(ConversationTurn.objects.get(conversation_id=self.id).status, "failed")

    def test_release_conflict_before_commit_is_not_claimed_terminal(self):
        for error in (SessionConflict(), SessionUnavailable()):
            with self.subTest(error=type(error).__name__):
                self.id = self.post("conversations", {}).json()["data"]["id"]
                client = Client()
                client.force_login(self.owner)
                with patch.object(state, "_release", side_effect=error):
                    with patch.object(state, "run_assistant_turn", side_effect=OllamaTimeoutError("private")):
                        response = self.send(client=client)
                self.assertEqual(response.status_code, 502)
                self.assertNotIn("terminal", response.json()["error"])
                self.assertEqual(ConversationTurn.objects.get(conversation_id=self.id).status, "running")

    def test_failure_after_already_completed_turn_is_not_claimed_terminal(self):
        request_id = uuid.uuid4()
        def finish_then_fail(*args, **kwargs):
            turn = ConversationTurn.objects.get(request_id=request_id)
            reply = ConversationMessage.objects.create(
                conversation_id=self.id, sequence=1, role="assistant", content="Synthetic completed",
            )
            ConversationTurn.objects.filter(pk=turn.pk).update(status="succeeded", reply=reply)
            Conversation.objects.filter(pk=self.id).update(
                lease=None, lease_expires_at=None, version=1,
            )
            raise OllamaTimeoutError("private")
        with patch.object(state, "run_assistant_turn", side_effect=finish_then_fail):
            response = self.send(request_id=request_id)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("terminal", response.json()["error"])
        retry = self.send(request_id=request_id)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["data"]["answer"], "Synthetic completed")
        self.assertEqual(ConversationTurn.objects.filter(conversation_id=self.id).count(), 1)

    def test_failure_release_or_terminal_lookup_database_error_is_ambiguous(self):
        for method in ("_release", "_failure_is_terminal"):
            with self.subTest(method=method):
                self.id = self.post("conversations", {}).json()["data"]["id"]
                client = Client()
                client.force_login(self.owner)
                with patch.object(state, method, side_effect=OperationalError("private database")):
                    with patch.object(state, "run_assistant_turn", side_effect=OllamaTimeoutError("private")):
                        response = self.send(client=client)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("terminal", response.json()["error"])
                self.assertNotIn("private", response.content.decode())

    def test_lost_success_response_same_request_does_not_duplicate_turn(self):
        request_id = uuid.uuid4()
        self.assertEqual(self.send(request_id=request_id).status_code, 200)
        retry = self.send(request_id=request_id, client=self.second)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(ConversationTurn.objects.filter(conversation_id=self.id).count(), 1)
        self.assertEqual(ConversationMessage.objects.filter(conversation_id=self.id).count(), 2)
        self.assertEqual(self.transport.return_value.chat_messages.call_count, 1)

    def test_malformed_and_unavailable_tools_record_safe_failures(self):
        self.transport.return_value.chat_messages.side_effect = [
            OllamaChatResponse(content="", thinking="", tool_calls=[{"function":{"name":"arbitrary_shell", "arguments":{}}}]),
            OllamaChatResponse(content="No enabled function can do that.", thinking="", tool_calls=[]),
        ]
        self.assertEqual(self.send().status_code, 200)
        execution = ToolExecution.objects.get()
        self.assertEqual(execution.name, "unavailable_tool")
        self.assertEqual(execution.status, "failed")
        self.assertFalse(FoodItem.objects.exists())

    def test_tool_attempts_survive_later_provider_failure(self):
        self.transport.return_value.chat_messages.side_effect = [
            OllamaChatResponse(content="", thinking="", tool_calls=[{"function":{"name":"arbitrary_shell", "arguments":{}}}]),
            OllamaTimeoutError("Private provider failure"),
        ]
        self.assertEqual(self.send().status_code, 502)
        execution = ToolExecution.objects.get()
        self.assertEqual(execution.name, "unavailable_tool")
        self.assertEqual(execution.status, "failed")
        self.assertEqual(execution.turn.status, "failed")
        self.assertFalse(ConversationMessage.objects.exists())

    def test_expired_origin_session_keeps_failure_accounting_and_releases_db_lease(self):
        session_key = self.second.session.session_key
        from django.contrib.sessions.models import Session
        def fail_after_expiry(*args, **kwargs):
            Session.objects.filter(pk=session_key).delete()
            raise OllamaTimeoutError("Synthetic timeout")
        with patch.object(state, "run_assistant_turn", side_effect=fail_after_expiry):
            response = self.send(client=self.second)
        self.assertEqual(response.status_code, 502)
        self.assertIsNone(Conversation.objects.get(pk=self.id).lease)
        self.assertEqual(ConversationTurn.objects.get().status, "failed")

    def test_bad_provider_result_releases_and_never_persists(self):
        with patch.object(state, "run_assistant_turn", return_value={"content":"Synthetic", "tools_used":["arbitrary_sql"]}):
            self.assertEqual(self.send().status_code, 502)
        self.assertFalse(ConversationMessage.objects.exists())
        self.assertIsNone(Conversation.objects.get(pk=self.id).lease)

    def test_adoption_concurrent_same_session_is_once(self):
        session = self.second.session
        session["assistant_chat_messages"] = [{"role":"user", "content":"Concurrent legacy"}]
        session.save()
        barrier = threading.Barrier(2)
        original = state.adopt_session
        def synchronized(*args):
            barrier.wait(timeout=10)
            return original(*args)
        with patch.object(state, "adopt_session", side_effect=synchronized):
            thread, outcomes, errors = self.threaded(lambda client:self.post("adopt", {"confirm":True}, client=client))
            response = self.post("adopt", {"confirm":True}, client=self.second)
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertIn(response.status_code, (200, 409))
        self.assertIn(outcomes[0].status_code, (200, 409))
        self.assertEqual(ConversationMessage.objects.count(), 1)
        self.assertEqual(Conversation.objects.exclude(adoption_key=None).count(), 1)

    def test_disabled_owner_fails_closed(self):
        get_user_model().objects.filter(pk=self.owner.pk).update(is_active=False)
        self.assertIn(self.send().status_code, (401, 403))
        self.transport.assert_not_called()

    def test_lease_expiry_replacement_only_own_release(self):
        replacement = uuid.uuid4()
        def change():
            Conversation.objects.filter(pk=self.id).update(
                lease=replacement, lease_expires_at=timezone.now()+timedelta(minutes=10),
            )
        self.delayed_turn(change)
        self.assertEqual(Conversation.objects.get(pk=self.id).lease, replacement)

    def test_restart_expired_lease_can_be_replaced(self):
        old = ConversationTurn.objects.create(conversation_id=self.id, request_id=uuid.uuid4(), version=0)
        Conversation.objects.filter(pk=self.id).update(lease=old.id, lease_expires_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(self.send().status_code, 200)
        old.refresh_from_db()
        self.assertEqual(old.status, "interrupted")

    def test_template_minimal_saved_controls_and_accessible_labels(self):
        page = self.client.get(reverse("assistant_chat"))
        self.assertContains(page, 'aria-label="Saved conversations"')
        self.assertContains(page, 'for="saved-conversation"')
        self.assertContains(page, 'id="saved-conversation-status"')
        self.assertContains(page, "/assistant/api/persistent/conversations/")
