"""C14: all declared roster members, exact ranking links, no scientific decisions."""
from collections import Counter
import csv
import hashlib
import html
import io
import json
import re

from ..errors import ContractError
from ..execution import code_digest
from ..execution import roster_reconciliation as roster
from ..execution.contexts import context_ledger
from ..execution.replay import _latest, replay_execution
from ..ranking.workflow import replay_ranking
from ..serialization import canonical_json, freeze, primitive
from ..storage import IntegrityError
from .combined import build_combined_report

VERSION = "whole-cohort-report-v1"
MAX_BYTES = 8 * 1024 * 1024
MAX_LINKS = 1024


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ContractError("Explicit artifact SHA-256 required")


def _bounded(value):
    if len(canonical_json(value).encode("utf-8")) > MAX_BYTES:
        raise ContractError("Whole-cohort report exceeds byte limit; no truncation")


def _interpretation(repo, key: str) -> dict:
    """Verify the exact producer and retained inputs, never discover latest heads."""
    from ..execution.case_review import case_review_report

    record = repo.get(key)
    if record.get("interpretation_id") != key:
        raise ContractError("Interpretation identity required")
    manifest = repo.get(record["manifest_id"])
    versions = manifest["versions"]
    review, run = versions.get("case_review_id"), versions.get("execution_run_id")
    if bool(review) == bool(run) or versions.get("stage") != "interpretation":
        raise ContractError("Unsupported cohort interpretation producer")
    if review:
        actual = case_review_report(repo, review, include_private=True)
        if actual["interpretation_id"] != key:
            raise IntegrityError("Cohort review interpretation mismatch")
    elif (replay_execution(repo, run)["status"] != "MATCH"
          or _latest(repo, "execution_run_id", run)["versions"]["interpretation_id"] != key):
        raise IntegrityError("Cohort execution replay mismatch")
    return record


