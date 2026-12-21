"""Opt-in bounded multi-context execution; no cross-context scientific merging."""
from collections import Counter
from contextlib import ExitStack
from dataclasses import replace
import json
from uuid import uuid4

from ..errors import ContractError
from ..models import (SourceRecord, InterpretationContext, RunManifest, Eligibility,
                      AssessmentState, Strength, ReviewStatus, strings, text)
from ..ingest import ingest_file
from ..evidence.supplied import adapt_supplied
from ..evidence import harmonize
from ..policies import PolicyRegistry, legacy_combiner_capabilities
from ..qc import QCMeasurements, RefSeqQCProfile
from ..serialization import canonical_json, freeze, stable_id, primitive
from ..reference_bundles import resolve_bundle, parse_manifest
from .prepared import _bundle_operation, _allele
from ..storage import StorageError
from . import code_digest, execute, unterminated_attempts

VERSION = "context-workflow-v1"
CASE_VERSION = "context-workflow-v2"
PP1_VERSION = "context-workflow-v3"
PREPARED_VERSION = "context-workflow-v4"
SCN1A_VERSION = "context-workflow-v5"
PAH_VERSION = "context-workflow-v6"
PAH_REFERENCE_VERSION = "context-workflow-v7"
LIMITS = {"contexts_per_input": 64, "total_contexts": 4096, "criteria_per_context": 28,
          "dependency_pairs_per_context": 378, "controls_bytes": 1024 * 1024}


def _parents(imported):
    parents = []
    for index, entry in enumerate(imported["entries"]):
        identity = stable_id("context-input-v1", [imported["import_id"], index])
        children = [dict(slot, child_id=stable_id("context-child-v1", [identity, slot["slot_index"]]),
                         status="PENDING", qc_result_id=None, execution=None)
                    for slot in entry["context_slots"]]
        parents.append(dict(input_id=identity, locator=entry["locator"], input_status=entry["status"],
                            source_id=entry["source_id"], observation_id=entry["observation_id"],
                            allele_id=entry["allele_id"],
                            context_enumeration_complete=entry["context_enumeration_complete"],
                            children=children))
    return parents


def _summarize(parents, imported):
    children = [c for p in parents for c in p["children"]]
    for parent in parents:
        states = [c["status"] for c in parent["children"]]
        parent["status"] = next((s for s in ("PENDING", "FAILED", "CANCELLED") if s in states), "COMPLETED")
        parent["disposition"] = (parent["input_status"] if parent["input_status"] != "ACCEPTED" else
            "ALL_CONTEXTS_CLASSIFIED" if states and parent["context_enumeration_complete"]
            and all(s == "CLASSIFIED" for s in states) else "REVIEW_REQUIRED")
        parent["reason_codes"] = (["INGESTION_" + parent["input_status"]] if parent["input_status"] != "ACCEPTED" else
            (["CONTEXT_ENUMERATION_INCOMPLETE"] if not parent["context_enumeration_complete"] else []) +
            (["CONTEXT_REVIEW_REQUIRED"] if parent["disposition"] == "REVIEW_REQUIRED" else []))
    statuses = [p["status"] for p in parents]
    state = next((s for s in ("PENDING", "FAILED", "CANCELLED") if s in statuses), "COMPLETED")
    if imported["status"] != "COMPLETE":
        state = "FAILED"
    return dict(status=state, enumeration_complete=imported["status"] == "COMPLETE",
                input_count=len(parents), parent_count=len(parents), context_count=len(children),
                child_count=len(children), input_counts=dict(Counter(p["disposition"] for p in parents)),
                context_counts=dict(Counter(c["status"] for c in children)))


def _controls(repository, imported, rows, *, case_proposals: bool = False, pp1_proposals: bool = False,
              prepared_proposals: bool = False, scn1a_candidates: bool = False, pah_candidates: bool = False):
    if type(rows) is not dict:
        raise ContractError("Locator-keyed controls required")
    entries = {e["locator"]: e for e in imported["entries"]}
    if set(rows) - set(entries):
        raise ContractError("Unused input controls")
    for locator, control in rows.items():
        entry = entries[locator]
        if (entry["status"] != "ACCEPTED" or type(control) is not dict
                or set(control) != {"qc", "contexts"} or type(control["qc"]) is not dict
                or type(control["contexts"]) is not dict):
            raise ContractError("Explicit QC and per-slot controls required for accepted input")
        valid = {str(s["slot_index"]) for s in entry["context_slots"] if s["context_id"]}
        if set(control["contexts"]) - valid:
            raise ContractError("Unused context controls")
        source = repository.get(entry["source_id"])
        codes = set(source["original"]["evidence_states"])
        if (set(source["original"]["supplied_weights"]) - codes
                or {"PM2", "PM2_Supporting"} <= codes):
            raise ContractError("Unbound source weight or ambiguous source alias")
        for binding in control["contexts"].values():
            required = {"criteria", "fact_groups", "decisions", "independence"}
            allowed = required | ({"de_novo"} if case_proposals else set())
            if pp1_proposals:
                allowed.add("pp1")
            if prepared_proposals:
                allowed.add("prepared_criteria")
            if scn1a_candidates:
                allowed.add("scn1a_candidate")
            if pah_candidates:
                allowed.add("pah_candidate")
            if type(binding) is not dict or not required <= set(binding) or set(binding) - allowed:
                raise ContractError("Explicit context evidence binding required")
            if "scn1a_candidate" in binding:
                from .scn1a_candidates import parse_request as parse_scn1a
                parse_scn1a(binding["scn1a_candidate"])
            if "pah_candidate" in binding:
                from .pah_candidates import parse_request as parse_pah
                parse_pah(binding["pah_candidate"])
            if "de_novo" in binding:
                from .case_proposals import parse_request
                parse_request(binding["de_novo"])
            if "pp1" in binding:
                from .pp1_proposals import parse_request as parse_pp1
                parse_pp1(binding["pp1"])
            if "prepared_criteria" in binding:
                from .prepared_proposals import parse_bindings
                parse_bindings(binding["prepared_criteria"])
            selected = strings(binding["criteria"], "criteria")
            if len(selected) > LIMITS["criteria_per_context"] or set(selected) - codes:
                raise ContractError("Unknown source claim binding")
            if type(binding["fact_groups"]) is not dict or type(binding["decisions"]) is not dict:
                raise ContractError("Structured facts and review required")
            # Aliases are adapted only after selection; their controls use canonical codes.
            canonical = {"PM2" if c == "PM2_Supporting" else c for c in selected}
            if set(binding["fact_groups"]) != canonical or set(binding["decisions"]) - canonical:
                raise ContractError("Fact and decision bindings must match selected claims")
            for group in binding["fact_groups"].values():
                text(group, "observation identity")
            pairs = binding["independence"]
            if type(pairs) is not list or len(pairs) > LIMITS["dependency_pairs_per_context"]:
                raise ContractError("Bounded independence review list required")
            seen = set()
            for pair in pairs:
                if type(pair) is not dict or set(pair) != {"left", "right", "reviewer_id", "rationale"}:
                    raise ContractError("Reviewed independence assertion required")
                for field in pair:
                    text(pair[field], field)
                key = tuple(sorted((pair["left"], pair["right"])))
                if (key in seen or key[0] == key[1]
                        or not set(key) <= set(binding["fact_groups"].values())):
                    raise ContractError("Duplicate, contradictory or unbound independence assertion")
                seen.add(key)


