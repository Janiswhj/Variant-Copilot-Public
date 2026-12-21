"""Separate guarded prepared-judgment adapters sharing retention and review plumbing."""
from dataclasses import dataclass, replace
from datetime import date
import hashlib
from typing import Mapping, Optional, Tuple

from ..errors import ContractError
from ..execution import code_digest
from ..models import (AssessmentState, CriterionAssessment, EvidenceFact, InterpretationContext,
                      PolicyRef, SourceRecord, Strength, strings, text)
from ..policies import PolicyLevel, PolicyProfile, PolicyRegistry
from ..serialization import canonical_json, freeze, stable_id
from .contracts import CaseProposal, verify_retained_proposal
from .family import _context, _fact
from .prepared_facts import CODES, FIELDS, prepare_facts
from .reviewed import ProfileReview, _json

STRENGTHS = {c: ((Strength.SUPPORTING, Strength.STRONG) if c.startswith("B") else
                 (Strength.SUPPORTING, Strength.MODERATE, Strength.STRONG)) for c in CODES}


def evaluator(criterion: str) -> str:
    if criterion not in CODES:
        raise ContractError("Unsupported prepared criterion")
    return "prepared-" + criterion.lower() + "-v1"


@dataclass(frozen=True)
class PreparedCriterionCase:
    criterion: str
    subject_id: str
    payload: Mapping
    dependency_fact_ids: Tuple[str, ...]
    source_ids: Tuple[str, ...]
    state: AssessmentState
    strength: Strength
    profile_review_id: Optional[str]
    reviewer_id: Optional[str]
    reviewed_on: Optional[str]
    rationale: str

    def __post_init__(self):
        evaluator(self.criterion)
        text(self.subject_id, "subject ID")
        text(self.rationale, "rationale")
        from .prepared_facts import _exact
        _exact(self.payload, FIELDS[self.criterion], self.criterion)
        object.__setattr__(self, "payload", freeze(self.payload))
        for name in ("dependency_fact_ids", "source_ids"):
            values = strings(getattr(self, name), name)
            if len(values) > 100:
                raise ContractError("Prepared reference limit exceeded")
            object.__setattr__(self, name, tuple(sorted(values)))
        if not self.source_ids:
            raise ContractError("Prepared judgment source records required")
        _route(self.criterion, self.state, self.strength, True, True, True)
        for name in ("profile_review_id", "reviewer_id", "reviewed_on"):
            if getattr(self, name) is not None:
                text(getattr(self, name), name)
        if (self.reviewer_id is None) != (self.reviewed_on is None):
            raise ContractError("Reviewer and date required together")
        if self.reviewed_on is not None:
            try:
                if date.fromisoformat(self.reviewed_on).isoformat() != self.reviewed_on:
                    raise ValueError()
            except ValueError:
                raise ContractError("Canonical review date required") from None
        if len(canonical_json(self).encode("utf-8")) > 1024 * 1024:
            raise ContractError("Prepared judgment exceeds limit")


def _route(code, state, strength, profile_ready, complete, reviewed):
    if not isinstance(state, AssessmentState) or not isinstance(strength, Strength):
        raise ContractError("Typed prepared state and strength required")
    if state not in (AssessmentState.MET, AssessmentState.NOT_MET, AssessmentState.NOT_EVALUATED):
        raise ContractError("Unsupported prepared state")
    if (state == AssessmentState.MET and strength not in STRENGTHS[code]) or (state != AssessmentState.MET and strength != Strength.NONE):
        raise ContractError("Inconsistent or unsupported prepared strength")
    if any(type(v) is not bool for v in (profile_ready, complete, reviewed)):
        raise ContractError("Explicit routing gates required")
    reason = ("MISSING_PROFILE" if not profile_ready else "INCOMPLETE_FACTS" if not complete else
              "JUDGMENT_REVIEW_REQUIRED" if not reviewed else "SUPPLIED_UNKNOWN" if state == AssessmentState.NOT_EVALUATED
              else "SUPPLIED_NOT_MET" if state == AssessmentState.NOT_MET else "REVIEW_REQUIRED")
    if not (profile_ready and complete and reviewed):
        state, strength = AssessmentState.NOT_EVALUATED, Strength.NONE
    return dict(state=state.value, strength=strength.value, reason=reason)