def compute(repo, request: dict) -> dict:
    """Recompute complete declared-snapshot coverage with explicit ranking joins."""
    roster._exact(request, ("version", "inventory_sha256", "review_sha256", "rankings"))
    _bounded(request)
    if request["version"] != VERSION:
        raise ContractError("Explicit whole-cohort report version required")
    _sha(request["inventory_sha256"])
    if type(request["rankings"]) is not list or len(request["rankings"]) > 16:
        raise ContractError("At most 16 declared rankings required")
    repo.check_integrity()
    snapshot = roster.load_inventory(repo, request["inventory_sha256"])
    members = {m["member_id"]: m for m in snapshot["members"]}
    reviewed, judgments = {}, {}
    membership_complete = None
    if request["review_sha256"] is not None:
        _sha(request["review_sha256"])
        roster.replay(repo, request["review_sha256"])
        review = json.loads(repo.artifact(request["review_sha256"]))
        if review["request"]["inventory_sha256"] != request["inventory_sha256"]:
            raise ContractError("Roster review belongs to another inventory")
        reviewed = {m["member_id"]: m for m in review["members"]}
        judgments = {m["member_id"]: m for m in review["request"]["decisions"]}
        membership_complete = review["request"]["membership_complete"]
    ledgers, anchors, proposals = {}, {}, {}
    records = {}

    def interpretation(key):
        if key not in records:
            records[key] = _interpretation(repo, key)
        return records[key]

    for key, member in members.items():
        anchors[key], proposals[key] = None, []
        if member["kind"] != "CONTEXT_CHILD":
            continue
        binding = member["binding"]
        workflow = binding["workflow_id"]
        if workflow not in ledgers:
            ledgers[workflow] = context_ledger(repo, workflow)
        parents = [p for p in ledgers[workflow]["parents"] if p["input_id"] == binding["input_id"]]
        if len(parents) != 1:
            raise IntegrityError("Roster parent binding mismatch")
        children = [c for c in parents[0]["children"] if c["child_id"] == binding["child_id"]]
        if binding["child_id"] is None:
            if parents[0]["children"]:
                raise IntegrityError("Contextless member has children")
            continue
        if len(children) != 1 or children[0].get("context_id") != member["context_id"]:
            raise IntegrityError("Roster child binding mismatch")
        child = children[0]
        execution = child.get("execution") or {}
        if execution.get("status") == "COMPLETED":
            anchors[key] = execution["interpretation_id"]
            interpretation(anchors[key])
        # Preserve proposal-only and unvalidated-reference disclosures in every format.
        if child.get("pah_requested"):
            from . import PAH_REFERENCE_DISCLOSURE
            proposals[key].append(dict(profile="PAH", applied_strength="NONE", joint_use="NOT_AUTHORIZED",
                                       **PAH_REFERENCE_DISCLOSURE))
        if child.get("scn1a_requested"):
            proposals[key].append(dict(profile="SCN1A", applied_strength="NONE", activation_authorized=False))

    refs = {key: "m" + str(i) for i, key in enumerate(sorted(members), 1)}
    linked, selected = {key: [] for key in members}, {key: set() for key in members}
    ranking_summaries, seen, link_count = [], set(), 0
    for ordinal, declared in enumerate(request["rankings"], 1):
        roster._exact(declared, ("artifact_sha256", "links"))
        sha = declared["artifact_sha256"]
        _sha(sha)
        if sha in seen:
            raise ContractError("Duplicate declared ranking")
        seen.add(sha)
        if type(declared["links"]) is not list:
            raise ContractError("Explicit ranking membership links required")
        link_count += len(declared["links"])
        if link_count > MAX_LINKS:
            raise ContractError("Cohort ranking link limit exceeded")
        ranked = replay_ranking(repo, sha)
        # Verify classification ancestry and sources, not only the ranking digest.
        build_combined_report(repo, sha)
        expected = {(r["candidate"]["candidate_id"], key)
                    for r in ranked["ranking"]["rows"] for key in r["candidate"]["interpretation_ids"]}
        mappings = {}
        for link in declared["links"]:
            roster._exact(link, ("candidate_id", "interpretation_id", "member_id"))
            pair = (link["candidate_id"], link["interpretation_id"])
            key = link["member_id"]
            if pair not in expected or pair in mappings or key not in members:
                raise ContractError("Duplicate, foreign or missing cohort ranking membership")
            member = members[key]
            record = interpretation(pair[1])
            if not member["context_id"] or record["context_id"] != member["context_id"]:
                raise ContractError("Ranking context does not match roster member")
            if member["kind"] == "CONTEXT_CHILD":
                ancestor, visited = pair[1], set()
                while ancestor != anchors[key]:
                    if not ancestor or ancestor in visited or len(visited) >= 64:
                        raise ContractError("Ranking is not a revision of the declared child")
                    visited.add(ancestor)
                    ancestor = interpretation(ancestor)["parent_id"]
                if anchors[key] is None:
                    raise ContractError("Unexecuted member cannot acquire a ranking")
            else:
                manifest = repo.get(record["manifest_id"])
                bundle = json.loads(repo.artifact(manifest["input_sha256"][1]))
                facts = {fact for a in bundle["inputs"] for fact in repo.get(a["assessment_id"])["fact_ids"]}
                if not set(member["fact_ids"]) & facts:
                    raise ContractError("Family-review ranking requires an exact retained fact link")
            mappings[pair] = key
            selected[key].add(pair[1])
        if set(mappings) != expected:
            raise ContractError("Every ranked interpretation requires exactly one roster link")
        ranking_ref = "ranking" + str(ordinal)
        for rank, result in enumerate(ranked["ranking"]["rows"], 1):
            candidate = result["candidate"]
            peers = [refs[mappings[(candidate["candidate_id"], key)]] for key in candidate["interpretation_ids"]]
            for key in candidate["interpretation_ids"]:
                member_id = mappings[(candidate["candidate_id"], key)]
                linked[member_id].append(dict(ranking=ranking_ref, candidate="candidate" + str(rank), rank=rank,
                    score=result["score"], phase=candidate["phase"], members=peers,
                    unknown_components=result["unknown_components"], classification_overlap=result["classification_overlap"]))
        ranking_summaries.append(dict(record=ranking_ref, candidates=len(ranked["ranking"]["rows"]),
                                      artifact_sha256=sha))
    rows = []
    for key in sorted(members):
        member = members[key]
        interpretation_ids = sorted(selected[key] or ({anchors[key]} if anchors[key] else set()))
        results = [dict(tier=interpretation(k)["tier"], disposition=interpretation(k)["disposition"])
                   for k in interpretation_ids]
        review = reviewed.get(key)
        upstream = member["upstream"]
        row = dict(record=refs[key], kind=member["kind"], context_present=member["context_id"] is not None,
                   input_status=upstream.get("input_status"), execution_status=upstream.get("status"),
                   family_review_decision=upstream.get("decision"),
                   membership_disposition=review["disposition"] if review else "UNREVIEWED",
                   reasons=sorted(set(member["blockers"]) | set(review["reasons"] if review else ["ROSTER_NOT_REVIEWED"])),
                   ranking_disposition="RANKED" if linked[key] else "UNRANKED", rankings=linked[key],
                   project_results=results, proposal_boundaries=proposals[key],
                   provenance=dict(member=member, context=snapshot["contexts"].get(member["context_id"]),
                                   membership_judgment=judgments.get(key), interpretation_ids=interpretation_ids))
        rows.append(row)
    result = dict(version=VERSION, implementation_sha256=code_digest(), request=primitive(request),
                  scope="all-members-of-explicitly-declared-roster-snapshot", research_only=True,
                  membership_complete=membership_complete, input_count=len(members), output_rows=len(rows),
                  counts={field: dict(sorted(Counter(r[field] for r in rows if r[field] is not None).items()))
                          for field in ("membership_disposition", "ranking_disposition", "input_status", "execution_status")},
                  rankings=ranking_summaries, rows=rows,
                  scientific_activation=False, clinical_validity="not_established", evaluation="NOT_PERFORMED")
    _bounded(result)
    return result


