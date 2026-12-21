"""Prepared PP1 judgments, with retained facts and separate profile/case gates.

This adapter does not infer segregation, calculate LOD, or choose thresholds.
"""
from dataclasses import dataclass, replace
from datetime import date
import hashlib
from typing import Optional, Tuple

from ..errors import ContractError
from ..execution import code_digest
from ..inheritance.family import FamilyMember, optional_bool, sources
from ..models import (AssessmentState, CriterionAssessment, EvidenceFact,
                      InterpretationContext, PolicyRef, SourceRecord, Strength, text, digest)
from ..policies import PolicyLevel, PolicyProfile, PolicyRegistry
from ..serialization import canonical_json, stable_id, freeze
from .contracts import CaseProposal, verify_retained_proposal
from .family import _context, _fact
from .reviewed import ProfileReview, _json

EVALUATOR = "prepared-pp1-v1"
STRENGTHS = (Strength.SUPPORTING, Strength.MODERATE, Strength.STRONG)
UNSELECTED = PolicyRef("unselected-pp1", "1")
REQUIRED_FIXTURES = frozenset(("missing-profile", "incomplete", "unreviewed", "unknown",
                              "not-met", "met-supporting", "met-moderate", "met-strong"))


@dataclass(frozen=True)
class PP1Observation:
    member: FamilyMember
    qc_id: Optional[str]

    def __post_init__(self):
        if not isinstance(self.member, FamilyMember):
            raise ContractError("Typed family member required")
        if self.qc_id is not None:
            text(self.qc_id, "qc_id")


@dataclass(frozen=True)
class PP1Case:
    proband_id: str
    observations: Tuple[PP1Observation, ...]
    pedigree_sha256: str
    phenotype_fact_ids: Tuple[str, ...]
    state: AssessmentState
    strength: Strength
    profile_review_id: Optional[str]
    reviewer_id: Optional[str]
    reviewed_on: Optional[str]
    rationale: str
    phenotype_reviewed: Optional[bool]
    penetrance_reviewed: Optional[bool]
    independence_reviewed: Optional[bool]
    source_ids: Tuple[str, ...]

    def __post_init__(self):
        from ..models import strings
        text(self.proband_id, "proband_id")
        digest(self.pedigree_sha256)
        if type(self.observations) not in (tuple, list) or not 1 <= len(self.observations) <= 100:
            raise ContractError("One to 100 explicit family observations required")
        if any(not isinstance(o, PP1Observation) for o in self.observations):
            raise ContractError("PP1Observation required")
        ids = [o.member.sample_id for o in self.observations]
        if len(set(ids)) != len(ids) or self.proband_id not in ids:
            raise ContractError("Unique members including the proband required")
        if len({o.member.family_id for o in self.observations}) != 1:
            raise ContractError("Only one explicitly identified family is supported")
        object.__setattr__(self, "observations", tuple(sorted(self.observations, key=lambda o: o.member.sample_id)))
        object.__setattr__(self, "phenotype_fact_ids", tuple(sorted(strings(self.phenotype_fact_ids, "phenotype_fact_ids"))))
        if len(self.phenotype_fact_ids) > 100:
            raise ContractError("Too many phenotype dependencies")
        object.__setattr__(self, "source_ids", sources(self.source_ids))
        if not isinstance(self.state, AssessmentState) or not isinstance(self.strength, Strength):
            raise ContractError("Typed state and strength required")
        if self.state == AssessmentState.MET:
            if self.strength not in STRENGTHS:
                raise ContractError("Unsupported supplied PP1 strength")
        elif self.strength != Strength.NONE or self.state == AssessmentState.INAPPLICABLE:
            raise ContractError("Only MET, NOT_MET or NOT_EVALUATED supported; no non-MET weight")
        for name in ("profile_review_id", "reviewer_id", "reviewed_on"):
            if getattr(self, name) is not None:
                text(getattr(self, name), name)
        if (self.reviewer_id is None) != (self.reviewed_on is None):
            raise ContractError("Reviewer and date must be supplied together")
        if self.reviewed_on is not None:
            try:
                if date.fromisoformat(self.reviewed_on).isoformat() != self.reviewed_on:
                    raise ValueError()
            except ValueError:
                raise ContractError("Canonical review date required") from None
        text(self.rationale, "rationale")
        for name in ("phenotype_reviewed", "penetrance_reviewed", "independence_reviewed"):
            optional_bool(getattr(self, name), name)


