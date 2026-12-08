"""Run configuration: the model name and the Claude API key, read from the environment.

The key is set per run by ``scripts/Invoke-Foliochain.ps1`` (from Bitwarden), never from a ``.env`` file.
It is wrapped in :class:`ApiKey`, so it only leaves as plaintext through an explicit ``reveal()`` call.
"""

from __future__ import annotations

import os

MODEL_ENV = "FOLIOCHAIN_MODEL"
API_KEY_ENV = "ANTHROPIC_API_KEY"
DEFAULT_MODEL = "claude-sonnet-5-5"
LAUNCHER = "scripts/Invoke-Foliochain.ps1"

_REDACTED = "ApiKey(<redacted>)"


class MissingApiKeyError(RuntimeError):
    """``ANTHROPIC_API_KEY`` is not set for this run."""

    def __init__(self) -> None:
        super().__init__(
            f"{API_KEY_ENV} is not set. Start live runs through {LAUNCHER} <command> [args...], "
            "which takes the key from Bitwarden and gives it only to that command."
        )


class ApiKey:
    """A Claude API key that never shows itself when formatted or logged."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        """Return the plaintext key. Call this only where the API client is built."""
        return self._value

    def __repr__(self) -> str:
        return _REDACTED

    __str__ = __repr__

    def __format__(self, format_spec: str) -> str:
        return _REDACTED


def model() -> str:
    """The Claude model to use: ``FOLIOCHAIN_MODEL``, or the default when unset or blank."""
    value = os.environ.get(MODEL_ENV, "").strip()
    return value or DEFAULT_MODEL


def api_key() -> ApiKey:
    """The Claude API key from ``ANTHROPIC_API_KEY``; raises :class:`MissingApiKeyError` when unset or blank."""
    value = os.environ.get(API_KEY_ENV, "").strip()
    if not value:
        raise MissingApiKeyError()
    return ApiKey(value)
