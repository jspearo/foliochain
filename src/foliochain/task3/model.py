"""The chat model of the monthly graph: ``ChatAnthropic``, built by one injectable factory.

The factory reads the model name and the API key from :mod:`foliochain.config` (#2). :meth:`check` only checks
that a key is set (the CLI calls it before anything else); the key is revealed only in :meth:`create`, where the
live client is built. Tests inject a factory that returns a fake model and never needs a key.
"""

from __future__ import annotations

from typing import Protocol

from langchain_core.language_models import BaseChatModel

from foliochain import config

MAX_TOKENS = 1024
AGENT_MAX_TOKENS = 2048


class ModelFactory(Protocol):
    def check(self) -> None:
        """Raise :class:`foliochain.config.MissingApiKeyError` when the model cannot be built."""

    def create(self) -> BaseChatModel: ...


class LiveModelFactory:
    """``ChatAnthropic`` with ``FOLIOCHAIN_MODEL`` and ``ANTHROPIC_API_KEY``; no tools are ever bound to it."""

    def check(self) -> None:
        config.api_key()

    def create(self) -> BaseChatModel:
        return chat_anthropic(MAX_TOKENS)


class LiveAgentModelFactory(LiveModelFactory):
    """``ChatAnthropic`` for the Q&A agent (#10): the same configuration; the agent binds its read-only tools."""

    def create(self) -> BaseChatModel:
        return chat_anthropic(AGENT_MAX_TOKENS)


def chat_anthropic(max_tokens: int) -> BaseChatModel:
    """The one place that reveals the API key: it builds the live client."""
    from langchain_anthropic import ChatAnthropic

    key = config.api_key()
    return ChatAnthropic(model=config.model(), api_key=key.reveal(), max_tokens=max_tokens, max_retries=2)
