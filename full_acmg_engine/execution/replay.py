"""Read-only semantic replay, using retained bytes rather than original paths."""
import json
from pathlib import Path
import sqlite3
import tempfile

from ..config import FoundationConfig
from ..errors import ContractError
from ..models import ReferenceIdentity, RunManifest
from ..serialization import canonical_json, freeze, stable_id
from ..storage import Repository, migrate
from . import code_digest, recompute, _profile


def _latest(repository, field: str, identifier: str):
    matches = []
    for (key,) in repository.conn.execute("SELECT id FROM prov_records WHERE kind='manifest' ORDER BY rowid"):
        record = repository.get(key)
        if record["versions"].get(field) == identifier and record["versions"].get("status"):
            matches.append(record)
    if not matches:
        raise ContractError("Unknown retained run")
    return matches[-1]


def _result(identifier: str, status: str, differences=()):
    return freeze({"identifier": identifier, "status": status, "differences": list(differences)})


def replay_execution(repository, run_id: str):
    """Recompute review, full trace and interpretation; never update history.

    Missing/corrupt dependencies raise storage errors. A different code checkout
    requires the retained code version, not permission to silently reinterpret.
    """
    repository.check_integrity()
    manifest = _latest(repository, "execution_run_id", run_id)
    versions = manifest["versions"]
    if versions["status"] != "COMPLETED":
        return _result(run_id, "INCOMPLETE")
    if manifest["code_version"] != code_digest():
        return _result(run_id, "CODE_VERSION_MISMATCH")
    request_sha = manifest["input_sha256"][0]
    request = json.loads(repository.artifact(request_sha))
    if (stable_id("execution-v1", [request, manifest["code_version"]]) != run_id
            or request["config_id"] != manifest["config_id"]):
        return _result(run_id, "MISMATCH", ("request",))
    bundle, result = recompute(repository, request)
    differences = []
    for model, key in [(bundle.accepted, bundle.accepted.accepted_set_id)] + [
            (a, a.assessment_id) for a in bundle.assessments]:
        if canonical_json(model) != canonical_json(repository.get(key)):
            differences.append("review_records")
            break
    for label, expected, sha in (("review", bundle, versions["review_sha256"]),
                                 ("trace", result, versions["trace_sha256"])):
        if sha not in manifest["input_sha256"] or canonical_json(expected).encode("utf-8") != repository.artifact(sha):
            differences.append(label)
    outcome = RunManifest(manifest["config_id"], manifest["code_version"],
        (request_sha, versions["review_sha256"], versions["trace_sha256"]),
        FoundationConfig.from_mapping(repository.get(manifest["config_id"])).selected_policies,
        {"execution_run_id": run_id, "stage": "interpretation"})
    expected = result.interpretation(outcome.manifest_id)
    if canonical_json(expected) != canonical_json(repository.get(versions["interpretation_id"])):
        differences.append("interpretation")
    if result.disposition != versions["disposition"] or result.tier != versions["tier"]:
        differences.append("terminal")
    return _result(run_id, "MISMATCH" if differences else "MATCH", differences)


def replay_durable_batch(repository, batch_id: str):
    """Read-only v2 batch replay from retained slots, events and child artifacts.

    Operational failure observations are verified as historical receipts, not
    reenacted. Only completed children are scientifically recomputed.
    """
    from ..storage.batches import read_batch
    from ..storage.batch_progress import read_progress
    from ..storage.coordinators import status as coordinator_status

    repository.check_integrity()
    batch = read_batch(repository, batch_id)
    progress = read_progress(repository, batch_id)
    owner = coordinator_status(repository, batch_id)
    checkpoints = {row["slot_index"]: row for row in progress["checkpoints"]}
    slots = [dict(slot_index=slot["slot_index"], status=(
        checkpoints[slot["slot_index"]]["result"]["status"]
        if slot["slot_index"] in checkpoints else slot["disposition"]))
        for slot in batch["slots"]]
    terminal = progress["terminal"]
    result = {"version": "execution-batch-replay-v1", "batch_id": batch_id,
              "input_count": len(slots), "checkpoint_count": len(checkpoints),
              "receipt_count": len(progress["terminals"]), "event_count": len(progress["events"]),
              "terminal_status": terminal["status"] if terminal is not None else None,
              "terminal_artifact_sha256": progress["terminal_artifact_sha256"],
              "slot_dispositions": slots, "receipt_history": progress["terminals"]}
    if batch["definition"]["implementation_sha256"] != code_digest():
        return freeze(dict(result, status="CODE_VERSION_MISMATCH", child_replays=[]))
    completed = sorted({event["child_run_id"] for event in progress["events"]
                        if event["event"] == "CHECKPOINT" and event["result"]["status"] == "COMPLETED"})
    children = []
    for child_id in completed:
        replay = replay_execution(repository, child_id)
        children.append(dict(child_run_id=child_id, status=replay["status"],
                             differences=replay["differences"]))
    current_attempt_finished = (terminal is not None and owner is not None
                                and terminal["attempt_id"] == owner["attempt_id"])
    complete = (current_attempt_finished and terminal["status"] == "COMPLETED"
                and len(checkpoints) == len(slots)
                and all(slot["status"] == "COMPLETED" for slot in slots))
    state = ("MISMATCH" if any(child["status"] != "MATCH" for child in children) else
             "MATCH" if complete else "INCOMPLETE")
    return freeze(dict(result, status=state, child_replays=children))


