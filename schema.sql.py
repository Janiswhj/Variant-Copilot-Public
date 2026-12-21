#!/usr/bin/env python
# coding: utf-8

"""
SQLite schema and query helpers for the ACMG classification engine.

Foundation provenance migration v10 adds append-only streamed observation runs,
raw/ledger chunks, registered receipt indexes and completion seals. Storage is
owned by full_acmg_engine.storage; reference/no-call intake does not create
classification evidence or establish parental assay adequacy.

The schema stores patients, variant annotations, computed ACMG interpretations,
and per-code evidence audit trails. The helpers are intentionally small so this
file can be imported by the classification engine or run directly for a quick
database initialization check.

The opt-in context-workflow-v1 uses existing provenance artifacts/manifests and
import links for its parent/child ledgers; it introduces no schema migration.
The v2 guarded case-proposal extension also uses existing artifacts/manifests,
with retained prerequisite records and recomputed QC for isolated replay.
The prepared PP1 adapter reuses existing artifacts, facts and assessment records;
its atomic audit persistence requires no schema migration.
The individual prepared case adapters use the same append-only provenance tables.
The C05 SCN1A supplied phenotype/specimen contracts reuse EvidenceFact records
and retained source artifacts; no schema migration or automatic scoring is added.
The opt-in context-workflow-v5 retains C07 SCN1A candidates, complete fact lineage,
QC/source snapshots and pinned resources in existing artifacts/manifests. It does
not create actionable assessments and requires no schema migration.
Foundation provenance migration v5 adds an append-only execution lease log owned
by full_acmg_engine.storage.repository. It fences stored-assessment workers; the
legacy tables and queue helpers below do not implement parallel-worker claims.
Foundation provenance migration v6 adds durable batch definitions and ordered
input slots under the same storage owner. Coordinator dispatch/resume is not
implemented by these tables or the legacy queue helpers.
Foundation provenance migration v7 adds separate coordinator attempt and lease
records, with generation-fenced storage writes. Dispatch/resume wiring remains
outside this schema helper and is not enabled automatically.
Foundation provenance migration v8 adds append-only dispatch intents, slot
checkpoints and terminal batch receipts. The opt-in v2 Python dispatcher owns
these writes. Explicit resume, its CLI and retained batch replay use the same
v8 schema without a further migration.
Foundation provenance migration v9 adds immutable operational retry policy and
reservation rows. The opt-in v2 batch-retry command owns these writes; legacy
queue helpers and scientific classification rules remain unchanged.
"""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Iterable, List, Optional, Sequence


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS clinical_patients (
    patient_id TEXT PRIMARY KEY,
    phenotype_hpo TEXT NOT NULL,
    gender TEXT CHECK (gender IN ('Male', 'Female', 'Unknown')),
    referred_date TEXT DEFAULT CURRENT_DATE
);

