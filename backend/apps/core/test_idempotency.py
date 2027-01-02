import json
import threading
from decimal import Decimal
from unittest.mock import PropertyMock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db import DatabaseError, IntegrityError, close_old_connections, connection, transaction
from django.http import Http404
from django.http.request import RawPostDataException
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import path
from rest_framework.decorators import api_view
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.core.api.idempotency import idempotent_db_write
from apps.core.models import APIIdempotencyRecord
from apps.video_editor.models import VideoJob, VideoProject


entered = threading.Event()
release = threading.Event()
deny_resource = threading.Event()
HOLDER_TIMEOUT_SECONDS = 60
CONTENDER_BUSY_TIMEOUT_MS = 100


@api_view(["GET"])
def csrf_token(request):
    return Response({"token": get_token(request._request)})


@api_view(["POST", "PATCH"])
def write(request, target="default"):
    if deny_resource.is_set():
        raise PermissionDenied()

    def operation():
        payload = request.data
        if payload.get("mode") == "block":
            entered.set()
            if not release.wait(HOLDER_TIMEOUT_SECONDS):
                raise RuntimeError("synthetic wait timed out")
        user = get_user_model().objects.get(pk=request.user.pk)
        user.first_name += "x"
        user.save(update_fields=["first_name"])
        if payload.get("mode") == "invalid":
            raise ValidationError({"value": ["Invalid."]})
        if payload.get("mode") == "missing_object":
            get_object_or_404(get_user_model(), username="missing-synthetic-user")
        if payload.get("mode") == "http404":
            raise Http404("private missing resource detail")
        if payload.get("mode") == "django_permission":
            raise DjangoPermissionDenied("private authorization detail")
        if payload.get("mode") == "drf_not_found":
            raise NotFound("private missing resource detail")
        if payload.get("mode") == "drf_permission":
            raise PermissionDenied("private authorization detail")
        if payload.get("mode") == "returned_error":
            return Response({"error": "invalid"}, status=400)
        if payload.get("mode") == "exception":
            raise RuntimeError("private message")
        if payload.get("mode") == "database":
            raise DatabaseError("private database path")
        if payload.get("mode") == "integrity":
            get_user_model().objects.create_user(username="owner", password="test")
        if payload.get("mode") == "commit_integrity":
            APIIdempotencyRecord.objects.create(
                owner_id=999999999, key_digest="orphan", fingerprint="synthetic",
            )
        result = Response({"data": {"value": Decimal("12.34"), "target": target}}, status=201)
        result["Location"] = ("https://private.example/" if payload.get("mode") == "unsafe_header"
                              else "/api/v1/test/1/")
        result["ETag"] = '"version-1"'
        return result
    return idempotent_db_write(request, operation)


def job_diagnostic(job_id):
    """Replace with a synthetic diagnostic in transaction tests."""


@api_view(["POST"])
def write_job(request):
    def operation():
        payload = request.data
        job = VideoJob.objects.using("default").create(
            project_id=payload["project"], job_type=VideoJob.TRANSCRIBE,
        )

        def emit():
            try:
                job_diagnostic(job.pk)
            except Exception:
                pass

        transaction.on_commit(emit, using="default", robust=True)
        if payload.get("rollback"):
            return Response({"error": "synthetic failure"}, status=400)
        return Response({"data": {"job_id": job.pk, "status": job.status}}, status=201)

    return idempotent_db_write(request, operation)


urlpatterns = [
    path("api/v1/test/csrf/", csrf_token),
    path("api/v1/test/write/", write),
    path("api/v1/test/write/<str:target>/", write),
    path("api/v1/test/job/", write_job),
]