def _prepare(repository, entry, child, control, control_sha, config, profiles, qc_profile):
    binding = control["contexts"][str(child["slot_index"])]
    source = SourceRecord(**repository.get(entry["source_id"]))
    context = InterpretationContext(**repository.get(child["context_id"]))
    observation = repository.get(entry["observation_id"])
    raw = control["qc"]
    if set(raw) - {"alternate_count", "callable_locus", "depth", "genotype_quality", "filter_pass"}:
        raise ContractError("Unknown QC fields")
    if raw.get("alternate_count") != observation["measurements"]["input_context"].get("alternate_count", 1):
        raise ContractError("QC ALT cardinality mismatch")
    measurements = QCMeasurements(entry["observation_id"], raw["alternate_count"],
        raw.get("callable_locus"), raw.get("depth"), raw.get("genotype_quality"), raw.get("filter_pass"), (control_sha,))
    qc_id = repository.assess_qc(entry["observation_id"], qc_profile, measurements)
    qc = repository.qc_report(qc_id)
    selected = set(binding["criteria"])
    payload = {"original_source_id": source.record_id, "binding": binding,
               "child_id": child["child_id"], "context_id": context.context_id,
               "evidence_states": {c: v for c, v in source.original["evidence_states"].items() if c in selected},
               "supplied_weights": {c: v for c, v in source.original["supplied_weights"].items() if c in selected}}
    bound = SourceRecord(control_sha, child["child_id"], source.alternate_index, payload)
    repository.put(bound)
    facts, proposals, heads = adapt_supplied(context, bound, source, profiles, config.selected_policies,
                                             binding["fact_groups"], binding["decisions"])
    pairs = {frozenset((p["left"], p["right"])) for p in binding["independence"]}
    active = [a for a in heads if a.state == AssessmentState.MET and a.review != ReviewStatus.REJECTED]
    dependent = set()
    for i, left in enumerate(active):
        for right in active[i + 1:]:
            groups = frozenset((binding["fact_groups"][left.criterion], binding["fact_groups"][right.criterion]))
            if len(groups) < 2 or groups not in pairs:
                dependent.update((left.assessment_id, right.assessment_id))
    reasons = []
    if qc["result"]["status"] != "ELIGIBLE":
        reasons.append("QC_" + qc["result"]["status"])
    if dependent:
        reasons.append("EVIDENCE_DEPENDENCY_UNRESOLVED")
    for model in (*facts, *proposals, *heads):
        repository.put(model)
    gated = []
    for head in heads:
        blockers = reasons if qc["result"]["status"] != "ELIGIBLE" else (
            ["EVIDENCE_DEPENDENCY_UNRESOLVED"] if head.assessment_id in dependent else [])
        if blockers:
            head = replace(head, assessment_id=stable_id("context-blocked-v1", [head, qc_id, blockers]),
                           parent_id=head.assessment_id, eligibility=Eligibility.SUPPRESSED,
                           applied_strength=Strength.NONE, reason_codes=tuple(sorted(set(head.reason_codes + tuple(blockers)))))
            repository.put(head)
        gated.append(head)
    bundle = harmonize(context, tuple(gated), facts, PolicyRegistry(tuple(profiles)),
                       config.selected_policies, legacy_combiner_capabilities())
    if any(a.state == AssessmentState.MET and a.eligibility in (Eligibility.PENDING, Eligibility.UNSUPPORTED)
           for a in bundle.assessments):
        reasons.append("EVIDENCE_REVIEW_PENDING")
    return qc_id, gated, reasons


def run_contexts(repository, path, spec, config, profiles, qc_profile, rows, cancelled=None,
                 *, version: str = VERSION, allow_synthetic_case_profiles: bool = False,
                 retained_pah_dependencies=None, reference_bundle=None, reference_store=None):
    """v7 explicitly selects a bundle; previous context contracts remain available."""
    if version != PAH_REFERENCE_VERSION:
        if reference_bundle is not None or reference_store is not None:
            raise ContractError("Reference bundle requires explicit context workflow v7")
        return _run_contexts(repository, path, spec, config, profiles, qc_profile, rows, cancelled,
            version=version, allow_synthetic_case_profiles=allow_synthetic_case_profiles,
            retained_pah_dependencies=retained_pah_dependencies)
    if (repository.conn.in_transaction or reference_bundle is None or reference_store is None
            or not isinstance(qc_profile, RefSeqQCProfile) or spec.max_records > 64
            or spec.reference != config.reference or spec.reference != qc_profile.reference
            or (cancelled is not None and not callable(cancelled))):
        raise ContractError("v7 requires bounded input, explicit RefSeq QC, bundle/store and own transaction")
    resolved = resolve_bundle(reference_store, reference_bundle)
    _check_reference_manifest(resolved.manifest, spec.reference)
    cancellation = [False]
    def check_cancelled():
        value = cancelled() if cancelled is not None else False
        if type(value) is not bool:
            raise ContractError("Cancellation must return a Boolean")
        cancellation[0] = cancellation[0] or value
        return cancellation[0]
    check_cancelled()
    imported = ingest_file(repository, path, spec, context_accounting=True)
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
        return _run_contexts(repository, path, spec, config, profiles, qc_profile, rows, check_cancelled,
            version=version, allow_synthetic_case_profiles=allow_synthetic_case_profiles,
            retained_pah_dependencies=retained_pah_dependencies, _imported=imported,
            _bundle_body=resolved.manifest.body, _operation=operation,
            _resource_failure=failure, _reference_store=reference_store)


