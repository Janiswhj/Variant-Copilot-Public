"""Explicit source/fixture review gate for the implemented de novo proposal rules.

Review records are local attestations, not authenticated signatures or clinical
approval. No reviewed research profile is shipped or inferred by this module.
"""
from dataclasses import dataclass, replace
from datetime import date
import json
import hashlib
from typing import Optional, Tuple

from ..errors import ContractError
from ..execution import code_digest
from ..models import (EvidenceFact, InterpretationContext, SourceRecord, digest, text)
from ..policies import PolicyLevel, PolicyProfile, PolicyRegistry
from ..serialization import canonical_json, stable_id, freeze
from .de_novo import DeNovoEvent, DeNovoResult, evaluate_de_novo, review_profile
from .family import FamilyCase, prepare_family
from .contracts import CaseProposal, verify_retained_proposal

EVALUATOR = "reviewed-family-de-novo-v1"
REQUIRED_FIXTURES = frozenset(
    ["points-" + r + "-" + p for r in ("confirmed", "assumed")
     for p in ("specific", "consistent", "heterogeneous", "inconsistent")] +
    ["threshold-2", "threshold-4", "threshold-8", "threshold-16", "heterogeneous-cap",
     "missing-mother", "missing-father", "duplicate", "conflict", "ar-downgrade"])


@dataclass(frozen=True)
class ProfileReview:
    profile: PolicyProfile
    evaluator: str
    source_sha256: str
    source_version: str
    source_locator: str
    extraction_sha256: str
    fixtures_sha256: str
    implementation_sha256: str
    reviewer_id: str
    reviewed_on: str
    rationale: str
    decision: str
    purpose: str

    def __post_init__(self):
        if not isinstance(self.profile, PolicyProfile):
            raise ContractError("Explicit policy profile required")
        for name in ("source_sha256", "extraction_sha256", "fixtures_sha256", "implementation_sha256"):
            digest(getattr(self, name))
        for name in ("evaluator", "source_version", "source_locator", "reviewer_id", "reviewed_on", "rationale"):
            text(getattr(self, name), name)
        if date.fromisoformat(self.reviewed_on).isoformat() != self.reviewed_on:
            raise ContractError("Canonical ISO review date required")
        if self.decision not in ("APPROVED", "PENDING", "REJECTED"):
            raise ContractError("Explicit source-review decision required")
        if self.purpose not in ("research", "synthetic_test"):
            raise ContractError("Explicit profile purpose required")
        if self.profile.automation_authorizations:
            raise ContractError("This increment never authorizes automated evidence counting")

    @property
    def review_id(self) -> str:
        return stable_id("case-profile-review-v1", self)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ContractError("Duplicate artifact JSON key")
        result[key] = value
    return result


def _json(body: bytes):
    if len(body) > 2 * 1024 * 1024:
        raise ContractError("Review artifact exceeds limit")
    def nonfinite(value):
        raise ContractError("Nonfinite review data")
    return json.loads(body, object_pairs_hook=_pairs, parse_constant=nonfinite)


def fixture_outcome(result: DeNovoResult):
    """Exact scientific and review outputs; generated IDs are tested separately."""
    a = result.assessment
    return {"criterion": a.criterion, "state": a.state.value, "strength": a.proposed_strength.value,
            "review": a.review.value, "eligibility": a.eligibility.value,
            "applied_strength": a.applied_strength.value, "authorization": a.automation_authorization,
            "policy": {"policy_id": a.policy.policy_id, "version": a.policy.version},
            "reasons": list(a.reason_codes), "raw": result.raw_quarter_points,
            "capped": result.capped_quarter_points, "included": list(result.included),
            "excluded": [list(x) for x in result.excluded], "dependencies": list(result.dependencies)}


