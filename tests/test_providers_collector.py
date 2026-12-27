import json
import os
from pathlib import Path

import pytest

from backend.cache import clear_cache, clear_cache_prefixes
from backend.collectors.model_analytics import collect_model_analytics
from backend.collectors.model_info import _read_models_cache, collect_model_info
from backend.collectors.providers import collect_providers


def _write_config(hermes_dir: Path, provider: str, model: str) -> None:
    (hermes_dir / "config.yaml").write_text(
        f"model:\n  provider: {provider}\n  default: {model}\n",
        encoding="utf-8",
    )


def test_providers_warn_when_configured_provider_has_no_available_key(tmp_path: Path, monkeypatch) -> None:
    clear_cache()
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _write_config(tmp_path, "anthropic", "claude-sonnet-4-6")
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-openai\n", encoding="utf-8")
    (tmp_path / "models_dev_cache.json").write_text(
        json.dumps({"anthropic": {"models": {"claude-sonnet-4-6": {"tool_call": True}}}}),
        encoding="utf-8",
    )

    state = collect_providers(str(tmp_path))

    assert state.config_provider == "anthropic"
    assert state.config_model == "claude-sonnet-4-6"
    assert "No available key or OAuth token for configured provider 'anthropic'" in state.warnings


def test_providers_warn_for_expired_configured_oauth_and_active_provider_mismatch(tmp_path: Path, monkeypatch) -> None:
    clear_cache()
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _write_config(tmp_path, "anthropic", "claude-sonnet-4-6")
    (tmp_path / "auth.json").write_text(
        json.dumps(
            {
                "active_provider": "openai-codex",
                "providers": {
                    "anthropic": {
                        "access_token": "expired-token",
                        "expires_at": "2000-01-01T00:00:00",
                    },
                    "openai-codex": {"access_token": "live-token"},
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "models_dev_cache.json").write_text(
        json.dumps({"anthropic": {"models": {"claude-sonnet-4-6": {"tool_call": True}}}}),
        encoding="utf-8",
    )

    state = collect_providers(str(tmp_path))
    anthropic = next(provider for provider in state.providers if provider.id == "anthropic")

    assert "Configured provider OAuth is expired" in anthropic.warnings
    assert "Configured provider is 'anthropic' but active OAuth provider is 'openai-codex'" in state.warnings


def test_providers_warn_when_model_metadata_belongs_to_different_provider(tmp_path: Path, monkeypatch) -> None:
    clear_cache()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")
    _write_config(tmp_path, "anthropic", "gpt-5")
    (tmp_path / "models_dev_cache.json").write_text(
        json.dumps({"openai": {"models": {"gpt-5": {"tool_call": True}}}}),
        encoding="utf-8",
    )

    state = collect_providers(str(tmp_path))

    assert "Configured model 'gpt-5' is listed under provider 'openai', not 'anthropic'" in state.warnings


def test_providers_warn_when_configured_model_lacks_tool_metadata(tmp_path: Path, monkeypatch) -> None:
    clear_cache()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")
    _write_config(tmp_path, "anthropic", "claude-text-only")
    (tmp_path / "models_dev_cache.json").write_text(
        json.dumps({"anthropic": {"models": {"claude-text-only": {"tool_call": False}}}}),
        encoding="utf-8",
    )

    state = collect_providers(str(tmp_path))

    assert "Configured model 'claude-text-only' does not advertise tool-call support in models.dev" in state.warnings


@pytest.mark.parametrize(
    ("key_name", "expect_warning"),
    [("MINIMAX_API_KEY", True), ("MINIMAX_CN_API_KEY", False)],
)
def test_providers_minimax_cn_requires_its_own_key(
    tmp_path: Path, monkeypatch, key_name: str, expect_warning: bool
) -> None:
    clear_cache()
    monkeypatch.setenv("HOME", str(tmp_path))  # ~/.env is also searched for keys
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    monkeypatch.delenv("MINIMAX_CN_API_KEY", raising=False)
    monkeypatch.setenv(key_name, "sk-minimax")
    _write_config(tmp_path, "minimax-cn", "MiniMax-M3")

    state = collect_providers(str(tmp_path))

    warning = "No available key or OAuth token for configured provider 'minimax-cn'"
    assert (warning in state.warnings) is expect_warning


def test_providers_recognize_xai_oauth_config_via_xai_api_key(tmp_path: Path, monkeypatch) -> None:
    clear_cache()
    monkeypatch.setenv("XAI_API_KEY", "xai-key")
    _write_config(tmp_path, "xai-oauth", "grok-4.6")
    (tmp_path / "models_dev_cache.json").write_text(
        json.dumps({"xai": {"models": {"grok-4.6": {"tool_call": True}}}}),
        encoding="utf-8",
    )

    state = collect_providers(str(tmp_path))

    assert state.config_provider == "xai-oauth"
    assert not any("No available key" in warning for warning in state.warnings)


def test_providers_and_model_info_parse_the_model_catalog_once(tmp_path: Path, monkeypatch) -> None:
    clear_cache()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-anthropic")
    _write_config(tmp_path, "anthropic", "claude-new")
    catalog = tmp_path / "models_dev_cache.json"
    old = json.dumps({"anthropic": {"models": {"claude-old": {"tool_call": True, "limit": {"context": 5}}}}})
    catalog.write_text(old, encoding="utf-8")
    reads: list[Path] = []
    read_text = Path.read_text
    monkeypatch.setattr(
        Path, "read_text",
        lambda path, *args, **kwargs: reads.append(path) or read_text(path, *args, **kwargs),
    )

    def warnings_and_found() -> tuple[bool, bool]:
        clear_cache_prefixes({"providers", "model_info"})  # as a log write does
        collect_model_analytics(str(tmp_path))
        return bool(collect_providers(str(tmp_path)).warnings), collect_model_info(str(tmp_path)).found

    assert warnings_and_found() == (True, False)
    assert warnings_and_found() == (True, False)
    assert reads.count(catalog) == 1
    assert _read_models_cache(tmp_path) == json.loads(old)  # no reader changed the shared result

    # Hermes writes a new file and renames it. Here it is as long as the old one.
    replacement = tmp_path / "new.tmp"
    replacement.write_text(old.replace("claude-old", "claude-new"), encoding="utf-8")
    replacement.replace(catalog)
    assert warnings_and_found() == (False, True)


def test_a_model_catalog_that_could_not_be_read_is_tried_again(tmp_path: Path) -> None:
    clear_cache()
    catalog = tmp_path / "models_dev_cache.json"
    catalog.write_text('{"anthropic": ', encoding="utf-8")
    os.utime(catalog, (1_700_000_000, 1_700_000_000))
    assert _read_models_cache(tmp_path) == {}

    catalog.write_text('{"anthropic": {}}', encoding="utf-8")
    os.utime(catalog, (1_700_000_000, 1_700_000_000))
    assert _read_models_cache(tmp_path) == {"anthropic": {}}