def _check_reference_manifest(manifest, reference):
    if (manifest.reference != reference or json.loads(manifest.body)["transcript"] != "NM_000277.3"
            or manifest.contig != "NC_000012.12"):
        raise ContractError("PAH reference bundle requires exact primary chr12 and NM_000277.3")


def _pah_context(context):
    return all(context[k] == value for k, value in dict(gene="PAH", transcript="NM_000277",
        transcript_version="3", disease="MONDO:0009861", inheritance="AR", mechanism="LOF",
        scope_kind="case").items())


def _run_contexts(repository, path, spec, config, profiles, qc_profile, rows, cancelled=None,
                 *, version: str = VERSION, allow_synthetic_case_profiles: bool = False,
                 retained_pah_dependencies=None, _imported=None, _bundle_body=None,
                 _operation=None, _resource_failure=None, _reference_store=None):
    """Explicit per-context supplied claims; append-only local execution."""
    if repository.conn.in_transaction:
        raise ContractError("Workflow owns transaction boundaries")
    if (version not in (VERSION, CASE_VERSION, PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) or type(allow_synthetic_case_profiles) is not bool
            or (version == VERSION and allow_synthetic_case_profiles)):
        raise ContractError("Explicit supported workflow version and synthetic-test choices required")
    if spec.reference != config.reference or spec.reference != qc_profile.reference:
        raise ContractError("Reference mismatch")
    if {p.ref for p in profiles} != set(config.selected_policies):
        raise ContractError("Selected profile mismatch")
    PolicyRegistry(tuple(profiles))
    controls = dict(version=version, limits=LIMITS, rows=rows, profiles=profiles, qc_profile=qc_profile)
    if version == PAH_REFERENCE_VERSION:
        controls["reference_bundle_sha256"] = parse_manifest(_bundle_body).bundle_id
    body = canonical_json(controls).encode("utf-8")
    if len(body) > LIMITS["controls_bytes"]:
        raise ContractError("Controls size limit exceeded")
    imported = _imported if _imported is not None else ingest_file(repository, path, spec, context_accounting=True)
    parents = _parents(imported)
    if sum(len(p["children"]) for p in parents) > LIMITS["total_contexts"]:
        raise ContractError("Total context limit exceeded; no execution performed")
    _controls(repository, imported, rows, case_proposals=version in (CASE_VERSION, PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION),
              pp1_proposals=version in (PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION), prepared_proposals=version in (PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION),
              scn1a_candidates=version in (SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION), pah_candidates=version in (PAH_VERSION, PAH_REFERENCE_VERSION))
    dependencies = None
    pp1_dependencies = None
    prepared_dependencies = None
    scn1a_dependencies = None
    pah_dependencies = None
    if retained_pah_dependencies is not None and version not in (PAH_VERSION, PAH_REFERENCE_VERSION):
        raise ContractError("PAH dependencies require v6")
    if version in (CASE_VERSION, PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION):
        from .case_proposals import dependency_snapshot
        dependencies = dependency_snapshot(repository, rows)
        controls.update(family_dependencies=dependencies,
                        allow_synthetic_case_profiles=allow_synthetic_case_profiles)
        if version in (PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION):
            from .pp1_proposals import dependency_snapshot as pp1_snapshot
            pp1_dependencies = pp1_snapshot(repository, rows)
            controls["pp1_dependencies"] = pp1_dependencies
        if version in (PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION):
            from .prepared_proposals import dependency_snapshot as prepared_snapshot
            prepared_dependencies = prepared_snapshot(repository, rows)
            controls["prepared_dependencies"] = prepared_dependencies
        if version in (SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION):
            from .scn1a_candidates import dependency_snapshot as scn1a_snapshot
            with repository.atomic():
                scn1a_dependencies = scn1a_snapshot(repository, rows)
            controls["scn1a_dependencies"] = scn1a_dependencies
        if version in (PAH_VERSION, PAH_REFERENCE_VERSION):
            from .pah_candidates import dependency_snapshot as pah_snapshot
            with repository.atomic():
                pah_dependencies = pah_snapshot(repository, rows, retained_pah_dependencies)
            controls["pah_dependencies"] = pah_dependencies
        body = canonical_json(controls).encode("utf-8")
        if len(body) > LIMITS["controls_bytes"]:
            raise ContractError("Family controls exceed retained control limit")
    code = code_digest()
    workflow_id = stable_id(version, [imported["import_id"], config, code, json.loads(body)])
    previous = []
    for (key,) in repository.conn.execute("SELECT id FROM prov_records WHERE kind='manifest' ORDER BY rowid"):
        versions = repository.get(key)["versions"]
        if versions.get("context_workflow_id") == workflow_id:
            previous.append(versions)
    if previous and previous[-1]["status"] == "COMPLETED":
        if _resource_failure is not None:
            raise ContractError("Reference operation failed; explicit retry required")
        if replay_contexts(repository, workflow_id, reference_store=_reference_store)["status"] != "MATCH":
            raise ContractError("Completed context workflow failed replay")
        return _context_ledger(repository, workflow_id, reference_store=_reference_store, _operation=_operation)
    with repository.atomic():
        for profile in profiles:
            repository.put(profile)
        repository.put(config)
        control_sha = repository.add_artifact(body)
        inventory_sha = repository.add_artifact(canonical_json(parents).encode("utf-8"))
        artifacts = tuple(imported[k] for k in ("input_sha256", "mapping_sha256", "report_sha256")) + (control_sha, inventory_sha)
        if _bundle_body is not None:
            artifacts += (repository.add_artifact(_bundle_body),)
        if dependencies:
            artifacts += tuple(sha for sha in dependencies["artifacts"] if sha not in artifacts)
        if pp1_dependencies:
            artifacts += tuple(sha for sha in pp1_dependencies["artifacts"] if sha not in artifacts)
        if prepared_dependencies:
            artifacts += tuple(sha for sha in prepared_dependencies["artifacts"] if sha not in artifacts)
        if scn1a_dependencies:
            artifacts += tuple(sha for sha in scn1a_dependencies["artifacts"] if sha not in artifacts)
        if pah_dependencies:
            artifacts += tuple(sha for sha in pah_dependencies["artifacts"] if sha not in artifacts)
        base = dict(context_workflow_id=workflow_id, import_id=imported["import_id"], attempt_id=uuid4().hex,
                    recovery_of_attempt_ids=unterminated_attempts(previous))
        repository.put(RunManifest(config.config_id, code, artifacts, config.selected_policies, dict(base, status="RUNNING")))
    repeated = Counter(c["context_id"] for p in parents for c in p["children"] if c["context_id"])
    interrupted = False
    for parent, entry in zip(parents, imported["entries"]):
        control = rows.get(entry["locator"])
        covered = {c for b in control["contexts"].values() for c in b["criteria"]} if control else set()
        unbound = (set(repository.get(entry["source_id"])["original"]["evidence_states"]) - covered
                   if entry["source_id"] else set())
        for child in parent["children"]:
            child.update(status="REVIEW_REQUIRED", reason_codes=[])
            if version == PAH_REFERENCE_VERSION:
                child["reference_validation"] = None
            if version in (CASE_VERSION, PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION):
                binding = control["contexts"].get(str(child["slot_index"]), {}) if control else {}
                child["case_requested"] = "de_novo" in binding
                if version in (PAH_VERSION, PAH_REFERENCE_VERSION):
                    child["pah_requested"] = "pah_candidate" in binding
                if version in (SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION):
                    child["scn1a_requested"] = "scn1a_candidate" in binding
                if version in (PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION):
                    child["pp1_requested"] = "pp1" in binding
                if version in (PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION):
                    child["prepared_requested"] = sorted(binding.get("prepared_criteria", {}))
            try:
                if _resource_failure is not None:
                    child.update(status=_resource_failure, reason_codes=["REFERENCE_RESOURCE_" + _resource_failure])
                    continue
                if interrupted or (cancelled is not None and cancelled()):
                    raise KeyboardInterrupt()
                if child["context_id"] is None:
                    child["reason_codes"] = ["CONTEXT_UNRESOLVED"]
                    continue
                if repeated[child["context_id"]] > 1:
                    child["reason_codes"] = ["CONTEXT_RECONCILIATION_REQUIRED"]
                    continue
                context = repository.get(child["context_id"])
                if version == PAH_REFERENCE_VERSION:
                    if not _pah_context(context) or not child["pah_requested"]:
                        child["reason_codes"] = ["PAH_CONTEXT_OR_CANDIDATE_REQUIRED"]
                        continue
                    checked = _operation.check(_allele(repository, entry["allele_id"]))
                    if checked is None:
                        child["reason_codes"] = ["REFERENCE_UNSUPPORTED_SNV_REQUIRED"]
                        continue
                    child["reference_validation"] = checked
                    if checked["status"] != "VALIDATED":
                        child.update(status="REJECTED", reason_codes=["REFERENCE_" + checked["reason"]])
                        continue
                if context["scope_kind"] == "cohort" and not (
                        (version in (PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) and "PS4" in child["prepared_requested"])
                        or child.get("scn1a_requested", False)
                        or (control is not None and control["contexts"].get(str(child["slot_index"]), {})
                            .get("de_novo", {}).get("version") == "guarded-de-novo-scoped-v2")):
                    child["reason_codes"] = ["COHORT_MEMBERSHIP_REVIEW_REQUIRED"]
                    continue
                if control is None or str(child["slot_index"]) not in control["contexts"]:
                    child["reason_codes"] = ["EVIDENCE_BINDING_MISSING"]
                    continue
                with repository.atomic():
                    qc_id, heads, reasons = _prepare(repository, entry, child, control, control_sha,
                                                       config, profiles, qc_profile)
                    case_request = control["contexts"][str(child["slot_index"])].get("de_novo")
                    proposal = None
                    if case_request is not None:
                        from .case_proposals import generate, gate_supplied
                        proposal = generate(repository, InterpretationContext(**context), entry["observation_id"],
                                            qc_id, case_request, allow_synthetic=allow_synthetic_case_profiles)
                        heads = gate_supplied(repository, heads, proposal)
                        reasons.append("DE_NOVO_REVIEW_REQUIRED")
                        reasons.extend(proposal["reason_codes"])
                    pp1_request = control["contexts"][str(child["slot_index"])].get("pp1")
                    pp1_proposal = None
                    if pp1_request is not None:
                        from .pp1_proposals import generate as generate_pp1, gate_supplied as gate_pp1
                        pp1_proposal = generate_pp1(repository, InterpretationContext(**context), entry["observation_id"],
                                                   qc_id, pp1_request, allow_synthetic=allow_synthetic_case_profiles)
                        heads = gate_pp1(repository, heads, pp1_proposal)
                        reasons.append("PP1_REVIEW_REQUIRED")
                        reasons.extend(pp1_proposal["reason_codes"])
                    prepared_proposals = {}
                    requested = control["contexts"][str(child["slot_index"])].get("prepared_criteria", {})
                    if requested:
                        from .prepared_proposals import generate as generate_prepared, gate_supplied as gate_prepared
                        for criterion in sorted(requested):
                            generated = generate_prepared(repository, InterpretationContext(**context), entry["observation_id"],
                                qc_id, criterion, requested[criterion], allow_synthetic=allow_synthetic_case_profiles)
                            prepared_proposals[criterion] = generated
                            reasons.append(criterion + "_REVIEW_REQUIRED")
                            reasons.extend(generated["reason_codes"])
                        heads = gate_prepared(repository, heads, prepared_proposals)
                    scn1a_candidate = None
                    scn1a_request = control["contexts"][str(child["slot_index"])].get("scn1a_candidate")
                    if scn1a_request is not None:
                        from .scn1a_candidates import generate as generate_scn1a
                        from .prepared_proposals import gate_supplied as gate_case
                        scn1a_candidate = generate_scn1a(repository, InterpretationContext(**context),
                            entry["observation_id"], qc_id, scn1a_request)
                        heads = gate_case(repository, heads, {"scn1a_candidate": scn1a_candidate})
                        reasons.append("SCN1A_SCIENTIFIC_ACCEPTANCE_PENDING")
                        reasons.extend(scn1a_candidate["reasons"])
                    if context["scope_kind"] == "cohort":
                        reasons.append("COHORT_MEMBERSHIP_REVIEW_REQUIRED")
                    pah_candidate = None
                    pah_request = control["contexts"][str(child["slot_index"])].get("pah_candidate")
                    if pah_request is not None:
                        from .pah_candidates import generate as generate_pah
                        from .prepared_proposals import gate_supplied as gate_pah
                        pah_candidate = generate_pah(repository, InterpretationContext(**context),
                            entry["observation_id"], qc_id, pah_request, pah_dependencies)
                        heads = gate_pah(repository, heads, {"pah_candidate": pah_candidate})
                        reasons.append("PAH_SCIENTIFIC_AND_CASE_REVIEW_REQUIRED")
                child["qc_result_id"] = qc_id
                if pah_candidate is not None:
                    child["pah_candidate"] = pah_candidate
                if scn1a_candidate is not None:
                    child["scn1a_candidate"] = scn1a_candidate
                if proposal is not None:
                    child["case_proposal"] = proposal
                if pp1_proposal is not None:
                    child["pp1_proposal"] = pp1_proposal
                if prepared_proposals:
                    child["prepared_proposals"] = prepared_proposals
                if unbound:
                    reasons.append("EVIDENCE_BINDING_MISSING")
                if not parent["context_enumeration_complete"]:
                    reasons.append("CONTEXT_ENUMERATION_INCOMPLETE")
                if imported["status"] != "COMPLETE":
                    reasons.append("IMPORT_INCOMPLETE")
                outcome = execute(repository, dict(config_id=config.config_id, context_id=child["context_id"],
                    assessment_ids=[a.assessment_id for a in heads], complete=not reasons,
                    operational_failures=[r for r in reasons if r == "IMPORT_INCOMPLETE"]), cancelled=cancelled)
                child["execution"] = dict(outcome)
                if outcome["status"] == "COMPLETED":
                    child["status"] = outcome["disposition"]
                    trace = json.loads(repository.artifact(outcome["trace_sha256"]))
                    child["reason_codes"] = sorted(set(reasons + list(trace["reason_codes"])))
                else:
                    # Lease refusal/loss ends this workflow attempt, not the
                    # underlying execution. Retain its exact outcome for retry.
                    status = "FAILED" if outcome["status"] in ("BUSY", "FENCED") else outcome["status"]
                    child.update(status=status, reason_codes=[outcome["reason"]])
                    interrupted = outcome["status"] == "CANCELLED"
            except KeyboardInterrupt:
                interrupted = True
                child.update(status="CANCELLED", reason_codes=["CANCELLATION_REQUESTED"])
            except StorageError:
                raise
            except (ContractError, TypeError, KeyError, ValueError) as exc:
                child.update(status="REVIEW_REQUIRED", reason_codes=["PREPARATION_" + type(exc).__name__])
            except Exception as exc:
                child.update(status="FAILED", reason_codes=["STAGE_" + type(exc).__name__])
    result = dict(version=version, workflow_id=workflow_id, import_id=imported["import_id"], parents=parents,
                  **_summarize(parents, imported))
    if version == PAH_REFERENCE_VERSION:
        result.update(reference_bundle_sha256=controls["reference_bundle_sha256"],
                      reference_resource_status=_resource_failure or "VERIFIED")
        if _resource_failure is not None:
            result["status"] = _resource_failure
    with repository.atomic():
        artifacts += tuple(c["scn1a_candidate"]["artifact_sha256"] for p in parents
                           for c in p["children"] if c.get("scn1a_candidate"))
        artifacts += tuple(c["pah_candidate"]["artifact_sha256"] for p in parents
                           for c in p["children"] if c.get("pah_candidate"))
        sha = repository.add_artifact(canonical_json(result).encode("utf-8"))
        repository.put(RunManifest(config.config_id, code, artifacts + (sha,), config.selected_policies,
                                   dict(base, status=result["status"], ledger_sha256=sha)))
    if _resource_failure is not None:
        return freeze(result)
    return _context_ledger(repository, workflow_id, reference_store=_reference_store, _operation=_operation)


