"""Prepared-file orchestration with a complete import-disposition ledger."""
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from uuid import uuid4

from ..config import FoundationConfig
from ..errors import ContractError
from ..models import (Allele, ReferenceIdentity, SourceRecord, InterpretationContext, RunManifest, Eligibility, AssessmentState, Strength)
from ..ingest import IngestionSpec, ingest_file
from ..qc import QCProfile, QCMeasurements
from ..evidence import harmonize
from ..evidence.supplied import adapt_supplied
from ..policies import PolicyRegistry, legacy_combiner_capabilities
from ..serialization import canonical_json, stable_id, freeze, primitive
from ..normalize import validate_reference
from ..storage import StorageError
from ..reference_bundles import parse_manifest, resolve_bundle
from ..reference_snapshot import reference_snapshot, MAX_RECORDS
from . import code_digest, execute, unterminated_attempts

VERSION = "prepared-workflow-v1"
BUNDLE_VERSION = "prepared-workflow-v2"
MAX_RETAINED_FASTA = 32 * 1024 * 1024


def _reference_check(repository, allele_id, fasta_sha):
    allele = _allele(repository, allele_id)
    body = repository.artifact(fasta_sha)
    if len(body) > MAX_RETAINED_FASTA:
        raise ContractError("Retained FASTA exceeds bounded workflow support")
    with tempfile.TemporaryDirectory(prefix="acmg-reference-") as work:
        path = Path(work) / "reference.fa"
        path.write_bytes(body)
        return primitive(validate_reference(allele, allele.reference, path))


def _allele(repository, identifier):
    data = dict(repository.get(identifier))
    data["reference"] = ReferenceIdentity(**data["reference"])
    return Allele(**data)


def _check_request(repository, spec, config, profiles, qc_profile, rows):
    if repository.conn.in_transaction:
        raise ContractError("Prepared workflow needs its own transaction boundaries")
    if not isinstance(spec, IngestionSpec) or not isinstance(config, FoundationConfig) or not isinstance(qc_profile, QCProfile):
        raise ContractError("Explicit ingestion, configuration and QC profiles required")
    if spec.reference != config.reference or spec.reference != qc_profile.reference:
        raise ContractError("Reference mismatch between stage profiles")
    if type(rows) is not dict or len(rows) > spec.max_records:
        raise ContractError("Bounded locator-keyed controls required")
    if {p.ref for p in profiles} != set(config.selected_policies):
        raise ContractError("Profiles must match selected configuration")
    PolicyRegistry(tuple(profiles))


class _BundleOperation:
    def __init__(self, body, batch, results):
        self.body, self.batch, self.results = body, batch, results

    def check(self, allele):
        # Access through the live snapshot so a closed operation cannot be reused.
        results = self.batch.results if self.batch is not None else self.results
        for result in results:
            if result.source == allele:
                return primitive(result)
        return None


@contextmanager
def _bundle_operation(repository, imported, body, store, cancelled=None):
    manifest = parse_manifest(body)
    requests = [_allele(repository, e["allele_id"]) for e in imported["entries"] if e["status"] == "ACCEPTED"]
    if len(imported["entries"]) > MAX_RECORDS:
        raise ContractError("Bundle workflow supports at most 64 records")
    snvs = [a for a in requests if len(a.ref) == len(a.alt) == 1]
    if snvs:
        with reference_snapshot(store, manifest.bundle_id, snvs, cancelled=cancelled) as batch:
            yield _BundleOperation(body, batch, ())
    else:
        resolved = resolve_bundle(store, manifest.bundle_id)
        if resolved.manifest.body != body:
            raise ContractError("Retained reference bundle differs")
        yield _BundleOperation(body, None, ())


