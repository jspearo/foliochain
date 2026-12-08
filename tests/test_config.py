import logging

import pytest

from foliochain import config

FAKE_KEY = "sk-ant-fake-0000-test-only"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("FOLIOCHAIN_MODEL", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def test_default_model():
    assert config.model() == "claude-sonnet-5-5"


@pytest.mark.parametrize("value", ["", "   ", "\t\n"])
def test_blank_model_falls_back_to_default(monkeypatch, value):
    monkeypatch.setenv("FOLIOCHAIN_MODEL", value)
    assert config.model() == "claude-sonnet-5-5"


def test_model_override(monkeypatch):
    monkeypatch.setenv("FOLIOCHAIN_MODEL", "claude-haiku-4-5")
    assert config.model() == "claude-haiku-4-5"


def test_model_works_without_key(monkeypatch):
    monkeypatch.setenv("FOLIOCHAIN_MODEL", "claude-haiku-4-5")
    assert config.model() == "claude-haiku-4-5"
    with pytest.raises(config.MissingApiKeyError):
        config.api_key()


@pytest.mark.parametrize("value", [None, "", "   \t\n"], ids=["missing", "empty", "whitespace"])
def test_missing_key_raises(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", value)
    with pytest.raises(config.MissingApiKeyError) as excinfo:
        config.api_key()
    message = str(excinfo.value)
    assert "ANTHROPIC_API_KEY" in message
    assert "scripts/Invoke-Foliochain.ps1" in message


def test_missing_key_message_contains_no_environment_value(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "  ")
    monkeypatch.setenv("FOLIOCHAIN_MODEL", FAKE_KEY)
    with pytest.raises(config.MissingApiKeyError) as excinfo:
        config.api_key()
    assert FAKE_KEY not in str(excinfo.value)
    assert FAKE_KEY not in repr(excinfo.value)


def test_reveal_returns_trimmed_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", f"  {FAKE_KEY}\n")
    key = config.api_key()
    assert isinstance(key, config.ApiKey)
    assert key.reveal() == FAKE_KEY


def test_key_is_redacted_when_formatted(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    key = config.api_key()
    shown = [str(key), repr(key), f"{key}", f"{key!r}", f"{key:>40}", format(key), str([key])]
    for text in shown:
        assert "<redacted>" in text
        for part in (FAKE_KEY, FAKE_KEY[:8], FAKE_KEY[-6:]):
            assert part not in text


def test_key_is_redacted_in_logs(monkeypatch, caplog):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    key = config.api_key()
    with caplog.at_level(logging.INFO, logger="foliochain.test"):
        logging.getLogger("foliochain.test").info("key=%s", key)
        logging.getLogger("foliochain.test").info("key=%r", key)
        logging.getLogger("foliochain.test").info(f"key={key}")
    assert len(caplog.records) == 3
    assert FAKE_KEY not in caplog.text
    assert all("<redacted>" in record.getMessage() for record in caplog.records)
