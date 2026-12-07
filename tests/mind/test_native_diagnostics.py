"""Native, fixed host telemetry and the existing rootless container boundary."""
import ctypes as C
import os
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from services.tool_gateway import native_diagnostics as native
from services.tool_gateway.policy_engine import load_policy
from services.tool_gateway.sandbox_manager import IMAGE, invocation
from services.tool_gateway.server import GatewaySession


class NativeDiagnosticsTests(unittest.TestCase):
    def test_native_readonly_fixed_functions(self):
        self.assertEqual(native.read_diagnostic("system_name"), os.uname().sysname)
        self.assertRegex(native.read_diagnostic("utc_time"), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        with patch.object(native, "_proc", return_value="MemTotal: 8192000 kB\nMemFree: 2048000 kB\nMemAvailable: 4096000 kB\n") as reader:
            self.assertIn("Mem: 8000 4000 2000", native.read_diagnostic("memory_usage"))
            reader.assert_called_once_with("/proc/meminfo")
        with patch.object(native, "_proc", return_value="1.00 2.00 3.00 1/10 11\n") as reader:
            self.assertEqual(native.read_diagnostic("cpu_load"), "1.00 2.00 3.00 1/10 11")
            reader.assert_called_once_with("/proc/loadavg")
        self.assertIn("Mounted on", native.read_diagnostic("disk_usage"))
        for value in ("/etc/passwd", "gpu_usage --help", "shell", ""):
            with self.assertRaises(ValueError):
                native.read_diagnostic(value)

    def test_native_gpu_driver_absent_fails_closed(self):
        with patch.object(Path, "is_file", return_value=False), self.assertRaises(OSError):
            native.read_diagnostic("gpu_usage")

    def test_nvml_fixed_queries_and_units(self):
        lib = Mock()
        lib.nvmlInit_v2.return_value = lib.nvmlShutdown.return_value = 0
        def count(value):
            C.cast(value, C.POINTER(C.c_uint)).contents.value = 1
            return 0
        def handle(index, value):
            self.assertEqual(index, 0)
            C.cast(value, C.POINTER(C.c_void_p)).contents.value = 1
            return 0
        def name(handle, buffer, size):
            buffer.value = b"Fixture GPU"
            return 0
        def memory(handle, value):
            mem = C.cast(value, C.POINTER(native._Memory)).contents
            mem.total, mem.used = 24 * 1024 * native._MIB, 2 * 1024 * native._MIB
            return 0
        def utilization(handle, value):
            C.cast(value, C.POINTER(native._Utilization)).contents.gpu = 17
            return 0
        def temperature(handle, sensor, value):
            self.assertEqual(sensor, 0)
            C.cast(value, C.POINTER(C.c_uint)).contents.value = 43
            return 0
        for key, callback in (("nvmlDeviceGetCount_v2", count), ("nvmlDeviceGetHandleByIndex_v2", handle),
                              ("nvmlDeviceGetName", name), ("nvmlDeviceGetMemoryInfo", memory),
                              ("nvmlDeviceGetUtilizationRates", utilization), ("nvmlDeviceGetTemperature", temperature)):
            getattr(lib, key).side_effect = callback
        with patch.object(Path, "is_file", return_value=True), patch.object(C, "CDLL", return_value=lib):
            self.assertIn("Fixture GPU,24576 MiB,2048 MiB,17 %,43", native.read_diagnostic("gpu_usage"))
        lib.nvmlShutdown.assert_called_once()

    def test_podman_existing_fixed_test_operation_only(self):
        cmd = load_policy().command("run_tests", {"path": "test_example.py"})
        argv = invocation(cmd, container_name="angela-fixture").argv
        self.assertEqual(argv[:3], ("/usr/bin/podman", "run", "--rm"))
        self.assertTrue({"--network=none", "--read-only", "--cap-drop=all", "--security-opt=no-new-privileges", "--user=65534:65534", "--pids-limit=32", IMAGE} <= set(argv))
        self.assertFalse(any(value.startswith(("--mount", "--volume", "--device", "--privileged")) for value in argv))
        self.assertEqual(argv[-4:], ("/usr/local/bin/python", "-I", "-B", "/opt/angela/run_tests.py"))
        with self.assertRaises(ValueError):
            invocation(load_policy().command("system_name"))

    @unittest.skipUnless(os.getenv("ANGELA_TEST_PODMAN") == "1", "requires rootless Podman and local image")
    def test_real_rootless_registered_unittest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            workspace.mkdir(mode=0o700)
            (workspace / "test_example.py").write_text(
                "import os, unittest\n"
                "from pathlib import Path\n"
                "class TestExample(unittest.TestCase):\n"
                " def test_simple(self):\n"
                "  self.assertEqual(2 + 3, 5)\n"
                "  self.assertEqual(os.getuid(), 65534)\n"
                "  self.assertEqual(os.getcwd(), '/work')\n"
                "  self.assertEqual({p.name for p in Path('/sys/class/net').iterdir()}, {'lo'})\n"
                "  status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)\n"
                "  self.assertEqual(status['NoNewPrivs'].strip(), '1')\n"
                "  self.assertEqual(int(status['CapEff'], 16), 0)\n"
                "  self.assertEqual(status['Seccomp'].strip(), '2')\n"
            )
            session = GatewaySession(workspace=workspace, audit_path=root / "audit")
            try:
                result = session.request("run_tests", {"path": "test_example.py"})["payload"]
                self.assertEqual((result["status"], result["exit_code"]), ("ok", 0), result)
                self.assertIn("test_simple", result["output"])
                self.assertFalse((workspace / "__pycache__").exists())
            finally:
                session.close()


if __name__ == "__main__":
    unittest.main()
