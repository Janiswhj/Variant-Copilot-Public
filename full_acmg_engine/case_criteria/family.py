"""Bind supplied family facts to retained QC and context without scientific inference."""
from dataclasses import dataclass
from typing import Optional, Tuple

from ..errors import ContractError
from ..inheritance.family import FamilyRelationship, PhaseObservation, optional_bool
from ..models import EvidenceFact, InterpretationContext, text
from ..phenotype.review import PhenotypeReview
from ..serialization import canonical_json, primitive, stable_id
from .de_novo import DeNovoEvent


@dataclass(frozen=True)
class FamilyCase:
    family_event_id: str
    relationship: FamilyRelationship
    phenotype: PhenotypeReview
    proband_qc_id: Optional[str]
    mother_qc_id: Optional[str]
    father_qc_id: Optional[str]
    history_reviewed: Optional[bool]
    explanations_reviewed: Optional[bool]
    independence_reviewed: Optional[bool]
    shared_mosaic_event: Optional[bool]
    second_allele_plp: Optional[bool] = None

    def __post_init__(self):
        text(self.family_event_id, "family_event_id")
        if not isinstance(self.relationship, FamilyRelationship) or not isinstance(self.phenotype, PhenotypeReview):
            raise ContractError("Typed family and phenotype facts required")
        if self.phenotype.sample_id != self.relationship.child.sample_id:
            raise ContractError("Proband phenotype association mismatch")
        for name in ("proband_qc_id", "mother_qc_id", "father_qc_id"):
            if getattr(self, name) is not None:
                text(getattr(self, name), name)
        for name in ("history_reviewed", "explanations_reviewed", "independence_reviewed",
                     "shared_mosaic_event", "second_allele_plp"):
            optional_bool(getattr(self, name), name)


def _context(repository, context: InterpretationContext) -> None:
    if not isinstance(context, InterpretationContext) or canonical_json(repository.get(context.context_id)) != canonical_json(context):
        raise ContractError("Retained exact context required")


def _fact(repository, context, kind: str, payload, source_ids) -> EvidenceFact:
    ids = tuple(sorted(set(source_ids)))
    for key in ids:
        source = repository.get(key)
        if "artifact_sha256" not in source:
            raise ContractError("Expected a retained SourceRecord")
    value = {"kind": kind, "value": primitive(payload)}
    return EvidenceFact(stable_id(kind, [context.context_id, ids, value]), context.context_id, ids, value)


def phenotype_fact(repository, context: InterpretationContext, review: PhenotypeReview) -> EvidenceFact:
    _context(repository, context)
    if not isinstance(review, PhenotypeReview) or review.context_id != context.context_id:
        raise ContractError("Phenotype context mismatch")
    if context.scope_kind == "case" and context.scope_id != review.sample_id:
        raise ContractError("Case scope differs from phenotype subject")
    return _fact(repository, context, "case-phenotype-v1", review,
                 tuple(review.source_ids) + tuple(s for o in review.observations for s in o.source_ids))


def phase_fact(repository, context: InterpretationContext, phase: PhaseObservation) -> EvidenceFact:
    _context(repository, context)
    if not isinstance(phase, PhaseObservation) or phase.query_allele_id != context.allele_id:
        raise ContractError("Phase query allele mismatch")
    if context.scope_kind == "case" and context.scope_id != phase.sample_id:
        raise ContractError("Case scope differs from phase subject")
    query, partner = (repository.get(i) for i in (phase.query_allele_id, phase.partner_allele_id))
    if query["reference"] != partner["reference"] or query["contig"] != partner["contig"]:
        raise ContractError("Cis/trans facts require same reference and contig")
    return _fact(repository, context, "case-phase-v1", phase, phase.source_ids)


def prepare_family(repository, context: InterpretationContext, case: FamilyCase) -> Tuple[DeNovoEvent, EvidenceFact]:
    """Read-only construction; caller retains returned facts using Repository.put.

    Missing parental calls stay unknown. Adequate negative calls must be explicit
    retained QC results for this sample, family and exact query allele.
    """
    _context(repository, context)
    if not isinstance(case, FamilyCase):
        raise ContractError("FamilyCase required")
    relationship = case.relationship
    if context.scope_kind == "family" and context.scope_id != relationship.child.family_id:
        raise ContractError("Family scope mismatch")
    phenotype = phenotype_fact(repository, context, case.phenotype)
    source_ids = list(relationship.source_ids) + list(phenotype.source_ids)
    reports, values = {}, []
    for role, member, qc_id in (("proband", relationship.child, case.proband_qc_id),
                                ("mother", relationship.mother, case.mother_qc_id),
                                ("father", relationship.father, case.father_qc_id)):
        if member is not None:
            source_ids.extend(member.source_ids)
        if qc_id is None:
            values.append(None)
            continue
        if member is None:
            raise ContractError("QC result supplied for unidentified parent")
        report = repository.qc_report(qc_id)
        observation = repository.get(report["result"]["observation_id"])
        if (observation["sample_id"] != member.sample_id or observation["family_id"] != member.family_id
                or observation["allele_id"] != context.allele_id):
            raise ContractError("QC sample, family or query allele mismatch")
        source_ids.append(observation["source_record_id"])
        reports[role] = report
        presence = report["allele_presence"]["status"]
        values.append(None if presence == "UNKNOWN" else presence == ("PRESENT" if role == "proband" else "ABSENT"))
    fact = _fact(repository, context, "case-family-v1", {"case": case, "qc": reports,
                 "phenotype_fact_id": phenotype.event_id}, source_ids)
    category = case.phenotype.usable_category if relationship.child.affected is True else "unknown"
    event = DeNovoEvent(fact, case.family_event_id, relationship.relationship, category,
        *values, case.history_reviewed, case.explanations_reviewed, case.independence_reviewed,
        case.shared_mosaic_event, case.second_allele_plp)
    return event, phenotype
