"""Explicit, append-only case decisions using the existing review gate and combiner."""
from dataclasses import replace
from datetime import date
from itertools import combinations
import json

from ..combining import combine
from ..config import FoundationConfig
from ..errors import ContractError
from ..evidence import harmonize, persist, review
from ..models import (AssessmentState, Eligibility, EvidenceFact, InterpretationContext,
                      RunManifest, Strength, text)
from ..policies import PolicyRegistry, legacy_combiner_capabilities
from ..serialization import canonical_json, freeze, stable_id
from . import _assessment, _profile, code_digest
from .contexts import context_ledger, replay_contexts
from .replay import _latest, _result

VERSION = "case-review-workflow-v1"
RECONCILIATION_VERSION = "case-review-workflow-v2"
DEPENDENCY_GATES = frozenset(("CASE_DEPENDENCY_REVIEW", "PP1_DEPENDENCY_REVIEW",
                              "DE_NOVO_DEPENDENCY_REVIEW", "EVIDENCE_DEPENDENCY_UNRESOLVED"))


def _history(repository, workflow_id, child_id):
    records = []
    for (key,) in repository.conn.execute("SELECT id FROM prov_records WHERE kind='manifest' ORDER BY rowid"):
        manifest = repository.get(key)
        v = manifest["versions"]
        if (v.get("case_review_id") and v.get("status") == "COMPLETED"
                and v.get("workflow_id") == workflow_id and v.get("child_id") == child_id):
            records.append(manifest)
    return records


def inventory(repository, workflow_id: str, child_id: str):
    """Read the exact review boundary, including blocked requests without proposals."""
    manifest = _latest(repository, "context_workflow_id", workflow_id)
    if manifest["code_version"] != code_digest() or manifest["versions"]["status"] != "COMPLETED":
        raise ContractError("Completed workflow with matching code required")
    ledger = context_ledger(repository, workflow_id)
    matches = [c for p in ledger["parents"] for c in p["children"] if c["child_id"] == child_id]
    if len(matches) != 1 or not matches[0]["execution"] or matches[0]["execution"]["status"] != "COMPLETED":
        raise ContractError("A completed child execution is required")
    child = matches[0]
    if child.get("pah_requested"):
        raise ContractError("Restricted PAH candidates require scientific acceptance; ordinary case review cannot activate them")
    if child.get("scn1a_requested"):
        raise ContractError("Restricted SCN1A candidates require scientific acceptance; ordinary case review cannot activate them")
    audit = json.loads(repository.artifact(child["execution"]["review_sha256"]))
    proposals = [child[k] for k in ("case_proposal", "pp1_proposal") if child.get(k)]
    proposals += list(child.get("prepared_proposals", {}).values())
    if not proposals:
        raise ContractError("No case proposals requested in this child")
    items = [dict(origin="supplied", **a) for a in audit["inputs"]]
    items += [dict(origin="case", **repository.get(p["assessment_id"]))
              for p in proposals if p["status"] == "PROPOSED"]
    if len({a["assessment_id"] for a in items}) != len(items) or len(items) > 1000:
        raise ContractError("Ambiguous or oversized review inventory")
    history = _history(repository, workflow_id, child_id)
    parent_id = (history[-1]["versions"]["interpretation_id"] if history
                 else child["execution"]["interpretation_id"])
    controls = json.loads(repository.artifact(manifest["input_sha256"][3]))
    return freeze(dict(version=VERSION, workflow_id=workflow_id, child_id=child_id,
        context_id=child["context_id"], parent_interpretation_id=parent_id,
        original_interpretation_id=child["execution"]["interpretation_id"],
        synthetic_test=controls.get("allow_synthetic_case_profiles", False),
        assessments=sorted(items, key=lambda a: a["assessment_id"]),
        blocked=[dict(p) for p in proposals if p["status"] != "PROPOSED"],
        child_reasons=child["reason_codes"]))


