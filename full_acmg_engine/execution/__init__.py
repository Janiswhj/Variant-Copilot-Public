"""Fenced execution of stored prepared assessments, offline only."""

import hashlib
import json
from pathlib import Path
from uuid import uuid4

from ..config import FoundationConfig
from ..errors import ContractError
from ..models import (InterpretationContext, CriterionAssessment, EvidenceFact,
                      PolicyRef, AssessmentState, ReviewStatus, Eligibility, Strength, RunManifest)
from ..policies import PolicyProfile, PolicyLevel, PolicyRegistry, legacy_combiner_capabilities
from ..evidence import harmonize, persist
from ..combining import combine
from ..serialization import canonical_json, stable_id, freeze
from ..storage.leases import claim, renew, release, LeaseLost


def code_digest() -> str:
    root = Path(__file__).resolve().parents[2]
    paths = list((root / "full_acmg_engine").rglob("*.py")) + [root / name for name in
        ("Full ACMG Classification Engine.py", "schema.sql.py", "acmg_io.py", "acmg_sources.py")]
    digest = hashlib.sha256()
    # Path ordering is case-insensitive on Windows; hash the same order on every OS.
    for path in sorted(paths, key=lambda item: item.relative_to(root).as_posix()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def _assessment(data):
    values = dict(data)
    values["policy"] = PolicyRef(**values["policy"])
    for name, enum in (("state", AssessmentState), ("review", ReviewStatus),
                       ("eligibility", Eligibility), ("proposed_strength", Strength),
                       ("applied_strength", Strength)):
        values[name] = enum(values[name])
    return CriterionAssessment(**values)


def _profile(data):
    values = dict(data)
    values["ref"] = PolicyRef(**values["ref"])
    values["level"] = PolicyLevel(values["level"])
    values["strengths"] = {k: tuple(Strength(v) for v in vs) for k, vs in values["strengths"].items()}
    return PolicyProfile(**values)


def status(repository, run_id: str, *, prepared: bool = False):
    records = []
    for (key,) in repository.conn.execute("SELECT id FROM prov_records WHERE kind='manifest' ORDER BY rowid"):
        manifest = repository.get(key)
        field = "prepared_workflow_id" if prepared else "execution_run_id"
        if manifest["versions"].get(field) == run_id:
            records.append({"manifest_id": key, **dict(manifest["versions"])})
    if not records:
        raise ContractError("Unknown execution run")
    result = {"workflow_id" if prepared else "run_id": run_id, "attempt_records": records,
              "unterminated_attempt_ids": unterminated_attempts(records)}
    if not prepared:
        from ..storage.leases import lease_status
        result["lease"] = lease_status(repository, run_id)
    return freeze(result)


def unterminated_attempts(records):
    """Missing terminal records are not proof that another worker is dead."""
    started = {r["attempt_id"] for r in records if r.get("status") == "RUNNING" and r.get("attempt_id")}
    ended = {r["attempt_id"] for r in records if r.get("status") in
             ("COMPLETED", "FAILED", "CANCELLED") and r.get("attempt_id")}
    return sorted(started - ended)


def recompute(repository, request):
    """Read retained inputs and evaluate the current local rules without writes."""
    config = FoundationConfig.from_mapping(repository.get(request["config_id"]))
    context = InterpretationContext(**repository.get(request["context_id"]))
    assessments = tuple(_assessment(repository.get(i)) for i in sorted(request["assessment_ids"]))
    facts = tuple(EvidenceFact(**repository.get(i)) for i in sorted(
        {f for a in assessments for f in a.fact_ids}))
    profiles = []
    for ref in config.selected_policies:
        row = repository.conn.execute("SELECT record_id FROM prov_policy_refs WHERE policy_id=? AND version=?",
                                      (ref.policy_id, ref.version)).fetchone()
        if row is None:
            raise ContractError("Selected policy is unavailable")
        profiles.append(_profile(repository.get(row[0])))
    bundle = harmonize(context, assessments, facts, PolicyRegistry(tuple(profiles)),
                       config.selected_policies, legacy_combiner_capabilities())
    result = combine(bundle, complete=request["complete"],
                     operational_failures=request["operational_failures"], policy=config.combiner)
    return bundle, result


def execute(repository, request, cancelled=None, *, lease_seconds: int = 300):
    """One context per request. Retries reuse completed work; no automatic retry."""
    if repository.conn.in_transaction:
        raise ContractError("Execution requires a connection without an active transaction")
    from .requests import normalize_request
    normalized = normalize_request(request)
    failures = normalized["operational_failures"]
    config = FoundationConfig.from_mapping(repository.get(request["config_id"]))
    request = normalized
    payload = canonical_json(normalized).encode("utf-8")
    code = code_digest()
    run_id = stable_id("execution-v1", [normalized, code])
    # Stored IDs are immutable. Integrity verification precedes recovery reuse.
    repository.check_integrity()
    prior, attempts = [], []
    attempt = uuid4().hex
    with repository.atomic():
        for (key,) in repository.conn.execute("SELECT id FROM prov_records WHERE kind='manifest' ORDER BY rowid"):
            data = repository.get(key)
            versions = data["versions"]
            if versions.get("execution_run_id") == run_id:
                attempts.append(versions)
                if versions.get("status") == "COMPLETED":
                    prior.append(versions)
        if not prior:
            request_sha = repository.add_artifact(payload)
            generation = claim(repository, run_id, attempt, request_sha, lease_seconds)
            if generation is None:
                return freeze({"execution_run_id": run_id, "status": "BUSY", "reason": "LIVE_EXECUTION_LEASE"})
            base = {"execution_run_id": run_id, "attempt_id": attempt, "status": "RUNNING",
                    "lease_generation": generation,
                    "recovery_of_attempt_ids": unterminated_attempts(attempts)}
            started = RunManifest(config.config_id, code, (request_sha,), config.selected_policies, base)
            repository.put(started)
    if prior:
        from .replay import replay_execution
        if replay_execution(repository, run_id)["status"] != "MATCH":
            raise ContractError("Completed execution failed numerical replay")
        return freeze(dict(prior[-1]))
    def checkpoint():
        renew(repository, run_id, attempt, generation, lease_seconds)
        if cancelled is not None and cancelled():
            raise KeyboardInterrupt()

    def terminal(state, artifacts=(), **extra):
        renew(repository, run_id, attempt, generation, lease_seconds)
        versions = dict(base, status=state, **extra)
        manifest = RunManifest(config.config_id, code, (request_sha,) + tuple(artifacts),
                               config.selected_policies, versions)
        repository.put(manifest)
        return freeze(versions)

    def fenced():
        return freeze(dict(base, status="FENCED", reason="LEASE_LOST_NO_RESULT_PUBLISHED"))

    def failure(state, **extra):
        try:
            with repository.atomic():
                return terminal(state, **extra)
        except LeaseLost:
            return fenced()

    try:
        checkpoint()
        context = InterpretationContext(**repository.get(request["context_id"]))
        assessments = tuple(_assessment(repository.get(i)) for i in normalized["assessment_ids"])
        facts = tuple(EvidenceFact(**repository.get(i)) for i in sorted(
            {f for a in assessments for f in a.fact_ids}))
        profiles = []
        for ref in config.selected_policies:
            row = repository.conn.execute("SELECT record_id FROM prov_policy_refs WHERE policy_id=? AND version=?",
                                          (ref.policy_id, ref.version)).fetchone()
            if row is None:
                raise ContractError("Selected policy is unavailable")
            profiles.append(_profile(repository.get(row[0])))
        bundle = harmonize(context, assessments, facts, PolicyRegistry(tuple(profiles)),
                           config.selected_policies, legacy_combiner_capabilities())
        checkpoint()
        result = combine(bundle, complete=request["complete"], operational_failures=failures,
                         policy=config.combiner)
        checkpoint()
        with repository.atomic():
            renew(repository, run_id, attempt, generation, lease_seconds)
            if code_digest() != code:
                raise ContractError("Implementation changed during execution")
            review_sha = persist(repository, bundle)
            trace_sha = repository.add_artifact(canonical_json(result).encode("utf-8"))
            outcome_manifest = RunManifest(config.config_id, code, (request_sha, review_sha, trace_sha),
                config.selected_policies, {"execution_run_id": run_id, "stage": "interpretation"})
            repository.put(outcome_manifest)
            interpretation = result.interpretation(outcome_manifest.manifest_id)
            repository.put(interpretation)
            checkpoint()
            return terminal("COMPLETED", (review_sha, trace_sha),
                interpretation_id=interpretation.interpretation_id, disposition=result.disposition,
                tier=result.tier, review_sha256=review_sha, trace_sha256=trace_sha)
    except LeaseLost:
        return fenced()
    except KeyboardInterrupt:
        return failure("CANCELLED", reason="CANCELLATION_REQUESTED")
    except Exception as exc:
        # Never retain exception messages that may include private input values.
        return failure("FAILED", reason="STAGE_FAILED", error_type=type(exc).__name__)
    finally:
        release(repository, run_id, attempt, generation)
