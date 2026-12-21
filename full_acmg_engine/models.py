"""Immutable Python 3.8-compatible boundaries; no inference or clinical rules."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional, Tuple

from .errors import ContractError
from .serialization import freeze, stable_id


class AssessmentState(str, Enum):
    MET = "MET"
    NOT_MET = "NOT_MET"
    NOT_EVALUATED = "NOT_EVALUATED"
    INAPPLICABLE = "INAPPLICABLE"


class ReviewStatus(str, Enum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class Eligibility(str, Enum):
    ELIGIBLE = "ELIGIBLE"
    PENDING = "PENDING"
    SUPPRESSED = "SUPPRESSED"
    UNSUPPORTED = "UNSUPPORTED"


class Strength(str, Enum):
    NONE = "NONE"
    SUPPORTING = "SUPPORTING"
    MODERATE = "MODERATE"
    STRONG = "STRONG"
    VERY_STRONG = "VERY_STRONG"
    STAND_ALONE = "STAND_ALONE"


STANDARD_CODES = frozenset(
    ["PVS1", "BA1"] +
    [prefix + str(i) for prefix, maximum in
     (("PS", 4), ("PM", 6), ("PP", 5), ("BS", 4), ("BP", 7))
     for i in range(1, maximum + 1)]
)


def text(value: str, name: str) -> None:
    if type(value) is not str or not value.strip() or value != value.strip():
        raise ContractError(name + " must be nonempty text without surrounding whitespace")


def digest(value: str) -> None:
    if type(value) is not str or re.fullmatch("[0-9a-f]{64}", value) is None:
        raise ContractError("Expected lowercase SHA-256")


def enum_value(value: Enum, kind: type) -> None:
    if not isinstance(value, kind):
        raise ContractError("Expected " + kind.__name__)


def strings(value: Any, name: str) -> Tuple[str, ...]:
    if type(value) not in (list, tuple):
        raise ContractError(name + " must be a sequence")
    for item in value:
        text(item, name)
    if len(set(value)) != len(value):
        raise ContractError(name + " contains duplicates")
    return tuple(value)


def metadata(value: Any) -> Mapping:
    if not isinstance(value, Mapping):
        raise ContractError("Metadata must be an object")
    return freeze(value)


@dataclass(frozen=True)
class PolicyRef:
    policy_id: str
    version: str

    def __post_init__(self) -> None:
        text(self.policy_id, "policy_id")
        text(self.version, "version")


@dataclass(frozen=True)
class ReferenceIdentity:
    assembly: str
    accession: str
    fasta_sha256: str

    def __post_init__(self) -> None:
        for name in ("assembly", "accession"):
            text(getattr(self, name), name)
        digest(self.fasta_sha256)


@dataclass(frozen=True)
class Allele:
    reference: ReferenceIdentity
    contig: str
    position: int
    ref: str
    alt: str
    representation_policy: str

    def __post_init__(self) -> None:
        if not isinstance(self.reference, ReferenceIdentity):
            raise ContractError("Explicit reference identity required")
        text(self.contig, "contig")
        text(self.representation_policy, "representation_policy")
        if type(self.position) is not int or self.position < 1:
            raise ContractError("Position must be a positive 1-based integer")
        if any(type(a) is not str or re.fullmatch("[ACGTN]+", a) is None
               for a in (self.ref, self.alt)) or self.ref == self.alt:
            raise ContractError("Distinct uppercase sequence alleles required")

    @property
    def allele_id(self) -> str:
        return stable_id("allele-v1", self)


@dataclass(frozen=True)
class SourceRecord:
    artifact_sha256: str
    locator: str
    alternate_index: int
    original: Mapping

    def __post_init__(self) -> None:
        digest(self.artifact_sha256)
        text(self.locator, "locator")
        if type(self.alternate_index) is not int or self.alternate_index < 1:
            raise ContractError("Alternate index must be a positive integer")
        object.__setattr__(self, "original", metadata(self.original))

    @property
    def record_id(self) -> str:
        return stable_id("source-record-v1", self)


@dataclass(frozen=True)
class SampleObservation:
    sample_id: str
    family_id: Optional[str]
    assay_id: str
    allele_id: str
    source_record_id: str
    genotype: Tuple[Optional[int], ...]
    measurements: Mapping = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("sample_id", "assay_id", "allele_id", "source_record_id"):
            text(getattr(self, name), name)
        if self.family_id is not None:
            text(self.family_id, "family_id")
        if type(self.genotype) not in (tuple, list) or not self.genotype:
            raise ContractError("Explicit genotype/ploidy required; use None for unknown alleles")
        if any(a is not None and (type(a) is not int or a < 0) for a in self.genotype):
            raise ContractError("Genotype alleles must be nonnegative integers or None")
        object.__setattr__(self, "genotype", tuple(self.genotype))
        object.__setattr__(self, "measurements", metadata(self.measurements))

    @property
    def observation_id(self) -> str:
        return stable_id("observation-v1", self)


@dataclass(frozen=True)
class InterpretationContext:
    allele_id: str
    gene: str
    transcript: str
    transcript_version: str
    disease: str
    inheritance: str
    mechanism: str
    scope_id: str
    scope_kind: str

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            text(getattr(self, name), name)
        if self.scope_kind not in ("case", "family", "cohort"):
            raise ContractError("Unknown context scope kind")

    @property
    def context_id(self) -> str:
        return stable_id("context-v1", self)


@dataclass(frozen=True)
class EvidenceFact:
    event_id: str
    context_id: str
    source_ids: Tuple[str, ...]
    observations: Mapping

    def __post_init__(self) -> None:
        text(self.event_id, "event_id")
        text(self.context_id, "context_id")
        object.__setattr__(self, "source_ids", strings(self.source_ids, "source_ids"))
        if not self.source_ids:
            raise ContractError("Evidence facts require sources")
        object.__setattr__(self, "observations", metadata(self.observations))


@dataclass(frozen=True)
class CriterionAssessment:
    assessment_id: str
    context_id: str
    criterion: str
    policy: PolicyRef
    state: AssessmentState = AssessmentState.NOT_EVALUATED
    review: ReviewStatus = ReviewStatus.PENDING
    eligibility: Eligibility = Eligibility.PENDING
    proposed_strength: Strength = Strength.NONE
    applied_strength: Strength = Strength.NONE
    reason_codes: Tuple[str, ...] = ()
    fact_ids: Tuple[str, ...] = ()
    source_ids: Tuple[str, ...] = ()
    automation_authorization: Optional[str] = None
    reviewer_id: Optional[str] = None
    parent_id: Optional[str] = None
    rationale: str = ""

    def __post_init__(self) -> None:
        text(self.assessment_id, "assessment_id")
        text(self.context_id, "context_id")
        if type(self.criterion) is not str or self.criterion not in STANDARD_CODES:
            raise ContractError("Unknown canonical criterion (aliases require an adapter)")
        if not isinstance(self.policy, PolicyRef):
            raise ContractError("Explicit policy version required")
        for value, kind in ((self.state, AssessmentState), (self.review, ReviewStatus),
                            (self.eligibility, Eligibility), (self.proposed_strength, Strength),
                            (self.applied_strength, Strength)):
            enum_value(value, kind)
        for name in ("reason_codes", "fact_ids", "source_ids"):
            object.__setattr__(self, name, strings(getattr(self, name), name))
        for name in ("automation_authorization", "reviewer_id", "parent_id"):
            if getattr(self, name) is not None:
                text(getattr(self, name), name)
        if type(self.rationale) is not str:
            raise ContractError("Rationale must be text")
        if self.parent_id == self.assessment_id:
            raise ContractError("An assessment cannot be its own parent")
        if self.review in (ReviewStatus.APPROVED, ReviewStatus.REJECTED):
            if self.reviewer_id is None or not self.rationale.strip():
                raise ContractError("Review decisions require reviewer and rationale")
        if self.review == ReviewStatus.NOT_REQUIRED and self.automation_authorization is None:
            raise ContractError("NOT_REQUIRED needs explicit automation authorization")
        if self.review == ReviewStatus.REJECTED and self.eligibility != Eligibility.SUPPRESSED:
            raise ContractError("Rejected evidence must be suppressed")
        if self.eligibility == Eligibility.ELIGIBLE:
            if (self.state != AssessmentState.MET or
                    self.review not in (ReviewStatus.APPROVED, ReviewStatus.NOT_REQUIRED)):
                raise ContractError("Eligible evidence requires MET and a completed review gate")
            if self.criterion in ("PP5", "BP6"):
                raise ContractError("Prohibited criterion cannot be eligible")
            if (self.applied_strength == Strength.NONE or
                    self.applied_strength != self.proposed_strength):
                raise ContractError("Eligible strength must match explicit proposed strength")
            if not self.fact_ids or not self.source_ids:
                raise ContractError("Eligible evidence requires fact and source links")
        elif self.applied_strength != Strength.NONE:
            raise ContractError("Ineligible evidence cannot carry applied weight")
        if self.eligibility in (Eligibility.SUPPRESSED, Eligibility.UNSUPPORTED) and not self.reason_codes:
            raise ContractError("Suppressed/unsupported evidence requires reasons")


@dataclass(frozen=True)
class RunManifest:
    config_id: str
    code_version: str
    input_sha256: Tuple[str, ...]
    policy_refs: Tuple[PolicyRef, ...]
    versions: Mapping

    def __post_init__(self) -> None:
        text(self.config_id, "config_id")
        text(self.code_version, "code_version")
        hashes = strings(self.input_sha256, "input_sha256")
        for value in hashes:
            digest(value)
        object.__setattr__(self, "input_sha256", hashes)
        if type(self.policy_refs) not in (list, tuple) or any(
                not isinstance(p, PolicyRef) for p in self.policy_refs):
            raise ContractError("Manifest policy references must be explicit")
        if len(set(self.policy_refs)) != len(self.policy_refs):
            raise ContractError("Duplicate policy references")
        object.__setattr__(self, "policy_refs", tuple(self.policy_refs))
        object.__setattr__(self, "versions", metadata(self.versions))

    @property
    def manifest_id(self) -> str:
        return stable_id("manifest-v1", self)