def _validate(request: dict) -> None:
    fields = {"version", "workflow_id", "child_id", "parent_interpretation_id", "reviewer_id",
              "reviewed_on", "rationale", "decisions"}
    if type(request) is not dict or request.get("version") not in (VERSION, RECONCILIATION_VERSION):
        raise ContractError("Exact versioned case review request required")
    dependency_field = "reconciliation" if request["version"] == RECONCILIATION_VERSION else "independence"
    fields.add(dependency_field)
    if set(request) != fields:
        raise ContractError("Exact versioned case review request required")
    if len(canonical_json(request).encode("utf-8")) > 1024 * 1024:
        raise ContractError("Review request exceeds limit")
    for field in fields - {"decisions", dependency_field}:
        text(request[field], field)
    if date.fromisoformat(request["reviewed_on"]).isoformat() != request["reviewed_on"]:
        raise ContractError("ISO review date required")
    if type(request["decisions"]) is not dict or len(request["decisions"]) > 1000:
        raise ContractError("Bounded assessment-keyed decisions required")
    for key, decision in request["decisions"].items():
        text(key, "assessment_id")
        if (type(decision) is not dict or set(decision) != {"decision", "rationale"}
                or decision["decision"] not in ("APPROVE", "REJECT", "DEFER")):
            raise ContractError("Explicit APPROVE, REJECT or DEFER required")
        text(decision["rationale"], "decision rationale")
    if dependency_field == "reconciliation":
        if type(request[dependency_field]) is not dict:
            raise ContractError("Explicit reconciliation document required")
        return
    if type(request["independence"]) is not list or len(request["independence"]) > 378:
        raise ContractError("Bounded pairwise independence attestations required")
    seen = set()
    for pair in request["independence"]:
        if type(pair) is not dict or set(pair) != {"left", "right", "rationale"}:
            raise ContractError("Explicit independence pair and rationale required")
        for value in pair.values():
            text(value, "independence")
        key = tuple(sorted((pair["left"], pair["right"])))
        if key[0] == key[1] or key in seen or not set(key) <= set(request["decisions"]):
            raise ContractError("Duplicate or unbound independence pair")
        seen.add(key)


def _reopen_dependency_gate(repository, original, revised, graph):
    """Only undo reproduced workflow dependency gates, never QC or rejection."""
    if original.eligibility != Eligibility.SUPPRESSED:
        return revised
    current = original
    for _ in range(64):
        if current.eligibility != Eligibility.SUPPRESSED:
            if current.eligibility == Eligibility.UNSUPPORTED:
                return revised
            return replace(revised, assessment_id=stable_id("reconciled-review-v1", [revised, graph]),
                parent_id=revised.assessment_id, eligibility=Eligibility.PENDING,
                reason_codes=tuple(sorted((set(revised.reason_codes) - DEPENDENCY_GATES) | {"DEPENDENCY_REASSESSMENT"})))
        if current.parent_id is None:
            return revised
        previous = _assessment(repository.get(current.parent_id))
        added = set(current.reason_codes) - set(previous.reason_codes)
        if not added or not added <= DEPENDENCY_GATES:
            return revised
        mutable = {"assessment_id", "parent_id", "reason_codes", "eligibility", "applied_strength"}
        if any(getattr(current, field) != getattr(previous, field)
               for field in current.__dataclass_fields__ if field not in mutable):
            return revised
        if not set(previous.reason_codes) <= set(current.reason_codes):
            return revised
        current = previous
    raise ContractError("Dependency revision chain exceeds review limit")


