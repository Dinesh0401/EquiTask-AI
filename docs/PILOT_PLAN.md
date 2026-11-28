# Controlled pilot plan — EquiTask AI

> **DRAFT — requires security review before real users.**
>
> This plan describes a controlled, research-phase pilot of EquiTask AI. It is
> NOT a production launch. The service is a research prototype (v0.1.0) and has
> not undergone a security review, penetration test, or operational review. Do
> not expose it to real users or real personal data until those reviews are
> complete.

## 1. Purpose

Run a time-boxed, controlled pilot to evaluate whether EquiTask AI's
uncertainty-aware, fair volunteer-task allocation is usable and helpful for
small nonprofit volunteer coordinators, without collecting real beneficiary
data and without exposing volunteers to unmitigated risk.

The pilot informs a go/no-go decision for any broader deployment and surfaces
operational, privacy, and usability issues early.

## 2. Pilot scope

| Dimension | Scope |
|-----------|-------|
| Participating organizations | 1–3 nonprofit organizations |
| Volunteers | 10–50 volunteers (across all organizations) |
| Coordinators | 1–2 volunteer coordinators per organization |
| Duration | 4–8 weeks |
| Data collected | Synthetic/demo task and volunteer data only |
| Real beneficiary data | None collected |
| Participant age | Adults only (18+) |
| Deployment | Local Docker Compose or single container instance, not exposed to the public internet |

The pilot is intentionally small. It is not a stress test, a production
deployment, or a substitute for a security review.

## 3. Participant selection criteria

Organizations:

- Registered nonprofit or equivalent, operating in a jurisdiction where the
  research team can comply with applicable data-protection law.
- Runs a volunteer program with at least 5 and no more than 30 active
  volunteers.
- Has a designated volunteer coordinator available for weekly check-ins.
- Agrees in writing to the pilot terms, including the no-real-beneficiary-data
  rule and the adults-only rule.
- Is not serving a population that would make participation high-risk (for
  example, crisis shelters, institutions for people under legal guardianship,
  or programs involving minors).

Volunteers:

- Adults only (age 18 or older). Age is self-attested at enrollment; no
  identity documents are collected.
- Current or prospective volunteers at a participating organization.
- Provide informed consent (see §4) before any data is collected.
- May decline or withdraw at any time without penalty or loss of volunteer
  standing.

Excluded:

- Minors (under 18).
- People who cannot provide informed consent.
- Real service beneficiaries/clients (the pilot coordinates volunteers only;
  it never records who receives services).

## 4. Informed consent process for volunteers

Before enrolling any volunteer, the coordinator must:

1. Provide a plain-language consent summary describing:
   - What EquiTask AI is (a research prototype that suggests volunteer-task
     matches, not a decision-maker).
   - What data is collected about them (name, contact preference, availability,
     skills, task history — all pseudonymized where feasible).
   - What data is NOT collected (no real beneficiary data, no government ID,
     no financial or health data).
   - Who can see their data (coordinators at their organization and the
     research team; no third parties).
   - How long data is retained (for the pilot duration plus 30 days, then
     deleted).
   - That allocation suggestions are advisory; a human coordinator always makes
     the final assignment.
   - That participation is voluntary and they can withdraw at any time.
   - Contact information for questions and for withdrawing consent.

2. Obtain a documented consent event (recorded as a `ConsentEvent` in the
   system) before the volunteer's data is entered.

3. Allow volunteers to review, correct, or request deletion of their own data
   on request during the pilot.

Consent is per-organization and per-pilot; it does not carry over to any
future deployment.

## 5. Data minimization and privacy protections

- **No real beneficiary data.** The system schema includes tables for
  volunteers, tasks, and allocations only. No table records service recipients,
  clients, or beneficiaries. Coordinators are instructed not to enter any
  beneficiary identifiers into task descriptions or notes.
- **Pseudonymization.** Volunteer records use internal IDs; displays use
  first name + last initial where feasible.
- **Minimum necessary fields.** Collect only availability, skills/roles, and
  task preferences needed for allocation. Do not collect health, financial,
  demographic, or identifying document data.
- **Access control.** Coordinator accounts are scoped to their own
  organization's data. Cross-organization data visibility is disabled.
- **Retention and deletion.** All pilot data is deleted within 30 days after
  the pilot ends, unless a volunteer or coordinator explicitly requests
  retention for follow-up research (separate consent).
- **No public exposure.** The pilot instance is not published to the internet.
  Access is restricted to the coordinator's local network or a VPN.
- **Audit logging.** Allocations and consent events are logged for
  accountability, but logs do not contain direct identifiers beyond what the
  consent form describes.

## 6. Success metrics

Metrics are aggregated across the pilot and reported per organization.
Individual volunteer performance is NOT ranked or scored.

| Metric | Definition | Target |
|--------|------------|--------|
| Task completion rate | Tasks assigned via the tool that are marked complete by the volunteer / tasks assigned | ≥ 70% |
| Volunteer retention | Volunteers still active at week 8 / volunteers enrolled at week 1 | ≥ 80% |
| Coordinator satisfaction | Coordinator rating (1–5) on ease of scheduling and trust in suggestions, collected weekly | ≥ 4 / 5 |
| Allocation acceptance | Coordinator-approved allocations / allocations proposed by the tool | ≥ 60% |
| Solver reliability | Allocation runs that return a result within the time limit | ≥ 95% |
| Support incidents | Severity-1 or severity-2 incidents during the pilot | 0 |

