"""Accepted-evidence adapter around the existing local Table 5 classifier."""

from dataclasses import dataclass, replace
from functools import lru_cache
import importlib.util
from pathlib import Path
from typing import Optional, Tuple

from ..errors import ContractError
from ..evidence import ReviewBundle, harmonize
from ..models import Eligibility, PolicyRef, Strength, strings
from ..policies import PolicyRegistry, legacy_combiner_capabilities
from ..serialization import stable_id
from ..storage.records import Interpretation

POLICY = PolicyRef("local-table5", "ACMG-AMP-2015/table-5/project-implementation-v1")
STRICT_POLICY = PolicyRef("local-table5-strict-review", "strict-review-v1")
ADAPTER_VERSION = "accepted-table5-v1"
VUS = "Uncertain Significance (VUS)"
WEIGHTS = {Strength.VERY_STRONG: "Very Strong", Strength.STRONG: "Strong",
           Strength.MODERATE: "Moderate", Strength.SUPPORTING: "Supporting",
           Strength.STAND_ALONE: "Stand-alone"}


@lru_cache(maxsize=1)
def _engine():
    path = Path(__file__).resolve().parents[2] / "Full ACMG Classification Engine.py"
    spec = importlib.util.spec_from_file_location("_local_table5_engine", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if module.RULE_VERSION != POLICY.version:
        raise ContractError("Combiner rule version mismatch")
    return module.FullACMGClassifier


@dataclass(frozen=True)
class CombinationResult:
    context_id: str
    accepted_set_id: str
    review_snapshot_id: str
    policy: PolicyRef
    adapter_version: str
    disposition: str
    tier: Optional[str]
    reason_codes: Tuple[str, ...]
    operational_failures: Tuple[str, ...]
    complete: bool
    pending_count: int
    unsupported_ids: Tuple[str, ...]
    evidence: Tuple[Tuple[str, str, str], ...]
    counts: Tuple[Tuple[str, int], ...]
    pathogenic_tier: Optional[str]
    benign_tier: Optional[str]

    @property
    def result_id(self) -> str:
        return stable_id(ADAPTER_VERSION, self)

    def interpretation(self, manifest_id: str, parent_id: Optional[str] = None) -> Interpretation:
        """Storage envelope; the caller must retain this full decision trace too."""
        key = stable_id("combined-interpretation-v1", [self.result_id, manifest_id, parent_id])
        return Interpretation(key, self.context_id, manifest_id, self.accepted_set_id,
                              self.disposition, self.tier, parent_id,
                              ", ".join(self.reason_codes))


def combine(bundle: ReviewBundle, *, complete: bool,
            operational_failures: Tuple[str, ...] = (), policy: PolicyRef = POLICY) -> CombinationResult:
    """Combine a reproduced M1 review snapshot with explicit operational status.

    Pending evidence is retained but never counted. Unsupported active evidence
    blocks classification even if the review gate omitted it from the accepted set.
    """
    if not isinstance(bundle, ReviewBundle) or type(complete) is not bool:
        raise ContractError("Review bundle and explicit completeness boolean required")
    if policy == STRICT_POLICY:
        baseline = combine(bundle, complete=complete, operational_failures=operational_failures)
        blocked = baseline.pending_count > 0 or bool(baseline.pathogenic_tier and baseline.benign_tier)
        reasons = baseline.reason_codes + (("PENDING_REVIEW_BLOCKS_CLASSIFICATION",) if baseline.pending_count else ())
        return replace(baseline, policy=STRICT_POLICY, adapter_version="accepted-table5-strict-review-v1",
                       disposition="REVIEW_REQUIRED" if blocked else baseline.disposition,
                       tier=None if blocked else baseline.tier, reason_codes=reasons)
    if policy != POLICY:
        raise ContractError("Unsupported combining policy")
    failures = tuple(sorted(strings(operational_failures, "operational_failures")))
    if bundle.capabilities != legacy_combiner_capabilities():
        raise ContractError("Review capabilities differ from selected combiner")
    reproduced = harmonize(bundle.context, bundle.inputs, bundle.facts,
                           PolicyRegistry(bundle.profiles), tuple(p.ref for p in bundle.profiles),
                           bundle.capabilities)
    if reproduced != bundle:
        raise ContractError("Review snapshot does not reproduce")
    unsupported = tuple(a.assessment_id for a in bundle.assessments
                        if a.eligibility == Eligibility.UNSUPPORTED)
    pending = sum(a.eligibility == Eligibility.PENDING for a in bundle.assessments)
    accepted = set(bundle.accepted.assessment_ids)
    evidence = tuple(sorted((a.criterion, a.applied_strength.value, a.assessment_id)
                            for a in bundle.assessments if a.assessment_id in accepted))
    reasons = []
    if failures:
        reasons.append("OPERATIONAL_FAILURE")
    if not complete:
        reasons.append("INCOMPLETE_EXECUTION")
    if unsupported:
        reasons.append("UNSUPPORTED_COMBINATION")
    tier = pathogenic = benign = None
    counts = ()
    if not reasons:
        classifier = _engine()()
        values = {code: True for code, _, _ in evidence}
        weights = {code: WEIGHTS[Strength(strength)] for code, strength, _ in evidence}
        classifier.evaluate_evidence(values, weights)
        tier = classifier.calculate_final_tier()
        # Separate passes expose both qualifying directions using the same rules.
        for prefix in ("P", "B"):
            subset = {code: True for code in values if code.startswith(prefix)}
            classifier.evaluate_evidence(subset, {code: weights[code] for code in subset})
            outcome = classifier.calculate_final_tier()
            if prefix == "P":
                pathogenic = None if outcome == VUS else outcome
            else:
                benign = None if outcome == VUS else outcome
        counts = tuple((label, sum(code.startswith(prefix) and strength == level
                                   for code, strength, _ in evidence))
                       for label, prefix, level in (
                           ("PVS", "P", "VERY_STRONG"), ("PS", "P", "STRONG"),
                           ("PM", "P", "MODERATE"), ("PP", "P", "SUPPORTING"),
                           ("BA", "B", "STAND_ALONE"), ("BS", "B", "STRONG"),
                           ("BP", "B", "SUPPORTING")))
        if pathogenic and benign:
            reasons.append("OPPOSING_QUALIFYING_COMBINATIONS")
        elif tier == VUS:
            reasons.append("INSUFFICIENT_ACCEPTED_EVIDENCE")
        else:
            reasons.append("SUPPORTED_TABLE5_COMBINATION")
    return CombinationResult(bundle.context.context_id, bundle.accepted.accepted_set_id,
        stable_id("review-snapshot-v1", bundle), policy, ADAPTER_VERSION,
        "CLASSIFIED" if tier is not None else "REVIEW_REQUIRED", tier, tuple(reasons),
        failures, complete, pending, unsupported, evidence, counts, pathogenic, benign)
