"""Research-only run ledger exports. Private identifiers omitted by default."""
import csv
import hashlib
import html
import io
import json

from ..errors import ContractError
from ..serialization import canonical_json, freeze, stable_id
from ..storage.records import AcceptedSet


def build_report(repository, *, include_private=False):
    if type(include_private) is not bool:
        raise ContractError("Explicit privacy choice required")
    repository.check_integrity()
    runs = {}
    for (key,) in repository.conn.execute("SELECT id FROM prov_records WHERE kind='manifest' ORDER BY rowid"):
        manifest = repository.get(key)
        versions = manifest["versions"]
        run_id = versions.get("execution_run_id")
        state = versions.get("status")
        if run_id is not None and state in ("RUNNING", "COMPLETED", "FAILED", "CANCELLED"):
            runs.setdefault(run_id, []).append((key, versions))
    rows = []
    for ordinal, run_id in enumerate(sorted(runs), 1):
        records = runs[run_id]
        key, latest = records[-1]
        row = {"record": ordinal, "status": latest["status"], "tier": None,
               "disposition": None, "pending": None, "suppressed": None,
               "unsupported": None, "accepted": None, "reason_codes": [],
               "attempt_count": len({v["attempt_id"] for _, v in records})}
        if latest["status"] == "COMPLETED":
            interpretation = repository.get(latest["interpretation_id"])
            manifest = repository.get(interpretation["manifest_id"])
            for field in ("trace_sha256", "review_sha256"):
                if latest[field] not in manifest["input_sha256"]:
                    raise ContractError("Report artifact not linked to interpretation manifest")
            trace = json.loads(repository.artifact(latest["trace_sha256"]))
            review = json.loads(repository.artifact(latest["review_sha256"]))
            accepted = AcceptedSet(**review["accepted"])
            if (trace["tier"] != interpretation["tier"] or trace["disposition"] != interpretation["disposition"]
                    or trace["accepted_set_id"] != interpretation["accepted_set_id"]
                    or accepted.accepted_set_id != interpretation["accepted_set_id"]
                    or canonical_json(repository.get(accepted.accepted_set_id)) != canonical_json(accepted)
                    or stable_id("review-snapshot-v1", review) != trace["review_snapshot_id"]
                    or trace["context_id"] != interpretation["context_id"]
                    or latest["tier"] != interpretation["tier"]
                    or latest["disposition"] != interpretation["disposition"]
                    or review["accepted"]["context_id"] != interpretation["context_id"]):
                raise ContractError("Report interpretation/trace mismatch")
            row.update(tier=interpretation["tier"], disposition=interpretation["disposition"],
                       reason_codes=trace["reason_codes"], accepted=len(review["accepted"]["assessment_ids"]))
            for field, state in (("pending", "PENDING"), ("suppressed", "SUPPRESSED"), ("unsupported", "UNSUPPORTED")):
                row[field] = sum(a["eligibility"] == state for a in review["assessments"])
        elif latest["status"] == "RUNNING":
            row["reason_codes"] = ["NO_TERMINAL_RECORD"]
        else:
            row["reason_codes"] = [latest["reason"]]
        if include_private:
            row["run_id"] = run_id
            row["manifest_id"] = key
            row["attempt_records"] = [dict(v) for _, v in records]
        rows.append(row)
    counts = {s: sum(r["status"] == s for r in rows) for s in ("RUNNING", "COMPLETED", "FAILED", "CANCELLED")}
    return freeze({"schema_version": "research-report-v1", "research_only": True,
                   "privacy": "local-identifiers-included" if include_private else "identifiers-omitted",
                   "rows": rows, "counts": counts, "input_runs": len(runs), "output_rows": len(rows),
                   "validation": {"count_match": sum(counts.values()) == len(rows),
                                  "storage_integrity": "checked", "clinical_validity": "not_established",
                                  "dataset_overlap": "not_assessed", "sensitivity": "not_assessed"}})