def run_prepared(repository, path, spec: IngestionSpec, config: FoundationConfig,
                 profiles, qc_profile: QCProfile, rows: dict, cancelled=None, *,
                 reference_fasta=None, reference_bundle=None, reference_store=None):
    """Explicit bundle selection adds v2; old embedded/omitted selection stays v1."""
    if reference_bundle is None:
        if reference_store is not None:
            raise ContractError("Reference store requires explicit bundle selection")
        return _run_prepared(repository, path, spec, config, profiles, qc_profile, rows,
                             cancelled, reference_fasta=reference_fasta)
    if reference_fasta is not None or reference_store is None:
        raise ContractError("Choose embedded FASTA or explicit bundle and store")
    _check_request(repository, spec, config, profiles, qc_profile, rows)
    if spec.max_records > MAX_RECORDS:
        raise ContractError("Bundle mode requires max_records <=64")
    if cancelled is not None and not callable(cancelled):
        raise ContractError("Cancellation callable required")
    resolved = resolve_bundle(reference_store, reference_bundle)
    if resolved.manifest.reference != spec.reference:
        raise ContractError("Selected bundle does not match stage reference identity")
    cancellation = [False]
    def check_cancelled():
        value = cancelled() if cancelled is not None else False
        if type(value) is not bool:
            raise ContractError("Cancellation must return a Boolean")
        cancellation[0] = cancellation[0] or value
        return cancellation[0]
    check_cancelled()  # Reject an invalid callback contract before ingestion.
    imported = ingest_file(repository, path, spec)
    with ExitStack() as stack:
        operation, failure = None, None
        try:
            operation = stack.enter_context(_bundle_operation(repository, imported,
                resolved.manifest.body, reference_store, check_cancelled))
        except ContractError:
            failure = "CANCELLED" if cancellation[0] else "FAILED"
        except KeyboardInterrupt:
            cancellation[0], failure = True, "CANCELLED"
        except StorageError:
            raise
        except Exception:
            failure = "FAILED"
        return _run_prepared(repository, path, spec, config, profiles, qc_profile, rows,
            check_cancelled, _imported=imported, _bundle_body=resolved.manifest.body,
            _operation=operation, _resource_failure=failure, _reference_store=reference_store)


