"""Fixed host status probes; no shell, model-supplied paths, or executable input.

Run this trusted module in the bounded, scrubbed gateway subprocess. It is not
an execution sandbox for untrusted code; that separate role belongs to Podman.
"""
from __future__ import annotations

import csv
import ctypes as C
from datetime import datetime, timezone
import io
import os
from pathlib import Path
import sys

from .policy_engine import DIAGNOSTICS

_MIB = 1024 * 1024


def _proc(path):
    # Paths are constants selected by the trusted implementation, never input.
    with open(path, encoding="ascii") as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError("Diagnostic input too large")
    return data


def _memory():
    fields = {}
    for line in _proc("/proc/meminfo").splitlines():
        key, _, value = line.partition(":")
        words = value.split()
        if len(words) == 2 and words[1] == "kB":
            fields[key] = int(words[0]) // 1024
    total, available = fields["MemTotal"], fields["MemAvailable"]
    if not 0 <= available <= total:
        raise ValueError("Invalid memory totals")
    cache = sum(fields.get(key, 0) for key in ("Buffers", "Cached", "SReclaimable"))
    return ("              total        used        free      shared  buff/cache   available\n"
            f"Mem: {total} {total-available} {fields['MemFree']} {fields.get('Shmem', 0)} {cache} {available}")


def _disk():
    stat = os.statvfs("/")
    size, used, avail = (stat.f_blocks * stat.f_frsize,
                         (stat.f_blocks - stat.f_bfree) * stat.f_frsize,
                         stat.f_bavail * stat.f_frsize)
    percent = (used * 100 + used + avail - 1) // (used + avail) if used + avail else 0
    def gib(n):
        return f"{n / (1024 ** 3):.1f}GiB"
    return f"Filesystem Size Used Avail Use% Mounted on\nroot {gib(size)} {gib(used)} {gib(avail)} {percent}% /"


class _Memory(C.Structure):
    _fields_ = [("total", C.c_ulonglong), ("free", C.c_ulonglong), ("used", C.c_ulonglong)]


class _Utilization(C.Structure):
    _fields_ = [("gpu", C.c_uint), ("memory", C.c_uint)]


def _gpu():
    # Use the system driver library, not a path supplied by chat or environment.
    candidates = ("/usr/lib/libnvidia-ml.so.1", "/usr/lib64/libnvidia-ml.so.1",
                  "/usr/lib/x86_64-linux-gnu/libnvidia-ml.so.1", "/usr/lib/aarch64-linux-gnu/libnvidia-ml.so.1")
    library = next((path for path in candidates if Path(path).is_file()), None)
    if library is None:
        raise OSError("NVIDIA driver library unavailable")
    nvml = C.CDLL(library)
    def function(name, *signature):
        fn = getattr(nvml, name)
        fn.argtypes, fn.restype = signature, C.c_int
        return fn
    def checked(fn, *args):
        if fn(*args) != 0:
            raise OSError("NVML query failed")
    init = function("nvmlInit_v2")
    shutdown = function("nvmlShutdown")
    count_fn = function("nvmlDeviceGetCount_v2", C.POINTER(C.c_uint))
    handle_fn = function("nvmlDeviceGetHandleByIndex_v2", C.c_uint, C.POINTER(C.c_void_p))
    name_fn = function("nvmlDeviceGetName", C.c_void_p, C.POINTER(C.c_char), C.c_uint)
    memory_fn = function("nvmlDeviceGetMemoryInfo", C.c_void_p, C.POINTER(_Memory))
    util_fn = function("nvmlDeviceGetUtilizationRates", C.c_void_p, C.POINTER(_Utilization))
    temp_fn = function("nvmlDeviceGetTemperature", C.c_void_p, C.c_uint, C.POINTER(C.c_uint))
    checked(init)
    try:
        count = C.c_uint()
        checked(count_fn, C.byref(count))
        if not 1 <= count.value <= 16:
            raise OSError("Unsupported GPU count")
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["name", "memory.total [MiB]", "memory.used [MiB]", "utilization.gpu [%]", "temperature.gpu"])
        for index in range(count.value):
            handle, name, mem, util, temp = C.c_void_p(), C.create_string_buffer(96), _Memory(), _Utilization(), C.c_uint()
            checked(handle_fn, index, C.byref(handle))
            checked(name_fn, handle, name, C.sizeof(name))
            checked(memory_fn, handle, C.byref(mem))
            checked(util_fn, handle, C.byref(util))
            checked(temp_fn, handle, 0, C.byref(temp))  # NVML_TEMPERATURE_GPU
            writer.writerow([name.value.decode("ascii", "replace"), f"{mem.total // _MIB} MiB",
                             f"{mem.used // _MIB} MiB", f"{util.gpu} %", temp.value])
        return output.getvalue().rstrip("\n")
    finally:
        shutdown()


def read_diagnostic(name):
    if name not in DIAGNOSTICS:
        raise ValueError("Unregistered diagnostic")
    if name == "system_name":
        return os.uname().sysname
    if name == "utc_time":
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if name == "cpu_load":
        return _proc("/proc/loadavg").strip()
    if name == "memory_usage":
        return _memory()
    if name == "disk_usage":
        return _disk()
    if name == "gpu_usage":
        return _gpu()
    raise ValueError("Unregistered diagnostic")


def main():
    try:
        if len(sys.argv) != 2:
            raise ValueError("Expected one registered operation name")
        print(read_diagnostic(sys.argv[1]))
        return 0
    except (OSError, ValueError, KeyError, AttributeError, UnicodeError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
