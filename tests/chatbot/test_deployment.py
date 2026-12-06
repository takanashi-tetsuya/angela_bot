from scripts.migrate_config import config_lines, publish
from services.core.chatbot import settings
from services.core.chatbot.adapter_registry import ADAPTER_SPECS
from services.core.chatbot.deployment import read_deployment

import pytest


def test_migration_respects_legacy_precedence_without_copying_secrets(tmp_path, monkeypatch):
    legacy = tmp_path / "services/core/chatbot/.env"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("ENABLE_TELEGRAM=true\nTELEGRAM_BOT_TOKEN=source-secret\nTELEGRAM_TEST_INVITE=invite-secret\n")
    (tmp_path / ".env").write_text("ENABLE_TELEGRAM=false\nTELEGRAM_BOT_TOKEN=local-token\n")
    config = tmp_path / "config.toml"
    publish(config, config_lines(tmp_path))
    text = config.read_text()
    assert "source-secret" not in text and "invite-secret" not in text
    assert 'bot_token_env = "TELEGRAM_BOT_TOKEN"' in text
    assert read_deployment(tmp_path).embedding == "lexical"

    monkeypatch.setattr(settings, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "process-token")
    for spec in ADAPTER_SPECS:
        monkeypatch.delenv(spec.enable_env, raising=False)
    monkeypatch.setenv("ENABLE_DISCORD", "true")
    monkeypatch.delenv("TELEGRAM_TEST_INVITE", raising=False)
    settings.load_environment()
    import os
    assert os.environ["ENABLE_TELEGRAM"] == "true"
    assert os.environ["ENABLE_DISCORD"] == "false"
    assert os.environ["TELEGRAM_BOT_TOKEN"] == "process-token"
    assert os.environ["TELEGRAM_TEST_INVITE"] == ""
    with pytest.raises(FileExistsError):
        publish(config, config_lines(tmp_path))


def test_config_rejects_inline_platform_credentials(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('schema_version = 1\n[platforms.telegram]\nbot_token = "unsafe-value"\n')
    with pytest.raises(ValueError, match=r"platforms\.telegram\.bot_token_env"):
        read_deployment(tmp_path)
