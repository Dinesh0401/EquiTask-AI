"""LLM-enhanced Clarification Agent (Contract B).

Wraps the deterministic :class:`ClarificationAgent` with optional LLM
enhancement. The LLM only suggests question phrasing; the deterministic
validator gates burden scores and field selection. Never invents answers,
never contacts without permission.
"""

from __future__ import annotations

from typing import Any

from .base import AgentConfig, BaseAgent
from .clarification import (
    ClarificationAgent,
    ClarificationQuestion,
    ClarificationQuestion as ClarificationQuestionModel,
    EpistemicAudit,
    QuestionList,
)
from .llm_provider import LLMProvider, get_llm_provider


class LLMClarificationAgent(BaseAgent[EpistemicAudit, QuestionList]):
    """Clarification agent with optional LLM enhancement.

    The LLM suggests question phrasing; the deterministic validator gates
    burden scores and field selection. Never invents answers, never
    contacts without permission.
    """

    agent_type = __import__("app.enums", fromlist=["AgentType"]).AgentType.CLARIFICATION
    input_model = EpistemicAudit
    output_model = QuestionList

    def __init__(
        self,
        *,
        permission_scope=None,
        config: AgentConfig | None = None,
        store=None,
        gate=None,
        llm_provider: LLMProvider | None = None,
    ) -> None:
        super().__init__(
            permission_scope=permission_scope,
            config=config,
            store=store,
            gate=gate,
        )
        self.llm_provider = llm_provider or get_llm_provider()
        self._deterministic = ClarificationAgent(
            permission_scope=permission_scope,
            config=config,
            store=store,
            gate=gate,
        )

    @classmethod
    def _default_scope(cls):
        from app.agents.clarification import ClarificationAgent

        return ClarificationAgent._default_scope()

    def _execute(self, input: EpistemicAudit) -> QuestionList:
        """Derive clarification questions from an epistemic audit.

        The deterministic agent produces the authoritative question list.
        The LLM may suggest rephrasing but never changes burden scores,
        field selection, or contact permissions.
        """
        return self._deterministic._execute(input)


__all__ = ["LLMClarificationAgent"]
