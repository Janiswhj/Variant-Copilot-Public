"""Opt-in mapping of retained provider assertions to pending canonical evidence."""

from dataclasses import dataclass
import json
from typing import Optional, Tuple

from ..errors import ContractError
from ..interfaces import SourceResult
from ..models import (AssessmentState, CriterionAssessment, Eligibility, EvidenceFact,
                      PolicyRef, SourceRecord, Strength, text)
from ..serialization import canonical_json, primitive, stable_id
from .provider import _sha

ADAPTER_VERSION = "provider-review-v1"


@dataclass(frozen=True)
class ProviderSelection:
    attempt_id: str
    result_id: str
    criterion: str
    policy: PolicyRef
    rationale: str
    parent_id: Optional[str] = None

    def __post_init__(self):
        for name in ("attempt_id", "result_id", "criterion", "rationale"):
            text(getattr(self, name), name)
        if not isinstance(self.policy, PolicyRef):
            raise ContractError("Explicit local assessment policy required")
        if self.parent_id is not None:
            text(self.parent_id, "parent_id")


@dataclass(frozen=True)
class ProviderProposal:
    selection: ProviderSelection
    sources: Tuple[SourceRecord, ...]
    fact: EvidenceFact
    assessment: CriterionAssessment
    audit: bytes


def prepare_provider_assessment(repository, selection: ProviderSelection) -> ProviderProposal:
    """Read and verify a successful attempt; never launch, infer, or approve evidence."""
    if not isinstance(selection, ProviderSelection):
        raise ContractError("Explicit provider selection required")
    attempt = repository.provider_attempt(selection.attempt_id)
    if attempt["receipt"]["status"] != "SUCCESS":
        raise ContractError("Failed providers cannot produce fallback assessments")
    if selection.result_id not in attempt["result_ids"]:
        raise ContractError("Source result is not part of the selected attempt")
    result = SourceResult(**repository.get(selection.result_id))
    if selection.criterion not in result.raw_assessments:
        raise ContractError("Unreported criteria remain absent; no missing-to-unmet inference")
    assertion = result.raw_assessments[selection.criterion]
    # The neutral envelope contains one explicit allele per result, not VCF ALT indices.
    sources = tuple(SourceRecord(sha, result.request_id, 1,
                                 {"kind": "provider-result", "result": primitive(result)})
                    for sha in result.artifact_ids)
    fact_sources = tuple(sorted(source.record_id for source in sources))
    fact = EvidenceFact(stable_id("provider-result-fact-v1", [result, fact_sources]),
                        result.context_id, fact_sources,
                        {"kind": "raw_provider_assertions", "result_id": result.request_id,
                         "raw_classification": result.raw_classification,
                         "raw_assessments": result.raw_assessments,
                         "independence": "unresolved_shared_source_result"})
    audit = canonical_json({"adapter": ADAPTER_VERSION, "selection": selection}).encode("utf-8")
    if len(audit) > 1024 * 1024:
        raise ContractError("Provider selection audit exceeds 1 MiB")
    audit_source = SourceRecord(_sha(audit), ADAPTER_VERSION, 1, {"kind": ADAPTER_VERSION})
    prohibited = selection.criterion in ("PP5", "BP6")
    assessment = CriterionAssessment(
        stable_id(ADAPTER_VERSION, [selection, result, fact, audit_source]),
        result.context_id, selection.criterion, selection.policy,
        state=AssessmentState(assertion["state"]),
        proposed_strength=Strength(assertion["strength"]),
        eligibility=Eligibility.SUPPRESSED if prohibited else Eligibility.PENDING,
        reason_codes=(("PROHIBITED_CRITERION",) if prohibited else ("EXPLICIT_SOURCE_REVIEW_REQUIRED",)),
        fact_ids=(fact.event_id,), source_ids=tuple(sorted(fact_sources + (audit_source.record_id,))),
        parent_id=selection.parent_id, rationale=selection.rationale)
    return ProviderProposal(selection, sources + (audit_source,), fact, assessment, audit)


def persist_provider_assessment(repository, proposal: ProviderProposal) -> str:
    """Recompute and atomically append the pending proposal; never change raw output."""
    if not isinstance(proposal, ProviderProposal):
        raise ContractError("ProviderProposal required")
    if prepare_provider_assessment(repository, proposal.selection) != proposal:
        raise ContractError("Provider proposal differs from retained source recomputation")
    with repository.atomic():
        repository.add_artifact(proposal.audit)
        for source in proposal.sources:
            repository.put(source)
        repository.put(proposal.fact)
        repository.put(proposal.assessment)
    return proposal.assessment.assessment_id


def replay_provider_assessment(repository, assessment_id: str) -> str:
    """Rebuild an original adapter proposal from retained artifacts, without writes."""
    stored = repository.get(assessment_id)
    audits = [repository.get(key) for key in stored["source_ids"]
              if repository.get(key)["original"].get("kind") == ADAPTER_VERSION]
    if len(audits) != 1:
        raise ContractError("Exactly one provider selection audit required")
    audit = repository.artifact(audits[0]["artifact_sha256"])
    data = json.loads(audit)
    if data["adapter"] != ADAPTER_VERSION:
        raise ContractError("Unsupported provider review adapter version")
    values = dict(data["selection"])
    values["policy"] = PolicyRef(**values["policy"])
    proposal = prepare_provider_assessment(repository, ProviderSelection(**values))
    matches = (proposal.audit == audit and canonical_json(proposal.assessment) == canonical_json(stored)
               and canonical_json(repository.get(proposal.fact.event_id)) == canonical_json(proposal.fact)
               and all(canonical_json(repository.get(s.record_id)) == canonical_json(s)
                       for s in proposal.sources))
    return "MATCH" if matches else "MISMATCH"
