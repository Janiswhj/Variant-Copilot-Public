"""Deterministic family/phase proposals, never scientific evidence approval."""

import heapq
from typing import Sequence

from ..errors import ContractError
from ..models import Allele, InterpretationContext, PolicyRef, SampleObservation, text
from ..qc import QCResult, QCStatus
from ..serialization import freeze, primitive, stable_id
from . import observe_allele
from .family import FamilyMember, FamilyRelationship


VERSION = "guarded-family-inference-v1"


def describe_call_scope(allele: Allele, observation: SampleObservation, *,
                        region_kind: str, expected_ploidy, policy: PolicyRef):
    """Describe supplied region/ploidy scope without extending the QC evaluator."""
    if (not isinstance(allele, Allele) or not isinstance(observation, SampleObservation)
            or observation.allele_id != allele.allele_id or not isinstance(policy, PolicyRef)):
        raise ContractError("Matching typed allele/observation and explicit scope policy required")
    if region_kind not in ("AUTOSOME", "X_PAR", "X_NONPAR", "Y_PAR", "Y_NONPAR", "MITOCHONDRIAL", "OTHER", "UNKNOWN"):
        raise ContractError("Explicit supported region category required")
    if expected_ploidy is not None and (type(expected_ploidy) is not int or not 1 <= expected_ploidy <= 8):
        raise ContractError("Expected ploidy must be unknown or an explicit integer 1..8")
    lengths = (len(allele.ref), len(allele.alt))
    representation = ("SNV" if lengths == (1, 1) else "EQUAL_LENGTH_SEQUENCE_CHANGE"
                      if lengths[0] == lengths[1] else "SEQUENCE_LENGTH_CHANGE")
    return _proposal("CALL_SCOPE", {"allele": primitive(allele), "observation": primitive(observation),
        "policy": primitive(policy), "region_kind": region_kind, "expected_ploidy": expected_ploidy,
        "observed_ploidy": len(observation.genotype),
        "ploidy_matches": None if expected_ploidy is None else len(observation.genotype) == expected_ploidy,
        "sequence_representation": representation, "qc_eligibility": "NOT_EVALUATED",
        "limitations": ["Region category/PAR membership is supplied, not verified from coordinates",
                        "No karyotype, sex, copy-number, heteroplasmy or mosaicism inference",
                        "Sequence descriptions do not add structural-variant or chromosome-specific QC"]})


def _proposal(kind: str, body: dict):
    payload = {"version": VERSION, "kind": kind, "review": "PENDING",
               "evidence_eligibility": "PENDING", **body}
    return freeze({"proposal_id": stable_id(VERSION, payload), **payload})


def assemble_pedigree(rows: Sequence[dict]):
    """Resolve supplied PED links within family; do not confirm biological kinship."""
    if type(rows) not in (list, tuple) or not 1 <= len(rows) <= 100000:
        raise ContractError("Bounded nonempty pedigree rows required")
    members, links = {}, {}
    for row in rows:
        member = FamilyMember(row["sample_id"], row["family_id"], row["affected"],
                              None, tuple(row["source_ids"]))
        key = (member.family_id, member.sample_id)
        if key in members:
            raise ContractError("Duplicate pedigree member requires reconciliation")
        parents = (row["mother_id"], row["father_id"])
        for parent in parents:
            if parent is not None:
                text(parent, "parent_id")
        if member.sample_id in parents or (parents[0] is not None and parents[0] == parents[1]):
            raise ContractError("Invalid parent identities")
        members[key], links[key] = member, parents
    children = {key: set() for key in members}
    degree = {key: 0 for key in members}
    unresolved = []
    for key, parents in links.items():
        for role, sample in zip(("mother", "father"), parents):
            if sample is None:
                continue
            parent = (key[0], sample)
            if parent not in members:
                unresolved.append({"family_id": key[0], "child_id": key[1], "role": role, "parent_id": sample})
            else:
                children[parent].add(key)
                degree[key] += 1
    ready = [key for key in members if degree[key] == 0]
    heapq.heapify(ready)
    visited = 0
    while ready:
        key = heapq.heappop(ready)
        visited += 1
        for child in sorted(children[key]):
            degree[child] -= 1
            if degree[child] == 0:
                heapq.heappush(ready, child)
    if visited != len(members):
        raise ContractError("Pedigree cycle")
    relationships = []
    for key in sorted(members):
        child = members[key]
        mother, father = [members.get((key[0], sample)) if sample else None for sample in links[key]]
        sources = sorted({s for m in (child, mother, father) if m for s in m.source_ids})
        relationships.append(primitive(FamilyRelationship(
            child, mother, father, "unknown", "unknown", None, None,
            "Supplied pedigree links only; biological parentage remains unverified", tuple(sources))))
    return _proposal("PEDIGREE", {"relationships": relationships,
        "unresolved_parents": sorted(unresolved, key=lambda r: (r["family_id"], r["child_id"], r["role"])),
        "structural_status": "UNRESOLVED" if unresolved else "LINKS_RESOLVED"})