def _compute(repository, request, allow_synthetic):
    reconciled = request["version"] == RECONCILIATION_VERSION
    boundary = inventory(repository, request["workflow_id"], request["child_id"])
    if boundary["synthetic_test"] and not allow_synthetic:
        raise ContractError("Synthetic workflows require explicit test permission")
    if set(request["decisions"]) != {a["assessment_id"] for a in boundary["assessments"]}:
        raise ContractError("Every supplied assessment and proposal requires exactly one decision")
    parent = repository.get(request["parent_interpretation_id"])
    valid_parents = {boundary["original_interpretation_id"]} | {
        m["versions"]["interpretation_id"] for m in _history(repository, request["workflow_id"], request["child_id"])}
    if request["parent_interpretation_id"] not in valid_parents or parent["context_id"] != boundary["context_id"]:
        raise ContractError("Review parent is outside this child history")
    context = InterpretationContext(**repository.get(boundary["context_id"]))
    manifest = _latest(repository, "context_workflow_id", request["workflow_id"])
    config = FoundationConfig.from_mapping(repository.get(manifest["config_id"]))
    removable = {"INCOMPLETE_EXECUTION", "EVIDENCE_REVIEW_PENDING", "DE_NOVO_REVIEW_REQUIRED", "PP1_REVIEW_REQUIRED"}
    proposals = [a for a in boundary["assessments"] if a["origin"] == "case"]
    for a in proposals:
        removable.add(a["criterion"] + "_REVIEW_REQUIRED")
        removable.update(a["reason_codes"])
    blockers = set(boundary["child_reasons"]) - removable
    # Case approval/rejection cannot authorize a broader aggregation policy.
    for a in proposals:
        blockers.update(set(a["reason_codes"]) & {
            "MIXED_CERTAINTY_INTERCEPT", "SCN1A_PARENTAGE_UNRESOLVED", "SCN1A_SCOPE_REVIEW_REQUIRED"})
    if reconciled:
        blockers.discard("EVIDENCE_DEPENDENCY_UNRESOLVED")
    if boundary["blocked"]:
        blockers.add("CASE_GENERATION_BLOCKED")
    revisions, included, rows = [], [], []
    for item in boundary["assessments"]:
        original = _assessment({k: v for k, v in item.items() if k != "origin"})
        decision = request["decisions"][original.assessment_id]
        action = decision["decision"]
        revised = original if action == "DEFER" else review(original, reviewer_id=request["reviewer_id"],
            rationale=decision["rationale"], approve=action == "APPROVE")
        if reconciled and action == "APPROVE":
            reopened = _reopen_dependency_gate(repository, original, revised, request["reconciliation"])
            if reopened != revised:
                revisions.append(revised)
                revised = reopened
        revisions.append(revised)
        row = dict(assessment_id=original.assessment_id, revision_id=revised.assessment_id,
                   origin=item["origin"], criterion=original.criterion, state=original.state.value,
                   decision=action, included=False)
        rows.append(row)
        if action == "REJECT":
            continue
        if action == "DEFER":
            blockers.add("REVIEW_DEFERRED")
            continue
        if revised.state == AssessmentState.NOT_EVALUATED:
            blockers.add("EVIDENCE_NOT_EVALUATED")
        if revised.eligibility in (Eligibility.SUPPRESSED, Eligibility.UNSUPPORTED):
            blockers.add("EXISTING_EVIDENCE_BLOCKER")
            continue
        record = repository.conn.execute("SELECT record_id FROM prov_policy_refs WHERE policy_id=? AND version=?",
                                         (revised.policy.policy_id, revised.policy.version)).fetchone()
        if record is None:
            blockers.add("PROFILE_UNAVAILABLE")
            continue
        included.append(revised)
        row["included"] = True
    met_ids = {r["assessment_id"] for r in rows if r["included"] and r["state"] == "MET"}
    reconciliation = None
    if reconciled:
        from ..evidence.reconciliation import reconcile
        originals = tuple(_assessment({k: v for k, v in a.items() if k != "origin"}) for a in boundary["assessments"])
        reconciliation = reconcile(repository, context, originals, tuple(sorted(met_ids)), request["reconciliation"])
        pairs = {tuple(sorted((p["left"], p["right"]))) for p in reconciliation["pairs"] if p["relation"] == "INDEPENDENT"}
    else:
        pairs = {tuple(sorted((p["left"], p["right"]))) for p in request["independence"]}
    required = set(combinations(sorted(met_ids), 2))
    if pairs - required:
        raise ContractError("Independence attestation must reference two included MET assessments")
    if required - pairs or (reconciliation and reconciliation["blocked"]):
        reason = "EVIDENCE_RECONCILIATION_UNRESOLVED" if reconciled else "EVIDENCE_INDEPENDENCE_UNREVIEWED"
        blockers.add(reason)
        affected = ({key for pair in required - pairs for key in pair}
                    | (set(reconciliation["blocked"]) if reconciliation else set()))
        affected_revisions = {r["revision_id"] for r in rows if r["assessment_id"] in affected}
        gated = []
        for assessment in included:
            if assessment.assessment_id in affected_revisions:
                assessment = replace(assessment,
                    assessment_id=stable_id("case-independence-gate-v1", [assessment,
                        reconciliation if reconciled else request["independence"]]),
                    parent_id=assessment.assessment_id, eligibility=Eligibility.SUPPRESSED,
                    applied_strength=Strength.NONE,
                    reason_codes=tuple(sorted(set(assessment.reason_codes + (reason,)))))
                revisions.append(assessment)
            gated.append(assessment)
        included = gated
    refs = sorted({a.policy for a in included}, key=lambda r: (r.policy_id, r.version))
    profiles = tuple(_profile(repository.get(repository.conn.execute(
        "SELECT record_id FROM prov_policy_refs WHERE policy_id=? AND version=?",
        (r.policy_id, r.version)).fetchone()[0])) for r in refs)
    facts = tuple(EvidenceFact(**repository.get(key)) for key in sorted({f for a in included for f in a.fact_ids}))
    bundle = harmonize(context, tuple(included), facts, PolicyRegistry(profiles), tuple(refs), legacy_combiner_capabilities())
    if bundle.issues or any(a.state == AssessmentState.MET and a.eligibility != Eligibility.ELIGIBLE for a in bundle.assessments):
        blockers.add("EVIDENCE_GATE_UNRESOLVED")
    result = combine(bundle, complete=not blockers, policy=config.combiner)
    for row in rows:
        head = next((a for a in included if a.assessment_id == row["revision_id"] or a.parent_id == row["revision_id"]), None)
        output = next((a for a in bundle.assessments if head and a.parent_id == head.assessment_id), None)
        row.update(gated_assessment_id=output.assessment_id if output else None,
                   eligibility=output.eligibility.value if output else "NOT_INCLUDED",
                   applied_strength=output.applied_strength.value if output else "NONE")
    config = replace(config, selected_policies=tuple(refs) or config.selected_policies)
    return boundary, config, revisions, bundle, result, rows, sorted(blockers), reconciliation


