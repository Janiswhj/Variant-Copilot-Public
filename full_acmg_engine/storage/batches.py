"""Atomic, append-only batch definitions. No dispatch, leases or automatic resume."""
import json
from typing import Any, Mapping

from ..errors import ContractError
from ..models import digest
from ..serialization import canonical_json, freeze, stable_id
from .repository import IntegrityError

VERSION = "execution-batch-v2"
RECOVERY_POLICY = "explicit-resume-v1"
MAX_BYTES = 8 * 1024 * 1024
MAX_INVENTORY_BYTES = 16 * 1024 * 1024


def _body(value: Any) -> bytes:
    return canonical_json(value).encode("utf-8")


def _inventory(repository, requests):
    records, artifacts, issues = {}, set(), []
    for request in requests:
        problem = None
        if request is None:
            issues.append("INVALID_REQUEST")
            continue
        roots = [(request["config_id"], "config"), (request["context_id"], "context")]
        roots.extend((key, "assessment") for key in request["assessment_ids"])
        for key, expected in roots:
            row = repository.conn.execute("SELECT kind FROM prov_records WHERE id=?", (key,)).fetchone()
            if row is None:
                problem = "DEPENDENCY_UNAVAILABLE"
                continue
            if row[0] != expected:
                problem = "DEPENDENCY_TYPE_MISMATCH"
            data = repository.get(key)
            if expected == "assessment" and row[0] == expected and data["context_id"] != request["context_id"]:
                problem = "DEPENDENCY_CONTEXT_MISMATCH"
        pending = [key for key, _ in roots]
        seen = set()
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            seen.add(key)
            row = repository.conn.execute(
                "SELECT context_id,parent_id,sha256 FROM prov_records WHERE id=?", (key,)).fetchone()
            if row is None:
                continue
            repository.verify(key)
            records[key] = row[2]
            if len(records) > 50000:
                raise ContractError("Batch prerequisite record limit exceeded")
            pending.extend(value for value in row[:2] if value is not None)
            pending.extend(r[0] for r in repository.conn.execute(
                "SELECT target_id FROM prov_links WHERE owner_id=?", (key,)))
            artifacts.update(r[0] for r in repository.conn.execute(
                "SELECT sha256 FROM prov_artifact_links WHERE owner_id=?", (key,)))
        issues.append(problem)
    result = dict(records=records, artifacts=sorted(artifacts), slot_issues=issues)
    if len(_body(result)) > MAX_INVENTORY_BYTES:
        raise ContractError("Batch prerequisite inventory exceeds limit")
    return result


def save_batch(repository, requests: list) -> str:
    """Commit every accepted slot before any future dispatcher may see a READY batch.

    Under an outer transaction, durability belongs to the caller's final commit;
    a dispatcher must never start until that commit succeeds.
    """
    from ..execution import code_digest
    from ..execution.requests import normalize_request, VERSION as NORMALIZATION
    if type(requests) is not list or not 1 <= len(requests) <= 1000 or any(type(r) is not dict for r in requests):
        raise ContractError("Bounded nonempty request-object list required")
    body = _body(requests)
    if len(body) > MAX_BYTES:
        raise ContractError("Batch envelope exceeds 8 MiB")
    requests = json.loads(body)
    normalized = []
    for request in requests:
        try:
            normalized.append(normalize_request(request))
        except ContractError:
            normalized.append(None)
    with repository.atomic():
        repository.check_integrity()
        inventory = _inventory(repository, normalized)
        prerequisite_sha = repository.add_artifact(_body(inventory))
        code = code_digest()
        definition = dict(version=VERSION, requests=requests, implementation_sha256=code,
                          normalization=NORMALIZATION, recovery_policy=RECOVERY_POLICY,
                          prerequisite_sha256=prerequisite_sha)
        batch_id = stable_id(VERSION, definition)
        if repository.conn.execute("SELECT 1 FROM prov_batches WHERE batch_id=?", (batch_id,)).fetchone():
            read_batch(repository, batch_id)
            return batch_id
        definition_sha = repository.add_artifact(_body(definition))
        repository.conn.execute(
            "INSERT INTO prov_batches(batch_id,version,definition_sha256,prerequisite_sha256,code_digest,slot_count) "
            "VALUES (?,?,?,?,?,?)", (batch_id, VERSION, definition_sha, prerequisite_sha, code, len(requests)))
        for index, (original, normal, issue) in enumerate(zip(requests, normalized, inventory["slot_issues"])):
            repository.conn.execute("INSERT INTO prov_batch_slots VALUES (?,?,?,?,?,?,?,?)",
                (batch_id, index, stable_id("execution-batch-slot-v2", [batch_id, index]),
                 repository.add_artifact(_body(original)),
                 repository.add_artifact(_body(normal)) if normal is not None else None,
                 stable_id("execution-v1", [normal, code]) if normal is not None else None,
                 "INVALID_REQUEST" if normal is None else "BLOCKED" if issue else "PENDING", issue))
        if code_digest() != code:
            raise ContractError("Implementation changed during batch retention")
        read_batch(repository, batch_id)
    return batch_id


