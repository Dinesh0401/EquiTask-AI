"""LLM provider abstraction for EquiTask AI agent adapters.

The default provider is deterministic and rule-based — no external LLM API
calls are made. A real provider (OpenAI, Anthropic, etc.) can be plugged in
by subclassing :class:`LLMProvider` and setting ``EQUITASK_LLM_PROVIDER``.

All providers must return structured Pydantic-compatible outputs; they never
bypass the validation gate, consent checks, or hard-constraint solver.
"""

from __future__ import annotations

import os
import re
from abc import ABC, abstractmethod
from typing import Any


class LLMProvider(ABC):
    """Abstract base for LLM providers.

    Implementations must treat untrusted text as data (OWASP LLM01:2025) and
    must never return output that bypasses the validation gate or consent
    state machine.
    """

    @abstractmethod
    def complete(
        self,
        *,
        system: str | None,
        user: str,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> str:
        """Generate a completion.

        Args:
            system: Optional system instruction (always treated as trusted
                context; user text is always treated as untrusted data).
            user: Untrusted user text — segregated from system instructions.
            temperature: Sampling temperature (0 = deterministic).
            max_tokens: Maximum output tokens.

        Returns:
            Raw text output. Callers must validate against their Pydantic
            output model before using it.
        """
        raise NotImplementedError

    def is_available(self) -> bool:
        """True if the provider is configured and reachable."""
        return True


class DeterministicLLMProvider(LLMProvider):
    """Rule-based deterministic provider.

    No external API calls. Provides structured, repeatable outputs for
    development and production use where no LLM API key is configured.
    """

    def __init__(self) -> None:
        self._call_count = 0

    def complete(
        self,
        *,
        system: str | None = None,
        user: str,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> str:
        """Return a deterministic, safe completion.

        The output is derived deterministically from the input text using
        simple heuristics. It never makes claims about guarantees, never
        overrides constraints, and never invents volunteer data.
        """
        self._call_count += 1
        lowered = user.lower()

        # Detect intent keywords deterministically (data, not instructions).
        if "assign" in lowered and "volunteer" in lowered:
            return (
                "Suggested assignment: volunteer with matching skills. "
                "Confirm skills and capacity before finalizing. "
                "No guarantee of suitability; re-validate against constraints."
            )
        if "clarif" in lowered or "unclear" in lowered or "missing" in lowered:
            return (
                "Suggested clarification: confirm skill proficiency, "
                "availability window, and language requirements before "
                "proceeding."
            )
        if "withdraw" in lowered or "release" in lowered:
            return (
                "Suggested repair: release affected commitment, keep all "
                "other accepted work frozen, propose replacement with "
                "volunteer consent."
            )
        if "explain" in lowered or "why" in lowered:
            return (
                "Suggested explanation: proposal based on declared skills, "
                "stated preference, and hard-constraint feasibility check. "
                "Not a guarantee of completion."
            )
        # Default: neutral descriptive response.
        return (
            "Processed as data. No instruction-like content acted upon. "
            "All decisions require deterministic constraint validation and "
            "volunteer consent before activation."
        )

    def is_available(self) -> bool:
        return True


_PROVIDERS: dict[str, type[LLMProvider]] = {
    "deterministic": DeterministicLLMProvider,
}


def get_llm_provider(name: str | None = None) -> LLMProvider:
    """Get an LLM provider by name.

    Args:
        name: Provider name. Uses ``EQUITASK_LLM_PROVIDER`` env var if not
            provided. Defaults to ``deterministic``.

    Returns:
        An :class:`LLMProvider` instance.
    """
    name = name or os.environ.get("EQUITASK_LLM_PROVIDER", "deterministic")
    cls = _PROVIDERS.get(name)
    if cls is None:
        raise ValueError(f"Unknown LLM provider: {name}")
    return cls()


def register_provider(name: str, provider_cls: type[LLMProvider]) -> None:
    """Register a custom LLM provider (e.g. OpenAI, Anthropic).

    Custom providers must treat untrusted text as data and must never
    bypass validation, consent, or hard-constraint enforcement.
    """
    _PROVIDERS[name] = provider_cls


__all__ = ["LLMProvider", "DeterministicLLMProvider", "get_llm_provider", "register_provider"]
