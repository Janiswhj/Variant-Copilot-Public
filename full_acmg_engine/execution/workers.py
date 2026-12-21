"""Bounded local process workers for already stored assessment requests."""

from concurrent.futures import ProcessPoolExecutor, as_completed
import multiprocessing
import json
from pathlib import Path
import sqlite3

from ..errors import ContractError
from ..serialization import canonical_json, primitive, freeze
from ..storage import Repository
from . import execute, code_digest

VERSION = "execution-batch-v1"


def _worker(path: str, request: dict, expected_code: str, lease_seconds: int) -> dict:
    try:
        if code_digest() != expected_code:
            raise ContractError("Worker code differs from coordinator")
        conn = sqlite3.connect(Path(path).as_uri() + "?mode=rw", uri=True, timeout=30)
        try:
            return primitive(execute(Repository(conn), request, lease_seconds=lease_seconds))
        finally:
            conn.close()
    except Exception as exc:
        return {"status": "FAILED", "reason": "WORKER_ERROR", "error_type": type(exc).__name__}


def run_batch(database, requests: list, *, workers: int = 2, lease_seconds: int = 300):
    """Account for every request; do not auto-retry busy, failed or fenced work."""
    if type(workers) is not int or not 1 <= workers <= 8:
        raise ContractError("Explicit worker count 1..8 required")
    if type(requests) is not list or not 1 <= len(requests) <= 1000 or any(type(r) is not dict for r in requests):
        raise ContractError("Bounded nonempty execution request list required")
    if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
        raise ContractError("Lease duration must be integer 1..3600 seconds")
    snapshot = canonical_json(requests).encode("utf-8")
    if len(snapshot) > 8 * 1024 * 1024:
        raise ContractError("Batch input exceeds 8 MiB")
    requests = json.loads(snapshot)
    path, code = Path(database).resolve(), code_digest()
    # Fail without creating a database or migrating one implicitly.
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30)
    try:
        Repository(conn).check_integrity()
    finally:
        conn.close()
    rows = [None] * len(requests)
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        futures = {}
        for index, request in enumerate(requests):
            try:
                futures[pool.submit(_worker, str(path), request, code, lease_seconds)] = index
            except Exception as exc:
                rows[index] = {"input_index": index, "result": {
                    "status": "INTERRUPTED", "reason": "WORKER_SUBMISSION_FAILED",
                    "error_type": type(exc).__name__}}
        for future in as_completed(futures):
            index = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                result = {"status": "INTERRUPTED", "reason": "WORKER_RESULT_UNAVAILABLE",
                          "error_type": type(exc).__name__}
            rows[index] = {"input_index": index, "result": result}
    payload = {"version": VERSION, "implementation_sha256": code, "workers": workers,
               "lease_seconds": lease_seconds, "requests": requests, "rows": rows,
               "input_count": len(requests), "output_count": len(rows),
               "status": "COMPLETED" if all(row["result"]["status"] == "COMPLETED" for row in rows) else "PARTIAL"}
    body = canonical_json(payload).encode("utf-8")
    if len(body) > 32 * 1024 * 1024:
        raise ContractError("Batch ledger exceeds 32 MiB; child executions remain retained")
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30)
    try:
        sha = Repository(conn).add_artifact(body)
    finally:
        conn.close()
    return freeze({"status": payload["status"], "artifact_sha256": sha,
                   "input_count": len(requests), "output_count": len(rows), "rows": rows})
