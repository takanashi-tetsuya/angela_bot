"""Phase 2 security & acceptance tests: managed proxy, approval modes, Guardian fail-closed review, receipts, and /test_review compatibility."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

from services.tool_gateway.approval_policy import (
    ApprovalMode,
    OperatorApprovalSettings,
    PermanentBoundaryViolation,
    approval_mode_from_env,
    check_permanent_boundaries,
    parse_approval_mode,
)
from services.tool_gateway.codex_guard import ReviewVerdict, review_sandbox_request
from services.tool_gateway.codex_sandbox import (
    DEFAULT_HELPER_PATH,
    HELPER_BASENAME,
    CodexSandboxConfig,
    CodexSandboxRunner,
    compute_file_sha256,
)
from services.tool_gateway.managed_proxy import (
    ManagedAllowlistProxy,
    ProxyPolicyError,
    domain_matches_allowlist,
    validate_allowed_domains,
)
from services.tool_gateway.sandbox_gateway import SandboxGateway
from services.tool_gateway.server import GatewaySession
from services.tool_gateway.task_ledger import transaction

REPO_ROOT = Path(__file__).resolve().parents[2]


def _locate_live_helper() -> Path | None:
    for candidate in (
        DEFAULT_HELPER_PATH,
        REPO_ROOT / "third_party/codex/codex-rs/target/release" / HELPER_BASENAME,
        Path("/tmp/sandbox-test/workdir") / HELPER_BASENAME,
    ):
        if candidate.is_file() and not candidate.is_symlink() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _make_live_runner() -> CodexSandboxRunner:
    helper = _locate_live_helper()
    if helper is None or shutil.which("bwrap") is None:
        raise unittest.SkipTest("codex-linux-sandbox or bwrap not available")
    is_root = os.lstat(helper).st_uid == 0
    return CodexSandboxRunner(
        CodexSandboxConfig(
            helper_path=helper,
            expected_sha256=compute_file_sha256(helper),
            require_root_helper=is_root,
            default_timeout_seconds=10.0,
        )
    )


class _MockUpstreamHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = f"UPSTREAM_OK:{self.path}".encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


def _start_mock_http_server() -> tuple[HTTPServer, int, threading.Thread]:
    server = HTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
    port = int(server.server_port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread


class TestManagedProxyAndNetworkPosture(unittest.TestCase):
    def test_validate_allowed_domains_and_matching(self) -> None:
        domains = validate_allowed_domains(["Docs.Python.Org.", "*.Example.ORG", "docs.python.org"])
        self.assertEqual(domains, ("docs.python.org", "*.example.org"))
        self.assertEqual(validate_allowed_domains([]), ())
        self.assertEqual(validate_allowed_domains(None), ())

        self.assertTrue(domain_matches_allowlist("docs.python.org", domains))
        self.assertTrue(domain_matches_allowlist("sub.example.org", domains))
        self.assertTrue(domain_matches_allowlist("a.b.example.org", domains))
        self.assertFalse(domain_matches_allowlist("example.org", domains))
        self.assertFalse(domain_matches_allowlist("evil-example.org", domains))
        self.assertFalse(domain_matches_allowlist("127.0.0.1", domains))

        bad_entries = [
            ["127.0.0.1"],
            ["1.1.1.1"],
            ["localhost"],
            ["app.localhost"],
            ["*"],
            ["*.org"],
            ["foo.*.example.org"],
            ["https://docs.python.org"],
            ["docs.python.org:443"],
            ["docs.python.org/path"],
            ["bad domain.org"],
            ["singlelabel"],
        ]
        for bad in bad_entries:
            with self.subTest(bad=bad):
                with self.assertRaises(ProxyPolicyError):
                    validate_allowed_domains(bad)

    def test_proxy_blocks_ssrf_non_global_ip_and_disallowed_port(self) -> None:
        # Production default allow_non_global_ips=False must reject loopback/private DNS targets.
        def _ssrf_resolver(host: str, port: int):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        with ManagedAllowlistProxy(["docs.python.org"], resolver=_ssrf_resolver) as proxy:
            # Disallowed port 22 -> 403
            with socket.create_connection((proxy.host, proxy.port), timeout=3) as s:
                s.sendall(b"CONNECT docs.python.org:22 HTTP/1.1\r\nHost: docs.python.org:22\r\n\r\n")
                resp = s.recv(4096)
            self.assertIn(b"403 Forbidden", resp)

            # Allowed domain/port 443 but resolves to 127.0.0.1 -> 403 SSRF block
            with socket.create_connection((proxy.host, proxy.port), timeout=3) as s:
                s.sendall(b"CONNECT docs.python.org:443 HTTP/1.1\r\nHost: docs.python.org:443\r\n\r\n")
                resp = s.recv(4096)
            self.assertIn(b"403 Forbidden", resp)

        summary = proxy.summary()
        self.assertEqual(summary["allowed_count"], 0)
        self.assertEqual(summary["denied_count"], 2)

    def test_empty_allowlist_proxy_denies_all_requests(self) -> None:
        with ManagedAllowlistProxy([]) as proxy:
            with socket.create_connection((proxy.host, proxy.port), timeout=3) as s:
                s.sendall(b"CONNECT docs.python.org:443 HTTP/1.1\r\nHost: docs.python.org:443\r\n\r\n")
                resp = s.recv(4096)
            self.assertIn(b"403 Forbidden", resp)

    def test_live_sandbox_managed_proxy_http_connect_and_direct_block(self) -> None:
        runner = _make_live_runner()
        srv, mock_port, _ = _start_mock_http_server()
        try:
            proxy = ManagedAllowlistProxy(
                ["allowed.example.test"],
                allowed_ports=frozenset({mock_port}),
                resolver=lambda h, p: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))],
                allow_non_global_ips=True,
            )
            with tempfile.TemporaryDirectory(prefix="angela-p2-proxy-") as tmp:
                probe = f"""
