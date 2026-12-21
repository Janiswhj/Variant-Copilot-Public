"""Append-only snapshots with relational provenance and verified artifact bytes.

Only fixed internal SQL identifiers are interpolated. Values are always bound.
The snapshot catalog deliberately does not reinterpret legacy database rows.
"""

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import uuid4
from typing import Any, Iterator, Optional, Tuple, TYPE_CHECKING

from ..config import FoundationConfig
from ..interfaces import SourceResult
from ..models import (Allele, SourceRecord, SampleObservation, InterpretationContext,
                      EvidenceFact, CriterionAssessment, RunManifest, Eligibility,
                      digest)
from ..policies import PolicyProfile
from ..serialization import canonical_json, freeze, stable_id
from .records import AcceptedSet, Interpretation

if TYPE_CHECKING:
    from ..qc import QCProfile, QCMeasurements, profile_from_mapping, QCResult


class StorageError(ValueError):
    code = "STORAGE_ERROR"


class IntegrityError(StorageError):
    code = "PROVENANCE_INTEGRITY_ERROR"


KINDS = {Allele: ("allele", "allele_id"), SourceRecord: ("source", "record_id"),
         SampleObservation: ("observation", "observation_id"),
         InterpretationContext: ("context", "context_id"),
         EvidenceFact: ("fact", "event_id"),
         CriterionAssessment: ("assessment", "assessment_id"),
         RunManifest: ("manifest", "manifest_id"),
         FoundationConfig: ("config", "config_id"),
         PolicyProfile: ("policy", "profile_id"),
         SourceResult: ("provider", "request_id"),
         AcceptedSet: ("accepted", "accepted_set_id"),
         Interpretation: ("interpretation", "interpretation_id")}

TABLES = ("prov_artifacts", "prov_records", "prov_links", "prov_artifact_links", "prov_policy_refs")
KEYS = {"prov_artifacts": ("sha256",), "prov_records": ("id",),
        "prov_links": ("owner_id", "role", "target_id"),
        "prov_artifact_links": ("owner_id", "sha256"),
        "prov_policy_refs": ("policy_id", "version")}
IMPORT_TABLES = ("prov_imports", "prov_import_records")
KEYS.update({"prov_imports": ("id",), "prov_import_records": ("import_id", "record_id")})
QC_TABLES = ("prov_qc_profiles", "prov_qc_reports", "prov_qc_sources")
KEYS.update({"prov_qc_profiles": ("profile_name", "version"), "prov_qc_reports": ("id",),
             "prov_qc_sources": ("report_id", "sha256")})
VERSIONS = [(1, "storage-v1"), (2, "ingestion-audit-v1"), (3, "supplied-qc-v1")]
PROVIDER_TABLES = ("prov_provider_attempts", "prov_provider_contexts", "prov_provider_results")
KEYS.update({"prov_provider_attempts": ("id",), "prov_provider_contexts": ("attempt_id", "context_id"),
             "prov_provider_results": ("attempt_id", "context_id")})
VERSIONS.append((4, "external-adapters-v1"))
LEASE_TABLES = ("prov_execution_leases",)
KEYS["prov_execution_leases"] = ("id",)
VERSIONS.append((5, "execution-leases-v1"))
BATCH_TABLES = ("prov_batches", "prov_batch_slots")
KEYS.update({"prov_batches": ("batch_id",), "prov_batch_slots": ("batch_id", "slot_index")})
VERSIONS.append((6, "durable-batch-storage-v1"))
COORDINATOR_TABLES = ("prov_batch_attempts", "prov_batch_leases")
KEYS.update({"prov_batch_attempts": ("attempt_id",), "prov_batch_leases": ("id",)})
VERSIONS.append((7, "batch-coordinator-ownership-v1"))
PROGRESS_TABLES = ("prov_batch_events",)
KEYS["prov_batch_events"] = ("id",)
VERSIONS.append((8, "batch-dispatch-checkpoints-v1"))
RETRY_TABLES = ("prov_batch_retry_policies", "prov_batch_retries")
KEYS.update({"prov_batch_retry_policies": ("batch_id",),
             "prov_batch_retries": ("batch_id", "attempt_id", "child_run_id")})
VERSIONS.append((9, "bounded-operational-retries-v1"))
STREAM_TABLES = ("prov_stream_runs", "prov_stream_chunks", "prov_stream_receipts", "prov_stream_seals")
KEYS.update({"prov_stream_runs": ("id",), "prov_stream_chunks": ("run_id", "file_kind", "ordinal"),
             "prov_stream_receipts": ("run_id", "ordinal"), "prov_stream_seals": ("run_id",)})