def _run_prepared(repository, path, spec: IngestionSpec, config: FoundationConfig,
                 profiles, qc_profile: QCProfile, rows: dict, cancelled=None, *, reference_fasta=None,
                 _imported=None, _bundle_body=None, _operation=None, _resource_failure=None, _reference_store=None):
    """One disposition per enumerated input. Rejected rows never disappear.

    One context per input is supported for scientific application in this slice.
    Repeated contexts are routed to review, not independently classified.
    """
    _check_request(repository, spec, config, profiles, qc_profile, rows)
    version = BUNDLE_VERSION if _bundle_body is not None else VERSION
    reference_bytes = None
    if reference_fasta is not None:
        with open(reference_fasta, "rb") as handle:
            reference_bytes = handle.read(MAX_RETAINED_FASTA + 1)
        if len(reference_bytes) > MAX_RETAINED_FASTA:
            raise ContractError("FASTA exceeds 32 MiB retained workflow limit")
    with repository.atomic():
        for profile in profiles:
            repository.put(profile)
        repository.put(config)
        reference_sha = repository.add_artifact(reference_bytes) if reference_bytes is not None else None
        bundle_sha = repository.add_artifact(_bundle_body) if _bundle_body is not None else None
    imported = _imported if _imported is not None else ingest_file(repository, path, spec)
    control_values = {"rows": rows, "qc_profile": qc_profile, "profiles": profiles, "adapter_version": version}
    if reference_sha is not None:
        control_values["reference_fasta_sha256"] = reference_sha
    if bundle_sha is not None:
        control_values["reference_bundle_sha256"] = bundle_sha
    control_body = canonical_json(control_values).encode("utf-8")
    code = code_digest()
    workflow_id = stable_id(version, [imported["import_id"], config, code,
                                    json.loads(control_body)])
    attempts = []
    for (key,) in repository.conn.execute("SELECT id FROM prov_records WHERE kind='manifest' ORDER BY rowid"):
        data = repository.get(key)
        if data["versions"].get("prepared_workflow_id") == workflow_id:
            attempts.append(data["versions"])
        if data["versions"].get("prepared_workflow_id") == workflow_id and data["versions"].get("status") == "COMPLETED":
            if _resource_failure is not None:
                raise ContractError("Reference operation failed; explicit retry required")
            from .replay import replay_prepared
            if replay_prepared(repository, workflow_id, reference_store=_reference_store)["status"] != "MATCH":
                raise ContractError("Completed prepared workflow failed numerical replay")
            return _prepared_ledger(repository, workflow_id, reference_store=_reference_store, _operation=_operation)
    with repository.atomic():
        control_sha = repository.add_artifact(control_body)
        base_artifacts = (imported["input_sha256"], imported["mapping_sha256"], imported["report_sha256"], control_sha)
        if reference_sha is not None:
            base_artifacts += (reference_sha,)
        if bundle_sha is not None:
            base_artifacts += (bundle_sha,)
        base = {"prepared_workflow_id": workflow_id, "import_id": imported["import_id"],
                "attempt_id": uuid4().hex, "recovery_of_attempt_ids": unterminated_attempts(attempts)}
        repository.put(RunManifest(config.config_id, code, base_artifacts, config.selected_policies,
                                   dict(base, status="RUNNING")))
    entries = imported["entries"]
    repeated = Counter(c for e in entries for c in e["context_ids"])
    extras = sorted(set(rows) - {e["locator"] for e in entries})
    ledger, interrupted = [], False
    for entry in entries:
        item = {"locator": entry["locator"], "input_status": entry["status"],
                "context_ids": list(entry["context_ids"]), "status": entry["status"],
                "reason": None, "qc_result_id": None, "execution": None}
        ledger.append(item)
        if reference_sha is not None or bundle_sha is not None:
            item["reference_validation"] = None
        if entry["status"] != "ACCEPTED":
            item["reason"] = "INGESTION_" + entry["status"]
            continue
        try:
            if _resource_failure is not None:
                interrupted = _resource_failure == "CANCELLED"
                item.update(status=_resource_failure, reason="REFERENCE_RESOURCE_" + _resource_failure)
                continue
            if interrupted or (cancelled is not None and cancelled()):
                raise KeyboardInterrupt()
            if len(entry["context_ids"]) != 1 or repeated[entry["context_ids"][0]] > 1:
                item.update(status="REVIEW_REQUIRED", reason="CONTEXT_RECONCILIATION_REQUIRED")
                continue
            if bundle_sha is not None:
                checked = _operation.check(_allele(repository, entry["allele_id"]))
                if checked is None:
                    item.update(status="REVIEW_REQUIRED", reason="REFERENCE_UNSUPPORTED_SNV_REQUIRED")
                    continue
                item["reference_validation"] = checked
                if checked["status"] != "VALIDATED":
                    item.update(status="REJECTED", reason="REFERENCE_" + checked["reason"])
                    continue
            if reference_sha is not None:
                checked = _reference_check(repository, entry["allele_id"], reference_sha)
                item["reference_validation"] = checked
                if checked["status"] != "VALIDATED":
                    item.update(status="REJECTED", reason="REFERENCE_" + checked["reason"])
                    continue
            controls = rows.get(entry["locator"], {})
            if type(controls) is not dict or set(controls) - {"qc", "fact_groups", "decisions"}:
                raise ContractError("Unknown prepared control fields")
            raw_qc = controls.get("qc", {})
            fields = {"alternate_count", "callable_locus", "depth", "genotype_quality", "filter_pass"}
            if type(raw_qc) is not dict or set(raw_qc) - fields:
                raise ContractError("Unknown QC measurement fields")
            if "alternate_count" not in raw_qc:
                item.update(status="REVIEW_REQUIRED", reason="QC_MEASUREMENTS_MISSING")
                continue
            source = SourceRecord(**repository.get(entry["source_id"]))
            context = InterpretationContext(**repository.get(entry["context_ids"][0]))
            observation = repository.get(entry["observation_id"])
            input_cardinality = observation["measurements"]["input_context"].get("alternate_count", 1)
            if raw_qc["alternate_count"] != input_cardinality:
                raise ContractError("QC ALT cardinality differs from ingested input")
            with repository.atomic():
                measurements = QCMeasurements(entry["observation_id"], raw_qc["alternate_count"],
                    raw_qc.get("callable_locus"), raw_qc.get("depth"), raw_qc.get("genotype_quality"),
                    raw_qc.get("filter_pass"), (control_sha,))
                qc_id = repository.assess_qc(entry["observation_id"], qc_profile, measurements)
                qc = repository.qc_report(qc_id)
                control = SourceRecord(control_sha, entry["locator"], source.alternate_index,
                                       {"workflow_id": workflow_id, "qc_result_id": qc_id})
                repository.put(control)
                facts, proposals, heads = adapt_supplied(context, source, control, profiles,
                    config.selected_policies, controls.get("fact_groups", {}), controls.get("decisions", {}))
                for model in (*facts, *proposals, *heads):
                    repository.put(model)
                if qc["result"]["status"] != "ELIGIBLE":
                    gated = []
                    for head in heads:
                        blocked = replace(head, assessment_id=stable_id("qc-blocked-assessment-v1", [head, qc_id]),
                            parent_id=head.assessment_id, eligibility=Eligibility.SUPPRESSED,
                            applied_strength=Strength.NONE,
                            reason_codes=tuple(sorted(set(head.reason_codes + ("QC_INELIGIBLE",)))))
                        repository.put(blocked)
                        gated.append(blocked)
                    heads = tuple(gated)
                bundle = harmonize(context, heads, facts, PolicyRegistry(tuple(profiles)),
                                   config.selected_policies, legacy_combiner_capabilities())
            item["qc_result_id"] = qc_id
            reasons = []
            if qc["result"]["status"] != "ELIGIBLE":
                reasons.append("QC_" + qc["result"]["status"])
            if any(a.state == AssessmentState.MET and a.eligibility == Eligibility.PENDING for a in bundle.assessments):
                reasons.append("EVIDENCE_REVIEW_PENDING")
            if imported["status"] != "COMPLETE" or extras:
                reasons.append("IMPORT_OR_CONTROLS_INCOMPLETE")
            outcome = execute(repository, {"config_id": config.config_id, "context_id": context.context_id,
                "assessment_ids": [a.assessment_id for a in heads], "complete": not reasons,
                "operational_failures": [r for r in reasons if r == "IMPORT_OR_CONTROLS_INCOMPLETE"]},
                cancelled=cancelled)
            item["execution"] = dict(outcome)
            if outcome["status"] == "COMPLETED":
                item.update(status=outcome["disposition"], reason=",".join(reasons) or None)
            else:
                item.update(status=outcome["status"], reason=outcome.get("reason"))
                interrupted = outcome["status"] == "CANCELLED"
        except KeyboardInterrupt:
            interrupted = True
            item.update(status="CANCELLED", reason="CANCELLATION_REQUESTED")
        except StorageError:
            raise
        except (ContractError, TypeError, KeyError, ValueError) as exc:
            item.update(status="REVIEW_REQUIRED", reason="PREPARATION_" + type(exc).__name__)
        except Exception as exc:
            item.update(status="FAILED", reason="STAGE_" + type(exc).__name__)
    report = {"version": version, "workflow_id": workflow_id, "import_id": imported["import_id"],
              "enumeration_complete": imported["status"] == "COMPLETE", "unused_controls": extras,
              "status": "CANCELLED" if interrupted else "FAILED" if imported["status"] != "COMPLETE" or extras or any(e["status"] == "FAILED" for e in ledger) else "COMPLETED",
              "entries": ledger, "input_count": len(entries), "output_count": len(ledger),
              "counts": dict(Counter(e["status"] for e in ledger))}
    if bundle_sha is not None:
        report.update(reference_bundle_sha256=bundle_sha, reference_resource_status=_resource_failure or "VERIFIED")
        if _resource_failure is not None:
            report["status"] = _resource_failure
    with repository.atomic():
        report_sha = repository.add_artifact(canonical_json(report).encode("utf-8"))
        repository.put(RunManifest(config.config_id, code, base_artifacts + (report_sha,),
            config.selected_policies, dict(base, status=report["status"], ledger_sha256=report_sha)))
    if _resource_failure is not None:
        return freeze(report)  # Failure is retained; never automatically retry the reference operation.
    return _prepared_ledger(repository, workflow_id, reference_store=_reference_store, _operation=_operation)