def _semantic_ledger(report):
    # Attempt identity is operational; every scientific field remains compared.
    data = json.loads(canonical_json(report))
    for entry in data["entries"]:
        if entry["execution"] is not None:
            entry["execution"].pop("attempt_id", None)
            entry["execution"].pop("recovery_of_attempt_ids", None)
            entry["execution"].pop("lease_generation", None)
    return data


def replay_prepared(repository, workflow_id: str, *, reference_store=None):
    """Reimport retained input and rerun QC/adaptation/review/combining in isolation."""
    from ..ingest import IngestionSpec
    from ..qc import QCProfile, profile_from_mapping
    from .prepared import run_prepared, prepared_ledger

    repository.check_integrity()
    manifest = _latest(repository, "prepared_workflow_id", workflow_id)
    if manifest["versions"]["status"] != "COMPLETED":
        return _result(workflow_id, "INCOMPLETE")
    if manifest["code_version"] != code_digest():
        return _result(workflow_id, "CODE_VERSION_MISMATCH")
    retained = prepared_ledger(repository, workflow_id, reference_store=reference_store)
    imported = repository.import_report(retained["import_id"])
    artifacts = manifest["input_sha256"]
    if tuple(artifacts[:3]) != tuple(imported[k] for k in ("input_sha256", "mapping_sha256", "report_sha256")):
        return _result(workflow_id, "MISMATCH", ("import_links",))
    mapping = json.loads(repository.artifact(artifacts[1]))
    controls = json.loads(repository.artifact(artifacts[3]))
    raw = repository.artifact(artifacts[0])
    suffixes = {"csv": ".csv", "tsv": ".tsv", "sqlite": ".sqlite", "vcf": ".vcf"}
    suffix = suffixes[mapping["format"]]
    if mapping["format"] == "vcf" and raw[:2] == b"\x1f\x8b":
        suffix += ".gz"
    spec = dict(mapping["spec"])
    spec["reference"] = ReferenceIdentity(**spec["reference"])
    qc = dict(controls["qc_profile"])
    qc["reference"] = ReferenceIdentity(**qc["reference"])
    differences = []
    with tempfile.TemporaryDirectory(prefix="acmg-replay-") as directory:
        path = Path(directory) / ("retained" + suffix)
        path.write_bytes(raw)
        conn = sqlite3.connect(":memory:")
        try:
            migrate(conn)
            scratch = Repository(conn)
            options = {}
            if "reference_bundle_sha256" in controls:
                bundle_sha = controls["reference_bundle_sha256"]
                if "reference_fasta_sha256" in controls or bundle_sha not in artifacts:
                    raise ContractError("Unlinked or conflicting reference bundle")
                options.update(reference_bundle=bundle_sha, reference_store=reference_store)
            if "reference_fasta_sha256" in controls:
                reference_sha = controls["reference_fasta_sha256"]
                if reference_sha not in artifacts:
                    raise ContractError("Unlinked retained reference")
                reference_path = Path(directory) / "retained-reference.fa"
                reference_path.write_bytes(repository.artifact(reference_sha))
                options["reference_fasta"] = reference_path
            actual = run_prepared(scratch, path, IngestionSpec(**spec),
                FoundationConfig.from_mapping(repository.get(manifest["config_id"])),
                tuple(_profile(p) for p in controls["profiles"]), profile_from_mapping(qc), controls["rows"], **options)
            if _semantic_ledger(actual) != _semantic_ledger(retained):
                differences.append("prepared_ledger")
            if actual["workflow_id"] == retained["workflow_id"]:
                for (key,) in conn.execute("SELECT id FROM prov_records WHERE kind != 'manifest'"):
                    present = repository.conn.execute("SELECT 1 FROM prov_records WHERE id=?", (key,)).fetchone()
                    if present is None or canonical_json(scratch.get(key)) != canonical_json(repository.get(key)):
                        differences.append("rebuilt_records")
                        break
            # Check every deterministic result, not only the final classification.
            for index, item in enumerate(retained["entries"], 1):
                execution = item["execution"]
                if execution is not None and execution["status"] == "COMPLETED":
                    if replay_execution(repository, execution["execution_run_id"])["status"] != "MATCH":
                        differences.append("execution:row:" + str(index))
            scratch.check_integrity()
        finally:
            conn.close()
    return _result(workflow_id, "MISMATCH" if differences else "MATCH", differences)
