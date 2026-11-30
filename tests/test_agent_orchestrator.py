"""End-to-end orchestrator tests (Stage 5 of Phase 2.1).

Covers the complete multi-agent workflow::

    Organization describes a task
        -> Task Intake Agent structures it (DraftTask)
        -> Clarification Agent identifies missing requirements (QuestionList)
        -> Allocation Planning Agent requests a constrained solution
           (CP-SAT solver -> proposals)
        -> Negotiation Agent prepares offers (MessageDraft)
        -> Volunteer responds -> state machine records consent
        -> Recovery Agent handles disruptions (RepairDiff)
        -> Audit Agent explains decisions (Explanation)

Agent constraints honoured:
* Agents may interpret, plan, draft, and recommend.
* Agents CANNOT bypass deterministic authorization, consent, or solver
  constraints (validation gate fails closed).
* Durable state handling for consequential operations (AgentRun records,
  idempotency, state-machine transitions).
* A deterministic, testable fallback exists at every step (no LLM required).

These tests use in-memory agent stores and the real deterministic CP-SAT
solver; no database or LLM is required.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.allocation import allocate
from app.domain.state_machine import (
    ProposalState,
    consent_to_proposal_state,
    transition_proposal,
)
from app.agents.base import AgentStatus
from app.enums import AgentType, ConsentState, KnowledgeState, SolverStatus
from app.schemas import (
    AllocationProblem,
    AllocationPolicy,
    ConsentRequest,
    LambdaWeights,
    Preference,
    ProposalOut,
    SkillFact,
    SkillRequirement,
    TaskInput,
    VolunteerInput,
)
from app.agents.base import AgentStatus, InMemoryRunStore
from app.agents.allocation_planning import AllocationPlanningAgent
from app.agents.llm_task_intake import DraftTask, LLMTaskIntakeAgent, TaskIntakeInput
from app.agents.llm_clarification import (
    ClarificationAgent,
    ClarificationQuestion,
    EpistemicAudit,
    QuestionList,
    LLMClarificationAgent,
)
from app.agents.llm_negotiation import (
    LLMNegotiationAgent,
    MessageDraft,
    NegotiationAgent,
    VolunteerResponse,
)
from app.agents.llm_provider import DeterministicLLMProvider, get_llm_provider
from app.agents.orchestrator import (
    Orchestrator,
    OrchestratorInput,
    OrchestratorOutput,
)
from app.agents.recovery import (
    DisruptionEvent,
    RecoveryAgent,
    RecoveryInput,
    RepairDiff,
)
from app.agents.audit_explanation import (
    AuditExplanationAgent,
    AuditExplanationInput,
    Explanation,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def _task_input(
    task_id: str,
    effort_hours: float = 4.0,
    skill: str = "translation",
    proficiency: int = 50,
) -> TaskInput:
    now = _now()
    return TaskInput(
        id=task_id,
        organization_id="org-1",
        required_skills=[
            SkillRequirement(skill=skill, min_proficiency=proficiency, mandatory=True)
        ],
        effort_hours=effort_hours,
        start_utc=now,
        end_utc=now + timedelta(days=2),
        deadline_utc=now + timedelta(days=3),
        max_assignees=1,
        value=100,
        acceptance_criteria_present=True,
        organization_verified=True,
    )


def _volunteer_input(
    volunteer_id: str,
    capacity_hours: float = 10.0,
    skills=None,
    availability_state: KnowledgeState = KnowledgeState.KNOWN_TRUE,
    languages=None,
    consent_by_task=None,
    preference_by_task=None,
    contact_permitted: bool = True,
) -> VolunteerInput:
    return VolunteerInput(
        id=volunteer_id,
        capacity_hours=capacity_hours,
        committed_hours=0.0,
        skills=skills or [
            SkillFact(skill="translation", proficiency=80, state=KnowledgeState.KNOWN_TRUE)
        ],
        availability_state=availability_state,
        languages=languages or ["en"],
        preference_by_task=preference_by_task or {},
        consent_by_task=consent_by_task or {},
        contact_permitted=contact_permitted,
    )


def _problem(
    volunteers,
    tasks,
    mode="FAIRNESS_AWARE",
    locked_assignments=None,
) -> AllocationProblem:
    return AllocationProblem(
        volunteers=volunteers,
        tasks=tasks,
        mode=mode,
        policy=AllocationPolicy(
            lambdas=LambdaWeights(
                workload_unfairness=1.0,
                opportunity_unfairness=1.0,
                uncertainty_risk=3.0,
                coordination_overhead=2.0,
                disruption=5.0,
            )
        ),
        locked_assignments=locked_assignments or [],
    )


# ---------------------------------------------------------------------------
# Stage 5: End-to-end agent workflow tests
# ---------------------------------------------------------------------------


def test_task_intake_structures_raw_description_into_draft():
    """Contract A: raw text -> DraftTask. The agent proposes, never publishes."""
    agent = LLMTaskIntakeAgent()
    store = InMemoryRunStore()
    agent.store = store

    raw = "Task: review the welcome document. Needs about 4 hours of work by Friday."
    result = agent.run(
        TaskIntakeInput(raw_text=raw, organization_id="org-1"),
        trace_id="trace-intake-1",
    )

    draft = result.output
    assert isinstance(draft, DraftTask)
    assert draft.organization_id == "org-1"
    # Fields not grounded in the text are reported missing, not invented.
    assert "deadline_utc" in draft.missing_fields
    assert "required_skills" in draft.missing_fields
    assert result.status == AgentStatus.COMPLETED
    # Audit record written; no task published (no side effect).
    runs = store.list()
    assert any(r.status == AgentStatus.COMPLETED for r in runs)
    assert all(r.agent_type == AgentType.TASK_INTAKE for r in runs)


def test_clarification_derives_questions_from_epistemic_states():
    """Contract B: EpistemicAudit -> QuestionList. No answer is invented."""
    agent = LLMClarificationAgent()
    store = InMemoryRunStore()
    agent.store = store

    audit = EpistemicAudit(
        volunteer_id="vol-1",
        task_id="task-1",
        unknown_fields=["availability"],
        stale_fields=["skill.translation"],
        contact_permitted=True,
    )
    result = agent.run(audit, trace_id="trace-clarify-1")

    qlist = result.output
    assert isinstance(qlist, QuestionList)
    assert qlist.volunteer_id == "vol-1"
    assert qlist.task_id == "task-1"
    assert len(qlist.questions) == 2
    assert all(isinstance(q, ClarificationQuestion) for q in qlist.questions)
    assert result.status == AgentStatus.COMPLETED


def test_clarification_respects_contact_permission():
    """Contract B: no questions when contact is not permitted (forbidden)."""
    agent = LLMClarificationAgent()
    store = InMemoryRunStore()
    agent.store = store

    audit = EpistemicAudit(
        volunteer_id="vol-1",
        task_id="task-1",
        unknown_fields=["availability"],
        stale_fields=[],
        contact_permitted=False,
    )
    result = agent.run(audit, trace_id="trace-clarify-2")

    qlist = result.output
    assert isinstance(qlist, QuestionList)
    assert qlist.questions == []
    assert qlist.total_burden == 0
    assert result.status == AgentStatus.COMPLETED


def test_allocation_planning_calls_deterministic_solver_and_returns_proposals():
    """Contract C: AllocationProblem -> SolverRequest -> solver proposals."""
    agent = AllocationPlanningAgent()
    store = InMemoryRunStore()
    agent.store = store

    problem = _problem(
        volunteers=[_volunteer_input("v1")],
        tasks=[_task_input("t1")],
    )
    result = agent.run(problem, trace_id="trace-alloc-1")

    assert result.status == AgentStatus.COMPLETED
    # Re-run allocate directly to confirm a proposal exists for this problem.
    direct = allocate(problem)
    assert direct.status in (
        SolverStatus.OPTIMAL_PROPOSALS,
        SolverStatus.FEASIBLE_PROPOSALS,
    )
    assert len(direct.proposals) == 1


def test_allocation_planning_respects_consent_gates():
    """Contract C: declined consent excludes a volunteer (hard constraint)."""
    agent = AllocationPlanningAgent()
    store = InMemoryRunStore()
    agent.store = store

    problem = _problem(
        volunteers=[
            _volunteer_input(
                "v1", consent_by_task={"t1": ConsentState.DECLINED}
            )
        ],
        tasks=[_task_input("t1")],
    )
    result = agent.run(problem, trace_id="trace-alloc-2")
    assert result.status == AgentStatus.COMPLETED
    # The solver returns no feasible proposal (consent gate excludes v1).
    direct = allocate(problem)
    assert direct.status == SolverStatus.NO_FEASIBLE_PROPOSAL
    assert len(direct.proposals) == 0


def test_negotiation_drafts_message_without_mutating_state():
    """Contract D: (Proposal, VolunteerResponse) -> MessageDraft; no state change."""
    agent = LLMNegotiationAgent()
    store = InMemoryRunStore()
    agent.store = store

    proposal = ProposalOut(
        volunteer_id="vol-1",
        task_id="task-1",
        fit_score=85,
        risk_score=0.1,
        reasons=["hard_gates_passed"],
    )
    response = VolunteerResponse(
        volunteer_id="vol-1",
        proposal_id="proposal-1",
        action="accept",
        response_text="I can do this task.",
    )
    result = agent.run((proposal, response), trace_id="trace-negotiate-1")

    draft = result.output
    assert isinstance(draft, MessageDraft)
    assert draft.recipient_id == "vol-1"
    assert draft.proposal_id == "task-1"
    assert draft.can_send is False  # requires coordinator review before sending
    assert "pressure" not in (draft.subject + " " + draft.body).lower()
    # No proposal-state transition occurred (agent does not mutate state).
    assert result.status == AgentStatus.COMPLETED


def test_state_machine_records_consent_transitions():
    """The state machine records consent: OFFERED -> ACCEPTED / DECLINED."""
    state = ProposalState.OFFERED

    accepted = transition_proposal(state, ProposalState.ACCEPTED)
    assert accepted == ProposalState.ACCEPTED

    state = ProposalState.OFFERED
    declined = transition_proposal(state, ProposalState.DECLINED)
    assert declined == ProposalState.DECLINED

    # ConsentState maps to proposal states.
    assert consent_to_proposal_state(ConsentState.ACCEPTED) == ProposalState.ACCEPTED
    assert consent_to_proposal_state(ConsentState.DECLINED) == ProposalState.DECLINED
    assert consent_to_proposal_state(ConsentState.WITHDRAWN) == ProposalState.EXPIRED

    # Invalid transitions are rejected (durable, testable state handling).
    from app.domain.state_machine import InvalidTransition

    with pytest.raises(InvalidTransition):
        transition_proposal(ProposalState.DECLINED, ProposalState.ACCEPTED)


def test_recovery_produces_repair_diff_without_silent_modification():
    """Contract E: withdrawal -> RepairDiff (kept / released / proposed)."""
    agent = RecoveryAgent()
    store = InMemoryRunStore()
    agent.store = store

    problem = _problem(
        volunteers=[_volunteer_input("v1"), _volunteer_input("v2")],
        tasks=[_task_input("t1"), _task_input("t2")],
        locked_assignments=[
            {
                "assignment_id": "asg-1",
                "volunteer_id": "v1",
                "task_id": "t1",
                "change_permitted": False,
                "reconfirmation_recorded": False,
            },
            {
                "assignment_id": "asg-2",
                "volunteer_id": "v2",
                "task_id": "t2",
                "change_permitted": False,
                "reconfirmation_recorded": False,
            },
        ],
    )
    disruption = DisruptionEvent(
        event_type="WITHDRAWAL",
        assignment_id="asg-1",
        occurred_at=_now(),
        note="Volunteer withdrew mid-allocation.",
    )
    result = agent.run(
        RecoveryInput(disruption=disruption, current_state=problem),
        trace_id="trace-recovery-1",
    )

    diff = result.output
    assert isinstance(diff, RepairDiff)
    # v1's t1 released; v2's t2 kept (accepted commitments frozen).
    assert any(a["task_id"] == "t1" for a in diff.released)
    assert any(a["task_id"] == "t2" for a in diff.kept)
    assert diff.requires_reconfirmation is True
    assert "frozen" in diff.note.lower() or "unchanged" in diff.note.lower()
    assert result.status == AgentStatus.COMPLETED


def test_audit_explains_from_permitted_evidence_only():
    """Contract F: AllocationResult -> Explanation, no private data, no guarantees."""
    agent = AuditExplanationAgent()
    store = InMemoryRunStore()
    agent.store = store

    result = allocate(
        _problem(volunteers=[_volunteer_input("v1")], tasks=[_task_input("t1")])
    )
    explanation = agent.run(
        AuditExplanationInput(
            result=result, permitted_evidence={"solver_output": True}
        ),
        trace_id="trace-audit-1",
    ).output

    assert isinstance(explanation, Explanation)
    assert explanation.status == result.status.value
    assert len(explanation.segments) >= 1
    # Disclaimers clarify proposals are not assignments.
    assert any("not assignments" in d for d in explanation.disclaimers)
    # No claim of unverified guarantees (word-boundary: "uncertainty" != "certain").
    joined = " ".join(s.text for s in explanation.segments) + " " + " ".join(
        explanation.disclaimers
    )
    import re

    for token in ("guaranteed", "optimal", "provably fair", "certain"):
        assert not re.search(r"\b" + re.escape(token) + r"\b", joined.lower())
    assert result.status == SolverStatus.OPTIMAL_PROPOSALS


def test_full_workflow_end_to_end():
    """Complete workflow: intake -> clarify -> allocate -> negotiate -> consent
    -> recover -> explain, with agent constraints enforced throughout."""
    # --- 1. Organization describes a task -> Task Intake Agent structures it.
    intake = LLMTaskIntakeAgent()
    intake_store = InMemoryRunStore()
    intake.store = intake_store

    raw = (
        "Task: review the welcome document. Required skill: translation. "
        "Effort: 4 hours. Deadline: 2026-12-05."
    )
    draft = intake.run(
        TaskIntakeInput(raw_text=raw, organization_id="org-1"),
        trace_id="trace-e2e-intake",
    ).output
    assert isinstance(draft, DraftTask)
    assert draft.organization_id == "org-1"

    # --- 2. Build the allocation problem (draft fields filled by org).
    now = _now()
    task = TaskInput(
        id="t-e2e",
        organization_id="org-1",
        required_skills=[
            SkillRequirement(skill="translation", min_proficiency=60, mandatory=True)
        ],
        effort_hours=4.0,
        start_utc=now,
        end_utc=now + timedelta(days=2),
        deadline_utc=now + timedelta(days=5),
        max_assignees=1,
        value=100,
        acceptance_criteria_present=True,
        organization_verified=True,
    )
    volunteer = _volunteer_input(
        "v-e2e",
        skills=[
            SkillFact(
                skill="translation", proficiency=85, state=KnowledgeState.UNKNOWN
            )
        ],
        availability_state=KnowledgeState.UNKNOWN,
    )
    problem = _problem(volunteers=[volunteer], tasks=[task])

    # --- 3. Clarification Agent reads epistemic states -> QuestionList.
    clarify = LLMClarificationAgent()
    clarify_store = InMemoryRunStore()
    clarify.store = clarify_store
    epistemic = EpistemicAudit(
        volunteer_id="v-e2e",
        task_id="t-e2e",
        unknown_fields=["availability", "skill.translation"],
        stale_fields=[],
        contact_permitted=True,
    )
    qlist = clarify.run(epistemic, trace_id="trace-e2e-clarify").output
    assert isinstance(qlist, QuestionList)
    assert len(qlist.questions) == 2  # availability + skill

    # --- 4. Allocation Planning Agent -> CP-SAT solver -> proposals.
    alloc = AllocationPlanningAgent()
    alloc_store = InMemoryRunStore()
    alloc.store = alloc_store
    sol_req = alloc.run(problem, trace_id="trace-e2e-alloc").output
    from app.agents.allocation_planning import SolverRequest

    assert isinstance(sol_req, SolverRequest)
    result = allocate(problem)
    assert result.status in (
        SolverStatus.OPTIMAL_PROPOSALS,
        SolverStatus.FEASIBLE_PROPOSALS,
    )
    assert len(result.proposals) == 1
    proposal = result.proposals[0]
    assert proposal.volunteer_id == "v-e2e"
    assert proposal.task_id == "t-e2e"

    # --- 5. Negotiation Agent prepares offer; volunteer accepts.
    negotiate = LLMNegotiationAgent()
    negotiate_store = InMemoryRunStore()
    negotiate.store = negotiate_store
    proposal_out = ProposalOut(
        volunteer_id=proposal.volunteer_id,
        task_id=proposal.task_id,
        fit_score=proposal.fit_score,
        risk_score=proposal.risk_score,
        reasons=list(proposal.reasons),
    )
    response = VolunteerResponse(
        volunteer_id="v-e2e",
        proposal_id="proposal-e2e",
        action="accept",
        response_text="I accept the assignment.",
    )
    draft_msg = negotiate.run(
        (proposal_out, response), trace_id="trace-e2e-negotiate"
    ).output
    assert isinstance(draft_msg, MessageDraft)
    assert draft_msg.can_send is False  # coordinator review required

    # --- 6. State machine records consent -> ACCEPTED.
    state = transition_proposal(ProposalState.OFFERED, ProposalState.ACCEPTED)
    assert state == ProposalState.ACCEPTED

    # --- 7. A withdrawal triggers safe recovery (repair diff, kept frozen).
    recover = RecoveryAgent()
    recover_store = InMemoryRunStore()
    recover.store = recover_store
    repair_problem = _problem(
        volunteers=[volunteer],
        tasks=[task],
        locked_assignments=[
            {
                "assignment_id": "asg-e2e",
                "volunteer_id": "v-e2e",
                "task_id": "t-e2e",
                "change_permitted": False,
                "reconfirmation_recorded": False,
            }
        ],
    )
    disruption = DisruptionEvent(
        event_type="WITHDRAWAL",
        assignment_id="asg-e2e",
        occurred_at=now + timedelta(hours=2),
        note="Volunteer withdrew.",
    )
    diff = recover.run(
        RecoveryInput(disruption=disruption, current_state=repair_problem),
        trace_id="trace-e2e-recover",
    ).output
    assert isinstance(diff, RepairDiff)
    assert any(a["task_id"] == "t-e2e" for a in diff.released)

    # --- 8. Audit Explanation Agent explains the decision.
    explain = AuditExplanationAgent()
    explain_store = InMemoryRunStore()
    explain.store = explain_store
    explanation = explain.run(
        AuditExplanationInput(
            result=result, permitted_evidence={"solver_output": True}
        ),
        trace_id="trace-e2e-explain",
    ).output
    assert isinstance(explanation, Explanation)
    assert explanation.policy_version  # recorded for audit trail

    # Every agent wrote an audit record; no agent mutated state silently.
    for store_obj, agent_type in [
        (intake_store, AgentType.TASK_INTAKE),
        (clarify_store, AgentType.CLARIFICATION),
        (alloc_store, AgentType.ALLOCATION_PLANNING),
        (negotiate_store, AgentType.NEGOTIATION),
        (recover_store, AgentType.RECOVERY),
        (explain_store, AgentType.AUDIT_EXPLANATION),
    ]:
        runs = store_obj.list()
        assert runs, f"No audit record for {agent_type}"
        assert all(r.status == AgentStatus.COMPLETED for r in runs)


def test_orchestrator_runs_complete_workflow():
    """Orchestrator runs the full pipeline end-to-end."""
    orch = Orchestrator()
    input = OrchestratorInput(
        raw_task_text=(
            "Task: translate the welcome document. Required skill: translation. "
            "Effort: 4 hours. Deadline: 2026-12-05."
        ),
        organization_id="org-1",
        volunteer_skills=[{"skill": "translation", "proficiency": 80}],
        volunteer_availability_state=KnowledgeState.UNKNOWN,
        volunteer_languages=["en"],
        volunteer_contact_permitted=True,
        volunteer_capacity_hours=10.0,
        tasks=[
            {
                "id": "t-e2e",
                "organization_id": "org-1",
                "required_skills": [
                    {
                        "skill": "translation",
                        "min_proficiency": 60,
                        "mandatory": True,
                    }
                ],
                "effort_hours": 4.0,
            }
        ],
    )
    result = orch.run(input)

    assert isinstance(result, OrchestratorOutput)
    assert result.trace_id is not None
    assert result.draft_task is not None
    assert result.draft_task.organization_id == "org-1"
    assert result.questions is not None
    assert len(result.questions.questions) >= 1
    assert result.proposals is not None
    assert len(result.proposals) >= 1
    assert result.messages is not None
    assert result.explanation is not None
    assert result.explanation.policy_version
    assert result.all_agent_runs_completed is True
    assert len(result.audit_trail) >= 7  # one per agent step


def test_llm_provider_is_deterministic():
    """LLM provider is deterministic and requires no external API calls."""
    provider = get_llm_provider("deterministic")
    assert provider.is_available()

    r1 = provider.complete(
        system="system",
        user="assign volunteer to task",
        temperature=0.0,
    )
    r2 = provider.complete(
        system="system",
        user="assign volunteer to task",
        temperature=0.0,
    )
    assert r1 == r2  # deterministic output


def test_llm_provider_falls_back_to_deterministic():
    """Orchestrator works with deterministic provider (no external LLM needed)."""
    provider = DeterministicLLMProvider()
    orch = Orchestrator(llm_provider=provider)
    input = OrchestratorInput(
        raw_task_text="Task: review document. Effort: 2 hours.",
        organization_id="org-1",
        volunteer_skills=[{"skill": "translation", "proficiency": 70}],
        tasks=[{"id": "t1", "organization_id": "org-1", "effort_hours": 2.0}],
    )
    result = orch.run(input)
    assert isinstance(result, OrchestratorOutput)
    assert result.draft_task is not None
    assert result.proposals is not None


__all__ = [
    "test_task_intake_structures_raw_description_into_draft",
    "test_clarification_derives_questions_from_epistemic_states",
    "test_clarification_respects_contact_permission",
    "test_allocation_planning_calls_deterministic_solver_and_returns_proposals",
    "test_allocation_planning_respects_consent_gates",
    "test_negotiation_drafts_message_without_mutating_state",
    "test_state_machine_records_consent_transitions",
    "test_recovery_produces_repair_diff_without_silent_modification",
    "test_audit_explains_from_permitted_evidence_only",
    "test_full_workflow_end_to_end",
    "test_orchestrator_runs_complete_workflow",
    "test_llm_provider_is_deterministic",
    "test_llm_provider_falls_back_to_deterministic",
]
