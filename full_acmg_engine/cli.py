"""Offline prepared-assessment execution CLI; legacy entry point is unchanged."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .execution import execute, status
from .serialization import canonical_json
from .storage import Repository, migrate


def _batch_limit(value):
    number = int(value)
    if not 1 <= number <= 100:
        raise argparse.ArgumentTypeError("Limit must be 1..100")
    return number


def _batch_output(result, *, include_private=False, limit=20):
    """Keep routine CLI output bounded and free of per-slot identifiers."""
    summary = {key: result[key] for key in ("batch_id", "status", "reason", "attempt_id",
                                          "artifact_sha256", "input_count", "output_count",
                                          "slot_indices") if key in result}
    if include_private and "child_run_id" in result:
        summary["child_run_id"] = result["child_run_id"]
    if "rows" in result:
        counts = {}
        for row in result["rows"]:
            state = row["result"]["status"]
            counts[state] = counts.get(state, 0) + 1
        summary["slot_counts"] = counts
        if include_private:
            summary["rows"] = result["rows"][:limit]
            summary["rows_truncated"] = len(result["rows"]) > limit
    return summary


def _batch_status(repository, batch_id, *, include_private=False, limit=20):
    from .storage.batches import read_batch
    from .storage.batch_progress import read_progress
    from .storage.coordinators import status as owner_status
    batch = read_batch(repository, batch_id)
    progress = read_progress(repository, batch_id)
    owner = owner_status(repository, batch_id)
    latest = progress["terminal"]
    active = owner is not None and owner["state"] == "ACTIVE" and (
        latest is None or latest["attempt_id"] != owner["attempt_id"])
    state = ("BUSY" if active else latest["status"] if latest is not None else
             "READY" if owner is None else "INTERRUPTED")
    current = {row["slot_index"]: row for row in progress["checkpoints"]}
    counts = {}
    for slot in batch["slots"]:
        row = current.get(slot["slot_index"])
        label = row["result"]["status"] if row is not None else slot["disposition"]
        counts[label] = counts.get(label, 0) + 1
    result = {"batch_id": batch_id, "status": state, "input_count": len(batch["slots"]),
              "checkpoint_count": len(current), "slot_counts": counts,
              "attempt_count": repository.conn.execute(
                  "SELECT count(*) FROM prov_batch_attempts WHERE batch_id=?", (batch_id,)).fetchone()[0],
              "receipt_count": len(progress["terminals"])}
    if include_private:
        result["owner"] = owner
        result["terminal_artifact_sha256"] = progress["terminal_artifact_sha256"]
        result["rows"] = progress["checkpoints"][:limit]
        result["rows_truncated"] = len(progress["checkpoints"]) > limit
        result["receipts"] = progress["terminals"][-limit:]
        result["receipts_truncated"] = len(progress["terminals"]) > limit
    return result


def _batch_replay_output(result, *, include_private=False, limit=20):
    slot_counts, child_counts = {}, {}
    for slot in result["slot_dispositions"]:
        state = slot["status"]
        slot_counts[state] = slot_counts.get(state, 0) + 1
    for child in result["child_replays"]:
        state = child["status"]
        child_counts[state] = child_counts.get(state, 0) + 1
    summary = {key: result[key] for key in (
        "version", "batch_id", "status", "input_count", "checkpoint_count",
        "receipt_count", "event_count", "terminal_status", "terminal_artifact_sha256")}
    summary["slot_counts"] = slot_counts
    summary["child_replay_counts"] = child_counts
    if include_private:
        for name in ("slot_dispositions", "child_replays", "receipt_history"):
            summary[name] = result[name][:limit]
            summary[name + "_truncated"] = len(result[name]) > limit
    return summary


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline prepared-evidence execution")
    parser.add_argument("--database", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Explicitly initialize or migrate provenance storage")
    cohort = sub.add_parser("cohort-build", help="Retain reporting for every declared roster member")
    cohort.add_argument("--request", required=True)
    for name in ("cohort-report", "cohort-replay"):
        command = sub.add_parser(name, help="Recompute a retained whole-cohort report")
        command.add_argument("--artifact-sha256", required=True)
        if name == "cohort-report":
            command.add_argument("--include-private", action="store_true")
            command.add_argument("--format", choices=("json", "html", "tsv"), default="json")
            command.add_argument("--output", help="Create a new UTF-8 export; print its manifest")
    for name in ("roster-inventory", "roster-review"):
        command = sub.add_parser(name, help="Retained cross-input reconciliation roster")
        command.add_argument("--request", required=True)
    roster_inventory = sub.add_parser("roster-inventory-report", help="Recompute declared roster")
    roster_inventory.add_argument("--inventory-sha256", required=True)
    roster_inventory.add_argument("--include-private", action="store_true")
    for name in ("roster-report", "roster-replay"):
        command = sub.add_parser(name, help="Verify retained roster review")
        command.add_argument("--review-sha256", required=True)
        command.add_argument("--include-private", action="store_true")
    for name in ("family-propose", "family-review"):
        command = sub.add_parser(name, help="Explicit retained family-observation proposal/review")
        command.add_argument("--request", required=True)
    family_report = sub.add_parser("family-proposal-report", help="Verify retained family proposal")
    family_report.add_argument("--proposal-sha256", required=True)
    family_report.add_argument("--include-private", action="store_true")
    family_replay = sub.add_parser("family-review-replay", help="Recompute reviewed family facts")
    family_replay.add_argument("--review-sha256", required=True)
    intake = sub.add_parser("observation-import", help="Retain a complete streamed review-only bundle")
    intake.add_argument("--bundle", required=True)
    intake_resume = sub.add_parser("observation-resume", help="Resume bounded observation persistence")
    intake_resume.add_argument("--stream-id", required=True)
    intake_resume.add_argument("--bundle", help="Required only when file capture was interrupted")
    intake_status = sub.add_parser("observation-status", help="Inspect observation stream checkpoints")
    intake_status.add_argument("--stream-id")
    intake_replay = sub.add_parser("observation-replay", help="Recompute observations from retained raw bytes")
    intake_replay.add_argument("--stream-id", required=True)
    intake_records = sub.add_parser("observation-records", help="Explicit private paginated receipt export")
    intake_records.add_argument("--stream-id", required=True)
    intake_records.add_argument("--include-private", action="store_true", required=True)
    intake_records.add_argument("--offset", type=int, default=0)
    intake_records.add_argument("--limit", type=_batch_limit, default=20)
    run = sub.add_parser("run", help="Run stored prepared assessments")
    run.add_argument("--request", required=True)
    batch = sub.add_parser("run-batch", help="Parallel local workers for stored assessment requests")
    batch.add_argument("--request", required=True)
    batch.add_argument("--workers", type=int, default=2)
    batch.add_argument("--lease-seconds", type=int, default=300)
    batch.add_argument("--durable", action="store_true", help="Opt in to versioned v2 batch storage")
    batch.add_argument("--include-private", action="store_true", help="Show bounded per-slot results for v2")
    batch.add_argument("--limit", type=_batch_limit, default=20, help="Maximum private result rows (1..100)")
    batch_status = sub.add_parser("batch-status", help="Read-only v2 batch accounting")
    batch_status.add_argument("--batch-id", help="Omit to list recent batches")
    batch_status.add_argument("--include-private", action="store_true")
    batch_status.add_argument("--limit", type=_batch_limit, default=20)
    batch_resume = sub.add_parser("batch-resume", help="Explicitly reconcile a retained v2 batch")
    batch_resume.add_argument("--batch-id", required=True)
    batch_resume.add_argument("--retry-slot", type=int, action="append", default=[])
    batch_resume.add_argument("--workers", type=int, default=2)
    batch_resume.add_argument("--lease-seconds", type=int, default=300)
    batch_resume.add_argument("--include-private", action="store_true")
    batch_resume.add_argument("--limit", type=_batch_limit, default=20)
    batch_retry = sub.add_parser("batch-retry", help="Opt-in bounded retry of operational interruptions")
    batch_retry.add_argument("--batch-id", required=True)
    batch_retry.add_argument("--max-retries-per-child", type=int, required=True)
    batch_retry.add_argument("--max-total-retries", type=int, required=True)
    batch_retry.add_argument("--workers", type=int, default=2)
    batch_retry.add_argument("--lease-seconds", type=int, default=300)
    batch_retry.add_argument("--include-private", action="store_true")
    batch_retry.add_argument("--limit", type=_batch_limit, default=20)
    batch_replay = sub.add_parser("batch-replay", help="Read-only retained v2 batch replay")
    batch_replay.add_argument("--batch-id", required=True)
    batch_replay.add_argument("--include-private", action="store_true")
    batch_replay.add_argument("--limit", type=_batch_limit, default=20)
    prepared = sub.add_parser("run-prepared", help="Import, QC, review and classify a prepared file")
    prepared.add_argument("--request", required=True)
    prepared_reference = prepared.add_mutually_exclusive_group()
    prepared_reference.add_argument("--reference-fasta", help="Opt-in retained REF validation before classification (plain FASTA, <=32 MiB)")
    prepared_reference.add_argument("--reference-bundle", help="Explicit local bundle SHA-256; selects prepared workflow v2")
    prepared.add_argument("--reference-store", help="Local read-only bundle resolver root; not retained in workflow identity")
    contexts = sub.add_parser("run-contexts", help="Opt-in versioned multi-context prepared workflow")
    contexts.add_argument("--request", required=True)
    contexts.add_argument("--reference-bundle", help="Explicit bundle SHA-256 for context workflow v7")
    contexts.add_argument("--reference-store", help="Local read-only bundle resolver root for v7")
    contexts.add_argument("--allow-synthetic-case-profiles", action="store_true",
                          help="Explicit software-test permission, never scientific approval")
    context_report = sub.add_parser("context-report", help="Read-only parent and context ledger")
    context_report.add_argument("--workflow-id", required=True)
    context_report.add_argument("--include-private", action="store_true")
    context_report.add_argument("--reference-store", help="Resolver root for v7 bundle verification")
    context_replay = sub.add_parser("context-replay", help="Recompute retained multi-context workflow")
    context_replay.add_argument("--workflow-id", required=True)
    context_replay.add_argument("--reference-store", help="Relocated resolver root for v7")
    case_inventory = sub.add_parser("case-review-inventory", help="Read the exact child review inventory")
    case_inventory.add_argument("--workflow-id", required=True)
    case_inventory.add_argument("--child-id", required=True)
    case_review = sub.add_parser("review-cases", help="Append explicit case decisions and a linked interpretation")
    case_review.add_argument("--request", required=True)
    case_review.add_argument("--allow-synthetic-case-profiles", action="store_true")
    for name in ("case-review-report", "case-review-replay"):
        command = sub.add_parser(name, help="Read-only retained case review verification")
        command.add_argument("--review-id", required=True)
        if name == "case-review-report":
            command.add_argument("--include-private", action="store_true")
    inspect = sub.add_parser("status", help="Read retained run attempts")
    inspect_target = inspect.add_mutually_exclusive_group(required=True)
    inspect_target.add_argument("--run-id")
    inspect_target.add_argument("--workflow-id")
    replay = sub.add_parser("replay", help="Read-only recomputation from retained artifacts")
    target = replay.add_mutually_exclusive_group(required=True)
    target.add_argument("--run-id")
    target.add_argument("--workflow-id")
    replay.add_argument("--reference-store", help="Resolver root for a bundle-backed prepared workflow")
    report = sub.add_parser("report", help="Read-only research run ledger")
    report.add_argument("--include-private", action="store_true")
    report.add_argument("--workflow-id", help="Report every input disposition for a prepared workflow")
    report.add_argument("--reference-store", help="Resolver root for a bundle-backed prepared workflow")
    ranking = sub.add_parser("rank", help="Store an optional ranking of existing interpretations")
    ranking.add_argument("--request", required=True)
    ranked_report = sub.add_parser("rank-report", help="Replay and report a retained ranking")
    ranked_report.add_argument("--artifact-sha256", required=True)
    ranked_report.add_argument("--include-private", action="store_true")
    combined = sub.add_parser("combined-report", help="Link a retained ranking to reviewed evidence and exact classifications")
    combined.add_argument("--artifact-sha256", required=True)
    combined.add_argument("--include-private", action="store_true")
    for command in (ranked_report, combined):
        command.add_argument("--format", choices=("json", "html", "tsv"), default="json")
        command.add_argument("--output", help="Create a new UTF-8 export file; print its manifest to stdout")
    release = sub.add_parser("release-validate", help="Read-only research ranking release checks")
    release.add_argument("--request", required=True)
    args = parser.parse_args(argv)
    conn = None
    try:
        path = Path(args.database).resolve()
        if args.command == "init":
            conn = sqlite3.connect(str(path))
            migrate(conn)
            print(canonical_json({"status": "INITIALIZED"}))
            return 0
        conn = sqlite3.connect(path.as_uri() + ("?mode=ro" if args.command in ("cohort-report", "cohort-replay", "roster-inventory-report", "roster-report", "roster-replay", "family-proposal-report", "family-review-replay", "observation-status", "observation-replay", "observation-records", "status", "report", "replay", "rank-report", "combined-report", "release-validate", "context-report", "context-replay", "case-review-inventory", "case-review-report", "case-review-replay", "batch-status", "batch-replay") else "?mode=rw"), uri=True)
        repo = Repository(conn)
        if args.command.startswith("cohort-"):
            from .reports import cohort as cohort_api
            if args.command == "cohort-build":
                source = Path(args.request)
                repo.assert_external_input(source)
                with source.open("rb") as handle:
                    body = handle.read(cohort_api.MAX_BYTES + 1)
                if len(body) > cohort_api.MAX_BYTES:
                    raise ValueError("Cohort request exceeds byte limit")
                result = cohort_api.persist(repo, json.loads(body, object_pairs_hook=_pairs))
            elif args.command == "cohort-replay":
                value = cohort_api.replay(repo, args.artifact_sha256)
                result = dict(status="MATCH", members=value["input_count"], counts=value["counts"])
            else:
                from .reports import render
                value = cohort_api.report(repo, args.artifact_sha256, include_private=args.include_private)
                data, manifest = render(value, args.format)
                if args.output:
                    destination = Path(args.output)
                    repo.assert_external_input(destination)
                    with destination.open("xb") as handle:
                        handle.write(data)
                    print(canonical_json(manifest))
                else:
                    print(data.decode("utf-8"))
                return 0
            print(canonical_json(result))
            return 0
        if args.command.startswith("roster-"):
            from .execution import roster_reconciliation as roster
            if args.command in ("roster-inventory", "roster-review"):
                source = Path(args.request)
                repo.assert_external_input(source)
                with source.open("rb") as handle:
                    body = handle.read(roster.MAX_BYTES + 1)
                if len(body) > roster.MAX_BYTES:
                    raise ValueError("Roster request exceeds byte limit")
                request = json.loads(body, object_pairs_hook=_pairs)
                operation = roster.inventory if args.command == "roster-inventory" else roster.review
                result = operation(repo, request)
            elif args.command == "roster-inventory-report":
                value = roster.load_inventory(repo, args.inventory_sha256)
                result = value if args.include_private else dict(inventory_sha256=args.inventory_sha256,
                    member_count=len(value["members"]), status="REVIEW_REQUIRED")
            elif args.command == "roster-replay":
                result = roster.replay(repo, args.review_sha256)
            else:
                result = roster.report(repo, args.review_sha256, args.include_private)
            print(canonical_json(result))
            return 0
        if args.command.startswith("family-"):
            from .execution import family_observations
            if args.command in ("family-propose", "family-review"):
                source = Path(args.request)
                repo.assert_external_input(source)
                with source.open("rb") as handle:
                    body = handle.read(2 * 1024 * 1024 + 1)
                if len(body) > 2 * 1024 * 1024:
                    raise ValueError("Family request exceeds byte limit")
                request = json.loads(body, object_pairs_hook=_pairs)
                operation = family_observations.propose if args.command == "family-propose" else family_observations.review
                result = operation(repo, request)
            elif args.command == "family-review-replay":
                result = family_observations.replay_review(repo, args.review_sha256)
            else:
                value = family_observations.proposal(repo, args.proposal_sha256)
                result = value if args.include_private else dict(proposal_sha256=args.proposal_sha256,
                    status=value["status"], selected_records=len(value["selected"]), applied_strength="NONE")
            print(canonical_json(result))
            return 0
        if args.command.startswith("observation-"):
            from .execution import observation_intake as intake_api
            from .storage import streams
            if args.command == "observation-import":
                result = intake_api.ingest(repo, Path(args.bundle))
            elif args.command == "observation-resume":
                result = intake_api.resume(repo, args.stream_id, Path(args.bundle) if args.bundle else None)
            elif args.command == "observation-replay":
                result = intake_api.replay(repo, args.stream_id)
            elif args.command == "observation-records":
                result = intake_api.records(repo, args.stream_id, args.offset, args.limit)
            elif args.stream_id:
                result = streams.status(repo, args.stream_id)
            else:
                keys = [r[0] for r in conn.execute("SELECT id FROM prov_stream_runs ORDER BY rowid DESC LIMIT 20")]
                result = {"streams": [streams.status(repo, key) for key in keys], "limit": 20}
            print(canonical_json(result))
            return 0
        if args.command == "batch-replay":
            from .execution.replay import replay_durable_batch
            result = replay_durable_batch(repo, args.batch_id)
            print(canonical_json(_batch_replay_output(result, include_private=args.include_private,
                                                      limit=args.limit)))
            return 0 if result["status"] == "MATCH" else 1
        if args.command == "batch-status":
            if args.batch_id:
                result = _batch_status(repo, args.batch_id,
                                       include_private=args.include_private, limit=args.limit)
                print(canonical_json(result))
                return 0 if result["status"] == "COMPLETED" else 1
            if args.include_private:
                raise ValueError("Private batch output requires --batch-id")
            repo.check_integrity()
            ids = [row[0] for row in conn.execute(
                "SELECT batch_id FROM prov_batches ORDER BY rowid DESC LIMIT ?", (args.limit,))]
            print(canonical_json({"batches": [_batch_status(repo, key) for key in ids],
                                  "limit": args.limit}))
            return 0
        if args.command == "batch-resume":
            from .execution.durable_batches import resume_durable_batch
            conn.close()
            conn = None
            result = resume_durable_batch(path, args.batch_id, retry_slots=args.retry_slot,
                                          workers=args.workers, lease_seconds=args.lease_seconds)
            print(canonical_json(_batch_output(result, include_private=args.include_private,
                                               limit=args.limit)))
            return 0 if result["status"] == "COMPLETED" else 1
        if args.command == "batch-retry":
            from .execution.durable_batches import retry_durable_batch
            conn.close()
            conn = None
            result = retry_durable_batch(path, args.batch_id,
                                         max_retries_per_child=args.max_retries_per_child,
                                         max_total_retries=args.max_total_retries,
                                         workers=args.workers, lease_seconds=args.lease_seconds)
            print(canonical_json(_batch_output(result, include_private=args.include_private,
                                               limit=args.limit)))
            return 0 if result["status"] == "COMPLETED" else 1
        if args.command == "run-batch":
            from .execution.workers import run_batch
            from .ranking.semantic import document
            if not args.durable and (args.include_private or args.limit != 20):
                raise ValueError("Private result options require --durable")
            source = Path(args.request)
            repo.assert_external_input(source)
            with source.open("rb") as handle:
                request = document(handle.read(8 * 1024 * 1024 + 1))
            if type(request) is not dict or set(request) != {"requests"}:
                raise ValueError("Expected requests array envelope")
            conn.close()
            conn = None
            if args.durable:
                from .execution.durable_batches import run_durable_batch
                result = run_durable_batch(path, request["requests"], workers=args.workers,
                                           lease_seconds=args.lease_seconds)
                print(canonical_json(_batch_output(result, include_private=args.include_private,
                                                   limit=args.limit)))
            else:
                result = run_batch(path, request["requests"], workers=args.workers,
                                   lease_seconds=args.lease_seconds)
                print(canonical_json(result))
            return 0 if result["status"] == "COMPLETED" else 1
        if args.command in ("rank-report", "combined-report"):
            from .ranking.workflow import ranking_report
            from .reports.combined import build_combined_report
            from .reports import render
            builder = ranking_report if args.command == "rank-report" else build_combined_report
            result = builder(repo, args.artifact_sha256, include_private=args.include_private)
            data, manifest = render(result, args.format)
            if args.output:
                destination = Path(args.output)
                repo.assert_external_input(destination)
                with destination.open("xb") as handle:
                    handle.write(data)
                print(canonical_json(manifest))
            else:
                print(data.decode("utf-8"))
            return 0
        if args.command.startswith("case-review-"):
            from .execution.case_review import inventory, case_review_report, replay_case_review
            if args.command == "case-review-inventory":
                result = inventory(repo, args.workflow_id, args.child_id)
            elif args.command == "case-review-report":
                result = case_review_report(repo, args.review_id, include_private=args.include_private)
            else:
                result = replay_case_review(repo, args.review_id)
            print(canonical_json(result))
            return 0 if args.command != "case-review-replay" or result["status"] == "MATCH" else 1
        if args.command == "context-report":
            from .reports import build_context_report
            print(canonical_json(build_context_report(repo, args.workflow_id, include_private=args.include_private,
                                                       reference_store=args.reference_store)))
            return 0
        if args.command == "context-replay":
            from .execution.contexts import replay_contexts
            result = replay_contexts(repo, args.workflow_id, reference_store=args.reference_store)
            print(canonical_json(result))
            return 0 if result["status"] == "MATCH" else 1
        if args.command in ("rank", "rank-report", "release-validate"):
            from .ranking.workflow import persist_ranking, ranking_report
            from .ranking.semantic import document
            if args.command == "rank-report":
                result = ranking_report(repo, args.artifact_sha256, args.include_private)
            else:
                source = Path(args.request)
                repo.assert_external_input(source)
                with source.open("rb") as handle:
                    request = document(handle.read(8 * 1024 * 1024 + 1))
                if args.command == "rank":
                    result = {"status": "RANKED", "artifact_sha256": persist_ranking(repo, request)}
                else:
                    from .reports.release import validate_release
                    result = validate_release(repo, request)
            print(canonical_json(result))
            return 1 if result.get("status") == "BLOCKED" else 0
        elif args.command == "replay":
            from .execution.replay import replay_execution, replay_prepared
            if args.reference_store is not None and not args.workflow_id:
                raise ValueError("Reference store requires prepared workflow selection")
            result = (replay_prepared(repo, args.workflow_id, reference_store=args.reference_store) if args.workflow_id
                      else replay_execution(repo, args.run_id))
            print(canonical_json(result))
            return 0 if result["status"] == "MATCH" else 1
        elif args.command == "report":
            from .reports import build_report, build_prepared_report
            if args.reference_store is not None and not args.workflow_id:
                raise ValueError("Reference store requires prepared workflow selection")
            result = (build_prepared_report(repo, args.workflow_id, include_private=args.include_private, reference_store=args.reference_store)
                      if args.workflow_id else build_report(repo, include_private=args.include_private))
        elif args.command == "status":
            result = status(repo, args.workflow_id or args.run_id, prepared=bool(args.workflow_id))
        else:
            source = Path(args.request)
            repo.assert_external_input(source)
            with source.open("rb") as handle:
                raw = handle.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("Request too large")
            request = json.loads(raw, object_pairs_hook=_pairs,
                                 parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Nonfinite JSON")))
            if args.command == "review-cases":
                from .execution.case_review import review_cases
                result = review_cases(repo, request, allow_synthetic=args.allow_synthetic_case_profiles)
            elif args.command in ("run-prepared", "run-contexts"):
                from .execution.prepared import run_prepared
                from .execution import _profile
                from .config import FoundationConfig
                from .models import ReferenceIdentity
                from .ingest import IngestionSpec
                from .qc import QCProfile, profile_from_mapping
                expected = {"input_path", "ingestion", "config", "profiles", "qc_profile", "rows"}
                if args.command == "run-contexts":
                    expected.add("schema_version")
                if type(request) is not dict or set(request) != expected:
                    raise ValueError("Unknown or missing prepared request fields")
                options = {}
                if args.command == "run-prepared" and args.reference_fasta is not None:
                    options["reference_fasta"] = Path(args.reference_fasta)
                if args.command == "run-prepared" and (args.reference_bundle is not None or args.reference_store is not None):
                    options.update(reference_bundle=args.reference_bundle, reference_store=args.reference_store)
                if args.command == "run-contexts":
                    from .execution.contexts import run_contexts, VERSION, CASE_VERSION, PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION
                    if request["schema_version"] not in (VERSION, CASE_VERSION, PP1_VERSION, PREPARED_VERSION, SCN1A_VERSION, PAH_VERSION, PAH_REFERENCE_VERSION):
                        raise ValueError("Unsupported context workflow version")
                    run_prepared = run_contexts
                    options = dict(version=request["schema_version"],
                                   allow_synthetic_case_profiles=args.allow_synthetic_case_profiles,
                                   reference_bundle=args.reference_bundle, reference_store=args.reference_store)
                spec = dict(request["ingestion"])
                spec["reference"] = ReferenceIdentity(**spec["reference"])
                qc = dict(request["qc_profile"])
                qc["reference"] = ReferenceIdentity(**qc["reference"])
                input_path = Path(request["input_path"])
                if not input_path.is_absolute():
                    input_path = source.resolve().parent / input_path
                result = run_prepared(repo, input_path, IngestionSpec(**spec),
                    FoundationConfig.from_mapping(request["config"]),
                    tuple(_profile(p) for p in request["profiles"]), profile_from_mapping(qc), request["rows"], **options)
            else:
                result = execute(repo, request)
        print(canonical_json(result))
        return 0 if args.command in ("status", "report") or result["status"] == "COMPLETED" else (130 if result["status"] == "CANCELLED" else 1)
    except Exception as exc:
        print(canonical_json({"status": "ERROR", "error_type": type(exc).__name__}), file=sys.stderr)
        return 1
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