def prepared_ledger(repository, workflow_id, *, reference_store=None):
    return _prepared_ledger(repository, workflow_id, reference_store=reference_store)


def _prepared_ledger(repository, workflow_id, *, reference_store=None, _operation=None):
    latest = None
    for (key,) in repository.conn.execute("SELECT id FROM prov_records WHERE kind='manifest' ORDER BY rowid"):
        record = repository.get(key)
        if record["versions"].get("prepared_workflow_id") == workflow_id:
            latest = record
    if latest is None or "ledger_sha256" not in latest["versions"]:
        raise ContractError("Prepared workflow has no terminal ledger; recover by explicit rerun")
    sha = latest["versions"]["ledger_sha256"]
    if sha not in latest["input_sha256"]:
        raise ContractError("Unlinked workflow ledger")
    report = json.loads(repository.artifact(sha))
    if len(latest["input_sha256"]) < 4:
        raise ContractError("Prepared workflow control artifact missing")
    controls = json.loads(repository.artifact(latest["input_sha256"][3]))
    reference_sha = controls.get("reference_fasta_sha256")
    bundle_sha = controls.get("reference_bundle_sha256")
    if reference_sha is not None and reference_sha not in latest["input_sha256"]:
        raise ContractError("Unlinked reference artifact")
    imported = repository.import_report(report["import_id"])
    if bundle_sha is not None:
        if (set(controls) != {"rows", "qc_profile", "profiles", "adapter_version", "reference_bundle_sha256"}
                or reference_sha is not None or controls.get("adapter_version") != BUNDLE_VERSION
                or report.get("version") != BUNDLE_VERSION or bundle_sha not in latest["input_sha256"]
                or report.get("reference_bundle_sha256") != bundle_sha
                or report.get("reference_resource_status") not in ("VERIFIED", "FAILED", "CANCELLED")):
            raise ContractError("Invalid versioned reference-bundle links")
        body = repository.artifact(bundle_sha)
        bundle_manifest = parse_manifest(body)
        if bundle_manifest.bundle_id != bundle_sha:
            raise ContractError("Invalid retained bundle identity")
        mapping = json.loads(repository.artifact(imported["mapping_sha256"]))
        expected_reference = primitive(bundle_manifest.reference)
        config = repository.get(latest["config_id"])
        if (primitive(config["reference"]) != expected_reference
                or mapping["spec"]["reference"] != expected_reference
                or controls["qc_profile"]["reference"] != expected_reference):
            raise ContractError("Retained stage and bundle reference identities differ")
        if report["reference_resource_status"] != "VERIFIED" and report["status"] != report["reference_resource_status"]:
            raise ContractError("Operational reference failure cannot complete successfully")
        expected_id = stable_id(BUNDLE_VERSION, [report["import_id"], repository.get(latest["config_id"]),
                                                latest["code_version"], controls])
        if expected_id != workflow_id:
            raise ContractError("Bundle workflow identity does not bind controls")
        if _operation is None:
            with _bundle_operation(repository, imported, body, reference_store) as operation:
                return _prepared_ledger(repository, workflow_id, reference_store=reference_store, _operation=operation)
        if _operation.body != body:
            raise ContractError("Reference operation differs from retained bundle")
    elif report.get("version") != VERSION or controls.get("adapter_version") != VERSION:
        raise ContractError("Unknown prepared workflow version")
    elif stable_id(VERSION, [report["import_id"], repository.get(latest["config_id"]),
                            latest["code_version"], controls]) != workflow_id:
        raise ContractError("Prepared workflow identity does not bind controls")
    elif reference_store is not None:
        raise ContractError("Embedded workflow has no external bundle selection")
    if (report["workflow_id"] != workflow_id or report["import_id"] != latest["versions"]["import_id"]
            or report["status"] != latest["versions"]["status"]
            or report["enumeration_complete"] != (imported["status"] == "COMPLETE")
            or report["input_count"] != len(imported["entries"])
            or report["output_count"] != len(report["entries"])
            or report["input_count"] != report["output_count"]
            or report["counts"] != dict(Counter(e["status"] for e in report["entries"]))
            or [(e["locator"], e["input_status"], e["context_ids"]) for e in report["entries"]]
               != [(e["locator"], e["status"], list(e["context_ids"])) for e in imported["entries"]]):
        raise ContractError("Workflow ledger does not reconcile with import")
    for item, original in zip(report["entries"], imported["entries"]):
        checked = item.get("reference_validation")
        if bundle_sha is not None:
            allele = _allele(repository, original["allele_id"]) if original["status"] == "ACCEPTED" else None
            if checked is not None and (allele is None or checked != _operation.check(allele)):
                raise ContractError("Batch reference validation cannot be reproduced")
            if checked is not None and checked["status"] != "VALIDATED" and (
                    item["status"] != "REJECTED" or item["qc_result_id"] is not None or item["execution"] is not None
                    or item["reason"] != "REFERENCE_" + checked["reason"]):
                raise ContractError("Bundle reference quarantine bypassed")
            if (item["execution"] is not None or item["qc_result_id"] is not None or item["status"] == "CLASSIFIED") and (
                    checked is None or checked["status"] != "VALIDATED"):
                raise ContractError("Execution and QC require bundle reference validation")
            failure = report["reference_resource_status"]
            if failure != "VERIFIED" and allele is not None and (
                    item["status"] != failure or item["reason"] != "REFERENCE_RESOURCE_" + failure
                    or checked is not None or item["execution"] is not None or item["qc_result_id"] is not None):
                raise ContractError("Operational reference failure acquired scientific work")
            if item["reason"] == "REFERENCE_UNSUPPORTED_SNV_REQUIRED" and (
                    allele is None or len(allele.ref) == len(allele.alt) == 1 or checked is not None
                    or item["status"] != "REVIEW_REQUIRED"):
                raise ContractError("Invalid unsupported-reference disposition")
        elif reference_sha is not None:
            if checked is not None:
                if original["status"] != "ACCEPTED" or checked != _reference_check(repository, original["allele_id"], reference_sha):
                    raise ContractError("Reference validation cannot be reproduced")
                if checked["status"] != "VALIDATED" and (item["status"] != "REJECTED" or item["execution"] is not None
                        or item["qc_result_id"] is not None or item["reason"] != "REFERENCE_" + checked["reason"]):
                    raise ContractError("Reference quarantine bypassed")
            if (item["execution"] is not None or item["status"] == "CLASSIFIED") and (checked is None or checked["status"] != "VALIDATED"):
                raise ContractError("Execution requires reference validation")
        elif checked is not None:
            raise ContractError("Unexpected reference validation")
        if item["status"] not in ("CLASSIFIED", "REVIEW_REQUIRED", "REJECTED", "NOT_CARRIED", "NOT_SELECTED", "FAILED", "CANCELLED"):
            raise ContractError("Unknown workflow disposition")
        if original["status"] != "ACCEPTED" and (item["status"] != original["status"] or item["execution"] is not None):
            raise ContractError("Rejected input acquired a scientific interpretation")
        if item["qc_result_id"] is not None:
            qc = repository.qc_report(item["qc_result_id"])
            if qc["result"]["observation_id"] != original["observation_id"]:
                raise ContractError("Workflow QC observation mismatch")
            if item["status"] == "CLASSIFIED" and qc["result"]["status"] != "ELIGIBLE":
                raise ContractError("Classification cannot bypass QC")
        elif item["status"] == "CLASSIFIED":
            raise ContractError("Classification requires retained QC")
        execution = item["execution"]
        if item["status"] == "CLASSIFIED" and (execution is None or execution["status"] != "COMPLETED"):
            raise ContractError("Classification requires completed execution")
        if execution is not None and execution["status"] == "COMPLETED":
            interpretation = repository.get(execution["interpretation_id"])
            if (interpretation["context_id"] not in item["context_ids"]
                    or interpretation["disposition"] != item["status"]
                    or interpretation["tier"] != execution["tier"]
                    or interpretation["disposition"] != execution["disposition"]):
                raise ContractError("Workflow interpretation context mismatch")
            manifest = repository.get(interpretation["manifest_id"])
            if any(execution[k] not in manifest["input_sha256"] for k in ("review_sha256", "trace_sha256")):
                raise ContractError("Workflow trace link mismatch")
    return freeze(report)
