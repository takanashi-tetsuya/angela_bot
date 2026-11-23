import os
from pathlib import Path

import pytest

from packages.plugins.memory.src.sennmem import cli, cli_l1, workflow
from packages.plugins.memory.src.sennmem.build_settings import build_workers, dispatch_settings
from packages.plugins.memory.src.sennmem.concurrency import exploration_concurrency
from packages.plugins.memory.src.tei_memory.log import source_text_enabled


def test_corpus_cli_resolves_private_config_with_explicit_path_first(tmp_path, monkeypatch):
    home = tmp_path / "state"
    monkeypatch.setenv("ANGELA_HOME", str(home))
    monkeypatch.delenv("SENNMEM_MODEL_CONFIG", raising=False)
    selected = []

    def record_corpus(*args, model_config, **kwargs):
        selected.append(model_config)
        return {"success": True}

    monkeypatch.setattr(workflow, "import_corpus", record_corpus)
    args = ["import-corpus", "--tei", "source", "--cache", "cache", "--extraction", "extract",
            "--output", "release", "--workdir", "work"]
    for directory in ("plugins/memory", "packages/plugins/memory"):
        config = home / directory / "config/model_config.toml"
        config.parent.mkdir(parents=True)
        config.touch()
        cli.main(args)
        assert selected[-1] == str(config)

    (home / ".env").write_text("SENNMEM_MODEL_CONFIG=private/file-provider.toml\n")
    cli.main(args)
    assert selected[-1] == str(home / "private/file-provider.toml")
    monkeypatch.setenv("SENNMEM_MODEL_CONFIG", "private/provider.toml")
    cli.main(args)
    assert selected[-1] == str(home / "private/provider.toml")
    cli.main([*args, "--model-config", "explicit.toml"])
    assert selected[-1] == "explicit.toml"


def test_l1_cli_keeps_public_resources_and_resolves_only_selected_private_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("SENNMEM_MODEL_CONFIG", raising=False)
    monkeypatch.setattr(cli_l1, "run_l1", lambda parser, args: args)
    opts = ["canonicalize-l1", "--export", "base", "--release", "release", "--state", "state", "--output", "out"]
    assert Path(cli.main(opts).model_config) == tmp_path / "packages/plugins/memory/config/model_config.toml"

    monkeypatch.setenv("SENNMEM_MODEL_CONFIG", " ")
    assert cli.main([*opts, "--model-config", "explicit.toml"]).model_config == "explicit.toml"
    seed = cli.main(["seed-l1", "--release", "release", "--workflow-state", "state", "--output", "out"])
    assert Path(seed.terms).is_file()
    assert Path(seed.terms).name == "l1_seed_terms_v3.toml"


def test_home_options_are_literal_and_do_not_load_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    for name in ("SENNMEM_EXPLORATION_CONCURRENCY", "SENNMEM_INDEX_BUILD_CONCURRENCY",
                 "SENNMEM_INDEX_BUILD_INITIAL_CONCURRENCY", "SENNMEM_INDEX_BUILD_START_INTERVAL",
                 "TEI_LOG_SOURCE_TEXT", "EXAMPLE_PRIVATE_TEST_KEY"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / ".env").write_text(
        "SENNMEM_EXPLORATION_CONCURRENCY='4'\nSENNMEM_INDEX_BUILD_CONCURRENCY=7\n"
        "SENNMEM_INDEX_BUILD_INITIAL_CONCURRENCY=3\nTEI_LOG_SOURCE_TEXT=false\n"
        "EXAMPLE_PRIVATE_TEST_KEY=never-export-this-fixture\n"
    )
    old_file = tmp_path / "plugins/memory/.env"
    old_file.parent.mkdir(parents=True)
    old_file.write_text("SENNMEM_INDEX_BUILD_START_INTERVAL=0.75\nTEI_LOG_SOURCE_TEXT=true\n")
    assert exploration_concurrency() == 4
    assert build_workers() == 7
    assert dispatch_settings(7) == {"initial": 3, "start_interval": 0.75}
    assert source_text_enabled() is False
    assert source_text_enabled(env_path=old_file) is True
    monkeypatch.setenv("SENNMEM_INDEX_BUILD_CONCURRENCY", "5")
    assert build_workers() == 5
    assert build_workers(2) == 2
    assert "EXAMPLE_PRIVATE_TEST_KEY" not in os.environ
    assert "TEI_LOG_SOURCE_TEXT" not in os.environ

    with (tmp_path / ".env").open("a") as stream:
        stream.write("SENNMEM_EXPLORATION_CONCURRENCY=2\n")
    with pytest.raises(ValueError, match="must appear only once"):
        exploration_concurrency()
    monkeypatch.setenv("SENNMEM_EXPLORATION_CONCURRENCY", "1")
    assert exploration_concurrency() == 1
    monkeypatch.setenv("SENNMEM_INDEX_BUILD_START_INTERVAL", "${EXAMPLE_PRIVATE_TEST_KEY}")
    with pytest.raises(ValueError, match="SENNMEM_INDEX_BUILD_START_INTERVAL must"):
        dispatch_settings(7)
