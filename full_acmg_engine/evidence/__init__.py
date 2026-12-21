"""Conservative harmonization of explicitly supplied canonical assessments."""

from dataclasses import dataclass, replace
from typing import Sequence, Tuple

from ..errors import ContractError
from ..models import (AssessmentState, CriterionAssessment, Eligibility, EvidenceFact,
                      InterpretationContext, ReviewStatus, Strength, text)
from ..policies import CapabilityManifest, PolicyProfile, PolicyRegistry
from ..serialization import canonical_json, stable_id
from ..storage.records import AcceptedSet

GATE_VERSION = "evidence-review-v1"


@dataclass(frozen=True)
class ReviewBundle:
    context: InterpretationContext
    facts: Tuple[EvidenceFact, ...]
    profiles: Tuple[PolicyProfile, ...]
    capabilities: CapabilityManifest
    inputs: Tuple[CriterionAssessment, ...]
    assessments: Tuple[CriterionAssessment, ...]
    accepted: AcceptedSet
    issues: Tuple[Tuple[str, str, str], ...]
    review_queue: Tuple[str, ...]


def review(assessment: CriterionAssessment, reviewer_id: str, rationale: str,
           approve: bool) -> CriterionAssessment:
    """Append a review decision; never grant combination eligibility here."""
    if not isinstance(assessment, CriterionAssessment) or type(approve) is not bool:
        raise ContractError("Assessment and explicit boolean decision required")
    text(reviewer_id, "reviewer_id")
    text(rationale, "rationale")
    key = stable_id("review-revision-v1", [assessment, reviewer_id, rationale, approve])
    eligibility = assessment.eligibility
    if not approve:
        eligibility = Eligibility.SUPPRESSED
    elif eligibility == Eligibility.ELIGIBLE:
        eligibility = Eligibility.PENDING
    return replace(assessment, assessment_id=key, parent_id=assessment.assessment_id,
                   reviewer_id=reviewer_id, rationale=rationale,
                   review=ReviewStatus.APPROVED if approve else ReviewStatus.REJECTED,
                   eligibility=eligibility, applied_strength=Strength.NONE,
                   reason_codes=tuple(sorted(set(assessment.reason_codes +
                                                (() if approve else ("REVIEW_REJECTED",))))))


