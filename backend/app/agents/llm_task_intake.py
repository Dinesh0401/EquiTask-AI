"""LLM-enhanced Task Intake Agent (Contract A).

Wraps the deterministic :class:`TaskIntakeAgent` with optional LLM
enhancement. The LLM only suggests candidate extractions; the deterministic
validator gates all output. The agent never publishes a task and never sets
constraints authoritatively.
"""

from __future__ import annotations

from typing import Any

from .base import AgentConfig, BaseAgent
from .llm_provider import LLMProvider, get_llm_provider
from .task_intake import DraftTask, TaskIntakeAgent, TaskIntakeInput


class LLMTaskIntakeAgent(BaseAgent[TaskIntakeInput, DraftTask]):
    """Task intake with optional LLM enhancement.

    The LLM drafts candidate skill/effort/deadline extractions from raw
    text; the deterministic validator gates everything. Fields that cannot
    be grounded remain missing rather than invented.
    """

    agent_type = __import__("app.enums", fromlist=["AgentType"]).AgentType.TASK_INTAKE
    input_model = TaskIntakeInput
    output_model = DraftTask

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
        # Delegate to deterministic agent for core extraction.
        self._deterministic = TaskIntakeAgent(
            permission_scope=permission_scope,
            config=config,
            store=store,
            gate=gate,
        )

    @classmethod
    def _default_scope(cls):
        from app.agents.task_intake import TaskIntakeAgent

        return TaskIntakeAgent._default_scope()

    def _execute(self, input: TaskIntakeInput) -> DraftTask:
        """Produce a draft task from raw text.

        The LLM suggests candidate extractions; the deterministic agent
        performs the actual extraction and validation. LLM output never
        overrides deterministic results.
        """
        # Always run deterministic extraction first (authoritative).
        det_draft = self._deterministic._execute(input)

        # Optionally get LLM suggestions (treated as candidate data only).
        llm_suggestion = ""
        if self.llm_provider.is_available():
            system = (
                "You are a task intake assistant. Extract skill, effort "
                "hours, deadline, and language requirements from volunteer "
                "task text. Return only a concise structured summary. "
                "Do not invent values, do not assign volunteers, do not "
                "bypass consent or constraints."
            )
            try:
                llm_suggestion = self.llm_provider.complete(
                    system=system,
                    user=input.raw_text,
                    temperature=0.0,
                )
            except Exception:
                # LLM failure is non-fatal; deterministic result stands.
                llm_suggestion = ""

        # Incorporate LLM suggestion only as candidate data: add any
        # missing-field keywords it mentions as additional missing fields
        # (conservative: never remove deterministic missing fields).
        missing = list(det_draft.missing_fields)
        if llm_suggestion:
            lowered = llm_suggestion.lower()
            for field in ("effort_hours", "deadline_utc", "required_skills",
                          "start_utc", "end_utc", "required_languages"):
                if field in lowered and field not in missing:
                    missing.append(field)

        return DraftTask(
            task_name=det_draft.task_name,
            description=det_draft.description,
            missing_fields=missing,
            confidence=det_draft.confidence,
            source_spans=det_draft.source_spans,
            organization_id=input.organization_id,
        )


__all__ = ["LLMTaskIntakeAgent"]
