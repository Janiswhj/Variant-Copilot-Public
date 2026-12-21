"""Auditable research ranking evaluation; no clinical approval or publication."""

import hashlib
import json
from datetime import date
from pathlib import Path

from ..errors import ContractError
from ..execution import code_digest
from ..execution.replay import replay_execution
from ..models import strings, text
from ..ranking.semantic import document
from ..ranking.workflow import replay_ranking
from ..serialization import canonical_json, freeze
from ..storage.records import Interpretation

TIERS = ("Pathogenic", "Likely Pathogenic", "Uncertain Significance (VUS)", "Likely Benign", "Benign")


def _source_manifest_matches(result):
    root = Path(__file__).resolve().parents[2]
    hashes = result.get("source_sha256")
    if type(hashes) is not dict or not {"baseline.json", "scripts/verify_baseline.py"} <= set(hashes):
        return False
    encoded = json.dumps(hashes, sort_keys=True).encode("utf-8")
    if hashlib.sha256(encoded).hexdigest() != result.get("source_manifest_sha256"):
        return False
    for name, expected in hashes.items():
        path = (root / name).resolve()
        try:
            path.relative_to(root)
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                return False
        except (ValueError, OSError):
            return False
    return True


def validate_release(repository, request: dict):
    repository.check_integrity()
    required = {"dataset", "policy", "rankings", "classification_cases", "platform_artifacts", "approval"}
    if type(request) is not dict or set(request) != required:
        raise ContractError("Explicit release-validation fields required")
    dataset, policy = request["dataset"], request["policy"]
    if set(dataset) != {"id", "version", "purpose", "source_ids", "development_family_ids", "overlap_review"}:
        raise ContractError("Explicit dataset provenance and overlap review required")
    for key in ("id", "version"):
        text(dataset[key], key)
    if dataset["purpose"] not in ("synthetic", "research") or not strings(dataset["source_ids"], "sources"):
        raise ContractError("Explicit dataset purpose/sources required")
    development = set(strings(dataset["development_family_ids"], "development families"))
    if set(policy) != {"min_cases", "top_k", "min_top_k_basis_points", "min_retention_basis_points",
                       "min_classification_labels", "min_agreement_basis_points", "required_strata"}:
        raise ContractError("Explicit evaluation thresholds required")
    for key in ("min_cases", "top_k", "min_classification_labels"):
        if type(policy[key]) is not int or policy[key] < 1:
            raise ContractError("Positive evaluation count required")
    for key in ("min_top_k_basis_points", "min_retention_basis_points", "min_agreement_basis_points"):
        if type(policy[key]) is not int or not 0 <= policy[key] <= 10000:
            raise ContractError("Integer basis-point threshold required")
    strata = strings(policy["required_strata"], "required strata")
    if type(request["rankings"]) is not list or not 1 <= len(request["rankings"]) <= 10000:
        raise ContractError("Nonempty bounded evaluation cohort required")
    blocks, cases, seen, families, scopes = [], [], set(), set(), set()
    ranking_profiles = set()
    resource_sets = set()
    ranked_interpretations = set()
    interpretation_strata = {}
    for entry in request["rankings"]:
        if set(entry) != {"artifact_sha256", "case_id", "family_id", "stratum", "positive_candidate_ids"}:
            raise ContractError("Explicit labeled case fields required")
        for key in ("case_id", "family_id", "stratum"):
            text(entry[key], key)
        if entry["case_id"] in seen or entry["family_id"] in families:
            raise ContractError("Repeated case/family cannot inflate independent evaluation count")
        seen.add(entry["case_id"])
        families.add(entry["family_id"])
        if entry["family_id"] in development:
            blocks.append("DEVELOPMENT_EVALUATION_OVERLAP")
        positives = set(strings(entry["positive_candidate_ids"], "positive candidates"))
        if not positives:
            raise ContractError("Positive ranking labels required; negative controls need a separate protocol")
        snapshot = replay_ranking(repository, entry["artifact_sha256"])
        scope = next(record for record in snapshot["retained_records"].values() if "scope_id" in record)
        scope_key = (scope["scope_kind"], scope["scope_id"])
        if scope_key in scopes:
            raise ContractError("Repeated ranked case cannot inflate cohort size")
        scopes.add(scope_key)
        rows = snapshot["ranking"]["rows"]
        ranked_interpretations.update(key for row in rows for key in row["candidate"]["interpretation_ids"])
        interpretation_strata.update({key: entry["stratum"] for row in rows for key in row["candidate"]["interpretation_ids"]})
        ranking_profiles.add(canonical_json(snapshot["ranking"]["profile"]))
        resource_sets.add(tuple(sorted({(component["name"], component["model_version"])
                                        for row in rows for component in row["candidate"]["components"]})))
        retained = [row for row in rows if row["candidate"]["candidate_id"] in positives]
        best = max((row["score"] for row in retained), default=None)
        best_rank = 1 + sum(row["score"] > best for row in rows) if best is not None else None
        worst_rank = sum(row["score"] >= best for row in rows) if best is not None else None
        cases.append({"stratum": entry["stratum"], "positive_count": len(positives),
                      "retained_count": len(retained), "best_tie_rank": best_rank, "worst_tie_rank": worst_rank,
                      "top_k_conservative": worst_rank is not None and worst_rank <= policy["top_k"],
                      "top_k_optimistic": best_rank is not None and best_rank <= policy["top_k"]})
    def summarize(items):
        return {"cases": len(items), "positive_labels": sum(c["positive_count"] for c in items),
                "retained_labels": sum(c["retained_count"] for c in items),
                "top_k_conservative": sum(c["top_k_conservative"] for c in items),
                "top_k_optimistic": sum(c["top_k_optimistic"] for c in items)}
    metrics = summarize(cases)
    by_stratum = {name: summarize([c for c in cases if c["stratum"] == name])
                  for name in sorted(set(strata) | {c["stratum"] for c in cases})}
    if len(cases) < policy["min_cases"]:
        blocks.append("INSUFFICIENT_CASES")
    for name, group in [("overall", metrics)] + [(name, by_stratum[name]) for name in strata]:
        if (not group["cases"] or group["top_k_conservative"] * 10000
                < group["cases"] * policy["min_top_k_basis_points"]):
            blocks.append("TOP_K_REQUIREMENT:" + name)
        if (not group["positive_labels"] or group["retained_labels"] * 10000
                < group["positive_labels"] * policy["min_retention_basis_points"]):
            blocks.append("RETENTION_REQUIREMENT:" + name)
    if len(ranking_profiles) != 1 or len(resource_sets) != 1:
        blocks.append("MIXED_RANKING_POLICY_OR_RESOURCES")
    if dataset["purpose"] == "synthetic":
        blocks.append("SYNTHETIC_ONLY")
    labels = request["classification_cases"]
    if type(labels) is not list or len(labels) > 100000:
        raise ContractError("Bounded classification reference labels required")
    labeled = set()
    confusion = {tier: {predicted: 0 for predicted in TIERS + ("REVIEW_REQUIRED",)} for tier in TIERS}
    discrepancies = []
    replay_statuses = {}
    agreement_by_stratum = {}
    for ordinal, label in enumerate(labels, 1):
        if set(label) != {"interpretation_id", "expected_tier", "stratum", "label_source_id"}:
            raise ContractError("Explicit classification reference fields required")
        key = label["interpretation_id"]
        if key not in ranked_interpretations or key in labeled or label["expected_tier"] not in TIERS:
            raise ContractError("Unranked, repeated or invalid classification reference")
        for field in ("stratum", "label_source_id"):
            text(label[field], field)
        if label["stratum"] != interpretation_strata[key]:
            raise ContractError("Classification label stratum differs from ranked case")
        labeled.add(key)
        interpretation = Interpretation(**repository.get(key))
        manifest = repository.get(interpretation.manifest_id)
        run_id = manifest["versions"].get("execution_run_id")
        if run_id is None:
            blocks.append("CLASSIFICATION_REPLAY_UNAVAILABLE")
        else:
            if run_id not in replay_statuses:
                replay_statuses[run_id] = replay_execution(repository, run_id)["status"]
            if replay_statuses[run_id] != "MATCH":
                blocks.append("CLASSIFICATION_REPLAY_FAILED_OR_STALE")
        predicted = interpretation.tier or "REVIEW_REQUIRED"
        expected = label["expected_tier"]
        confusion[expected][predicted] += 1
        group = agreement_by_stratum.setdefault(label["stratum"], {"labels": 0, "agreements": 0})
        group["labels"] += 1
        group["agreements"] += predicted == expected
        if predicted != expected:
            discrepancies.append({"record": ordinal, "expected": expected, "project_result": predicted,
                                  "stratum": label["stratum"]})
    agreements = len(labels) - len(discrepancies)
    if len(labels) < policy["min_classification_labels"]:
        blocks.append("INSUFFICIENT_CLASSIFICATION_LABELS")
    if not labels or agreements * 10000 < len(labels) * policy["min_agreement_basis_points"]:
        blocks.append("CLASSIFICATION_AGREEMENT_REQUIREMENT")
    for name in strata:
        group = agreement_by_stratum.get(name, {"labels": 0, "agreements": 0})
        if not group["labels"] or group["agreements"] * 10000 < group["labels"] * policy["min_agreement_basis_points"]:
            blocks.append("CLASSIFICATION_AGREEMENT_REQUIREMENT:" + name)
    classification = {"labels": len(labels), "agreements": agreements, "confusion": confusion,
                      "unlabeled_ranked_interpretations": len(ranked_interpretations - labeled),
                      "replayed_runs": len(replay_statuses),
                      "by_stratum": agreement_by_stratum, "discrepancies": discrepancies}
    overlap = dataset["overlap_review"]
    if not isinstance(overlap, dict) or set(overlap) != {"reviewer_id", "rationale", "resource_and_case_overlap_reviewed"}:
        raise ContractError("Explicit overlap review fields required")
    if (overlap["resource_and_case_overlap_reviewed"] is not True
            or not overlap["reviewer_id"] or not overlap["rationale"]):
        blocks.append("OVERLAP_REVIEW_PENDING")
    else:
        text(overlap["reviewer_id"], "overlap reviewer")
        text(overlap["rationale"], "overlap rationale")
    spec = document((Path(__file__).resolve().parents[2] / "baseline.json").read_bytes())
    needed = {(os_name, version) for os_name in spec["matrix"]["os"] for version in spec["matrix"]["python"]}
    observed = set()
    for sha in strings(request["platform_artifacts"], "platform artifacts"):
        result = document(repository.artifact(sha))
        platform = result.get("platform", {})
        system, image = platform.get("system"), platform.get("ci_os")
        os_name = {("Windows", "win22"): "windows-2022", ("Linux", "ubuntu22"): "ubuntu-22.04"}.get((system, image))
        version = ".".join(str(platform.get("python", "")).split(".")[:2])
        if (result.get("passed") is True and result.get("implementation_sha256") == code_digest()
                and _source_manifest_matches(result)
                and result.get("baseline_version") == spec["baseline_version"]
                and type(result.get("tests")) is int and result["tests"] >= spec["acceptance"]["minimum_tests"]
                and result.get("failures") == 0 and result.get("errors") == 0
                and result.get("skips") == [] and result.get("cli_help_exit_code") == 0
                and result.get("dependencies") == spec["acceptance"]["required_dependency"]):
            observed.add((os_name, version))
    missing = sorted(needed - observed)
    if missing:
        blocks.append("PLATFORM_MATRIX_INCOMPLETE")
    payload = {"request": {k: v for k, v in request.items() if k != "approval"},
               "implementation_sha256": code_digest(), "baseline": spec,
               "metrics": metrics, "by_stratum": by_stratum, "classification": classification,
               "blocking_checks": sorted(set(blocks))}
    review_sha = hashlib.sha256(canonical_json(payload).encode()).hexdigest()
    approval = request["approval"]
    if type(approval) is not dict or set(approval) != {"decision", "reviewer_id", "reviewed_on", "rationale", "reviewed_payload_sha256"}:
        raise ContractError("Explicit research-release review fields required")
    if (approval["decision"] != "APPROVED" or not approval["reviewer_id"] or not approval["reviewed_on"]
            or not approval["rationale"] or approval["reviewed_payload_sha256"] != review_sha):
        blocks.append("RESEARCH_RELEASE_REVIEW_PENDING_OR_STALE")
    else:
        text(approval["reviewer_id"], "release reviewer")
        text(approval["rationale"], "release rationale")
        if date.fromisoformat(approval["reviewed_on"]).isoformat() != approval["reviewed_on"]:
            raise ContractError("Canonical review date required")
    return freeze({"schema_version": "research-release-validation-v1", "research_only": True,
                   "status": "BLOCKED" if blocks else "RESEARCH_CHECKS_ACCEPTED",
                   "review_payload_sha256": review_sha, "metrics": metrics, "by_stratum": by_stratum,
                   "case_metrics": cases, "classification": classification,
                   "missing_platform_cells": missing, "blocking_reasons": sorted(set(blocks)),
                   "limitations": ["Software and supplied reviewer attestations, not credential authentication",
                                   "Positive-case ranking evaluation, not clinical sensitivity or specificity",
                                   "No automatic publication; aggregate strata can still be sensitive"]})