Coordinator satisfaction is measured by a short weekly survey, not by
inferring sentiment from system logs.

## 7. Rollback criteria

Stop or roll back the pilot if any of the following occur:

- A `GET /health` check returns `status: degraded` or any check is `error` for
  more than 24 hours, and the issue cannot be resolved within the maintenance
  window.
- Any confirmed or suspected collection of real beneficiary data.
- Any confirmed or suspected secret leak, unauthorized access, or data
  breach.
- A participant withdraws consent and requests deletion that cannot be honored
  without disrupting other participants' data integrity (pause enrollment for
  that organization).
- A regulator, ethics board, or the organization's leadership requests a halt.
- Solver failures cause allocation results to be incorrect or unavailable for
  more than 2 consecutive scheduling cycles.

Rollback procedure:

1. Stop new enrollments and take the instance offline (`docker compose stop`).
2. Export the last known-good state (database backup via `pg_dump`).
3. Delete pilot data per the retention schedule (§5).
4. Document the incident and lessons learned (see §8).
5. Do not resume until the root cause is fixed and re-approved.

## 8. Incident response

| Severity | Example | Response |
|----------|---------|----------|
| P1 | Service unreachable, data breach, real beneficiary data entered | Take instance offline immediately; notify coordinators and the research lead within 24 hours; preserve logs; begin deletion of affected data. |
| P2 | Health check degraded, solver failing repeatedly | Investigate during next business day; redeploy last known-good image if needed; inform participants if scheduling is disrupted. |
| P3 | Minor UI bug, non-critical error | Log and triage; fix in next patch; no participant notification required unless scheduling is affected. |

All incidents are recorded in an incident log (date, severity, description,
actions, participants notified). Incidents involving possible data exposure are
reported to affected volunteers and coordinators.

## 9. No real beneficiary data

The pilot coordinates volunteers and tasks only. The following are strictly
prohibited in the pilot instance:

- Names, contact details, or identifiers of service beneficiaries/clients.
- Case notes, service plans, or eligibility records.
- Health, financial, immigration, or criminal-justice information about any
  person receiving services.

Task descriptions must be limited to role, timing, location, and required
skills — for example, "Meal delivery driver, Tuesday 10:00–12:00, food-handling
certificate." Coordinators receive written guidance and a reminder at onboarding.

If real beneficiary data is accidentally entered, treat it as a P1 incident:
remove the entry, notify the research lead, and assess whether deletion or
other remediation is required.

## 10. Adults-only participants

- All volunteers must be 18 or older (self-attested at enrollment).
- No minors may be enrolled as volunteers or have their data entered.
- Coordinators confirm the age restriction verbally and in writing during
  organization onboarding.
- If a coordinator is unsure whether a prospective volunteer is an adult, the
  volunteer is not enrolled until age is confirmed.

No age documentation is collected; self-attestation is sufficient for this
research prototype.

## 11. IRB / ethics review recommendation

Because the pilot involves human participants (volunteers and coordinators)
and collects personal data, the research team should:

- Submit the pilot protocol, consent form, data-minimization plan, and this
  document to an Institutional Review Board (IRB) or equivalent ethics
  committee before enrolling the first participant.
- Obtain IRB approval or a formal determination that the activity is not human
  subjects research before launch.
- Provide participants with a copy of the approved consent form and the
  IRB contact information.
- Report any unanticipated problems involving risks to participants to the
  IRB promptly.

The research team should not begin enrollment until the IRB review is
complete.

## 12. Deployment for the pilot

- Build and run with Docker Compose (`docs/DEPLOYMENT.md`, §2).
- `EQUITASK_ENABLE_DEMO_SEED=false` — no seeded demo data on pilot data.
- `EQUITASK_SECRET_KEY` must be a freshly generated secret; never reuse a dev
  value.
- The instance listens on `127.0.0.1:8000` only (not exposed to the internet).
- Database backups via `pg_dump` before and after the pilot; restore tested
  once before enrollment.

See `docs/DEPLOYMENT.md` and `docs/OPERATIONS.md` for full procedures. Both are
drafts requiring security review.

## 13. Timeline (indicative)

| Week | Activity |
|------|----------|
| 0 | IRB submission; organization onboarding; consent materials finalized |
| 1–2 | Coordinator training; volunteer enrollment with consent |
| 3–6 | Live scheduling using EquiTask AI; weekly coordinator surveys |
| 7 | Stop new allocations; begin data export and deletion |
| 8 | Final report; go/no-go recommendation; all pilot data deleted |

## 14. Go / no-go criteria

Proceed to any broader use only if ALL of the following are true:

- IRB/ethics approval obtained (or a formal non-human-subjects determination).
- Security review of this plan, DEPLOYMENT.md, and OPERATIONS.md completed.
- No P1 or P2 incidents during the pilot.
- Success metrics meet targets (§6).
- All pilot data deleted or retained only with separate, explicit consent.
- Participating coordinators and volunteers report no unresolved harms.

Any "no" is a no-go. Do not broaden deployment on a partial pass.
