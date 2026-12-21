"""Guarded family proposals and bounded prerequisite snapshots for workflow replay."""
from dataclasses import replace
from typing import Optional, Tuple

from ..case_criteria.family import FamilyCase
from ..case_criteria.reviewed import (ProfileReview, _case, evaluate_family_de_novo,
                                    persist_family_proposal, replay_family_proposal)
from ..errors import ContractError
from ..models import (Allele, ReferenceIdentity, SampleObservation, SourceRecord,
                      InterpretationContext, Eligibility, Strength)
from ..qc import QCProfile, QCMeasurements, profile_from_mapping
from ..serialization import canonical_json, stable_id
from . import _profile

VERSION = "guarded-de-novo-v1"
SCOPED_VERSION = "guarded-de-novo-scoped-v2"
CURRENT_QC = "CURRENT_INPUT_QC"
MAX_BINDINGS = 100
MAX_DEPENDENCY_BYTES = 32 * 1024 * 1024


def parse_request(raw: dict) -> Tuple[FamilyCase, Optional[ProfileReview]]:
    if type(raw) is not dict:
        raise ContractError("Structured de novo request required")
    scoped = raw.get("version") == SCOPED_VERSION
    fields = {"version", "case", "profile_review"}
    if scoped:
        from ..case_criteria.scn1a_scope import GUARD
        fields |= {"scope_guard", "additional_cases"}
        if (raw.get("scope_guard") != GUARD or type(raw.get("additional_cases")) is not list
                or len(raw["additional_cases"]) >= MAX_BINDINGS):
            raise ContractError("Explicit supported guard and bounded additional cases required")
        for case in raw["additional_cases"]:
            _case(case)
    if set(raw) != fields or raw["version"] not in (VERSION, SCOPED_VERSION):
        raise ContractError("Versioned de novo case and explicit profile review required")
    case = _case(raw["case"])
    review = raw["profile_review"]
    if review is not None:
        values = dict(review)
        values["profile"] = _profile(values["profile"])
        review = ProfileReview(**values)
    return case, review


def dependency_snapshot(repository, rows: dict) -> Optional[dict]:
    """Capture only typed source/allele/observation/QC prerequisites, never outputs."""
    requests = [b["de_novo"] for row in rows.values() for b in row["contexts"].values() if "de_novo" in b]
    if not requests:
        return None
    if len(requests) > MAX_BINDINGS:
        raise ContractError("Too many family proposal requests")
    sources, observations, alleles, qcs, artifacts = {}, {}, {}, {}, set()
    for raw in requests:
        parse_request(raw)
    requests = [dict(version=VERSION, case=case, profile_review=raw["profile_review"])
                for raw in requests for case in [raw["case"]] + raw.get("additional_cases", [])]
    if len(requests) > MAX_BINDINGS:
        raise ContractError("Too many retained family events")
    for raw in requests:
        case, review = parse_request(raw)
        source_ids = set(case.relationship.source_ids) | set(case.phenotype.source_ids)
        for member in (case.relationship.child, case.relationship.mother, case.relationship.father):
            if member is not None:
                source_ids.update(member.source_ids)
        for observation in case.phenotype.observations:
            source_ids.update(observation.source_ids)
        for key in (case.proband_qc_id, case.mother_qc_id, case.father_qc_id):
            if key is None or key == CURRENT_QC:
                continue
            report = repository.qc_report(key)
            qcs[key] = dict(profile=report["profile"], measurements=report["measurements"])
            obs_id = report["result"]["observation_id"]
            observation = repository.get(obs_id)
            observations[obs_id] = observation
            allele_id = observation["allele_id"]
            alleles[allele_id] = repository.get(allele_id)
            source_ids.add(observation["source_record_id"])
            artifacts.update(report["measurements"]["source_sha256"])
        for key in source_ids:
            source = SourceRecord(**repository.get(key))
            if source.record_id != key:
                raise ContractError("Family source identity mismatch")
            sources[key] = source
            artifacts.add(source.artifact_sha256)
            if source.original.get("mapping_sha256") is not None:
                artifacts.add(source.original["mapping_sha256"])
        if review:
            artifacts.update((review.source_sha256, review.extraction_sha256, review.fixtures_sha256))
    total = 0
    for sha in sorted(artifacts):
        total += len(repository.artifact(sha))
        if total > MAX_DEPENDENCY_BYTES:
            raise ContractError("Family prerequisite artifacts exceed replay limit")
    snapshot = dict(version=VERSION, sources=sources, observations=observations, alleles=alleles,
                    qc=qcs, artifacts=sorted(artifacts))
    if len(canonical_json(snapshot).encode("utf-8")) > 2 * 1024 * 1024:
        raise ContractError("Family prerequisite snapshot exceeds replay limit")
    return snapshot


def restore_dependencies(original, scratch, snapshot: dict) -> None:
    """Restore known model types and recompute QC; no SQL or executable payloads."""
    if snapshot["version"] != VERSION:
        raise ContractError("Unknown family prerequisite snapshot")
    with scratch.atomic():
        for sha in snapshot["artifacts"]:
            if scratch.add_artifact(original.artifact(sha)) != sha:
                raise ContractError("Family artifact mismatch")
        for key, data in snapshot["alleles"].items():
            values = dict(data)
            values["reference"] = ReferenceIdentity(**values["reference"])
            model = Allele(**values)
            if model.allele_id != key:
                raise ContractError("Family allele mismatch")
            scratch.put(model)
        for kind, constructor, identity in (("sources", SourceRecord, "record_id"),
                                             ("observations", SampleObservation, "observation_id")):
            for key, data in snapshot[kind].items():
                model = constructor(**data)
                if getattr(model, identity) != key:
                    raise ContractError("Family record mismatch")
                scratch.put(model)
        for key, data in snapshot["qc"].items():
            values = dict(data["profile"])
            values["reference"] = ReferenceIdentity(**values["reference"])
            measurements = QCMeasurements(**data["measurements"])
            if scratch.assess_qc(measurements.observation_id, profile_from_mapping(values), measurements) != key:
                raise ContractError("Family QC did not reproduce")


