"""Module 09 boundary for seven existing prepared-judgment adapters."""
from dataclasses import replace
from typing import Optional, Tuple

from ..case_criteria.prepared import (PreparedCriterionCase, evaluate_prepared_criterion,
    persist_prepared_proposal, replay_prepared_proposal, verify_prepared_profile)
from ..case_criteria.prepared_facts import CODES
from ..case_criteria.reviewed import ProfileReview
from ..errors import ContractError
from ..models import AssessmentState, Strength, EvidenceFact, SourceRecord, InterpretationContext, Eligibility
from ..policies import PolicyRegistry
from ..serialization import canonical_json, primitive, stable_id
from . import _profile
from .case_proposals import CURRENT_QC, MAX_BINDINGS, MAX_DEPENDENCY_BYTES

VERSION = "guarded-prepared-criteria-v1"


def parse_request(code: str, raw: dict) -> Tuple[PreparedCriterionCase, Optional[ProfileReview]]:
    if (code not in CODES or type(raw) is not dict or set(raw) != {"version", "case", "profile_review"}
            or raw["version"] != VERSION or type(raw["case"]) is not dict):
        raise ContractError("Exact versioned prepared criterion request required")
    try:
        values = dict(raw["case"])
        values["state"], values["strength"] = AssessmentState(values["state"]), Strength(values["strength"])
        case = PreparedCriterionCase(**values)
        if case.criterion != code:
            raise ContractError("Binding and case criterion differ")
        review = raw["profile_review"]
        if review is not None:
            if type(review) is not dict:
                raise ContractError("Structured profile review required")
            values = dict(review)
            values["profile"] = _profile(values["profile"])
            review = ProfileReview(**values)
    except (KeyError, TypeError, ValueError) as exc:
        raise ContractError("Malformed prepared criterion request") from exc
    return case, review


def parse_bindings(raw: dict) -> None:
    if type(raw) is not dict or not raw or set(raw) - set(CODES):
        raise ContractError("Nonempty supported criterion-keyed bindings required")
    for code, request in raw.items():
        parse_request(code, request)


def _references(case: PreparedCriterionCase):
    """Enumerate only declared contract references; never arbitrary database records."""
    p, code = case.payload, case.criterion
    facts, qc, artifacts, assertions = set(case.dependency_fact_ids), [], set(), []
    if code == "BS4":
        qc.extend(m["qc_id"] for m in p["members"])
        artifacts.add(p["pedigree_sha256"])
    elif code in ("PM3", "BP2"):
        facts.add(p["phase_fact_id"])
        qc.extend((p["query_qc_id"], p["partner_qc_id"]))
        assertions.append(p["partner"])
    elif code == "PP4":
        facts.add(p["phenotype_fact_id"])
    elif code == "PS4":
        artifacts.update((p["cohort_sha256"], p["analysis_sha256"]))
    elif code == "BS2":
        qc.append(p["member"]["qc_id"])
        artifacts.add(p["ascertainment_sha256"])
    else:
        qc.append(p["alternative_qc_id"])
        artifacts.add(p["diagnosis_sha256"])
        assertions.append(p["alternative"])
    return facts, qc, artifacts, assertions


def dependency_snapshot(repository, rows: dict) -> Optional[dict]:
    requests = [(code, raw) for row in rows.values() for binding in row["contexts"].values()
                for code, raw in binding.get("prepared_criteria", {}).items()]
    if not requests:
        return None
    if len(requests) > MAX_BINDINGS:
        raise ContractError("Too many prepared criterion requests")
    sources, observations, alleles, qcs, facts, contexts, artifacts = {}, {}, {}, {}, {}, {}, set()
    for code, raw in requests:
        case, review = parse_request(code, raw)
        fact_ids, qc_ids, resources, assertions = _references(case)
        artifacts.update(resources)
        source_ids = set(case.source_ids)
        for assertion in assertions:
            source_ids.add(assertion["source_id"])
            key = assertion["allele_id"]
            alleles[key] = repository.get(key)
        for key in fact_ids:
            fact = EvidenceFact(**repository.get(key))
            if fact.event_id != key:
                raise ContractError("Prepared fact identity mismatch")
            facts[key] = fact
            context = InterpretationContext(**repository.get(fact.context_id))
            contexts[context.context_id] = context
            alleles[context.allele_id] = repository.get(context.allele_id)
            source_ids.update(fact.source_ids)
            if fact.observations.get("kind") == "case-phase-v1":
                partner = fact.observations["value"]["partner_allele_id"]
                alleles[partner] = repository.get(partner)
        for key in qc_ids:
            if key is None or key == CURRENT_QC:
                continue
            report = repository.qc_report(key)
            qcs[key] = dict(profile=report["profile"], measurements=report["measurements"])
            obs_id = report["result"]["observation_id"]
            observation = repository.get(obs_id)
            observations[obs_id] = observation
            alleles[observation["allele_id"]] = repository.get(observation["allele_id"])
            source_ids.add(observation["source_record_id"])
            artifacts.update(report["measurements"]["source_sha256"])
        for key in source_ids:
            source = SourceRecord(**repository.get(key))
            if source.record_id != key:
                raise ContractError("Prepared source identity mismatch")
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
            raise ContractError("Prepared prerequisite bytes exceed limit")
    snapshot = dict(version=VERSION, sources=sources, observations=observations, alleles=alleles,
                    qc=qcs, facts=facts, contexts=contexts, artifacts=sorted(artifacts))
    if len(canonical_json(snapshot).encode("utf-8")) > 2 * 1024 * 1024:
        raise ContractError("Prepared prerequisite snapshot exceeds limit")
    return snapshot


