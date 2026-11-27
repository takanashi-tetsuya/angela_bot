"""Keep local graph tests independent of optional inference installations."""

from types import SimpleNamespace

import numpy as np
import pytest

from packages.plugins.memory.src.sennmem import pq16


@pytest.fixture
def dialog_test_encoder(monkeypatch):
    """Supply equal vectors for tests whose evidence is selected by structured fields."""
    encoder = SimpleNamespace(encode=lambda texts: np.ones((len(texts), 16), dtype=np.float32))
    monkeypatch.setattr(pq16, "encoder", lambda: (encoder, "dialog-test"))


@pytest.fixture(scope="session")
def bge_m3():
    """Exercise real ranking and native snapshots when BGE-M3 is installed."""
    try:
        pq16.encoder()
    except FileNotFoundError:
        pytest.skip("Install the BGE-M3 FP16 GGUF and llama-server to run this integration test.")
