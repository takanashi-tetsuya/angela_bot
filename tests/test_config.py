import shutil
from datetime import time

from angela.config import load_config
from angela.persona.persona import load_persona

from .conftest import ROOT


def test_example_config_loads(tmp_path, monkeypatch):
    shutil.copy(ROOT / "config.example.toml", tmp_path / "config.toml")
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    config = load_config(tmp_path)
    assert [route.model for route in config.models.chain("chat")] == ["gpt-5.1", "local"]
    assert config.models.chain("guardian")[0].api_key == "x"
    assert config.platforms.restricted == ["qq", "wecom", "dingtalk", "lark"]


def test_unlisted_task_falls_back_to_chat(config):
    assert config.models.chain("fast") == config.models.chain("chat")


def test_quiet_hours_cross_midnight(config):
    assert config.mind.is_quiet(time(23, 30))
    assert config.mind.is_quiet(time(7, 59))
    assert not config.mind.is_quiet(time(12, 0))


def test_persona_keeps_japanese_voice():
    persona = load_persona("angela")
    assert persona.name
    assert persona.reply_language == "Japanese"
    assert "Name:" in persona.render()