def render(report, format="json"):
    """Return content plus an exact-byte export manifest; no automatic file write."""
    if report.get("schema_version") == "whole-cohort-report-v1":
        from .cohort import render as render_cohort
        return render_cohort(report, format)
    if report.get("schema_version") in ("ranking-report-v1", "combined-report-v1"):
        from .ranking_exports import render_linked
        return render_linked(report, format)
    fields = ("record", "status", "disposition", "tier", "accepted", "pending", "suppressed", "unsupported", "attempt_count")
    if report.get("schema_version") == "prepared-report-v2":
        fields += ("reference_status", "reference_reason", "reference_validator_version",
                   "reference_bundle_sha256", "reference_validation_scope")
    if report.get("schema_version") in ("context-report-v1", "context-report-v2", "context-report-v3"):
        fields = ("record", "record_kind", "input_record", "context_slot") + fields[1:] + ("reason_codes",)
        if report.get("workflow_version") in ("context-workflow-v2", "context-workflow-v3", "context-workflow-v4", "context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
            fields += ("case_proposal_status", "case_criterion", "case_state", "case_strength", "case_review", "case_applied_strength")
        if report.get("workflow_version") in ("context-workflow-v3", "context-workflow-v4", "context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
            fields += ("pp1_proposal_status", "pp1_state", "pp1_strength", "pp1_review", "pp1_applied_strength")
        if report.get("workflow_version") in ("context-workflow-v4", "context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
            from ..case_criteria.prepared_facts import CODES
            fields += tuple(code.lower() + "_" + field for code in CODES
                            for field in ("proposal_status", "state", "strength", "review", "applied_strength"))
    if report.get("workflow_version") in ("context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
        fields += tuple("scn1a_" + f for f in SCN1A_FIELDS)
    if report.get("workflow_version") in ("context-workflow-v6", "context-workflow-v7"):
        fields += ("pah_status", "pah_joint_use_status")
        fields += tuple("pah_" + code + "_" + field for code in ("pm3", "pp4")
                        for field in ("status", "proposed_strength", "applied_strength", "occurrence_points"))
        if report.get("schema_version") in ("context-report-v2", "context-report-v3"):
            fields += tuple(PAH_REFERENCE_DISCLOSURE)
    if report.get("schema_version") == "context-report-v3":
        fields += ("reference_status", "reference_reason", "reference_validator_version",
                   "reference_bundle_sha256", "reference_resource_status", "reference_validation_scope")
    if format == "json":
        body = canonical_json(report)
    elif format == "tsv":
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(fields)
        for row in report["rows"]:
            values = ["" if row[f] is None else str(row[f]) for f in fields]
            writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) or v.startswith(("\t", "\r", "\n")) else v for v in values])
        body = stream.getvalue()
    elif format == "html":
        body = '<!doctype html><html><head><meta charset="utf-8"><title>Research report</title></head><body><h1>Research only</h1><table><thead><tr>'
        body += "".join("<th>" + html.escape(f) + "</th>" for f in fields) + "</tr></thead><tbody>"
        for row in report["rows"]:
            body += "<tr>" + "".join("<td>" + html.escape("" if row[f] is None else str(row[f])) + "</td>" for f in fields) + "</tr>"
        body += "</tbody></table></body></html>"
    else:
        raise ContractError("Unsupported report format")
    data = body.encode("utf-8")
    return data, freeze({"format": format, "sha256": hashlib.sha256(data).hexdigest(),
                         "bytes": len(data), "rows": report["output_rows"],
                         "report_sha256": hashlib.sha256(canonical_json(report).encode("utf-8")).hexdigest()})


SCN1A_FIELDS = ("status", "criterion", "aggregate_quarter_points", "proposed_strength",
                "applied_strength", "counted_events", "declared_event_groups", "scientific_acceptance",
                "internal_policy_sha256", "policy_authority", "policy_direction", "vcep_adoption")

# Fixed scope of the explicitly selected, frozen PAH policy; no reference lookup
# or transcript/genomic equivalence is inferred by exporting these disclosures.
PAH_REFERENCE_DISCLOSURE = freeze(dict(
    pah_reference_mapping_validated=False, pah_reference_status="UNVALIDATED",
    pah_project_transcript="NM_000277.3",
    pah_transcript_authority="PROJECT_RESTRICTION_NOT_VCEP_MANDATE"))


def build_context_report(repository, workflow_id, *, include_private=False, reference_store=None):
    """One parent row per input plus one child row per context occurrence."""
    from ..execution.contexts import context_ledger
    if type(include_private) is not bool:
        raise ContractError("Explicit privacy choice required")
    repository.check_integrity()
    ledger = context_ledger(repository, workflow_id, reference_store=reference_store)
    executions = {r["run_id"]: r for r in build_report(repository, include_private=True)["rows"]}
    rows = []
    for index, parent in enumerate(ledger["parents"], 1):
        base = dict(tier=None, accepted=None, pending=None, suppressed=None, unsupported=None,
                    attempt_count=None, input_record=index)
        if ledger["version"] == "context-workflow-v7":
            base.update(reference_status="NOT_EVALUATED", reference_reason=None, reference_validator_version=None,
                reference_bundle_sha256=ledger["reference_bundle_sha256"],
                reference_resource_status=ledger["reference_resource_status"], reference_validation_scope="GENOMIC_REF_ONLY")
        if ledger["version"] in ("context-workflow-v2", "context-workflow-v3", "context-workflow-v4", "context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
            base.update(case_proposal_status=None, case_criterion=None, case_state=None,
                        case_strength=None, case_review=None, case_applied_strength=None)
        if ledger["version"] in ("context-workflow-v3", "context-workflow-v4", "context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
            base.update(pp1_proposal_status=None, pp1_state=None, pp1_strength=None,
                        pp1_review=None, pp1_applied_strength=None)
        if ledger["version"] in ("context-workflow-v4", "context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
            from ..case_criteria.prepared_facts import CODES
            base.update({code.lower() + "_" + field: None for code in CODES
                         for field in ("proposal_status", "state", "strength", "review", "applied_strength")})
        if ledger["version"] in ("context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
            base.update({"scn1a_" + f: None for f in SCN1A_FIELDS})
        if ledger["version"] in ("context-workflow-v6", "context-workflow-v7"):
            base.update(pah_status=None, pah_joint_use_status=None)
            base.update({field: None for field in PAH_REFERENCE_DISCLOSURE})
            base.update({"pah_" + code + "_" + field: None for code in ("pm3", "pp4")
                         for field in ("status", "proposed_strength", "applied_strength", "occurrence_points")})
        row = dict(base, record=len(rows) + 1, record_kind="input", context_slot=None,
                   status=parent["status"], disposition=parent["disposition"],
                   reason_codes=parent["reason_codes"])
        if include_private:
            row.update(input_id=parent["input_id"], locator=parent["locator"])
        rows.append(row)
        for child in parent["children"]:
            row = dict(base, record=len(rows) + 1, record_kind="context", context_slot=child["slot_index"],
                       status=child["status"], disposition=child["status"], reason_codes=child["reason_codes"])
            if ledger["version"] == "context-workflow-v7":
                check = child["reference_validation"]
                if check:
                    row.update(reference_status=check["status"], reference_reason=check["reason"],
                               reference_validator_version=check["validator_version"])
            if ledger["version"] in ("context-workflow-v2", "context-workflow-v3", "context-workflow-v4", "context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
                row["case_proposal_status"] = "NOT_RUN" if child["case_requested"] else "NOT_REQUESTED"
            if ledger["version"] in ("context-workflow-v3", "context-workflow-v4", "context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
                row["pp1_proposal_status"] = "NOT_RUN" if child["pp1_requested"] else "NOT_REQUESTED"
            if ledger["version"] in ("context-workflow-v4", "context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
                for code in CODES:
                    prefix = code.lower() + "_"
                    row[prefix + "proposal_status"] = "NOT_RUN" if code in child["prepared_requested"] else "NOT_REQUESTED"
                    proposal = child.get("prepared_proposals", {}).get(code)
                    if proposal:
                        for target, source in (("proposal_status", "status"), ("state", "state"),
                                               ("strength", "proposed_strength"), ("review", "review"),
                                               ("applied_strength", "applied_strength")):
                            row[prefix + target] = proposal.get(source)
                if include_private:
                    row["prepared_proposals"] = child.get("prepared_proposals", {})
            if ledger["version"] in ("context-workflow-v5", "context-workflow-v6", "context-workflow-v7"):
                row["scn1a_status"] = "NOT_RUN" if child["scn1a_requested"] else "NOT_REQUESTED"
                if child.get("scn1a_candidate"):
                    row.update({"scn1a_" + f: child["scn1a_candidate"].get(f) for f in SCN1A_FIELDS})
                    if include_private:
                        row["scn1a_candidate"] = child["scn1a_candidate"]
            if ledger["version"] in ("context-workflow-v6", "context-workflow-v7"):
                row["pah_status"] = "NOT_RUN" if child["pah_requested"] else "NOT_REQUESTED"
                if child["pah_requested"]:
                    row.update(PAH_REFERENCE_DISCLOSURE)
                candidate = child.get("pah_candidate")
                if candidate:
                    row.update(pah_status=candidate["status"], pah_joint_use_status=candidate["joint_use_status"])
                    for code in ("PM3", "PP4"):
                        proposal = candidate["proposals"].get(code)
                        prefix = "pah_" + code.lower() + "_"
                        row[prefix + "status"] = proposal["status"] if proposal else "NOT_REQUESTED"
                        if proposal:
                            for field in ("proposed_strength", "applied_strength", "occurrence_points"):
                                row[prefix + field] = proposal[field]
                    if include_private:
                        row["pah_candidate"] = candidate
            if child["execution"]:
                execution = executions[child["execution"]["execution_run_id"]]
                for field in ("tier", "accepted", "pending", "suppressed", "unsupported", "attempt_count"):
                    row[field] = execution[field]
            if include_private:
                row.update(child_id=child["child_id"], context_id=child["context_id"],
                           requested_context=child["requested_context"], execution=child["execution"])
            if child.get("case_proposal"):
                proposal = child["case_proposal"]
                for target, source in (("case_proposal_status", "status"), ("case_criterion", "criterion"),
                                       ("case_state", "state"), ("case_strength", "proposed_strength"),
                                       ("case_review", "review"), ("case_applied_strength", "applied_strength")):
                    row[target] = proposal.get(source)
                if include_private:
                    row["case_proposal"] = proposal
            if child.get("pp1_proposal"):
                proposal = child["pp1_proposal"]
                for target, source in (("pp1_proposal_status", "status"), ("pp1_state", "state"),
                                       ("pp1_strength", "proposed_strength"), ("pp1_review", "review"),
                                       ("pp1_applied_strength", "applied_strength")):
                    row[target] = proposal.get(source)
                if include_private:
                    row["pp1_proposal"] = proposal
            rows.append(row)
    return freeze(dict(schema_version="context-report-v3" if ledger["version"] == "context-workflow-v7" else "context-report-v2" if ledger["version"] in ("context-workflow-v6", "context-workflow-v7") else "context-report-v1", research_only=True,
                       workflow_version=ledger["version"],
                       privacy="local-identifiers-included" if include_private else "identifiers-omitted",
                       status=ledger["status"], enumeration_complete=ledger["enumeration_complete"],
                       input_count=ledger["input_count"], context_count=ledger["context_count"],
                       input_counts=ledger["input_counts"], context_counts=ledger["context_counts"],
                       output_rows=len(rows), rows=rows,
                       validation={"count_match": len(rows) == ledger["input_count"] + ledger["context_count"],
                                   "clinical_validity": "not_established"}))


def build_prepared_report(repository, workflow_id, *, include_private=False, reference_store=None):
    """One output row for every enumerated import disposition, not just executions."""
    from ..execution.prepared import prepared_ledger
    if type(include_private) is not bool:
        raise ContractError("Explicit privacy choice required")
    repository.check_integrity()
    ledger = prepared_ledger(repository, workflow_id, reference_store=reference_store)
    rows = []
    for ordinal, entry in enumerate(ledger["entries"], 1):
        execution = entry["execution"]
        row = {"record": ordinal, "status": entry["status"], "input_status": entry["input_status"],
               "disposition": entry["status"], "tier": None, "accepted": None,
               "pending": None, "suppressed": None, "unsupported": None, "attempt_count": None,
               "reason_codes": [entry["reason"]] if entry["reason"] else []}
        if "reference_validation" in entry:
            check = entry["reference_validation"]
            row["reference_validation"] = {"status": check["status"], "reason": check["reason"]} if check else {"status": "NOT_EVALUATED", "reason": None}
            if ledger["version"] == "prepared-workflow-v2":
                row["reference_validation"]["validator_version"] = check["validator_version"] if check else None
        if ledger["version"] == "prepared-workflow-v2":
            check = entry.get("reference_validation")
            row.update(reference_status=check["status"] if check else "NOT_EVALUATED",
                       reference_reason=check["reason"] if check else None,
                       reference_validator_version=check["validator_version"] if check else None,
                       reference_bundle_sha256=ledger["reference_bundle_sha256"],
                       reference_validation_scope="GENOMIC_REF_ONLY")
        if execution is not None and execution["status"] == "COMPLETED":
            interpretation = repository.get(execution["interpretation_id"])
            trace = json.loads(repository.artifact(execution["trace_sha256"]))
            review = json.loads(repository.artifact(execution["review_sha256"]))
            accepted = AcceptedSet(**review["accepted"])
            if (trace["tier"] != interpretation["tier"] or trace["disposition"] != interpretation["disposition"]
                    or stable_id("review-snapshot-v1", review) != trace["review_snapshot_id"]
                    or accepted.accepted_set_id != interpretation["accepted_set_id"]
                    or canonical_json(repository.get(accepted.accepted_set_id)) != canonical_json(accepted)):
                raise ContractError("Prepared report decision trace mismatch")
            row["tier"] = interpretation["tier"]
            row["reason_codes"] += trace["reason_codes"]
            row["accepted"] = len(accepted.assessment_ids)
            for field, state in (("pending", "PENDING"), ("suppressed", "SUPPRESSED"), ("unsupported", "UNSUPPORTED")):
                row[field] = sum(a["eligibility"] == state for a in review["assessments"])
        if include_private:
            row["audit"] = dict(entry)
        rows.append(row)
    payload = {"schema_version": "prepared-report-v2" if ledger["version"] == "prepared-workflow-v2" else "prepared-report-v1", "research_only": True,
               "privacy": "local-identifiers-included" if include_private else "identifiers-omitted",
               "workflow_status": ledger["status"], "enumeration_complete": ledger["enumeration_complete"],
               "rows": rows, "counts": ledger["counts"],
               "input_count": ledger["input_count"], "output_rows": len(rows),
               "unused_control_count": len(ledger["unused_controls"]),
               "validation": {"count_match": len(rows) == ledger["input_count"],
                              "clinical_validity": "not_established"}}
    if ledger["version"] == "prepared-workflow-v2":
        payload.update(reference_bundle_sha256=ledger["reference_bundle_sha256"],
                       reference_resource_status=ledger["reference_resource_status"],
                       reference_validation_scope="GENOMIC_REF_ONLY")
    if include_private:
        payload.update(workflow_id=workflow_id, import_id=ledger["import_id"])
    return freeze(payload)
