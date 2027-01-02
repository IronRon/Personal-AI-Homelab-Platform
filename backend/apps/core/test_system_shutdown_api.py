"""Synthetic-only shutdown tests. Every API test replaces the process runner.

Use an isolated test database with real Core migrations. Nothing in this module
invokes Windows controls, providers, media, or the development database.
"""
import hashlib
import json
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError, IntegrityError, close_old_connections, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TransactionTestCase, override_settings
from django.urls import resolve, reverse

from apps.core.api import system_control
from apps.core.models import APIIdempotencyRecord, SystemShutdownRequest

State = SystemShutdownRequest.State
POST_URL = "/api/v1/system/shutdown/"
BODY = '{"confirm":"SHUTDOWN"}'
GET_SYSTEM_DIRECTORY = system_control._windows_system_directory


@override_settings(
    ROOT_URLCONF="config.urls",
    HOMELAB_OWNER_USERNAME="shutdown-owner",
    ALLOWED_HOSTS=["testserver"],
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class SystemShutdownAPITests(TransactionTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("shutdown-owner")
        self.other = get_user_model().objects.create_user("shutdown-other")
        # Patch before making any request: even assertions failing cannot
        # accidentally execute shutdown.exe.
        runner = patch.object(system_control.subprocess, "run", return_value=SimpleNamespace(returncode=0))
        self.runner = runner.start()
        self.addCleanup(runner.stop)
        directory = patch.object(system_control, "_windows_system_directory", return_value=r"C:\Windows\System32")
        self.directory = directory.start()
        self.addCleanup(directory.stop)
        platform = patch.object(system_control.sys, "platform", "win32")
        platform.start()
        self.addCleanup(platform.stop)
        self.client, self.token = self.owner_client()

    def owner_client(self):
        client = Client(enforce_csrf_checks=True, raise_request_exception=False)
        client.force_login(self.owner)
        token = client.get("/api/v1/auth/csrf/").json()["data"]["csrf_token"]
        return client, token

    def post(self, body=BODY, key="synthetic-key", *, client=None, token=None, content_type="application/json"):
        return (client or self.client).post(
            POST_URL, body, content_type=content_type,
            HTTP_IDEMPOTENCY_KEY=key, HTTP_X_CSRFTOKEN=token or self.token,
        )

    def reserve(self, state=State.PENDING, key="synthetic-key", owner=None, body=BODY):
        return SystemShutdownRequest.objects.create(
            owner=owner or self.owner, key_digest=hashlib.sha256(key.encode("ascii")).hexdigest(),
            fingerprint=hashlib.sha256(body.encode("utf-8")).hexdigest(), state=state,
        )

    def status_url(self, record):
        return f"{POST_URL}{record.pk}/"

    def assert_safe(self, response):
        text = response.content.decode("utf-8")
        for secret in ("private", "stderr", "shutdown.exe", "System32", "synthetic-key", "password"):
            self.assertNotIn(secret, text)

    def test_real_routes_and_no_cancellation_route(self):
        self.assertEqual(reverse("api_v1:system-shutdown"), POST_URL)
        operation_id = uuid.uuid4()
        self.assertEqual(
            reverse("api_v1:system-shutdown-status", kwargs={"request_uuid": operation_id}),
            f"{POST_URL}{operation_id}/",
        )
        self.assertEqual(resolve(POST_URL).view_name, "api_v1:system-shutdown")
        self.assertEqual(self.client.get(f"{POST_URL}{operation_id}/cancel/").status_code, 404)
        self.runner.assert_not_called()

    def test_anonymous_nonowner_and_missing_csrf_never_launch(self):
        anonymous = Client(enforce_csrf_checks=True)
        self.assertEqual(self.post(client=anonymous).status_code, 401)
        other = Client(enforce_csrf_checks=True)
        other.force_login(self.other)
        self.assertEqual(self.post(client=other).status_code, 403)
        self.assertEqual(
            self.client.post(POST_URL, BODY, content_type="application/json",
                             HTTP_IDEMPOTENCY_KEY="synthetic-key").status_code,
            403,
        )
        self.assertEqual(
            self.client.post(POST_URL, BODY, content_type="application/json",
                             HTTP_IDEMPOTENCY_KEY="synthetic-key", HTTP_X_CSRFTOKEN=self.token,
                             HTTP_ORIGIN="https://untrusted.invalid").status_code,
            403,
        )
        self.assertFalse(SystemShutdownRequest.objects.exists())
        self.runner.assert_not_called()

    def test_unconfigured_owner_fails_closed(self):
        with override_settings(HOMELAB_OWNER_USERNAME=""):
            self.assertEqual(self.post().status_code, 403)
        self.runner.assert_not_called()

    def test_exact_confirmation_and_no_command_inputs(self):
        bodies = (
            "{}", "[]", "{", "null", '{"confirm":"shutdown"}', '{"confirm":true}',
            '{"confirm":"SHUTDOWN","command":"private"}',
            '{"confirm":"SHUTDOWN","delay":0}',
            '{"confirm":"SHUTDOWN","args":[]}',
            '{"confirm":"SHUTDOWN","executable":"private"}',
            '{"confirm":"SHUTDOWN","confirm":"SHUTDOWN"}',
            '{"confirm":"SHUTDOWN","extra":NaN}',
        )
        for body in bodies:
            with self.subTest(body=body):
                response = self.post(body)
                self.assertEqual(response.status_code, 400)
                self.assert_safe(response)
        self.assertFalse(SystemShutdownRequest.objects.exists())
        self.runner.assert_not_called()

    def test_mandatory_safe_key_grammar(self):
        for key in ("", " ", "bad key", "a" * 129, "private/command", "\u2603"):
            with self.subTest(key=key):
                self.assertEqual(self.post(key=key).status_code, 400)
        self.assertEqual(self.post(key="Az09._~-").status_code, 202)
        self.assertEqual(self.runner.call_count, 1)

    def test_methods_media_type_and_bounded_body(self):
        for method in ("get", "put", "patch", "delete", "head"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(
                    POST_URL, HTTP_X_CSRFTOKEN=self.token,
                )
                self.assertEqual(response.status_code, 405)
        self.assertEqual(self.post(content_type="text/plain").status_code, 415)
        with patch.object(system_control, "parse_object") as parse:
            self.assertEqual(self.post(" " * 8193).status_code, 413)
            self.assertEqual(self.post(BODY + " " * 8193).status_code, 413)
            parse.assert_not_called()
        self.assertFalse(SystemShutdownRequest.objects.exists())
        self.runner.assert_not_called()

    def test_query_parameters_are_not_command_inputs(self):
        response = self.client.post(
            POST_URL + "?command=private", BODY, content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="synthetic-key", HTTP_X_CSRFTOKEN=self.token,
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(SystemShutdownRequest.objects.exists())
        self.assert_safe(response)
        self.runner.assert_not_called()

    def test_nonwindows_is_unsupported_without_reservation_or_runner(self):
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform), patch.object(system_control.sys, "platform", platform):
                response = self.post()
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["error"]["code"], "shutdown_unsupported")
        self.assertFalse(SystemShutdownRequest.objects.exists())
        self.directory.assert_not_called()
        self.runner.assert_not_called()

    def test_fixed_system_executable_args_and_committed_reservation(self):
        def run(command, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            self.assertTrue(connection.get_autocommit())
            self.assertEqual(SystemShutdownRequest.objects.get().state, State.PENDING)
            self.assertEqual(command, [
                r"C:\Windows\System32\shutdown.exe",
                "/s", "/t", "60", "/c", "Homelab owner requested shutdown.",
            ])
            self.assertEqual(kwargs, {
                "shell": False, "stdin": system_control.subprocess.DEVNULL,
                "stdout": system_control.subprocess.DEVNULL,
                "stderr": system_control.subprocess.DEVNULL, "timeout": 5, "check": False,
            })
            return SimpleNamespace(returncode=0)
        self.runner.side_effect = run
        with patch.dict("os.environ", {"SystemRoot": r"C:\private", "PATH": r"C:\private"}):
            response = self.post()
        self.assertEqual(response.status_code, 202)
        record = SystemShutdownRequest.objects.get()
        self.assertIsInstance(record.pk, uuid.UUID)
        self.assertEqual(record.state, State.ACCEPTED)
        self.assertEqual(response.json()["data"]["id"], str(record.pk))
        self.assertIn("completion is not confirmed", response.json()["data"]["message"])
        self.assertEqual(response["Location"], self.status_url(record))
        self.assertIn("no-store", response["Cache-Control"])
        self.assert_safe(response)
        self.assertEqual(record.key_digest, hashlib.sha256(b"synthetic-key").hexdigest())
        self.assertEqual(record.fingerprint, hashlib.sha256(BODY.encode()).hexdigest())

    def test_accepted_replay_same_operation_never_launches_twice(self):
        first = self.post()
        second = self.post()
        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.status_code, 202)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(first["Location"], second["Location"])
        self.assertEqual(self.runner.call_count, 1)
        self.assertEqual(SystemShutdownRequest.objects.count(), 1)

    def test_existing_operation_replays_even_if_host_is_now_unsupported(self):
        first = self.post()
        with patch.object(system_control.sys, "platform", "linux"):
            replay = self.post()
        self.assertEqual(replay.status_code, 202)
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(self.runner.call_count, 1)

    def test_changed_body_with_same_key_conflicts_even_if_invalid(self):
        self.assertEqual(self.post().status_code, 202)
        for body in ('{"confirm":"NO"}', '{"confirm":"SHUTDOWN","delay":0}', '{ "confirm": "SHUTDOWN" }'):
            with self.subTest(body=body):
                response = self.post(body)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()["error"]["code"], "idempotency_conflict")
        self.assertEqual(self.runner.call_count, 1)

    def test_different_key_is_a_distinct_explicit_confirmation(self):
        first = self.post(key="synthetic-first")
        second = self.post(key="synthetic-second")
        self.assertEqual([first.status_code, second.status_code], [202, 202])
        self.assertNotEqual(first.json()["data"]["id"], second.json()["data"]["id"])
        self.assertEqual(self.runner.call_count, 2)

    def test_pending_unknown_and_failed_replays_never_relaunch(self):
        for state, expected in ((State.PENDING, 409), (State.UNKNOWN, 409), (State.FAILED, 503)):
            with self.subTest(state=state):
                key = f"synthetic-{state}"
                record = self.reserve(state, key)
                response = self.post(key=key)
                self.assertEqual(response.status_code, expected)
                self.assertEqual(response.json()["data"]["state"], state)
                self.assertEqual(response.json()["data"]["id"], str(record.pk))
                self.assert_safe(response)
        self.runner.assert_not_called()

    def test_nonzero_command_return_is_failed_not_accepted(self):
        self.runner.return_value = SimpleNamespace(returncode=1, stderr=b"private stderr")
        response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["data"]["state"], State.FAILED)
        self.assertEqual(SystemShutdownRequest.objects.get().state, State.FAILED)
        self.assert_safe(response)
        self.assertEqual(self.post().status_code, 503)
        self.assertEqual(self.runner.call_count, 1)

    def test_definitive_launch_rejection_is_failed_and_sanitized(self):
        for exception in (FileNotFoundError("private path"), PermissionError("private permissions")):
            with self.subTest(exception=type(exception).__name__):
                key = f"synthetic-{type(exception).__name__}"
                self.runner.side_effect = exception
                response = self.post(key=key)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["data"]["state"], State.FAILED)
                self.assert_safe(response)
                calls = self.runner.call_count
                self.assertEqual(self.post(key=key).status_code, 503)
                self.assertEqual(self.runner.call_count, calls)

    def test_timeout_and_uncertain_errors_persist_unknown_without_retry(self):
        exceptions = (
            system_control.subprocess.TimeoutExpired("private command", 5, stderr=b"private stderr"),
            OSError("private process error"),
            RuntimeError("private crash"),
        )
        for index, exception in enumerate(exceptions):
            with self.subTest(exception=type(exception).__name__):
                key = f"synthetic-uncertain-{index}"
                self.runner.side_effect = exception
                response = self.post(key=key)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()["data"]["state"], State.UNKNOWN)
                record = SystemShutdownRequest.objects.get(pk=response.json()["data"]["id"])
                self.assertEqual(record.state, State.UNKNOWN)
                self.assert_safe(response)
                calls = self.runner.call_count
                self.assertEqual(self.post(key=key).status_code, 409)
                self.assertEqual(self.runner.call_count, calls)

    def test_system_directory_resolution_failure_never_runs_process(self):
        self.directory.side_effect = OSError("private directory")
        response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(SystemShutdownRequest.objects.get().state, State.FAILED)
        self.assert_safe(response)
        self.runner.assert_not_called()

    def test_system_directory_comes_from_fixed_windows_api_not_environment(self):
        def get_directory(buffer, capacity):
            self.assertEqual(capacity, 32768)
            buffer.value = r"D:\Windows\System32"
            return len(buffer.value)
        with patch.object(system_control.ctypes, "WinDLL", create=True) as dll:
            dll.return_value.GetSystemDirectoryW.side_effect = get_directory
            self.assertEqual(GET_SYSTEM_DIRECTORY(), r"D:\Windows\System32")
            dll.assert_called_once_with("kernel32", use_last_error=True)
        self.runner.assert_not_called()

    def test_invalid_native_system_directory_is_rejected(self):
        for directory in ("", r"\\private\share", r"relative\System32"):
            with self.subTest(directory=directory), patch.object(
                system_control.ctypes, "WinDLL", create=True,
            ) as dll:
                def get_directory(buffer, capacity):
                    buffer.value = directory
                    return len(directory)
                dll.return_value.GetSystemDirectoryW.side_effect = get_directory
                with self.assertRaises(ValueError):
                    GET_SYSTEM_DIRECTORY()
        self.runner.assert_not_called()

    def test_reservation_db_failure_never_launches(self):
        with patch("django.db.models.query.QuerySet.create", side_effect=DatabaseError("private db")):
            response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertFalse(SystemShutdownRequest.objects.exists())
        self.assert_safe(response)
        self.runner.assert_not_called()
        # A failure before reservation commit leaves no stranded pending row;
        # retrying the exact key can reserve and initiate once.
        self.assertEqual(self.post().status_code, 202)
        self.assertEqual(self.runner.call_count, 1)

    def test_reservation_commit_failure_never_launches(self):
        original_commit = connection.commit
        def fail_commit():
            raise DatabaseError("private commit")
        with patch.object(connection, "commit", side_effect=fail_commit):
            response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertFalse(SystemShutdownRequest.objects.exists())
        self.assert_safe(response)
        self.runner.assert_not_called()
        self.assertEqual(connection.commit, original_commit)

    def test_outer_transaction_fails_closed(self):
        with transaction.atomic():
            response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertFalse(SystemShutdownRequest.objects.exists())
        self.runner.assert_not_called()

    def test_db_failure_after_success_reports_unknown_and_leaves_nonrelaunchable_reservation(self):
        with patch("django.db.models.query.QuerySet.update", side_effect=DatabaseError("private update")):
            response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["data"]["state"], State.UNKNOWN)
        self.assert_safe(response)
        record = SystemShutdownRequest.objects.get()
        self.assertEqual(record.state, State.PENDING)
        self.assertEqual(self.post().status_code, 409)
        self.assertEqual(self.runner.call_count, 1)
        status = self.client.get(self.status_url(record))
        self.assertEqual(status.json()["data"]["state"], State.PENDING)

    def test_lost_final_update_does_not_claim_accepted(self):
        with patch("django.db.models.query.QuerySet.update", return_value=0):
            response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["data"]["state"], State.UNKNOWN)
        self.assertEqual(SystemShutdownRequest.objects.get().state, State.PENDING)
        self.assertEqual(self.post().status_code, 409)
        self.assertEqual(self.runner.call_count, 1)

    def test_status_owner_scope_and_missing_are_safe(self):
        record = self.reserve(State.ACCEPTED)
        status = self.client.get(self.status_url(record))
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["data"]["state"], State.ACCEPTED)
        self.assertIn("completion is not confirmed", status.json()["data"]["message"])
        self.assert_safe(status)
        self.assertEqual(Client().get(self.status_url(record)).status_code, 401)
        other = Client()
        other.force_login(self.other)
        self.assertEqual(other.get(self.status_url(record)).status_code, 403)
        # Rows owned by a different account are indistinguishable from missing.
        foreign = self.reserve(key="synthetic-foreign", owner=self.other)
        missing = self.client.get(f"{POST_URL}{uuid.uuid4()}/")
        inaccessible = self.client.get(self.status_url(foreign))
        self.assertEqual([missing.status_code, inaccessible.status_code], [404, 404])
        self.assertEqual(missing.json(), inaccessible.json())
        self.assertEqual(
            self.client.post(self.status_url(record), "{}", content_type="application/json",
                             HTTP_X_CSRFTOKEN=self.token).status_code,
            405,
        )
        self.runner.assert_not_called()

    def test_status_read_db_failure_is_sanitized(self):
        with patch("django.db.models.query.QuerySet.first", side_effect=DatabaseError("private db")):
            response = self.client.get(f"{POST_URL}{uuid.uuid4()}/")
        self.assertEqual(response.status_code, 503)
        self.assert_safe(response)
        self.runner.assert_not_called()

    def test_concurrent_duplicate_observes_committed_pending_and_only_one_launch(self):
        second_client, second_token = self.owner_client()
        entered, release = threading.Event(), threading.Event()
        responses, errors = [], []
        def run(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            entered.set()
            if not release.wait(10):
                raise RuntimeError("synthetic runner wait expired")
            return SimpleNamespace(returncode=0)
        self.runner.side_effect = run
        def first_request():
            close_old_connections()
            try:
                responses.append(self.post())
            except Exception as exc:
                errors.append(exc)
            finally:
                close_old_connections()
        worker = threading.Thread(target=first_request)
        worker.start()
        try:
            self.assertTrue(entered.wait(10))
            duplicate = self.post(client=second_client, token=second_token)
            self.assertEqual(duplicate.status_code, 409)
            self.assertEqual(duplicate.json()["data"]["state"], State.PENDING)
            self.assertEqual(SystemShutdownRequest.objects.count(), 1)
        finally:
            release.set()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0].status_code, 202)
        replay = self.post(client=second_client, token=second_token)
        self.assertEqual(replay.status_code, 202)
        self.assertEqual(replay.json(), responses[0].json())
        self.assertEqual(self.runner.call_count, 1)

    def test_simultaneous_new_reservations_are_arbitrated_by_database(self):
        second_client, second_token = self.owner_client()
        barrier = threading.Barrier(2)
        contender_finished = threading.Event()
        reserve = system_control._reserve
        responses, errors = [], []
        def run(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            # A simultaneous loser's short read transaction can otherwise lock
            # SQLite during the winner's final update. Test reservation
            # arbitration separately from that documented unresolved outcome.
            if not contender_finished.wait(10):
                raise RuntimeError("synthetic contender wait expired")
            self.assertEqual(SystemShutdownRequest.objects.get().state, State.PENDING)
            return SimpleNamespace(returncode=0)
        self.runner.side_effect = run
        def simultaneous(*args, **kwargs):
            barrier.wait(10)
            return reserve(*args, **kwargs)
        def request(client, token):
            close_old_connections()
            try:
                responses.append(self.post(client=client, token=token))
            except Exception as exc:
                errors.append(exc)
            finally:
                close_old_connections()
                contender_finished.set()
        with patch.object(system_control, "_reserve", side_effect=simultaneous):
            threads = [
                threading.Thread(target=request, args=(self.client, self.token)),
                threading.Thread(target=request, args=(second_client, second_token)),
            ]
            for worker in threads:
                worker.start()
            for worker in threads:
                worker.join(15)
            self.assertTrue(all(not worker.is_alive() for worker in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(responses), 2)
        # SQLite may reject the losing writer as busy instead of serving a
        # replay. This is a non-success without another process invocation.
        self.assertTrue(all(response.status_code in (202, 409, 503) for response in responses))
        self.assertIn(202, [response.status_code for response in responses])
        self.assertEqual(self.runner.call_count, 1)
        self.assertEqual(SystemShutdownRequest.objects.count(), 1)
        self.assertEqual(self.post().status_code, 202)
        self.assertEqual(self.runner.call_count, 1)


class SystemShutdownMigrationTests(TransactionTestCase):
    def test_scratch_migration_round_trip_and_owner_key_constraint(self):
        # Explicitly refuse this schema-changing probe outside an in-memory
        # synthetic database, even if someone invokes this test incorrectly.
        name = str(connection.settings_dict["NAME"])
        self.assertTrue(name == ":memory:" or name.startswith("file:memorydb_"), name)
        owner = get_user_model().objects.create_user("synthetic-migration-owner")
        APIIdempotencyRecord.objects.create(owner=owner, key_digest="a" * 64, fingerprint="b" * 64)
        before = [("core", "0001_api_idempotency_record")]
        after = [("core", "0002_systemshutdownrequest")]
        try:
            MigrationExecutor(connection).migrate(before)
            MigrationExecutor(connection).migrate(after)
            self.assertEqual(APIIdempotencyRecord.objects.count(), 1)
            record = SystemShutdownRequest.objects.create(
                owner=owner, key_digest="c" * 64, fingerprint="d" * 64,
            )
            self.assertEqual(record.state, State.PENDING)
            self.assertIsInstance(record.pk, uuid.UUID)
            with self.assertRaises(IntegrityError), transaction.atomic():
                SystemShutdownRequest.objects.create(
                    owner=owner, key_digest="c" * 64, fingerprint="e" * 64,
                )
            with self.assertRaises(IntegrityError), transaction.atomic():
                SystemShutdownRequest.objects.filter(pk=record.pk).update(state="invalid")
        finally:
            MigrationExecutor(connection).migrate(after)
