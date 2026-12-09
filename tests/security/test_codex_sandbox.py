"""Unit and live bubblewrap/seccomp acceptance tests for ``codex_sandbox``."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest

from services.tool_gateway.codex_sandbox import (
    DEFAULT_HELPER_PATH,
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    EXIT_CODE_OUTPUT_LIMIT,
    EXIT_CODE_TIMEOUT,
    HELPER_BASENAME,
    MAX_OUTPUT_BYTES,
    MAX_TIMEOUT_SECONDS,
    CodexSandboxConfig,
    CodexSandboxRunner,
    SandboxConfigurationError,
    SandboxPolicyError,
    build_permission_profile,
    compute_file_sha256,
    scrubbed_environment,
    validate_working_dir,
    validate_writable_root,
    validate_writable_roots,
    verify_helper,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _locate_live_helper() -> Path | None:
    candidates = []
    override = os.getenv("ANGELA_TEST_SANDBOX_HELPER_BIN", "").strip()
    if override:
        candidates.append(Path(override))
    candidates.extend(
        [
            DEFAULT_HELPER_PATH,
            REPO_ROOT / "third_party/codex/codex-rs/target/release" / HELPER_BASENAME,
            Path("/tmp/sandbox-test/workdir") / HELPER_BASENAME,
        ]
    )
    for candidate in candidates:
        if candidate.is_file() and not candidate.is_symlink() and os.access(candidate, os.X_OK):
            return candidate
    return None


class TestCodexSandboxPolicyAndVerification(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="angela-sbx-unit-")
        self.base = Path(self._tmp.name)
        self.ws = self.base / "workspace"
        self.ws.mkdir(mode=0o700)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_fake_helper(self, directory: Path, name: str = HELPER_BASENAME, mode: int = 0o755) -> tuple[Path, str]:
        directory.mkdir(parents=True, exist_ok=True)
        helper = directory / name
        helper.write_bytes(b"#!/bin/sh\nexit 0\n")
        os.chmod(helper, mode)
        return helper, compute_file_sha256(helper)

    def test_validate_writable_root_accepts_operator_directory_and_deduplicates(self) -> None:
        roots = validate_writable_roots([self.ws, str(self.ws)])
        self.assertEqual(roots, (self.ws,))

    def test_validate_writable_root_rejects_unsafe_paths(self) -> None:
        home = Path.home().resolve()
        hidden = self.base / ".secret"
        hidden.mkdir()
        nested_hidden = self.ws / ".hidden_sub"
        nested_hidden.mkdir()
        symlink_dir = self.base / "link_ws"
        symlink_dir.symlink_to(self.ws)
        under_symlink = symlink_dir / "child"
        (self.ws / "child").mkdir()
        regular_file = self.ws / "file.txt"
        regular_file.write_text("hi", encoding="utf-8")

        bad_paths = [
            "",
            "relative/path",
            str(self.ws) + "/../workspace",
            "/",
            "/tmp",
            "/etc",
            "/usr",
            "/usr/local",
            str(home),
            str(home.parent),
            str(hidden),
            str(nested_hidden),
            str(symlink_dir),
            str(under_symlink),
            str(regular_file),
            str(self.base / "does-not-exist"),
            str(self.ws) + "\x00bad",
        ]
        for bad in bad_paths:
            with self.subTest(bad=bad):
                with self.assertRaises(SandboxPolicyError):
                    validate_writable_root(bad)

        with self.assertRaises(SandboxPolicyError):
            validate_writable_roots([])

        with self.assertRaises(SandboxPolicyError):
            validate_writable_root(self.ws, expected_uid=os.getuid() + 1)

    def test_validate_working_dir_enforces_containment(self) -> None:
        sub = self.ws / "sub"
        sub.mkdir()
        other = self.base / "other"
        other.mkdir()
        hidden_sub = self.ws / ".hidden"
        hidden_sub.mkdir()
        link_sub = self.ws / "link"
        link_sub.symlink_to(sub)

        self.assertEqual(validate_working_dir(None, (self.ws,)), self.ws)
        self.assertEqual(validate_working_dir(sub, (self.ws,)), sub)

        for bad in (other, hidden_sub, link_sub, Path("relative")):
            with self.subTest(bad=bad):
                with self.assertRaises(SandboxPolicyError):
                    validate_working_dir(bad, (self.ws,))

    def test_verify_helper_fails_closed_on_strict_defaults(self) -> None:
        helper_dir = self.base / "bin"
        helper, digest = self._make_fake_helper(helper_dir)

        # Production default require_root_helper=True must reject non-root helper.
        if os.getuid() != 0:
            with self.assertRaises(SandboxConfigurationError):
                verify_helper(helper, expected_sha256=digest)

        # Missing helper fails closed.
        with self.assertRaises(SandboxConfigurationError):
            verify_helper(helper_dir / "codex-linux-sandbox-missing", expected_sha256=digest, require_root_helper=False)

        # Wrong basename fails closed.
        wrong_name, wrong_digest = self._make_fake_helper(helper_dir, name="not-sandbox")
        with self.assertRaises(SandboxConfigurationError):
            verify_helper(wrong_name, expected_sha256=wrong_digest, require_root_helper=False)

        # Symlink helper fails closed.
        sym_dir = self.base / "symbin"
        sym_dir.mkdir()
        sym = sym_dir / HELPER_BASENAME
        sym.symlink_to(helper)
        with self.assertRaises(SandboxConfigurationError):
            verify_helper(sym, expected_sha256=digest, require_root_helper=False)

        # Group/world writable helper fails closed.
        writable_dir = self.base / "wbin"
        w_helper, w_digest = self._make_fake_helper(writable_dir, mode=0o775)
        with self.assertRaises(SandboxConfigurationError):
            verify_helper(w_helper, expected_sha256=w_digest, require_root_helper=False)

        # Missing SHA-256 pin fails closed.
        with self.assertRaises(SandboxConfigurationError):
            verify_helper(helper, expected_sha256=None, require_root_helper=False)

        # Malformed or mismatched SHA-256 pin fails closed.
        with self.assertRaises(SandboxConfigurationError):
            verify_helper(helper, expected_sha256="not-a-hash", require_root_helper=False)
        with self.assertRaises(SandboxConfigurationError):
            verify_helper(helper, expected_sha256="0" * 64, require_root_helper=False)

        # Helper overlapping a writable root fails closed.
        ws_helper, ws_digest = self._make_fake_helper(self.ws)
        with self.assertRaises(SandboxConfigurationError):
            verify_helper(ws_helper, expected_sha256=ws_digest, require_root_helper=False, writable_roots=(self.ws,))

        # Valid dev verification succeeds with explicit SHA-256 or sidecar .sha256 file.
        verified = verify_helper(helper, expected_sha256=digest, require_root_helper=False, writable_roots=(self.ws,))
        self.assertEqual(verified.path, helper)
        self.assertEqual(verified.sha256, digest)

        sidecar = Path(str(helper) + ".sha256")
        sidecar.write_text(f"{digest}  {HELPER_BASENAME}\n", encoding="utf-8")
        os.chmod(sidecar, 0o644)
        verified_from_file = verify_helper(helper, expected_sha256=None, require_root_helper=False, writable_roots=(self.ws,))
        self.assertEqual(verified_from_file.sha256, digest)

    def test_build_permission_profile_three_layer_format_and_recovery_masking(self) -> None:
        nested = self.ws / "sub" / ".angela-recovery"
        nested.mkdir(parents=True)

        profile = build_permission_profile(
            (self.ws,),
            helper_path=Path("/usr/local/lib/angela/codex-linux-sandbox"),
        )
        self.assertEqual(profile["type"], "managed")
        self.assertEqual(profile["network"], "restricted")
        fs = profile["file_system"]
        self.assertEqual(fs["type"], "restricted")
        entries = fs["entries"]

        self.assertEqual(
            entries[0],
            {"path": {"type": "special", "value": {"kind": "minimal"}}, "access": "read"},
        )
        self.assertIn(
            {"path": {"type": "path", "path": str(self.ws)}, "access": "write"},
            entries,
        )
        self.assertIn(
            {"path": {"type": "path", "path": str(self.ws / ".angela-recovery")}, "access": "none"},
            entries,
        )
        self.assertIn(
            {"path": {"type": "path", "path": str(nested)}, "access": "none"},
            entries,
        )
        # Helper under /usr is covered by minimal; no extra entry needed.
        self.assertNotIn(
            {"path": {"type": "path", "path": "/usr/local/lib/angela/codex-linux-sandbox"}, "access": "read"},
            entries,
        )

        # Helper outside minimal gets an explicit single-file read-only entry.
        alt_helper = self.base / "bin" / HELPER_BASENAME
        profile_alt = build_permission_profile((self.ws,), helper_path=alt_helper)
        self.assertIn(
            {"path": {"type": "path", "path": str(alt_helper)}, "access": "read"},
            profile_alt["file_system"]["entries"],
        )

    def test_config_from_env_always_enforces_root_helper_and_scrubbed_env(self) -> None:
        cfg = CodexSandboxConfig.from_env()
        self.assertTrue(cfg.require_root_helper)
        self.assertEqual(cfg.default_timeout_seconds, DEFAULT_TIMEOUT_SECONDS)
        self.assertEqual(cfg.default_max_output_bytes, DEFAULT_MAX_OUTPUT_BYTES)

        env = scrubbed_environment()
        self.assertEqual(env["HOME"], "/nonexistent")
        self.assertEqual(set(env.keys()), {"PATH", "LC_ALL", "LANG", "HOME"})

    def test_runner_rejects_invalid_limits_and_argv(self) -> None:
        runner = CodexSandboxRunner(CodexSandboxConfig(require_root_helper=False))
        with self.assertRaises(SandboxPolicyError):
            runner.run([], writable_roots=[self.ws])
        with self.assertRaises(SandboxPolicyError):
            runner.run(["/bin/true"], writable_roots=[self.ws], timeout_seconds=0)
        with self.assertRaises(SandboxPolicyError):
            runner.run(["/bin/true"], writable_roots=[self.ws], timeout_seconds=MAX_TIMEOUT_SECONDS + 1)
        with self.assertRaises(SandboxPolicyError):
            runner.run(["/bin/true"], writable_roots=[self.ws], max_output_bytes=10)
        with self.assertRaises(SandboxPolicyError):
            runner.run(["/bin/true"], writable_roots=[self.ws], max_output_bytes=MAX_OUTPUT_BYTES + 1)

    def test_install_script_verify_fails_closed_when_not_deployed(self) -> None:
        script = REPO_ROOT / "scripts/install_sandbox_helper.sh"
        self.assertTrue(script.is_file())
        proc = subprocess.run(
            [str(script), "--verify", "--install-dir", str(self.base / "uninstalled")],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(proc.returncode, 0)


class TestCodexSandboxLiveAcceptance(unittest.TestCase):
    """End-to-end acceptance tests against the real compiled ``codex-linux-sandbox`` + bwrap."""

    helper_path: Path | None = None
    helper_sha256: str = ""

    @classmethod
    def setUpClass(cls) -> None:
        if shutil.which("bwrap") is None:
            raise unittest.SkipTest("system bwrap is not installed")
        helper = _locate_live_helper()
        if helper is None:
            raise unittest.SkipTest("codex-linux-sandbox binary is not built/available")
        cls.helper_path = helper
        cls.helper_sha256 = compute_file_sha256(helper)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="angela-sbx-live-")
        self.base = Path(self._tmp.name)
        self.ws = self.base / "workspace"
        self.ws.mkdir(mode=0o700)
        self.outside = self.base / "outside_secret"
        self.outside.mkdir(mode=0o700)
        (self.outside / "secret.txt").write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _runner(self, *, no_proc: bool = False) -> CodexSandboxRunner:
        assert self.helper_path is not None
        is_root_installed = os.lstat(self.helper_path).st_uid == 0
        cfg = CodexSandboxConfig(
            helper_path=self.helper_path,
            expected_sha256=self.helper_sha256,
            no_proc=no_proc,
            require_root_helper=is_root_installed,
            default_timeout_seconds=10.0,
            default_max_output_bytes=32 * 1024,
        )
        return CodexSandboxRunner(cfg)

    def test_workspace_scoped_read_write_and_cwd(self) -> None:
        runner = self._runner()
        result = runner.run(
            ["/bin/sh", "-c", "pwd && printf 'hello-sandbox' > note.txt && cat note.txt"],
            writable_roots=[self.ws],
        )
        self.assertEqual(result.exit_code, 0, msg=result.stderr)
        self.assertFalse(result.timed_out)
        self.assertFalse(result.output_truncated)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], str(self.ws))
        self.assertEqual(lines[1], "hello-sandbox")
        self.assertEqual((self.ws / "note.txt").read_text(encoding="utf-8"), "hello-sandbox")

        # Writing to /etc must fail.
        ro_etc = runner.run(
            ["/bin/sh", "-c", "touch /etc/angela-cannot-write 2>&1"],
            writable_roots=[self.ws],
        )
        self.assertNotEqual(ro_etc.exit_code, 0)

        # Undeclared sibling directory must be inaccessible.
        outside_read = runner.run(
            ["/bin/sh", "-c", f"cat {self.outside / 'secret.txt'}"],
            writable_roots=[self.ws],
        )
        self.assertNotEqual(outside_read.exit_code, 0)
        self.assertNotIn("TOP_SECRET_OUTSIDE", outside_read.stdout)

    def test_no_credential_home_or_recovery_access(self) -> None:
        # Place private .angela-recovery snapshots inside the writable root.
        top_rec = self.ws / ".angela-recovery"
        top_rec.mkdir(mode=0o700)
        (top_rec / "deadbeef").write_text("PRIVATE_PRIOR_REVISION", encoding="utf-8")

        sub_rec = self.ws / "sub" / ".angela-recovery"
        sub_rec.mkdir(parents=True, mode=0o700)
        (sub_rec / "cafebabe").write_text("PRIVATE_NESTED_REVISION", encoding="utf-8")

        runner = self._runner()
        home = Path.home().resolve()
        repo_env = REPO_ROOT / ".env"

        probe = (
            f"ls -la {home} 2>&1; "
            f"cat {repo_env} 2>&1; "
            f"cat {top_rec / 'deadbeef'} 2>&1; "
            f"cat {sub_rec / 'cafebabe'} 2>&1; "
            f"echo END"
        )
        result = runner.run(["/bin/sh", "-c", probe], writable_roots=[self.ws])
        self.assertEqual(result.exit_code, 0, msg=result.stderr)
        self.assertNotIn("PRIVATE_PRIOR_REVISION", result.stdout)
        self.assertNotIn("PRIVATE_NESTED_REVISION", result.stdout)
        self.assertIn("Permission denied", result.stdout)
        self.assertIn("No such file or directory", result.stdout)

        # Even when a writable root sits inside $HOME (like tool_workspace),
        # sibling files in $HOME and repo root must remain invisible.
        tool_ws = REPO_ROOT / "tool_workspace"
        if tool_ws.is_dir() and not tool_ws.is_symlink():
            nested_res = runner.run(
                ["/bin/sh", "-c", f"ls -A {home} && test ! -e {repo_env} && echo CLEAN"],
                writable_roots=[tool_ws],
            )
            self.assertEqual(nested_res.exit_code, 0, msg=nested_res.stderr)
            self.assertIn("CLEAN", nested_res.stdout)
            self.assertNotIn(".ssh", nested_res.stdout)
            self.assertNotIn(".bashrc", nested_res.stdout)

    def test_network_restricted_blocks_host_loopback_and_external(self) -> None:
        # Start a local TCP listener on host 127.0.0.1; the sandbox must not reach it.
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        server.listen(1)
        accepted = threading.Event()

        def _accept_loop() -> None:
            server.settimeout(3.0)
            try:
                conn, _ = server.accept()
                accepted.set()
                conn.close()
            except OSError:
                pass

        thread = threading.Thread(target=_accept_loop, daemon=True)
        thread.start()
        try:
            runner = self._runner()
            py_probe = (
                "import socket, sys\n"
                "for host, port in [('127.0.0.1', %d), ('1.1.1.1', 443)]:\n"
                "    s = None\n"
                "    try:\n"
                "        s = socket.socket()\n"
                "        s.settimeout(1.5)\n"
                "        s.connect((host, port))\n"
                "        print('CONNECTED', host, port)\n"
                "        sys.exit(0)\n"
                "    except OSError as e:\n"
                "        print('BLOCKED', host, port, e.errno)\n"
                "    finally:\n"
                "        if s is not None:\n"
                "            s.close()\n"
                "sys.exit(42)\n"
            ) % port
            result = runner.run(["/usr/bin/python3", "-c", py_probe], writable_roots=[self.ws])
            self.assertEqual(result.exit_code, 42, msg=f"stdout={result.stdout!r} stderr={result.stderr!r}")
            self.assertNotIn("CONNECTED", result.stdout)
            self.assertEqual(result.stdout.count("BLOCKED"), 2)
            self.assertFalse(accepted.is_set())
        finally:
            server.close()
            thread.join(timeout=2.0)

    def test_environment_is_scrubbed_and_stdin_stderr_captured(self) -> None:
        old = os.environ.get("ANGELA_TEST_SECRET_TOKEN")
        os.environ["ANGELA_TEST_SECRET_TOKEN"] = "do-not-leak-into-sandbox"
        try:
            runner = self._runner()
            result = runner.run(
                [
                    "/bin/sh",
                    "-c",
                    'printf "HOME=%s TOKEN=%s\\n" "$HOME" "${ANGELA_TEST_SECRET_TOKEN:-unset}"; '
                    'cat; '
                    'printf "err-line\\n" >&2',
                ],
                writable_roots=[self.ws],
                stdin_data=b"from-stdin\n",
            )
        finally:
            if old is None:
                os.environ.pop("ANGELA_TEST_SECRET_TOKEN", None)
            else:
                os.environ["ANGELA_TEST_SECRET_TOKEN"] = old

        self.assertEqual(result.exit_code, 0, msg=result.stderr)
        self.assertIn("HOME=/nonexistent TOKEN=unset", result.stdout)
        self.assertIn("from-stdin", result.stdout)
        self.assertNotIn("do-not-leak-into-sandbox", result.stdout)
        self.assertEqual(result.stderr.strip(), "err-line")

    def test_timeout_terminates_process_group(self) -> None:
        runner = self._runner()
        t0 = time.monotonic()
        result = runner.run(
            ["/bin/sh", "-c", "sleep 15"],
            writable_roots=[self.ws],
            timeout_seconds=1.0,
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(result.timed_out)
        self.assertEqual(result.exit_code, EXIT_CODE_TIMEOUT)
        self.assertLess(elapsed, 5.0)

    def test_output_limit_truncates_and_terminates(self) -> None:
        runner = self._runner()
        limit = 2048
        result = runner.run(
            ["/usr/bin/python3", "-c", "import sys; sys.stdout.write('A' * 200000); sys.stdout.flush()"],
            writable_roots=[self.ws],
            max_output_bytes=limit,
            timeout_seconds=5.0,
        )
        self.assertTrue(result.output_truncated)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.exit_code, EXIT_CODE_OUTPUT_LIMIT)
        total_len = len(result.stdout.encode("utf-8")) + len(result.stderr.encode("utf-8"))
        self.assertLessEqual(total_len, limit)

    def test_proc_default_isolated_and_no_proc_flag(self) -> None:
        host_pid = os.getpid()

        # Default (no_proc=False): /proc is either isolated PID namespace or preflight-skipped.
        default_runner = self._runner(no_proc=False)
        res_default = default_runner.run(
            ["/bin/sh", "-c", f"test ! -d /proc/{host_pid} && echo ISOLATED"],
            writable_roots=[self.ws],
        )
        self.assertEqual(res_default.exit_code, 0, msg=res_default.stderr)
        self.assertIn("ISOLATED", res_default.stdout)

        # Explicit --no-proc: /proc is not mounted.
        no_proc_runner = self._runner(no_proc=True)
        res_no_proc = no_proc_runner.run(
            ["/bin/sh", "-c", "test ! -e /proc/self && echo NO_PROC_OK"],
            writable_roots=[self.ws],
        )
        self.assertEqual(res_no_proc.exit_code, 0, msg=res_no_proc.stderr)
        self.assertIn("NO_PROC_OK", res_no_proc.stdout)


if __name__ == "__main__":
    unittest.main()
