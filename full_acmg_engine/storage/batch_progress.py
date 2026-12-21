"""Append-only, coordinator-fenced dispatch and slot checkpoint receipts."""
import json

from ..errors import ContractError
from ..serialization import canonical_json, freeze
from .batches import read_batch
from .coordinators import fenced, CoordinatorToken
from .repository import IntegrityError

VERSION = "batch-progress-v1"
KINDS = {"DISPATCH_INTENT", "CHECKPOINT", "TERMINAL"}
RESULT_STATES = {"COMPLETED", "FAILED", "CANCELLED", "FENCED", "BUSY", "INTERRUPTED",
                 "WAITING_CHILD",
                 "INVALID_REQUEST", "BLOCKED"}
CHILD_STATES = RESULT_STATES - {"INVALID_REQUEST", "BLOCKED"}


def append_event(repository, token: CoordinatorToken, event: str, slot_index=None, *,
                 child_run_id=None, result=None, rows=None, status=None):
    """Store one event and its artifact atomically; even repeats need a live fence."""
    if event not in KINDS:
        raise ContractError("Unknown batch event")
    with fenced(repository, token):
        batch = read_batch(repository, token.batch_id)
        slots = batch["slots"]
        progress = read_progress(repository, token.batch_id)
        previous_terminal = progress["terminal"]
        if previous_terminal is not None and token.generation <= previous_terminal["generation"]:
            raise ContractError("Terminal attempt cannot accept more events")
        if event == "TERMINAL":
            if slot_index is not None or child_run_id is not None or result is not None:
                raise ContractError("Terminal event has slot fields")
            expected = [item for item in progress["checkpoints"]]
            if len(expected) != len(slots) or canonical_json(rows) != canonical_json(expected):
                raise ContractError("Terminal requires every ordered checkpoint")
            expected_status = "COMPLETED" if all(
                item["result"]["status"] == "COMPLETED" for item in expected) else "PARTIAL"
            if status != expected_status:
                raise ContractError("Incorrect terminal status")
        else:
            if type(slot_index) is not int or not 0 <= slot_index < len(slots):
                raise ContractError("Known slot index required")
            slot = slots[slot_index]
            if child_run_id != slot["child_run_id"] or rows is not None or status is not None:
                raise ContractError("Slot identity mismatch")
            if event == "DISPATCH_INTENT":
                if slot["disposition"] != "PENDING" or result is not None:
                    raise ContractError("Dispatch requires pending slot")
            else:
                if type(result) is not dict or result.get("status") not in RESULT_STATES:
                    raise ContractError("Structured checkpoint result required")
                if slot["disposition"] != "PENDING" and result != {
                        "status": slot["disposition"], "reason": slot["reason"]}:
                    raise ContractError("Non-dispatchable slot disposition changed")
                if slot["disposition"] == "PENDING" and result["status"] not in CHILD_STATES:
                    raise ContractError("Child outcome cannot change initial slot disposition")
                if result["status"] == "COMPLETED":
                    if result.get("execution_run_id") != child_run_id:
                        raise ContractError("Completed child identity mismatch")
                    from ..execution.replay import replay_execution
                    if replay_execution(repository, child_run_id)["status"] != "MATCH":
                        raise ContractError("Completed child failed numerical replay")
                if slot["disposition"] == "PENDING" and not any(
                        e["event"] == "DISPATCH_INTENT" and e["slot_index"] == slot_index
                        for e in progress["events"]):
                    raise ContractError("Checkpoint requires dispatch intent")
        payload = dict(version=VERSION, batch_id=token.batch_id, attempt_id=token.attempt_id,
                       generation=token.generation, event=event, slot_index=slot_index,
                       child_run_id=child_run_id, result=result, rows=rows, status=status)
        body = canonical_json(payload).encode("utf-8")
        if len(body) > 32 * 1024 * 1024:
            raise ContractError("Batch progress artifact exceeds 32 MiB")
        existing = repository.conn.execute(
            "SELECT payload_sha256 FROM prov_batch_events WHERE batch_id=? AND attempt_id=? "
            "AND event=? AND slot_index IS ?", (token.batch_id, token.attempt_id, event, slot_index)).fetchone()
        if existing:
            if repository.artifact(existing[0]) != body:
                raise ContractError("Conflicting repeated batch event")
            return existing[0]
        sha = repository.add_artifact(body)
        repository.conn.execute(
            "INSERT INTO prov_batch_events(batch_id,attempt_id,generation,slot_index,event,payload_sha256) "
            "VALUES (?,?,?,?,?,?)", (token.batch_id, token.attempt_id, token.generation,
                                      slot_index, event, sha))
        return sha


