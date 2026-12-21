"""Offline single-worker run, recovery and CLI tests with synthetic SQLite."""
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
import io
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import test_evidence_review
from full_acmg_engine.config import FoundationConfig
from full_acmg_engine.combining import POLICY
from full_acmg_engine.execution import execute, status, code_digest
from full_acmg_engine.cli import main
from full_acmg_engine.storage import Repository, migrate
from full_acmg_engine.models import RunManifest


class ExecutionTests(unittest.TestCase):
    def test_code_digest_orders_posix_relative_names(self):
        root = Path(__file__).resolve().parents[1]
        names = [path.relative_to(root).as_posix() for path in
                 (root / "full_acmg_engine").rglob("*.py")]
        names += ["Full ACMG Classification Engine.py", "schema.sql.py", "acmg_io.py", "acmg_sources.py"]
        ordered = sorted(names)
        self.assertEqual(ordered[0], "Full ACMG Classification Engine.py")
        payload = b"".join(name.encode("utf-8") + b"\0" + (root / name).read_bytes() + b"\0"
                           for name in ordered)
        self.assertEqual(code_digest(), hashlib.sha256(payload).hexdigest())

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        migrate(self.conn)
        self.repo = Repository(self.conn)
        fixture = test_evidence_review.ReviewTests()
        fixture.setUp()
        source = replace(fixture.source, artifact_sha256=self.repo.add_artifact(b"synthetic"))
        fact = replace(fixture.fact, source_ids=(source.record_id,))
        assessment = replace(fixture.a, source_ids=fact.source_ids)
        approved = fixture.approved(assessment)
        self.config = FoundationConfig("foundation-config-v1", fixture.allele.reference,
                                        (fixture.profile.ref,), POLICY)
        for item in (fixture.allele, fixture.context, fixture.profile, source, fact, assessment, approved, self.config):
            self.repo.put(item)
        self.request = {"config_id": self.config.config_id, "context_id": fixture.context.context_id,
                        "assessment_ids": [approved.assessment_id], "complete": True,
                        "operational_failures": []}

    def test_success_and_recovery(self):
        first = execute(self.repo, self.request)
        self.assertEqual(first["status"], "COMPLETED")
        before = tuple(self.conn.iterdump())
        self.assertEqual(first, execute(self.repo, self.request))
        self.assertEqual(before, tuple(self.conn.iterdump()))
        interpretation = self.repo.get(first["interpretation_id"])
        manifest = self.repo.get(interpretation["manifest_id"])
        self.assertIn(first["trace_sha256"], manifest["input_sha256"])
        trace = json.loads(self.repo.artifact(first["trace_sha256"]))
        self.assertEqual(trace["tier"], interpretation["tier"])
        self.assertEqual(len(status(self.repo, first["execution_run_id"])["attempt_records"]), 3)
        self.repo.check_integrity()

    def test_cancel_and_retry(self):
        cancelled = execute(self.repo, self.request, cancelled=lambda: True)
        self.assertEqual(cancelled["status"], "CANCELLED")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM prov_records WHERE kind='interpretation'").fetchone()[0], 0)
        result = execute(self.repo, self.request)
        self.assertEqual(result["status"], "COMPLETED")
        self.assertNotEqual(result["attempt_id"], cancelled["attempt_id"])
        self.assertEqual(result["recovery_of_attempt_ids"], ())
        self.assertEqual(status(self.repo, result["execution_run_id"])["unterminated_attempt_ids"], ())

    def test_failure_rollback_and_recovery(self):
        original = self.repo.put
        def fail(model):
            if isinstance(model, RunManifest) and model.versions.get("status") == "COMPLETED":
                raise RuntimeError("private payload must not be recorded")
            return original(model)
        with patch.object(self.repo, "put", side_effect=fail):
            result = execute(self.repo, self.request)
        self.assertEqual(result["status"], "FAILED")
        self.assertNotIn("private", str(result))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM prov_records WHERE kind='interpretation'").fetchone()[0], 0)
        self.assertEqual(execute(self.repo, self.request)["status"], "COMPLETED")

    def test_cancel_inside_completion_rolls_back(self):
        calls = []
        def cancel():
            calls.append(1)
            return len(calls) == 4
        self.assertEqual(execute(self.repo, self.request, cancel)["status"], "CANCELLED")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM prov_records WHERE kind='interpretation'").fetchone()[0], 0)

    def test_semantic_change(self):
        first = execute(self.repo, self.request)
        second = execute(self.repo, dict(self.request, complete=False))
        self.assertNotEqual(first["execution_run_id"], second["execution_run_id"])
        self.assertEqual(second["disposition"], "REVIEW_REQUIRED")
        self.assertIsNone(second["tier"])
        with patch("full_acmg_engine.execution.code_digest", return_value="new-code"):
            third = execute(self.repo, self.request)
        self.assertNotEqual(first["execution_run_id"], third["execution_run_id"])

    def test_missing_stage_input_recorded(self):
        result = execute(self.repo, dict(self.request, assessment_ids=["missing"]))
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(status(self.repo, result["execution_run_id"])["attempt_records"][-1]["status"], "FAILED")

    def test_cli_init_and_status_and_missing_database(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "test.sqlite")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["--database", path, "status", "--run-id", "absent"]), 1)
                self.assertFalse(Path(path).exists())
                self.assertEqual(main(["--database", path, "init"]), 0)
            disk = sqlite3.connect(path)
            self.conn.backup(disk)
            result = execute(Repository(disk), self.request)
            disk.close()
            request_path = Path(directory) / "request.json"
            request_path.write_text(json.dumps(self.request), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--database", path, "run", "--request", str(request_path)]), 0)
            request_path.write_text('{"complete":true,"complete":false}', encoding="utf-8")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["--database", path, "run", "--request", str(request_path)]), 1)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(["--database", path, "status", "--run-id", result["execution_run_id"]]), 0)
            self.assertEqual(json.loads(out.getvalue())["run_id"], result["execution_run_id"])
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(["--database", path, "report"]), 0)
            self.assertEqual(json.loads(out.getvalue())["output_rows"], 1)