@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME="owner")
class IdempotencyAPITests(TestCase):
    def setUp(self):
        deny_resource.clear()
        self.owner = get_user_model().objects.create_user(username="owner", password="test")
        self.other = get_user_model().objects.create_user(username="other", password="test")
        self.client.force_login(self.owner)

    def send(self, payload='{"value":1}', key="operation-1", url="/api/v1/test/write/", client=None):
        return (client or self.client).post(
            url, data=payload, content_type="application/json", HTTP_IDEMPOTENCY_KEY=key,
        )

    def test_replay_survives_lost_response_and_separate_owner_session(self):
        first = self.send()
        second_client = Client()
        second_client.force_login(self.owner)
        replay = self.send(client=second_client)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(first.content, replay.content)
        self.assertEqual(replay.json(), {"data": {"value": 12.34, "target": "default"}})
        self.assertEqual(replay["Location"], "/api/v1/test/1/")
        self.assertEqual(replay["ETag"], '"version-1"')
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.first_name, "x")
        record = APIIdempotencyRecord.objects.get()
        self.assertNotIn('{"value":1}', record.fingerprint)
        self.assertNotEqual(record.key_digest, "operation-1")

    def test_conflicts_include_body_route_method_query_and_content_type(self):
        self.assertEqual(self.send().status_code, 201)
        cases = [
            self.send(payload='{"value":2}'),
            self.send(url="/api/v1/test/write/other/"),
            self.send(url="/api/v1/test/write/?a=1"),
            self.client.patch("/api/v1/test/write/", data='{"value":1}',
                              content_type="application/json", HTTP_IDEMPOTENCY_KEY="operation-1"),
            self.client.post("/api/v1/test/write/", data='{"value":1}',
                             content_type="application/json; charset=utf-8",
                             HTTP_IDEMPOTENCY_KEY="operation-1"),
            self.client.post("/api/v1/test/write/", data='{"value":1}',
                             content_type="application/json", HTTP_IF_MATCH='"new-version"',
                             HTTP_IDEMPOTENCY_KEY="operation-1"),
        ]
        for response in cases:
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["error"]["code"], "idempotency_conflict")
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.first_name, "x")

    def test_invalid_key_and_content_type(self):
        for key in ("", "a" * 129, "spaces not allowed", "é"):
            with self.subTest(key=key):
                self.assertEqual(self.send(key=key).status_code, 400)
        response = self.client.post("/api/v1/test/write/", data="a=1",
                                    content_type="application/x-www-form-urlencoded",
                                    HTTP_IDEMPOTENCY_KEY="operation-1")
        self.assertEqual(response.status_code, 415)
        self.assertFalse(APIIdempotencyRecord.objects.exists())

    def test_invalid_or_oversized_json_does_not_claim_key(self):
        response = self.send(payload="{invalid")
        self.assertEqual(response.status_code, 400)
        response = self.send(payload='{"value":"' + ("x" * (1024 * 1024)) + '"}')
        self.assertEqual(response.status_code, 413)
        self.assertFalse(APIIdempotencyRecord.objects.exists())

    def test_key_scope_is_owner_not_session(self):
        self.assertEqual(self.send().status_code, 201)
        self.client.force_login(self.other)
        with override_settings(HOMELAB_OWNER_USERNAME="other"):
            self.assertEqual(self.send().status_code, 201)
        self.assertEqual(APIIdempotencyRecord.objects.count(), 2)

    def test_authentication_authorization_and_csrf_precede_replay(self):
        self.assertEqual(self.send().status_code, 201)
        self.client.logout()
        self.assertEqual(self.send().status_code, 401)
        self.client.force_login(self.other)
        self.assertEqual(self.send().status_code, 403)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        self.assertEqual(self.send(client=client).status_code, 403)
        token = client.get("/api/v1/test/csrf/").json()["token"]
        replay = client.post("/api/v1/test/write/", data='{"value":1}',
                             content_type="application/json", HTTP_IDEMPOTENCY_KEY="operation-1",
                             HTTP_X_CSRFTOKEN=token)
        self.assertEqual(replay.status_code, 201)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.first_name, "x")

    def test_resource_authorization_occurs_again_before_replay(self):
        self.assertEqual(self.send().status_code, 201)
        deny_resource.set()
        try:
            response = self.send()
        finally:
            deny_resource.clear()
        self.assertEqual(response.status_code, 403)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.first_name, "x")

    def test_failure_after_mutation_rolls_back_claim_and_change(self):
        for mode, status in (("invalid", 400), ("returned_error", 400),
                             ("exception", 500), ("database", 503), ("unsafe_header", 500)):
            with self.subTest(mode=mode):
                response = self.send(json.dumps({"mode": mode}))
                self.assertEqual(response.status_code, status)
                self.assertNotIn(b"private", response.content)
                self.assertFalse(APIIdempotencyRecord.objects.exists())
                self.owner.refresh_from_db()
                self.assertEqual(self.owner.first_name, "")
        self.assertEqual(self.send().status_code, 201)

    def test_database_outage_is_not_reported_as_contention(self):
        with patch("apps.core.api.idempotency.APIIdempotencyRecord.objects") as objects, \
                self.assertLogs("apps.core.api.idempotency", level="ERROR") as logs:
            objects.using.side_effect = DatabaseError("private")
            response = self.send()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "database_unavailable")
        self.assertEqual(response["Retry-After"], "1")
        self.assertEqual(logs.output, [
            "ERROR:apps.core.api.idempotency:Idempotent database write failed unexpectedly.",
        ])

    def test_unexpected_exceptions_are_logged_without_private_details(self):
        with self.assertLogs("apps.core.api.idempotency", level="ERROR") as logs:
            response = self.send(json.dumps({"mode": "exception", "secret": "private payload"}))
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["error"]["code"], "operation_failed")
        self.assertEqual(logs.output, [
            "ERROR:apps.core.api.idempotency:Idempotent database write failed unexpectedly.",
        ])
        self.assertIsNone(logs.records[0].exc_info)
        self.assertFalse(APIIdempotencyRecord.objects.exists())

    def test_consumed_request_body_is_logged_without_private_details(self):
        with patch("django.http.request.HttpRequest.body", new_callable=PropertyMock) as body:
            body.side_effect = RawPostDataException("private body")
            with self.assertLogs("apps.core.api.idempotency", level="ERROR") as logs:
                response = self.send()
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["error"]["code"], "operation_failed")
        self.assertEqual(logs.output, [
            "ERROR:apps.core.api.idempotency:Idempotent database write failed unexpectedly.",
        ])
        self.assertFalse(APIIdempotencyRecord.objects.exists())

    def test_real_constraint_violation_rolls_back_and_is_not_retryable(self):
        with self.assertLogs("apps.core.api.idempotency", level="WARNING") as logs:
            response = self.send(json.dumps({"mode": "integrity"}))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "integrity_conflict")
        self.assertNotIn("Retry-After", response)
        self.assertEqual(logs.output, [
            "WARNING:apps.core.api.idempotency:Idempotent database write violated a database constraint.",
        ])
        self.assertNotIn("owner", response.content.decode())
        self.assertFalse(APIIdempotencyRecord.objects.exists())
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.first_name, "")
        self.assertEqual(self.send().status_code, 201)

    def test_claim_integrity_error_without_existing_record_is_not_a_replay(self):
        with patch("apps.core.api.idempotency.APIIdempotencyRecord.objects") as objects:
            objects.using.return_value.create.side_effect = IntegrityError("private detail")
            objects.using.return_value.filter.return_value.first.return_value = None
            with self.assertLogs("apps.core.api.idempotency", level="WARNING") as logs:
                response = self.send()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "integrity_conflict")
        self.assertNotIn("Retry-After", response)
        self.assertNotIn("private", response.content.decode())
        self.assertNotIn("private", str(logs.output))
        self.assertFalse(APIIdempotencyRecord.objects.exists())
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.first_name, "")


