"""Exercise fresh process boundaries, not the calling interpreter's cached configuration."""

import json
import os
import subprocess
import sys

import pytest
from pydantic import ValidationError

from knowledge_factory.pipeline.worker import PersonalPlan


def invoke(home, *args):
    return subprocess.run(
        [sys.executable, "-m", "knowledge_factory", *args],
        env={**os.environ, "KNOWLEDGE_FACTORY_HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(("command", "code"), [("doctor", 0), ("queue-status", 2)])
def test_fresh_diagnostics_do_not_create_their_home(tmp_path, command, code):
    home = tmp_path / "missing"
    result = invoke(home, command)
    assert result.returncode == code
    assert not home.exists()


def test_service_error_does_not_disclose_invalid_settings(tmp_path):
    marker = "SYNTHETIC_PRIVATE_SETTING"
    (tmp_path / "config").mkdir()
    (tmp_path / "config/settings.yaml").write_text(f"processing: {{scan_window: {marker}}}")
    result = invoke(tmp_path, "run")
    assert result.returncode == 1
    assert marker not in result.stdout + result.stderr
    assert "ValidationError" in result.stderr


@pytest.mark.parametrize(
    "options",
    [
        {"processing_budget": "archive", "monthly_budget_usd": "1"},
        {"processing_budget": "monthly", "archive_budget_usd": "1"},
        {"delivery": True, "archive_budget_usd": "1"},
    ],
)
def test_plan_must_not_inherit_a_previous_runs_spending_limit(options):
    price = {"model": "test", "tariff_version": "v1", "input_usd": "1", "output_usd": "0"}
    with pytest.raises(ValidationError, match="budget"):
        PersonalPlan.model_validate_json(
            json.dumps({"prices": {"quick": price, "tts": price}, **options})
        )


def test_downloader_is_installed_and_does_not_inherit_provider_credentials(monkeypatch):
    from knowledge_factory.core.config import AppSettings
    from knowledge_factory.ingest import youtube

    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fixture")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    settings = AppSettings()
    env = youtube._proxy_env(settings)
    assert not {"OPENROUTER_API_KEY", "TELEGRAM_BOT_TOKEN"}.intersection(env)
    args = youtube._yt_dlp_base_args(settings)
    assert {"--ignore-config", "--no-plugin-dirs", "--no-cache-dir"}.issubset(args)
    result = subprocess.run(
        [*args, "--version"], env=env, capture_output=True, timeout=15, check=True
    )
    assert result.stdout.strip()