import os, socket, urllib.request, urllib.error
from urllib.parse import urlsplit

proxy_url = os.environ["HTTP_PROXY"]
p = urlsplit(proxy_url)

# 1. Plain HTTP via proxy to allowlisted domain -> 200
with urllib.request.urlopen("http://allowed.example.test:{mock_port}/hello", timeout=5) as r:
    print("HTTP_ALLOWED:", r.status, r.read().decode())

# 2. Plain HTTP via proxy to non-allowlisted domain -> 403
try:
    urllib.request.urlopen("http://blocked.example.test:{mock_port}/no", timeout=5)
    print("HTTP_BLOCKED_UNEXPECTED")
except urllib.error.HTTPError as e:
    print("HTTP_BLOCKED:", e.code)

# 3. CONNECT tunnel via proxy to allowlisted domain -> 200 + raw HTTP over tunnel
with socket.create_connection((p.hostname, p.port), timeout=5) as s:
    s.sendall(b"CONNECT allowed.example.test:{mock_port} HTTP/1.1\\r\\nHost: allowed.example.test:{mock_port}\\r\\n\\r\\n")
    head = s.recv(4096)
    assert b"200 Connection Established" in head, head
    s.sendall(b"GET /via-connect HTTP/1.1\\r\\nHost: allowed.example.test\\r\\nConnection: close\\r\\n\\r\\n")
    body = b""
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        body += chunk
    print("CONNECT_ALLOWED:", "UPSTREAM_OK:/via-connect" in body.decode())

# 4. CONNECT tunnel to non-allowlisted domain -> 403
with socket.create_connection((p.hostname, p.port), timeout=5) as s:
    s.sendall(b"CONNECT evil.example.test:{mock_port} HTTP/1.1\\r\\nHost: evil.example.test:{mock_port}\\r\\n\\r\\n")
    resp = s.recv(4096)
    print("CONNECT_BLOCKED:", b"403 Forbidden" in resp)

# 5. Direct TCP to host mock server (bypassing proxy) -> blocked
try:
    s = socket.create_connection(("127.0.0.1", {mock_port}), timeout=2)
    s.close()
    print("DIRECT_HOST_UNEXPECTED")
except OSError:
    print("DIRECT_HOST_BLOCKED: True")

# 6. Direct TCP to external IP -> blocked
try:
    s = socket.create_connection(("1.1.1.1", 443), timeout=2)
    s.close()
    print("DIRECT_EXT_UNEXPECTED")
except OSError:
    print("DIRECT_EXT_BLOCKED: True")
