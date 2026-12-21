"""Guarded prepared PP1 workflow integration; no scientific scoring or approval."""
from dataclasses import replace
from typing import Optional, Tuple

from ..case_criteria.pp1 import (PP1Case, PP1Observation, evaluate_pp1,
    persist_pp1_proposal, replay_pp1_proposal, verify_pp1_profile)
from ..case_criteria.reviewed import ProfileReview
from ..errors import ContractError
from ..inheritance.family import FamilyMember
from ..models import (AssessmentState, Strength, EvidenceFact, SourceRecord,
                      InterpretationContext, Eligibility)
from ..policies import PolicyRegistry
from ..serialization import canonical_json, stable_id
from . import _profile
from .case_proposals import CURRENT_QC, MAX_BINDINGS, MAX_DEPENDENCY_BYTES

VERSION = "guarded-pp1-v1"


def parse_request(raw: dict) -> Tuple[PP1Case, Optional[ProfileReview]]:
    if type(raw) is not dict or set(raw) != {"version", "case", "profile_review"} or raw["version"] != VERSION:
        raise ContractError("Versioned PP1 case and explicit profile review required")
    try:
        values = dict(raw["case"])
        observations = []
        for item in values["observations"]:
            if type(item) is not dict or set(item) != {"member", "qc_id"}:
                raise ContractError("Exact PP1 observation fields required")
            observations.append(PP1Observation(FamilyMember(**item["member"]), item["qc_id"]))
        values["observations"] = tuple(observations)
        values["state"] = AssessmentState(values["state"])
        values["strength"] = Strength(values["strength"])
        case = PP1Case(**values)
        review = raw["profile_review"]
        if review is not None:
            review = dict(review)
            review["profile"] = _profile(review["profile"])
            review = ProfileReview(**review)
    except (TypeError, KeyError, ValueError) as exc:
        raise ContractError("Malformed PP1 request") from exc
    return case, review


def dependency_snapshot(repository, rows: dict) -> Optional[dict]:
    requests = [b["pp1"] for row in rows.values() for b in row["contexts"].values() if "pp1" in b]
    if not requests:
        return None
    if len(requests) > MAX_BINDINGS:
        raise ContractError("Too many PP1 requests")
    sources, observations, alleles, qcs, facts, contexts, artifacts = {}, {}, {}, {}, {}, {}, set()
    for raw in requests:
        case, review = parse_request(raw)
        artifacts.add(case.pedigree_sha256)
        source_ids = set(case.source_ids)
        for key in case.phenotype_fact_ids:
            fact = EvidenceFact(**repository.get(key))
            if fact.event_id != key or fact.observations.get("kind") != "case-phenotype-v1":
                raise ContractError("Retained phenotype prerequisite required")
            facts[key] = fact
            context = InterpretationContext(**repository.get(fact.context_id))
            contexts[context.context_id] = context
            alleles[context.allele_id] = repository.get(context.allele_id)
            source_ids.update(fact.source_ids)
        for item in case.observations:
            source_ids.update(item.member.source_ids)
            if item.qc_id is None or item.qc_id == CURRENT_QC:
                continue
            report = repository.qc_report(item.qc_id)
            qcs[item.qc_id] = dict(profile=report["profile"], measurements=report["measurements"])
            key = report["result"]["observation_id"]
            observation = repository.get(key)
            observations[key] = observation
            alleles[observation["allele_id"]] = repository.get(observation["allele_id"])
            source_ids.add(observation["source_record_id"])
            artifacts.update(report["measurements"]["source_sha256"])
        for key in source_ids:
            source = SourceRecord(**repository.get(key))
            if source.record_id != key:
                raise ContractError("PP1 source identity mismatch")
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
            raise ContractError("PP1 prerequisites exceed replay limit")
    snapshot = dict(version=VERSION, sources=sources, observations=observations, alleles=alleles,
                    qc=qcs, facts=facts, contexts=contexts, artifacts=sorted(artifacts))
    if len(canonical_json(snapshot).encode("utf-8")) > 2 * 1024 * 1024:
        raise ContractError("PP1 prerequisite snapshot exceeds replay limit")
    return snapshot


