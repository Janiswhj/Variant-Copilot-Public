import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("engine", ROOT / "Full ACMG Classification Engine.py")
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)


class ClassificationTests(unittest.TestCase):
    def test_acmg_amp_2015_table_5_combinations(self):
        cases = [
            ({"PVS1": True, "PS1": True}, "Pathogenic"),
            ({"PVS1": True, "PM1": True, "PM2": True}, "Pathogenic"),
            ({"PVS1": True, "PM1": True, "PP1": True}, "Pathogenic"),
            ({"PVS1": True, "PP1": True, "PP2": True}, "Pathogenic"),
            ({"PS1": True, "PS2": True}, "Pathogenic"),
            ({"PS1": True, "PM1": True, "PM2": True, "PM3": True}, "Pathogenic"),
            ({"PS1": True, "PM1": True, "PM2": True, "PP1": True, "PP2": True}, "Pathogenic"),
            ({"PS1": True, "PM1": True, "PP1": True, "PP2": True, "PP3": True, "PP4": True}, "Pathogenic"),
            ({"PVS1": True, "PM1": True}, "Likely Pathogenic"),
            ({"PS1": True, "PM1": True}, "Likely Pathogenic"),
            ({"PS1": True, "PM1": True, "PM2": True}, "Likely Pathogenic"),
            ({"PS1": True, "PP1": True, "PP2": True}, "Likely Pathogenic"),
            ({"PM1": True, "PM2": True, "PM3": True}, "Likely Pathogenic"),
            ({"PM1": True, "PM2": True, "PP1": True, "PP2": True}, "Likely Pathogenic"),
            ({"PM1": True, "PP1": True, "PP2": True, "PP3": True, "PP4": True}, "Likely Pathogenic"),
            ({"BA1": True}, "Benign"),
            ({"BS1": True, "BS2": True}, "Benign"),
            ({"BS1": True, "BP1": True}, "Likely Benign"),
            ({"BP1": True, "BP2": True}, "Likely Benign"),
        ]
        classifier = engine.FullACMGClassifier()
        for evidence, expected in cases:
            with self.subTest(evidence=evidence):
                classifier.evaluate_evidence(evidence)
                self.assertEqual(classifier.calculate_final_tier(), expected)

    def test_unmet_and_conflicting_combinations_are_vus(self):
        classifier = engine.FullACMGClassifier()
        cases = [
            {}, {"PVS1": True}, {"PS1": True}, {"PM1": True, "PM2": True},
            {"BS1": True}, {"BP1": True},
            {"PS1": True, "PS2": True, "BA1": True},
        ]
        for evidence in cases:
            with self.subTest(evidence=evidence):
                classifier.evaluate_evidence(evidence)
                self.assertEqual(classifier.calculate_final_tier(), "Uncertain Significance (VUS)")

    def test_adjusted_strength_and_no_double_count(self):
        c = engine.FullACMGClassifier()
        c.evaluate_evidence({"PVS1": True, "PM2": True})
        self.assertEqual(c.calculate_final_tier(), "Likely Pathogenic")
        c.evaluate_evidence({"PVS1": True, "PM2": True}, {"PM2": "Supporting"})
        self.assertEqual(c.calculate_final_tier(), "Uncertain Significance (VUS)")
        with self.assertRaises(ValueError):
            c.evaluate_evidence({"PM2": True, "PM2_Supporting": True})

    def test_validation_and_state_reset(self):
        c = engine.FullACMGClassifier()
        for payload in ({"af_global": float("nan")}, {"af_eas": -1}, {"revel_score": 2},
                        {"functional_assay_harmful": "false"}, {"cadd_score": "invalid"}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                c.evaluate_all_rules(payload)
        c.evaluate_evidence({"PS1": True, "PS2": True})
        c.evaluate_evidence({})
        self.assertEqual(c.calculate_final_tier(), "Uncertain Significance (VUS)")
        for evidence, weights in [({"BAD": True}, None), ({"PS1": 1}, None), ({}, []),
                                  ({"PS1": True}, {"PS1": "Very Strong"})]:
            with self.assertRaises(ValueError):
                c.evaluate_evidence(evidence, weights)

    def test_strength_adjustments_and_standard_code_boundary(self):
        c = engine.FullACMGClassifier()
        c.evaluate_evidence(
            {"PP1": True, "PP2": True, "PP3": True}, {"PP1": "Strong"}
        )
        self.assertEqual(c.calculate_final_tier(), "Likely Pathogenic")
        c.evaluate_evidence({"BP1": True, "BP2": True}, {"BP1": "Strong"})
        self.assertEqual(c.calculate_final_tier(), "Likely Benign")
        with self.assertRaises(ValueError):
            c.evaluate_evidence({"PX1": True})


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.coordinator = engine.PipelineCoordinator(":memory:")
        self.addCleanup(self.coordinator.close)

    @staticmethod
    def request(variant="V1"):
        return {"patient_id": "P1", "variant_id": variant,
                "evidence": {"PS1": True, "PS2": True},
                "patient": {"phenotype_hpo": "HP:0001250"},
                "variant": {"gene_symbol": "GENE1", "chromosome": "1", "position": 123,
                            "ref_allele": "A", "alt_allele": "G"},
                "source_versions": {"annotation": "synthetic-test-v1"}}

    def count(self, table):
        return self.coordinator.connection.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]

    def test_batch_audit_snapshot_and_replay(self):
        request = self.request()
        result = self.coordinator.process_batch([request, self.request("V2")])
        self.assertEqual([r["final_tier"] for r in result], ["Pathogenic"] * 2)
        self.assertEqual(self.count("automated_acmg_interpretations"), 2)
        self.assertEqual(self.count("acmg_evidence_audit_trails"), 2 * len(engine.FullACMGClassifier.DEFAULT_EVIDENCE_STATUS))
        self.assertEqual(self.count("variant_clinical_summary"), 2)
        row = self.coordinator.connection.execute("SELECT * FROM acmg_run_snapshots LIMIT 1").fetchone()
        self.assertEqual(json.loads(row["input_json"]), request)
        self.assertEqual(row["rule_version"], engine.RULE_VERSION)
        self.assertTrue(self.coordinator.replay_interpretation(result[0]["interpretation_id"])["matches"])
        audit = engine.schema.list_met_evidence_codes(self.coordinator.connection,
                                                     interpretation_id=result[0]["interpretation_id"])
        self.assertEqual({r["acmg_code"] for r in audit}, {"PS1", "PS2"})
        self.assertEqual(len(engine.schema.list_variants_by_gene(self.coordinator.connection, "GENE1")), 2)

    def test_legacy_entry_point_and_absent_coordinates(self):
        tier = self.coordinator.process_and_store("P1", "V1", {
            "af_global": 0, "consequence": "stop_gained", "is_haploinsufficiency_gene": True,
            "functional_assay_harmful": True})
        self.assertEqual(tier, "Pathogenic")
        row = self.coordinator.connection.execute("SELECT * FROM variant_annotations").fetchone()
        self.assertIsNone(row["position"])
        self.assertTrue(self.coordinator.replay_interpretation(1)["matches"])

    def test_optional_metadata_sort_and_patient_date(self):
        request = self.request()
        request["patient"]["referred_date"] = "2020-01-02"
        self.coordinator.process_batch([request, {"patient_id": "P2", "variant_id": "V2",
                                                "evidence": {"PS1": True, "PS2": True}}])
        conn = self.coordinator.connection
        self.assertEqual(len(engine.schema.sort_interpretations_by_clinical_priority(conn)), 2)
        self.assertEqual(conn.execute("SELECT referred_date FROM clinical_patients WHERE patient_id='P1'").fetchone()[0], "2020-01-02")

    def test_failed_write_rolls_back_entire_batch(self):
        conn = self.coordinator.connection
        conn.execute("CREATE TRIGGER fail_second BEFORE INSERT ON automated_acmg_interpretations "
                     "WHEN NEW.variant_id = 'V2' BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.coordinator.process_batch([self.request(), self.request("V2")])
        for table in ("clinical_patients", "variant_annotations", "automated_acmg_interpretations",
                      "acmg_run_snapshots", "acmg_evidence_audit_trails"):
            self.assertEqual(self.count(table), 0)

    def test_invalid_requests_write_nothing(self):
        for update in ({"payload": {}}, {"patient_id": ""}, {"variant": {"position": -1}},
                       {"extra": True}, {"evidence": {"PS1": "true"}}):
            request = self.request()
            request.update(update)
            with self.assertRaises(ValueError):
                self.coordinator.process_batch([self.request(), request])
        self.assertEqual(self.count("automated_acmg_interpretations"), 0)

    def test_queue_consumes_once_and_failure_stays_pending(self):
        ids = self.coordinator.enqueue_batch([self.request(), self.request("V2")])
        self.assertEqual(len(self.coordinator.process_pending_batch(limit=1)), 1)
        self.assertEqual(self.coordinator.process_pending_batch()[0]["queue_id"], ids[1])
        self.assertEqual(self.coordinator.process_pending_batch(), [])
        conn = self.coordinator.connection
        with conn:
            conn.execute("INSERT INTO acmg_input_queue(request_json) VALUES (?)", (json.dumps(self.request("V3")),))
            conn.execute("INSERT INTO acmg_input_queue(request_json) VALUES (?)", ('{"bad": true}',))
        with self.assertRaises(ValueError):
            self.coordinator.process_pending_batch()
        self.assertEqual(self.count("automated_acmg_interpretations"), 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM acmg_input_queue WHERE interpretation_id IS NULL").fetchone()[0], 2)

    def test_replay_rejects_modified_snapshot_or_version(self):
        self.coordinator.process_batch([self.request()])
        conn = self.coordinator.connection
        with conn:
            conn.execute("UPDATE acmg_run_snapshots SET rule_version = 'different'")
        with self.assertRaises(ValueError):
            self.coordinator.replay_interpretation(1)
        with conn:
            conn.execute("UPDATE acmg_run_snapshots SET rule_version = ?, input_json = '{}'", (engine.RULE_VERSION,))
        with self.assertRaises(ValueError):
            self.coordinator.replay_interpretation(1)

    def test_repeated_variant_preserves_history(self):
        request = self.request()
        self.coordinator.process_batch([request])
        request["evidence"] = {"BA1": True}
        request["variant"]["gene_symbol"] = "GENE2"
        self.coordinator.process_batch([request])
        self.assertEqual(self.count("automated_acmg_interpretations"), 2)
        self.assertEqual(self.coordinator.replay_interpretation(1)["final_tier"], "Pathogenic")
        self.assertEqual(self.coordinator.replay_interpretation(2)["final_tier"], "Benign")

    def test_helper_respects_outer_transaction(self):
        conn = self.coordinator.connection
        with self.assertRaises(RuntimeError):
            with conn:
                engine.schema.insert_many(conn, "INSERT INTO clinical_patients(patient_id, phenotype_hpo) VALUES (?, ?)", [("P1", "")])
                raise RuntimeError("later operation failed")
        self.assertEqual(self.count("clinical_patients"), 0)

    def test_old_schema_migration_preserves_foreign_keys_and_reviews(self):
        with tempfile.TemporaryDirectory() as directory:
            db = str(Path(directory) / "old.db")
            conn = sqlite3.connect(db)
            old_sql = engine.schema.SCHEMA_SQL
            for column in ("chromosome TEXT", "position INTEGER", "ref_allele TEXT",
                           "alt_allele TEXT", "gene_symbol TEXT", "consequence TEXT"):
                old_sql = old_sql.replace(column + ",", column + " NOT NULL,")
            conn.executescript(old_sql)
            with conn:
                conn.execute("INSERT INTO clinical_patients(patient_id, phenotype_hpo) VALUES ('old', '')")
                conn.execute("INSERT INTO variant_annotations(variant_id,chromosome,position,ref_allele,alt_allele,gene_symbol,consequence) VALUES ('old','1',1,'A','G','GENE','missense')")
                conn.execute("INSERT INTO automated_acmg_interpretations(patient_id,variant_id,computed_final_tier,is_manually_reviewed,manual_final_tier) VALUES ('old','old','Pathogenic',1,'Benign')")
                conn.execute("INSERT INTO acmg_evidence_audit_trails(interpretation_id,patient_id,variant_id,acmg_code,evaluation_status,assigned_weight) VALUES (1,'old','old','PS1','MET','Strong')")
            conn.close()
            with engine.PipelineCoordinator(db) as coordinator:
                coordinator.process_and_store("new", "new", {})
                self.assertEqual(coordinator.connection.execute("PRAGMA foreign_key_check").fetchall(), [])
                row = coordinator.connection.execute("SELECT * FROM automated_acmg_interpretations WHERE interpretation_id=1").fetchone()
                self.assertEqual(row["manual_final_tier"], "Benign")
                self.assertEqual(coordinator.connection.execute("SELECT COUNT(*) FROM acmg_evidence_audit_trails WHERE interpretation_id=1").fetchone()[0], 1)
            with engine.PipelineCoordinator(db) as coordinator:
                self.assertTrue(coordinator.replay_interpretation(2)["matches"])


if __name__ == "__main__":
    unittest.main()
