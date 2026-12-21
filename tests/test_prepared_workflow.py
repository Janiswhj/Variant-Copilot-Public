"""Synthetic prepared-file to QC/review/classification/report acceptance fixtures."""
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
import io
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

import test_ingest
from full_acmg_engine.config import FoundationConfig
from full_acmg_engine.combining import POLICY
from full_acmg_engine.execution.prepared import run_prepared, prepared_ledger
from full_acmg_engine.execution.replay import replay_prepared
from full_acmg_engine.models import PolicyRef, Strength
from full_acmg_engine.policies import PolicyProfile, PolicyLevel, legacy_combiner_capabilities
from full_acmg_engine.qc import QCProfile
from full_acmg_engine.reports import build_prepared_report, render
from full_acmg_engine.serialization import canonical_json
from full_acmg_engine.storage import Repository, IntegrityError
from full_acmg_engine.cli import main


class PreparedWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_ingest.IngestionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.repo, self.spec = self.fixture.repo, self.fixture.spec
        strengths = dict(legacy_combiner_capabilities().strengths)
        strengths["PP5"] = strengths["BP6"] = ()
        strengths["PS2"] = (Strength.STRONG, Strength.VERY_STRONG)
        self.profile = PolicyProfile(PolicyRef("synthetic-supplied", "1"), PolicyLevel.GENERAL,
            strengths, ("synthetic-profile",), automation_authorizations=("synthetic-auto",))
        self.config = FoundationConfig("foundation-config-v1", self.spec.reference, (self.profile.ref,), POLICY)
        self.qc = QCProfile("synthetic", "1", self.spec.reference, ("assay-1",), ("chr1",), 2,
                            10, 20, True, {"purpose": "synthetic test, not scientific threshold"})

    def row(self, sample="S1", **kwargs):
        return test_ingest.row(sample, evidence="PS1=MET|PS2=MET|PM2=.|BS1=0",
                               weights="PS1=Strong|PS2=Strong", **kwargs)

    def controls(self, approve=True, **qc):
        decision = {"approve": True, "reviewer_id": "synthetic-reviewer", "rationale": "Synthetic independent facts"}
        return {"qc": dict({"alternate_count": 1, "callable_locus": True, "depth": 30,
                            "genotype_quality": 60, "filter_pass": True}, **qc),
                "fact_groups": {"PS1": "synthetic-study-1", "PS2": "synthetic-study-2"},
                "decisions": {"PS1": decision, "PS2": decision} if approve else {}}

    def run_file(self, rows, controls, **kwargs):
        path = self.fixture.table(rows)
        return run_prepared(self.repo, path, self.spec, self.config, (self.profile,), self.qc, controls, **kwargs)

    def test_exit_check_every_input_accounted_for(self):
        rows = [self.row("S1"), self.row("S2"), self.row("S3", position="0"), self.row("S4")]
        report = self.run_file(rows, {"line:2": self.controls(), "line:3": self.controls(False),
                                      "line:5": self.controls(depth=1)})
        self.assertEqual(report["status"], "COMPLETED")
        self.assertEqual(dict(report["counts"]), {"CLASSIFIED": 1, "REVIEW_REQUIRED": 2, "REJECTED": 1})
        self.assertEqual(report["input_count"], 4)
        self.assertEqual(report["input_count"], report["output_count"])
        self.assertTrue(report["enumeration_complete"])
        first, pending, rejected, failed_qc = report["entries"]
        self.assertEqual(first["execution"]["tier"], "Pathogenic")
        self.assertIsNone(pending["execution"]["tier"])
        pending_trace = json.loads(self.repo.artifact(pending["execution"]["trace_sha256"]))
        self.assertEqual(pending_trace["operational_failures"], [])
        self.assertIn("INCOMPLETE_EXECUTION", pending_trace["reason_codes"])
        self.assertIsNone(rejected["execution"])
        self.assertIsNone(failed_qc["execution"]["tier"])
        audit = json.loads(self.repo.artifact(first["execution"]["review_sha256"]))
        states = {a["criterion"]: a["state"] for a in audit["assessments"]}
        self.assertEqual(states["PM2"], "NOT_EVALUATED")
        self.assertEqual(states["BS1"], "NOT_MET")
        self.assertEqual(states["PP1"], "NOT_EVALUATED")
        qc_audit = json.loads(self.repo.artifact(failed_qc["execution"]["review_sha256"]))
        self.assertTrue(all(a["applied_strength"] == "NONE" for a in qc_audit["assessments"]))
        exported = build_prepared_report(self.repo, report["workflow_id"])
        self.assertEqual(exported["output_rows"], 4)
        self.assertEqual(exported["rows"][0]["accepted"], 2)
        self.assertNotIn("S1", canonical_json(exported))
        for format in ("json", "tsv", "html"):
            self.assertEqual(render(exported, format)[1]["rows"], 4)
        self.repo.check_integrity()

    def test_repeat_has_no_duplicate_interpretations(self):
        rows, controls = [self.row()], {"line:2": self.controls()}
        first = self.run_file(rows, controls)
        before = tuple(self.repo.conn.iterdump())
        self.assertEqual(first, self.run_file(rows, controls))
        self.assertEqual(before, tuple(self.repo.conn.iterdump()))

    def test_recover_after_terminal_ledger_write_failure(self):
        from full_acmg_engine.models import RunManifest
        original = self.repo.put
        def fail_terminal(model):
            if (isinstance(model, RunManifest) and model.versions.get("prepared_workflow_id")
                    and model.versions.get("status") == "COMPLETED"):
                raise RuntimeError("synthetic terminal write failure")
            return original(model)
        with patch.object(self.repo, "put", side_effect=fail_terminal):
            with self.assertRaises(RuntimeError):
                self.run_file([self.row()], {"line:2": self.controls()})
        self.assertEqual(self.repo.conn.execute("SELECT count(*) FROM prov_records WHERE kind='interpretation'").fetchone()[0], 1)
        recovered = self.run_file([self.row()], {"line:2": self.controls()})
        self.assertEqual(recovered["status"], "COMPLETED")
        self.assertEqual(self.repo.conn.execute("SELECT count(*) FROM prov_records WHERE kind='interpretation'").fetchone()[0], 1)

    def test_unknown_qc_and_missing_controls(self):
        for control in ({}, {"line:2": self.controls(callable_locus=None)}):
            result = self.run_file([self.row()], control)
            self.assertEqual(result["entries"][0]["status"], "REVIEW_REQUIRED")

    def test_automation_and_prohibited(self):
        controls = self.controls(False)
        controls["decisions"] = {c: {"authorization": "synthetic-auto"} for c in ("PS1", "PS2")}
        result = self.run_file([self.row()], {"line:2": controls})
        self.assertEqual(result["entries"][0]["execution"]["tier"], "Pathogenic")
        controls["decisions"]["PS1"] = {"authorization": "not-authorized"}
        result = self.run_file([self.row()], {"line:2": controls})
        self.assertEqual(result["entries"][0]["status"], "REVIEW_REQUIRED")
        self.assertIsNone(result["entries"][0]["execution"])

    def test_shared_facts_block_counting(self):
        controls = self.controls()
        controls["fact_groups"] = {}
        report = self.run_file([self.row()], {"line:2": controls})
        self.assertEqual(report["entries"][0]["status"], "REVIEW_REQUIRED")
        self.assertIsNone(report["entries"][0]["execution"]["tier"])

    def test_repeated_contexts_require_reconciliation(self):
        report = self.run_file([self.row(), self.row()], {"line:2": self.controls(), "line:3": self.controls()})
        self.assertEqual(report["counts"]["REVIEW_REQUIRED"], 2)
        self.assertTrue(all(e["execution"] is None for e in report["entries"]))

    def test_partial_import_never_claims_total_completeness(self):
        self.spec = replace(self.spec, max_records=1)
        report = self.run_file([self.row("S1"), self.row("S2")], {"line:2": self.controls()})
        self.assertFalse(report["enumeration_complete"])
        self.assertEqual(report["status"], "FAILED")
        self.assertIsNone(report["entries"][0]["execution"]["tier"])

    def test_cancel_accounts_for_remaining_records(self):
        result = self.run_file([self.row("S1"), self.row("S2")], {}, cancelled=lambda: True)
        self.assertEqual(result["status"], "CANCELLED")
        self.assertEqual(result["counts"]["CANCELLED"], 2)

    def test_bad_strength_rolls_back_preparation(self):
        row = self.row()
        row["weights"] = "PS1=Strong"
        result = self.run_file([row], {"line:2": self.controls()})
        self.assertEqual(result["entries"][0]["status"], "REVIEW_REQUIRED")
        self.assertEqual(self.repo.conn.execute("SELECT count(*) FROM prov_records WHERE kind='assessment'").fetchone()[0], 0)

    def test_alias_prohibition_and_unsupported_strength(self):
        scenarios = [("PM2_Supporting=MET", "", "PM2", "Supporting", "CLASSIFIED"),
                     ("PP5=MET", "PP5=Supporting", "PP5", "Supporting", "CLASSIFIED"),
                     ("PS2=MET", "PS2=Very_Strong", "PS2", "Very Strong", "REVIEW_REQUIRED")]
        for evidence, weights, code, _, expected in scenarios:
            row = self.row()
            row.update(evidence=evidence, weights=weights)
            controls = self.controls(False)
            controls["fact_groups"] = {}
            controls["decisions"] = {code: {"approve": True, "reviewer_id": "test", "rationale": "synthetic"}}
            report = self.run_file([row], {"line:2": controls})
            self.assertEqual(report["entries"][0]["status"], expected)
            audit = json.loads(self.repo.artifact(report["entries"][0]["execution"]["review_sha256"]))
            target = next(a for a in audit["assessments"] if a["criterion"] == code)
            if code == "PP5":
                self.assertEqual(target["eligibility"], "SUPPRESSED")
                self.assertEqual(target["applied_strength"], "NONE")

    def test_qc_cardinality_mismatch(self):
        report = self.run_file([self.row()], {"line:2": self.controls(alternate_count=2)})
        self.assertEqual(report["entries"][0]["status"], "REVIEW_REQUIRED")
        self.assertIsNone(report["entries"][0]["execution"])

    def test_tsv_path(self):
        path = self.fixture.table([self.row()], kind="tsv")
        result = run_prepared(self.repo, path, self.spec, self.config, (self.profile,),
                              self.qc, {"line:2": self.controls()})
        self.assertEqual(result["entries"][0]["execution"]["tier"], "Pathogenic")
        path.unlink()
        self.assertEqual(replay_prepared(self.repo, result["workflow_id"])["status"], "MATCH")

    def test_sqlite_input_remains_read_only(self):
        path = self.fixture.root / "source.sqlite"
        conn = sqlite3.connect(str(path))
        self.addCleanup(conn.close)
        values = self.row()
        conn.execute("CREATE TABLE prepared_variants (record_id INTEGER PRIMARY KEY," + ",".join(values) + ")")
        conn.execute("INSERT INTO prepared_variants VALUES (" + ",".join("?" for _ in range(len(values) + 1)) + ")",
                     [1] + list(values.values()))
        conn.commit()
        before = tuple(conn.iterdump())
        result = run_prepared(self.repo, path, self.spec, self.config, (self.profile,), self.qc,
                              {"prepared_variants:1:row:1": self.controls()})
        self.assertEqual(result["entries"][0]["execution"]["tier"], "Pathogenic")
        self.assertEqual(before, tuple(conn.iterdump()))
        self.assertEqual(replay_prepared(self.repo, result["workflow_id"])["status"], "MATCH")

    def test_vcf_alt_sample_dispositions(self):
        from test_inputs_sources import HAS_VCF
        if not HAS_VCF:
            self.skipTest("VCF dependency unavailable")
        body = test_ingest.VCF.replace("#CHROM", '##FORMAT=<ID=ACMG_WEIGHTS,Number=A,Type=String,Description="Per ALT weights">\n#CHROM')
        body = body.replace("GT:ACMG_EVIDENCE", "GT:ACMG_EVIDENCE:ACMG_WEIGHTS")
        body = body.replace("0/1:PS1=1,PS2=1", "0/1:PS1=1,PS2=1:PS1=Strong,PS2=Strong")
        body = body.replace("0/2:PS1=0,PS2=1", "0/2:PS1=0,PS2=1:PS1=Strong,PS2=Strong")
        path = self.fixture.root / "variants.vcf"
        path.write_text(body, encoding="utf-8")
        first, second = "record:1:alt:1:sample:S1", "record:1:alt:2:sample:S2"
        c1, c2 = test_ingest.input_context("S1"), test_ingest.input_context("S2")
        c2["genotype"] = "0/2"
        spec = replace(self.spec, reader_mapping={"vcf_scope": "FORMAT"}, context_by_locator={first: c1, second: c2})
        one, two = self.controls(False, alternate_count=2), self.controls(False, alternate_count=2)
        decision = {"approve": True, "reviewer_id": "synthetic", "rationale": "fixture only"}
        one["decisions"] = {"PS1": decision}
        two["decisions"] = {"PS2": decision}
        result = run_prepared(self.repo, path, spec, self.config, (self.profile,), self.qc, {first: one, second: two})
        self.assertEqual(result["input_count"], 4)
        self.assertEqual(result["counts"], {"CLASSIFIED": 2, "NOT_CARRIED": 2})
        self.assertEqual(len(build_prepared_report(self.repo, result["workflow_id"])["rows"]), 4)
        self.assertEqual(replay_prepared(self.repo, result["workflow_id"])["status"], "MATCH")
        import gzip
        compressed = self.fixture.root / "variants.vcf.gz"
        compressed.write_bytes(gzip.compress(body.encode("utf-8")))
        compressed_result = run_prepared(self.repo, compressed, spec, self.config, (self.profile,),
                                         self.qc, {first: one, second: two})
        compressed.unlink()
        self.assertEqual(replay_prepared(self.repo, compressed_result["workflow_id"])["status"], "MATCH")

    def test_explicit_rejection_does_not_count(self):
        controls = self.controls()
        for value in controls["decisions"].values():
            value["approve"] = False
        report = self.run_file([self.row()], {"line:2": controls})
        exported = build_prepared_report(self.repo, report["workflow_id"])
        self.assertEqual(exported["rows"][0]["accepted"], 0)
        self.assertEqual(exported["rows"][0]["suppressed"], 4)  # Two rejected plus prohibited PP5/BP6.

    def test_ledger_tampering_detected(self):
        from full_acmg_engine.models import RunManifest
        report = self.run_file([self.row()], {"line:2": self.controls()})
        raw = json.loads(canonical_json(report))
        raw["output_count"] = 0
        sha = self.repo.add_artifact(canonical_json(raw).encode("utf-8"))
        self.repo.put(RunManifest(self.config.config_id, "synthetic", (sha,), self.config.selected_policies,
            {"prepared_workflow_id": report["workflow_id"], "import_id": report["import_id"],
             "status": "COMPLETED", "ledger_sha256": sha}))
        with self.assertRaises(ValueError):
            prepared_ledger(self.repo, report["workflow_id"])

    def test_shipped_fixture_cli(self):
        request_path = Path(__file__).resolve().parents[1] / "examples" / "workflow_request.json"
        database = self.fixture.root / "shipped.sqlite"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--database", str(database), "init"]), 0)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--database", str(database), "run-prepared", "--request", str(request_path)]), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["counts"], {"CLASSIFIED": 1, "REJECTED": 1, "REVIEW_REQUIRED": 2})
        self.assertTrue(result["enumeration_complete"])

    def test_execution_failure_recorded_and_all_rows_retained(self):
        with patch("full_acmg_engine.execution.prepared.execute", side_effect=RuntimeError("private")):
            result = self.run_file([self.row("S1"), self.row("S2")], {"line:2": self.controls(), "line:3": self.controls()})
        self.assertEqual(result["counts"]["FAILED"], 2)
        self.assertNotIn("private", canonical_json(result))

    def test_cli_complete_file_and_report(self):
        path = self.fixture.table([self.row()])
        request = {"input_path": path.name, "ingestion": self.spec, "config": self.config,
                   "profiles": [self.profile], "qc_profile": self.qc, "rows": {"line:2": self.controls()}}
        request_path = self.fixture.root / "workflow.json"
        request_path.write_text(canonical_json(request), encoding="utf-8")
        database = self.fixture.root / "research.sqlite"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--database", str(database), "init"]), 0)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--database", str(database), "run-prepared", "--request", str(request_path)]), 0)
        result = json.loads(out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--database", str(database), "report", "--workflow-id", result["workflow_id"]]), 0)
        self.assertEqual(json.loads(out.getvalue())["rows"][0]["tier"], "Pathogenic")