def context_ledger(repository, workflow_id, *, reference_store=None):
    return _context_ledger(repository, workflow_id, reference_store=reference_store)


def _context_ledger(repository, workflow_id, *, reference_store=None, _operation=None):
    """Validate counts and all child-to-input/QC/interpretation associations."""
    from .replay import _latest
    manifest = _latest(repository, "context_workflow_id", workflow_id)
    versions = manifest["versions"]
    sha = versions.get("ledger_sha256")
    if sha not in manifest["input_sha256"]:
        raise ContractError("No terminal context ledger; explicit rerun required")
    report = json.loads(repository.artifact(sha))
    imported = repository.import_report(versions["import_id"])
    artifacts = manifest["input_sha256"]
    if tuple(artifacts[:3]) != tuple(imported[k] for k in ("input_sha256", "mapping_sha256", "report_sha256")):
        raise ContractError("Import artifact mismatch")
    from ..config import FoundationConfig
    config = FoundationConfig.from_mapping(repository.get(manifest["config_id"]))
    controls = json.loads(repository.artifact(artifacts[3]))
    version = controls["version"]
    if version not in (VERSION, CASE_VERSION, PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION):
        raise ContractError("Unknown workflow version")
    if stable_id(version, [imported["import_id"], config, manifest["code_version"], controls]) != workflow_id:
        raise ContractError("Workflow controls mismatch")
    if version == PAH_REFERENCE_VERSION:
        from ..qc import profile_from_mapping
        from ..models import ReferenceIdentity
        bundle_sha = controls.get("reference_bundle_sha256")
        if (bundle_sha not in artifacts or report.get("reference_bundle_sha256") != bundle_sha
                or report.get("reference_resource_status") not in ("VERIFIED", "FAILED", "CANCELLED")
                or controls["limits"] != LIMITS):
            raise ContractError("Invalid v7 reference bundle links")
        body = repository.artifact(bundle_sha)
        bundle = parse_manifest(body)
        _check_reference_manifest(bundle, config.reference)
        mapping = json.loads(repository.artifact(imported["mapping_sha256"]))
        values = dict(controls["qc_profile"])
        values["reference"] = ReferenceIdentity(**values["reference"])
        qc_profile = profile_from_mapping(values)
        if (bundle.bundle_id != bundle_sha or mapping["spec"]["max_records"] > 64
                or mapping["spec"]["reference"] != primitive(config.reference)
                or qc_profile.reference != config.reference or not isinstance(qc_profile, RefSeqQCProfile)):
            raise ContractError("Retained v7 stage reference contracts differ")
        if _operation is None:
            with _bundle_operation(repository, imported, body, reference_store) as operation:
                return _context_ledger(repository, workflow_id, reference_store=reference_store, _operation=operation)
        if _operation.body != body:
            raise ContractError("Reference operation differs from v7 controls")
    elif reference_store is not None or "reference_bundle_sha256" in controls:
        raise ContractError("Reference bundle cannot upgrade a legacy context workflow")
    if version in (CASE_VERSION, PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) and controls["family_dependencies"]:
        if not set(controls["family_dependencies"]["artifacts"]) <= set(artifacts):
            raise ContractError("Family prerequisites not linked to workflow")
    if version in (PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) and controls["pp1_dependencies"]:
        if not set(controls["pp1_dependencies"]["artifacts"]) <= set(artifacts):
            raise ContractError("PP1 prerequisites not linked to workflow")
    if version in (PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) and controls["prepared_dependencies"]:
        if not set(controls["prepared_dependencies"]["artifacts"]) <= set(artifacts):
            raise ContractError("Prepared prerequisites not linked to workflow")
    if version in (SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) and controls["scn1a_dependencies"]:
        if not set(controls["scn1a_dependencies"]["artifacts"]) <= set(artifacts):
            raise ContractError("SCN1A prerequisites not linked to workflow")
    if version in (PAH_VERSION, PAH_REFERENCE_VERSION) and controls["pah_dependencies"]:
        if not set(controls["pah_dependencies"]["artifacts"]) <= set(artifacts):
            raise ContractError("PAH prerequisites not linked to workflow")
    if report["workflow_id"] != workflow_id or report["import_id"] != imported["import_id"] or report["version"] != version:
        raise ContractError("Context ledger identity mismatch")
    parents = report["parents"]
    inventory = _parents(imported)
    if canonical_json(inventory).encode("utf-8") != repository.artifact(artifacts[4]):
        raise ContractError("Inventory mismatch")
    if len(parents) != len(inventory):
        raise ContractError("Input count mismatch")
    for parent, original in zip(parents, inventory):
        if set(parent) != set(original) | {"status", "disposition", "reason_codes"}:
            raise ContractError("Unexpected parent fields; aggregate tiers are prohibited")
        for field in original:
            if field != "children" and parent[field] != original[field]:
                raise ContractError("Input binding mismatch")
        if len(parent["children"]) != len(original["children"]):
            raise ContractError("Context count mismatch")
        for child, slot in zip(parent["children"], original["children"]):
            if any(child[f] != slot[f] for f in ("slot_index", "requested_context", "context_id", "resolution", "child_id")):
                raise ContractError("Context binding mismatch")
            if child["status"] not in ("CLASSIFIED", "REVIEW_REQUIRED", "REJECTED", "FAILED", "CANCELLED"):
                raise ContractError("Invalid terminal child status")
            if child["status"] != "CLASSIFIED" and not child["reason_codes"]:
                raise ContractError("Nonclassified child requires reasons")
            binding = controls["rows"].get(parent["locator"], {}).get("contexts", {}).get(str(child["slot_index"]), {})
            if version == PAH_REFERENCE_VERSION:
                if "reference_validation" not in child:
                    raise ContractError("v7 requires explicit reference-check accounting")
                checked = child.get("reference_validation")
                allele = _allele(repository, parent["allele_id"]) if parent["input_status"] == "ACCEPTED" else None
                if checked is not None and (allele is None or checked != _operation.check(allele)):
                    raise ContractError("PAH reference check cannot be reproduced")
                work = (child["qc_result_id"] is not None or child["execution"] is not None
                        or any(child.get(k) for k in ("pah_candidate", "case_proposal", "pp1_proposal",
                                                     "prepared_proposals", "scn1a_candidate")))
                if work and (checked is None or checked["status"] != "VALIDATED"
                        or not child["context_id"] or not _pah_context(repository.get(child["context_id"]))
                        or "pah_candidate" not in binding):
                    raise ContractError("PAH work bypassed exact context or genomic reference gate")
                if checked is not None and checked["status"] != "VALIDATED" and (
                        child["status"] != "REJECTED" or work
                        or child["reason_codes"] != ["REFERENCE_" + checked["reason"]]):
                    raise ContractError("PAH reference quarantine bypassed")
                failure = report["reference_resource_status"]
                if failure != "VERIFIED" and (child["status"] != failure or work or checked is not None
                        or child["reason_codes"] != ["REFERENCE_RESOURCE_" + failure]):
                    raise ContractError("Resource failure acquired PAH scientific work")
                if child["reason_codes"] == ["REFERENCE_UNSUPPORTED_SNV_REQUIRED"] and (
                        allele is None or len(allele.ref) == len(allele.alt) == 1
                        or child["status"] != "REVIEW_REQUIRED" or checked is not None):
                    raise ContractError("Invalid unsupported reference disposition")
            if version in (CASE_VERSION, PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) and child.get("case_requested") is not ("de_novo" in binding):
                raise ContractError("Case request accounting mismatch")
            if "de_novo" in binding and child["status"] == "CLASSIFIED":
                raise ContractError("Case proposal bypassed explicit evidence review")
            if child.get("case_proposal"):
                from .case_proposals import verify_result
                if version not in (CASE_VERSION, PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) or "de_novo" not in binding:
                    raise ContractError("Undeclared family proposal")
                verify_result(repository, child["case_proposal"], child["context_id"],
                              allow_synthetic=controls["allow_synthetic_case_profiles"])
            elif "de_novo" in binding and child["execution"] is not None:
                raise ContractError("Execution omitted requested case proposal disposition")
            if version in (PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) and child.get("pp1_requested") is not ("pp1" in binding):
                raise ContractError("PP1 request accounting mismatch")
            if "pp1" in binding and child["status"] == "CLASSIFIED":
                raise ContractError("PP1 bypassed explicit evidence review")
            if child.get("pp1_proposal"):
                from .pp1_proposals import verify_result as verify_pp1
                if version not in (PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) or "pp1" not in binding:
                    raise ContractError("Undeclared PP1 proposal")
                verify_pp1(repository, child["pp1_proposal"], child["context_id"],
                           allow_synthetic=controls["allow_synthetic_case_profiles"])
            elif "pp1" in binding and child["execution"] is not None:
                raise ContractError("Execution omitted requested PP1 disposition")
            requested = binding.get("prepared_criteria", {})
            if version in (PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) and child.get("prepared_requested") != sorted(requested):
                raise ContractError("Prepared criterion request accounting mismatch")
            if requested and child["status"] == "CLASSIFIED":
                raise ContractError("Prepared criteria bypassed explicit evidence review")
            if "prepared_proposals" in child:
                from .prepared_proposals import verify_result as verify_prepared
                if version not in (PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) or set(child["prepared_proposals"]) != set(requested):
                    raise ContractError("Prepared proposal inventory mismatch")
                for criterion, proposal in child["prepared_proposals"].items():
                    verify_prepared(repository, criterion, proposal, child["context_id"],
                                    allow_synthetic=controls["allow_synthetic_case_profiles"])
            elif requested and child["execution"] is not None:
                raise ContractError("Execution omitted requested criterion dispositions")
            if version in (SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) and child.get("scn1a_requested") is not ("scn1a_candidate" in binding):
                raise ContractError("SCN1A request accounting mismatch")
            if "scn1a_candidate" in binding and child["status"] == "CLASSIFIED":
                raise ContractError("SCN1A candidate bypassed scientific acceptance")
            if child.get("scn1a_candidate"):
                from .scn1a_candidates import verify_result as verify_scn1a
                if (version not in (SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) or "scn1a_candidate" not in binding
                        or child["scn1a_candidate"]["artifact_sha256"] not in artifacts):
                    raise ContractError("Undeclared or unlinked SCN1A candidate")
                verify_scn1a(repository, child["scn1a_candidate"], child["context_id"],
                    parent["observation_id"], child["qc_result_id"], binding["scn1a_candidate"])
            elif "scn1a_candidate" in binding and child["execution"] is not None:
                raise ContractError("Execution omitted SCN1A candidate disposition")
            qc = repository.qc_report(child["qc_result_id"]) if child["qc_result_id"] else None
            if version in (PAH_VERSION, PAH_REFERENCE_VERSION) and child.get("pah_requested") is not ("pah_candidate" in binding):
                raise ContractError("PAH request accounting mismatch")
            if "pah_candidate" in binding and child["status"] == "CLASSIFIED":
                raise ContractError("PAH candidate bypassed scientific review")
            if child.get("pah_candidate"):
                from .pah_candidates import verify_result as verify_pah
                if (version not in (PAH_VERSION, PAH_REFERENCE_VERSION) or "pah_candidate" not in binding
                        or child["pah_candidate"]["artifact_sha256"] not in artifacts):
                    raise ContractError("Undeclared PAH candidate")
                verify_pah(repository, child["pah_candidate"], child["context_id"],
                    parent["observation_id"], child["qc_result_id"], binding["pah_candidate"], controls["pah_dependencies"])
            elif "pah_candidate" in binding and child["execution"] is not None:
                raise ContractError("Execution omitted PAH disposition")
            if qc and qc["result"]["observation_id"] != parent["observation_id"]:
                raise ContractError("Cross-input QC")
            if version == PAH_REFERENCE_VERSION and qc and canonical_json(qc["profile"]) != canonical_json(controls["qc_profile"]):
                raise ContractError("PAH QC profile differs from retained controls")
            if qc and tuple(qc["measurements"]["source_sha256"]) != (artifacts[3],):
                raise ContractError("QC controls mismatch")
            execution = child["execution"]
            if execution and execution["status"] == "COMPLETED":
                interpretation = repository.get(execution["interpretation_id"])
                if (interpretation["context_id"] != child["context_id"] or interpretation["disposition"] != child["status"]
                        or interpretation["tier"] != execution["tier"]):
                    raise ContractError("Cross-context interpretation")
                outcome_manifest = repository.get(interpretation["manifest_id"])
                if (outcome_manifest["config_id"] != manifest["config_id"]
                        or outcome_manifest["code_version"] != manifest["code_version"]
                        or outcome_manifest["versions"]["execution_run_id"] != execution["execution_run_id"]
                        or any(execution[f] not in outcome_manifest["input_sha256"] for f in ("review_sha256", "trace_sha256"))):
                    raise ContractError("Execution provenance mismatch")
            if child["status"] == "CLASSIFIED" and (not qc or qc["result"]["status"] != "ELIGIBLE"
                    or not execution or execution["status"] != "COMPLETED"):
                raise ContractError("Classification bypassed QC or execution")
    before = canonical_json(parents)
    summary = _summarize(parents, imported)
    if version == PAH_REFERENCE_VERSION and report["reference_resource_status"] != "VERIFIED":
        summary["status"] = report["reference_resource_status"]
    if before != canonical_json(parents) or any(report[k] != v for k, v in summary.items()) or report["status"] != versions["status"]:
        raise ContractError("Context summary mismatch")
    return freeze(report)


