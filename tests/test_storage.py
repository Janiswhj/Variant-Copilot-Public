"""Module 02 tests use only synthetic temporary databases and artifact bytes."""

from dataclasses import replace
import sqlite3
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from full_acmg_engine.config import FoundationConfig
from full_acmg_engine.interfaces import SourceResult
from full_acmg_engine.models import (
    Allele, ReferenceIdentity, SourceRecord, SampleObservation, InterpretationContext,
    EvidenceFact, CriterionAssessment, RunManifest, PolicyRef, AssessmentState,
    ReviewStatus, Eligibility, Strength,
)
from full_acmg_engine.policies import PolicyProfile, PolicyLevel
from full_acmg_engine.serialization import canonical_json
from full_acmg_engine.storage import Repository, migrate, IntegrityError, StorageError, AcceptedSet, Interpretation
from full_acmg_engine.storage import repository
from test_engine import engine


class MigrationTests(unittest.TestCase):
    def test_fresh_repeat_and_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "research.sqlite")
            conn = sqlite3.connect(path)
            try:
                migrate(conn)
                migrate(conn)
                Repository(conn).check_integrity()
                self.assertEqual(conn.execute("SELECT count(*) FROM prov_migrations").fetchone()[0], 10)
            finally:
                conn.close()
            conn = sqlite3.connect(path)
            try:
                migrate(conn)
                Repository(conn).check_integrity()
            finally:
                conn.close()

    def test_legacy_rows_and_replay_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            coordinator = engine.PipelineCoordinator(str(Path(directory) / "legacy.sqlite"))
            self.addCleanup(coordinator.close)
            result = coordinator.process_batch([{"patient_id": "synthetic", "variant_id": "v1",
                                                 "evidence": {"PS1": True, "PS2": True}}])[0]
            conn = coordinator.connection
            before = list(conn.iterdump())
            engine.schema.initialize_provenance_connection(conn)
            after = set(conn.iterdump())
            self.assertTrue(set(before).issubset(after))
            self.assertTrue(coordinator.replay_interpretation(result["interpretation_id"])["matches"])
            self.assertEqual(conn.execute("SELECT count(*) FROM prov_records").fetchone()[0], 0)
            Repository(conn).check_integrity()
            coordinator.close()

    def test_old_required_coordinate_schema_preserved(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE variant_annotations (id TEXT PRIMARY KEY, chromosome TEXT NOT NULL)")
        conn.execute("INSERT INTO variant_annotations VALUES ('old','1')")
        conn.commit()
        migrate(conn)
        self.assertEqual(conn.execute("SELECT * FROM variant_annotations").fetchall(), [("old", "1")])
        self.assertEqual(conn.execute("PRAGMA table_info(variant_annotations)").fetchall()[1][3], 1)

    def test_migration_failure_rolls_back_ddl_and_version(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        with patch.object(repository, "DDL", repository.DDL + ("INVALID SQL",)):
            with self.assertRaises(sqlite3.OperationalError):
                migrate(conn)
        self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'prov_%'").fetchall(), [])
        migrate(conn)

    def test_outer_transaction_and_foreign_keys(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("BEGIN")
        with self.assertRaises(StorageError):
            migrate(conn)
        conn.rollback()
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN")
        migrate(conn)
        self.assertTrue(conn.in_transaction)
        conn.rollback()
        self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'prov_%'").fetchall(), [])

    def test_future_version_and_missing_trigger_rejected(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        migrate(conn)
        conn.execute("UPDATE prov_migrations SET version=99 WHERE version=1")
        conn.commit()
        with self.assertRaises(StorageError):
            migrate(conn)
        conn.execute("UPDATE prov_migrations SET version=1 WHERE version=99")
        conn.execute("DROP TRIGGER prov_records_delete")
        conn.commit()
        with self.assertRaises(IntegrityError):
            migrate(conn)

    def test_broken_legacy_foreign_key_aborts_additive_migration(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE old_parent (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE old_child (parent_id INTEGER REFERENCES old_parent(id))")
        conn.execute("INSERT INTO old_child VALUES (99)")
        conn.commit()
        with self.assertRaises(IntegrityError):
            migrate(conn)
        self.assertEqual(conn.execute("SELECT * FROM old_child").fetchall(), [(99,)])
        self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'prov_%'").fetchall(), [])


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        migrate(self.conn)
        self.repo = Repository(self.conn)
        self.raw = self.repo.add_artifact(b"synthetic prepared evidence")
        self.policy = PolicyProfile(PolicyRef("synthetic", "1"), PolicyLevel.GENERAL,
                                    {"PS1": (Strength.STRONG,)}, ("synthetic-source",))
        self.repo.put(self.policy)
        self.ref = ReferenceIdentity("GRCh38", "synthetic-ref", "a" * 64)
        self.allele = Allele(self.ref, "1", 10, "A", "G", "prepared-v1")
        self.repo.put(self.allele)
        self.source = SourceRecord(self.raw, "row:1", 1, {"missing": None, "zero": 0, "false": False})
        self.repo.put(self.source)
        self.context = InterpretationContext(self.allele.allele_id, "GENE", "TX", "1", "DISEASE",
                                             "AD", "LOF", "case-1", "case")
        self.repo.put(self.context)
        self.fact = EvidenceFact("fact-1", self.context.context_id, (self.source.record_id,), {"value": 1})
        self.repo.put(self.fact)
        self.assessment = CriterionAssessment(
            "assessment-1", self.context.context_id, "PS1", self.policy.ref,
            AssessmentState.MET, ReviewStatus.APPROVED, Eligibility.ELIGIBLE,
            Strength.STRONG, Strength.STRONG, fact_ids=(self.fact.event_id,),
            source_ids=(self.source.record_id,), reviewer_id="synthetic-reviewer", rationale="fixture only")
        self.repo.put(self.assessment)
        self.config = FoundationConfig("foundation-config-v1", self.ref, (self.policy.ref,),
                                       PolicyRef("legacy-table5", "test-version"))
        self.repo.put(self.config)
        self.manifest = RunManifest(self.config.config_id, "synthetic-code", (self.raw,),
                                    (self.policy.ref,), {"mapping": "synthetic-v1"})
        self.repo.put(self.manifest)
        self.accepted = AcceptedSet(self.context.context_id, (self.assessment.assessment_id,), "synthetic-gate")
        self.repo.put(self.accepted)
        self.result = Interpretation("result-1", self.context.context_id, self.manifest.manifest_id,
                                     self.accepted.accepted_set_id, "CLASSIFIED", "Uncertain Significance (VUS)")

    def test_roundtrip_and_revisions(self):
        self.repo.put(self.result)
        second = replace(self.result, interpretation_id="result-2", parent_id="result-1", rationale="new review")
        self.repo.put(second)
        self.assertEqual([r["interpretation_id"] for r in self.repo.history(self.context.context_id)],
                         ["result-1", "result-2"])
        self.assertEqual(canonical_json(self.repo.get("result-1")), canonical_json(self.result))
        with self.assertRaises(TypeError):
            self.repo.get("result-1")["tier"] = "Benign"
        self.repo.check_integrity()

    def test_durable_snapshot_read_only_history(self):
        self.repo.put(self.result)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.sqlite"
            target = sqlite3.connect(str(path))
            try:
                self.conn.backup(target)
            finally:
                target.close()
            readonly = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            try:
                repo = Repository(readonly)
                self.assertEqual(canonical_json(repo.get("result-1")), canonical_json(self.result))
                self.assertEqual(len(repo.history(self.context.context_id)), 1)
                repo.check_integrity()
                with self.assertRaises(sqlite3.OperationalError):
                    repo.add_artifact(b"not writable")
            finally:
                readonly.close()

    def test_observations_and_provider_raw_results(self):
        observation = SampleObservation("sample-1", None, "assay-1", self.allele.allele_id,
                                        self.source.record_id, (None, 1), {"zero": 0})
        self.repo.put(observation)
        self.repo.put(replace(observation, sample_id="sample-2"))
        provider = SourceResult("provider-1", self.context.context_id, "synthetic-provider",
                                "raw class", {"PP5": "MET"}, (self.raw,))
        self.repo.put(provider)
        self.assertEqual(self.repo.get(provider.request_id)["raw_assessments"]["PP5"], "MET")
        self.assertEqual(self.repo.get(observation.observation_id)["genotype"], (None, 1))

    def test_idempotence_and_conflicting_identity(self):
        self.assertEqual(self.repo.put(self.fact), self.fact.event_id)
        with self.assertRaises(IntegrityError):
            self.repo.put(replace(self.fact, observations={"value": 2}))
        self.assertEqual(self.repo.get(self.fact.event_id)["observations"]["value"], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.repo.put(replace(self.policy, source_ids=("different-source",)))

    def test_append_only_sql_guards(self):
        for table in repository.TABLES:
            with self.subTest(table=table):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.conn.execute("DELETE FROM " + table)
                self.conn.rollback()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE prov_records SET snapshot='{}'")
        self.conn.rollback()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT OR REPLACE INTO prov_artifacts VALUES (?,?)", (self.raw, b"replacement"))
        self.conn.rollback()
        self.assertEqual(self.repo.artifact(self.raw), b"synthetic prepared evidence")

    def test_interpretation_reference_mismatch(self):
        config = replace(self.config, reference=replace(self.ref, fasta_sha256="b" * 64))
        self.repo.put(config)
        manifest = replace(self.manifest, config_id=config.config_id)
        self.repo.put(manifest)
        with self.assertRaises(IntegrityError):
            self.repo.put(replace(self.result, manifest_id=manifest.manifest_id))

    def test_foreign_key_enforcement(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO prov_links VALUES (?,?,?)", ("missing", "source", self.source.record_id))
        self.conn.rollback()

    def test_cross_context_pending_and_duplicate_criteria_rejected(self):
        other = replace(self.context, scope_id="case-2")
        self.repo.put(other)
        with self.assertRaises(IntegrityError):
            self.repo.put(replace(self.assessment, assessment_id="cross", context_id=other.context_id))
        pending = CriterionAssessment("pending", self.context.context_id, "PS1", self.policy.ref)
        self.repo.put(pending)
        with self.assertRaises(IntegrityError):
            self.repo.put(AcceptedSet(self.context.context_id, ("pending",), "gate"))
        revised = replace(self.assessment, assessment_id="assessment-2", parent_id="assessment-1")
        self.repo.put(revised)
        with self.assertRaises(IntegrityError):
            self.repo.put(AcceptedSet(self.context.context_id, ("assessment-1", "assessment-2"), "gate"))
        self.repo.put(self.result)
        with self.assertRaises(IntegrityError):
            self.repo.put(replace(self.result, interpretation_id="cross-result", context_id=other.context_id,
                                  parent_id=self.result.interpretation_id))

    def test_missing_links_policies_and_artifacts(self):
        with self.assertRaises(IntegrityError):
            self.repo.put(replace(self.fact, event_id="bad", source_ids=("absent",)))
        with self.assertRaises(IntegrityError):
            self.repo.put(replace(self.source, artifact_sha256="b" * 64))
        with self.assertRaises(IntegrityError):
            self.repo.put(replace(self.assessment, assessment_id="bad", policy=PolicyRef("missing", "1")))
        with self.assertRaises(IntegrityError):
            self.repo.put(replace(self.manifest, policy_refs=()))

    def test_atomic_batch_and_caller_rollback(self):
        with self.assertRaises(IntegrityError):
            with self.repo.atomic():
                self.repo.put(self.result)
                self.repo.put(replace(self.result, interpretation_id="bad", manifest_id="absent"))
        with self.assertRaises(IntegrityError):
            self.repo.get(self.result.interpretation_id)
        self.conn.execute("BEGIN")
        self.repo.put(self.result)
        with self.assertRaises(IntegrityError):
            self.repo.put(replace(self.result, interpretation_id="bad", manifest_id="absent"))
        self.assertTrue(self.conn.in_transaction)
        self.assertEqual(self.repo.get("result-1")["interpretation_id"], "result-1")
        self.conn.rollback()
        with self.assertRaises(IntegrityError):
            self.repo.get("result-1")

    def test_failure_during_link_insert_rolls_back_record(self):
        self.conn.execute("CREATE TRIGGER fail_link BEFORE INSERT ON prov_links "
                          "WHEN NEW.owner_id='result-1' BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.repo.put(self.result)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM prov_records WHERE id='result-1'").fetchone())

    def test_corrupt_and_missing_artifacts_detected_on_history(self):
        self.repo.put(self.result)
        self.conn.execute("DROP TRIGGER prov_artifacts_update")
        self.conn.execute("UPDATE prov_artifacts SET body=? WHERE sha256=?", (b"corrupt", self.raw))
        self.conn.commit()
        with self.assertRaises(IntegrityError):
            self.repo.history(self.context.context_id)
        self.conn.execute("PRAGMA foreign_keys=OFF")
        self.conn.execute("DROP TRIGGER prov_artifacts_delete")
        self.conn.execute("DELETE FROM prov_artifacts")
        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys=ON")
        with self.assertRaises(IntegrityError):
            self.repo.history(self.context.context_id)

    def test_snapshot_corruption_detected(self):
        self.conn.execute("DROP TRIGGER prov_records_update")
        self.conn.execute("UPDATE prov_records SET snapshot='{}' WHERE id=?", (self.fact.event_id,))
        self.conn.commit()
        with self.assertRaises(IntegrityError):
            self.repo.get(self.fact.event_id)

    def test_parameterized_hostile_identifier_and_history_index(self):
        hostile = "x'; DROP TABLE prov_records; --"
        self.repo.put(replace(self.fact, event_id=hostile))
        self.assertEqual(self.repo.get(hostile)["event_id"], hostile)
        plan = self.conn.execute("EXPLAIN QUERY PLAN SELECT id FROM prov_records "
                                 "WHERE context_id=? AND kind='interpretation' ORDER BY rowid",
                                 (self.context.context_id,)).fetchall()
        self.assertTrue(any("prov_history" in r[3] for r in plan))


if __name__ == "__main__":
    unittest.main()
