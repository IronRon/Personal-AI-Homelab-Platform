import json
import ctypes
import io
import subprocess
import threading
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import include, path

from apps.assistant.services.ollama import (
    OllamaConnectionError, OllamaHTTPError, OllamaResponseError, OllamaTimeoutError,
)
from apps.core import monitoring
from apps.core.api import views as core_api_views


core_api_urlpatterns = [
    path("system/monitoring/", core_api_views.system_monitoring, name="system-monitoring"),
    path("system/ollama/", core_api_views.system_ollama, name="system-ollama"),
]
urlpatterns = [
    path("api/v1/", include((core_api_urlpatterns, "api_v1"), namespace="api_v1")),
]


@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME="owner")
class MonitoringAPITests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="owner", password="test")
        self.other = get_user_model().objects.create_user(username="other", password="test")
        self.system = patch("apps.core.api.views.system_cache.get", return_value={"sampled_at": "test"})
        self.ollama = patch("apps.core.api.views.ollama_cache.get", return_value={"sampled_at": "test"})
        self.system_mock = self.system.start()
        self.ollama_mock = self.ollama.start()
        self.addCleanup(self.system.stop)
        self.addCleanup(self.ollama.stop)

    def test_owner_gate_and_methods(self):
        for route in ("/api/v1/system/monitoring/", "/api/v1/system/ollama/"):
            with self.subTest(route=route):
                self.client.logout()
                response = self.client.get(route)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json()["error"]["code"], "not_authenticated")
                self.assertIn("no-store", response["Cache-Control"])
                self.client.force_login(self.other)
                response = self.client.get(route)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["error"]["code"], "permission_denied")
                self.client.force_login(self.owner)
                response = self.client.get(route)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"data": {"sampled_at": "test"}})
                self.assertIn("no-store", response["Cache-Control"])
                for method in ("post", "put", "patch", "delete"):
                    response = getattr(self.client, method)(route)
                    self.assertEqual(response.status_code, 405)
                    self.assertEqual(response.json()["error"]["code"], "method_not_allowed")
                    self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.system_mock.call_count, 1)
        self.assertEqual(self.ollama_mock.call_count, 1)

    def test_owner_serializes_real_snapshot_with_synthetic_probes(self):
        self.client.force_login(self.owner)
        self.system_mock.side_effect = monitoring.SnapshotCache(monitoring.sample_system).get
        with (patch("apps.core.monitoring._memory", return_value=(100, 25)),
              patch("apps.core.monitoring._disk", return_value=(200, 0)),
              patch("apps.core.monitoring._cpu_usage", return_value=0.0),
              patch("apps.core.monitoring._uptime", return_value=12.5),
              patch("apps.core.monitoring._nvidia_gpu", return_value=(None, None, None, None)),
              patch("apps.core.monitoring.os.cpu_count", return_value=4)):
            data = self.client.get("/api/v1/system/monitoring/").json()["data"]
        self.assertTrue(data["sampled_at"].endswith("Z"))
        self.assertEqual(data["cache"]["ttl_seconds"], 10)
        self.assertIsInstance(data["cache"]["age_seconds"], (int, float))
        self.assertEqual(data["cpu"]["utilization"], {"state": "available", "value": 0.0, "unit": "percent"})
        self.assertEqual(data["memory"]["total"], {"state": "available", "value": 100, "unit": "bytes"})
        self.assertEqual(data["disk"]["free"], {"state": "available", "value": 0, "unit": "bytes"})
        self.assertEqual(data["gpu"]["memory_used"], {"state": "unavailable", "value": None, "unit": "bytes"})

    def test_provider_failure_does_not_affect_system_route(self):
        self.client.force_login(self.owner)
        self.ollama_mock.return_value = {"state": "timeout", "models": None, "loaded": "unknown"}
        self.assertEqual(self.client.get("/api/v1/system/ollama/").json()["data"]["state"], "timeout")
        self.assertEqual(self.client.get("/api/v1/system/monitoring/").json()["data"], {"sampled_at": "test"})