def harmonize(context: InterpretationContext, assessments: Sequence[CriterionAssessment],
              facts: Sequence[EvidenceFact], registry: PolicyRegistry, selected: tuple,
              capabilities: CapabilityManifest) -> ReviewBundle:
    """Gate one explicit snapshot of current heads, without scientific inference.

    All shared fact IDs are conservatively treated as dependencies. Upstream
    curation must reconcile biological identities across different source IDs.
    """
    if not isinstance(context, InterpretationContext) or not isinstance(registry, PolicyRegistry):
        raise ContractError("Context and policy registry required")
    if not isinstance(capabilities, CapabilityManifest):
        raise ContractError("Explicit combiner capabilities required")
    if type(assessments) not in (tuple, list) or type(facts) not in (tuple, list):
        raise ContractError("Explicit bounded snapshots required")
    if len(assessments) > 1000 or len(facts) > 10000:
        raise ContractError("Review batch limit exceeded")
    if any(not isinstance(a, CriterionAssessment) for a in assessments):
        raise ContractError("Canonical assessment required; raw providers need explicit reassessment")
    if any(not isinstance(f, EvidenceFact) for f in facts):
        raise ContractError("EvidenceFact required")
    items = tuple(sorted(assessments, key=lambda a: a.assessment_id))
    ids = {a.assessment_id for a in items}
    if len(ids) != len(items) or len({f.event_id for f in facts}) != len(facts):
        raise ContractError("Duplicate snapshot IDs")
    if any(a.parent_id in ids for a in items):
        raise ContractError("Supply current heads, not parent and child together")
    if any(x.context_id != context.context_id for x in (*items, *facts)):
        raise ContractError("Cross-context review input")
    index = {f.event_id: f for f in facts}
    profiles = {}
    for a in items:
        if not set(a.fact_ids).issubset(index):
            raise ContractError("Missing assessment fact")
        if any(not set(index[f].source_ids).issubset(a.source_ids) for f in a.fact_ids):
            raise ContractError("Assessment omits fact provenance")
        profile = registry.resolve(selected, a.criterion, context)
        if profile.ref != a.policy:
            raise ContractError("Assessment policy differs from selected policy")
        profiles[a.assessment_id] = profile
    issues = []
    blockers = {a.assessment_id: [] for a in items}
    active = [a for a in items if a.review != ReviewStatus.REJECTED
              and a.eligibility != Eligibility.SUPPRESSED and a.criterion not in ("PP5", "BP6")]
    for i, a in enumerate(active):
        for b in active[i + 1:]:
            reason = None
            if a.criterion == b.criterion:
                reason = ("DUPLICATE_CRITERION" if (a.state, a.proposed_strength) ==
                          (b.state, b.proposed_strength) else "CRITERION_CONFLICT")
            elif a.state == b.state == AssessmentState.MET:
                if {a.criterion, b.criterion} == {"PS2", "PM6"}:
                    reason = "EXCLUSIVE_DE_NOVO_AGGREGATE"
                elif set(a.fact_ids) & set(b.fact_ids):
                    reason = "SHARED_FACT"
            if reason:
                issues.append((a.assessment_id, b.assessment_id, reason))
                blockers[a.assessment_id].append(reason)
                blockers[b.assessment_id].append(reason)
    outputs = []
    for a in items:
        profile = profiles[a.assessment_id]
        reasons = list(blockers[a.assessment_id])
        eligibility = Eligibility.PENDING
        if a.criterion in ("PP5", "BP6"):
            eligibility, reasons = Eligibility.SUPPRESSED, ["PROHIBITED_CRITERION"]
        elif a.review == ReviewStatus.REJECTED or a.eligibility == Eligibility.SUPPRESSED:
            eligibility, reasons = Eligibility.SUPPRESSED, ["EXISTING_SUPPRESSION"]
        elif a.eligibility == Eligibility.UNSUPPORTED:
            eligibility, reasons = Eligibility.UNSUPPORTED, ["EXISTING_UNSUPPORTED"]
        elif a.state != AssessmentState.MET:
            reasons.append("NOT_MET_OR_UNEVALUATED")
        elif not a.fact_ids or not a.source_ids:
            reasons.append("MISSING_PROVENANCE")
        elif not profile.supports(a.criterion, a.proposed_strength):
            eligibility = Eligibility.UNSUPPORTED
            reasons.append("UNSUPPORTED_POLICY_STRENGTH")
        elif a.proposed_strength not in capabilities.strengths.get(a.criterion, ()):
            eligibility = Eligibility.UNSUPPORTED
            reasons.append("UNSUPPORTED_COMBINATION")
        elif a.review == ReviewStatus.NOT_REQUIRED and a.automation_authorization not in profile.automation_authorizations:
            reasons.append("UNAUTHORIZED_AUTOMATION")
        elif a.review not in (ReviewStatus.APPROVED, ReviewStatus.NOT_REQUIRED):
            reasons.append("REVIEW_PENDING")
        elif not reasons:
            eligibility = Eligibility.ELIGIBLE
        reasons = tuple(sorted(set(a.reason_codes + tuple(reasons))))
        key = stable_id(GATE_VERSION, [a, items, tuple(sorted(facts, key=lambda f: f.event_id)),
                                      profile, capabilities, eligibility, reasons])
        outputs.append(replace(a, assessment_id=key, parent_id=a.assessment_id,
                               eligibility=eligibility, reason_codes=reasons,
                               applied_strength=a.proposed_strength if eligibility == Eligibility.ELIGIBLE else Strength.NONE))
    accepted = AcceptedSet(context.context_id, tuple(a.assessment_id for a in outputs
                                                   if a.eligibility == Eligibility.ELIGIBLE), GATE_VERSION)
    queue = tuple(a.assessment_id for a in outputs if a.eligibility in
                  (Eligibility.PENDING, Eligibility.UNSUPPORTED))
    used_profiles = tuple(sorted(set(p.ref for p in profiles.values()),
                                 key=lambda ref: (ref.policy_id, ref.version)))
    retained_profiles = tuple(next(p for p in profiles.values() if p.ref == ref)
                              for ref in used_profiles)
    return ReviewBundle(context, tuple(sorted(facts, key=lambda f: f.event_id)),
                        retained_profiles, capabilities, items, tuple(outputs),
                        accepted, tuple(issues), queue)


def persist(repository, bundle: ReviewBundle) -> str:
    """Atomically retain revisions, accepted set and complete audit artifact.

    Source input heads and all their dependencies must already be stored.
    Returned artifact SHA is the caller's durable audit retrieval handle.
    """
    if not isinstance(bundle, ReviewBundle):
        raise ContractError("ReviewBundle required")
    reproduced = harmonize(bundle.context, bundle.inputs, bundle.facts,
                           PolicyRegistry(bundle.profiles), tuple(p.ref for p in bundle.profiles),
                           bundle.capabilities)
    if reproduced != bundle:
        raise ContractError("Review bundle does not reproduce")
    with repository.atomic():
        for obj, key in [(bundle.context, bundle.context.context_id)] + [
                (f, f.event_id) for f in bundle.facts] + [(p, p.profile_id) for p in bundle.profiles]:
            if canonical_json(repository.get(key)) != canonical_json(obj):
                raise ContractError("Stored review dependency mismatch")
        for original in bundle.inputs:
            if canonical_json(repository.get(original.assessment_id)) != canonical_json(original):
                raise ContractError("Stored review input mismatch")
        for assessment in bundle.assessments:
            repository.put(assessment)
        repository.put(bundle.accepted)
        return repository.add_artifact(canonical_json(bundle).encode("utf-8"))
