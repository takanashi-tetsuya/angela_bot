import hashlib
import os
import shutil
from pathlib import Path
from unittest.mock import Mock

import pytest

from angela.__main__ import setup
from angela.config import load_config
from angela.local import bootstrap, media, servers

from .conftest import ROOT


def test_first_run_preserves_existing_configuration(tmp_path):
    for name in ("config.local.toml", ".env.example"):
        shutil.copy(ROOT / name, tmp_path)
    assert setup(tmp_path, template="config.local.toml", pull=False) == 0
    config = load_config(tmp_path)
    assert config.models.chain("chat")[0].base_url == config.memory.embedder.base_url == "managed"
    assert not config.voice.microphone and not config.platforms.enabled
    custom = (tmp_path / "config.toml").read_text().replace("Asia/Tokyo", "Asia/Taipei")
    (tmp_path / "config.toml").write_text(custom)
    (tmp_path / ".env").write_text("MY_KEY=custom")
    assert setup(tmp_path, template="config.local.toml", pull=False) == 0
    assert (tmp_path / "config.toml").read_text() == custom
    assert (tmp_path / ".env").read_text() == "MY_KEY=custom"


def test_offline_never_downloads_or_overwrites_bad_weights(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_SETUP_OFFLINE", "1")
    monkeypatch.setattr(media, "urlopen", Mock(side_effect=AssertionError))
    path = tmp_path / "model"
    digest = hashlib.sha256(b"good").hexdigest()
    with pytest.raises(OSError, match="Offline"):
        media.download("url", path, digest)
    with pytest.raises(RuntimeError, match="Offline"):
        bootstrap.install_binary("url", digest, "uv", tmp_path / "uv")
    path.write_bytes(b"good")
    assert media.download("url", path, digest, 4) == path
    path.write_bytes(b"oops")
    with pytest.raises(ValueError, match="checksum"):
        media.download("url", path, digest, 4)
    assert path.read_bytes() == b"oops"


def test_managed_servers_are_local_temporary_and_authenticated(tmp_path, monkeypatch):
    shutil.copy(ROOT / "config.local.toml", tmp_path / "config.toml")
    config = load_config(tmp_path)
    processes = []

    def start(args, env, stdin, start_new_session):
        assert start_new_session
        assert args[args.index("--host") + 1] == "127.0.0.1"
        assert env["LLAMA_API_KEY"] not in args and "BOT_TOKEN" not in env
        proc = Mock()
        proc.poll.return_value = None
        processes.append(proc)
        return proc

    monkeypatch.setenv("BOT_TOKEN", "test")
    monkeypatch.setattr(servers.subprocess, "Popen", start)
    monkeypatch.setattr(servers.httpx.Client, "get", lambda *_: Mock(is_success=True))
    with servers.local_models(config, Path("llama-server")) as active:
        chat = active.models.chain("chat")[0]
        embed = active.memory.embedder
        assert chat.api_key and embed.api_key and embed.api_key != chat.api_key
        assert chat.base_url.startswith("http://127.0.0.1:")
    assert len(processes) == 2 and all(p.terminate.called for p in processes)
    assert chat.api_key_env not in os.environ and embed.api_key_env not in os.environ
    assert config.models.chain("chat")[0].base_url == "managed"


def test_old_weight_paths_and_new_model_source(tmp_path, monkeypatch):
    dest = tmp_path / "assets/models/embedding"
    monkeypatch.delenv("ANGELA_MODEL_SOURCE", raising=False)
    assert media.model_source(dest) == tmp_path / "data/models/embedding"
    source = tmp_path / "old"
    monkeypatch.setenv("ANGELA_MODEL_SOURCE", str(source))
    assert media.model_source(tmp_path / "assets/voice/qwen3-tts") == source / ".cache/voice/qwen3-tts"
    assert media.model_source(tmp_path / "assets/voice/qwen3-tts/base") == source / ".cache/voice/qwen3-tts/base"
    (source / "assets/models/embedding").mkdir(parents=True)
    assert media.model_source(dest) == source / "assets/models/embedding"


def test_legacy_speech_bundle_can_be_reused_offline(tmp_path, monkeypatch):
    monkeypatch.delenv("ANGELA_MODEL_SOURCE", raising=False)
    monkeypatch.setenv("ANGELA_SETUP_OFFLINE", "1")
    old = tmp_path / ".cache/voice/qwen3-tts/model"
    old.mkdir(parents=True)
    (old / "model.bin").write_bytes(b"abc")
    new = tmp_path / "assets/voice/qwen3-tts/model"
    media.weights("repo", "rev", {"model.bin": (3, hashlib.sha256(b"abc").hexdigest())}, new)
    assert (new / "model.bin").read_bytes() == (old / "model.bin").read_bytes()
