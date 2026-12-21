"""Append-only local SQLite leases; generation fencing, not proof of worker death."""

from ..errors import ContractError
from ..models import digest, text


class LeaseLost(ContractError):
    pass


def _now(repository) -> int:
    return int(repository.conn.execute("SELECT strftime('%s','now')").fetchone()[0])


def _head(repository, run_id: str):
    return repository.conn.execute(
        "SELECT owner,generation,event,expires,request_sha256 FROM prov_execution_leases "
        "WHERE run_id=? ORDER BY id DESC LIMIT 1", (run_id,)).fetchone()


def _duration(seconds: int) -> None:
    if type(seconds) is not int or not 1 <= seconds <= 3600:
        raise ContractError("Lease duration must be integer 1..3600 seconds")


def _append(repository, run_id, owner, generation, event, expires, sha):
    repository.conn.execute(
        "INSERT INTO prov_execution_leases(run_id,owner,generation,event,expires,request_sha256) "
        "VALUES (?,?,?,?,?,?)", (run_id, owner, generation, event, expires, sha))


def claim(repository, run_id: str, owner: str, request_sha256: str, seconds: int = 300):
    """Return a new fencing generation, or None while another lease is live."""
    text(run_id, "run_id")
    text(owner, "owner")
    digest(request_sha256)
    _duration(seconds)
    with repository.atomic():
        now, head = _now(repository), _head(repository, run_id)
        if head and head[4] != request_sha256:
            raise ContractError("Execution identity cannot be rebound to another request")
        if head and head[2] != "RELEASE" and head[3] > now:
            return None
        generation = head[1] + 1 if head else 1
        _append(repository, run_id, owner, generation, "CLAIM", now + seconds, request_sha256)
        return generation


def renew(repository, run_id: str, owner: str, generation: int, seconds: int = 300) -> None:
    """Also serves as a publication fence inside the caller's write transaction."""
    _duration(seconds)
    with repository.atomic():
        now, head = _now(repository), _head(repository, run_id)
        if (head is None or head[0] != owner or head[1] != generation
                or head[2] == "RELEASE" or head[3] <= now):
            raise LeaseLost("Execution lease expired or was superseded")
        _append(repository, run_id, owner, generation, "RENEW", now + seconds, head[4])


def release(repository, run_id: str, owner: str, generation: int) -> None:
    """A stale worker cannot release its successor's lease."""
    with repository.atomic():
        head = _head(repository, run_id)
        if head and head[0] == owner and head[1] == generation and head[2] != "RELEASE":
            _append(repository, run_id, owner, generation, "RELEASE", _now(repository), head[4])


def lease_status(repository, run_id: str):
    """Read-only operational state; expiry permits reclaim, not a death claim."""
    head = _head(repository, run_id)
    if head is None:
        return None
    return {"owner": head[0], "generation": head[1], "expires_unix": head[3],
            "state": "RELEASED" if head[2] == "RELEASE" else
            "ACTIVE" if head[3] > _now(repository) else "EXPIRED"}
