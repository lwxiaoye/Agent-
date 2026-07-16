import os
from pathlib import Path

import pytest

from settings import Settings, SettingsError


def test_settings_defaults_are_safe(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith(("OPENAI_", "DEEPSEEK_", "CHROMA_", "FLASK_", "APP_", "WEB_SEARCH_", "TAVILY_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))

    settings = Settings.from_env(load_file=False)

    assert settings.deepseek_base_url == "https://api.deepseek.com"
    assert settings.deepseek_model == "deepseek-v4-flash"
    assert settings.chroma_mode == "persistent"
    assert settings.chroma_host == "127.0.0.1"
    assert settings.chroma_port == 8000
    assert settings.database_path == tmp_path / "conversations.sqlite3"
    assert settings.max_message_chars == 4000
    assert settings.flask_debug is False
    assert settings.web_search_enabled is False
    assert settings.web_search_provider == "tavily"
    assert settings.web_search_timeout == 10
    assert settings.web_search_max_results == 3


def test_auth_settings_are_safe_by_default(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AUTH_SESSION_HOURS", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_EMAIL", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_PASSWORD", raising=False)

    settings = Settings.from_env(load_file=False)

    assert settings.auth_session_hours == 12
    assert settings.bootstrap_admin_email == ""


def test_settings_support_legacy_openai_names(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "legacy-secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("OPENAI_MODEL", "legacy-model")

    settings = Settings.from_env(load_file=False)

    assert settings.deepseek_api_key == "legacy-secret"
    assert settings.deepseek_base_url == "https://example.invalid/v1"
    assert settings.deepseek_model == "legacy-model"


def test_settings_repr_redacts_api_key(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "super-secret-value")
    monkeypatch.setenv("TAVILY_API_KEY", "tavily-secret-value")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "bootstrap-secret-value")

    rendered = repr(Settings.from_env(load_file=False))

    assert "super-secret-value" not in rendered
    assert "tavily-secret-value" not in rendered
    assert "bootstrap-secret-value" not in rendered
    assert "***" in rendered


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CHROMA_PORT", "zero"),
        ("MAX_MESSAGE_CHARS", "0"),
        ("AUTH_SESSION_HOURS", "0"),
        ("FLASK_DEBUG", "sometimes"),
    ],
)
def test_settings_reject_invalid_values(monkeypatch, tmp_path, name, value):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(name, value)

    with pytest.raises(SettingsError):
        Settings.from_env(load_file=False)


def test_production_validation_requires_secret_key(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("FLASK_SECRET_KEY", raising=False)

    with pytest.raises(SettingsError, match="FLASK_SECRET_KEY"):
        Settings.from_env(load_file=False).validate()


def test_production_rejects_partial_bootstrap_admin(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("FLASK_SECRET_KEY", "valid-production-secret")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_EMAIL", "Admin@Example.COM")
    monkeypatch.delenv("BOOTSTRAP_ADMIN_PASSWORD", raising=False)

    with pytest.raises(SettingsError, match="BOOTSTRAP_ADMIN"):
        Settings.from_env(load_file=False).validate()


def test_bootstrap_admin_email_is_normalized(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BOOTSTRAP_ADMIN_EMAIL", " Admin@Example.COM ")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "bootstrap-secret")

    settings = Settings.from_env(load_file=False).validate()

    assert settings.bootstrap_admin_email == "admin@example.com"


def test_settings_reject_invalid_chroma_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHROMA_MODE", "automatic")

    with pytest.raises(SettingsError, match="CHROMA_MODE"):
        Settings.from_env(load_file=False).validate()


def test_enabled_web_search_requires_tavily_key(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WEB_SEARCH_ENABLED", "true")
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)

    with pytest.raises(SettingsError, match="TAVILY_API_KEY"):
        Settings.from_env(load_file=False).validate()


def test_web_search_rejects_unknown_provider(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WEB_SEARCH_ENABLED", "true")
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "unknown")
    monkeypatch.setenv("TAVILY_API_KEY", "secret")

    with pytest.raises(SettingsError, match="WEB_SEARCH_PROVIDER"):
        Settings.from_env(load_file=False).validate()


def test_web_search_rejects_more_than_three_results(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WEB_SEARCH_MAX_RESULTS", "4")

    with pytest.raises(SettingsError, match="WEB_SEARCH_MAX_RESULTS"):
        Settings.from_env(load_file=False).validate()
