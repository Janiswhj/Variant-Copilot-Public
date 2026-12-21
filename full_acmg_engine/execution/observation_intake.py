"""Module 09 streamed-observation persistence and retained recomputation.

No classification, inferred family facts, normalization or scientific approval.
"""
import hashlib
import json
from pathlib import Path
import tempfile

from . import code_digest
from ..ingest import observations as reader
from ..serialization import canonical_json
from ..storage import IntegrityError, StorageError
from ..storage import streams

MAX_LEDGER_LINE = 8 * 1024 * 1024


def _hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for body in iter(lambda: handle.read(streams.CHUNK_BYTES), b""):
            h.update(body)
    return h.hexdigest()


def _document(path: Path) -> dict:
    with path.open("rb") as handle:
        body = handle.read(65537)
    if len(body) > 65536:
        raise StorageError("Bounded manifest required")
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise StorageError("Duplicate manifest key")
            value[key] = item
        return value
    value = json.loads(body, object_pairs_hook=pairs)
    if type(value) is not dict:
        raise StorageError("Structured manifest required")
    return value


def _rebuild(source: Path, manifest: dict, target: Path) -> dict:
    if (manifest.get("version") != reader.VERSION or manifest.get("status") != "COMPLETE"
            or manifest.get("source_complete") is not True or manifest.get("enumeration_complete") is not True
            or manifest.get("reader_sha256") != _hash(Path(reader.__file__))):
        raise StorageError("Complete bundle with matching reader required")
    limits = manifest.get("limits")
    if (type(limits) is not dict or set(limits) != {"max_source_bytes", "max_decoded_bytes", "max_line_bytes", "max_records"}
            or any(type(v) is not int or v < 1 for v in limits.values())
            or limits["max_line_bytes"] > 1024 ** 2):
        raise StorageError("Supported bounded reader limits required")
    rebuilt = reader.stream_bundle(source, target, manifest["kind"], compressed=manifest["gzip"], **limits)
    # The immutable reader version/bytes are the format boundary. Historical
    # producer runtime is retained, but unrelated runtime edits need not change parsing.
    expected = dict(manifest, implementation_sha256=rebuilt["implementation_sha256"])
    if rebuilt != expected or rebuilt["status"] != "COMPLETE":
        raise IntegrityError("Bundle does not recompute from raw bytes")
    return rebuilt


def _receipts(path: Path):
    with path.open("rb") as handle:
        while True:
            body = handle.readline(MAX_LEDGER_LINE + 1)
            if not body:
                return
            if len(body) > MAX_LEDGER_LINE:
                raise StorageError("Oversized receipt")
            yield json.loads(body)


def _persist(repo, key: str, rebuilt: Path) -> dict:
    for kind, name in (("source", "source.bin"), ("ledger", "records.jsonl")):
        with (rebuilt / name).open("rb") as handle:
            for index, body in enumerate(iter(lambda: handle.read(streams.CHUNK_BYTES), b"")):
                streams.save_chunk(repo, key, kind, index, body)
    batch, start, size = [], 0, 0
    for receipt in _receipts(rebuilt / "records.jsonl"):
        body_size = len(canonical_json(receipt).encode("utf-8"))
        if batch and (len(batch) == 100 or size + body_size > MAX_LEDGER_LINE):
            streams.save_receipts(repo, key, start, batch)
            start += len(batch)
            batch, size = [], 0
        batch.append(receipt)
        size += body_size
    if batch:
        streams.save_receipts(repo, key, start, batch)
    result = streams.status(repo, key)
    if result["persisted_rows"] != result["expected_rows"]:
        raise IntegrityError("Incomplete stream accounting")
    result["status"] = "COMPLETE"
    streams.seal(repo, key, result)
    return result


def ingest(repo, bundle: Path) -> dict:
    """Import a complete reader bundle; interrupted prefix remains resumable."""
    if repo.conn.in_transaction:
        raise StorageError("Stream import requires its own chunk transactions")
    bundle = Path(bundle)
    for name in ("manifest.json", "source.bin", "records.jsonl"):
        repo.assert_external_input(bundle / name)
    manifest = _document(bundle / "manifest.json")
    with tempfile.TemporaryDirectory(prefix="acmg-stream-") as directory:
        rebuilt = Path(directory) / "rebuilt"
        _rebuild(bundle / "source.bin", manifest, rebuilt)
        if ((bundle / "records.jsonl").stat().st_size != (rebuilt / "records.jsonl").stat().st_size
                or _hash(bundle / "records.jsonl") != manifest["ledger_sha256"]):
            raise IntegrityError("Supplied ledger differs from raw-source recomputation")
        value = dict(version=streams.VERSION, implementation_sha256=code_digest(), manifest=manifest,
                     file_bytes={kind: (rebuilt / name).stat().st_size for kind, name in
                                 (("source", "source.bin"), ("ledger", "records.jsonl"))})
        key = streams.register(repo, value)
        return _persist(repo, key, rebuilt)


