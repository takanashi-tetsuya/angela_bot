from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from services.tool_gateway import GatewaySession, server
from services.tool_gateway.command_executor import Outcome, _run
from services.tool_gateway.policy_engine import Command, load_policy
from services.tool_gateway.sandbox_manager import IMAGE, invocation


@pytest.fixture
def gate(tmp_path):
    return GatewaySession(audit_path=tmp_path / "audit", workspace=tmp_path / "work", reviewer=lambda _: True)


def write(gate, name="test_example.py", text="print('hello')"):
    return gate.request("write_file", {"path": name, "content": text})["payload"]


def test_full_size_write_round_trips_and_preserves_previous_revision(tmp_path, monkeypatch):
    from hashlib import sha256
    from packages.protocol.contracts.tool_limits import WORKSPACE_FILE_BYTES
    from services.core.event_bus import decode_event, encode_event
    from services.tool_gateway.client import GatewayClient
    from services.tool_gateway.policy_engine import load_policy

    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("MODEL_CONFIG_PATH", raising=False)
    # Exercise JSON escaping as well as multibyte text at the UTF-8 byte boundary.
    content = "界\n" + "\x01" * (WORKSPACE_FILE_BYTES - 4)
    args = {"path": "notes.md", "content": content}
    request = {"type": "tool.request", "payload": {"name": "write_file", "arguments": args}}
    assert decode_event(encode_event(request)) == request
    with pytest.raises(ValueError, match="64 KiB"):
        load_policy().command("write_file", {**args, "content": content + "x"})

    gateway = GatewayClient()
    try:
        def approve(text):
            preview = gateway.request("write_file", {**args, "content": text})
            assert preview["type"] == "tool.approval_requested"
            assert decode_event(encode_event(preview))["payload"]["argv"][2] == text
            receipt = gateway.decide(preview["payload"]["request_id"], True)
            assert receipt["payload"]["status"] == "ok"

        approve(content)
        workspace = tmp_path / "tool_workspace"
        target = workspace / args["path"]
        assert target.read_bytes() == content.encode()
        approve("replacement")
        digest = sha256(content.encode()).hexdigest()
        assert (workspace / ".angela-recovery" / digest).read_bytes() == content.encode()
    finally:
        gateway.close()


def test_real_granted_file_requires_approval_and_auto_read(gate, tmp_path):
    preview = write(gate, text="private test content")
    assert preview["level"] == "L2" and preview["argv"] == ["write_file", "test_example.py", "private test content", "create"]
    assert not (tmp_path / "work/test_example.py").exists()
    preview["argv"][2] = "changed"
    assert gate.decide(preview["request_id"], True)["payload"]["exit_code"] == 0
    p = gate.request("read_file", {"path": "test_example.py"})["payload"]
    assert (p["level"], p["exit_code"], p["output"]) == ("L0", 0, "private test content")
    audit = tmp_path / "audit"
    rows = [json.loads(s) for s in audit.read_text().splitlines()]
    assert [r["action"] for r in rows] == ["review_allowed", "approval_requested", "approved", "ok", "auto_allowed", "ok"]
    assert "sha256" in rows[0]["argv"][2] and rows[3]["exit_code"] == 0 and "output_sha256" in rows[-1]
    assert len({r["request_id"] for r in rows[:4]}) == 1
    assert "private test content" not in audit.read_text()
    assert audit.stat().st_mode & 0o777 == 0o600


def test_fixed_diagnostic_uses_native_readonly_module(gate, monkeypatch):
    from services.tool_gateway import command_executor
    import sys
    def run(argv, *, cwd, env, seconds, include_stderr):
        assert not include_stderr
        assert argv == (sys.executable, "-I", "-B", "-m", "services.tool_gateway.native_diagnostics", "system_name")
        assert cwd == "/" and "SSH_AUTH_SOCK" not in env
        return Outcome("Linux", 0)
    monkeypatch.setattr(command_executor, "_run", run)
    assert gate.request("system_name")["payload"]["output"] == "Linux"


def test_native_diagnostic_failure_has_no_fallback(gate, monkeypatch):
    from services.tool_gateway import command_executor
    run = Mock(side_effect=FileNotFoundError())
    monkeypatch.setattr(command_executor, "_run", run)
    assert gate.request("utc_time")["payload"]["status"] == "error"
    run.assert_called_once()