def generate(repository, context: InterpretationContext, observation_id: str, qc_id: str,
             raw: dict, *, allow_synthetic: bool = False) -> dict:
    """Generate only pending proposals. Neither profile nor case approval is inferred."""
    case, profile_review = parse_request(raw)
    observation = repository.get(observation_id)
    if repository.qc_report(qc_id)["result"]["status"] != "ELIGIBLE":
        return dict(status="BLOCKED", assessment_id=None, reason_codes=["DE_NOVO_INPUT_QC_BLOCKED"])
    if (case.relationship.child.sample_id != observation["sample_id"]
            or case.relationship.child.family_id != observation["family_id"]
            or case.phenotype.context_id != context.context_id):
        return dict(status="BLOCKED", assessment_id=None, reason_codes=["DE_NOVO_INPUT_ASSOCIATION_MISMATCH"])
    if case.mother_qc_id == CURRENT_QC or case.father_qc_id == CURRENT_QC:
        return dict(status="BLOCKED", assessment_id=None, reason_codes=["DE_NOVO_PARENT_QC_INVALID"])
    if case.proband_qc_id == CURRENT_QC:
        case = replace(case, proband_qc_id=qc_id)
    elif case.proband_qc_id is not None:
        if repository.qc_report(case.proband_qc_id)["result"]["observation_id"] != observation_id:
            return dict(status="BLOCKED", assessment_id=None, reason_codes=["DE_NOVO_PROBAND_QC_MISMATCH"])
    try:
        if profile_review is not None:
            from ..case_criteria.reviewed import verify_profile
            from ..policies import PolicyRegistry
            verify_profile(repository, profile_review, allow_synthetic=allow_synthetic)
            PolicyRegistry((profile_review.profile,)).resolve((profile_review.profile.ref,), "PS2", context)
    except ContractError:
        return dict(status="BLOCKED", assessment_id=None, reason_codes=["DE_NOVO_PROFILE_BLOCKED"])
    try:
        additional = tuple(_case(c) for c in raw.get("additional_cases", []))
        if additional and context.scope_kind != "cohort":
            raise ContractError("Multiple probands require an explicit cohort context")
        if any(CURRENT_QC in (c.proband_qc_id, c.mother_qc_id, c.father_qc_id) for c in additional):
            raise ContractError("Additional events require their own retained QC")
        proposal = evaluate_family_de_novo(repository, context, (case,) + additional, profile_review,
                                           allow_synthetic=allow_synthetic,
                                           scope_guard=raw.get("scope_guard"))
    except ContractError:
        return dict(status="BLOCKED", assessment_id=None, reason_codes=["DE_NOVO_FACTS_BLOCKED"])
    key = persist_family_proposal(repository, proposal, allow_synthetic=allow_synthetic)
    assessment = repository.get(key)
    return dict(status="PROPOSED", assessment_id=key, criterion=assessment["criterion"],
                state=assessment["state"], proposed_strength=assessment["proposed_strength"],
                review=assessment["review"], applied_strength=assessment["applied_strength"],
                reason_codes=list(assessment["reason_codes"]))


def gate_supplied(repository, heads: list, proposal: dict) -> list:
    """Keep potentially overlapping supplied de novo/phenotype claims at zero weight."""
    result = []
    for head in heads:
        if head.criterion in ("PS2", "PM6", "PP4"):
            head = replace(head, assessment_id=stable_id("family-overlap-gate-v1", [head, proposal]),
                           parent_id=head.assessment_id, eligibility=Eligibility.SUPPRESSED,
                           applied_strength=Strength.NONE,
                           reason_codes=tuple(sorted(set(head.reason_codes + ("DE_NOVO_DEPENDENCY_REVIEW",)))))
            repository.put(head)
        result.append(head)
    return result


def verify_result(repository, result: dict, context_id: str, *, allow_synthetic: bool = False) -> None:
    if result["status"] == "BLOCKED":
        if result["assessment_id"] is not None or not result["reason_codes"]:
            raise ContractError("Blocked proposal requires reasons and no assessment")
        return
    if result["status"] != "PROPOSED":
        raise ContractError("Unknown family proposal status")
    assessment = repository.get(result["assessment_id"])
    if (assessment["context_id"] != context_id or assessment["review"] != "PENDING"
            or assessment["eligibility"] != "PENDING" or assessment["applied_strength"] != "NONE"):
        raise ContractError("Generated proposal bypassed review or context gate")
    for key in ("criterion", "state", "proposed_strength", "review", "applied_strength", "reason_codes"):
        if canonical_json(result[key]) != canonical_json(assessment[key]):
            raise ContractError("Proposal ledger differs from retained assessment")
    if replay_family_proposal(repository, result["assessment_id"], allow_synthetic=allow_synthetic)["status"] != "MATCH":
        raise ContractError("Family proposal failed numerical replay")
