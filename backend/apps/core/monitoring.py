"""Bounded, process-local snapshots of host resources and Ollama discovery."""
import copy
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import math
import ntpath
import os
import re
import shutil
import subprocess
import sys
import threading
import time

from django.conf import settings
from django.db import DatabaseError, connection

from apps.assistant.services.ollama import (
    OllamaConnectionError, OllamaHTTPError, OllamaResponseError, OllamaService,
    OllamaTimeoutError,
)


SNAPSHOT_TTL_SECONDS = 10
OLLAMA_TIMEOUT_SECONDS = 3
CPU_INTERVAL_SECONDS = 0.1
GPU_TIMEOUT_SECONDS = 2
GPU_OUTPUT_LIMIT = 256


def database_status():
    """Probe the required database without returning backend error details."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            row = cursor.fetchone()
    except DatabaseError:
        return {"state": "unavailable"}
    return {"state": "available" if row == (1,) else "unavailable"}


class SnapshotCache:
    """Serialize refreshes; age is monotonic time since sampling completed."""

    def __init__(self, sampler, ttl=SNAPSHOT_TTL_SECONDS):
        self.sampler = sampler
        self.ttl = ttl
        self.lock = threading.Lock()
        self.snapshot = None
        self.completed = None

    def get(self):
        with self.lock:
            now = time.monotonic()
            if self.snapshot is None or now - self.completed >= self.ttl:
                data = self.sampler()
                self.snapshot = {
                    "sampled_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    **data,
                }
                self.completed = time.monotonic()
            age = max(0.0, time.monotonic() - self.completed)
            return {
                **copy.deepcopy(self.snapshot),
                "cache": {"age_seconds": round(age, 3), "ttl_seconds": self.ttl},
            }


def metric(value, unit):
    return {"state": "available" if value is not None else "unavailable",
            "value": value, "unit": unit}


def _read_linux_file(path):
    # Only fixed kernel pseudo-files are passed by this module.
    with open(path, encoding="ascii") as stream:
        return stream.read(16384)


def _kernel32():
    return ctypes.WinDLL("kernel32", use_last_error=True)


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.DWORD), ("memory_load", wintypes.DWORD),
        ("total_physical", ctypes.c_ulonglong), ("available_physical", ctypes.c_ulonglong),
        ("total_pagefile", ctypes.c_ulonglong), ("available_pagefile", ctypes.c_ulonglong),
        ("total_virtual", ctypes.c_ulonglong), ("available_virtual", ctypes.c_ulonglong),
        ("available_extended_virtual", ctypes.c_ulonglong),
    ]


def _windows_memory():
    status = _MemoryStatus()
    status.length = ctypes.sizeof(status)
    if not _kernel32().GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx failed")
    return int(status.total_physical), int(status.available_physical)


def _windows_uptime():
    get_tick_count = _kernel32().GetTickCount64
    get_tick_count.restype = ctypes.c_ulonglong
    return get_tick_count() / 1000


def _cpu_times():
    if sys.platform == "win32":
        idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        if not _kernel32().GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            raise OSError("GetSystemTimes failed")
        def ticks(value):
            return (value.dwHighDateTime << 32) | value.dwLowDateTime
        return ticks(idle), ticks(kernel) + ticks(user)
    if sys.platform.startswith("linux"):
        first = _read_linux_file("/proc/stat").splitlines()[0].split()
        if first[0] != "cpu" or len(first) < 5:
            raise ValueError("Invalid CPU counters")
        counters = [int(value) for value in first[1:9]]
        if any(value < 0 for value in counters):
            raise ValueError("Invalid CPU counters")
        return counters[3] + (counters[4] if len(counters) > 4 else 0), sum(counters)
    raise OSError("CPU counters unsupported")


def _cpu_usage():
    try:
        idle1, total1 = _cpu_times()
        time.sleep(CPU_INTERVAL_SECONDS)
        idle2, total2 = _cpu_times()
        total, idle = total2 - total1, idle2 - idle1
        if total <= 0 or idle < 0 or idle > total:
            return None
        return round(100 * (total - idle) / total, 2)
    except (OSError, ValueError, IndexError, UnicodeError):
        return None


def _memory():
    try:
        if sys.platform == "win32":
            total, available = _windows_memory()
        elif sys.platform.startswith("linux"):
            values = {}
            for line in _read_linux_file("/proc/meminfo").splitlines():
                parts = line.split()
                if len(parts) == 3 and parts[0] in ("MemTotal:", "MemAvailable:") and parts[2] == "kB":
                    values[parts[0]] = int(parts[1]) * 1024
            total, available = values["MemTotal:"], values["MemAvailable:"]
        else:
            return None, None
        if total <= 0 or not 0 <= available <= total:
            return None, None
        return total, available
    except (OSError, ValueError, KeyError, UnicodeError):
        return None, None


def _uptime():
    try:
        if sys.platform == "win32":
            value = _windows_uptime()
        elif sys.platform.startswith("linux"):
            value = float(_read_linux_file("/proc/uptime").split()[0])
        else:
            return None
        return round(value, 2) if math.isfinite(value) and value >= 0 else None
    except (OSError, ValueError, IndexError, UnicodeError):
        return None


def _disk():
    try:
        # Root of the server's current drive on Windows; / elsewhere.
        root = os.path.abspath(os.sep)
        usage = shutil.disk_usage(root)
        if usage.total <= 0 or not 0 <= usage.free <= usage.total:
            return None, None
        return int(usage.total), int(usage.free)
    except OSError:
        return None, None


def _nvidia_executable():
    """Resolve only the executable in the native Windows system directory."""
    get_directory = _kernel32().GetSystemDirectoryW
    get_directory.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    get_directory.restype = wintypes.UINT
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_directory(buffer, len(buffer))
    if not length or length >= len(buffer):
        return None
    directory = buffer.value
    drive, _ = ntpath.splitdrive(directory)
    if not re.fullmatch(r"[A-Za-z]:", drive) or not ntpath.isabs(directory):
        return None
    executable = ntpath.join(directory, "nvidia-smi.exe")
    return executable if os.path.isfile(executable) else None


def _nvidia_gpu():
    """Query only GPU 0 on Windows; never return command output or failures."""
    unavailable = (None, None, None, None)
    if sys.platform != "win32":
        return unavailable
    try:
        executable = _nvidia_executable()
        if executable is None:
            return unavailable
        process = subprocess.Popen(
            [
                executable, "--id=0",
                "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return unavailable

    output = []

    def read_output():
        try:
            with process.stdout as stream:
                output.append(stream.read(GPU_OUTPUT_LIMIT + 1))
        except OSError:
            pass

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    try:
        process.wait(timeout=GPU_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
            process.wait(timeout=GPU_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return unavailable
    reader.join(timeout=GPU_TIMEOUT_SECONDS)
    if process.returncode != 0 or reader.is_alive() or not output:
        return unavailable
    raw = output[0]
    if len(raw) > GPU_OUTPUT_LIMIT:
        return unavailable
    try:
        text = raw.decode("ascii")
        if not re.fullmatch(
            r"[ \t]*[0-9]{1,7}[ \t]*,[ \t]*[0-9]{1,7}[ \t]*,"
            r"[ \t]*[0-9]{1,7}[ \t]*,[ \t]*[0-9]{1,7}[ \t]*(?:\r?\n)?",
            text,
        ):
            return unavailable
        utilization, used, total, temperature = (int(value) for value in text.split(","))
        if not (0 <= utilization <= 100 and 0 <= used <= total <= 1_048_576
                and total > 0 and 0 <= temperature <= 150):
            return unavailable
        return utilization, used * 1024 * 1024, total * 1024 * 1024, temperature
    except (UnicodeError, ValueError):
        return unavailable


def sample_system():
    total_ram, available_ram = _memory()
    total_disk, free_disk = _disk()
    gpu_utilization, gpu_used, gpu_total, gpu_temperature = _nvidia_gpu()
    count = os.cpu_count()
    return {
        "uptime": metric(_uptime(), "seconds"),
        "cpu": {
            "logical_count": metric(count if count and count > 0 else None, "count"),
            "utilization": metric(_cpu_usage(), "percent"),
        },
        "memory": {
            "total": metric(total_ram, "bytes"),
            "available": metric(available_ram, "bytes"),
        },
        "disk": {"total": metric(total_disk, "bytes"), "free": metric(free_disk, "bytes")},
        "gpu": {
            "utilization": metric(gpu_utilization, "percent"),
            "memory_used": metric(gpu_used, "bytes"),
            "memory_total": metric(gpu_total, "bytes"),
            "temperature": metric(gpu_temperature, "celsius"),
        },
    }


def sample_ollama():
    loaded = "unknown"
    provider = None
    try:
        timeout = max(1, min(settings.OLLAMA_TIMEOUT_SECONDS, OLLAMA_TIMEOUT_SECONDS))
        provider = OllamaService(timeout=timeout)
        models = provider.list_installed_models()
        # A drive-qualified path can otherwise satisfy the provider's tag grammar.
        if any(ntpath.isabs(name) for name in models):
            raise OllamaResponseError("Invalid model name")
    except OllamaTimeoutError:
        state, models = "timeout", None
    except OllamaConnectionError:
        state, models = "unavailable", None
    except (OllamaHTTPError, OllamaResponseError, ValueError):
        state, models = "provider_error", None
    else:
        state = "installed" if models else "empty"
    # Running discovery is independent of the installed-model list.
    if provider is not None:
        try:
            loaded = provider.list_running_models()
        except (OllamaTimeoutError, OllamaConnectionError, OllamaHTTPError,
                OllamaResponseError, ValueError):
            pass
    return {"state": state, "models": models, "loaded": loaded}


system_cache = SnapshotCache(sample_system)
ollama_cache = SnapshotCache(sample_ollama)