@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME="owner")
class IdempotencyConcurrencyTests(TransactionTestCase):
    def test_job_diagnostic_failure_commit_rollback_and_replay(self):
        owner = get_user_model().objects.create_user(username="owner", password="test")
        project = VideoProject.objects.create(name="synthetic project")
        client = Client()
        client.force_login(owner)
        observations = []

        def failing_diagnostic(job_id):
            observations.append((
                connection.in_atomic_block,
                list(VideoJob.objects.values_list("pk", "status")),
                list(APIIdempotencyRecord.objects.values_list("status_code", "response_body")),
            ))
            raise RuntimeError("private diagnostic detail")

        def send(payload):
            return client.post(
                "/api/v1/test/job/", data=json.dumps(payload),
                content_type="application/json", HTTP_IDEMPOTENCY_KEY="synthetic-job",
            )

        with patch(f"{__name__}.job_diagnostic", side_effect=failing_diagnostic) as diagnostic:
            failed = send({"project": str(project.pk), "rollback": True})
            self.assertEqual(failed.status_code, 400)
            self.assertFalse(connection.in_atomic_block)
            self.assertFalse(VideoJob.objects.exists())
            self.assertFalse(APIIdempotencyRecord.objects.exists())
            diagnostic.assert_not_called()

            payload = {"project": str(project.pk)}
            first = send(payload)
            self.assertEqual(first.status_code, 201)
            self.assertFalse(connection.in_atomic_block)
            job = VideoJob.objects.get()
            receipt = APIIdempotencyRecord.objects.get()
            self.assertEqual(first.json(), {"data": {"job_id": job.pk, "status": VideoJob.QUEUED}})
            self.assertEqual(observations, [(
                False, [(job.pk, VideoJob.QUEUED)], [(201, first.content.decode())],
            )])
            self.assertEqual(receipt.response_body, first.content.decode())
            replay = send(payload)
            self.assertEqual(replay.status_code, first.status_code)
            self.assertEqual(replay.content, first.content)
            self.assertEqual(VideoJob.objects.count(), 1)
            self.assertEqual(APIIdempotencyRecord.objects.count(), 1)
            diagnostic.assert_called_once_with(job.pk)

    def test_framework_exceptions_roll_back_and_allow_same_key_retry(self):
        owner = get_user_model().objects.create_user(
            username="owner", password="test", first_name="original",
        )
        client = Client()
        client.force_login(owner)
        cases = (
            ("missing_object", 404, "not_found", "The requested resource was not found.", {}),
            ("http404", 404, "not_found", "The requested resource was not found.", {}),
            ("django_permission", 403, "permission_denied", "Permission denied.", {}),
            ("drf_not_found", 404, "not_found", "The requested resource was not found.", {}),
            ("drf_permission", 403, "permission_denied", "Permission denied.", {}),
            ("invalid", 400, "validation_error", "The request was invalid.", {"value": ["Invalid."]}),
        )
        for mode, status, code, message, fields in cases:
            with self.subTest(mode=mode):
                original_name = owner.first_name
                original_claims = APIIdempotencyRecord.objects.count()
                key = f"framework-{mode}"
                response = client.post(
                    "/api/v1/test/write/", data=json.dumps({"mode": mode}),
                    content_type="application/json", HTTP_IDEMPOTENCY_KEY=key,
                )
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json(), {
                    "error": {"code": code, "message": message, "fields": fields},
                })
                self.assertNotIn(b"private", response.content)
                self.assertNotIn(b"missing-synthetic-user", response.content)
                self.assertFalse(connection.in_atomic_block)
                owner.refresh_from_db()
                self.assertEqual(owner.first_name, original_name)
                self.assertEqual(APIIdempotencyRecord.objects.count(), original_claims)

                retry = client.post(
                    "/api/v1/test/write/", data='{"value":1}',
                    content_type="application/json", HTTP_IDEMPOTENCY_KEY=key,
                )
                replay = client.post(
                    "/api/v1/test/write/", data='{"value":1}',
                    content_type="application/json", HTTP_IDEMPOTENCY_KEY=key,
                )
                self.assertEqual(retry.status_code, 201)
                self.assertEqual(replay.status_code, 201)
                self.assertEqual(replay.content, retry.content)
                owner.refresh_from_db()
                self.assertEqual(owner.first_name, original_name + "x")
                self.assertEqual(APIIdempotencyRecord.objects.count(), original_claims + 1)

    @skipUnlessDBFeature("can_defer_constraint_checks")
    def test_commit_constraint_failure_never_returns_success(self):
        owner = get_user_model().objects.create_user(username="owner", password="test")
        client = Client()
        client.force_login(owner)
        with self.assertLogs("apps.core.api.idempotency", level="WARNING"):
            response = client.post(
                "/api/v1/test/write/", data='{"mode":"commit_integrity"}',
                content_type="application/json", HTTP_IDEMPOTENCY_KEY="commit-failure",
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "integrity_conflict")
        self.assertFalse(APIIdempotencyRecord.objects.exists())
        owner.refresh_from_db()
        self.assertEqual(owner.first_name, "")

    def test_success_commits_before_return_and_replays_on_new_connection(self):
        owner = get_user_model().objects.create_user(username="owner", password="test")
        client = Client()
        client.force_login(owner)
        first = client.post("/api/v1/test/write/", data='{"value":1}', content_type="application/json",
                            HTTP_IDEMPOTENCY_KEY="committed")
        self.assertEqual(first.status_code, 201)
        self.assertFalse(connection.in_atomic_block)
        observed, errors = [], []

        def observe():
            try:
                observed.append((
                    APIIdempotencyRecord.objects.count(),
                    get_user_model().objects.get(pk=owner.pk).first_name,
                ))
            except Exception as exc:
                errors.append(exc)
            finally:
                close_old_connections()

        thread = threading.Thread(target=observe)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(observed, [(1, "x")])
        replay = client.post("/api/v1/test/write/", data='{"value":1}', content_type="application/json",
                             HTTP_IDEMPOTENCY_KEY="committed")
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(replay.content, first.content)
        owner.refresh_from_db()
        self.assertEqual(owner.first_name, "x")

    def test_nested_transaction_is_rejected_before_claim_or_mutation(self):
        owner = get_user_model().objects.create_user(username="owner", password="test")
        client = Client()
        client.force_login(owner)
        with transaction.atomic():
            response = client.post("/api/v1/test/write/", data='{"value":1}',
                                   content_type="application/json", HTTP_IDEMPOTENCY_KEY="nested")
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()["error"]["code"], "transaction_not_durable")
            self.assertFalse(APIIdempotencyRecord.objects.exists())
            owner.refresh_from_db()
            self.assertEqual(owner.first_name, "")
            transaction.set_rollback(True)
        self.assertFalse(APIIdempotencyRecord.objects.exists())
        retry = client.post("/api/v1/test/write/", data='{"value":1}',
                            content_type="application/json", HTTP_IDEMPOTENCY_KEY="nested")
        self.assertEqual(retry.status_code, 201)
        owner.refresh_from_db()
        self.assertEqual(owner.first_name, "x")

    def test_manually_disabled_autocommit_is_rejected(self):
        owner = get_user_model().objects.create_user(username="owner", password="test")
        client = Client()
        client.force_login(owner)
        transaction.set_autocommit(False)
        try:
            response = client.post("/api/v1/test/write/", data='{"value":1}',
                                   content_type="application/json", HTTP_IDEMPOTENCY_KEY="manual")
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()["error"]["code"], "transaction_not_durable")
            self.assertFalse(APIIdempotencyRecord.objects.exists())
        finally:
            transaction.rollback()
            transaction.set_autocommit(True)
        owner.refresh_from_db()
        self.assertEqual(owner.first_name, "")

    def test_simultaneous_same_key_returns_busy_then_replays(self):
        if connection.vendor != "sqlite":
            self.skipTest("SQLite-specific lock contention test")
        owner = get_user_model().objects.create_user(username="owner", password="test")
        first, second = Client(), Client()
        first.force_login(owner)
        second.force_login(owner)
        same_session = Client()
        same_session.cookies = first.cookies.copy()
        entered.clear()
        release.clear()
        outcomes = []
        errors = []

        def run_first():
            try:
                outcomes.append(first.post(
                    "/api/v1/test/write/", data='{"mode":"block"}', content_type="application/json",
                    HTTP_IDEMPOTENCY_KEY="parallel",
                ))
            except Exception as exc:
                errors.append(exc)
            finally:
                close_old_connections()

        # Restrict the timeout on this test's contender connection only.
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA busy_timeout")
            previous_timeout = cursor.fetchone()[0]
            cursor.execute(f"PRAGMA busy_timeout = {CONTENDER_BUSY_TIMEOUT_MS}")
        worker = threading.Thread(target=run_first)
        try:
            worker.start()
            try:
                self.assertTrue(entered.wait(10))
                blocked = second.post(
                    "/api/v1/test/write/", data='{"mode":"block"}', content_type="application/json",
                    HTTP_IDEMPOTENCY_KEY="parallel",
                )
                self.assertEqual(blocked.status_code, 409)
                self.assertEqual(blocked.json()["error"]["code"], "idempotency_busy")
                self.assertEqual(blocked["Retry-After"], "1")
                blocked_same_session = same_session.post(
                    "/api/v1/test/write/", data='{"mode":"different"}', content_type="application/json",
                    HTTP_IDEMPOTENCY_KEY="parallel",
                )
                self.assertEqual(blocked_same_session.status_code, 409)
                self.assertEqual(blocked_same_session.json()["error"]["code"], "idempotency_busy")
                self.assertTrue(worker.is_alive())
                self.assertFalse(release.is_set())
            finally:
                release.set()
                worker.join(10)
        finally:
            with connection.cursor() as cursor:
                cursor.execute(f"PRAGMA busy_timeout = {int(previous_timeout)}")
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(outcomes[0].status_code, 201)
        replay = second.post("/api/v1/test/write/", data='{"mode":"block"}',
                             content_type="application/json", HTTP_IDEMPOTENCY_KEY="parallel")
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(replay.content, outcomes[0].content)
        conflict = same_session.post(
            "/api/v1/test/write/", data='{"mode":"different"}', content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="parallel",
        )
        self.assertEqual(conflict.status_code, 409)
        owner.refresh_from_db()
        self.assertEqual(owner.first_name, "x")
        self.assertEqual(APIIdempotencyRecord.objects.count(), 1)