def restore_dependencies(original, scratch, snapshot: dict) -> None:
    from .pp1_proposals import restore_dependencies as restore_typed, VERSION as PP1_VERSION
    if snapshot["version"] != VERSION:
        raise ContractError("Unknown prepared prerequisite snapshot")
    restore_typed(original, scratch, dict(snapshot, version=PP1_VERSION))


def _bind_query_qc(repository, case, observation, qc_id):
    payload = primitive(case.payload)
    def query(holder, field, sample=None, family=None):
        if sample is not None and sample != observation["sample_id"]:
            if holder[field] == CURRENT_QC:
                raise ContractError("Relative cannot use current input QC")
            return
        if family is not None and family != observation["family_id"]:
            raise ContractError("Query family differs from input")
        key = holder[field]
        if key == CURRENT_QC:
            holder[field] = qc_id
        elif key is not None and repository.qc_report(key)["result"]["observation_id"] != observation["observation_id"]:
            raise ContractError("Query QC must belong to this exact input observation")
    if case.criterion == "BS4":
        for member in payload["members"]:
            query(member, "qc_id", member["sample_id"], member["family_id"] if member["sample_id"] == case.subject_id else None)
    elif case.criterion == "BS2":
        member = payload["member"]
        query(member, "qc_id", member["sample_id"], member["family_id"])
    elif case.criterion in ("PM3", "BP2"):
        query(payload, "query_qc_id")
        if payload["partner_qc_id"] == CURRENT_QC:
            raise ContractError("Partner cannot use current input QC")
    elif case.criterion == "BP5" and payload["alternative_qc_id"] == CURRENT_QC:
        raise ContractError("Alternative cannot use current input QC")
    return replace(case, payload=payload)


def generate(repository, context: InterpretationContext, observation_id: str, qc_id: str,
             code: str, raw: dict, *, allow_synthetic: bool = False) -> dict:
    case, profile = parse_request(code, raw)
    def blocked(reason):
        return dict(status="BLOCKED", assessment_id=None, criterion=code, reason_codes=[code + "_" + reason])
    observation = dict(repository.get(observation_id), observation_id=observation_id)
    if repository.qc_report(qc_id)["result"]["status"] != "ELIGIBLE":
        return blocked("INPUT_QC_BLOCKED")
    if context.allele_id != observation["allele_id"]:
        return blocked("INPUT_ASSOCIATION_MISMATCH")
    if code == "PS4":
        if context.scope_kind != "cohort" or context.scope_id != case.subject_id:
            return blocked("COHORT_CONTEXT_REQUIRED")
    elif context.scope_kind != "case" or case.subject_id != observation["sample_id"] or context.scope_id != case.subject_id:
        return blocked("INPUT_ASSOCIATION_MISMATCH")
    try:
        case = _bind_query_qc(repository, case, observation, qc_id)
    except ContractError:
        return blocked("QUERY_QC_MISMATCH")
    try:
        if profile is not None:
            verify_prepared_profile(repository, code, profile, allow_synthetic=allow_synthetic)
            PolicyRegistry((profile.profile,)).resolve((profile.profile.ref,), code, context)
    except ContractError:
        return blocked("PROFILE_BLOCKED")
    try:
        proposal = evaluate_prepared_criterion(repository, context, case, profile, allow_synthetic=allow_synthetic)
    except ContractError:
        return blocked("FACTS_BLOCKED")
    key = persist_prepared_proposal(repository, proposal, allow_synthetic=allow_synthetic)
    assessment = repository.get(key)
    return dict(status="PROPOSED", assessment_id=key, **{k: assessment[k] for k in
                ("criterion", "state", "proposed_strength", "review", "applied_strength", "reason_codes")})


def gate_supplied(repository, heads: list, proposals: dict) -> list:
    """No independence is inferred among family/phenotype/cohort assertions."""
    result = []
    for head in heads:
        if head.criterion in CODES + ("PP1", "PS2", "PM6"):
            head = replace(head, assessment_id=stable_id("prepared-overlap-gate-v1", [head, proposals]),
                           parent_id=head.assessment_id, eligibility=Eligibility.SUPPRESSED,
                           applied_strength=Strength.NONE,
                           reason_codes=tuple(sorted(set(head.reason_codes + ("CASE_DEPENDENCY_REVIEW",)))))
            repository.put(head)
        result.append(head)
    return result


def verify_result(repository, code: str, result: dict, context_id: str, *, allow_synthetic: bool = False) -> None:
    if code not in CODES or result.get("criterion") != code:
        raise ContractError("Prepared proposal criterion mismatch")
    if result["status"] == "BLOCKED":
        if set(result) != {"status", "assessment_id", "criterion", "reason_codes"} or result["assessment_id"] is not None or not result["reason_codes"]:
            raise ContractError("Blocked criterion requires reasons and no assessment")
        return
    if result["status"] != "PROPOSED" or set(result) != {
            "status", "assessment_id", "criterion", "state", "proposed_strength", "review", "applied_strength", "reason_codes"}:
        raise ContractError("Unknown prepared proposal status")
    assessment = repository.get(result["assessment_id"])
    if (assessment["context_id"] != context_id or assessment["review"] != "PENDING"
            or assessment["eligibility"] != "PENDING" or assessment["applied_strength"] != "NONE"):
        raise ContractError("Prepared proposal bypassed context/review gate")
    for key in ("criterion", "state", "proposed_strength", "review", "applied_strength", "reason_codes"):
        if canonical_json(result[key]) != canonical_json(assessment[key]):
            raise ContractError("Prepared ledger differs from assessment")
    if replay_prepared_proposal(repository, result["assessment_id"], allow_synthetic=allow_synthetic)["status"] != "MATCH":
        raise ContractError("Prepared proposal failed retained replay")