CREATE TABLE IF NOT EXISTS variant_annotations (
    variant_id TEXT PRIMARY KEY,
    chromosome TEXT,
    position INTEGER,
    ref_allele TEXT,
    alt_allele TEXT,
    gene_symbol TEXT,
    consequence TEXT,
    gnomad_af_global REAL DEFAULT 0.0,
    gnomad_af_eas REAL DEFAULT 0.0,
    revel_score REAL DEFAULT 0.0,
    cadd_score REAL DEFAULT 0.0,
    splice_ai_score REAL DEFAULT 0.0,
    clinvar_significance TEXT DEFAULT 'Unknown',
    last_updated TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS automated_acmg_interpretations (
    interpretation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    computed_final_tier TEXT NOT NULL CHECK (
        computed_final_tier IN (
            'Pathogenic',
            'Likely Pathogenic',
            'Uncertain Significance (VUS)',
            'Likely Benign',
            'Benign'
        )
    ),
    pipeline_version TEXT DEFAULT 'v1.0.0',
    analyzed_at TEXT DEFAULT CURRENT_TIMESTAMP,
    is_manually_reviewed INTEGER NOT NULL DEFAULT 0 CHECK (is_manually_reviewed IN (0, 1)),
    manual_reviewed_by TEXT,
    manual_final_tier TEXT CHECK (
        manual_final_tier IS NULL OR manual_final_tier IN (
            'Pathogenic',
            'Likely Pathogenic',
            'Uncertain Significance (VUS)',
            'Likely Benign',
            'Benign'
        )
    ),
    curation_notes TEXT,
    FOREIGN KEY (patient_id) REFERENCES clinical_patients(patient_id) ON DELETE CASCADE,
    FOREIGN KEY (variant_id) REFERENCES variant_annotations(variant_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS acmg_evidence_audit_trails (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    interpretation_id INTEGER,
    patient_id TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    acmg_code TEXT NOT NULL,
    evaluation_status TEXT NOT NULL CHECK (evaluation_status IN ('MET', 'NOT_MET')),
    assigned_weight TEXT NOT NULL CHECK (
        assigned_weight IN (
            'Very Strong',
            'Strong',
            'Moderate',
            'Supporting',
            'Stand-alone',
            'None'
        )
    ),
    triggered_feature_value TEXT,
    FOREIGN KEY (interpretation_id)
        REFERENCES automated_acmg_interpretations(interpretation_id)
        ON DELETE CASCADE,
    FOREIGN KEY (patient_id) REFERENCES clinical_patients(patient_id) ON DELETE CASCADE,
    FOREIGN KEY (variant_id) REFERENCES variant_annotations(variant_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_variant_lookup
    ON variant_annotations(gene_symbol, consequence);

CREATE INDEX IF NOT EXISTS idx_variant_position
    ON variant_annotations(chromosome, position);

CREATE INDEX IF NOT EXISTS idx_audit_patient_variant
    ON acmg_evidence_audit_trails(patient_id, variant_id);

CREATE INDEX IF NOT EXISTS idx_audit_code_status
    ON acmg_evidence_audit_trails(acmg_code, evaluation_status);

CREATE INDEX IF NOT EXISTS idx_computed_tier
    ON automated_acmg_interpretations(computed_final_tier);

CREATE TABLE IF NOT EXISTS acmg_run_snapshots (
    interpretation_id INTEGER PRIMARY KEY
        REFERENCES automated_acmg_interpretations(interpretation_id) ON DELETE CASCADE,
    input_json TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    weights_json TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    evaluator_version TEXT NOT NULL,
    engine_sha256 TEXT NOT NULL,
    schema_sha256 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS acmg_input_queue (
    queue_id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_json TEXT NOT NULL,
    interpretation_id INTEGER UNIQUE
        REFERENCES automated_acmg_interpretations(interpretation_id),
    submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_audit_interpretation
    ON acmg_evidence_audit_trails(interpretation_id);

CREATE TABLE IF NOT EXISTS input_artifacts (
    artifact_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    format TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    mapping_json TEXT NOT NULL,
    adapter_version TEXT NOT NULL,
    UNIQUE(sha256, format, mapping_json, adapter_version)
);
CREATE TABLE IF NOT EXISTS input_imports (
    import_id INTEGER PRIMARY KEY,
    artifact_id INTEGER NOT NULL REFERENCES input_artifacts(artifact_id),
    status TEXT NOT NULL CHECK(status IN ('RUNNING', 'COMPLETE', 'FAILED')),
    processed INTEGER NOT NULL DEFAULT 0,
    rejected INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS input_rejections (
    rejection_id INTEGER PRIMARY KEY,
    import_id INTEGER NOT NULL REFERENCES input_imports(import_id),
    record_locator TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS interpretation_inputs (
    interpretation_id INTEGER PRIMARY KEY REFERENCES automated_acmg_interpretations(interpretation_id),
    artifact_id INTEGER NOT NULL REFERENCES input_artifacts(artifact_id),
    record_locator TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_payloads (
    sha256 TEXT PRIMARY KEY,
    body BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS source_retrievals (
    retrieval_id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    query_json TEXT NOT NULL,
    request_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    expires_at REAL NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('FOUND', 'NOT_FOUND', 'UNAVAILABLE', 'INVALID_RESPONSE')),
    http_status INTEGER,
    headers_json TEXT NOT NULL,
    payload_sha256 TEXT REFERENCES source_payloads(sha256),
    parser_version TEXT NOT NULL,
    dataset_version TEXT,
    attempts INTEGER NOT NULL,
    origin TEXT NOT NULL CHECK(origin IN ('NETWORK', 'LOCAL', 'OFFLINE_MISS')),
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_source_cache ON source_retrievals(cache_key, retrieval_id DESC);
CREATE TABLE IF NOT EXISTS source_observations (
    observation_id INTEGER PRIMARY KEY,
    retrieval_id INTEGER NOT NULL REFERENCES source_retrievals(retrieval_id),
    observation_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS interpretation_sources (
    interpretation_id INTEGER NOT NULL REFERENCES automated_acmg_interpretations(interpretation_id),
    retrieval_id INTEGER NOT NULL REFERENCES source_retrievals(retrieval_id),
    PRIMARY KEY(interpretation_id, retrieval_id)
);
CREATE TABLE IF NOT EXISTS criterion_assessments (
    assessment_id INTEGER PRIMARY KEY,
    interpretation_id INTEGER NOT NULL REFERENCES automated_acmg_interpretations(interpretation_id),
    acmg_code TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('MET', 'NOT_MET', 'NOT_EVALUATED')),
    weight TEXT NOT NULL,
    rationale TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    UNIQUE(interpretation_id, acmg_code)
);
CREATE TABLE IF NOT EXISTS assessment_sources (
    assessment_id INTEGER NOT NULL REFERENCES criterion_assessments(assessment_id),
    retrieval_id INTEGER NOT NULL REFERENCES source_retrievals(retrieval_id),
    PRIMARY KEY(assessment_id, retrieval_id)
);
CREATE TABLE IF NOT EXISTS interpretation_revisions (
    interpretation_id INTEGER PRIMARY KEY REFERENCES automated_acmg_interpretations(interpretation_id),
    parent_interpretation_id INTEGER NOT NULL REFERENCES automated_acmg_interpretations(interpretation_id),
    rationale TEXT NOT NULL
);

CREATE VIEW IF NOT EXISTS acmg_interpretation_summary AS
SELECT
    i.interpretation_id,
    i.patient_id,
    p.phenotype_hpo,
    i.variant_id,
    v.gene_symbol,
    v.consequence,
    v.gnomad_af_global,
    v.gnomad_af_eas,
    v.revel_score,
    v.cadd_score,
    v.splice_ai_score,
    i.computed_final_tier,
    i.manual_final_tier,
    i.is_manually_reviewed,
    i.analyzed_at
FROM automated_acmg_interpretations AS i
JOIN clinical_patients AS p ON p.patient_id = i.patient_id
JOIN variant_annotations AS v ON v.variant_id = i.variant_id;
"""


CLASSIFICATION_ORDER = {
    "Pathogenic": 5,
    "Likely Pathogenic": 4,
    "Uncertain Significance (VUS)": 3,
    "Likely Benign": 2,
    "Benign": 1,
}


def connect_database(db_file: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_file)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.row_factory = sqlite3.Row
    return conn


def enable_wal(conn):
    """Opt in on a local disk; WAL should not be used over a network filesystem."""
    if conn.in_transaction:
        raise ValueError("Enable WAL before starting a transaction")
    return conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]


def register_artifact(conn, artifact):
    import json
    mapping = json.dumps(artifact["mapping"], sort_keys=True, separators=(",", ":"), allow_nan=False)
    conn.execute(
        "INSERT OR IGNORE INTO input_artifacts(name, format, sha256, mapping_json, adapter_version) "
        "VALUES (?, ?, ?, ?, ?)",
        (artifact["name"], artifact["format"], artifact["sha256"], mapping, artifact["adapter_version"]),
    )
    return conn.execute(
        "SELECT artifact_id FROM input_artifacts WHERE sha256=? AND format=? AND mapping_json=? AND adapter_version=?",
        (artifact["sha256"], artifact["format"], mapping, artifact["adapter_version"]),
    ).fetchone()[0]


def get_interpretation_provenance(conn, interpretation_id):
    """Return explicit source/assessment links rather than mixing different runs."""
    return {
        "sources": [dict(row) for row in conn.execute(
            "SELECT r.* FROM source_retrievals r JOIN interpretation_sources s USING(retrieval_id) "
            "WHERE s.interpretation_id=? ORDER BY r.retrieval_id", (interpretation_id,))],
        "assessments": [dict(row) for row in conn.execute(
            "SELECT * FROM criterion_assessments WHERE interpretation_id=? ORDER BY acmg_code", (interpretation_id,))],
        "input": [dict(row) for row in conn.execute(
            "SELECT a.*, i.record_locator FROM input_artifacts a JOIN interpretation_inputs i USING(artifact_id) "
            "WHERE i.interpretation_id=?", (interpretation_id,))],
    }


def initialize_connection(conn: sqlite3.Connection) -> None:
    """Initialize or migrate without discarding existing interpretations.

    Older schemas required coordinates even when the API only supplied an ID.
    Allow NULL metadata instead of inventing coordinates for those requests.
    Schema changes are atomic; callers must not have an active transaction.
    """
    if conn.in_transaction:
        raise ValueError("Initialize the schema before starting a transaction")
    columns = conn.execute("PRAGMA table_info(variant_annotations)").fetchall()
    migrate = any(row[1] == "chromosome" and row[3] for row in columns)
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        if migrate:
            conn.execute("DROP VIEW IF EXISTS acmg_interpretation_summary")
            start = SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS variant_annotations")
            end = SCHEMA_SQL.index(";", start)
            ddl = SCHEMA_SQL[start:end].replace(
                "IF NOT EXISTS variant_annotations", "variant_annotations_migration"
            )
            conn.execute(ddl)
            names = ", ".join('"' + row[1] + '"' for row in columns)
            conn.execute(
                "INSERT INTO variant_annotations_migration (" + names + ") "
                "SELECT " + names + " FROM variant_annotations"
            )
            conn.execute("DROP TABLE variant_annotations")
            conn.execute("ALTER TABLE variant_annotations_migration RENAME TO variant_annotations")
        statement = ""
        for line in SCHEMA_SQL.splitlines(True):
            statement += line
            if sqlite3.complete_statement(statement):
                if "PRAGMA foreign_keys" not in statement:
                    conn.execute(statement)
                statement = ""
        if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.IntegrityError("Existing database contains broken foreign keys")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def initialize_database(db_file: str) -> None:
    with closing(connect_database(db_file)) as conn:
        initialize_connection(conn)


def initialize_provenance_connection(conn: sqlite3.Connection) -> None:
    """Explicitly migrate Modules 02-05 storage; legacy rows/classifier stay unchanged.

    This additive migration also accepts an empty database. It does not convert
    legacy evidence into approved new-context assessments. The storage package
    owns the provenance DDL and transaction handling.
    """
    from full_acmg_engine.storage import migrate
    migrate(conn)


def list_variants_by_gene(conn: sqlite3.Connection, gene_symbol: str) -> List[sqlite3.Row]:
    return conn.execute(
        """
        SELECT *
        FROM acmg_interpretation_summary
        WHERE gene_symbol = ?
        ORDER BY analyzed_at DESC, variant_id
        """,
        (gene_symbol,),
    ).fetchall()


def list_variants_by_tier(conn: sqlite3.Connection, tier: str) -> List[sqlite3.Row]:
    return conn.execute(
        """
        SELECT *
        FROM acmg_interpretation_summary
        WHERE computed_final_tier = ?
        ORDER BY gene_symbol, variant_id
        """,
        (tier,),
    ).fetchall()


def list_met_evidence_codes(
    conn: sqlite3.Connection,
    patient_id: Optional[str] = None,
    variant_id: Optional[str] = None,
    interpretation_id: Optional[int] = None,
) -> List[sqlite3.Row]:
    clauses = ["evaluation_status = 'MET'"]
    params: List[object] = []

    if patient_id is not None:
        clauses.append("patient_id = ?")
        params.append(patient_id)
    if variant_id is not None:
        clauses.append("variant_id = ?")
        params.append(variant_id)
    if interpretation_id is not None:
        clauses.append("interpretation_id = ?")
        params.append(interpretation_id)

    where_clause = " AND ".join(clauses)
    return conn.execute(
        f"""
        SELECT interpretation_id, patient_id, variant_id, acmg_code, assigned_weight, triggered_feature_value
        FROM acmg_evidence_audit_trails
        WHERE {where_clause}
        ORDER BY patient_id, variant_id, acmg_code
        """,
        params,
    ).fetchall()


def sort_interpretations_by_clinical_priority(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT *
        FROM acmg_interpretation_summary
        ORDER BY analyzed_at DESC, gene_symbol, variant_id
        """
    ).fetchall()
    return sorted(
        rows,
        key=lambda row: (
            -CLASSIFICATION_ORDER.get(row["computed_final_tier"], 0),
            row["gene_symbol"] or "",
            row["variant_id"],
        ),
    )


def insert_many(
    conn: sqlite3.Connection,
    sql: str,
    rows: Iterable[Sequence[object]],
) -> None:
    conn.executemany(sql, rows)


def _demo_database() -> None:
    db_path = Path(":memory:")
    with closing(connect_database(str(db_path))) as conn, conn:
        conn.executescript(SCHEMA_SQL)
        insert_many(
            conn,
            """
            INSERT INTO clinical_patients (patient_id, phenotype_hpo, gender)
            VALUES (?, ?, ?)
            """,
            [("P001", "HP:0001250", "Unknown")],
        )
        insert_many(
            conn,
            """
            INSERT INTO variant_annotations (
                variant_id,
                chromosome,
                position,
                ref_allele,
                alt_allele,
                gene_symbol,
                consequence
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [("chr17:g.43044295G>A", "17", 43044295, "G", "A", "BRCA1", "stop_gained")],
        )
        insert_many(
            conn,
            """
            INSERT INTO automated_acmg_interpretations (
                patient_id,
                variant_id,
                computed_final_tier
            )
            VALUES (?, ?, ?)
            """,
            [("P001", "chr17:g.43044295G>A", "Pathogenic")],
        )
        rows = sort_interpretations_by_clinical_priority(conn)
        print(f"schema initialized; {len(rows)} interpretation row(s) available")


if __name__ == "__main__":
    _demo_database()