def test_denial_expiry_close_and_cross_session(gate, tmp_path, monkeypatch):
    execute = Mock()
    monkeypatch.setattr(server, "execute", execute)
    now = [5]
    other = GatewaySession(workspace=tmp_path / "work", audit_path=tmp_path / "audit",
                           clock=lambda: now[0], reviewer=lambda _: True)
    req = write(gate)["request_id"]
    with pytest.raises(ValueError):
        other.decide(req, True)
    with pytest.raises(ValueError):
        gate.decide(req, "yes")
    assert gate.decide(req, False)["payload"]["status"] == "denied"
    with pytest.raises(ValueError):
        gate.decide(req, True)
    req = write(other)["request_id"]
    now[0] += 60
    with pytest.raises(ValueError, match="expired"):
        other.decide(req, True)
    req = write(gate)["request_id"]
    gate.close()
    gate.close()
    with pytest.raises(ValueError):
        gate.decide(req, True)
    with pytest.raises(ValueError):
        gate.request("system_name")
    execute.assert_not_called()


def test_parallel_approval_executes_once(gate, monkeypatch):
    execute = Mock(return_value=Outcome("ok", 0))
    monkeypatch.setattr(server, "execute", execute)
    req = write(gate)["request_id"]
    def decide(_):
        try:
            return gate.decide(req, True)["payload"]["status"]
        except ValueError:
            return "replay"
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sorted(pool.map(decide, range(8))) == ["ok"] + ["replay"] * 7
    execute.assert_called_once()


def test_manual_and_unknown_commands_do_not_reach_reviewer(tmp_path):
    reviewer = Mock(return_value=True)
    gate = GatewaySession(workspace=tmp_path / "work", audit_path=tmp_path / "audit", reviewer=reviewer)
    for name in ["sudo", "system_config", "delete_file"]:
        p = gate.request(name, {"private_untrusted": "never log this"})["payload"]
        assert p["level"] == "L3" and p["status"] == "denied" and p["exit_code"] is None
    with pytest.raises(ValueError):
        gate.request("untrusted-private-command")
    assert "never log this" not in (tmp_path / "audit").read_text()
    assert "untrusted-private-command" not in (tmp_path / "audit").read_text()
    reviewer.assert_not_called()


def test_review_only_narrows_hard_grants(tmp_path):
    kwargs = {"workspace": tmp_path / "work", "audit_path": tmp_path / "audit"}
    denied = GatewaySession(**kwargs, reviewer=lambda _: False)
    assert write(denied)["status"] == "denied"
    allow = GatewaySession(**kwargs, reviewer=lambda _: True)
    assert write(allow)["level"] == "L2"
    assert not (tmp_path / "work/test_example.py").exists()


@pytest.mark.parametrize("name", ["/etc/passwd", "../model.py", ".env", ".ssh/key.py", "a/../b.py",
                                   "api_key.json", "data.sqlite", "sub//b.py", "hello.py;ls", "a\x00.py"])
def test_workspace_path_denials(gate, name):
    with pytest.raises(ValueError):
        gate.request("read_file", {"path": name})


