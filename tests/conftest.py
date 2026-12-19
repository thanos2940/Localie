"""Shared pytest fixtures to keep tests hermetic from host agent CLIs."""
from __future__ import annotations

import pytest

from localie.server import app as server_app, runner as runner_mod


@pytest.fixture(autouse=True)
def _isolate_host_agent_clis(monkeypatch):
    """Prevent tests from shelling out to host-installed agent CLIs (e.g. `agy models`).

    Tests that exercise CLI discovery or `antigravity_models()` can still override
    `runner_mod.engine_command` or `runner_mod.antigravity_models` via monkeypatch.
    """
    monkeypatch.setattr(runner_mod, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner_mod, "engine_command", lambda eng: None)
    monkeypatch.setattr(server_app, "BOUND_PORT", None)
