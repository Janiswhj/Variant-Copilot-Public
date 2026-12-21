"""Shared pending-proposal boundary, not scientific scoring or authorization."""
from dataclasses import dataclass
from typing import Optional, Tuple

from ..errors import ContractError
from ..models import (AssessmentState, CriterionAssessment, Eligibility, EvidenceFact,
                      InterpretationContext, ReviewStatus, SourceRecord, Strength,
                      digest, strings, text)
from ..serialization import canonical_json, stable_id

VERSION = "case-proposal-contract-v1"
CASE_CRITERIA = frozenset(("PS2", "PM6", "PP1", "BS4", "PM3", "BP2", "PP4", "PS4", "BS2", "BP5"))


@dataclass(frozen=True)
class CaseProposal:
    """Common envelope around criterion-specific retained replay inputs.

    A profile review ID identifies an attestation; it does not establish its
    validity. The evaluator must independently verify profile scope and review.
    QC may concern relatives, so their sample roles belong in the replay inputs.
    """
    context: InterpretationContext
    assessment: CriterionAssessment
    facts: Tuple[EvidenceFact, ...]
    dependency_fact_ids: Tuple[str, ...]
    qc_ids: Tuple[str, ...]
    evaluator: str
    implementation_sha256: str
    replay_artifact_sha256: str
    resource_sha256: Tuple[str, ...]
    profile_review_id: Optional[str] = None
    version: str = VERSION

    def __post_init__(self) -> None:
        if self.version != VERSION:
            raise ContractError("Unsupported case proposal contract version")
        if not isinstance(self.context, InterpretationContext) or not isinstance(self.assessment, CriterionAssessment):
            raise ContractError("Typed context and assessment required")
        a = self.assessment
        if a.criterion not in CASE_CRITERIA or a.context_id != self.context.context_id:
            raise ContractError("Case criterion and exact context required")
        if (a.review != ReviewStatus.PENDING or a.eligibility != Eligibility.PENDING
                or a.applied_strength != Strength.NONE or a.automation_authorization is not None
                or a.reviewer_id is not None):
            raise ContractError("Generated proposals must remain pending with zero applied weight")
        if not a.reason_codes or not a.rationale.strip():
            raise ContractError("Proposal reasons and rationale required")
        if a.state == AssessmentState.MET:
            if a.proposed_strength == Strength.NONE or self.profile_review_id is None:
                raise ContractError("MET requires proposed strength and a profile review reference")
        elif a.proposed_strength != Strength.NONE:
            raise ContractError("Unevaluated, unmet or inapplicable proposals cannot propose weight")
        if self.profile_review_id is None and a.state != AssessmentState.NOT_EVALUATED:
            raise ContractError("Missing profile review must remain NOT_EVALUATED")
        if self.profile_review_id is not None:
            text(self.profile_review_id, "profile review ID")
        if type(self.facts) not in (tuple, list) or len(self.facts) > 10000:
            raise ContractError("Bounded typed facts required")
        if any(not isinstance(f, EvidenceFact) for f in self.facts):
            raise ContractError("EvidenceFact required")
        ids = [f.event_id for f in self.facts]
        if len(set(ids)) != len(ids) or any(f.context_id != a.context_id for f in self.facts):
            raise ContractError("Duplicate or cross-context facts")
        if set(ids) != set(a.fact_ids):
            raise ContractError("Assessment must account for every proposal fact")
        sources = {s for f in self.facts for s in f.source_ids}
        if sources != set(a.source_ids):
            raise ContractError("Proposal sources must match its facts; audit links are added separately")
        if a.state == AssessmentState.MET and not ids:
            raise ContractError("MET requires source-linked facts")
        object.__setattr__(self, "facts", tuple(sorted(self.facts, key=lambda f: f.event_id)))
        for name in ("dependency_fact_ids", "qc_ids", "resource_sha256"):
            values = strings(getattr(self, name), name)
            if len(values) > 10000:
                raise ContractError("Proposal references exceed limit")
            object.__setattr__(self, name, tuple(sorted(values)))
        if not set(self.dependency_fact_ids) <= set(ids):
            raise ContractError("Dependencies must reference included, source-linked facts")
        text(self.evaluator, "evaluator version")
        for sha in (self.implementation_sha256, self.replay_artifact_sha256) + self.resource_sha256:
            digest(sha)

    @property
    def proposal_id(self) -> str:
        return stable_id(VERSION, self)


def verify_retained_proposal(repository, proposal: CaseProposal, implementation_sha256: str) -> None:
    """Check retained prerequisites, not scientific validity or numerical replay."""
    if not isinstance(proposal, CaseProposal):
        raise ContractError("CaseProposal required")
    digest(implementation_sha256)
    if proposal.implementation_sha256 != implementation_sha256:
        raise ContractError("Proposal implementation mismatch")
    if canonical_json(repository.get(proposal.context.context_id)) != canonical_json(proposal.context):
        raise ContractError("Retained context mismatch")
    for fact in proposal.facts:
        if canonical_json(repository.get(fact.event_id)) != canonical_json(fact):
            raise ContractError("Retained fact mismatch")
    for key in proposal.assessment.source_ids:
        source = SourceRecord(**repository.get(key))
        if source.record_id != key:
            raise ContractError("Retained source mismatch")
        repository.artifact(source.artifact_sha256)
    for sha in (proposal.replay_artifact_sha256,) + proposal.resource_sha256:
        repository.artifact(sha)
    for key in proposal.qc_ids:
        report = repository.qc_report(key)
        observation = repository.get(report["result"]["observation_id"])
        if observation["allele_id"] != proposal.context.allele_id:
            raise ContractError("Cross-allele QC prerequisite")