def verify_prepared_profile(repository, code: str, review: ProfileReview, *, allow_synthetic: bool = False) -> None:
    name = evaluator(code)
    if type(allow_synthetic) is not bool or not isinstance(review, ProfileReview) or review.decision != "APPROVED":
        raise ContractError("Explicit permission and approved profile attestation required")
    if review.purpose == "synthetic_test" and not allow_synthetic:
        raise ContractError("Synthetic profiles cannot be used as research approvals")
    p = review.profile
    if (review.evaluator != name or review.implementation_sha256 != code_digest()
            or any(getattr(p, k) is None for k in ("gene", "disease", "inheritance"))
            or set(p.strengths) != {code} or not p.strengths[code] or not set(p.strengths[code]) <= set(STRENGTHS[code])
            or p.ref.policy_id == "unselected-" + code.lower()):
        raise ContractError("Scoped criterion-specific profile required; no fallback")
    repository.artifact(review.source_sha256)
    extraction = _json(repository.artifact(review.extraction_sha256))
    expected = {k: getattr(review, k) for k in
                ("source_sha256", "source_version", "source_locator", "evaluator", "implementation_sha256")}
    expected["profile_id"] = p.profile_id
    if type(extraction) is not dict or set(extraction) != set(expected) | {"rules"} or any(extraction[k] != v for k, v in expected.items()):
        raise ContractError("Exact reviewed source extraction required")
    text(extraction["rules"], "reviewed rules")
    pack = _json(repository.artifact(review.fixtures_sha256))
    if (type(pack) is not dict or set(pack) != {"schema", "criterion", "cases"}
            or pack["schema"] != "prepared-criterion-fixtures-v1" or pack["criterion"] != code
            or type(pack["cases"]) is not list or not 7 <= len(pack["cases"]) <= 100):
        raise ContractError("Bounded criterion-specific fixture pack required")
    scenarios, ids = set(), set()
    for c in pack["cases"]:
        if type(c) is not dict or set(c) != {"id", "state", "strength", "profile_ready", "complete", "reviewed", "expected"}:
            raise ContractError("Exact fixture required")
        text(c["id"], "fixture ID")
        if c["id"] in ids:
            raise ContractError("Duplicate fixture ID")
        ids.add(c["id"])
        actual = _route(code, AssessmentState(c["state"]), Strength(c["strength"]), c["profile_ready"], c["complete"], c["reviewed"])
        if canonical_json(actual) != canonical_json(c["expected"]):
            raise ContractError("Prepared fixture failed")
        scenarios.add((c["state"], c["strength"], c["profile_ready"], c["complete"], c["reviewed"]))
    required = {("MET", "SUPPORTING", False, True, True), ("MET", "SUPPORTING", True, False, True),
                ("MET", "SUPPORTING", True, True, False), ("NOT_MET", "NONE", True, True, True),
                ("NOT_EVALUATED", "NONE", True, True, True)}
    required.update(("MET", s.value, True, True, True) for s in STRENGTHS[code])
    if not required <= scenarios:
        raise ContractError("Missing exact routing coverage")


@dataclass(frozen=True)
class PreparedCriterionProposal:
    context: InterpretationContext
    case: PreparedCriterionCase
    profile_review: Optional[ProfileReview]
    implementation_sha256: str
    assessment: CriterionAssessment
    facts: Tuple[EvidenceFact, ...]
    qc_ids: Tuple[str, ...]
    resource_sha256: Tuple[str, ...]
    dependency_fact_ids: Tuple[str, ...]


def evaluate_prepared_criterion(repository, context: InterpretationContext, case: PreparedCriterionCase,
                                profile_review: Optional[ProfileReview] = None, *, allow_synthetic: bool = False) -> PreparedCriterionProposal:
    _context(repository, context)
    if not isinstance(case, PreparedCriterionCase) or type(allow_synthetic) is not bool:
        raise ContractError("Typed prepared case and explicit synthetic permission required")
    code = case.criterion
    if profile_review is not None:
        verify_prepared_profile(repository, code, profile_review, allow_synthetic=allow_synthetic)
        PolicyRegistry((profile_review.profile,)).resolve((profile_review.profile.ref,), code, context)
        if case.profile_review_id != profile_review.review_id:
            raise ContractError("Prepared judgment refers to a different profile review")
        if case.state == AssessmentState.MET and not profile_review.profile.supports(code, case.strength):
            raise ContractError("Proposed strength not authorized by profile")
    dependencies, qcs, resources, sources, complete = prepare_facts(repository, context, case)
    fact = _fact(repository, context, evaluator(code), case, sources)
    facts = tuple(sorted(dependencies + (fact,), key=lambda f: f.event_id))
    result = _route(code, case.state, case.strength, profile_review is not None, complete, case.reviewer_id is not None)
    policy = profile_review.profile.ref if profile_review else PolicyRef("unselected-" + code.lower(), "1")
    assessment = CriterionAssessment(stable_id(evaluator(code), [context, case, profile_review, result, facts]),
        context.context_id, code, policy, state=AssessmentState(result["state"]), proposed_strength=Strength(result["strength"]),
        reason_codes=(result["reason"],), fact_ids=tuple(f.event_id for f in facts),
        source_ids=tuple(sorted({s for f in facts for s in f.source_ids})),
        rationale="Supplied expert determination; no automatic scientific scoring. " + result["reason"])
    return PreparedCriterionProposal(context, case, profile_review, code_digest(), assessment, facts,
                                     qcs, resources, tuple(f.event_id for f in dependencies))