def _route(state, strength, profile_ready, complete, reviewed):
    if not isinstance(state, AssessmentState) or not isinstance(strength, Strength):
        raise ContractError("Typed supplied determination required")
    if any(type(v) is not bool for v in (profile_ready, complete, reviewed)):
        raise ContractError("Explicit routing gates required")
    if state not in (AssessmentState.MET, AssessmentState.NOT_MET, AssessmentState.NOT_EVALUATED):
        raise ContractError("Unsupported PP1 state")
    if (state == AssessmentState.MET and strength not in STRENGTHS) or (state != AssessmentState.MET and strength != Strength.NONE):
        raise ContractError("Inconsistent PP1 strength")
    reason = ("MISSING_PROFILE" if not profile_ready else "INCOMPLETE_SEGREGATION_FACTS" if not complete
              else "SEGREGATION_JUDGMENT_REVIEW_REQUIRED" if not reviewed
              else "SUPPLIED_PP1_UNKNOWN" if state == AssessmentState.NOT_EVALUATED
              else "SUPPLIED_PP1_NOT_MET" if state == AssessmentState.NOT_MET else "REVIEW_REQUIRED")
    if not (profile_ready and complete and reviewed):
        state, strength = AssessmentState.NOT_EVALUATED, Strength.NONE
    return dict(state=state.value, strength=strength.value, reason=reason)


def verify_pp1_profile(repository, review: ProfileReview, *, allow_synthetic: bool = False) -> None:
    if type(allow_synthetic) is not bool:
        raise ContractError("Explicit synthetic permission required")
    if not isinstance(review, ProfileReview) or review.decision != "APPROVED":
        raise ContractError("Approved profile attestation required")
    if review.purpose == "synthetic_test" and not allow_synthetic:
        raise ContractError("Synthetic profiles are not research approvals")
    p = review.profile
    if (review.evaluator != EVALUATOR or review.implementation_sha256 != code_digest()
            or p.ref == UNSELECTED or p.gene is None or p.disease is None or p.inheritance != "AD"
            or set(p.strengths) != {"PP1"} or not p.strengths["PP1"]
            or not set(p.strengths["PP1"]) <= set(STRENGTHS)):
        raise ContractError("Explicit scoped AD PP1 profile for this adapter required; no fallback")
    repository.artifact(review.source_sha256)
    extraction = _json(repository.artifact(review.extraction_sha256))
    expected = {name: getattr(review, name) for name in
                ("source_sha256", "source_version", "source_locator", "evaluator", "implementation_sha256")}
    expected["profile_id"] = p.profile_id
    if type(extraction) is not dict or set(extraction) != set(expected) | {"rules"}:
        raise ContractError("Exact PP1 source extraction required")
    if any(extraction[k] != v for k, v in expected.items()):
        raise ContractError("PP1 extraction/profile mismatch")
    text(extraction["rules"], "reviewed PP1 instructions")
    pack = _json(repository.artifact(review.fixtures_sha256))
    if (type(pack) is not dict or set(pack) != {"schema", "cases"}
            or pack["schema"] != "prepared-pp1-fixtures-v1" or type(pack["cases"]) is not list
            or not 8 <= len(pack["cases"]) <= 100):
        raise ContractError("Bounded exact PP1 adapter fixtures required")
    ids, scenarios = set(), set()
    for case in pack["cases"]:
        if type(case) is not dict or set(case) != {"id", "state", "strength", "profile_ready", "complete", "reviewed", "expected"}:
            raise ContractError("Exact PP1 fixture required")
        text(case["id"], "fixture ID")
        if case["id"] in ids:
            raise ContractError("Duplicate PP1 fixture")
        ids.add(case["id"])
        actual = _route(AssessmentState(case["state"]), Strength(case["strength"]),
                        case["profile_ready"], case["complete"], case["reviewed"])
        scenarios.add((case["state"], case["strength"], case["profile_ready"], case["complete"], case["reviewed"]))
        if canonical_json(actual) != canonical_json(case["expected"]):
            raise ContractError("PP1 fixture mismatch")
    if not REQUIRED_FIXTURES <= ids:
        raise ContractError("Missing required PP1 fixture coverage")
    required = {("MET", "SUPPORTING", False, True, True), ("MET", "SUPPORTING", True, False, True),
                ("MET", "SUPPORTING", True, True, False), ("NOT_EVALUATED", "NONE", True, True, True),
                ("NOT_MET", "NONE", True, True, True)}
    required.update(("MET", s.value, True, True, True) for s in STRENGTHS)
    if not required <= scenarios:
        raise ContractError("PP1 fixture IDs do not establish scenario coverage")