class SnapshotTests(SimpleTestCase):
    def test_cache_hit_expiry_and_copy(self):
        ticks = iter([0, 0, 0, 9.5, 9.5, 10, 10, 10])
        samples = []
        def sample():
            samples.append(len(samples))
            return {"nested": {"value": samples[-1]}}
        cache = monitoring.SnapshotCache(sample, ttl=10)
        with patch("apps.core.monitoring.time.monotonic", side_effect=lambda: next(ticks)):
            first = cache.get()
            first["nested"]["value"] = -1
            second = cache.get()
            third = cache.get()
        self.assertEqual(second["nested"]["value"], 0)
        self.assertEqual(second["cache"], {"age_seconds": 9.5, "ttl_seconds": 10})
        self.assertEqual(third["nested"]["value"], 1)
        self.assertTrue(third["sampled_at"].endswith("Z"))
        self.assertEqual(len(samples), 2)

    def test_concurrent_refresh_is_single_flight(self):
        entered, release = threading.Event(), threading.Event()
        calls, results, errors = [], [], []
        def sample():
            calls.append(1)
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test timed out")
            return {"result": "ok"}
        cache = monitoring.SnapshotCache(sample)
        def run():
            try:
                results.append(cache.get())
            except Exception as exc:
                errors.append(exc)
        first = threading.Thread(target=run)
        second = threading.Thread(target=run)
        first.start()
        self.assertTrue(entered.wait(5))
        second.start()
        release.set()
        first.join(5)
        second.join(5)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["sampled_at"], results[1]["sampled_at"])

    def test_failure_snapshot_expires(self):
        outcomes = iter([{"state": "timeout"}, {"state": "empty"}])
        cache = monitoring.SnapshotCache(lambda: next(outcomes), ttl=10)
        with patch("apps.core.monitoring.time.monotonic", side_effect=[0, 0, 0, 10, 10, 10]):
            self.assertEqual(cache.get()["state"], "timeout")
            self.assertEqual(cache.get()["state"], "empty")


