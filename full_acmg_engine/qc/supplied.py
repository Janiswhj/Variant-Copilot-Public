"""Minimal diploid/autosomal QC; preserve raw calls and fail closed."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
import math
from typing import Optional, Tuple

from ..errors import ContractError
from ..models import (Allele, ReferenceIdentity, SampleObservation, SourceRecord,
                      digest, enum_value, metadata, strings, text)
from ..serialization import stable_id


AUTOSOMES = frozenset(str(i) for i in range(1, 23)) | frozenset("chr" + str(i) for i in range(1, 23))


def _number(value, name, integer=False):
    if value is not None and (type(value) not in ((int,) if integer else (int, float))
                              or (type(value) is float and not math.isfinite(value)) or value < 0):
        raise ContractError(name + " must be a finite nonnegative " + ("integer" if integer else "number"))


@dataclass(frozen=True)
class QCProfile:
    profile_name: str
    version: str
    reference: ReferenceIdentity
    allowed_assays: Tuple[str, ...]
    allowed_contigs: Tuple[str, ...]
    expected_ploidy: int
    min_depth: Optional[int]
    min_genotype_quality: Optional[float]
    require_pass_filter: bool
    provenance: Mapping

    def __post_init__(self) -> None:
        text(self.profile_name, "profile_name")
        text(self.version, "version")
        if not isinstance(self.reference, ReferenceIdentity) or self.reference.assembly != "GRCh38":
            raise ContractError("QC profile requires explicit GRCh38 reference")
        for name in ("allowed_assays", "allowed_contigs"):
            values = strings(getattr(self, name), name)
            if not values:
                raise ContractError("Explicit " + name + " required")
            object.__setattr__(self, name, tuple(sorted(values)))
        self._validate_contigs()
        if type(self.expected_ploidy) is not int or self.expected_ploidy != 2:
            raise ContractError("This QC version supports explicit diploid profiles only")
        _number(self.min_depth, "min_depth", True)
        _number(self.min_genotype_quality, "min_genotype_quality")
        if type(self.require_pass_filter) is not bool:
            raise ContractError("require_pass_filter must be boolean")
        object.__setattr__(self, "provenance", metadata(self.provenance))
        if not self.provenance:
            raise ContractError("QC profile provenance required")

    @property
    def profile_id(self) -> str:
        return stable_id("qc-profile-v1", self)

    def _validate_contigs(self) -> None:
        if not set(self.allowed_contigs) <= AUTOSOMES:
            raise ContractError("This QC version supports autosomal contigs only")


@dataclass(frozen=True)
class RefSeqQCProfile(QCProfile):
    """Explicit primary chr12 role; no accession guessing or chromosome aliases."""
    contig_roles: Mapping

    def _validate_contigs(self) -> None:
        if (not isinstance(self.contig_roles, Mapping) or self.reference.accession != "GCF_000001405.40"
                or dict(self.contig_roles) != {"NC_000012.12": "autosome"}
                or self.allowed_contigs != ("NC_000012.12",)):
            raise ContractError("RefSeq QC v2 requires exact GRCh38 primary chr12 role")
        object.__setattr__(self, "contig_roles", metadata(self.contig_roles))

    @property
    def profile_id(self) -> str:
        return stable_id("qc-profile-v2", self)


def profile_from_mapping(values: Mapping) -> QCProfile:
    """Rehydrate the explicit contract; legacy serialized profiles stay v1."""
    return (RefSeqQCProfile if "contig_roles" in values else QCProfile)(**values)


@dataclass(frozen=True)
class QCMeasurements:
    observation_id: str
    alternate_count: int
    callable_locus: Optional[bool]
    depth: Optional[int]
    genotype_quality: Optional[float]
    filter_pass: Optional[bool]
    source_sha256: Tuple[str, ...]

    def __post_init__(self) -> None:
        text(self.observation_id, "observation_id")
        if type(self.alternate_count) is not int or self.alternate_count < 1:
            raise ContractError("Explicit positive ALT cardinality required")
        for name in ("callable_locus", "filter_pass"):
            value = getattr(self, name)
            if value is not None and type(value) is not bool:
                raise ContractError(name + " must be boolean or None")
        _number(self.depth, "depth", True)
        _number(self.genotype_quality, "genotype_quality")
        hashes = strings(self.source_sha256, "source_sha256")
        if not hashes:
            raise ContractError("Supplied QC measurements require source artifacts")
        for value in hashes:
            digest(value)
        object.__setattr__(self, "source_sha256", tuple(sorted(hashes)))

    @property
    def measurements_id(self) -> str:
        return stable_id("qc-measurements-v1", self)


class QCStatus(str, Enum):
    ELIGIBLE = "ELIGIBLE"
    UNKNOWN = "UNKNOWN"
    FAILED = "FAILED"
    UNSUPPORTED = "UNSUPPORTED"


@dataclass(frozen=True)
class QCResult:
    observation_id: str
    sample_id: str
    allele_id: str
    source_record_id: str
    profile_id: str
    measurements_id: str
    alternate_index: int
    raw_genotype: Tuple[Optional[int], ...]
    filtered_genotype: Tuple[Optional[int], ...]
    status: QCStatus
    reason_codes: Tuple[str, ...]
    evaluator_version: str = "supplied-qc-v1"

    def __post_init__(self) -> None:
        for name in ("observation_id", "sample_id", "allele_id", "source_record_id", "profile_id", "measurements_id"):
            text(getattr(self, name), name)
        if self.evaluator_version not in ("supplied-qc-v1", "supplied-qc-v2"):
            raise ContractError("Unsupported QC evaluator version")
        if type(self.alternate_index) is not int or self.alternate_index < 1:
            raise ContractError("Explicit positive ALT index required")
        enum_value(self.status, QCStatus)
        for name in ("raw_genotype", "filtered_genotype"):
            values = getattr(self, name)
            if type(values) not in (list, tuple) or not values or any(
                    v is not None and (type(v) is not int or v < 0) for v in values):
                raise ContractError("Invalid QC genotype")
            object.__setattr__(self, name, tuple(values))
        object.__setattr__(self, "reason_codes", strings(self.reason_codes, "reason_codes"))
        if self.status == QCStatus.ELIGIBLE:
            if (self.reason_codes or None in self.raw_genotype or len(self.raw_genotype) != 2
                    or self.filtered_genotype != self.raw_genotype):
                raise ContractError("Eligible result must retain a complete diploid call")
        elif (not self.reason_codes or len(self.filtered_genotype) != len(self.raw_genotype)
              or any(v is not None for v in self.filtered_genotype)):
            raise ContractError("Noneligible result must retain reasons and mask every allele")

    @property
    def result_id(self) -> str:
        return stable_id("qc-result-v2" if self.evaluator_version == "supplied-qc-v2" else "qc-result-v1", self)


def evaluate(observation: SampleObservation, allele: Allele, source: SourceRecord,
             profile: QCProfile, measurements: QCMeasurements) -> QCResult:
    """Evaluate supplied metadata, never infer reference calls from missing records."""
    for value, kind in ((observation, SampleObservation), (allele, Allele), (source, SourceRecord),
                        (profile, QCProfile), (measurements, QCMeasurements)):
        if not isinstance(value, kind):
            raise ContractError("Expected " + kind.__name__)
    if (observation.allele_id != allele.allele_id or observation.source_record_id != source.record_id
            or measurements.observation_id != observation.observation_id):
        raise ContractError("QC inputs refer to different observations/alleles/sources")
    unsupported, failed, unknown = [], [], []
    if allele.reference != profile.reference:
        failed.append("REFERENCE_MISMATCH")
    if allele.contig not in profile.allowed_contigs:
        unsupported.append("UNSUPPORTED_CONTIG")
    if observation.assay_id not in profile.allowed_assays:
        unsupported.append("UNSUPPORTED_ASSAY")
    if len(observation.genotype) != profile.expected_ploidy:
        unsupported.append("UNSUPPORTED_PLOIDY")
    if source.alternate_index > measurements.alternate_count or any(
            value is not None and value > measurements.alternate_count for value in observation.genotype):
        failed.append("INVALID_ALLELE_CARDINALITY")
    if None in observation.genotype:
        unknown.append("INCOMPLETE_GENOTYPE")
    if measurements.callable_locus is None:
        unknown.append("CALLABILITY_UNKNOWN")
    elif not measurements.callable_locus:
        failed.append("LOCUS_NOT_CALLABLE")
    for value, minimum, prefix in ((measurements.depth, profile.min_depth, "DEPTH"),
                                   (measurements.genotype_quality, profile.min_genotype_quality, "GQ")):
        if minimum is not None:
            if value is None:
                unknown.append(prefix + "_MISSING")
            elif value < minimum:
                failed.append(prefix + "_BELOW_MINIMUM")
    if profile.require_pass_filter:
        if measurements.filter_pass is None:
            unknown.append("FILTER_UNKNOWN")
        elif not measurements.filter_pass:
            failed.append("FILTER_FAILED")
    status = (QCStatus.UNSUPPORTED if unsupported else QCStatus.FAILED if failed else
              QCStatus.UNKNOWN if unknown else QCStatus.ELIGIBLE)
    return QCResult(observation.observation_id, observation.sample_id, allele.allele_id, source.record_id,
                    profile.profile_id, measurements.measurements_id, source.alternate_index,
                    observation.genotype, observation.genotype if status == QCStatus.ELIGIBLE else
                    tuple(None for _ in observation.genotype), status, tuple(unsupported + failed + unknown),
                    "supplied-qc-v2" if isinstance(profile, RefSeqQCProfile) else "supplied-qc-v1")
