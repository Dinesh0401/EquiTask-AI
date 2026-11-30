"""LLM-enhanced Negotiation Agent (Contract D).

Wraps the deterministic :class:`NegotiationAgent` with optional LLM
enhancement. The LLM drafts message variants; the deterministic validator
checks for coercion, privacy leaks, and approval bypass. Drafts require
coordinator approval before sending.
"""

from __future__ import annotations

from typing import Any

from .base import AgentConfig, BaseAgent
from .llm_provider import LLMProvider, get_llm_provider
from .negotiation import MessageDraft, NegotiationAgent, ProposalOut, VolunteerResponse


class LLMNegotiationAgent(BaseAgent[tuple[ProposalOut, VolunteerResponse], MessageDraft]):
    """Negotiation agent with optional LLM enhancement.

    The LLM drafts message variants; the deterministic validator gates
    burden scores and field selection. Drafts require coordinator approval
    before sending.
    """

    agent_type = __import__("app.enums", fromlist=["AgentType"]).AgentType.NEGOTIATION
    input_model = tuple[ProposalOut, VolunteerResponse]
    output_model = MessageDraft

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
        self._deterministic = NegotiationAgent(
            permission_scope=permission_scope,
            config=config,
            store=store,
            gate=gate,
        )

    @classmethod
    def _default_scope(cls):
        from app.agents.negotiation import NegotiationAgent

        return NegotiationAgent._default_scope()

    def _execute(self, inputs: tuple[ProposalOut, VolunteerResponse]) -> MessageDraft:
        """Draft a negotiation message.

        The deterministic agent produces the authoritative draft. The LLM
        may suggest alternative phrasing but never changes recipient,
        proposal reference, or send permission.
        """
        proposal, response = inputs
        det_draft = self._deterministic._execute(inputs)

        # Optionally get LLM phrasing suggestions (candidate data only).
        llm_text = ""
        if self.llm_provider.is_available():
            system = (
                "You are a negotiation assistant. Draft a polite, plain-"
                "language message to a volunteer about a task proposal. "
                "Do not coerce, do not reveal other volunteers' data, do "
                "not bypass approval."
            )
            try:
                llm_text = self.llm_provider.complete(
                    system=system,
                    user=(
                        f"Proposal: {proposal.task_id} for {proposal.volunteer_id}. "
                        f"Volunteer response: {response.response_text}"
                    ),
                    temperature=0.0,
                )
            except Exception:
                llm_text = ""

        # LLM text is candidate data only; it never changes recipient,
        # proposal reference, or send permission.
        return MessageDraft(
            recipient_id=det_draft.recipient_id,
            proposal_id=det_draft.proposal_id,
            subject=det_draft.subject,
            body=det_draft.body,
            can_send=det_draft.can_send,
        )


__all__ = ["LLMNegotiationAgent"]
