"""Opt-in v2 batch dispatch with durable, fenced progress checkpoints."""
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
import multiprocessing
from pathlib import Path
import sqlite3

from ..errors import ContractError
from ..serialization import canonical_json, freeze, primitive
from ..storage import Repository
from ..storage.batches import save_batch, read_batch
from ..storage.batch_progress import append_event, read_progress
from ..storage.batch_retries import policy as retry_budget_policy, read_retry_history, reserve_retry, SAFE_REASONS
from ..storage.coordinators import claim, renew, release, status as coordinator_status
from ..storage.leases import LeaseLost
from .workers import _worker


def _receipt(batch_id, progress):
    terminal = progress["terminal"]
    if terminal is None:
        return None
    rows = terminal["rows"]
    return freeze({"batch_id": batch_id, "attempt_id": terminal["attempt_id"],
                   "artifact_sha256": progress["terminal_artifact_sha256"],
                   "status": terminal["status"], "input_count": len(rows),
                   "output_count": len(rows), "rows": rows})


def _same_result(left, right):
    return left is not None and right is not None and canonical_json(left) == canonical_json(right)


def run_durable_batch(database, requests: list, *, workers: int = 2, lease_seconds: int = 300):
    """Dispatch a retained v2 batch once; explicit recovery/resume is separate.

    Operational failures are checkpointed and yield PARTIAL, never scientific
    evidence. A crash may leave an unterminated attempt and completed children;
    the retained slot IDs make those children discoverable for explicit resume.
    """
    from ..storage.coordinators import _limits
    _limits(lease_seconds, workers)
    path = Path(database).resolve()
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30)
    try:
        repo = Repository(conn)
        if conn.in_transaction:
            raise ContractError("Batch dispatch requires committed connection")
        batch_id = save_batch(repo, requests)
        batch = read_batch(repo, batch_id)
        progress = read_progress(repo, batch_id)
        prior = _receipt(batch_id, progress)
        previous = coordinator_status(repo, batch_id)
        if (previous is not None and previous["state"] == "ACTIVE" and
                (progress["terminal"] is None or progress["terminal"]["attempt_id"] != previous["attempt_id"])):
            return freeze({"batch_id": batch_id, "status": "BUSY", "reason": "LIVE_COORDINATOR_LEASE"})
        if prior is not None:
            return prior
        if previous is not None:
            return freeze({"batch_id": batch_id, "status": "BUSY" if previous["state"] == "ACTIVE"
                           else "RECOVERY_REQUIRED", "reason": "EXPLICIT_RESUME_REQUIRED"
                           if previous["state"] != "ACTIVE" else "LIVE_COORDINATOR_LEASE"})
        token = claim(repo, batch_id, seconds=lease_seconds, workers=workers)
        if token is None:
            return freeze({"batch_id": batch_id, "status": "BUSY", "reason": "LIVE_COORDINATOR_LEASE"})
        try:
            slots = batch["slots"]
            child_slots = {}
            for slot in slots:
                index = slot["slot_index"]
                if slot["disposition"] == "PENDING":
                    append_event(repo, token, "DISPATCH_INTENT", index, child_run_id=slot["child_run_id"])
                    child_slots.setdefault(slot["child_run_id"], []).append(slot)
                else:
                    append_event(repo, token, "CHECKPOINT", index, child_run_id=slot["child_run_id"],
                                 result={"status": slot["disposition"], "reason": slot["reason"]})
            with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn")) as pool:
                futures = {}
                for child_id, group in child_slots.items():
                    try:
                        future = pool.submit(_worker, str(path), primitive(group[0]["request"]),
                                             batch["definition"]["implementation_sha256"], lease_seconds)
                        futures[future] = (child_id, group)
                    except Exception as exc:
                        result = {"status": "INTERRUPTED", "reason": "WORKER_SUBMISSION_FAILED",
                                  "error_type": type(exc).__name__}
                        for slot in group:
                            append_event(repo, token, "CHECKPOINT", slot["slot_index"],
                                         child_run_id=child_id, result=result)
                while futures:
                    done, _ = wait(futures, timeout=min(1.0, lease_seconds / 4),
                                   return_when=FIRST_COMPLETED)
                    renew(repo, token, seconds=lease_seconds)
                    for future in done:
                        child_id, group = futures.pop(future)
                        try:
                            result = future.result()
                        except Exception as exc:
                            result = {"status": "INTERRUPTED", "reason": "WORKER_RESULT_UNAVAILABLE",
                                      "error_type": type(exc).__name__}
                        if result.get("status") == "COMPLETED":
                            if result.get("execution_run_id") != child_id:
                                raise ContractError("Worker returned wrong child identity")
                        for slot in group:
                            append_event(repo, token, "CHECKPOINT", slot["slot_index"],
                                         child_run_id=child_id, result=result)
            progress = read_progress(repo, batch_id)
            rows = primitive(progress["checkpoints"])
            status = "COMPLETED" if all(row["result"]["status"] == "COMPLETED" for row in rows) else "PARTIAL"
            append_event(repo, token, "TERMINAL", rows=rows, status=status)
            return _receipt(batch_id, read_progress(repo, batch_id))
        finally:
            try:
                release(repo, token)
            except LeaseLost:
                pass
    finally:
        conn.close()