def _restore(repo, key: str, root: Path) -> dict:
    value = streams.definition(repo, key)
    if value["implementation_sha256"] != code_digest():
        raise IntegrityError("Changed implementation; resume/replay requires matching code")
    for kind, name in (("source", "source.bin"), ("ledger", "records.jsonl")):
        size = 0
        with (root / name).open("xb") as handle:
            for body in streams.chunks(repo, key, kind):
                if not 0 < len(body) <= streams.CHUNK_BYTES:
                    raise IntegrityError("Invalid stored chunk size")
                handle.write(body)
                size += len(body)
        if size != value["file_bytes"][kind] or _hash(root / name) != value["manifest"][kind + "_sha256"]:
            raise IntegrityError("Missing or changed retained file; incomplete capture requires original bundle")
    return value


def resume(repo, key: str, bundle: Path = None) -> dict:
    if repo.conn.in_transaction:
        raise StorageError("Resume requires its own chunk transactions")
    value = streams.definition(repo, key)
    if value["implementation_sha256"] != code_digest():
        raise IntegrityError("Changed implementation")
    if bundle is not None:
        manifest = _document(Path(bundle) / "manifest.json")
        if manifest != value["manifest"]:
            raise IntegrityError("Resume bundle differs from retained definition")
        result = ingest(repo, bundle)
        if result["stream_id"] != key:
            raise IntegrityError("Resume identity mismatch")
        return result
    with tempfile.TemporaryDirectory(prefix="acmg-stream-") as directory:
        root = Path(directory)
        _restore(repo, key, root)
        _rebuild(root / "source.bin", value["manifest"], root / "rebuilt")
        return _persist(repo, key, root / "rebuilt")


def replay(repo, key: str) -> dict:
    """Read-only recomputation; no reuse of checksums as substitute for parsing."""
    with tempfile.TemporaryDirectory(prefix="acmg-stream-") as directory:
        root = Path(directory)
        value = _restore(repo, key, root)
        _rebuild(root / "source.bin", value["manifest"], root / "rebuilt")
        count = 0
        for ordinal, receipt in enumerate(_receipts(root / "rebuilt" / "records.jsonl")):
            row = repo.conn.execute("SELECT source_id,sha256,disposition FROM prov_stream_receipts WHERE run_id=? AND ordinal=?",
                                   (key, ordinal)).fetchone()
            if row is None or repo.artifact(row[1]) != canonical_json(receipt).encode("utf-8"):
                raise IntegrityError("Missing or changed receipt")
            expected = streams.receipt_source(key, ordinal, receipt, row[1])
            if (row[0] != expected.record_id or row[2] != receipt["disposition"]
                    or canonical_json(repo.get(row[0])) != canonical_json(expected)):
                raise IntegrityError("Source registration does not match retained receipt")
            count += 1
        result = streams.status(repo, key)
        if result["status"] != "COMPLETE" or count != result["persisted_rows"]:
            raise IntegrityError("Stream is not sealed with exact accounting")
        return dict(result, replay_status="MATCH")


def records(repo, key: str, offset: int = 0, limit: int = 20) -> dict:
    streams.definition(repo, key)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise StorageError("Bounded nonnegative offset and limit 1..100 required")
    rows = []
    for ordinal, source_id, sha in repo.conn.execute(
            "SELECT ordinal,source_id,sha256 FROM prov_stream_receipts WHERE run_id=? AND ordinal>=? ORDER BY ordinal LIMIT ?",
            (key, offset, limit)):
        receipt = json.loads(repo.artifact(sha))
        if canonical_json(repo.get(source_id)) != canonical_json(streams.receipt_source(key, ordinal, receipt, sha)):
            raise IntegrityError("Source registration mismatch")
        rows.append(dict(ordinal=ordinal, registered_source_id=source_id, receipt=receipt))
    return dict(stream_id=key, rows=rows, next_offset=offset + len(rows))
