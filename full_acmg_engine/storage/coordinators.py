"""Local coordinator ownership, separate from child execution leases."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
from typing import Iterator, Optional
from uuid import uuid4

from ..errors import ContractError
from ..serialization import canonical_json, freeze
from .batches import read_batch
from .leases import LeaseLost
from .repository import IntegrityError


@dataclass(frozen=True)
class CoordinatorToken:
    batch_id: str
    attempt_id: str
    generation: int


def _now(repository) -> int:
    return int(repository.conn.execute("SELECT strftime('%s','now')").fetchone()[0])


def _limits(seconds: int, workers: int = 1) -> None:
    if type(seconds) is not int or not 1 <= seconds <= 3600:
        raise ContractError("Coordinator lease seconds must be 1..3600")
    if type(workers) is not int or not 1 <= workers <= 8:
        raise ContractError("Coordinator workers must be 1..8")


def _head(repository, batch_id):
    return repository.conn.execute(
        "SELECT attempt_id,generation,event,expires FROM prov_batch_leases "
        "WHERE batch_id=? ORDER BY id DESC LIMIT 1", (batch_id,)).fetchone()


def _compatible(repository, batch_id):
    from ..execution import code_digest
    row = repository.conn.execute("SELECT code_digest FROM prov_batches WHERE batch_id=?", (batch_id,)).fetchone()
    if row is None or row[0] != code_digest():
        raise ContractError("Matching retained batch implementation required")


def _owned(repository, token, now=None):
    if (type(token) is not CoordinatorToken or type(token.generation) is not int
            or token.generation < 1 or type(token.batch_id) is not str or type(token.attempt_id) is not str):
        raise ContractError("Explicit coordinator token required")
    _compatible(repository, token.batch_id)
    head = _head(repository, token.batch_id)
    if (head is None or head[0] != token.attempt_id or head[1] != token.generation
            or head[2] == "RELEASE" or head[3] <= (_now(repository) if now is None else now)):
        raise LeaseLost("Coordinator ownership expired, released or superseded")


def _append(repository, token, event, now, expires):
    repository.conn.execute(
        "INSERT INTO prov_batch_leases(batch_id,attempt_id,generation,event,recorded_at,expires) VALUES (?,?,?,?,?,?)",
        (token.batch_id, token.attempt_id, token.generation, event, now, expires))


def claim(repository, batch_id: str, *, seconds: int = 300, workers: int = 2) -> Optional[CoordinatorToken]:
    """Return None for BUSY without appending an attempt or artifact."""
    _limits(seconds, workers)
    with repository.atomic():
        read_batch(repository, batch_id)
        verify_history(repository, batch_id)
        _compatible(repository, batch_id)
        now, head = _now(repository), _head(repository, batch_id)
        if head and head[2] != "RELEASE" and head[3] > now:
            return None
        token = CoordinatorToken(batch_id, uuid4().hex, head[1] + 1 if head else 1)
        options = repository.add_artifact(canonical_json(dict(workers=workers, lease_seconds=seconds)).encode("utf-8"))
        repository.conn.execute("INSERT INTO prov_batch_attempts VALUES (?,?,?,?,?)",
            (token.attempt_id, batch_id, token.generation, head[0] if head else None, options))
        _append(repository, token, "CLAIM", now, now + seconds)
        return token


@contextmanager
def fenced(repository, token: CoordinatorToken) -> Iterator[None]:
    """Guard a short write transaction; expiry during the body rolls it back.

    Do not dispatch workers, wait, or perform scientific computation in this block.
    An outer caller transaction still owns final durability, as for Repository.atomic.
    """
    with repository.atomic():
        _owned(repository, token)
        yield
        _owned(repository, token)


def renew(repository, token: CoordinatorToken, *, seconds: int = 300) -> None:
    _limits(seconds)
    with fenced(repository, token):
        now = _now(repository)
        _owned(repository, token, now)
        _append(repository, token, "RENEW", now, now + seconds)


def release(repository, token: CoordinatorToken) -> None:
    with repository.atomic():
        _owned(repository, token)
        now = _now(repository)
        _owned(repository, token, now)
        _append(repository, token, "RELEASE", now, now)


def status(repository, batch_id: str):
    read_batch(repository, batch_id)
    verify_history(repository, batch_id)
    head = _head(repository, batch_id)
    if head is None:
        return None
    return freeze(dict(attempt_id=head[0], generation=head[1], expires_unix=head[3],
                       state="RELEASED" if head[2] == "RELEASE" else
                       "ACTIVE" if head[3] > _now(repository) else "EXPIRED"))


def verify_history(repository, batch_id: str) -> None:
    """Verify operational lineage without requiring the historical code to be current."""
    attempts = repository.conn.execute(
        "SELECT attempt_id,generation,previous_attempt_id,options_sha256 FROM prov_batch_attempts "
        "WHERE batch_id=? ORDER BY generation", (batch_id,)).fetchall()
    by_id = {}
    previous = None
    for generation, row in enumerate(attempts, 1):
        if row[1] != generation or row[2] != previous:
            raise IntegrityError("Invalid coordinator attempt lineage")
        options = json.loads(repository.artifact(row[3]))
        if set(options) != {"workers", "lease_seconds"}:
            raise IntegrityError("Invalid coordinator options")
        _limits(options["lease_seconds"], options["workers"])
        by_id[row[0]] = (generation, options["lease_seconds"])
        previous = row[0]
    head, claimed = None, set()
    for owner, generation, event, now, expires in repository.conn.execute(
            "SELECT attempt_id,generation,event,recorded_at,expires FROM prov_batch_leases WHERE batch_id=? ORDER BY id",
            (batch_id,)):
        if owner not in by_id or generation != by_id[owner][0]:
            raise IntegrityError("Coordinator lease association mismatch")
        if event == "CLAIM":
            if (owner in claimed or generation != len(claimed) + 1
                    or (head and head[2] != "RELEASE" and head[3] > now)
                    or expires != now + by_id[owner][1]):
                raise IntegrityError("Invalid coordinator claim")
            claimed.add(owner)
        elif (not head or head[:2] != (owner, generation) or head[2] == "RELEASE" or head[3] <= now
              or (event == "RELEASE" and expires != now)
              or (event == "RENEW" and not 1 <= expires - now <= 3600)):
            raise IntegrityError("Invalid coordinator renewal/release")
        head = (owner, generation, event, expires)
    if claimed != set(by_id):
        raise IntegrityError("Coordinator attempt lacks claim")