class SystemProbeTests(SimpleTestCase):
    def test_database_probe_checks_only_select_one(self):
        with patch("apps.core.monitoring.connection") as connection:
            cursor = connection.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = (1,)
            self.assertEqual(monitoring.database_status(), {"state": "available"})
            cursor.execute.assert_called_once_with("SELECT 1")

    def test_database_probe_sanitizes_backend_failure(self):
        with patch("apps.core.monitoring.connection") as connection:
            connection.cursor.side_effect = DatabaseError("private database path")
            result = monitoring.database_status()
        self.assertEqual(result, {"state": "unavailable"})

    def test_output_types_units_zero_and_no_paths(self):
        with (
            patch("apps.core.monitoring._memory", return_value=(1024, 0)),
            patch("apps.core.monitoring._disk", return_value=(2048, 0)),
            patch("apps.core.monitoring._uptime", return_value=0.0),
            patch("apps.core.monitoring._cpu_usage", return_value=0.0),
            patch("apps.core.monitoring._nvidia_gpu", return_value=(None, None, None, None)),
            patch("apps.core.monitoring.os.cpu_count", return_value=8),
        ):
            data = monitoring.sample_system()
        self.assertEqual(data["uptime"], {"state": "available", "value": 0.0, "unit": "seconds"})
        self.assertEqual(data["cpu"]["logical_count"]["value"], 8)
        self.assertEqual(data["cpu"]["utilization"], {"state": "available", "value": 0.0, "unit": "percent"})
        self.assertEqual(data["memory"]["available"], {"state": "available", "value": 0, "unit": "bytes"})
        self.assertEqual(data["disk"]["free"]["value"], 0)
        self.assertEqual(data["gpu"]["temperature"], {"state": "unavailable", "value": None, "unit": "celsius"})
        self.assertNotIn("/", json.dumps(data))
        self.assertNotIn("\\\\", json.dumps(data))

    def test_unavailable_and_invalid_probes(self):
        with (
            patch("apps.core.monitoring.sys.platform", "linux"),
            patch("apps.core.monitoring._read_linux_file", side_effect=OSError("private/path")),
            patch("apps.core.monitoring.shutil.disk_usage", side_effect=OSError("private/path")),
            patch("apps.core.monitoring._nvidia_gpu", return_value=(None, None, None, None)),
            patch("apps.core.monitoring.os.cpu_count", return_value=None),
        ):
            data = monitoring.sample_system()
        for item in (data["uptime"], data["cpu"]["utilization"], data["cpu"]["logical_count"],
                     data["memory"]["total"], data["disk"]["free"]):
            self.assertEqual(item["state"], "unavailable")
            self.assertIsNone(item["value"])
        self.assertNotIn("private", json.dumps(data))

    def test_linux_fixed_kernel_counters(self):
        files = {
            "/proc/uptime": "12.5 0",
            "/proc/meminfo": "MemTotal: 100 kB\nMemAvailable: 0 kB\n",
        }
        with (patch("apps.core.monitoring.sys.platform", "linux"),
              patch("apps.core.monitoring._read_linux_file", side_effect=files.__getitem__)):
            self.assertEqual(monitoring._uptime(), 12.5)
            self.assertEqual(monitoring._memory(), (102400, 0))

    def test_windows_memory_and_uptime(self):
        with (patch("apps.core.monitoring.sys.platform", "win32"),
              patch("apps.core.monitoring._windows_memory", return_value=(100, 25)),
              patch("apps.core.monitoring._windows_uptime", return_value=0)):
            self.assertEqual(monitoring._memory(), (100, 25))
            self.assertEqual(monitoring._uptime(), 0)

    def test_windows_memory_api_structure(self):
        class Kernel:
            def GlobalMemoryStatusEx(self, pointer):
                status = ctypes.cast(pointer, ctypes.POINTER(monitoring._MemoryStatus)).contents
                self_length = ctypes.sizeof(monitoring._MemoryStatus)
                if status.length != self_length:
                    return 0
                status.total_physical = 1000
                status.available_physical = 250
                return 1
        with patch("apps.core.monitoring._kernel32", return_value=Kernel()):
            self.assertEqual(monitoring._windows_memory(), (1000, 250))

    def test_cpu_delta_and_bad_counters(self):
        with patch("apps.core.monitoring.time.sleep") as sleep:
            for samples, expected in [([(10, 100), (30, 200)], 80.0),
                                      ([(10, 100), (110, 200)], 0.0),
                                      ([(10, 100), (9, 100)], None),
                                      ([(10, 100), (111, 200)], None)]:
                with self.subTest(samples=samples), patch(
                    "apps.core.monitoring._cpu_times", side_effect=samples,
                ):
                    self.assertEqual(monitoring._cpu_usage(), expected)
            sleep.assert_called_with(monitoring.CPU_INTERVAL_SECONDS)

    def test_linux_cpu_counter_parsing(self):
        with (patch("apps.core.monitoring.sys.platform", "linux"),
              patch("apps.core.monitoring._read_linux_file",
                    return_value="cpu 10 2 3 40 5 6 7 8 9 10\n")):
            self.assertEqual(monitoring._cpu_times(), (45, 81))

    def test_windows_cpu_counter_parsing_and_failure(self):
        class Kernel:
            def GetSystemTimes(self, idle, kernel, user):
                for pointer, value in ((idle, 5), (kernel, 20), (user, 30)):
                    ctypes.cast(pointer, ctypes.POINTER(monitoring.wintypes.FILETIME)).contents.dwLowDateTime = value
                return 1
        with (patch("apps.core.monitoring.sys.platform", "win32"),
              patch("apps.core.monitoring._kernel32", return_value=Kernel())):
            self.assertEqual(monitoring._cpu_times(), (5, 50))

    def test_unsupported_platform(self):
        with patch("apps.core.monitoring.sys.platform", "darwin"):
            self.assertEqual(monitoring._memory(), (None, None))
            self.assertIsNone(monitoring._uptime())
            self.assertIsNone(monitoring._cpu_usage())


