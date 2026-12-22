"""Offline settings and production probe contracts. No SSH, provider or Telegram calls."""

import json
import shlex
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app import config, telegram_story_image
from tools import check_telegram_writer_runtime as runtime


@pytest.mark.parametrize("provider", ["openai", "unavailable"])
def test_story_overrides_are_optional_and_do_not_change_ad_or_text_settings(monkeypatch, provider):
    monkeypatch.delenv("TELEGRAM_STORY_IMAGE_PROVIDER", raising=False)
    monkeypatch.delenv("TELEGRAM_STORY_IMAGE_MODEL", raising=False)
    monkeypatch.setenv("CREATIVE_PROVIDER", "unavailable" if provider == "openai" else "openai")
    monkeypatch.setenv("CREATIVE_IMAGE_MODEL", "ad-model")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    original = config.Settings(_env_file=None)
    assert original.telegram_story_image_provider is None and original.telegram_story_image_model is None
    monkeypatch.setenv("TELEGRAM_STORY_IMAGE_PROVIDER", f" {provider.upper()} ")
    monkeypatch.setenv("TELEGRAM_STORY_IMAGE_MODEL", " gpt-image-2 ")
    settings = config.Settings(_env_file=None)
    assert settings.telegram_story_image_provider == provider
    assert settings.telegram_story_image_model == "gpt-image-2"
    assert settings.creative_provider == original.creative_provider
    assert settings.creative_image_model == "ad-model"
    assert settings.llm_provider == "mock"


def test_unknown_story_provider_rejected(monkeypatch):
    monkeypatch.setenv("TELEGRAM_STORY_IMAGE_PROVIDER", "invalid")
    with pytest.raises(ValidationError, match="TELEGRAM_STORY_IMAGE_PROVIDER"):
        config.Settings(_env_file=None)


def test_only_api_gets_production_story_defaults():
    compose = (Path(__file__).resolve().parents[1] / "docker-compose.prod.yml").read_text()
    before, rest = compose.split("\n  api:\n", 1)
    api, workers = rest.split("\n  paid-control-worker:\n", 1)
    assert "<<: *partizan-environment" in api
    assert "TELEGRAM_STORY_IMAGE_PROVIDER: ${TELEGRAM_STORY_IMAGE_PROVIDER:-openai}" in api
    assert "TELEGRAM_STORY_IMAGE_MODEL: ${TELEGRAM_STORY_IMAGE_MODEL:-gpt-image-2}" in api
    assert "TELEGRAM_STORY_IMAGE_" not in before + workers
    assert "CREATIVE_PROVIDER:" not in api and "LLM_PROVIDER:" not in api


@pytest.mark.parametrize("unexpected_error", [False, True])
def test_api_probe_tolerates_unavailable_story_provider(monkeypatch, capsys, unexpected_error):
    settings = SimpleNamespace(
        telegram_writer_v18_enabled=True, persisted_voice_writer_enabled=False, openai_api_key="private-test"
    )
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    probe = Mock(return_value={"configuration": "STORY_IMAGES_DISABLED"})
    if unexpected_error:
        probe.side_effect = RuntimeError(settings.openai_api_key)
    monkeypatch.setattr(telegram_story_image, "configuration_report", probe)
    monkeypatch.setenv("DEPLOY_HOST", "example.invalid")
    monkeypatch.setenv("DEPLOY_PATH", "/example")
    monkeypatch.setenv("PARTIZAN_RELEASE_SHA", "a" * 40)

    def local_probe(command, **kwargs):
        parts = shlex.split(command[-1])
        assert parts[-1] == parts[parts.index("-T") + 1]
        monkeypatch.setattr(sys, "argv", ["-c", parts[-1]])
        with redirect_stdout(StringIO()) as stdout:
            exec(parts[-2], {})
        return SimpleNamespace(stdout=stdout.getvalue())

    monkeypatch.setattr(runtime.subprocess, "run", local_probe)
    runtime.main()
    output = capsys.readouterr().out
    assert "private-test" not in output
    probe.assert_called_once_with()
    api, paid, autonomous = json.loads(output)["telegram_writer_runtime"]
    assert api["service"] == "api"
    assert api["telegram_story_images"]["configuration"] == (
        "PROBE_UNAVAILABLE" if unexpected_error else "STORY_IMAGES_DISABLED"
    )
    assert "telegram_story_images" not in paid and "telegram_story_images" not in autonomous