def prepared_proposal_contract(proposal: PreparedCriterionProposal) -> CaseProposal:
    if not isinstance(proposal, PreparedCriterionProposal):
        raise ContractError("PreparedCriterionProposal required")
    resources = set(proposal.resource_sha256)
    r = proposal.profile_review
    if r:
        resources.update((r.source_sha256, r.extraction_sha256, r.fixtures_sha256))
    return CaseProposal(proposal.context, proposal.assessment, proposal.facts, proposal.dependency_fact_ids,
        proposal.qc_ids, evaluator(proposal.case.criterion), proposal.implementation_sha256,
        hashlib.sha256(canonical_json(proposal).encode("utf-8")).hexdigest(), tuple(sorted(resources)), r.review_id if r else None)


def _linked(proposal, audit, parent_id):
    return replace(proposal.assessment, assessment_id=stable_id("retained-prepared-criterion-v1", [proposal.assessment, audit.record_id, parent_id]),
                   parent_id=parent_id, source_ids=tuple(sorted(set(proposal.assessment.source_ids) | {audit.record_id})))


def persist_prepared_proposal(repository, proposal: PreparedCriterionProposal, *, allow_synthetic: bool = False,
                              parent_id: Optional[str] = None) -> str:
    if not isinstance(proposal, PreparedCriterionProposal):
        raise ContractError("PreparedCriterionProposal required")
    actual = evaluate_prepared_criterion(repository, proposal.context, proposal.case, proposal.profile_review, allow_synthetic=allow_synthetic)
    if actual != proposal:
        raise ContractError("Prepared proposal does not reproduce")
    body = canonical_json(proposal).encode("utf-8")
    if len(body) > 2 * 1024 * 1024:
        raise ContractError("Prepared audit exceeds replay limit")
    with repository.atomic():
        p = proposal.profile_review.profile if proposal.profile_review else PolicyProfile(
            proposal.assessment.policy, PolicyLevel.GENERAL, {proposal.case.criterion: ()}, ("unselected-profile",))
        repository.put(p)
        for fact in proposal.facts:
            repository.put(fact)
        sha = repository.add_artifact(body)
        verify_retained_proposal(repository, prepared_proposal_contract(proposal), code_digest())
        name = evaluator(proposal.case.criterion)
        audit = SourceRecord(sha, name, 1, {"kind": name})
        repository.put(audit)
        linked = _linked(proposal, audit, parent_id)
        repository.put(linked)
        return linked.assessment_id


def replay_prepared_proposal(repository, assessment_id: str, *, allow_synthetic: bool = False):
    from ..execution import _profile
    stored = repository.get(assessment_id)
    name = evaluator(stored["criterion"])
    audits = [repository.get(s) for s in stored["source_ids"] if repository.get(s)["original"].get("kind") == name]
    if len(audits) != 1:
        raise ContractError("Exactly one matching prepared audit required")
    audit = SourceRecord(**audits[0])
    raw = _json(repository.artifact(audit.artifact_sha256))
    if raw["implementation_sha256"] != code_digest():
        raise ContractError("Prepared replay requires the original implementation")
    values = dict(raw["case"])
    values["state"], values["strength"] = AssessmentState(values["state"]), Strength(values["strength"])
    review = raw["profile_review"]
    if review is not None:
        review = dict(review)
        review["profile"] = _profile(review["profile"])
        review = ProfileReview(**review)
    actual = evaluate_prepared_criterion(repository, InterpretationContext(**raw["context"]), PreparedCriterionCase(**values), review,
                                         allow_synthetic=allow_synthetic)
    matched = canonical_json(actual) == canonical_json(raw) and canonical_json(_linked(actual, audit, stored["parent_id"])) == canonical_json(stored)
    if matched:
        verify_retained_proposal(repository, prepared_proposal_contract(actual), code_digest())
    return freeze({"assessment_id": assessment_id, "status": "MATCH" if matched else "MISMATCH"})