@dataclass(frozen=True)
class PP1Proposal:
    context: InterpretationContext
    case: PP1Case
    profile_review: Optional[ProfileReview]
    implementation_sha256: str
    assessment: CriterionAssessment
    facts: Tuple[EvidenceFact, ...]


def evaluate_pp1(repository, context: InterpretationContext, case: PP1Case,
                 profile_review: Optional[ProfileReview] = None, *, allow_synthetic: bool = False) -> PP1Proposal:
    """Validate supplied expert judgment; never estimate segregation strength."""
    _context(repository, context)
    if type(allow_synthetic) is not bool or not isinstance(case, PP1Case):
        raise ContractError("Typed PP1 case and explicit synthetic permission required")
    family = case.observations[0].member.family_id
    if (context.inheritance != "AD" or context.scope_kind not in ("case", "family")
            or context.scope_id != (case.proband_id if context.scope_kind == "case" else family)):
        raise ContractError("Only exact single-family AD case/family contexts supported")
    if profile_review is not None:
        verify_pp1_profile(repository, profile_review, allow_synthetic=allow_synthetic)
        PolicyRegistry((profile_review.profile,)).resolve((profile_review.profile.ref,), "PP1", context)
        if case.profile_review_id != profile_review.review_id:
            raise ContractError("Case judgment must reference the exact profile review")
        if case.state == AssessmentState.MET and not profile_review.profile.supports("PP1", case.strength):
            raise ContractError("Supplied PP1 strength unsupported by selected profile")
    repository.artifact(case.pedigree_sha256)
    facts, reports, source_ids = [], {}, set(case.source_ids)
    affected_carriers = 0
    complete = len(case.observations) >= 2 and bool(case.phenotype_fact_ids)
    for key in case.phenotype_fact_ids:
        fact = EvidenceFact(**repository.get(key))
        if fact.event_id != key or fact.context_id != context.context_id or fact.observations.get("kind") != "case-phenotype-v1":
            raise ContractError("Exact retained phenotype facts required")
        if fact.observations["value"]["sample_id"] not in {o.member.sample_id for o in case.observations}:
            raise ContractError("Phenotype dependency subject is outside this family input")
        facts.append(fact)
    for observation in case.observations:
        member = observation.member
        source_ids.update(member.source_ids)
        complete = complete and member.affected is not None
        if observation.qc_id is None:
            complete = False
            continue
        report = repository.qc_report(observation.qc_id)
        call = repository.get(report["result"]["observation_id"])
        if (call["sample_id"] != member.sample_id or call["family_id"] != family or call["allele_id"] != context.allele_id):
            raise ContractError("PP1 QC sample/family/allele mismatch")
        source_ids.add(call["source_record_id"])
        reports[observation.qc_id] = report
        presence = report["allele_presence"]["status"]
        complete = complete and report["result"]["status"] == "ELIGIBLE" and presence != "UNKNOWN"
        if member.affected is True and presence == "PRESENT":
            affected_carriers += 1
    # This limited adapter cannot substantiate a positive family assertion from
    # fewer than two observed affected carriers; it never infers BS4 from this.
    if case.state == AssessmentState.MET and affected_carriers < 2:
        complete = False
    fact = _fact(repository, context, EVALUATOR, {"case": case, "qc": reports}, tuple(sorted(source_ids)))
    facts.append(fact)
    for f in facts:
        for key in f.source_ids:
            repository.artifact(SourceRecord(**repository.get(key)).artifact_sha256)
    reviewed = case.reviewer_id is not None and all(getattr(case, n) is True for n in
               ("phenotype_reviewed", "penetrance_reviewed", "independence_reviewed"))
    result = _route(case.state, case.strength, profile_review is not None, bool(complete), reviewed)
    assessment = CriterionAssessment(stable_id(EVALUATOR, [context, case, profile_review, result]),
        context.context_id, "PP1", profile_review.profile.ref if profile_review else UNSELECTED,
        state=AssessmentState(result["state"]), proposed_strength=Strength(result["strength"]),
        reason_codes=(result["reason"],), fact_ids=tuple(sorted(f.event_id for f in facts)),
        source_ids=tuple(sorted({s for f in facts for s in f.source_ids})),
        rationale="Prepared expert PP1 determination; no segregation scoring or automatic counting. " + result["reason"])
    return PP1Proposal(context, case, profile_review, code_digest(), assessment, tuple(sorted(facts, key=lambda f: f.event_id)))