def test_links_special_files_and_approval_replacement(gate, tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir(mode=0o700)
    outside = tmp_path / "outside.txt"
    outside.write_text("private")
    (workspace / "link.txt").symlink_to(outside)
    os.link(outside, workspace / "hard.txt")
    (workspace / "sub").symlink_to(tmp_path, target_is_directory=True)
    os.mkfifo(workspace / "pipe.txt")
    for name in ["link.txt", "hard.txt", "sub/outside.txt", "pipe.txt"]:
        assert gate.request("read_file", {"path": name})["payload"]["status"] == "error"
        with pytest.raises(ValueError):
            write(gate, name)
    req = write(gate, "new.txt")["request_id"]
    (workspace / "new.txt").symlink_to(outside)
    assert gate.decide(req, True)["payload"]["status"] == "error"
    assert outside.read_text() == "private"


def test_file_changed_after_preview_preserves_newer_contents(gate, tmp_path):
    req = write(gate, "notes.md", "first")["request_id"]
    gate.decide(req, True)
    req = write(gate, "notes.md", "second")["request_id"]
    (tmp_path / "work/notes.md").write_text("another edit")
    assert gate.decide(req, True)["payload"]["status"] == "error"
    assert (tmp_path / "work/notes.md").read_text() == "another edit"


def test_policy_revoked_or_unreadable(tmp_path, monkeypatch):
    policy = tmp_path / "policy.yaml"
    template = "allowed_commands: [{}]\napproval_ttl_seconds: 30\nsandbox: local"
    policy.write_text(template.format("write_file"))
    g = GatewaySession(policy_path=policy, workspace=tmp_path / "work", audit_path=tmp_path / "audit",
                       reviewer=lambda _: True)
    first, second = write(g)["request_id"], write(g)["request_id"]
    execute = Mock()
    monkeypatch.setattr(server, "execute", execute)
    policy.write_text(template.format(""))
    assert g.decide(first, True)["payload"]["status"] == "denied"
    policy.unlink()
    assert g.decide(second, True)["payload"]["status"] == "error"
    execute.assert_not_called()


def test_audit_failure_prevents_execution(gate, tmp_path, monkeypatch):
    request = write(gate)
    target = tmp_path / "outside"
    target.touch(mode=0o600)
    audit = tmp_path / "audit"
    audit.unlink()
    audit.symlink_to(target)
    execute = Mock()
    monkeypatch.setattr(server, "execute", execute)
    with pytest.raises(OSError):
        gate.decide(request["request_id"], True)
    execute.assert_not_called()
    assert not target.read_bytes()


def test_network_requires_approval_for_exact_registered_endpoint(gate, monkeypatch):
    fetch = Mock(return_value=Outcome("docs", 0))
    from services.tool_gateway import command_executor
    monkeypatch.setattr(command_executor, "_fetch", fetch)
    for args in ({"url": "https://example.org/"}, {"resource": "other"}, {"resource": "http://127.0.0.1"}):
        with pytest.raises(ValueError):
            gate.request("fetch_url", args)
    p = gate.request("fetch_url", {"resource": "python_docs"})["payload"]
    assert p["argv"] == ["GET", "https://docs.python.org/3/library/unittest.html"]
    fetch.assert_not_called()
    assert gate.decide(p["request_id"], True)["payload"]["output"] == "docs"
    fetch.assert_called_once_with(p["argv"][1])


def test_no_host_fallback_and_no_explicit_host_mounts(gate, tmp_path, monkeypatch):
    from services.tool_gateway import codex_guard, command_executor
    (tmp_path / "work").mkdir(mode=0o700)
    (tmp_path / "work/test_me.py").write_text("pass")
    run = Mock(side_effect=FileNotFoundError())
    monkeypatch.setattr(command_executor, "_run", run)
    assert gate.request("run_tests", {"path": "test_me.py"})["payload"]["status"] == "error"
    run.assert_called_once()
    argv = run.call_args.args[0]
    assert argv[:3] == ("/usr/bin/podman", "run", "--rm")
    assert not any(x.startswith("--mount") or x.startswith("--volume") for x in argv)
    assert {"--network=none", "--read-only", "--pull=never", "--cap-drop=all", "--user=65534:65534",
            "--cpus=1", "--pids-limit=32", IMAGE, "--security-opt=no-new-privileges"} <= set(argv)
    assert "/usr/local/bin/codex-linux-sandbox" not in argv
    with pytest.raises(ValueError):
        Command("utc_time", ("/usr/bin/date", "--help"), "local")


def test_bounded_output_and_runtime(tmp_path):
    import sys
    def run(code, seconds):
        return _run((sys.executable, "-I", "-c", code), env={"PATH": os.defpath}, cwd=tmp_path, seconds=seconds)
    result = run("print('x'*64000)", 3)
    assert result.exit_code == 122 and len(result.output) <= 4096
    assert run("import time; time.sleep(10)", 0.2).exit_code == 124



def test_review_audit_distinguishes_absent_unavailable_and_denied(tmp_path, monkeypatch):
    from services.tool_gateway import codex_guard
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("MODEL_CONFIG_PATH", raising=False)
    audit = tmp_path / "audit"
    gate = GatewaySession(workspace=tmp_path / "work", audit_path=audit)
    assert write(gate)["level"] == "L2"
    (tmp_path / "config.toml").write_text('schema_version = 1\n[models]\nprofile = "models.toml"\n')
    (tmp_path / "models.toml").write_text(
        '[engines.chat]\nbase_url = "http://127.0.0.1:12345/v1"\nmodel = "review-test"\n')
    evaluate = Mock(return_value=False)
    monkeypatch.setattr(codex_guard, "_assess", evaluate)
    assert write(gate)["status"] == "denied"
    evaluate.assert_called_once()
    evaluate.side_effect = OSError("no model")
    assert write(gate)["status"] == "denied"
    actions = [json.loads(s)["action"] for s in audit.read_text().splitlines()]
    assert actions == ["review_unconfigured", "approval_requested", "review_denied", "denied",
                       "review_unavailable", "denied"]


@pytest.mark.parametrize("url", [
    "https://docs.python.org/3/library/pathlib.html",
    "https://docs.python.org:443/3/library/_thread.html",
    "https://docs.python.org/zh-tw/3/library/",
    "https://docs.godotengine.org/en/stable/classes/class_animationtree.html",
    "https://docs.godotengine.org/zh_TW/stable/",
])
def test_documentation_url_bound_to_human_preview(gate, monkeypatch, url):
    from services.tool_gateway import command_executor
    fetch = Mock(return_value=Outcome("documentation", 0))
    monkeypatch.setattr(command_executor, "_fetch", fetch)
    preview = gate.request("fetch_url", {"url": url})["payload"]
    assert (preview["level"], preview["argv"]) == ("L2", ["GET", url])
    fetch.assert_not_called()
    assert gate.decide(preview["request_id"], True)["payload"]["status"] == "ok"
    fetch.assert_called_once_with(url)


@pytest.mark.parametrize("url", [
    "http://docs.python.org/3/index.html",
    "https://127.0.0.1/3/index.html",
    "https://docs.python.org.example/3/index.html",
    "https://account@docs.python.org/3/index.html",
    "https://docs.python.org:9443/3/index.html",
    "https://docs.python.org/3/index.html?",
    "https://docs.python.org/3/index.html#anchor",
    "https://docs.python.org/3/index.html?search=value",
    "https://docs.python.org/3/../dev/index.html",
    "https://docs.python.org/3/%2e/index.html",
    "https://docs.python.org/3/_static/site.js",
    "https://docs.python.org/3/library/asset.png",
    "https://docs.python.org/3//index.html",
    "https://docs.python.org/3.17/index.html",
    "https://docs.godotengine.org/en/latest/index.html",
    "https://docs.python.org/3/in\ndex.html",
])
def test_invalid_urls_rejected_independently_in_gateway_and_fetch_worker(gate, monkeypatch, url):
    from services.tool_gateway import network_fetch
    connection = Mock()
    monkeypatch.setattr(network_fetch, "_PublicTLS", connection)
    with pytest.raises(ValueError):
        gate.request("fetch_url", {"url": url})
    with pytest.raises(ValueError):
        network_fetch.fetch(url)
    connection.assert_not_called()


def test_documentation_redirect_is_not_followed(monkeypatch):
    from services.tool_gateway import network_fetch
    tls = Mock()
    tls.getresponse.return_value.status = 301
    tls.getresponse.return_value.getheader.return_value = "https://example.org/"
    connect = Mock(return_value=tls)
    monkeypatch.setattr(network_fetch, "_PublicTLS", connect)
    code, result = network_fetch.fetch("https://docs.godotengine.org/en/stable/")
    assert code == 1 and b"301" in result
    connect.assert_called_once()
    tls.request.assert_called_once()


@pytest.mark.parametrize("extension", ["gd", "tscn", "tres", "gdshader", "gdshaderinc", "godot", "rs", "js"])
def test_project_source_types_read_write_but_not_python_execution(gate, extension):
    name = f"demo.{extension}"
    preview = write(gate, name, "source text")
    assert gate.decide(preview["request_id"], True)["payload"]["status"] == "ok"
    assert gate.request("read_file", {"path": name})["payload"]["output"] == "source text"
    with pytest.raises(ValueError):
        gate.request("run_tests", {"path": name})


@pytest.mark.parametrize(("start", "end"), [("<main>", "</main>"), ('<div role="main">', "</div>")])
def test_documentation_text_uses_main_body_and_preserves_utf8_limit(start, end):
    from services.tool_gateway.network_fetch import documentation_text
    page = ('<html><head><title>Page metadata</title></head><body><nav>Site navigation</nav>' + start
            + '<h1>AnimationTree<a class="headerlink">¶</a></h1><p>Use an AnimationPlayer.</p>'
            + '<script>ignored()</script><p>' + "動畫" * 1800 + '</p>' + end + '</body></html>')
    output = documentation_text(page.encode("utf-8"))
    assert output.decode().startswith("AnimationTree\nUse an AnimationPlayer.\n動畫")
    assert b"Page metadata" not in output and b"Site navigation" not in output and b"ignored" not in output
    assert 4090 < len(output) <= 4096