def replay_contexts(repository, workflow_id, *, reference_store=None):
    """Numerically rebuild all stages from retained bytes in an isolated database."""
    from pathlib import Path
    import sqlite3
    import tempfile
    from ..config import FoundationConfig
    from ..ingest import IngestionSpec
    from ..models import ReferenceIdentity
    from ..qc import QCProfile, profile_from_mapping
    from ..storage import Repository, migrate
    from . import _profile
    from .replay import _latest, _result, replay_execution
    repository.check_integrity()
    manifest = _latest(repository, "context_workflow_id", workflow_id)
    if manifest["code_version"] != code_digest():
        return _result(workflow_id, "CODE_VERSION_MISMATCH")
    if manifest["versions"]["status"] != "COMPLETED":
        return _result(workflow_id, "INCOMPLETE")
    retained = context_ledger(repository, workflow_id, reference_store=reference_store)
    imported = repository.import_report(retained["import_id"])
    artifacts = manifest["input_sha256"]
    if tuple(artifacts[:3]) != tuple(imported[k] for k in ("input_sha256", "mapping_sha256", "report_sha256")):
        return _result(workflow_id, "MISMATCH", ("import_links",))
    mapping = json.loads(repository.artifact(artifacts[1]))
    controls = json.loads(repository.artifact(artifacts[3]))
    if controls["version"] not in (VERSION, CASE_VERSION, PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION) or controls["limits"] != LIMITS:
        return _result(workflow_id, "MISMATCH", ("controls_version",))
    if canonical_json(_parents(imported)).encode("utf-8") != repository.artifact(artifacts[4]):
        return _result(workflow_id, "MISMATCH", ("inventory",))
    raw = repository.artifact(artifacts[0])
    suffix = {"csv": ".csv", "tsv": ".tsv", "sqlite": ".sqlite", "vcf": ".vcf"}[mapping["format"]]
    if suffix == ".vcf" and raw[:2] == b"\x1f\x8b":
        suffix += ".gz"
    spec = dict(mapping["spec"])
    spec["reference"] = ReferenceIdentity(**spec["reference"])
    qc = dict(controls["qc_profile"])
    qc["reference"] = ReferenceIdentity(**qc["reference"])
    def semantic(report):
        data = json.loads(canonical_json(report))
        for parent in data["parents"]:
            for child in parent["children"]:
                if child["execution"]:
                    child["execution"].pop("attempt_id", None)
                    child["execution"].pop("recovery_of_attempt_ids", None)
                    child["execution"].pop("lease_generation", None)
        return data
    differences = []
    with tempfile.TemporaryDirectory(prefix="acmg-context-replay-") as directory:
        path = Path(directory) / ("retained" + suffix)
        path.write_bytes(raw)
        conn = sqlite3.connect(":memory:")
        try:
            migrate(conn)
            scratch = Repository(conn)
            if controls.get("family_dependencies"):
                from .case_proposals import restore_dependencies
                restore_dependencies(repository, scratch, controls["family_dependencies"])
            if controls.get("pp1_dependencies"):
                from .pp1_proposals import restore_dependencies as restore_pp1
                restore_pp1(repository, scratch, controls["pp1_dependencies"])
            if controls.get("prepared_dependencies"):
                from .prepared_proposals import restore_dependencies as restore_prepared
                restore_prepared(repository, scratch, controls["prepared_dependencies"])
            if controls.get("scn1a_dependencies"):
                from .scn1a_candidates import restore_dependencies as restore_scn1a
                restore_scn1a(repository, scratch, controls["scn1a_dependencies"])
            if controls.get("pah_dependencies"):
                from .pah_candidates import restore_dependencies as restore_pah
                restore_pah(repository, scratch, controls["pah_dependencies"])
            actual = run_contexts(scratch, path, IngestionSpec(**spec),
                FoundationConfig.from_mapping(repository.get(manifest["config_id"])),
                tuple(_profile(p) for p in controls["profiles"]), profile_from_mapping(qc), controls["rows"],
                version=controls["version"], allow_synthetic_case_profiles=controls.get("allow_synthetic_case_profiles", False),
                retained_pah_dependencies=controls.get("pah_dependencies"),
                reference_bundle=controls.get("reference_bundle_sha256"), reference_store=reference_store)
            if semantic(actual) != semantic(retained):
                differences.append("context_ledger")
                # A recovered transient failure may produce records absent from the
                # original attempt. Report the ledger mismatch before comparing them.
                return _result(workflow_id, "MISMATCH", differences)
            for (key,) in conn.execute("SELECT id FROM prov_records WHERE kind != 'manifest'"):
                if canonical_json(scratch.get(key)) != canonical_json(repository.get(key)):
                    differences.append("rebuilt_records")
                    break
            for parent in retained["parents"]:
                for child in parent["children"]:
                    execution = child["execution"]
                    if execution and execution["status"] == "COMPLETED":
                        if replay_execution(repository, execution["execution_run_id"])["status"] != "MATCH":
                            differences.append("child_execution")
        finally:
            conn.close()
    return _result(workflow_id, "MISMATCH" if differences else "MATCH", differences)