def verify_profile(repository, review: ProfileReview, *, allow_synthetic: bool = False) -> None:
    """Read retained source, extraction and exact fixture bytes; fail closed."""
    if type(allow_synthetic) is not bool:
        raise ContractError("Synthetic-test permission must be an explicit boolean")
    if not isinstance(review, ProfileReview) or review.decision != "APPROVED":
        raise ContractError("Approved source-review attestation required")
    if review.purpose == "synthetic_test" and not allow_synthetic:
        raise ContractError("Synthetic test profiles cannot be activated for research")
    if review.evaluator != EVALUATOR:
        raise ContractError("Criterion evaluator not implemented; no fallback")
    if review.implementation_sha256 != code_digest():
        raise ContractError("Profile must be reviewed against this implementation")
    profile = review.profile
    if (profile.level != PolicyLevel.SVI or profile.strengths != review_profile().strengths
            or profile.ref == review_profile().ref or profile.inheritance not in ("AD", "AR")
            or profile.gene is None or profile.disease is None):
        raise ContractError("Only explicitly scoped, unchanged de novo SVI proposal rules are supported")
    repository.artifact(review.source_sha256)
    extraction = _json(repository.artifact(review.extraction_sha256))
    required = {"source_sha256", "source_version", "source_locator", "evaluator", "implementation_sha256", "rules"}
    if type(extraction) is not dict or set(extraction) != required:
        raise ContractError("Incomplete source extraction")
    for key in required - {"rules"}:
        if extraction[key] != getattr(review, key):
            raise ContractError("Source extraction differs from reviewed profile")
    text(extraction["rules"], "reviewed rule extraction")
    pack = _json(repository.artifact(review.fixtures_sha256))
    if (type(pack) is not dict or set(pack) != {"schema", "cases"}
            or pack["schema"] != "de-novo-fixtures-v1" or type(pack["cases"]) is not list
            or not 1 <= len(pack["cases"]) <= 128):
        raise ContractError("Bounded exact fixture pack required")
    ids = set()
    for fixture in pack["cases"]:
        if type(fixture) is not dict or set(fixture) != {"id", "context", "events", "expected"}:
            raise ContractError("Incomplete exact fixture")
        text(fixture["id"], "fixture id")
        if fixture["id"] in ids:
            raise ContractError("Duplicate fixture identity")
        ids.add(fixture["id"])
        context = InterpretationContext(**fixture["context"])
        if type(fixture["events"]) is not list or len(fixture["events"]) > 100:
            raise ContractError("Bounded fixture events required")
        events = []
        for raw in fixture["events"]:
            values = dict(raw)
            values["fact"] = EvidenceFact(**values["fact"])
            events.append(DeNovoEvent(**values))
        actual = fixture_outcome(evaluate_de_novo(context, events, review_profile()))
        if canonical_json(actual) != canonical_json(fixture["expected"]):
            raise ContractError("Reviewed fixture does not reproduce")
    if not REQUIRED_FIXTURES <= ids:
        raise ContractError("Required de novo fixture coverage is incomplete")


@dataclass(frozen=True)
class FamilyDeNovoProposal:
    result: DeNovoResult
    facts: Tuple[EvidenceFact, ...]
    context: InterpretationContext
    cases: Tuple[FamilyCase, ...]
    profile_review: Optional[ProfileReview]


@dataclass(frozen=True)
class ScopedFamilyDeNovoProposal(FamilyDeNovoProposal):
    scope_guard: str


def evaluate_family_de_novo(repository, context: InterpretationContext, cases: Tuple[FamilyCase, ...],
                            profile_review: Optional[ProfileReview] = None, *,
                            allow_synthetic: bool = False,
                            scope_guard: Optional[str] = None) -> FamilyDeNovoProposal:
    """Read-only proposal. Profile review does not approve case-level evidence."""
    if type(cases) not in (tuple, list) or len(cases) > 1000:
        raise ContractError("Bounded family cases required")
    if not isinstance(context, InterpretationContext) or canonical_json(repository.get(context.context_id)) != canonical_json(context):
        raise ContractError("Exact retained context required")
    if profile_review is not None:
        verify_profile(repository, profile_review, allow_synthetic=allow_synthetic)
        PolicyRegistry((profile_review.profile,)).resolve((profile_review.profile.ref,), "PS2", context)
    prepared = [prepare_family(repository, context, c) for c in cases]
    prepared.sort(key=lambda pair: pair[0].fact.event_id)
    events = tuple(p[0] for p in prepared)
    facts = {f.event_id: f for event, phenotype in prepared for f in (event.fact, phenotype)}
    result = None
    if scope_guard is not None:
        from .scn1a_scope import intercept
        result = intercept(context, events, scope_guard)
    if result is None:
        result = evaluate_de_novo(context, events, review_profile() if profile_review is not None else None)
    policy = profile_review.profile.ref if profile_review else result.assessment.policy
    assessment = replace(result.assessment,
        assessment_id=stable_id(EVALUATOR, [result, profile_review, sorted(facts)]),
        policy=policy, fact_ids=tuple(sorted(facts)),
        source_ids=tuple(sorted({s for f in facts.values() for s in f.source_ids})))
    # Include the shared phenotype facts so the existing harmonizer sees reuse.
    result = replace(result, assessment=assessment,
                     dependencies=tuple(sorted({p.event_id for _, p in prepared})))
    ordered_cases = tuple(sorted(cases, key=canonical_json))
    if scope_guard is not None:
        return ScopedFamilyDeNovoProposal(result, tuple(facts[k] for k in sorted(facts)),
                                         context, ordered_cases, profile_review, scope_guard)
    return FamilyDeNovoProposal(result, tuple(facts[k] for k in sorted(facts)), context, ordered_cases, profile_review)


