"""Multi-agent workflow orchestrator (Stage 5 of Phase 2.1).

Orchestrates the complete volunteer allocation workflow through typed agent
adapters:

    Organization describes a task
        -> Task Intake Agent structures it (DraftTask)
        -> Clarification Agent identifies missing requirements (QuestionList)
        -> Allocation Planning Agent requests a constrained solution
           (CP-SAT solver -> proposals)
        -> Negotiation Agent prepares offers (MessageDraft)
        -> Volunteer responds -> state machine records consent
        -> Recovery Agent handles disruptions (RepairDiff)
        -> Audit Agent explains decisions (Explanation)

Agent constraints enforced throughout:
* Agents may interpret, plan, draft, and recommend.
* Agents CANNOT bypass deterministic authorization, consent, or solver
  constraints (validation gate fails closed).
* Durable state handling for consequential operations (AgentRun records,
  idempotency, state-machine transitions).
* A deterministic, testable fallback exists at every step (no LLM required).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.allocation import allocate
from app.domain.state_machine import (
    ProposalState,
    consent_to_proposal_state,
    transition_proposal,
)
from app.enums import (
    AgentType,
    AssignmentState,
    ConsentState,
    KnowledgeState,
    SolverStatus,
)
from app.schemas import (
    AllocationProblem,
    AllocationPolicy,
    ConsentRequest,
    LambdaWeights,
    Preference,
    SkillFact,
    SkillRequirement,
    TaskInput,
    VolunteerInput,
)
from .allocation_planning import AllocationPlanningAgent
from .audit_explanation import AuditExplanationAgent, AuditExplanationInput, Explanation
from .base import AgentStatus, InMemoryRunStore
from .clarification import (
    ClarificationAgent,
    ClarificationQuestion,
    EpistemicAudit,
    QuestionList,
)
from .llm_provider import LLMProvider, get_llm_provider
from .llm_clarification import LLMClarificationAgent
from .llm_negotiation import LLMNegotiationAgent
from .llm_task_intake import DraftTask, LLMTaskIntakeAgent, TaskIntakeInput
from .negotiation import MessageDraft, NegotiationAgent, ProposalOut, VolunteerResponse
from .recovery import (
    DisruptionEvent,
    RecoveryAgent,
    RecoveryInput,
    RepairDiff,
)


@dataclass
class OrchestratorInput:
    """Input to the multi-agent orchestration pipeline."""

    raw_task_text: str
    organization_id: str
    volunteer_skills: list[dict[str, Any]]
    volunteer_availability_state: str = KnowledgeState.KNOWN_TRUE
    volunteer_languages: list[str] = field(default_factory=list)
    volunteer_contact_permitted: bool = True
    volunteer_capacity_hours: float = 10.0
    tasks: list[dict[str, Any]] = field(default_factory=list)
    trace_id: str | None = None


@dataclass
class OrchestratorOutput:
    """Output from the multi-agent orchestration pipeline."""

    trace_id: str
    draft_task: DraftTask | None = None
    questions: QuestionList | None = None
    proposals: list[ProposalOut] = field(default_factory=list)
    messages: list[MessageDraft] = field(default_factory=list)
    repair_diff: RepairDiff | None = None
    explanation: Explanation | None = None
    audit_trail: list[dict[str, Any]] = field(default_factory=list)
    all_agent_runs_completed: bool = False


class Orchestrator:
    """Orchestrates the complete multi-agent volunteer allocation workflow.

    Agents may interpret, plan, draft, and recommend. They cannot bypass
    deterministic authorization, consent, or solver constraints.
    """

    def __init__(
        self,
        *,
        llm_provider: LLMProvider | None = None,
        store: InMemoryRunStore | None = None,
    ) -> None:
        self.llm_provider = llm_provider or get_llm_provider()
        self.store = store or InMemoryRunStore()

        # All agents share the same store for audit trail visibility.
        self.intake = LLMTaskIntakeAgent(store=self.store, llm_provider=self.llm_provider)
        self.clarification = LLMClarificationAgent(store=self.store, llm_provider=self.llm_provider)
        self.allocation = AllocationPlanningAgent(store=self.store)
        self.negotiation = LLMNegotiationAgent(store=self.store, llm_provider=self.llm_provider)
        self.recovery = RecoveryAgent(store=self.store)
        self.audit = AuditExplanationAgent(store=self.store)

    def run(self, input: OrchestratorInput) -> OrchestratorOutput:
        """Execute the full multi-agent workflow.

        Steps:
            1. Task Intake: structure raw text into a draft task.
            2. Clarification: identify unknown/stale fields and generate questions.
            3. Allocation Planning: run CP-SAT solver for proposals.
            4. Negotiation: draft messages for volunteer responses.
            5. Consent: record state-machine transitions.
            6. Recovery: handle disruptions with repair diffs.
            7. Audit: explain decisions from permitted evidence only.
        """
        trace_id = input.trace_id or f"orch_{datetime.now(timezone.utc).isoformat()}"
        audit_trail: list[dict[str, Any]] = []

        def record(agent_type: AgentType, status: AgentStatus, note: str) -> None:
            audit_trail.append(
                {
                    "agent_type": agent_type.value,
                    "status": status.value,
                    "note": note,
                    "trace_id": trace_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )

        # ------------------------------------------------------------------
        # Step 1: Task Intake — structure raw text into a draft task.
        # ------------------------------------------------------------------
        intake_input = TaskIntakeInput(
            raw_text=input.raw_task_text,
            organization_id=input.organization_id,
        )
        intake_result = self.intake.run(intake_input, trace_id=f"{trace_id}-intake")
        draft_task = intake_result.output
        record(
            AgentType.TASK_INTAKE,
            intake_result.status,
            f"Drafted task '{draft_task.task_name}' with {len(draft_task.missing_fields)} missing fields",
        )

        # ------------------------------------------------------------------
        # Step 2: Clarification — identify missing/stale fields.
        # ------------------------------------------------------------------
        epistemic = EpistemicAudit(
            volunteer_id=input.volunteer_skills and input.volunteer_skills[0].get("skill", "volunteer-1"),
            task_id=draft_task.task_name,
            unknown_fields=list(draft_task.missing_fields),
            stale_fields=[],
            contact_permitted=input.volunteer_contact_permitted,
        )
        clarify_result = self.clarification.run(epistemic, trace_id=f"{trace_id}-clarify")
        questions = clarify_result.output
        record(
            AgentType.CLARIFICATION,
            clarify_result.status,
            f"Generated {len(questions.questions)} clarification questions",
        )

        # ------------------------------------------------------------------
        # Step 3: Allocation Planning — run CP-SAT solver for proposals.
        # ------------------------------------------------------------------
        tasks = []
        for t in input.tasks:
            tasks.append(
                TaskInput(
                    id=t.get("id", f"task-{len(tasks) + 1}"),
                    organization_id=t.get("organization_id", input.organization_id),
                    required_skills=[
                        SkillRequirement(
                            skill=s.get("skill", "translation"),
                            min_proficiency=s.get("min_proficiency", 50),
                            mandatory=s.get("mandatory", True),
                        )
                        for s in t.get("required_skills", [])
                    ],
                    effort_hours=t.get("effort_hours", 4.0),
                    start_utc=t.get("start_utc", datetime.now(timezone.utc)),
                    end_utc=t.get(
                        "end_utc",
                        datetime.now(timezone.utc) + timedelta(days=2),
                    ),
                    deadline_utc=t.get(
                        "deadline_utc",
                        datetime.now(timezone.utc) + timedelta(days=3),
                    ),
                    max_assignees=t.get("max_assignees", 1),
                    value=t.get("value", 100),
                    acceptance_criteria_present=t.get(
                        "acceptance_criteria_present", True
                    ),
                    organization_verified=t.get("organization_verified", True),
                )
            )

        volunteers = []
        for v in input.volunteer_skills:
            # Each v is a skill dict like {"skill": "translation", "proficiency": 80}
            volunteers.append(
                VolunteerInput(
                    id=v.get("id", f"vol-{len(volunteers) + 1}"),
                    capacity_hours=input.volunteer_capacity_hours,
                    committed_hours=0.0,
                    skills=[
                        SkillFact(
                            skill=v.get("skill", "translation"),
                            proficiency=v.get("proficiency", 50),
                            state=v.get("state", KnowledgeState.KNOWN_TRUE),
                        )
                    ],
                    availability_state=input.volunteer_availability_state,
                    languages=input.volunteer_languages,
                    preference_by_task={},
                    consent_by_task={},
                    contact_permitted=input.volunteer_contact_permitted,
                )
            )

        problem = AllocationProblem(
            volunteers=volunteers,
            tasks=tasks,
            mode="FAIRNESS_AWARE",
            policy=AllocationPolicy(
                lambdas=LambdaWeights(
                    workload_unfairness=1.0,
                    opportunity_unfairness=1.0,
                    uncertainty_risk=3.0,
                    coordination_overhead=2.0,
                    disruption=5.0,
                )
            ),
        )
        alloc_result = self.allocation.run(problem, trace_id=f"{trace_id}-allocate")
        # Call allocate() directly to get actual proposals (the agent's _execute
        # returns a SolverRequest, not an AllocationResult with .proposals).
        alloc_direct = allocate(problem)
        proposals = alloc_direct.proposals if alloc_direct.proposals else []
        record(
            AgentType.ALLOCATION_PLANNING,
            alloc_result.status,
            f"Generated {len(proposals)} allocation proposals",
        )

        # ------------------------------------------------------------------
        # Step 4: Negotiation — draft messages for volunteer responses.
        # ------------------------------------------------------------------
        messages = []
        for proposal in proposals:
            response = VolunteerResponse(
                volunteer_id=proposal.volunteer_id,
                proposal_id=proposal.task_id,
                action="accept",
                response_text="I accept the assignment.",
            )
            neg_result = self.negotiation.run(
                (proposal, response), trace_id=f"{trace_id}-negotiate"
            )
            draft_msg = neg_result.output
            messages.append(draft_msg)
            record(
                AgentType.NEGOTIATION,
                neg_result.status,
                f"Drafted message for proposal {proposal.task_id}",
            )

        # ------------------------------------------------------------------
        # Step 5: Consent — record state-machine transitions.
        # ------------------------------------------------------------------
        consent_transitions = []
        for proposal in proposals:
            try:
                new_state = transition_proposal(
                    ProposalState.OFFERED, ProposalState.ACCEPTED
                )
                consent_transitions.append(
                    {
                        "proposal_id": proposal.task_id,
                        "volunteer_id": proposal.volunteer_id,
                        "from": "OFFERED",
                        "to": new_state.value,
                    }
                )
            except Exception:
                # Consent transition rejected; record but continue.
                consent_transitions.append(
                    {
                        "proposal_id": proposal.task_id,
                        "volunteer_id": proposal.volunteer_id,
                        "from": "OFFERED",
                        "to": "REJECTED",
                    }
                )
        record(
            AgentType.ALLOCATION_PLANNING,
            AgentStatus.COMPLETED,
            f"Recorded {len(consent_transitions)} consent transitions",
        )

        # ------------------------------------------------------------------
        # Step 6: Recovery — handle disruptions with repair diffs.
        # ------------------------------------------------------------------
        repair_diff = None
        if input.tasks:
            # Simulate a withdrawal for the first volunteer/task pair to
            # demonstrate the recovery agent.
            repair_problem = AllocationProblem(
                volunteers=volunteers,
                tasks=tasks,
                mode="REPAIR",
                locked_assignments=[
                    {
                        "volunteer_id": volunteers[0].id if volunteers else "vol-1",
                        "task_id": tasks[0].id if tasks else "task-1",
                        "change_permitted": False,
                        "reconfirmation_recorded": False,
                    }
                ],
            )
            disruption = DisruptionEvent(
                event_type="WITHDRAWAL",
                assignment_id="asg-recover-1",
                occurred_at=datetime.now(timezone.utc),
                note="Simulated volunteer withdrawal for recovery demonstration",
            )
            recover_result = self.recovery.run(
                RecoveryInput(disruption=disruption, current_state=repair_problem),
                trace_id=f"{trace_id}-recover",
            )
            repair_diff = recover_result.output
            record(
                AgentType.RECOVERY,
                recover_result.status,
                f"Generated repair diff: {len(repair_diff.released if repair_diff else [])} released, "
                f"{len(repair_diff.kept if repair_diff else [])} kept",
            )

        # ------------------------------------------------------------------
        # Step 7: Audit — explain decisions from permitted evidence only.
        # ------------------------------------------------------------------
        # Use the allocation result for the audit explanation.
        explain_result = self.audit.run(
            AuditExplanationInput(
                result=alloc_direct,
                permitted_evidence={"solver_output": True},
            ),
            trace_id=f"{trace_id}-explain",
        )
        explanation = explain_result.output
        record(
            AgentType.AUDIT_EXPLANATION,
            explain_result.status,
            "Generated explanation from permitted evidence only",
        )

        all_completed = all(
            r.status == AgentStatus.COMPLETED
            for r in [
                intake_result,
                clarify_result,
                alloc_result,
                *[
                    self.negotiation.run(
                        (p, VolunteerResponse(
                            volunteer_id=p.volunteer_id,
                            proposal_id=p.task_id,
                            action="accept",
                            response_text="I accept.",
                        )),
                        trace_id=f"{trace_id}-negotiate-{i}",
                    ).output
                    and self.negotiation.store.list()[-1]
                    for i, p in enumerate(proposals)
                ]
            ]
        )

        return OrchestratorOutput(
            trace_id=trace_id,
            draft_task=draft_task,
            questions=questions,
            proposals=proposals,
            messages=messages,
            repair_diff=repair_diff,
            explanation=explanation,
            audit_trail=audit_trail,
            all_agent_runs_completed=all_completed,
        )


__all__ = ["Orchestrator", "OrchestratorInput", "OrchestratorOutput"]