def _child_observation(repository, child_id):
    """Read retained child outcome and lease; do not infer death from RUNNING."""
    from . import status as execution_status
    from ..storage.leases import lease_status
    try:
        history = execution_status(repository, child_id)
    except ContractError as exc:
        if str(exc) != "Unknown execution run":
            raise
        return None, lease_status(repository, child_id)
    records = [record for record in history["attempt_records"] if record.get("status")]
    completed = [record for record in records if record["status"] == "COMPLETED"]
    if completed:
        from .replay import replay_execution
        if replay_execution(repository, child_id)["status"] != "MATCH":
            raise ContractError("Completed child failed retained numerical replay")
        return primitive({key: value for key, value in completed[-1].items() if key != "manifest_id"}), history["lease"]
    last = records[-1] if records else None
    return (primitive({key: value for key, value in last.items() if key != "manifest_id"})
            if last is not None else None), history["lease"]


def resume_durable_batch(database, batch_id: str, *, retry_slots=(), workers: int = 2,
                         lease_seconds: int = 300, _retry_policy=None):
    """Explicitly reconcile a v2 batch; retry failed child groups only by selection."""
    from ..storage.coordinators import _limits
    _limits(lease_seconds, workers)
    if type(retry_slots) not in (list, tuple) or any(type(i) is not int for i in retry_slots):
        raise ContractError("retry_slots must be explicit integer slot indices")
    selected = set(retry_slots)
    if len(selected) != len(retry_slots):
        raise ContractError("Duplicate retry slot index")
    if _retry_policy is not None and selected:
        raise ContractError("Bounded operational retries cannot mix with manual slot selection")
    path = Path(database).resolve()
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30)
    try:
        repo = Repository(conn)
        repo.check_integrity()
        batch = read_batch(repo, batch_id)
        if any(i < 0 or i >= len(batch["slots"]) for i in selected):
            raise ContractError("Unknown retry slot index")
        owner = coordinator_status(repo, batch_id)
        if _retry_policy is not None and owner is None:
            return freeze({"batch_id": batch_id, "status": "RETRY_NOT_ELIGIBLE",
                           "reason": "NO_PRIOR_BATCH_ATTEMPT"})
        if owner is not None and owner["state"] == "ACTIVE":
            return freeze({"batch_id": batch_id, "status": "BUSY", "reason": "LIVE_COORDINATOR_LEASE"})
        progress = read_progress(repo, batch_id)
        retry_history = read_retry_history(repo, batch_id)
        if (_retry_policy is not None and retry_history["policy"] is not None and
                retry_history["policy"] != _retry_policy):
            raise ContractError("Retained retry policy cannot be changed")
        remaining_total = (_retry_policy["max_total"] - retry_history["total"]
                           if _retry_policy is not None else 0)
        retry_children = set()
        exhausted = []
        checkpoints = {row["slot_index"]: row["result"] for row in progress["checkpoints"]}
        groups = {}
        for slot in batch["slots"]:
            if slot["disposition"] == "PENDING":
                groups.setdefault(slot["child_run_id"], []).append(slot)
            elif slot["slot_index"] in selected:
                raise ContractError("Cannot retry an initially invalid or blocked slot")
        plans, required = {}, []
        for child_id, group in groups.items():
            indices = {slot["slot_index"] for slot in group}
            selected_group = indices & selected
            if selected_group and selected_group != indices:
                raise ContractError("Select all duplicate slots sharing a child")
            try:
                retained, lease = _child_observation(repo, child_id)
            except ContractError as exc:
                if str(exc) != "Completed child failed retained numerical replay":
                    raise
                return freeze({"batch_id": batch_id, "status": "BLOCKED",
                               "reason": "CHILD_REPLAY_MISMATCH", "child_run_id": child_id})
            current = [checkpoints.get(i) for i in sorted(indices)]
            if retained is not None and retained["status"] == "COMPLETED":
                if selected_group:
                    raise ContractError("Completed child cannot be retried")
                plans[child_id] = ("CHECKPOINT", group, retained)
            elif lease is not None and lease["state"] == "ACTIVE":
                if selected_group:
                    raise ContractError("Live child cannot be retried")
                plans[child_id] = ("CHECKPOINT", group, {"status": "WAITING_CHILD",
                                                       "reason": "LIVE_EXECUTION_LEASE"})
            else:
                failed = (retained is not None and retained["status"] in ("FAILED", "CANCELLED")
                          or any(item is not None and item["status"] in
                                 ("FAILED", "CANCELLED", "FENCED", "INTERRUPTED") for item in current))
                if failed and _retry_policy is not None and not selected_group:
                    eligible = (retained is None and all(
                        item is not None and item.get("status") == "INTERRUPTED"
                        and item.get("reason") in SAFE_REASONS for item in current)
                        and len({item["reason"] for item in current}) == 1)
                    if eligible:
                        if (retry_history["counts"].get(child_id, 0) < _retry_policy["max_per_child"]
                                and remaining_total > 0):
                            selected_group = indices
                            retry_children.add(child_id)
                            remaining_total -= 1
                        else:
                            exhausted.extend(sorted(indices))
                if failed and not selected_group:
                    required.extend(sorted(indices))
                    plans[child_id] = ("KEEP", group, retained)
                else:
                    if selected_group and not failed:
                        raise ContractError("Selected child has no failed or interrupted outcome")
                    plans[child_id] = ("DISPATCH", group, None)
        dispatchable = {slot["slot_index"] for action, group, _ in plans.values()
                        if action == "DISPATCH" for slot in group}
        if selected - dispatchable:
            raise ContractError("Retry selection does not match dispatchable failed work")
        needs_change = any(plan[0] == "DISPATCH" or any(
            not _same_result(checkpoints.get(slot["slot_index"]), plan[2]) for slot in plan[1])
            for plan in plans.values() if plan[0] != "KEEP")
        needs_change = needs_change or any(slot["slot_index"] not in checkpoints
                                     for slot in batch["slots"] if slot["disposition"] != "PENDING")
        if progress["terminal"] is not None and not needs_change:
            if exhausted:
                return freeze({"batch_id": batch_id, "status": "RETRY_BUDGET_EXHAUSTED",
                               "slot_indices": exhausted})
            if required:
                return freeze({"batch_id": batch_id, "status": "RETRY_SELECTION_REQUIRED",
                               "slot_indices": required})
            return _receipt(batch_id, progress)
        token = claim(repo, batch_id, seconds=lease_seconds, workers=workers)
        if token is None:
            return freeze({"batch_id": batch_id, "status": "BUSY", "reason": "LIVE_COORDINATOR_LEASE"})
        try:
            dispatch = {}
            for slot in batch["slots"]:
                if slot["disposition"] != "PENDING" and slot["slot_index"] not in checkpoints:
                    append_event(repo, token, "CHECKPOINT", slot["slot_index"],
                                 child_run_id=slot["child_run_id"],
                                 result={"status": slot["disposition"], "reason": slot["reason"]})
            intent_indices = {event["slot_index"] for event in progress["events"]
                              if event["event"] == "DISPATCH_INTENT"}
            for child_id, (action, group, result) in plans.items():
                if action == "KEEP":
                    for slot in group:
                        if slot["slot_index"] not in checkpoints:
                            if slot["slot_index"] not in intent_indices:
                                append_event(repo, token, "DISPATCH_INTENT", slot["slot_index"],
                                             child_run_id=child_id)
                            fallback = (result if result is not None and result["status"] in
                                        ("FAILED", "CANCELLED") else
                                        {"status": "INTERRUPTED", "reason": "NO_CHILD_RESULT"})
                            append_event(repo, token, "CHECKPOINT", slot["slot_index"],
                                         child_run_id=child_id, result=fallback)
                    continue
                for slot in group:
                    if action == "DISPATCH" or slot["slot_index"] not in intent_indices:
                        append_event(repo, token, "DISPATCH_INTENT", slot["slot_index"],
                                     child_run_id=child_id)
                    if action == "CHECKPOINT" and not _same_result(
                            checkpoints.get(slot["slot_index"]), result):
                        append_event(repo, token, "CHECKPOINT", slot["slot_index"],
                                     child_run_id=child_id, result=result)
                if action == "DISPATCH":
                    if child_id in retry_children:
                        reserve_retry(repo, token, child_id, group[0]["slot_index"], _retry_policy)
                    dispatch[child_id] = group
            if dispatch:
                with ProcessPoolExecutor(max_workers=workers,
                                         mp_context=multiprocessing.get_context("spawn")) as pool:
                    futures = {}
                    for child_id, group in dispatch.items():
                        try:
                            future = pool.submit(_worker, str(path), primitive(group[0]["request"]),
                                                 batch["definition"]["implementation_sha256"], lease_seconds)
                            futures[future] = (child_id, group)
                        except Exception as exc:
                            result = {"status": "INTERRUPTED", "reason": "WORKER_SUBMISSION_FAILED",
                                      "error_type": type(exc).__name__}
                            for slot in group:
                                append_event(repo, token, "CHECKPOINT", slot["slot_index"],
                                             child_run_id=child_id, result=result)
                    while futures:
                        done, _ = wait(futures, timeout=min(1.0, lease_seconds / 4),
                                       return_when=FIRST_COMPLETED)
                        renew(repo, token, seconds=lease_seconds)
                        for future in done:
                            child_id, group = futures.pop(future)
                            try:
                                result = future.result()
                            except Exception as exc:
                                result = {"status": "INTERRUPTED", "reason": "WORKER_RESULT_UNAVAILABLE",
                                          "error_type": type(exc).__name__}
                            if result.get("status") == "COMPLETED" and result.get("execution_run_id") != child_id:
                                raise ContractError("Worker returned wrong child identity")
                            for slot in group:
                                append_event(repo, token, "CHECKPOINT", slot["slot_index"],
                                             child_run_id=child_id, result=result)
            rows = primitive(read_progress(repo, batch_id)["checkpoints"])
            status = "COMPLETED" if all(row["result"]["status"] == "COMPLETED" for row in rows) else "PARTIAL"
            append_event(repo, token, "TERMINAL", rows=rows, status=status)
            return _receipt(batch_id, read_progress(repo, batch_id))
        finally:
            try:
                release(repo, token)
            except LeaseLost:
                pass
    finally:
        conn.close()


def retry_durable_batch(database, batch_id: str, *, max_retries_per_child: int,
                        max_total_retries: int, workers: int = 2, lease_seconds: int = 300):
    """Opt-in one-pass retry of allowlisted operational interruptions only."""
    budget = retry_budget_policy(max_retries_per_child, max_total_retries)
    return resume_durable_batch(database, batch_id, workers=workers,
                                lease_seconds=lease_seconds, _retry_policy=budget)