"""
                result = runner.run(
                    ["/usr/bin/python3", "-c", probe],
                    writable_roots=[Path(tmp)],
                    allowed_domains=["allowed.example.test"],
                    managed_proxy=proxy,
                    timeout_seconds=10,
                )
        finally:
            srv.shutdown()
            srv.server_close()

        self.assertEqual(result.exit_code, 0, msg=result.stderr)
        self.assertEqual(result.network_mode, "managed_proxy")
        self.assertEqual(result.allowed_domains, ("allowed.example.test",))
        self.assertIn("HTTP_ALLOWED: 200 UPSTREAM_OK:/hello", result.stdout)
        self.assertIn("HTTP_BLOCKED: 403", result.stdout)
        self.assertIn("CONNECT_ALLOWED: True", result.stdout)
        self.assertIn("CONNECT_BLOCKED: True", result.stdout)
        self.assertIn("DIRECT_HOST_BLOCKED: True", result.stdout)
        self.assertIn("DIRECT_EXT_BLOCKED: True", result.stdout)
        self.assertIsNotNone(result.proxy_summary)
        self.assertEqual(result.proxy_summary["allowed_count"], 2)
        self.assertEqual(result.proxy_summary["denied_count"], 2)
        self.assertEqual(result.proxy_summary["allowed_domains_hit"], ["allowed.example.test"])
        self.assertEqual(
            result.proxy_summary["denied_domains_hit"],
            ["blocked.example.test", "evil.example.test"],
        )


class TestApprovalModesAndPermanentBoundaries(unittest.TestCase):
    def test_parse_approval_mode_and_fail_closed_unknown(self) -> None:
        self.assertEqual(parse_approval_mode(None), ApprovalMode.MANUAL)
        self.assertEqual(parse_approval_mode(""), ApprovalMode.MANUAL)
        self.assertEqual(parse_approval_mode("manual"), ApprovalMode.MANUAL)
        self.assertEqual(parse_approval_mode("auto-review"), ApprovalMode.AUTO_REVIEW)
        self.assertEqual(parse_approval_mode("auto_review"), ApprovalMode.AUTO_REVIEW)
        self.assertEqual(parse_approval_mode("full-access"), ApprovalMode.FULL_ACCESS)
        self.assertEqual(parse_approval_mode("FULL_ACCESS"), ApprovalMode.FULL_ACCESS)

        with self.assertRaises(ValueError):
            parse_approval_mode("yolo")

        with mock.patch.dict(os.environ, {"ANGELA_APPROVAL_MODE": "auto-review"}):
            self.assertEqual(approval_mode_from_env(), ApprovalMode.AUTO_REVIEW)

        settings = OperatorApprovalSettings("manual")
        self.assertEqual(settings.mode, ApprovalMode.MANUAL)
        prev, cur = settings.set_mode("full-access")
        self.assertEqual((prev, cur), (ApprovalMode.MANUAL, ApprovalMode.FULL_ACCESS))

    def test_permanent_boundaries_deny_elevation_sysconfig_and_deletion(self) -> None:
        forbidden = [
            (["sudo", "id"], "privilege_elevation"),
            (["/usr/bin/sudo", "ls"], "privilege_elevation"),
            (["env", "A=1", "sudo", "id"], "privilege_elevation"),
            (["su", "-"], "privilege_elevation"),
            (["pkexec", "id"], "privilege_elevation"),
            (["chmod", "u+s", "script.sh"], "privilege_elevation"),
            (["chmod", "4755", "script.sh"], "privilege_elevation"),
            (["systemctl", "restart", "sshd"], "system_config"),
            (["sysctl", "-w", "net.ipv4.ip_forward=1"], "system_config"),
            (["mount", "/dev/sda1", "/mnt"], "system_config"),
            (["dd", "if=/dev/zero", "of=/dev/sda"], "system_config"),
            (["rm", "-rf", "a"], "file_deletion"),
            (["/bin/rm", "foo.txt"], "file_deletion"),
            (["rmdir", "empty"], "file_deletion"),
            (["unlink", "foo.txt"], "file_deletion"),
            (["find", ".", "-name", "*.tmp", "-delete"], "file_deletion"),
            (["git", "clean", "-fd"], "file_deletion"),
            (["git", "rm", "foo.txt"], "file_deletion"),
            (["rsync", "--delete", "a/", "b/"], "file_deletion"),
            (["sh", "-c", "echo hi && rm -f note.txt"], "file_deletion"),
            (["bash", "-c", "echo ok; sudo id"], "privilege_elevation"),
            (["python3", "-c", "import os; os.remove('a.txt')"], "file_deletion"),
            (["python3", "-c", "import shutil; shutil.rmtree('sub')"], "file_deletion"),
            (["python3", "-c", "from pathlib import Path; Path('a').unlink()"], "file_deletion"),
        ]
        for argv, expected_category in forbidden:
            with self.subTest(argv=argv):
                with self.assertRaises(PermanentBoundaryViolation) as ctx:
                    check_permanent_boundaries(argv)
                self.assertEqual(ctx.exception.category, expected_category)

        # Safe commands pass permanent boundary checks.
        for safe in (
            ["/bin/echo", "hello"],
            ["/usr/bin/python3", "-c", "print(1 + 2)"],
            ["git", "status"],
            ["chmod", "0644", "note.txt"],
        ):
            check_permanent_boundaries(safe)


class TestGuardianReviewFailClosed(unittest.TestCase):
    def test_review_sandbox_request_isolates_payload_and_fails_closed(self) -> None:
        # 1. Unconfigured local reviewer -> fail_closed_allowed is False.
        @contextmanager
        def _unconfigured():
            yield None

        with mock.patch("services.tool_gateway.local_reviewer.review_endpoint", _unconfigured):
            verdict = review_sandbox_request({"tool": "sandbox_exec", "argv": ["echo", "hi"]})
        self.assertEqual(verdict.outcome, "unconfigured")
        self.assertFalse(verdict.fail_closed_allowed)

        # 2. Foreground busy -> fail_closed_allowed is False without launching Guardian.
        launched = False

        @contextmanager
        def _should_not_launch():
            nonlocal launched
            launched = True
            yield 18080

        with mock.patch("services.tool_gateway.local_reviewer.review_endpoint", _should_not_launch):
            verdict = review_sandbox_request(
                {"tool": "sandbox_exec", "argv": ["echo", "hi"]},
                wait_for_foreground=lambda _budget: False,
            )
        self.assertEqual(verdict.outcome, "unavailable")
        self.assertFalse(verdict.fail_closed_allowed)
        self.assertFalse(launched)

        # 3. Conversation history keys are stripped; on-demand endpoint is entered and exited.
        events: list[str] = []
        captured_payload: dict[str, object] = {}

        @contextmanager
        def _mock_endpoint():
            events.append("enter")
            try:
                yield 18080
            finally:
                events.append("exit")

        def _fake_assess(port, action_payload, *, prompt_prefix, timeout_seconds):
            captured_payload.update(action_payload)
            return ReviewVerdict("allowed", risk_level="low")

        with (
            mock.patch("services.tool_gateway.local_reviewer.review_endpoint", _mock_endpoint),
            mock.patch("services.tool_gateway.codex_guard._assess_payload", _fake_assess),
        ):
            verdict = review_sandbox_request(
                {
                    "tool": "sandbox_exec",
                    "argv": ["echo", "ok"],
                    "writable_roots": ["/tmp/ws"],
                    "allowed_domains": [],
                    "conversation_history": [{"role": "user", "content": "PRIVATE_CHAT"}],
                    "secret_prompt": "LEAK",
                },
                wait_for_foreground=lambda _budget: True,
            )
        self.assertTrue(verdict.fail_closed_allowed)
        self.assertEqual(events, ["enter", "exit"])
        self.assertNotIn("conversation_history", captured_payload)
        self.assertNotIn("secret_prompt", captured_payload)
        self.assertEqual(captured_payload["argv"], ["echo", "ok"])

        # 4. Fault during assessment -> unavailable (fail-closed).
        def _boom(*args, **kwargs):
            raise RuntimeError("guardian crashed")

        with (
            mock.patch("services.tool_gateway.local_reviewer.review_endpoint", _mock_endpoint),
            mock.patch("services.tool_gateway.codex_guard._assess_payload", _boom),
        ):
            verdict = review_sandbox_request({"tool": "sandbox_exec", "argv": ["echo", "ok"]})
        self.assertEqual(verdict.outcome, "unavailable")
        self.assertFalse(verdict.fail_closed_allowed)


class TestSandboxGatewayFlows(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="angela-p2-gw-")
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(mode=0o700)
        self.extra_root = Path(self._tmp.name) / "extra_project"
        self.extra_root.mkdir(mode=0o700)
        self.now = 1_700_000_000.0

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _clock(self) -> float:
        return self.now

    def _gateway(self, *, mode: str = "manual", reviewer=None) -> SandboxGateway:
        return SandboxGateway(
            self.home,
            runner=_make_live_runner(),
            approval_settings=OperatorApprovalSettings(mode),
            reviewer=reviewer,
            clock=self._clock,
        )

    def test_manual_mode_preview_deny_approve_and_audit(self) -> None:
        gw = self._gateway(mode="manual")
        preview = gw.propose("task-1", "exec-1", ["/bin/sh", "-c", "printf 'manual-ok' > out.txt && cat out.txt"])
        self.assertEqual(preview["type"], "tool.approval_requested")
        p = preview["payload"]
        self.assertEqual(p["approval_mode"], "manual")
        self.assertEqual(p["writable_roots"], [str(gw.default_writable_root)])
        self.assertEqual(p["new_writable_roots"], [])
        self.assertEqual(p["allowed_domains"], [])
        self.assertEqual(p["network_mode"], "restricted")

        # User denies exec-1.
        denied = gw.decide("task-1", "exec-1", p["request_id"], False)
        self.assertEqual(denied["type"], "tool.result")
        self.assertEqual(denied["payload"]["status"], "denied")
        self.assertFalse((gw.default_writable_root / "out.txt").exists())

        # User approves exec-2 reading a file whose body must not leak into audit logs.
        (gw.default_writable_root / "secret_body.txt").write_text("PRIVATE_STDOUT_BODY", encoding="utf-8")
        preview2 = gw.propose("task-1", "exec-2", ["/bin/sh", "-c", "printf 'manual-ok' > out.txt && cat secret_body.txt"])
        req_id2 = preview2["payload"]["request_id"]
        result = gw.decide("task-1", "exec-2", req_id2, True)
        self.assertEqual(result["type"], "tool.result")
        rp = result["payload"]
        self.assertEqual(rp["status"], "ok")
        self.assertEqual(rp["exit_code"], 0)
        self.assertEqual(rp["stdout"], "PRIVATE_STDOUT_BODY")
        self.assertEqual(rp["sandbox"]["writable_roots"], [str(gw.default_writable_root)])
        self.assertEqual(rp["sandbox"]["network_mode"], "restricted")
        self.assertEqual((gw.default_writable_root / "out.txt").read_text(encoding="utf-8"), "manual-ok")

        # Idempotent receipt lookup returns the durable result.
        self.assertEqual(gw.receipt("task-1", "exec-2"), result)

        # Audit log records digest, not raw stdout.
        audit_text = (self.home / "logs/tool_gateway.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("PRIVATE_STDOUT_BODY", audit_text)
        self.assertIn(sha256(b"PRIVATE_STDOUT_BODY").hexdigest(), audit_text)
        last_record = json.loads(audit_text.strip().splitlines()[-1])
        self.assertEqual(last_record["action"], "ok")
        self.assertNotIn("output", last_record)
        self.assertEqual(last_record["output_sha256"], sha256(b"PRIVATE_STDOUT_BODY").hexdigest())

    def test_auto_review_mode_allows_on_guardian_allow_and_fails_closed_otherwise(self) -> None:
        # 1. Guardian allows -> runs automatically without human pause.
        seen_payloads: list[dict[str, object]] = []

        def _allow_reviewer(payload):
            seen_payloads.append(payload)
            return ReviewVerdict("allowed", risk_level="low")

        gw = self._gateway(mode="auto-review", reviewer=_allow_reviewer)
        res = gw.propose("task-ar", "exec-allow", ["/bin/echo", "auto-ok"])
        self.assertEqual(res["type"], "tool.result")
        self.assertEqual(res["payload"]["status"], "ok")
        self.assertEqual(res["payload"]["stdout"].strip(), "auto-ok")
        self.assertEqual(res["payload"]["sandbox"]["review_outcome"], "allowed")
        self.assertEqual(len(seen_payloads), 1)
        self.assertEqual(seen_payloads[0]["tool"], "sandbox_exec")

        # 2. Guardian unconfigured / unavailable / denied / exception -> ALL fail-closed DENY.
        for label, bad_reviewer in [
            ("unconfigured", lambda _p: ReviewVerdict("unconfigured")),
            ("unavailable", lambda _p: ReviewVerdict("unavailable")),
            ("denied", lambda _p: ReviewVerdict("denied", risk_level="high")),
            ("exception", lambda _p: (_ for _ in ()).throw(RuntimeError("boom"))),
        ]:
            with self.subTest(label=label):
                gw_fail = self._gateway(mode="auto-review", reviewer=bad_reviewer)
                denied = gw_fail.propose("task-ar", f"exec-{label}", ["/bin/echo", "should-not-run"])
                self.assertEqual(denied["type"], "tool.result")
                self.assertEqual(denied["payload"]["status"], "denied")
                self.assertEqual(denied["payload"]["stdout"], "")

    def test_full_access_and_permanent_boundaries_and_first_time_root_confirmation(self) -> None:
        gw = self._gateway(mode="full-access")

        # Permanent boundary is STILL denied in full-access mode!
        for bad_cmd in (["sudo", "id"], ["rm", "-f", "note.txt"], ["systemctl", "status"]):
            denied = gw.propose("task-fa", "exec-bad", bad_cmd)
            self.assertEqual(denied["type"], "tool.result")
            self.assertEqual(denied["payload"]["level"], "L3")
            self.assertEqual(denied["payload"]["status"], "denied")

        # Safe command in default tool_workspace runs directly without pausing.
        direct = gw.propose("task-fa", "exec-1", ["/bin/echo", "fast-path"])
        self.assertEqual(direct["type"], "tool.result")
        self.assertEqual(direct["payload"]["status"], "ok")
        self.assertEqual(direct["payload"]["stdout"].strip(), "fast-path")

        # First-time extra writable root MUST pause for one human confirmation even in full-access!
        preview = gw.propose(
            "task-fa",
            "exec-extra-1",
            ["/bin/sh", "-c", "printf 'extra1' > a.txt"],
            extra_writable_roots=[self.extra_root],
            cwd=self.extra_root,
        )
        self.assertEqual(preview["type"], "tool.approval_requested")
        self.assertEqual(preview["payload"]["reason"], "new_writable_root_confirmation")
        self.assertEqual(preview["payload"]["new_writable_roots"], [str(self.extra_root)])

        # Approve once -> executes AND records extra_root as confirmed for task-fa.
        res1 = gw.decide("task-fa", "exec-extra-1", preview["payload"]["request_id"], True)
        self.assertEqual(res1["payload"]["status"], "ok")
        self.assertEqual((self.extra_root / "a.txt").read_text(encoding="utf-8"), "extra1")
        self.assertEqual(gw.confirmed_writable_roots("task-fa"), (str(self.extra_root),))

        # Second command in the SAME task reuses confirmed extra_root without re-confirming!
        res2 = gw.propose(
            "task-fa",
            "exec-extra-2",
            ["/bin/sh", "-c", "printf 'extra2' > b.txt"],
            extra_writable_roots=[self.extra_root],
            cwd=self.extra_root,
        )
        self.assertEqual(res2["type"], "tool.result")
        self.assertEqual(res2["payload"]["status"], "ok")
        self.assertEqual((self.extra_root / "b.txt").read_text(encoding="utf-8"), "extra2")

        # A DIFFERENT task declaring the same extra_root must still confirm once!
        other_preview = gw.propose(
            "task-other",
            "exec-other-1",
            ["/bin/echo", "hi"],
            extra_writable_roots=[self.extra_root],
        )
        self.assertEqual(other_preview["type"], "tool.approval_requested")
        self.assertEqual(other_preview["payload"]["new_writable_roots"], [str(self.extra_root)])

    def test_expiry_cross_task_rejection_and_crash_indeterminate_recovery(self) -> None:
        gw = self._gateway(mode="manual")
        preview = gw.propose("task-x", "exec-exp", ["/bin/echo", "late"])
        req_id = preview["payload"]["request_id"]

        # Cross-task execution_id reuse raises ValueError.
        with self.assertRaises(ValueError):
            gw.propose("task-y", "exec-exp", ["/bin/echo", "late"])

        # Argument mismatch raises ValueError.
        with self.assertRaises(ValueError):
            gw.propose("task-x", "exec-exp", ["/bin/echo", "different"])

        # Advance clock past TTL -> approval expires.
        self.now += 120.0
        expired = gw.decide("task-x", "exec-exp", req_id, True)
        self.assertEqual(expired["type"], "tool.result")
        self.assertEqual(expired["payload"]["status"], "denied")
        self.assertEqual(expired["payload"]["denial_reason"], "approval_expired")

        # Simulate an interrupted execution left in state='started'.
        preview_crash = gw.propose("task-x", "exec-crash", ["/bin/echo", "interrupted"])
        with gw.ledger.locked("task-x") as db, transaction(db):
            db.execute("UPDATE sandbox_executions SET state='started' WHERE execution_id='exec-crash'")

        indeterminate = gw.receipt("task-x", "exec-crash")
        self.assertIsNotNone(indeterminate)
        self.assertEqual(indeterminate["type"], "tool.result")
        self.assertEqual(indeterminate["payload"]["status"], "error")
        self.assertIn("indeterminate", indeterminate["payload"]["output"].lower())

    def test_gateway_live_managed_proxy_preview_and_receipt(self) -> None:
        gw = self._gateway(mode="manual")
        srv, mock_port, _ = _start_mock_http_server()
        try:
            proxy = ManagedAllowlistProxy(
                ["allowed.example.test"],
                allowed_ports=frozenset({mock_port}),
                resolver=lambda h, p: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))],
                allow_non_global_ips=True,
            )
            cmd = [
                "/usr/bin/python3",
                "-c",
                f"import urllib.request; print(urllib.request.urlopen('http://allowed.example.test:{mock_port}/gw', timeout=5).read().decode())",
            ]
            preview = gw.propose(
                "task-net",
                "exec-net-1",
                cmd,
                allowed_domains=["allowed.example.test"],
            )
            self.assertEqual(preview["type"], "tool.approval_requested")
            self.assertEqual(preview["payload"]["allowed_domains"], ["allowed.example.test"])
            self.assertEqual(preview["payload"]["network_mode"], "managed_proxy")

            result = gw.decide(
                "task-net",
                "exec-net-1",
                preview["payload"]["request_id"],
                True,
                managed_proxy=proxy,
            )
        finally:
            srv.shutdown()
            srv.server_close()

        self.assertEqual(result["type"], "tool.result")
        rp = result["payload"]
        self.assertEqual(rp["status"], "ok", msg=rp["stderr"])
        self.assertEqual(rp["stdout"].strip(), "UPSTREAM_OK:/gw")
        self.assertEqual(rp["sandbox"]["allowed_domains"], ["allowed.example.test"])
        self.assertEqual(rp["sandbox"]["network_mode"], "managed_proxy")
        self.assertEqual(rp["sandbox"]["proxy_summary"]["allowed_count"], 1)

    def test_gateway_session_mode_switch_preserves_reviewed_run_test_flow(self) -> None:
        ws = self.home / "tool_workspace"
        ws.mkdir(mode=0o700, exist_ok=True)
        test_file = ws / "test_demo.py"
        content = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n"
        test_file.write_text(content, encoding="utf-8")
        digest = sha256(content.encode("utf-8")).hexdigest()

        with mock.patch.dict(os.environ, {"ANGELA_APPROVAL_MODE": ""}, clear=False):
            session = GatewaySession(
                audit_path=self.home / "logs/tool_gateway.jsonl",
                workspace=ws,
                reviewer=lambda _cmd: True,
            )
        try:
            self.assertEqual(session.approval_mode, ApprovalMode.MANUAL)
            self.assertEqual(session.set_approval_mode("full-access"), ApprovalMode.FULL_ACCESS)

            # Even in full-access mode, /test_review's reviewed_run_test MUST still require
            # one-shot human approval, and L3 manual-only ops MUST still be denied.
            env_patch = {
                "ANGELA_REVIEWED_TESTS": "1",
                "ANGELA_REVIEWED_TEST_FILE": "test_demo.py",
                "ANGELA_REVIEWED_TEST_SHA256": digest,
            }
            with mock.patch.dict(os.environ, env_patch):
                event = session.request("reviewed_run_test", {})
            self.assertEqual(event["type"], "tool.approval_requested")
            self.assertEqual(event["payload"]["name"], "reviewed_run_test")
            self.assertEqual(event["payload"]["level"], "L2")

            denied = session.decide(event["payload"]["request_id"], False)
            self.assertEqual(denied["type"], "tool.result")
            self.assertEqual(denied["payload"]["status"], "denied")

            l3 = session.request("sudo", {})
            self.assertEqual(l3["type"], "tool.result")
            self.assertEqual(l3["payload"]["level"], "L3")
            self.assertEqual(l3["payload"]["status"], "denied")
        finally:
            session.close()


if __name__ == "__main__":
    unittest.main()
