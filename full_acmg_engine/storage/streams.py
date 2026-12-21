"""Append-only, bounded observation-intake storage; no evidence assessments."""
import json

from ..models import SourceRecord
from ..serialization import canonical_json, stable_id
from .repository import IntegrityError, StorageError

VERSION = "streamed-observation-bridge-v1"
CHUNK_BYTES = 1024 * 1024


def register(repo, definition: dict) -> str:
    key = stable_id(VERSION, definition)
    body = canonical_json(definition).encode("utf-8")
    with repo.atomic():
        row = repo.conn.execute("SELECT definition_sha256 FROM prov_stream_runs WHERE id=?", (key,)).fetchone()
        if row is not None:
            if repo.artifact(row[0]) != body:
                raise IntegrityError("Stream definition mismatch")
        else:
            sha = repo.add_artifact(body)
            repo.conn.execute("INSERT INTO prov_stream_runs VALUES (?,?)", (key, sha))
    return key


def definition(repo, key: str) -> dict:
    row = repo.conn.execute("SELECT definition_sha256 FROM prov_stream_runs WHERE id=?", (key,)).fetchone()
    if row is None:
        raise StorageError("Unknown stream ID")
    result = json.loads(repo.artifact(row[0]))
    if stable_id(VERSION, result) != key or result["version"] != VERSION:
        raise IntegrityError("Stream identity mismatch")
    return result


def save_chunk(repo, key: str, kind: str, ordinal: int, body: bytes) -> None:
    if kind not in ("source", "ledger") or not 0 < len(body) <= CHUNK_BYTES:
        raise StorageError("Invalid bounded stream chunk")
    with repo.atomic():
        row = repo.conn.execute("SELECT sha256 FROM prov_stream_chunks WHERE run_id=? AND file_kind=? AND ordinal=?",
                                (key, kind, ordinal)).fetchone()
        if row is not None:
            if repo.artifact(row[0]) != body:
                raise IntegrityError("Changed stream chunk")
            return
        count = repo.conn.execute("SELECT coalesce(max(ordinal)+1,0) FROM prov_stream_chunks WHERE run_id=? AND file_kind=?",
                                 (key, kind)).fetchone()[0]
        if ordinal != count:
            raise IntegrityError("Noncontiguous stream checkpoint")
        sha = repo.add_artifact(body)
        repo.conn.execute("INSERT INTO prov_stream_chunks VALUES (?,?,?,?)", (key, kind, ordinal, sha))


def chunks(repo, key: str, kind: str):
    cursor = repo.conn.execute("SELECT ordinal,sha256 FROM prov_stream_chunks WHERE run_id=? AND file_kind=? ORDER BY ordinal",
                               (key, kind))
    for expected, row in enumerate(cursor):
        if row[0] != expected:
            raise IntegrityError("Stream chunk gap")
        yield repo.artifact(row[1])


def receipt_source(key: str, ordinal: int, receipt: dict, sha: str) -> SourceRecord:
    # Index 1 describes one receipt wrapper, NOT an inferred genomic ALT index.
    # The prepared observation retains its own original ALT/ploidy associations.
    return SourceRecord(sha, receipt["locator"], 1,
        dict(kind=VERSION, stream_id=key, ordinal=ordinal,
             upstream_source_id=receipt["source_id"], alternate_index_semantics="RECEIPT_WRAPPER_ONLY"))


def save_receipts(repo, key: str, start: int, receipts: list) -> None:
    if not 1 <= len(receipts) <= 100:
        raise StorageError("Receipt batch must contain 1..100 rows")
    with repo.atomic():
        for ordinal, receipt in enumerate(receipts, start):
            body = canonical_json(receipt).encode("utf-8")
            old = repo.conn.execute("SELECT sha256,source_id,disposition FROM prov_stream_receipts WHERE run_id=? AND ordinal=?",
                                   (key, ordinal)).fetchone()
            if old is not None:
                if repo.artifact(old[0]) != body or old[2] != receipt["disposition"]:
                    raise IntegrityError("Changed retained receipt")
                if canonical_json(repo.get(old[1])) != canonical_json(receipt_source(key, ordinal, receipt, old[0])):
                    raise IntegrityError("Changed source registration")
                continue
            count = repo.conn.execute("SELECT coalesce(max(ordinal)+1,0) FROM prov_stream_receipts WHERE run_id=?", (key,)).fetchone()[0]
            if count != ordinal:
                raise IntegrityError("Receipt checkpoint gap")
            sha = repo.add_artifact(body)
            source_id = repo.put(receipt_source(key, ordinal, receipt, sha))
            repo.conn.execute("INSERT INTO prov_stream_receipts VALUES (?,?,?,?,?)",
                              (key, ordinal, source_id, sha, receipt["disposition"]))


def seal(repo, key: str, summary: dict) -> None:
    with repo.atomic():
        body = canonical_json(summary).encode("utf-8")
        row = repo.conn.execute("SELECT sha256 FROM prov_stream_seals WHERE run_id=?", (key,)).fetchone()
        if row is not None:
            if repo.artifact(row[0]) != body:
                raise IntegrityError("Stream completion mismatch")
            return
        sha = repo.add_artifact(body)
        repo.conn.execute("INSERT INTO prov_stream_seals VALUES (?,?)", (key, sha))


def status(repo, key: str) -> dict:
    value = definition(repo, key)
    counts = dict(repo.conn.execute("SELECT disposition,count(*) FROM prov_stream_receipts WHERE run_id=? GROUP BY disposition", (key,)))
    row = repo.conn.execute("SELECT sha256 FROM prov_stream_seals WHERE run_id=?", (key,)).fetchone()
    result = dict(stream_id=key, status="COMPLETE" if row else "INTERRUPTED", counts=counts,
                  persisted_rows=sum(counts.values()), expected_rows=value["manifest"]["enumerated_rows"],
                  scientific_review="PENDING", cross_record_reconciliation="REQUIRED")
    if row and json.loads(repo.artifact(row[0])) != dict(result, status="COMPLETE"):
        raise IntegrityError("Stream completion accounting mismatch")
    return result