def read_progress(repository, batch_id: str):
    """Verify event links and reconstruct latest slot accounting without mutation."""
    batch = read_batch(repository, batch_id)
    events, checkpoints, terminals, terminal, terminal_sha = [], {}, [], None, None
    last_generation = 0
    attempts = {r[0]: r[1] for r in repository.conn.execute(
        "SELECT attempt_id,generation FROM prov_batch_attempts WHERE batch_id=?", (batch_id,))}
    completed_children = None
    for attempt, generation, index, event, sha in repository.conn.execute(
            "SELECT attempt_id,generation,slot_index,event,payload_sha256 FROM prov_batch_events "
            "WHERE batch_id=? ORDER BY id", (batch_id,)):
        payload = json.loads(repository.artifact(sha))
        if (set(payload) != {"version", "batch_id", "attempt_id", "generation", "event",
                             "slot_index", "child_run_id", "result", "rows", "status"}
                or payload["version"] != VERSION or payload["batch_id"] != batch_id
                or payload["attempt_id"] != attempt or payload["generation"] != generation
                or attempts.get(attempt) != generation or payload["event"] != event
                or payload["slot_index"] != index or event not in KINDS):
            raise IntegrityError("Batch progress identity mismatch")
        if generation < last_generation:
            raise IntegrityError("Batch progress generation order mismatch")
        last_generation = generation
        if terminal is not None and generation <= terminal["generation"]:
            raise IntegrityError("Batch event follows terminal without new generation")
        if event == "TERMINAL":
            ordered = [checkpoints.get(i) for i in range(len(batch["slots"]))]
            expected = "COMPLETED" if all(x is not None and x["result"]["status"] == "COMPLETED"
                                          for x in ordered) else "PARTIAL"
            if (index is not None or payload["child_run_id"] is not None or payload["result"] is not None
                    or any(x is None for x in ordered) or payload["rows"] != ordered
                    or payload["status"] != expected):
                raise IntegrityError("Invalid terminal batch receipt")
            terminal = payload
            terminal_sha = sha
            terminals.append({"attempt_id": attempt, "generation": generation,
                              "status": payload["status"], "artifact_sha256": sha})
        else:
            if type(index) is not int or not 0 <= index < len(batch["slots"]):
                raise IntegrityError("Invalid progress slot")
            slot = batch["slots"][index]
            if (payload["child_run_id"] != slot["child_run_id"]
                    or payload["rows"] is not None or payload["status"] is not None):
                raise IntegrityError("Progress child association mismatch")
            if event == "DISPATCH_INTENT":
                if slot["disposition"] != "PENDING" or payload["result"] is not None:
                    raise IntegrityError("Invalid dispatch intent")
            else:
                result = payload["result"]
                if type(result) is not dict or result.get("status") not in RESULT_STATES:
                    raise IntegrityError("Invalid checkpoint")
                if slot["disposition"] == "PENDING":
                    if result["status"] not in CHILD_STATES:
                        raise IntegrityError("Child outcome changed initial slot disposition")
                    if not any(e["event"] == "DISPATCH_INTENT" and e["slot_index"] == index
                               for e in events):
                        raise IntegrityError("Checkpoint without dispatch intent")
                elif result != {"status": slot["disposition"], "reason": slot["reason"]}:
                    raise IntegrityError("Invalid blocked/invalid checkpoint")
                if result["status"] == "COMPLETED" and result.get("execution_run_id") != slot["child_run_id"]:
                    raise IntegrityError("Completed checkpoint child mismatch")
                if result["status"] == "COMPLETED":
                    if completed_children is None:
                        completed_children = {}
                        for (snapshot,) in repository.conn.execute(
                                "SELECT snapshot FROM prov_records WHERE kind='manifest'"):
                            versions = json.loads(snapshot)["versions"]
                            if versions.get("status") == "COMPLETED" and versions.get("execution_run_id"):
                                completed_children.setdefault(versions["execution_run_id"], []).append(versions)
                    if result not in completed_children.get(slot["child_run_id"], ()):
                        raise IntegrityError("Completed checkpoint lacks matching child receipt")
                checkpoints[index] = {"slot_index": index, "slot_id": slot["slot_id"],
                                      "child_run_id": slot["child_run_id"], "result": result}
        events.append(payload)
    return freeze({"events": events, "checkpoints": [checkpoints[i] for i in sorted(checkpoints)],
                   "terminal": terminal, "terminal_artifact_sha256": terminal_sha,
                   "terminals": terminals})