def _materialize(repository, request, allow_synthetic):
    boundary, config, revisions, bundle, result, rows, blockers, reconciliation = _compute(repository, request, allow_synthetic)
    review_id = stable_id(request["version"], [request, code_digest(), allow_synthetic])
    import hashlib
    bodies = [canonical_json(v).encode("utf-8") for v in (request, bundle, result)]
    hashes = tuple(hashlib.sha256(b).hexdigest() for b in bodies)
    manifest = RunManifest(config.config_id, code_digest(), hashes, config.selected_policies,
        dict(case_review_id=review_id, stage="interpretation", workflow_id=request["workflow_id"], child_id=request["child_id"]))
    interpretation = result.interpretation(manifest.manifest_id, request["parent_interpretation_id"])
    report = dict(version=request["version"], status="COMPLETED", review_id=review_id,
        workflow_id=request["workflow_id"], child_id=request["child_id"], context_id=boundary["context_id"],
        interpretation_id=interpretation.interpretation_id, parent_interpretation_id=request["parent_interpretation_id"],
        synthetic_test=boundary["synthetic_test"], research_only=True, scientific_activation=False,
        disposition=result.disposition, tier=result.tier, blocker_codes=blockers,
        assessment_count=len(rows), assessments=rows, blocked_requests=boundary["blocked"],
        accepted_count=len(bundle.accepted.assessment_ids), reason_codes=result.reason_codes)
    if reconciliation is not None:
        report["reconciliation"] = reconciliation
    return review_id, config, revisions, bundle, result, bodies, manifest, interpretation, report


