"""The PQ encoder reads the same operator-owned home as the conversation host."""
from pathlib import Path

import pytest

from packages.protocol.contracts import paths
from packages.plugins.memory.src.sennmem import pq16, pq16_encoder


@pytest.mark.parametrize("plugin_dir", ["packages/plugins/memory", "plugins/memory"])
def test_server_selection_uses_operator_config_before_path(tmp_path, monkeypatch, plugin_dir):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("SENNMEM_LLAMA_SERVER", raising=False)
    home = paths.application_home()
    assert pq16.application_home() == pq16_encoder.application_home() == home

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    installed = bin_dir / "llama-server"
    installed.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    assert Path(pq16_encoder._server_executable()) == installed

    config = home / plugin_dir / "config/model_config.toml"
    config.parent.mkdir(parents=True)
    selected = config.parent / "private-server"
    selected.touch(mode=0o755)
    config.write_text('[embedding]\nserver = "private-server"\n')
    assert Path(pq16_encoder._server_executable()) == selected
    selected.unlink()
    assert Path(pq16_encoder._server_executable()) == installed

    override = tmp_path / "custom-server"
    override.touch(mode=0o755)
    monkeypatch.setenv("SENNMEM_LLAMA_SERVER", str(override))
    assert Path(pq16_encoder._server_executable()) == override
    override.unlink()
    with pytest.raises(FileNotFoundError, match="SENNMEM_LLAMA_SERVER"):
        pq16_encoder._server_executable()
