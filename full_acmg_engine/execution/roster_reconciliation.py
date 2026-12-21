"""C11: complete declared-roster accounting, never cross-context scoring."""
from collections import Counter
from datetime import date
from itertools import combinations
import json

from . import code_digest, family_observations
from .contexts import context_ledger, replay_contexts
from ..errors import ContractError
from ..models import InterpretationContext, SourceRecord, text
from ..serialization import canonical_json, primitive, stable_id
from ..storage import IntegrityError

INVENTORY = "reconciliation-roster-v1"
REVIEW = "reconciliation-roster-review-v1"
MAX_MEMBERS = 128
MAX_BYTES = 2 * 1024 * 1024
RELATIONS = {"SAME_OBSERVATION", "DEPENDENT", "INDEPENDENT", "UNKNOWN"}


def _exact(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        raise ContractError("Exact roster reconciliation fields required")


def _ids(values, name, limit=MAX_MEMBERS):
    if type(values) is not list or len(values) > limit:
        raise ContractError("Bounded %s list required" % name)
    for value in values:
        text(value, name)
    if len(set(values)) != len(values):
        raise ContractError("Duplicate %s" % name)
    return set(values)


def _bounded(value):
    if len(canonical_json(value).encode("utf-8")) > MAX_BYTES:
        raise ContractError("Roster reconciliation exceeds byte limit")


def _sources(repo, values):
    ids = _ids(values, "assertion sources")
    if not ids:
        raise ContractError("Source-linked substantive review required")
    for key in ids:
        source = SourceRecord(**repo.get(key))
        if source.record_id != key:
            raise IntegrityError("Review source identity mismatch")
        repo.artifact(source.artifact_sha256)


def _member(kind, binding, context_id, facts, sources, upstream, blockers, tokens):
    return dict(member_id=stable_id(INVENTORY + "-member", [kind, binding]),
        kind=kind, binding=binding, context_id=context_id, fact_ids=sorted(facts),
        source_ids=sorted(set(sources)), upstream=primitive(upstream),
        blockers=sorted(set(blockers)), reuse_tokens=sorted(set(tokens)))


def compute_inventory(repo, request: dict) -> dict:
    """Expand all selected workflow children and all declared review ancestors."""
    _exact(request, ("version", "roster_id", "family_review_sha256", "workflow_ids"))
    _bounded(request)
    if request["version"] != INVENTORY:
        raise ContractError("Explicit roster version required")
    text(request["roster_id"], "roster_id")
    family = _ids(request["family_review_sha256"], "family reviews")
    workflows = _ids(request["workflow_ids"], "workflow IDs", 16)
    if not family and not workflows:
        raise ContractError("Nonempty declared roster required")
    members, reviews, contexts = [], {}, {}
    pending = sorted(family)
    while pending:
        sha = pending.pop()
        if sha in reviews:
            continue
        if len(reviews) >= MAX_MEMBERS:
            raise ContractError("Review ancestry exceeds roster limit")
        family_observations.replay_review(repo, sha)
        review = json.loads(repo.artifact(sha))
        reviews[sha] = review
        previous = review["request"]["previous_review_sha256"]
        if previous is not None:
            pending.append(previous)
    superseded = {r["request"]["previous_review_sha256"] for r in reviews.values()}
    heads = {}
    for sha, review in reviews.items():
        if sha not in superseded:
            heads.setdefault(review["request"]["proposal_sha256"], []).append(sha)
    for sha, review in sorted(reviews.items()):
        key = review["request"]["proposal_sha256"]
        proposal = family_observations.proposal(repo, key)
        context = proposal["request"]["context_id"]
        reasons = []
        if sha in superseded:
            reasons.append("SUPERSEDED_REVIEW")
        if len(heads[key]) > 1:
            reasons.append("CONFLICTING_REVIEW_HEADS")
        if review["request"]["decision"] != "ACCEPT":
            reasons.append("REVIEW_NOT_ACCEPTED")
        tokens = ["receipt:" + r["source_id"] for r in proposal["selected"]]
        members.append(_member("FAMILY_REVIEW", {"review_sha256": sha}, context,
            review["fact_ids"], proposal["source_ids"] + [review["review_source_id"]],
            dict(decision=review["request"]["decision"], proposal_sha256=key,
                 proposal_kind=proposal["request"]["kind"]), reasons, tokens))
    for workflow in sorted(workflows):
        if replay_contexts(repo, workflow)["status"] != "MATCH":
            raise ContractError("Workflow must pass retained replay before roster inclusion")
        ledger = context_ledger(repo, workflow)
        for parent in ledger["parents"]:
            # Even inputs without any valid context remain accountable.
            children = parent["children"] or [None]
            for child in children:
                binding = dict(workflow_id=workflow, input_id=parent["input_id"],
                               child_id=child["child_id"] if child else None)
                context = child.get("context_id") if child else None
                facts, sources, tokens = [], [], []
                if parent["source_id"]:
                    sources.append(parent["source_id"])
                    tokens.append("receipt:" + parent["source_id"])
                reasons = list(parent["reason_codes"])
                upstream = dict(input_status=parent["input_status"],
                    status=child["status"] if child else "NO_CONTEXT", candidate=None)
                if not context or not child or child["status"] != "CLASSIFIED":
                    reasons.append("UPSTREAM_REVIEW_REQUIRED")
                if child and child.get("scn1a_candidate"):
                    candidate = json.loads(repo.artifact(child["scn1a_candidate"]["artifact_sha256"]))
                    upstream["candidate"] = candidate
                    facts = candidate["dependency_fact_ids"]
                    sources.extend(candidate["source_ids"])
                    tokens.extend("scn1a-event:" + e["family_event_id"] for e in candidate["events"])
                    reasons.append("SCN1A_PROPOSAL_ONLY")
                members.append(_member("CONTEXT_CHILD", binding, context, facts, sources,
                                       upstream, reasons, tokens))
                if len(members) > MAX_MEMBERS:
                    raise ContractError("Roster member limit exceeded; no truncation")
    for member in members:
        if member["source_ids"]:
            _sources(repo, member["source_ids"])
        key = member["context_id"]
        if key is not None and key not in contexts:
            context = InterpretationContext(**repo.get(key))
            if context.context_id != key:
                raise IntegrityError("Roster context identity mismatch")
            contexts[key] = primitive(context)
    result = dict(version=INVENTORY, implementation_sha256=code_digest(), request=primitive(request),
                  members=sorted(members, key=lambda m: m["member_id"]), contexts=contexts)
    _bounded(result)
    return result


def inventory(repo, request: dict) -> dict:
    with repo.atomic():
        value = compute_inventory(repo, request)
        sha = repo.add_artifact(canonical_json(value).encode("utf-8"))
    return dict(inventory_sha256=sha, member_count=len(value["members"]), status="REVIEW_REQUIRED")


def load_inventory(repo, sha: str) -> dict:
    stored = json.loads(repo.artifact(sha))
    if stored.get("version") != INVENTORY or stored.get("implementation_sha256") != code_digest():
        raise ContractError("Changed roster implementation; explicit new inventory required")
    actual = compute_inventory(repo, stored["request"])
    if canonical_json(actual) != canonical_json(stored):
        raise IntegrityError("Roster failed retained recomputation")
    return actual


def compute_review(repo, request: dict) -> dict:
    _exact(request, ("version", "inventory_sha256", "reviewer_id", "reviewed_on", "rationale",
                     "source_ids", "membership_complete", "decisions", "relations"))
    _bounded(request)
    if request["version"] != REVIEW:
        raise ContractError("Explicit roster review version required")
    for name in ("reviewer_id", "reviewed_on", "rationale"):
        text(request[name], name)
    if date.fromisoformat(request["reviewed_on"]).isoformat() != request["reviewed_on"]:
        raise ContractError("Canonical review date required")
    if request["membership_complete"] is not None and type(request["membership_complete"]) is not bool:
        raise ContractError("Explicit true/false/unknown membership review required")
    _sources(repo, request["source_ids"])
    snapshot = load_inventory(repo, request["inventory_sha256"])
    members = {m["member_id"]: m for m in snapshot["members"]}
    if type(request["decisions"]) is not list or len(request["decisions"]) != len(members):
        raise ContractError("Exactly one decision for every roster member required")
    decisions, keys = {}, {}
    for decision in request["decisions"]:
        _exact(decision, ("member_id", "decision", "observation_keys", "source_ids", "rationale"))
        key = decision["member_id"]
        if key not in members or key in decisions or decision["decision"] not in ("INCLUDE", "EXCLUDE", "DEFER"):
            raise ContractError("Duplicate, foreign or invalid roster decision")
        text(decision["rationale"], "membership rationale")
        _sources(repo, decision["source_ids"])
        keys[key] = _ids(decision["observation_keys"], "curated observation keys")
        decisions[key] = decision
    if type(request["relations"]) is not list or len(request["relations"]) > 8128:
        raise ContractError("Bounded roster relations required")
    edges = {}
    for relation in request["relations"]:
        _exact(relation, ("left", "right", "relation", "source_ids", "rationale"))
        pair = tuple(sorted((relation["left"], relation["right"])))
        if pair[0] == pair[1] or not set(pair) <= set(members) or relation["relation"] not in RELATIONS:
            raise ContractError("Invalid roster relation")
        text(relation["rationale"], "relation rationale")
        _sources(repo, relation["source_ids"])
        signature = canonical_json(relation)
        values = edges.setdefault(pair, {})
        if signature in values:
            raise ContractError("Duplicate relation assertion")
        values[signature] = relation["relation"]
    roots = {key: key for key in members}
    def root(key):
        while roots[key] != key:
            key = roots[key]
        return key
    def same(left, right):
        a, b = sorted((root(left), root(right)))
        roots[b] = a
    for (a, b), assertions in edges.items():
        if "SAME_OBSERVATION" in assertions.values():
            same(a, b)
    for a, b in combinations(sorted(members), 2):
        if keys[a] & keys[b] or set(members[a]["fact_ids"]) & set(members[b]["fact_ids"]):
            same(a, b)
    blockers = {key: set() for key in members}
    active = {key for key in decisions if decisions[key]["decision"] == "INCLUDE"}
    for key in active:
        blockers[key].update(members[key]["blockers"])
        if not keys[key]:
            blockers[key].add("OBSERVATION_IDENTITY_UNKNOWN")
        if request["membership_complete"] is not True:
            blockers[key].add("MEMBERSHIP_UNRESOLVED")
    # Conflicting assertions remain conflicts even when one endpoint is excluded.
    conflicts = set()
    grouped = {}
    for (a, b), assertions in edges.items():
        values = set(assertions.values())
        group_pair = tuple(sorted((root(a), root(b))))
        grouped.setdefault(group_pair, set()).update(values)
        if ("INDEPENDENT" in values and (root(a) == root(b) or "DEPENDENT" in values)):
            conflicts.update((root(a), root(b)))
    for pair, values in grouped.items():
        if {"INDEPENDENT", "DEPENDENT"} <= values:
            conflicts.update(pair)
    for group in set(root(k) for k in members):
        alleles = {snapshot["contexts"][members[k]["context_id"]]["allele_id"]
                   for k in members if root(k) == group and members[k]["context_id"] is not None}
        if len(alleles) > 1:
            conflicts.add(group)
    group_tokens = {}
    for key, member in members.items():
        group_tokens.setdefault(root(key), set()).update(member["reuse_tokens"])
    pairs = []
    for a, b in combinations(sorted(active), 2):
        values = grouped.get(tuple(sorted((root(a), root(b)))), set())
        reused = group_tokens[root(a)] & group_tokens[root(b)]
        relation = ("CONFLICT" if root(a) in conflicts or root(b) in conflicts else
                    "SAME_OBSERVATION" if root(a) == root(b) else
                    "DEPENDENT" if reused or values == {"DEPENDENT"} else
                    "INDEPENDENT" if values == {"INDEPENDENT"} else "UNKNOWN")
        if reused and "INDEPENDENT" in values:
            relation = "CONFLICT"
        pairs.append(dict(left=a, right=b, relation=relation))
        if relation != "INDEPENDENT":
            for key in (a, b):
                blockers[key].add("OBSERVATIONS_" + relation)
    for key in active:
        if root(key) in conflicts:
            blockers[key].add("IDENTITY_RELATION_CONFLICT")
    rows = []
    for key in sorted(members):
        decision = decisions[key]["decision"]
        disposition = ("EXCLUDED" if decision == "EXCLUDE" else
                       "DEFERRED" if decision == "DEFER" else
                       "REVIEW_REQUIRED" if blockers[key] else "RECONCILED_FOR_REVIEW")
        rows.append(dict(member_id=key, context_id=members[key]["context_id"],
                         disposition=disposition, reasons=sorted(blockers[key]),
                         fact_ids=members[key]["fact_ids"]))
    unresolved = request["membership_complete"] is not True or any(
        r["disposition"] in ("DEFERRED", "REVIEW_REQUIRED") for r in rows)
    result = dict(version=REVIEW, implementation_sha256=code_digest(), request=primitive(request),
        status="REVIEW_REQUIRED" if unresolved else "RECONCILED_FOR_REVIEW", members=rows,
        counts=dict(sorted(Counter(r["disposition"] for r in rows).items())), pairs=pairs,
        aggregate_points=None, proposed_strength="NONE", applied_strength="NONE", classification=None)
    _bounded(result)
    return result


def review(repo, request: dict) -> dict:
    with repo.atomic():
        result = compute_review(repo, request)
        sha = repo.add_artifact(canonical_json(result).encode("utf-8"))
    return dict(review_sha256=sha, status=result["status"], counts=result["counts"], applied_strength="NONE")


def replay(repo, sha: str) -> dict:
    stored = json.loads(repo.artifact(sha))
    if stored.get("version") != REVIEW or stored.get("implementation_sha256") != code_digest():
        raise ContractError("Changed roster review implementation")
    actual = compute_review(repo, stored["request"])
    if canonical_json(actual) != canonical_json(stored):
        raise IntegrityError("Roster review failed retained recomputation")
    return dict(review_sha256=sha, status="MATCH", review_status=actual["status"], counts=actual["counts"])


def report(repo, sha: str, include_private: bool = False) -> dict:
    result = replay(repo, sha)
    if include_private:
        stored = json.loads(repo.artifact(sha))
        return dict(stored, inventory=load_inventory(repo, stored["request"]["inventory_sha256"]))
    return dict(result, aggregate_points=None, applied_strength="NONE", classification=None)