def review_cases(repository, request: dict, *, allow_synthetic: bool = False):
    """One child, one atomic revision; rejection never deletes the source assertion."""
    _validate(request)
    if type(allow_synthetic) is not bool or repository.conn.in_transaction:
        raise ContractError("Explicit test flag and owned transaction required")
    if replay_contexts(repository, request["workflow_id"])["status"] != "MATCH":
        raise ContractError("Original context workflow does not reproduce")
    review_id = stable_id(request["version"], [request, code_digest(), allow_synthetic])
    previous = [m for m in _history(repository, request["workflow_id"], request["child_id"])
                if m["versions"]["case_review_id"] == review_id]
    if previous:
        return case_review_report(repository, review_id)
    with repository.atomic():
        boundary = inventory(repository, request["workflow_id"], request["child_id"])
        if request["parent_interpretation_id"] != boundary["parent_interpretation_id"]:
            raise ContractError("Stale review parent; refresh the review inventory")
        _, config, revisions, bundle, _, bodies, manifest, interpretation, report = _materialize(repository, request, allow_synthetic)
        repository.put(config)
        for revision in revisions:
            repository.put(revision)
        for body in bodies:
            repository.add_artifact(body)
        persist(repository, bundle)
        repository.put(manifest)
        repository.put(interpretation)
        sha = repository.add_artifact(canonical_json(report).encode("utf-8"))
        repository.put(RunManifest(config.config_id, manifest.code_version, manifest.input_sha256 + (sha,),
            config.selected_policies, dict(case_review_id=review_id, status="COMPLETED",
                workflow_id=request["workflow_id"], child_id=request["child_id"],
                interpretation_id=interpretation.interpretation_id, report_sha256=sha,
                allow_synthetic=allow_synthetic)))
    return freeze(report)


def replay_case_review(repository, review_id: str):
    """Recompute decisions, eligibility and classification without modifying storage."""
    repository.check_integrity()
    retained = _latest(repository, "case_review_id", review_id)
    if retained["code_version"] != code_digest():
        return _result(review_id, "CODE_VERSION_MISMATCH")
    v = retained["versions"]
    request = json.loads(repository.artifact(retained["input_sha256"][0]))
    _validate(request)
    if replay_contexts(repository, request["workflow_id"])["status"] != "MATCH":
        return _result(review_id, "MISMATCH", ("original_workflow",))
    key, config, revisions, bundle, _, bodies, manifest, interpretation, report = _materialize(repository, request, v["allow_synthetic"])
    differences = []
    if key != review_id or canonical_json(report).encode("utf-8") != repository.artifact(v["report_sha256"]):
        differences.append("review_report")
    if (retained["input_sha256"] != manifest.input_sha256 + (v["report_sha256"],)
            or retained["config_id"] != config.config_id or v["interpretation_id"] != interpretation.interpretation_id
            or v["workflow_id"] != request["workflow_id"] or v["child_id"] != request["child_id"]):
        differences.append("manifest_links")
    for body, sha in zip(bodies, manifest.input_sha256):
        if body != repository.artifact(sha):
            differences.append("recomputed_artifacts")
    objects = [(a, a.assessment_id) for a in revisions + list(bundle.assessments)]
    objects += [(config, config.config_id), (bundle.accepted, bundle.accepted.accepted_set_id),
                (manifest, manifest.manifest_id), (interpretation, interpretation.interpretation_id)]
    if any(canonical_json(obj) != canonical_json(repository.get(key)) for obj, key in objects):
        differences.append("recomputed_records")
    return _result(review_id, "MISMATCH" if differences else "MATCH", differences)


def case_review_report(repository, review_id: str, *, include_private: bool = False):
    if replay_case_review(repository, review_id)["status"] != "MATCH":
        raise ContractError("Case review failed retained replay")
    manifest = _latest(repository, "case_review_id", review_id)
    result = json.loads(repository.artifact(manifest["versions"]["report_sha256"]))
    if include_private:
        result["request"] = json.loads(repository.artifact(manifest["input_sha256"][0]))
    return freeze(result)