def read_batch(repository, batch_id: str) -> Mapping:
    """Verify and reconstruct retained definitions, without executing or reinterpreting."""
    from ..execution.requests import normalize_request, VERSION as NORMALIZATION
    row = repository.conn.execute(
        "SELECT version,definition_sha256,prerequisite_sha256,code_digest,slot_count,created_at "
        "FROM prov_batches WHERE batch_id=?", (batch_id,)).fetchone()
    if row is None:
        raise IntegrityError("Unknown retained batch")
    definition = json.loads(repository.artifact(row[1]))
    inventory = json.loads(repository.artifact(row[2]))
    if (set(definition) != {"version", "requests", "implementation_sha256", "normalization",
                            "recovery_policy", "prerequisite_sha256"}
            or row[0] != VERSION or definition["version"] != VERSION
            or definition["normalization"] != NORMALIZATION or definition["recovery_policy"] != RECOVERY_POLICY
            or definition["implementation_sha256"] != row[3] or definition["prerequisite_sha256"] != row[2]
            or stable_id(VERSION, definition) != batch_id):
        raise IntegrityError("Batch definition identity mismatch")
    digest(row[3])
    requests = definition["requests"]
    if (type(requests) is not list or len(requests) != row[4] or not 1 <= len(requests) <= 1000
            or any(type(r) is not dict for r in requests) or len(_body(requests)) > MAX_BYTES
            or set(inventory) != {"records", "artifacts", "slot_issues"}
            or len(inventory["slot_issues"]) != len(requests)):
        raise IntegrityError("Batch accounting mismatch")
    for key, expected in inventory["records"].items():
        repository.verify(key)
        if repository._row(key)[4] != expected:
            raise IntegrityError("Batch prerequisite changed")
    for sha in inventory["artifacts"]:
        repository.artifact(sha)
    slots = repository.conn.execute(
        "SELECT slot_index,slot_id,request_sha256,normalized_sha256,child_run_id,disposition,reason "
        "FROM prov_batch_slots WHERE batch_id=? ORDER BY slot_index", (batch_id,)).fetchall()
    if len(slots) != len(requests):
        raise IntegrityError("Missing or extra batch slots")
    output = []
    for index, slot in enumerate(slots):
        try:
            normal = normalize_request(requests[index])
        except ContractError:
            normal = None
        issue = inventory["slot_issues"][index]
        if issue not in (None, "INVALID_REQUEST", "DEPENDENCY_UNAVAILABLE", "DEPENDENCY_TYPE_MISMATCH",
                         "DEPENDENCY_CONTEXT_MISMATCH") or (normal is None) != (issue == "INVALID_REQUEST"):
            raise IntegrityError("Invalid batch slot disposition")
        disposition = "INVALID_REQUEST" if normal is None else "BLOCKED" if issue else "PENDING"
        if (slot[0] != index or slot[1] != stable_id("execution-batch-slot-v2", [batch_id, index])
                or repository.artifact(slot[2]) != _body(requests[index])
                or slot[5] != disposition or slot[6] != issue
                or (normal is None and (slot[3] is not None or slot[4] is not None))
                or (normal is not None and (repository.artifact(slot[3]) != _body(normal)
                    or slot[4] != stable_id("execution-v1", [normal, row[3]])))):
            raise IntegrityError("Batch slot identity mismatch")
        output.append(dict(slot_index=index, slot_id=slot[1], request=requests[index],
                           normalized_request=normal, child_run_id=slot[4], disposition=slot[5], reason=slot[6]))
    return freeze(dict(batch_id=batch_id, version=VERSION, definition=definition,
                       prerequisites=inventory, slots=output, created_at=row[5], state="READY"))