def pp1_proposal_contract(proposal: PP1Proposal) -> CaseProposal:
    if not isinstance(proposal, PP1Proposal):
        raise ContractError("PP1Proposal required")
    r = proposal.profile_review
    resources = {proposal.case.pedigree_sha256}
    if r:
        resources.update((r.source_sha256, r.extraction_sha256, r.fixtures_sha256))
    return CaseProposal(proposal.context, proposal.assessment, proposal.facts,
        proposal.case.phenotype_fact_ids,
        tuple(sorted({o.qc_id for o in proposal.case.observations if o.qc_id is not None})),
        EVALUATOR, proposal.implementation_sha256,
        hashlib.sha256(canonical_json(proposal).encode("utf-8")).hexdigest(), tuple(sorted(resources)),
        r.review_id if r else None)


def _linked(proposal, audit, parent_id):
    original = proposal.assessment
    return replace(original, assessment_id=stable_id("retained-pp1-v1", [original, audit.record_id, parent_id]),
                   parent_id=parent_id, source_ids=tuple(sorted(set(original.source_ids) | {audit.record_id})))


def persist_pp1_proposal(repository, proposal: PP1Proposal, *, allow_synthetic: bool = False,
                         parent_id: Optional[str] = None) -> str:
    if not isinstance(proposal, PP1Proposal):
        raise ContractError("PP1Proposal required")
    actual = evaluate_pp1(repository, proposal.context, proposal.case, proposal.profile_review, allow_synthetic=allow_synthetic)
    if actual != proposal:
        raise ContractError("PP1 proposal does not reproduce")
    body = canonical_json(proposal).encode("utf-8")
    if len(body) > 2 * 1024 * 1024:
        raise ContractError("PP1 audit exceeds replay limit")
    with repository.atomic():
        profile = proposal.profile_review.profile if proposal.profile_review else PolicyProfile(
            UNSELECTED, PolicyLevel.GENERAL, {"PP1": ()}, ("unselected-profile",))
        repository.put(profile)
        for fact in proposal.facts:
            repository.put(fact)
        sha = repository.add_artifact(body)
        verify_retained_proposal(repository, pp1_proposal_contract(proposal), code_digest())
        audit = SourceRecord(sha, EVALUATOR, 1, {"kind": EVALUATOR})
        repository.put(audit)
        linked = _linked(proposal, audit, parent_id)
        repository.put(linked)
        return linked.assessment_id


def replay_pp1_proposal(repository, assessment_id: str, *, allow_synthetic: bool = False):
    from ..execution import _profile
    stored = repository.get(assessment_id)
    audits = [repository.get(s) for s in stored["source_ids"] if repository.get(s)["original"].get("kind") == EVALUATOR]
    if len(audits) != 1:
        raise ContractError("Exactly one retained PP1 audit required")
    audit = SourceRecord(**audits[0])
    raw = _json(repository.artifact(audit.artifact_sha256))
    if raw["implementation_sha256"] != code_digest():
        raise ContractError("PP1 replay requires matching implementation")
    values = dict(raw["case"])
    values["observations"] = tuple(PP1Observation(FamilyMember(**o["member"]), o["qc_id"]) for o in values["observations"])
    values["state"], values["strength"] = AssessmentState(values["state"]), Strength(values["strength"])
    review = raw["profile_review"]
    if review is not None:
        review = dict(review)
        review["profile"] = _profile(review["profile"])
        review = ProfileReview(**review)
    actual = evaluate_pp1(repository, InterpretationContext(**raw["context"]), PP1Case(**values), review,
                          allow_synthetic=allow_synthetic)
    matched = canonical_json(actual) == canonical_json(raw)
    matched = matched and canonical_json(_linked(actual, audit, stored["parent_id"])) == canonical_json(stored)
    if matched:
        verify_retained_proposal(repository, pp1_proposal_contract(actual), code_digest())
    return freeze({"assessment_id": assessment_id, "status": "MATCH" if matched else "MISMATCH"})