def persist(repo, request: dict) -> dict:
    with repo.atomic():
        result = compute(repo, request)
        sha = repo.add_artifact(canonical_json(result).encode("utf-8"))
    return dict(artifact_sha256=sha, status="ACCOUNTED_FOR_REVIEW", members=result["input_count"], counts=result["counts"])


def replay(repo, artifact_sha256: str) -> dict:
    _sha(artifact_sha256)
    stored = json.loads(repo.artifact(artifact_sha256))
    if stored.get("version") != VERSION or stored.get("implementation_sha256") != code_digest():
        raise ContractError("Cohort report requires corresponding code; prepare a new revision")
    actual = compute(repo, stored["request"])
    if canonical_json(actual) != canonical_json(stored):
        raise IntegrityError("Whole-cohort report recomputation mismatch")
    return actual


def report(repo, artifact_sha256: str, *, include_private: bool = False) -> dict:
    if type(include_private) is not bool:
        raise ContractError("Explicit privacy flag required")
    result = primitive(replay(repo, artifact_sha256))
    result["schema_version"] = result.pop("version")
    result["privacy"] = "local-identifiers-included" if include_private else "identifiers-omitted"
    result["validation"] = dict(replay="MATCH", clinical_validity="not_established")
    if include_private:
        result["artifact_sha256"] = artifact_sha256
    else:
        for name in ("request", "implementation_sha256"):
            result.pop(name)
        for ranking in result["rankings"]:
            ranking.pop("artifact_sha256")
        for row in result["rows"]:
            row.pop("provenance")
    return freeze(result)


def render(report: dict, format: str = "json"):
    fields = ("record", "kind", "context_present", "input_status", "execution_status", "family_review_decision",
              "membership_disposition", "reasons", "ranking_disposition", "rankings", "project_results", "proposal_boundaries")
    if report["privacy"] == "local-identifiers-included":
        fields += ("provenance",)

    def cell(value):
        return value if isinstance(value, str) else canonical_json(value)

    if format == "json":
        body = canonical_json(report)
    elif format == "tsv":
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(fields)
        for row in report["rows"]:
            values = [cell(row[f]) for f in fields]
            writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) or v.startswith(("\t", "\r", "\n"))
                             else v for v in values])
        body = stream.getvalue()
    elif format == "html":
        body = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Research cohort report</title>'
                '</head><body><h1>Whole declared roster: research only</h1>'
                '<p>Clinical validity not established. Membership and ranking do not approve evidence.</p>'
                '<p>Members: ' + str(report["input_count"]) + '</p><table><thead><tr>')
        body += ''.join('<th>' + html.escape(f) + '</th>' for f in fields) + '</tr></thead><tbody>'
        for row in report["rows"]:
            body += '<tr>' + ''.join('<td>' + html.escape(cell(row[f])) + '</td>' for f in fields) + '</tr>'
        body += '</tbody></table></body></html>'
    else:
        raise ContractError("Unsupported cohort report format")
    data = body.encode("utf-8")
    manifest = dict(format=format, sha256=hashlib.sha256(data).hexdigest(), bytes=len(data), rows=report["output_rows"],
                    report_sha256=hashlib.sha256(canonical_json(report).encode("utf-8")).hexdigest(),
                    scope=report["scope"], counts=report["counts"], research_only=True)
    return data, freeze(manifest)
