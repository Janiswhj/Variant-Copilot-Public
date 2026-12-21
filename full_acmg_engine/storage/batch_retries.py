"""Opt-in, append-only operational retry budgets for durable batches."""
import json

from ..errors import ContractError
from ..serialization import canonical_json, freeze
from .batches import read_batch
from .coordinators import fenced
from .repository import IntegrityError

VERSION = "batch-retry-policy-v1"
SAFE_REASONS = frozenset(("WORKER_SUBMISSION_FAILED", "WORKER_RESULT_UNAVAILABLE"))


def policy(max_per_child: int, max_total: int):
    if (type(max_per_child) is not int or not 1 <= max_per_child <= 3
            or type(max_total) is not int or not 1 <= max_total <= 1000):
        raise ContractError("Retry budget must be 1..3 per child and 1..1000 total")
    return {"version": VERSION, "max_per_child": max_per_child, "max_total": max_total}


def read_retry_history(repository, batch_id):
    """Verify policy, source checkpoints and every finite reservation."""
    batch = read_batch(repository, batch_id)
    row = repository.conn.execute(
        "SELECT policy_sha256 FROM prov_batch_retry_policies WHERE batch_id=?", (batch_id,)).fetchone()
    if row is None:
        expected, sha = None, None
    else:
        sha = row[0]
        expected = json.loads(repository.artifact(sha))
        try:
            if (type(expected) is not dict or
                    expected != policy(expected["max_per_child"], expected["max_total"])):
                raise IntegrityError("Invalid retry policy")
        except (KeyError, ContractError) as exc:
            raise IntegrityError("Invalid retry policy") from exc
    children = {}
    for slot in batch["slots"]:
        if slot["disposition"] == "PENDING":
            children.setdefault(slot["child_run_id"], []).append(slot["slot_index"])
    counts = {}
    reservations = []
    rows = repository.conn.execute(
        "SELECT attempt_id,generation,child_run_id,ordinal,source_event_id,policy_sha256 "
        "FROM prov_batch_retries WHERE batch_id=? ORDER BY rowid", (batch_id,)).fetchall()
    for attempt, generation, child, ordinal, source_id, recorded_sha in rows:
        if expected is None or sha != recorded_sha or child not in children:
            raise IntegrityError("Retry policy or child association mismatch")
        source = repository.conn.execute(
            "SELECT attempt_id,generation,slot_index,event,payload_sha256 FROM prov_batch_events "
            "WHERE id=? AND batch_id=?", (source_id, batch_id)).fetchone()
        owner = repository.conn.execute(
            "SELECT generation FROM prov_batch_attempts WHERE batch_id=? AND attempt_id=?",
            (batch_id, attempt)).fetchone()
        if (source is None or owner is None or owner[0] != generation or
                source[1] >= generation or source[2] != children[child][0] or
                source[3] != "CHECKPOINT"):
            raise IntegrityError("Retry source checkpoint mismatch")
        payload = json.loads(repository.artifact(source[4]))
        if (payload.get("result", {}).get("status") != "INTERRUPTED" or
                payload["result"].get("reason") not in SAFE_REASONS or
                payload.get("child_run_id") != child):
            raise IntegrityError("Retry source is not allowlisted")
        reason = payload["result"]["reason"]
        for index in children[child]:
            latest = repository.conn.execute(
                "SELECT id,payload_sha256 FROM prov_batch_events WHERE batch_id=? AND slot_index=? "
                "AND event='CHECKPOINT' AND generation<? ORDER BY id DESC LIMIT 1",
                (batch_id, index, generation)).fetchone()
            if latest is None:
                raise IntegrityError("Retry child lacks prior checkpoint")
            if index == children[child][0] and latest[0] != source_id:
                raise IntegrityError("Retry source is not latest checkpoint")
            value = json.loads(repository.artifact(latest[1]))["result"]
            if value.get("status") != "INTERRUPTED" or value.get("reason") != reason:
                raise IntegrityError("Duplicate child retry outcomes disagree")
        counts[child] = counts.get(child, 0) + 1
        if (ordinal != counts[child] or counts[child] > expected["max_per_child"] or
                len(reservations) >= expected["max_total"]):
            raise IntegrityError("Retry budget or ordinal exceeded")
        reservations.append({"attempt_id": attempt, "generation": generation,
                             "child_run_id": child, "ordinal": ordinal,
                             "source_event_id": source_id, "reason": reason})
    return freeze({"policy": expected, "policy_sha256": sha, "reservations": reservations,
                   "counts": counts, "total": len(reservations)})


def reserve_retry(repository, token, child_run_id, source_slot_index, requested_policy):
    """Consume one retry before dispatch; a crash does not refund the budget."""
    with fenced(repository, token):
        history = read_retry_history(repository, token.batch_id)
        if history["policy"] is not None and history["policy"] != requested_policy:
            raise ContractError("Retained retry policy cannot be changed")
        if (history["counts"].get(child_run_id, 0) >= requested_policy["max_per_child"] or
                history["total"] >= requested_policy["max_total"]):
            raise ContractError("Retry budget exhausted")
        source = repository.conn.execute(
            "SELECT id,payload_sha256 FROM prov_batch_events WHERE batch_id=? AND slot_index=? "
            "AND event='CHECKPOINT' ORDER BY id DESC LIMIT 1",
            (token.batch_id, source_slot_index)).fetchone()
        if source is None:
            raise ContractError("Retry requires a retained checkpoint")
        payload = json.loads(repository.artifact(source[1]))
        if (payload["child_run_id"] != child_run_id or payload["generation"] >= token.generation or
                payload["result"].get("status") != "INTERRUPTED" or
                payload["result"].get("reason") not in SAFE_REASONS):
            raise ContractError("Retry source is not allowlisted")
        if history["policy"] is None:
            sha = repository.add_artifact(canonical_json(requested_policy).encode("utf-8"))
            repository.conn.execute("INSERT INTO prov_batch_retry_policies VALUES (?,?)",
                                    (token.batch_id, sha))
        else:
            sha = history["policy_sha256"]
        repository.conn.execute("INSERT INTO prov_batch_retries VALUES (?,?,?,?,?,?,?)",
                                (token.batch_id, token.attempt_id, token.generation, child_run_id,
                                 history["counts"].get(child_run_id, 0) + 1, source[0], sha))
        read_retry_history(repository, token.batch_id)