class NvidiaProbeTests(SimpleTestCase):
    unavailable = (None, None, None, None)

    def setUp(self):
        super().setUp()
        def system_directory(buffer, size):
            buffer.value = r"C:\Windows\System32"
            return len(buffer.value)
        kernel = MagicMock()
        kernel.GetSystemDirectoryW.side_effect = system_directory
        kernel_patch = patch("apps.core.monitoring._kernel32", return_value=kernel)
        file_patch = patch("apps.core.monitoring.os.path.isfile", return_value=True)
        kernel_patch.start()
        file_patch.start()
        self.addCleanup(kernel_patch.stop)
        self.addCleanup(file_patch.stop)

    def process(self, output, returncode=0):
        process = MagicMock()
        process.stdout = io.BytesIO(output)
        process.returncode = returncode
        return process

    def test_windows_success_and_snapshot_units(self):
        process = self.process(b"0, 512, 8192, 45\r\n")
        with (patch("apps.core.monitoring.sys.platform", "win32"),
              patch("apps.core.monitoring.subprocess.Popen", return_value=process) as popen,
              patch("apps.core.monitoring._memory", return_value=(None, None)),
              patch("apps.core.monitoring._disk", return_value=(None, None)),
              patch("apps.core.monitoring._uptime", return_value=None),
              patch("apps.core.monitoring._cpu_usage", return_value=None),
              patch("apps.core.monitoring.os.cpu_count", return_value=None)):
            gpu = monitoring.sample_system()["gpu"]
        self.assertEqual(gpu, {
            "utilization": {"state": "available", "value": 0, "unit": "percent"},
            "memory_used": {"state": "available", "value": 512 * 1024 * 1024, "unit": "bytes"},
            "memory_total": {"state": "available", "value": 8192 * 1024 * 1024, "unit": "bytes"},
            "temperature": {"state": "available", "value": 45, "unit": "celsius"},
        })
        popen.assert_called_once_with(
            [r"C:\Windows\System32\nvidia-smi.exe", "--id=0",
             "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        process.wait.assert_called_once_with(timeout=monitoring.GPU_TIMEOUT_SECONDS)

    def test_missing_trusted_executable_is_unavailable_without_launching(self):
        with (patch("apps.core.monitoring.sys.platform", "win32"),
              patch("apps.core.monitoring.os.path.isfile", return_value=False) as isfile,
              patch("apps.core.monitoring.subprocess.Popen") as popen):
            self.assertEqual(monitoring._nvidia_gpu(), self.unavailable)
        isfile.assert_called_once_with(r"C:\Windows\System32\nvidia-smi.exe")
        popen.assert_not_called()

    def test_invalid_system_directory_is_unavailable_without_launching(self):
        for directory, length in (("relative", 8), (r"\\server\share", 14),
                                  (r"C:\Windows\System32", 0),
                                  (r"C:\Windows\System32", 32768)):
            with self.subTest(directory=directory, length=length):
                def system_directory(buffer, size):
                    buffer.value = directory
                    return length
                kernel = MagicMock()
                kernel.GetSystemDirectoryW.side_effect = system_directory
                with (patch("apps.core.monitoring.sys.platform", "win32"),
                      patch("apps.core.monitoring._kernel32", return_value=kernel),
                      patch("apps.core.monitoring.subprocess.Popen") as popen):
                    self.assertEqual(monitoring._nvidia_gpu(), self.unavailable)
                popen.assert_not_called()

    def test_invalid_or_oversized_output_is_unavailable(self):
        for output in (
            b"101, 1, 2, 30", b"1, 3, 2, 30", b"1, 0, 0, 30",
            b"1, 0, 1048577, 30", b"1, 0, 2, 151",
            b"-1, 0, 2, 30", b"1.0, 0, 2, 30", b"N/A, 0, 2, 30",
            b"1, 0, 2, 30\n1, 0, 2, 30", b"\xff", b"x" * 257,
        ):
            with (self.subTest(output=output),
                  patch("apps.core.monitoring.sys.platform", "win32"),
                  patch("apps.core.monitoring.subprocess.Popen", return_value=self.process(output))):
                self.assertEqual(monitoring._nvidia_gpu(), self.unavailable)

    def test_missing_failed_and_unsupported_probe(self):
        with (patch("apps.core.monitoring.sys.platform", "linux"),
              patch("apps.core.monitoring.subprocess.Popen") as popen):
            self.assertEqual(monitoring._nvidia_gpu(), self.unavailable)
            popen.assert_not_called()
        with (patch("apps.core.monitoring.sys.platform", "win32"),
              patch("apps.core.monitoring.subprocess.Popen", side_effect=OSError("private path"))):
            self.assertEqual(monitoring._nvidia_gpu(), self.unavailable)
        with (patch("apps.core.monitoring.sys.platform", "win32"),
              patch("apps.core.monitoring.subprocess.Popen",
                    return_value=self.process(b"1, 0, 2, 30", returncode=1))):
            self.assertEqual(monitoring._nvidia_gpu(), self.unavailable)

    def test_timeout_kills_process_and_hides_error(self):
        process = self.process(b"private output")
        process.wait.side_effect = [subprocess.TimeoutExpired("private path", 2), 0]
        with (patch("apps.core.monitoring.sys.platform", "win32"),
              patch("apps.core.monitoring.subprocess.Popen", return_value=process)):
            result = monitoring._nvidia_gpu()
        self.assertEqual(result, self.unavailable)
        process.kill.assert_called_once_with()
        self.assertNotIn("private", json.dumps(result))


@override_settings(OLLAMA_TIMEOUT_SECONDS=120, OLLAMA_BASE_URL="http://localhost:11434", OLLAMA_MODEL="test")
class OllamaProbeTests(SimpleTestCase):
    def test_installed_empty_and_failures(self):
        cases = [
            (["alpha:latest"], None, "installed", ["alpha:latest"]),
            ([], None, "empty", []),
            (None, OllamaConnectionError("private"), "unavailable", None),
            (None, OllamaTimeoutError("private"), "timeout", None),
            (None, OllamaHTTPError("private"), "provider_error", None),
            (None, OllamaResponseError("private"), "provider_error", None),
            (None, ValueError("private"), "provider_error", None),
        ]
        for result, error, state, models in cases:
            with self.subTest(state=state), patch("apps.core.monitoring.OllamaService") as provider:
                provider.return_value.list_installed_models.side_effect = error
                provider.return_value.list_installed_models.return_value = result
                provider.return_value.list_running_models.side_effect = OllamaHTTPError("private")
                data = monitoring.sample_ollama()
                self.assertEqual(data, {"state": state, "models": models, "loaded": "unknown"})
                provider.assert_called_once_with(timeout=3)
                self.assertNotIn("private", json.dumps(data))

    def test_real_parser_rejects_malformed_without_network(self):
        for body in ({"models": "bad"}, {"models": [{"name": "../secret"}]},
                     {"models": [{"name": "C:/private/secret"}]}):
            with self.subTest(body=body), patch(
                "apps.assistant.services.ollama.OllamaService._request_json", return_value=body,
            ):
                self.assertEqual(monitoring.sample_ollama()["state"], "provider_error")

    def test_running_names_empty_and_failures_are_independent(self):
        cases = [
            (["alpha:latest", "library/beta:1"], None, ["alpha:latest", "library/beta:1"]),
            ([], None, []),
            (None, OllamaHTTPError("private unsupported"), "unknown"),
            (None, OllamaConnectionError("private unavailable"), "unknown"),
            (None, OllamaTimeoutError("private timeout"), "unknown"),
            (None, OllamaResponseError("private payload"), "unknown"),
            (None, ValueError("private value"), "unknown"),
        ]
        for names, error, expected in cases:
            with self.subTest(expected=expected), patch("apps.core.monitoring.OllamaService") as provider:
                provider.return_value.list_installed_models.return_value = ["installed:1"]
                provider.return_value.list_running_models.return_value = names
                provider.return_value.list_running_models.side_effect = error
                data = monitoring.sample_ollama()
                self.assertEqual(data, {"state": "installed", "models": ["installed:1"], "loaded": expected})
                self.assertNotIn("private", json.dumps(data))

    def test_running_discovery_survives_installed_failure(self):
        with patch("apps.core.monitoring.OllamaService") as provider:
            provider.return_value.list_installed_models.side_effect = OllamaTimeoutError("private")
            provider.return_value.list_running_models.return_value = ["running:1"]
            self.assertEqual(monitoring.sample_ollama(), {
                "state": "timeout", "models": None, "loaded": ["running:1"],
            })

    def test_running_parser_returns_names_only_without_network(self):
        def response(path, payload, fields):
            if path == "/api/tags":
                return {"models": []}
            return {"models": [{"name": "alpha:1", "details": "private payload"}]}
        with patch("apps.assistant.services.ollama.OllamaService._request_json", side_effect=response):
            data = monitoring.sample_ollama()
        self.assertEqual(data, {"state": "empty", "models": [], "loaded": ["alpha:1"]})
        self.assertNotIn("private", json.dumps(data))

    def test_running_parser_rejects_malformed_without_network(self):
        for body in ({"models": "private"}, {"models": [{"name": "C:/private/model"}]},
                     {"models": [{"name": "alpha"}, {"name": "alpha"}]}):
            def response(path, payload, fields):
                return {"models": []} if path == "/api/tags" else body
            with (self.subTest(body=body),
                  patch("apps.assistant.services.ollama.OllamaService._request_json",
                        side_effect=response)):
                data = monitoring.sample_ollama()
                self.assertEqual(data, {"state": "empty", "models": [], "loaded": "unknown"})
                self.assertNotIn("private", json.dumps(data))
