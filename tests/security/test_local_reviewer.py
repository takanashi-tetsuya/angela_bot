"""Gateway review reads the same model profile as Core and keeps tool requests local."""
import pytest

from services.tool_gateway.local_reviewer import review_model


@pytest.fixture
def model_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('schema_version = 1\n[models]\nprofile = "models.toml"\n')
    return tmp_path / "models.toml"


def test_reviewer_tracks_the_shared_port_and_model(model_profile, monkeypatch):
    monkeypatch.setenv("ANGELA_GUARDIAN_PORT", "8080")
    monkeypatch.setenv("ANGELA_GUARDIAN_MODEL", "obsolete")
    monkeypatch.setenv("MODEL_CONFIG_PATH", "unused.toml")
    monkeypatch.delenv("REVIEW_FIXTURE_KEY", raising=False)
    (model_profile.parent / ".env").write_text("REVIEW_FIXTURE_KEY=test-local-key\n")
    profile = '''
[providers.local]
protocol = "openai"
base_url = "http://127.0.0.1:8081/v1"
api_key_env = "REVIEW_FIXTURE_KEY"
[engines.chat]
provider = "local"
model = "local-text"
'''
    model_profile.write_text(profile)
    model = review_model()
    assert model.endpoint == "http://127.0.0.1:8081/v1/chat/completions"
    assert (model.name, model.api_key) == ("local-text", "test-local-key")
    assert model.api_key not in repr(model)

    model_profile.write_text(profile.replace("8081", "8089").replace("local-text", "new-local-text"))
    model = review_model()
    assert (model.endpoint, model.name) == ("http://127.0.0.1:8089/v1/chat/completions", "new-local-text")


def test_reviewer_uses_the_shared_local_mind_route_when_chat_is_remote(model_profile):
    remote = '''
[engines.chat]
provider = "openai"
base_url = "https://api.example.test/v1"
model = "remote"
'''
    model_profile.write_text(remote)
    assert review_model() is None
    model_profile.write_text(remote + '''
[engines.mind]
provider = "openai"
base_url = "http://127.0.0.1:8081/models/local/v1/"
model = "local-mind"
''')
    assert review_model().endpoint == "http://127.0.0.1:8081/models/local/v1/chat/completions"