VERSIONS.append((10, "streamed-observation-bridge-v1"))
STREAM_DDL = (
    "CREATE TABLE prov_stream_runs (id TEXT PRIMARY KEY, definition_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256))",
    "CREATE TABLE prov_stream_chunks (run_id TEXT NOT NULL REFERENCES prov_stream_runs(id), "
    "file_kind TEXT NOT NULL CHECK(file_kind IN ('source','ledger')), ordinal INTEGER NOT NULL CHECK(ordinal>=0), "
    "sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), PRIMARY KEY(run_id,file_kind,ordinal))",
    "CREATE TABLE prov_stream_receipts (run_id TEXT NOT NULL REFERENCES prov_stream_runs(id), "
    "ordinal INTEGER NOT NULL CHECK(ordinal>=0), source_id TEXT NOT NULL REFERENCES prov_records(id), "
    "sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "disposition TEXT NOT NULL CHECK(disposition IN ('ACCEPTED_FOR_REVIEW','REJECTED')), PRIMARY KEY(run_id,ordinal))",
    "CREATE TABLE prov_stream_seals (run_id TEXT PRIMARY KEY REFERENCES prov_stream_runs(id), "
    "sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256))",
)
RETRY_DDL = (
    "CREATE TABLE prov_batch_retry_policies (batch_id TEXT PRIMARY KEY REFERENCES prov_batches(batch_id), "
    "policy_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256))",
    "CREATE TABLE prov_batch_retries (batch_id TEXT NOT NULL, attempt_id TEXT NOT NULL, "
    "generation INTEGER NOT NULL, child_run_id TEXT NOT NULL, ordinal INTEGER NOT NULL CHECK(ordinal>0), "
    "source_event_id INTEGER NOT NULL REFERENCES prov_batch_events(id), "
    "policy_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "PRIMARY KEY(batch_id,attempt_id,child_run_id), UNIQUE(batch_id,child_run_id,ordinal), "
    "FOREIGN KEY(batch_id,attempt_id,generation) "
    "REFERENCES prov_batch_attempts(batch_id,attempt_id,generation))",
    "CREATE INDEX prov_batch_retry_history ON prov_batch_retries(batch_id,child_run_id,ordinal)",
    "CREATE INDEX prov_batch_retry_source ON prov_batch_events(batch_id,slot_index,event,generation,id)",
)
PROGRESS_DDL = (
    "CREATE TABLE prov_batch_events (id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL, "
    "attempt_id TEXT NOT NULL, generation INTEGER NOT NULL, slot_index INTEGER, "
    "event TEXT NOT NULL CHECK(event IN ('DISPATCH_INTENT','CHECKPOINT','TERMINAL')), "
    "payload_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "FOREIGN KEY(batch_id,attempt_id,generation) REFERENCES prov_batch_attempts(batch_id,attempt_id,generation), "
    "FOREIGN KEY(batch_id,slot_index) REFERENCES prov_batch_slots(batch_id,slot_index), "
    "CHECK((event='TERMINAL' AND slot_index IS NULL) OR (event!='TERMINAL' AND slot_index IS NOT NULL)), "
    "UNIQUE(batch_id,attempt_id,slot_index,event))",
    "CREATE INDEX prov_batch_event_history ON prov_batch_events(batch_id,id)",
    "CREATE UNIQUE INDEX prov_batch_one_terminal ON prov_batch_events(batch_id,attempt_id) WHERE event='TERMINAL'",
)
COORDINATOR_DDL = (
    "CREATE TABLE prov_batch_attempts (attempt_id TEXT PRIMARY KEY, "
    "batch_id TEXT NOT NULL REFERENCES prov_batches(batch_id), generation INTEGER NOT NULL CHECK(generation>0), "
    "previous_attempt_id TEXT, options_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "UNIQUE(batch_id,generation), UNIQUE(batch_id,attempt_id,generation), UNIQUE(batch_id,attempt_id), "
    "FOREIGN KEY(batch_id,previous_attempt_id) REFERENCES prov_batch_attempts(batch_id,attempt_id))",
    "CREATE TABLE prov_batch_leases (id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL, "
    "attempt_id TEXT NOT NULL, generation INTEGER NOT NULL, "
    "event TEXT NOT NULL CHECK(event IN ('CLAIM','RENEW','RELEASE')), "
    "recorded_at INTEGER NOT NULL, expires INTEGER NOT NULL, "
    "FOREIGN KEY(batch_id,attempt_id,generation) REFERENCES prov_batch_attempts(batch_id,attempt_id,generation))",
    "CREATE INDEX prov_batch_lease_head ON prov_batch_leases(batch_id,id DESC)",
)
BATCH_DDL = (
    "CREATE TABLE prov_batches (batch_id TEXT PRIMARY KEY, version TEXT NOT NULL, "
    "definition_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "prerequisite_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "code_digest TEXT NOT NULL, slot_count INTEGER NOT NULL CHECK(slot_count BETWEEN 1 AND 1000), "
    "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
    "CREATE TABLE prov_batch_slots (batch_id TEXT NOT NULL REFERENCES prov_batches(batch_id), "
    "slot_index INTEGER NOT NULL CHECK(slot_index>=0), slot_id TEXT NOT NULL UNIQUE, "
    "request_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "normalized_sha256 TEXT REFERENCES prov_artifacts(sha256), child_run_id TEXT, "
    "disposition TEXT NOT NULL CHECK(disposition IN ('PENDING','INVALID_REQUEST','BLOCKED')), "
    "reason TEXT, PRIMARY KEY(batch_id,slot_index), "
    "CHECK((disposition='INVALID_REQUEST' AND normalized_sha256 IS NULL AND child_run_id IS NULL AND reason IS NOT NULL) "
    "OR (disposition='PENDING' AND normalized_sha256 IS NOT NULL AND child_run_id IS NOT NULL AND reason IS NULL) "
    "OR (disposition='BLOCKED' AND normalized_sha256 IS NOT NULL AND child_run_id IS NOT NULL AND reason IS NOT NULL)))",
    "CREATE INDEX prov_batch_child_slots ON prov_batch_slots(child_run_id,batch_id,slot_index)",
)
LEASE_DDL = (
    "CREATE TABLE prov_execution_leases (id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, "
    "owner TEXT NOT NULL, generation INTEGER NOT NULL CHECK(generation>0), "
    "event TEXT NOT NULL CHECK(event IN ('CLAIM','RENEW','RELEASE')), "
    "expires INTEGER NOT NULL, request_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256))",
    "CREATE INDEX prov_execution_lease_head ON prov_execution_leases(run_id,id DESC)",
)
DDL = (
    "CREATE TABLE prov_artifacts (sha256 TEXT PRIMARY KEY, body BLOB NOT NULL)",
    "CREATE TABLE prov_records (id TEXT PRIMARY KEY, kind TEXT NOT NULL "
    "CHECK(kind IN ('allele','source','observation','context','fact','assessment',"
    "'manifest','config','policy','provider','accepted','interpretation')), "
    "context_id TEXT REFERENCES prov_records(id), parent_id TEXT REFERENCES prov_records(id), "
    "snapshot TEXT NOT NULL, sha256 TEXT NOT NULL)",
    "CREATE TABLE prov_links (owner_id TEXT NOT NULL REFERENCES prov_records(id), "
    "role TEXT NOT NULL, target_id TEXT NOT NULL REFERENCES prov_records(id), "
    "PRIMARY KEY(owner_id,role,target_id))",
    "CREATE TABLE prov_artifact_links (owner_id TEXT NOT NULL REFERENCES prov_records(id), "
    "sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), PRIMARY KEY(owner_id,sha256))",
    "CREATE TABLE prov_policy_refs (policy_id TEXT NOT NULL, version TEXT NOT NULL, "
    "record_id TEXT NOT NULL UNIQUE REFERENCES prov_records(id), PRIMARY KEY(policy_id,version))",
    "CREATE INDEX prov_history ON prov_records(context_id,kind)",
    "CREATE INDEX prov_parents ON prov_records(parent_id)",
    "CREATE INDEX prov_link_targets ON prov_links(target_id)",
    "CREATE INDEX prov_artifact_targets ON prov_artifact_links(sha256)",
)
IMPORT_DDL = (
    "CREATE TABLE prov_imports (id TEXT PRIMARY KEY, "
    "input_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "mapping_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "report_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256))",
    "CREATE TABLE prov_import_records (import_id TEXT NOT NULL REFERENCES prov_imports(id), "
    "record_id TEXT NOT NULL REFERENCES prov_records(id), PRIMARY KEY(import_id,record_id))",
    "CREATE INDEX prov_import_record_targets ON prov_import_records(record_id)",
)
QC_DDL = (
    "CREATE TABLE prov_qc_profiles (profile_name TEXT NOT NULL, version TEXT NOT NULL, "
    "profile_id TEXT NOT NULL UNIQUE, sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "PRIMARY KEY(profile_name,version))",
    "CREATE TABLE prov_qc_reports (id TEXT PRIMARY KEY, "
    "observation_id TEXT NOT NULL REFERENCES prov_records(id), "
    "profile_id TEXT NOT NULL REFERENCES prov_qc_profiles(profile_id), "
    "measurements_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "result_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256))",
    "CREATE TABLE prov_qc_sources (report_id TEXT NOT NULL REFERENCES prov_qc_reports(id), "
    "sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), PRIMARY KEY(report_id,sha256))",
    "CREATE INDEX prov_qc_observations ON prov_qc_reports(observation_id)",
    "CREATE INDEX prov_qc_source_targets ON prov_qc_sources(sha256)",
)
PROVIDER_DDL = (
    "CREATE TABLE prov_provider_attempts (id TEXT PRIMARY KEY, "
    "request_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "manifest_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "receipt_sha256 TEXT NOT NULL REFERENCES prov_artifacts(sha256), "
    "output_sha256 TEXT REFERENCES prov_artifacts(sha256))",
    "CREATE TABLE prov_provider_contexts (attempt_id TEXT NOT NULL REFERENCES prov_provider_attempts(id), "
    "context_id TEXT NOT NULL REFERENCES prov_records(id), PRIMARY KEY(attempt_id,context_id))",
    "CREATE TABLE prov_provider_results (attempt_id TEXT NOT NULL, context_id TEXT NOT NULL, "
    "result_id TEXT NOT NULL REFERENCES prov_records(id), PRIMARY KEY(attempt_id,context_id), "
    "FOREIGN KEY(attempt_id,context_id) REFERENCES prov_provider_contexts(attempt_id,context_id))",
    "CREATE INDEX prov_provider_context_history ON prov_provider_contexts(context_id)",
    "CREATE INDEX prov_provider_result_targets ON prov_provider_results(result_id)",
)