def _check_call(allele: Allele, observation: SampleObservation, qc: QCResult) -> None:
    if not isinstance(allele, Allele) or not isinstance(observation, SampleObservation) or not isinstance(qc, QCResult):
        raise ContractError("Typed allele, observation and QC result required")
    if (observation.allele_id != allele.allele_id or qc.allele_id != allele.allele_id
            or qc.observation_id != observation.observation_id or qc.sample_id != observation.sample_id
            or qc.source_record_id != observation.source_record_id or qc.raw_genotype != observation.genotype):
        raise ContractError("Call/QC association mismatch")


def propose_phase(left: Allele, right: Allele, left_call: SampleObservation,
                  right_call: SampleObservation, left_qc: QCResult, right_qc: QCResult):
    """Compare explicit heterozygous haplotype slots in the same phase block."""
    _check_call(left, left_call, left_qc)
    _check_call(right, right_call, right_qc)
    if left.allele_id == right.allele_id or left_call.sample_id != right_call.sample_id:
        raise ContractError("Distinct alleles in one sample required")
    reasons = []
    if (left.reference != right.reference or left.contig != right.contig
            or left_call.assay_id != right_call.assay_id):
        reasons.append("DIFFERENT_REFERENCE_CONTIG_OR_ASSAY")
    if left_qc.status != QCStatus.ELIGIBLE or right_qc.status != QCStatus.ELIGIBLE:
        reasons.append("QC_NOT_ELIGIBLE")
    a, b = left_call.measurements, right_call.measurements
    if a.get("phased") is not True or b.get("phased") is not True:
        reasons.append("EXPLICIT_PHASE_MISSING")
    for field in ("phase_set", "phase_callset", "phase_method"):
        if (type(a.get(field)) is not str or not a[field].strip()
                or a[field] != a[field].strip() or a.get(field) != b.get(field)):
            reasons.append("PHASE_METADATA_MISMATCH:" + field)
    positions = []
    for call, qc in ((left_call, left_qc), (right_call, right_qc)):
        slots = [i for i, allele in enumerate(call.genotype) if allele == qc.alternate_index]
        if len(call.genotype) != 2 or None in call.genotype or len(slots) != 1:
            reasons.append("NO_UNIQUE_DIPLOID_HAPLOTYPE")
        positions.append(slots)
    phase = "UNKNOWN" if reasons else "CIS" if positions[0] == positions[1] else "TRANS"
    return _proposal("PHASE", {"sample_id": left_call.sample_id,
        "query_allele_id": left.allele_id, "partner_allele_id": right.allele_id,
        "proposed_phase": phase, "reason_codes": sorted(set(reasons)),
        "calls": [primitive(left_call), primitive(right_call)],
        "qc_results": [primitive(left_qc), primitive(right_qc)],
        "alleles": [primitive(left), primitive(right)],
        "limitations": ["Supplied phase provenance is not independently authenticated",
                        "Phase blocks are not combined; no parental-origin inference"]})


def summarize_segregation(context: InterpretationContext, members: Sequence[FamilyMember],
                          results: Sequence[QCResult]):
    """Descriptive affected/presence matrix, not meiosis counts, LOD or PP1/BS4."""
    if not isinstance(context, InterpretationContext) or context.scope_kind != "family":
        raise ContractError("Explicit family-scoped interpretation context required")
    if type(members) not in (list, tuple) or not 1 <= len(members) <= 100000:
        raise ContractError("Bounded nonempty family required")
    if type(results) not in (list, tuple) or len(results) > len(members):
        raise ContractError("At most one QC result per family member")
    by_sample = {}
    for member in members:
        if (not isinstance(member, FamilyMember) or member.family_id != context.scope_id
                or member.sample_id in by_sample):
            raise ContractError("Duplicate or mismatched family member")
        by_sample[member.sample_id] = member
    qc_by_sample = {}
    for qc in results:
        if (not isinstance(qc, QCResult) or qc.allele_id != context.allele_id
                or qc.sample_id not in by_sample or qc.sample_id in qc_by_sample):
            raise ContractError("Duplicate or mismatched segregation call")
        qc_by_sample[qc.sample_id] = qc
    rows = []
    for sample, member in sorted(by_sample.items()):
        qc = qc_by_sample.get(sample)
        rows.append({"member": primitive(member), "qc_result": primitive(qc) if qc else None,
                     "presence": primitive(observe_allele(qc)) if qc else
                     {"status": "UNKNOWN", "copies": None, "reason_codes": ["NO_CALL_RECORD"]}})
    return _proposal("SEGREGATION_OBSERVATIONS", {"context": primitive(context), "rows": rows,
        "limitations": ["Affected status is supplied, not context-specific phenotype confirmation",
                        "No independent meiosis count, penetrance model, LOD or criterion assignment"]})
