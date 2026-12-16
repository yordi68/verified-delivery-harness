from __future__ import annotations

from types import SimpleNamespace

import pytest

from harness.config import Settings
from harness.service import HarnessService


@pytest.mark.parametrize(
    "models",
    [
        [],
        ["deterministic-model"],
        ["openai/gpt-4o-mini", "anthropic/claude-3-5-sonnet"],
    ],
)
async def test_describe_uses_settings_models_list(models):
    settings = SimpleNamespace(
        harness_name="forge",
        harness_version="0.1.0",
        repo_url="https://github.com/example/verified-delivery-harness",
        models_list=list(models),
    )
    service = HarnessService(settings, None, None, None)

    described = await service.describe()

    assert described == {
        "contract_version": "1",
        "name": "forge",
        "version": "0.1.0",
        "repo_url": "https://github.com/example/verified-delivery-harness",
        "harnesses": ["forge-custom-orchestrator"],
        "models": models,
    }


async def test_describe_defaults_to_empty_models_without_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work"))
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", "whsec_dGVzdC1zZWNyZXQ=")
    monkeypatch.delenv("HARNESS_MODELS", raising=False)
    settings = Settings(_env_file=None)

    service = HarnessService(settings, None, None, None)
    described = await service.describe()

    assert described["models"] == list(getattr(settings, "models_list", []))
    assert described["models"] == []