def _hash(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _foreign_keys(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        conn.execute("PRAGMA foreign_keys=ON")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise StorageError("Foreign keys must be enabled before a transaction")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    _foreign_keys(conn)
    outer = conn.in_transaction
    name = "prov_" + uuid4().hex
    conn.execute("SAVEPOINT " + name if outer else "BEGIN IMMEDIATE")
    try:
        yield
        if outer:
            conn.execute("RELEASE SAVEPOINT " + name)
        else:
            conn.commit()
    except BaseException:
        if outer:
            conn.execute("ROLLBACK TO SAVEPOINT " + name)
            conn.execute("RELEASE SAVEPOINT " + name)
        else:
            conn.rollback()
        raise


def _guards(conn: sqlite3.Connection, tables) -> None:
    for table in tables:
        for action in ("UPDATE", "DELETE"):
            conn.execute("CREATE TRIGGER " + table + "_" + action.lower() +
                         " BEFORE " + action + " ON " + table +
                         " BEGIN SELECT RAISE(ABORT, 'Append-only provenance'); END")
        # REPLACE deletes do not always fire delete triggers; block them on INSERT.
        predicate = " AND ".join(column + "=NEW." + column for column in KEYS[table])
        if table == "prov_policy_refs":
            predicate = "(" + predicate + ") OR record_id=NEW.record_id"
        elif table == "prov_qc_profiles":
            predicate = "(" + predicate + ") OR profile_id=NEW.profile_id"
        conn.execute("CREATE TRIGGER " + table + "_insert BEFORE INSERT ON " + table +
                     " WHEN EXISTS (SELECT 1 FROM " + table + " WHERE " + predicate +
                     ") BEGIN SELECT RAISE(ABORT, 'Existing provenance identity'); END")


def migrate(conn: sqlite3.Connection) -> None:
    """Ordered additive v1-v10 migrations; no legacy row conversion."""
    with transaction(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS prov_migrations "
                     "(version INTEGER PRIMARY KEY, label TEXT NOT NULL)")
        versions = conn.execute("SELECT version,label FROM prov_migrations ORDER BY version").fetchall()
        versions = [tuple(r) for r in versions]
        if versions != VERSIONS[:len(versions)] or len(versions) > len(VERSIONS):
            raise StorageError("Unsupported provenance schema version or migration history")
        if not versions:
            for statement in DDL:
                conn.execute(statement)
            _guards(conn, TABLES)
            conn.execute("INSERT INTO prov_migrations VALUES (?,?)", (1, "storage-v1"))
        if len(versions) < 2:
            for statement in IMPORT_DDL:
                conn.execute(statement)
            _guards(conn, IMPORT_TABLES)
            conn.execute("INSERT INTO prov_migrations VALUES (?,?)", VERSIONS[1])
        if len(versions) < 3:
            for statement in QC_DDL:
                conn.execute(statement)
            _guards(conn, QC_TABLES)
            conn.execute("INSERT INTO prov_migrations VALUES (?,?)", VERSIONS[2])
        if len(versions) < 4:
            for statement in PROVIDER_DDL:
                conn.execute(statement)
            _guards(conn, PROVIDER_TABLES)
            conn.execute("INSERT INTO prov_migrations VALUES (?,?)", VERSIONS[3])
        if len(versions) < 5:
            for statement in LEASE_DDL:
                conn.execute(statement)
            _guards(conn, LEASE_TABLES)
            conn.execute("INSERT INTO prov_migrations VALUES (?,?)", VERSIONS[4])
        if len(versions) < 6:
            for statement in BATCH_DDL:
                conn.execute(statement)
            _guards(conn, BATCH_TABLES)
            conn.execute("INSERT INTO prov_migrations VALUES (?,?)", VERSIONS[5])
        if len(versions) < 7:
            for statement in COORDINATOR_DDL:
                conn.execute(statement)
            _guards(conn, COORDINATOR_TABLES)
            conn.execute("INSERT INTO prov_migrations VALUES (?,?)", VERSIONS[6])
        if len(versions) < 8:
            for statement in PROGRESS_DDL:
                conn.execute(statement)
            _guards(conn, PROGRESS_TABLES)
            conn.execute("INSERT INTO prov_migrations VALUES (?,?)", VERSIONS[7])
        if len(versions) < 9:
            for statement in RETRY_DDL:
                conn.execute(statement)
            _guards(conn, RETRY_TABLES)
            conn.execute("INSERT INTO prov_migrations VALUES (?,?)", VERSIONS[8])
        if len(versions) < 10:
            for statement in STREAM_DDL:
                conn.execute(statement)
            _guards(conn, STREAM_TABLES)
            conn.execute("INSERT INTO prov_migrations VALUES (?,?)", VERSIONS[9])
        for table in TABLES + IMPORT_TABLES + QC_TABLES + PROVIDER_TABLES + LEASE_TABLES + BATCH_TABLES + COORDINATOR_TABLES + PROGRESS_TABLES + RETRY_TABLES + STREAM_TABLES:
            conn.execute("SELECT * FROM " + table + " LIMIT 0")
            for action in ("update", "delete", "insert"):
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",
                                (table + "_" + action,)).fetchone() is None:
                    raise IntegrityError("Missing append-only trigger")
        if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise IntegrityError("Database contains broken foreign keys")


class Repository:
    """One connection/writer; explicit migration, caller-controlled lifecycle.

    put/get return IDs/immutable decoded snapshots, not reconstructed model objects.
    Reference existence and structural eligibility are checked, not reviewer identity
    or scientific dependencies (the later evidence gate owns those decisions).
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        _foreign_keys(conn)
        self.conn = conn
        versions = conn.execute("SELECT version,label FROM prov_migrations ORDER BY version").fetchall()
        if [tuple(r) for r in versions] != VERSIONS:
            raise StorageError("Run a supported explicit migration first")

    def atomic(self):
        return transaction(self.conn)

    def assert_external_input(self, path) -> None:
        """An input snapshot must not also be this writer's database (or an alias)."""
        source = Path(path).resolve()
        for row in self.conn.execute("PRAGMA database_list"):
            if row[2]:
                target = Path(row[2]).resolve()
                if source == target or (source.exists() and target.exists() and source.samefile(target)):
                    raise StorageError("Input must not be the destination database")

    def add_artifact(self, body: bytes) -> str:
        if type(body) is not bytes:
            raise StorageError("Artifact must be bytes")
        key = _hash(body)
        with self.atomic():
            row = self.conn.execute("SELECT body FROM prov_artifacts WHERE sha256=?", (key,)).fetchone()
            if row is not None:
                if bytes(row[0]) != body:
                    raise IntegrityError("Artifact hash collision or corrupt bytes")
            else:
                self.conn.execute("INSERT INTO prov_artifacts VALUES (?,?)", (key, body))
        return key

    def artifact(self, key: str) -> bytes:
        digest(key)
        row = self.conn.execute("SELECT body FROM prov_artifacts WHERE sha256=?", (key,)).fetchone()
        if row is None or _hash(bytes(row[0])) != key:
            raise IntegrityError("Artifact missing or corrupt: " + key)
        return bytes(row[0])

    def _row(self, key: str, kind: Optional[str] = None):
        row = self.conn.execute(
            "SELECT kind,context_id,parent_id,snapshot,sha256 FROM prov_records WHERE id=?", (key,)).fetchone()
        if row is None or (kind is not None and row[0] != kind):
            raise IntegrityError("Missing or wrong-kind record: " + str(key))
        if _hash(row[3].encode("utf-8")) != row[4]:
            raise IntegrityError("Snapshot checksum mismatch")
        return row

    def get(self, key: str):
        self.verify(key)
        return freeze(json.loads(self._row(key)[3]))

    def verify(self, key: str) -> None:
        pending, seen = [key], set()
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            row = self._row(current)
            pending.extend(value for value in row[1:3] if value is not None)
            pending.extend(r[0] for r in self.conn.execute(
                "SELECT target_id FROM prov_links WHERE owner_id=?", (current,)))
            for link in self.conn.execute(
                    "SELECT sha256 FROM prov_artifact_links WHERE owner_id=?", (current,)):
                self.artifact(link[0])

    def put(self, model: Any) -> str:
        if type(model) not in KINDS:
            raise StorageError("Unsupported storage contract")
        kind, field = KINDS[type(model)]
        key = getattr(model, field)
        snapshot = canonical_json(model)
        context = getattr(model, "context_id", None) if kind != "context" else None
        parent = getattr(model, "parent_id", None)
        links, artifacts = [], []

        def link(role, target, expected, same_context=False):
            row = self._row(target, expected)
            if same_context and row[1] != context:
                raise IntegrityError("Cross-context reference")
            links.append((role, target))
            return json.loads(row[3])

        def policy_link(ref):
            row = self.conn.execute("SELECT record_id FROM prov_policy_refs WHERE policy_id=? AND version=?",
                                    (ref.policy_id, ref.version)).fetchone()
            if row is None:
                raise IntegrityError("Policy snapshot is not registered")
            link("policy", row[0], "policy")

        with self.atomic():
            if context is not None:
                self._row(context, "context")
            if parent is not None:
                previous = link("parent", parent, kind, True)
                if kind == "assessment" and previous["criterion"] != model.criterion:
                    raise IntegrityError("Assessment revision changes criterion")
            if kind == "source":
                artifacts.append(model.artifact_sha256)
                if model.original.get("mapping_sha256") is not None:
                    artifacts.append(model.original["mapping_sha256"])
            elif kind in ("observation", "context"):
                link("allele", model.allele_id, "allele")
                if kind == "observation":
                    link("source", model.source_record_id, "source")
            elif kind == "fact":
                for source in model.source_ids:
                    link("source", source, "source")
            elif kind == "assessment":
                policy_link(model.policy)
                for source in model.source_ids:
                    link("source", source, "source")
                for fact in model.fact_ids:
                    link("fact", fact, "fact", True)
            elif kind == "manifest":
                config = link("config", model.config_id, "config")
                if canonical_json(model.policy_refs) != canonical_json(config["selected_policies"]):
                    raise IntegrityError("Manifest policies must match selected config policies in order")
                for ref in model.policy_refs:
                    policy_link(ref)
                artifacts.extend(model.input_sha256)
            elif kind == "config":
                for ref in model.selected_policies:
                    policy_link(ref)
            elif kind == "provider":
                artifacts.extend(model.artifact_ids)
            elif kind == "accepted":
                codes = set()
                for assessment in model.assessment_ids:
                    data = link("assessment", assessment, "assessment", True)
                    if data["eligibility"] != Eligibility.ELIGIBLE.value:
                        raise IntegrityError("Accepted set contains ineligible assessment")
                    if data["criterion"] in codes:
                        raise IntegrityError("Duplicate criterion in accepted set")
                    codes.add(data["criterion"])
            elif kind == "interpretation":
                manifest = link("manifest", model.manifest_id, "manifest")
                accepted = link("accepted", model.accepted_set_id, "accepted", True)
                config = json.loads(self._row(manifest["config_id"], "config")[3])
                context_data = json.loads(self._row(context, "context")[3])
                allele = json.loads(self._row(context_data["allele_id"], "allele")[3])
                if config["reference"] != allele["reference"]:
                    raise IntegrityError("Run reference does not match interpreted allele")
                for assessment in accepted["assessment_ids"]:
                    data = json.loads(self._row(assessment, "assessment")[3])
                    if data["policy"] not in manifest["policy_refs"]:
                        raise IntegrityError("Accepted policy absent from run manifest")
            for artifact in artifacts:
                self.artifact(artifact)
            existing = self.conn.execute("SELECT snapshot FROM prov_records WHERE id=?", (key,)).fetchone()
            if existing:
                if existing[0] != snapshot:
                    raise IntegrityError("Existing identity cannot be overwritten")
                self.verify(key)
                return key
            self.conn.execute("INSERT INTO prov_records VALUES (?,?,?,?,?,?)",
                              (key, kind, context, parent, snapshot, _hash(snapshot.encode("utf-8"))))
            self.conn.executemany("INSERT INTO prov_links VALUES (?,?,?)",
                                  [(key, role, target) for role, target in links])
            self.conn.executemany("INSERT INTO prov_artifact_links VALUES (?,?)",
                                  [(key, artifact) for artifact in artifacts])
            if kind == "policy":
                self.conn.execute("INSERT INTO prov_policy_refs VALUES (?,?,?)",
                                  (model.ref.policy_id, model.ref.version, key))
            self.verify(key)
        return key

    def history(self, context_id: str) -> Tuple[Any, ...]:
        """Insertion order within a context, including branching revision histories."""
        self._row(context_id, "context")
        ids = [r[0] for r in self.conn.execute(
            "SELECT id FROM prov_records WHERE context_id=? AND kind='interpretation' ORDER BY rowid",
            (context_id,))]
        return tuple(self.get(key) for key in ids)

    def check_integrity(self) -> None:
        if self.conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise IntegrityError("Broken foreign keys")
        if [r[0] for r in self.conn.execute("PRAGMA integrity_check")] != ["ok"]:
            raise IntegrityError("SQLite integrity check failed")
        for row in self.conn.execute("SELECT id FROM prov_records"):
            self.verify(row[0])
        for row in self.conn.execute("SELECT sha256 FROM prov_artifacts"):
            self.artifact(row[0])
        for row in self.conn.execute("SELECT id FROM prov_imports"):
            self.import_report(row[0])
        for row in self.conn.execute("SELECT id FROM prov_qc_reports"):
            self.qc_report(row[0])
        for row in self.conn.execute("SELECT id FROM prov_provider_attempts"):
            self.provider_attempt(row[0])
        from .batches import read_batch
        for row in self.conn.execute("SELECT batch_id FROM prov_batches"):
            read_batch(self, row[0])
        from .coordinators import verify_history
        for row in self.conn.execute("SELECT batch_id FROM prov_batches"):
            verify_history(self, row[0])
        from .batch_progress import read_progress
        for row in self.conn.execute("SELECT batch_id FROM prov_batches"):
            read_progress(self, row[0])
        from .batch_retries import read_retry_history
        for row in self.conn.execute("SELECT batch_id FROM prov_batches"):
            read_retry_history(self, row[0])
        from .streams import status as stream_status
        for row in self.conn.execute("SELECT id FROM prov_stream_runs"):
            stream_status(self, row[0])

    def save_provider_attempt(self, attempt_id: str, request: bytes, manifest: bytes,
                              receipt, output: Optional[bytes], results) -> None:
        from ..models import text
        text(attempt_id, "attempt_id")
        with self.atomic():
            request_hash = self.add_artifact(request)
            manifest_hash = self.add_artifact(manifest)
            receipt_hash = self.add_artifact(canonical_json(receipt).encode("utf-8"))
            output_hash = self.add_artifact(output) if output is not None else None
            self.conn.execute("INSERT INTO prov_provider_attempts VALUES (?,?,?,?,?)",
                              (attempt_id, request_hash, manifest_hash, receipt_hash, output_hash))
            context_ids = [item["context_id"] for item in receipt["context_map"].values()]
            for context in context_ids:
                self._row(context, "context")
                self.conn.execute("INSERT INTO prov_provider_contexts VALUES (?,?)", (attempt_id, context))
            for result in results:
                if type(result) is not SourceResult:
                    raise StorageError("SourceResult required")
                self.put(result)
                self.conn.execute("INSERT INTO prov_provider_results VALUES (?,?,?)",
                                  (attempt_id, result.context_id, result.request_id))
            self.provider_attempt(attempt_id)

    def provider_attempt(self, attempt_id: str):
        """Verify input associations and parse retained successful output without executing a tool."""
        from ..integrations.provider import ProviderSpec, parse_output, _request
        from ..models import ReferenceIdentity, Strength
        from ..policies import CapabilityManifest
        row = self.conn.execute("SELECT request_sha256,manifest_sha256,receipt_sha256,output_sha256 "
                                "FROM prov_provider_attempts WHERE id=?", (attempt_id,)).fetchone()
        if row is None:
            raise IntegrityError("Missing provider attempt")
        request, manifest, receipt_bytes = (self.artifact(sha) for sha in row[:3])
        receipt = json.loads(receipt_bytes)
        data = json.loads(manifest)
        capability = data["capabilities"]
        capability["strengths"] = {code: tuple(Strength(s) for s in strengths)
                                    for code, strengths in capability["strengths"].items()}
        data["capabilities"] = CapabilityManifest(**capability)
        spec = ProviderSpec(**data)
        if receipt["provider_id"] != spec.capabilities.component_id or receipt["adapter_version"] != "external-adapter-v1":
            raise IntegrityError("Provider receipt identity mismatch")
        context_ids = {v["context_id"] for v in receipt["context_map"].values()}
        stored_context_ids = {r[0] for r in self.conn.execute(
            "SELECT context_id FROM prov_provider_contexts WHERE attempt_id=?", (attempt_id,))}
        if context_ids != stored_context_ids:
            raise IntegrityError("Provider context links mismatch")
        contexts = [InterpretationContext(**self.get(key)) for key in sorted(context_ids)]
        alleles = []
        for key in sorted({c.allele_id for c in contexts}):
            data = dict(self.get(key))
            data["reference"] = ReferenceIdentity(**data["reference"])
            alleles.append(Allele(**data))
        expected_request, expected_map = _request(alleles, contexts)
        if request != expected_request or receipt["context_map"] != expected_map:
            raise IntegrityError("Provider request association mismatch")
        result_ids = {r[0]: r[1] for r in self.conn.execute(
            "SELECT context_id,result_id FROM prov_provider_results WHERE attempt_id=?", (attempt_id,))}
        success = receipt["status"] == "SUCCESS"
        if (receipt["stdout_retained"] != (row[3] is not None) or receipt["stderr_retained"] is not False
                or (success and (set(result_ids) != context_ids or row[3] is None or receipt["reason"] is not None))
                or (not success and (result_ids or row[3] is not None or not receipt["reason"]))):
            raise IntegrityError("Provider outcome/retention mismatch")
        if receipt["status"] not in ("SUCCESS", "PROVISIONING_REQUIRED", "PIN_MISMATCH", "INSTALLATION_UNAVAILABLE",
                                     "LAUNCH_FAILED", "TIMEOUT", "OUTPUT_LIMIT", "PROCESS_FAILED", "INVALID_OUTPUT"):
            raise IntegrityError("Unknown provider outcome")
        if success:
            parsed = parse_output(self.artifact(row[3]), spec, expected_map)
            for value in parsed:
                context = expected_map[value["context_token"]]["context_id"]
                result = self.get(result_ids[context])
                if (result["context_id"] != context or result["provider_id"] != spec.capabilities.component_id
                        or result["raw_classification"] != value["raw_classification"]
                        or canonical_json(result["raw_assessments"]) != canonical_json(value["assessments"])
                        or tuple(result["artifact_ids"]) != (row[0], row[1], row[3])):
                    raise IntegrityError("Provider source result mismatch")
        return freeze({"attempt_id": attempt_id, "receipt": receipt, "result_ids": sorted(result_ids.values()),
                       "request_sha256": row[0], "manifest_sha256": row[1], "output_sha256": row[3]})

    def _evaluate_qc(self, observation_id: str, profile: "QCProfile",
                     measurements: "QCMeasurements") -> "QCResult":
        from ..models import ReferenceIdentity
        from ..qc import evaluate
        self._row(observation_id, "observation")
        observation = SampleObservation(**self.get(observation_id))
        source = SourceRecord(**self.get(observation.source_record_id))
        raw_allele = dict(self.get(observation.allele_id))
        raw_allele["reference"] = ReferenceIdentity(**raw_allele["reference"])
        return evaluate(observation, Allele(**raw_allele), source, profile, measurements)

    def assess_qc(self, observation_id: str, profile: "QCProfile", measurements: "QCMeasurements") -> str:
        """Evaluate explicit supplied QC inputs and retain every outcome atomically."""
        from ..inheritance import observe_allele
        from ..qc import QCProfile, QCMeasurements, profile_from_mapping
        if not isinstance(profile, QCProfile) or not isinstance(measurements, QCMeasurements):
            raise StorageError("Explicit QCProfile and QCMeasurements required")
        with self.atomic():
            result = self._evaluate_qc(observation_id, profile, measurements)
            for artifact in measurements.source_sha256:
                self.artifact(artifact)
            profile_hash = self.add_artifact(canonical_json(profile).encode("utf-8"))
            previous = self.conn.execute("SELECT profile_id,sha256 FROM prov_qc_profiles "
                                         "WHERE profile_name=? AND version=?",
                                         (profile.profile_name, profile.version)).fetchone()
            if previous is None:
                self.conn.execute("INSERT INTO prov_qc_profiles VALUES (?,?,?,?)",
                                  (profile.profile_name, profile.version, profile.profile_id, profile_hash))
            elif tuple(previous) != (profile.profile_id, profile_hash):
                raise IntegrityError("QC profile version cannot be rebound; create a new version")
            measurements_hash = self.add_artifact(canonical_json(measurements).encode("utf-8"))
            result_hash = self.add_artifact(canonical_json(
                {"result": result, "allele_presence": observe_allele(result)}).encode("utf-8"))
            key = result.result_id
            if self.conn.execute("SELECT 1 FROM prov_qc_reports WHERE id=?", (key,)).fetchone() is None:
                self.conn.execute("INSERT INTO prov_qc_reports VALUES (?,?,?,?,?)",
                                  (key, observation_id, profile.profile_id, measurements_hash, result_hash))
                self.conn.executemany("INSERT INTO prov_qc_sources VALUES (?,?)",
                                      [(key, sha) for sha in measurements.source_sha256])
            self.qc_report(key)
        return key

    def qc_report(self, result_id: str) -> Any:
        """Verify retained inputs and reproduce the supported software QC outcome."""
        from ..inheritance import observe_allele
        from ..models import ReferenceIdentity
        from ..qc import QCProfile, QCMeasurements, profile_from_mapping
        row = self.conn.execute("SELECT observation_id,profile_id,measurements_sha256,result_sha256 "
                                "FROM prov_qc_reports WHERE id=?", (result_id,)).fetchone()
        if row is None:
            raise IntegrityError("Missing QC report")
        profile_row = self.conn.execute("SELECT profile_name,version,sha256 FROM prov_qc_profiles WHERE profile_id=?",
                                        (row[1],)).fetchone()
        if profile_row is None:
            raise IntegrityError("Missing QC profile")
        data = json.loads(self.artifact(profile_row[2]))
        data["reference"] = ReferenceIdentity(**data["reference"])
        profile = profile_from_mapping(data)
        if (profile.profile_id != row[1] or (profile.profile_name, profile.version) != tuple(profile_row[:2])):
            raise IntegrityError("QC profile identity mismatch")
        measurements = QCMeasurements(**json.loads(self.artifact(row[2])))
        actual = {r[0] for r in self.conn.execute("SELECT sha256 FROM prov_qc_sources WHERE report_id=?", (result_id,))}
        if actual != set(measurements.source_sha256):
            raise IntegrityError("QC source links differ from measurements")
        for sha in actual:
            self.artifact(sha)
        result = self._evaluate_qc(row[0], profile, measurements)
        expected = {"result": result, "allele_presence": observe_allele(result)}
        if result.result_id != result_id or canonical_json(expected).encode("utf-8") != self.artifact(row[3]):
            raise IntegrityError("QC result cannot be reproduced with the stored inputs")
        return freeze(json.loads(canonical_json(dict(expected, profile=profile, measurements=measurements))))

    def qc_history(self, observation_id: str) -> Tuple[Any, ...]:
        self._row(observation_id, "observation")
        ids = [r[0] for r in self.conn.execute("SELECT id FROM prov_qc_reports WHERE observation_id=? ORDER BY rowid",
                                              (observation_id,))]
        return tuple(self.qc_report(key) for key in ids)

    def _import_targets(self, report):
        targets, locators = set(), set()
        accounting = report.get("context_accounting") == "context-accounting-v1"
        if "context_accounting" in report and not accounting:
            raise IntegrityError("Unknown context accounting version")
        counts = dict.fromkeys(("ACCEPTED", "REJECTED", "NOT_CARRIED", "NOT_SELECTED"), 0)
        if report["status"] not in ("COMPLETE", "FAILED"):
            raise IntegrityError("Unknown import status")
        if (report["status"] == "COMPLETE") != (report["error"] is None):
            raise IntegrityError("Inconsistent import error/status")
        for entry in report["entries"]:
            locator, status = entry["locator"], entry["status"]
            if locator in locators or status not in counts:
                raise IntegrityError("Duplicate locator or invalid disposition")
            locators.add(locator)
            counts[status] += 1
            if status != "ACCEPTED":
                if (any(entry[k] is not None for k in ("allele_id", "source_id", "observation_id"))
                        or entry["context_ids"] or not entry["reason"]):
                    raise IntegrityError("Rejected/skipped entry has invalid links or no reason")
                continue
            if entry["reason"] is not None or (not entry["context_ids"] and not accounting):
                raise IntegrityError("Accepted entry requires contexts and no rejection reason")
            observation = json.loads(self._row(entry["observation_id"], "observation")[3])
            source = json.loads(self._row(entry["source_id"], "source")[3])
            if accounting:
                slots = entry["context_slots"]
                collection = source["original"]["context_collection"]
                complete = isinstance(collection, list) and bool(collection)
                expected = collection if complete else [None] if collection is None or collection == [] else []
                if (type(slots) is not list or len(slots) > 64 or len(slots) != len(expected)
                        or type(entry["context_enumeration_complete"]) is not bool
                        or entry["context_enumeration_complete"] != complete
                        or [s["context_id"] for s in slots if s["context_id"] is not None] != entry["context_ids"]):
                    raise IntegrityError("Context slot inventory mismatch")
                for index, slot in enumerate(slots):
                    if slot["slot_index"] != index or slot["requested_context"] != expected[index]:
                        raise IntegrityError("Context slot source mismatch")
                    if slot["context_id"] is None:
                        if slot["resolution"] != "UNRESOLVED" or not slot["reason_codes"]:
                            raise IntegrityError("Unresolved slot requires reasons")
                    else:
                        context = json.loads(self._row(slot["context_id"], "context")[3])
                        requested = dict(slot["requested_context"], allele_id=entry["allele_id"])
                        if context != requested or slot["resolution"] != "RESOLVED" or slot["reason_codes"]:
                            raise IntegrityError("Resolved slot context mismatch")
            self._row(entry["allele_id"], "allele")
            if (observation["allele_id"] != entry["allele_id"] or
                    observation["source_record_id"] != entry["source_id"] or source["locator"] != locator):
                raise IntegrityError("Import association mismatch")
            for context in entry["context_ids"]:
                if json.loads(self._row(context, "context")[3])["allele_id"] != entry["allele_id"]:
                    raise IntegrityError("Import context/allele mismatch")
                targets.add(context)
            targets.update(entry[k] for k in ("allele_id", "source_id", "observation_id"))
        if counts != report["counts"]:
            raise IntegrityError("Import disposition counts do not reconcile")
        return targets

    def save_import(self, input_sha256: str, mapping_sha256: str, report) -> str:
        """Persist immutable completed/failed enumeration and exact record associations."""
        with self.atomic():
            self.artifact(input_sha256)
            self.artifact(mapping_sha256)
            targets = self._import_targets(report)
            for entry in report["entries"]:
                if entry["source_id"] is not None:
                    source = json.loads(self._row(entry["source_id"], "source")[3])
                    if (source["artifact_sha256"] != input_sha256 or
                            source["original"].get("mapping_sha256") != mapping_sha256):
                        raise IntegrityError("Import input/mapping association mismatch")
            report_hash = self.add_artifact(canonical_json(report).encode("utf-8"))
            key = stable_id("import-v1", [input_sha256, mapping_sha256, report_hash])
            if self.conn.execute("SELECT 1 FROM prov_imports WHERE id=?", (key,)).fetchone() is None:
                self.conn.execute("INSERT INTO prov_imports VALUES (?,?,?,?)",
                                  (key, input_sha256, mapping_sha256, report_hash))
                self.conn.executemany("INSERT INTO prov_import_records VALUES (?,?)",
                                      [(key, target) for target in sorted(targets)])
            self.import_report(key)
        return key

    def import_report(self, import_id: str):
        row = self.conn.execute("SELECT input_sha256,mapping_sha256,report_sha256 FROM prov_imports WHERE id=?",
                                (import_id,)).fetchone()
        if row is None:
            raise IntegrityError("Missing import")
        for artifact in row:
            self.artifact(artifact)
        if stable_id("import-v1", list(row)) != import_id:
            raise IntegrityError("Import identity mismatch")
        report = json.loads(self.artifact(row[2]))
        targets = self._import_targets(report)
        actual = {r[0] for r in self.conn.execute("SELECT record_id FROM prov_import_records WHERE import_id=?",
                                                (import_id,))}
        if targets != actual:
            raise IntegrityError("Import links do not match report")
        for target in targets:
            self.verify(target)
        return freeze(dict(report, import_id=import_id, input_sha256=row[0], mapping_sha256=row[1],
                           report_sha256=row[2]))