def family_proposal_contract(proposal: FamilyDeNovoProposal) -> CaseProposal:
    """Adapt the existing audit without changing stored records or scientific rules."""
    if not isinstance(proposal, FamilyDeNovoProposal):
        raise ContractError("FamilyDeNovoProposal required")
    review = proposal.profile_review
    resources = () if review is None else tuple(sorted({
        review.source_sha256, review.extraction_sha256, review.fixtures_sha256}))
    qcs = tuple(sorted({key for case in proposal.cases for key in
                       (case.proband_qc_id, case.mother_qc_id, case.father_qc_id) if key is not None}))
    return CaseProposal(proposal.context, proposal.result.assessment, proposal.facts,
                        proposal.result.dependencies, qcs, EVALUATOR,
                        review.implementation_sha256 if review else code_digest(),
                        hashlib.sha256(canonical_json(proposal).encode("utf-8")).hexdigest(),
                        resources, review.review_id if review else None)


def persist_family_proposal(repository, proposal: FamilyDeNovoProposal, *, allow_synthetic: bool = False,
                            parent_id: Optional[str] = None) -> str:
    """Atomically retain the complete audit and its case-level pending assessment."""
    if not isinstance(proposal, FamilyDeNovoProposal):
        raise ContractError("FamilyDeNovoProposal required")
    reproduced = evaluate_family_de_novo(repository, proposal.context, proposal.cases, proposal.profile_review,
                                        allow_synthetic=allow_synthetic,
                                        scope_guard=getattr(proposal, "scope_guard", None))
    if reproduced != proposal:
        raise ContractError("Family proposal does not reproduce")
    body = canonical_json(proposal).encode("utf-8")
    if len(body) > 2 * 1024 * 1024:
        raise ContractError("Proposal audit exceeds replay limit")
    with repository.atomic():
        profile = proposal.profile_review.profile if proposal.profile_review else review_profile()
        repository.put(profile)
        for fact in proposal.facts:
            repository.put(fact)
        audit_sha = repository.add_artifact(body)
        verify_retained_proposal(repository, family_proposal_contract(proposal), code_digest())
        audit = SourceRecord(audit_sha, EVALUATOR, 1, {"kind": EVALUATOR})
        sources, linked = _linked(proposal, audit, parent_id)
        for source in sources:
            repository.put(source)
        repository.put(linked)
        return linked.assessment_id


def _linked(proposal, audit, parent_id=None):
    sources = [audit]
    if proposal.profile_review is not None:
        r = proposal.profile_review
        for label, sha in (("source", r.source_sha256), ("extraction", r.extraction_sha256), ("fixtures", r.fixtures_sha256)):
            sources.append(SourceRecord(sha, EVALUATOR + ":" + label, 1, {"profile_review_id": r.review_id}))
    original = proposal.result.assessment
    ids = [s.record_id for s in sources]
    linked = replace(original, assessment_id=stable_id("retained-case-assessment-v1", [original, ids, parent_id]),
                     parent_id=parent_id,
                     source_ids=tuple(sorted(set(original.source_ids) | set(ids))))
    return sources, linked


def _case(data):
    from ..inheritance.family import FamilyMember, FamilyRelationship
    from ..phenotype import PhenotypeObservation
    from ..phenotype.review import PhenotypeReview
    values = dict(data)
    relation = dict(values["relationship"])
    for name in ("child", "mother", "father"):
        if relation[name] is not None:
            relation[name] = FamilyMember(**relation[name])
    values["relationship"] = FamilyRelationship(**relation)
    phenotype = dict(values["phenotype"])
    phenotype["observations"] = tuple(PhenotypeObservation(**o) for o in phenotype["observations"])
    values["phenotype"] = PhenotypeReview(**phenotype)
    return FamilyCase(**values)


def replay_family_proposal(repository, assessment_id: str, *, allow_synthetic: bool = False):
    """Read-only recomputation of the original proposal, not a review revision."""
    from ..execution import _profile
    assessment = repository.get(assessment_id)
    audits = [repository.get(s) for s in assessment["source_ids"]
              if repository.get(s)["original"].get("kind") == EVALUATOR]
    if len(audits) != 1:
        raise ContractError("Exactly one retained family proposal audit required")
    audit = SourceRecord(**audits[0])
    retained = _json(repository.artifact(audit.artifact_sha256))
    context = InterpretationContext(**retained["context"])
    review = retained["profile_review"]
    if review is not None:
        review = dict(review)
        review["profile"] = _profile(review["profile"])
        review = ProfileReview(**review)
    actual = evaluate_family_de_novo(repository, context, tuple(_case(c) for c in retained["cases"]),
                                    review, allow_synthetic=allow_synthetic,
                                    scope_guard=retained.get("scope_guard"))
    verify_retained_proposal(repository, family_proposal_contract(actual), code_digest())
    sources, linked = _linked(actual, audit, assessment["parent_id"])
    matched = canonical_json(actual) == canonical_json(retained) and canonical_json(linked) == canonical_json(assessment)
    for fact in actual.facts:
        matched = canonical_json(repository.get(fact.event_id)) == canonical_json(fact) and matched
    for source in sources:
        matched = canonical_json(repository.get(source.record_id)) == canonical_json(source) and matched
    return freeze({"assessment_id": assessment_id, "status": "MATCH" if matched else "MISMATCH"})
