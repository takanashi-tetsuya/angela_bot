import pytest

from services.core.chatbot.llm.credentials import referenced_api_key


def configure(tmp_path, monkeypatch, *, endpoint="https://api.example.test/v1", key="test-private-key"):
    path = tmp_path / "private.toml"
    path.write_text('version=3\n[[provider]]\nname="existing"\ntype="openai_compatible"\n'
                    f'base_url="{endpoint}"\napi_key="{key}"\n')
    monkeypatch.setenv("AEVNEMA_CREDENTIAL_CONFIG", str(path))
    monkeypatch.setenv("AEVNEMA_CREDENTIAL_PROVIDER", "existing")
    return path


def test_existing_key_read_without_copy(tmp_path, monkeypatch):
    path = configure(tmp_path, monkeypatch)
    before = path.read_bytes()
    assert referenced_api_key("https://api.example.test/v1/", project_root=tmp_path) == "test-private-key"
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("endpoint", ["http://api.example.test/v1", "https://other.example.test/v1",
                                     "https://api.example.test/other", "https://api.example.test/v1?token=x"])
def test_wrong_endpoint_never_gets_key(tmp_path, monkeypatch, endpoint):
    configure(tmp_path, monkeypatch)
    with pytest.raises(ValueError) as exc:
        referenced_api_key(endpoint, project_root=tmp_path)
    assert "test-private-key" not in str(exc.value)


def test_missing_configuration_does_not_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("AEVNEMA_CREDENTIAL_CONFIG", raising=False)
    monkeypatch.delenv("AEVNEMA_CREDENTIAL_PROVIDER", raising=False)
    assert referenced_api_key("https://api.example.test/v1", project_root=tmp_path) == ""
    monkeypatch.setenv("AEVNEMA_CREDENTIAL_PROVIDER", "existing")
    with pytest.raises(ValueError):
        referenced_api_key("https://api.example.test/v1", project_root=tmp_path)


def test_parse_error_does_not_disclose_key(tmp_path, monkeypatch):
    path = configure(tmp_path, monkeypatch)
    path.write_text('api_key = "test-private-key" invalid')
    with pytest.raises(ValueError) as exc:
        referenced_api_key("https://api.example.test/v1", project_root=tmp_path)
    assert "test-private-key" not in str(exc.value)