def restore_dependencies(original, scratch, snapshot: dict) -> None:
    from .case_proposals import restore_dependencies as restore_family, VERSION as FAMILY_VERSION
    if snapshot["version"] != VERSION:
        raise ContractError("Unknown PP1 prerequisite snapshot")
    with scratch.atomic():
        restore_family(original, scratch, dict(snapshot, version=FAMILY_VERSION))
        for field, constructor, identity in (("contexts", InterpretationContext, "context_id"),
                                             ("facts", EvidenceFact, "event_id")):
            for key, values in snapshot[field].items():
                model = constructor(**values)
                if getattr(model, identity) != key:
                    raise ContractError("PP1 prerequisite identity mismatch")
                scratch.put(model)


def generate(repository, context: InterpretationContext, observation_id: str, qc_id: str,
             raw: dict, *, allow_synthetic: bool = False) -> dict:
    case, profile = parse_request(raw)
    def blocked(reason):
        return dict(status="BLOCKED", assessment_id=None, criterion="PP1", reason_codes=[reason])
    observation = repository.get(observation_id)
    if repository.qc_report(qc_id)["result"]["status"] != "ELIGIBLE":
        return blocked("PP1_INPUT_QC_BLOCKED")
    proband = next(o for o in case.observations if o.member.sample_id == case.proband_id)
    if (case.proband_id != observation["sample_id"] or proband.member.family_id != observation["family_id"]):
        return blocked("PP1_INPUT_ASSOCIATION_MISMATCH")
    if any(o.qc_id == CURRENT_QC and o.member.sample_id != case.proband_id for o in case.observations):
        return blocked("PP1_RELATIVE_QC_INVALID")
    if proband.qc_id not in (None, CURRENT_QC):
        if repository.qc_report(proband.qc_id)["result"]["observation_id"] != observation_id:
            return blocked("PP1_PROBAND_QC_MISMATCH")
    case = replace(case, observations=tuple(replace(o, qc_id=qc_id) if o.qc_id == CURRENT_QC else o
                                            for o in case.observations))
    try:
        if profile is not None:
            verify_pp1_profile(repository, profile, allow_synthetic=allow_synthetic)
            PolicyRegistry((profile.profile,)).resolve((profile.profile.ref,), "PP1", context)
    except ContractError:
        return blocked("PP1_PROFILE_BLOCKED")
    try:
        proposal = evaluate_pp1(repository, context, case, profile, allow_synthetic=allow_synthetic)
    except ContractError:
        return blocked("PP1_FACTS_BLOCKED")
    key = persist_pp1_proposal(repository, proposal, allow_synthetic=allow_synthetic)
    assessment = repository.get(key)
    return dict(status="PROPOSED", assessment_id=key, **{k: assessment[k] for k in
                ("criterion", "state", "proposed_strength", "review", "applied_strength", "reason_codes")})


def gate_supplied(repository, heads: list, proposal: dict) -> list:
    result = []
    for head in heads:
        if head.criterion in ("PP1", "BS4", "PP4", "PS2", "PM6"):
            head = replace(head, assessment_id=stable_id("pp1-overlap-gate-v1", [head, proposal]),
                           parent_id=head.assessment_id, eligibility=Eligibility.SUPPRESSED,
                           applied_strength=Strength.NONE,
                           reason_codes=tuple(sorted(set(head.reason_codes + ("PP1_DEPENDENCY_REVIEW",)))))
            repository.put(head)
        result.append(head)
    return result


def verify_result(repository, result: dict, context_id: str, *, allow_synthetic: bool = False) -> None:
    if result.get("criterion") != "PP1":
        raise ContractError("PP1 proposal criterion mismatch")
    if result["status"] == "BLOCKED":
        if result["assessment_id"] is not None or not result["reason_codes"]:
            raise ContractError("Blocked PP1 requires reasons and no assessment")
        return
    if result["status"] != "PROPOSED":
        raise ContractError("Unknown PP1 proposal status")
    assessment = repository.get(result["assessment_id"])
    if (assessment["context_id"] != context_id or assessment["review"] != "PENDING"
            or assessment["eligibility"] != "PENDING" or assessment["applied_strength"] != "NONE"):
        raise ContractError("PP1 bypassed context/review gate")
    for key in ("criterion", "state", "proposed_strength", "review", "applied_strength", "reason_codes"):
        if canonical_json(result[key]) != canonical_json(assessment[key]):
            raise ContractError("PP1 ledger differs from retained assessment")
    if replay_pp1_proposal(repository, result["assessment_id"], allow_synthetic=allow_synthetic)["status"] != "MATCH":
        raise ContractError("PP1 proposal failed retained replay")
