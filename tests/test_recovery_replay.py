"""Recovery faults and retained-artifact replay on synthetic, isolated databases."""
from contextlib import redirect_stdout
from dataclasses import replace
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_execution
import test_prepared_workflow
from full_acmg_engine.cli import main
from full_acmg_engine.errors import ContractError
from full_acmg_engine.execution import execute, status
from full_acmg_engine.execution.prepared import run_prepared
from full_acmg_engine.execution.replay import replay_execution, replay_prepared
from full_acmg_engine.models import PolicyRef, RunManifest
from full_acmg_engine.serialization import canonical_json
from full_acmg_engine.storage import IntegrityError, Repository


class RecoveryReplayTests(unittest.TestCase):
    def execution(self):
        fixture = test_execution.ExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def prepared(self):
        fixture = test_prepared_workflow.PreparedWorkflowTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_execution_interruptions_at_each_checkpoint_and_retry(self):
        for boundary in range(1, 5):
            with self.subTest(boundary=boundary):
                f = self.execution()
                before = f.conn.execute("SELECT count(*) FROM prov_records").fetchone()[0]
                calls = []
                def interrupt():
                    calls.append(1)
                    if len(calls) == boundary:
                        raise SystemExit("synthetic process interruption")
                    return False
                with self.assertRaises(SystemExit):
                    execute(f.repo, f.request, interrupt)
                # Only the committed RUNNING receipt survives, even mid-completion.
                self.assertEqual(f.conn.execute("SELECT count(*) FROM prov_records").fetchone()[0], before + 1)
                self.assertFalse(f.conn.in_transaction)
                started = f.repo.get(f.conn.execute("SELECT id FROM prov_records WHERE kind='manifest'").fetchone()[0])
                run_id = started["versions"]["execution_run_id"]
                attempt = started["versions"]["attempt_id"]
                self.assertEqual(status(f.repo, run_id)["unterminated_attempt_ids"], (attempt,))
                self.assertEqual(replay_execution(f.repo, run_id)["status"], "INCOMPLETE")
                completed = execute(f.repo, f.request)
                self.assertEqual(completed["recovery_of_attempt_ids"], (attempt,))
                self.assertEqual(replay_execution(f.repo, run_id)["status"], "MATCH")
                self.assertEqual(f.conn.execute("SELECT count(*) FROM prov_records WHERE kind='interpretation'").fetchone()[0], 1)
                self.assertEqual(f.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(f.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_failed_terminal_receipt_leaves_visible_unterminated_attempt(self):
        f = self.execution()
        put = f.repo.put
        def fail(model):
            if isinstance(model, RunManifest) and model.versions.get("status") == "FAILED":
                raise sqlite3.OperationalError("synthetic disk failure")
            return put(model)
        with patch("full_acmg_engine.execution.combine", side_effect=RuntimeError), patch.object(f.repo, "put", side_effect=fail):
            with self.assertRaises(sqlite3.OperationalError):
                execute(f.repo, f.request)
        result = execute(f.repo, f.request)
        self.assertEqual(len(result["recovery_of_attempt_ids"]), 1)
        f.repo.check_integrity()

    def test_replay_detects_hash_valid_but_wrong_trace_and_blocks_reuse(self):
        f = self.execution()
        result = execute(f.repo, f.request)
        terminal = f.repo.get(f.conn.execute("SELECT id FROM prov_records WHERE kind='manifest' ORDER BY rowid DESC LIMIT 1").fetchone()[0])
        trace = json.loads(f.repo.artifact(result["trace_sha256"]))
        trace["pending_count"] += 10
        sha = f.repo.add_artifact(canonical_json(trace).encode("utf-8"))
        f.repo.put(RunManifest(terminal["config_id"], terminal["code_version"],
            (terminal["input_sha256"][0], result["review_sha256"], sha), f.config.selected_policies,
            dict(result, trace_sha256=sha)))
        f.repo.check_integrity()  # Correct hashes alone cannot catch this.
        before = tuple(f.conn.iterdump())
        replay = replay_execution(f.repo, result["execution_run_id"])
        self.assertEqual(replay["status"], "MISMATCH")
        self.assertIn("trace", replay["differences"])
        with self.assertRaises(ContractError):
            execute(f.repo, f.request)
        self.assertEqual(before, tuple(f.conn.iterdump()))

    def test_changed_code_refuses_old_replay(self):
        f = self.execution()
        result = execute(f.repo, f.request)
        with patch("full_acmg_engine.execution.replay.code_digest", return_value="different"):
            self.assertEqual(replay_execution(f.repo, result["execution_run_id"])["status"], "CODE_VERSION_MISMATCH")

    def test_missing_retained_artifact_is_not_success(self):
        f = self.execution()
        result = execute(f.repo, f.request)
        with patch.object(f.repo, "artifact", side_effect=IntegrityError("Missing retained bytes")):
            with self.assertRaises(IntegrityError):
                replay_execution(f.repo, result["execution_run_id"])

    def test_prepared_replay_after_source_deleted_with_every_disposition(self):
        f = self.prepared()
        result = f.run_file([f.row("S1"), f.row("S2"), f.row("S3", position="0"), f.row("S4")],
            {"line:2": f.controls(), "line:3": f.controls(False), "line:5": f.controls(depth=1)})
        (f.fixture.root / "input.csv").unlink()
        before = tuple(f.repo.conn.iterdump())
        self.assertEqual(replay_prepared(f.repo, result["workflow_id"])["status"], "MATCH")
        self.assertEqual(before, tuple(f.repo.conn.iterdump()))

    def test_prepared_interruption_boundaries_and_atomic_qc(self):
        for stage in ("code_digest", "adapt_supplied", "execute", "ledger"):
            with self.subTest(stage=stage):
                f = self.prepared()
                controls = {"line:2": f.controls()}
                put = f.repo.put
                def fail_ledger(model):
                    if isinstance(model, RunManifest) and model.versions.get("ledger_sha256"):
                        raise SystemExit("synthetic interruption")
                    return put(model)
                fault = (patch.object(f.repo, "put", side_effect=fail_ledger) if stage == "ledger" else
                         patch("full_acmg_engine.execution.prepared." + stage, side_effect=SystemExit))
                with fault, self.assertRaises(SystemExit):
                    f.run_file([f.row()], controls)
                self.assertFalse(f.repo.conn.in_transaction)
                if stage == "adapt_supplied":
                    self.assertEqual(f.repo.conn.execute("SELECT count(*) FROM prov_records WHERE kind='assessment'").fetchone()[0], 0)
                    imported = f.repo.import_report(f.repo.conn.execute("SELECT id FROM prov_imports").fetchone()[0])
                    self.assertEqual(f.repo.qc_history(imported["entries"][0]["observation_id"]), ())
                result = f.run_file([f.row()], controls)
                attempts = status(f.repo, result["workflow_id"], prepared=True)
                self.assertEqual(len(attempts["unterminated_attempt_ids"]), 0 if stage == "code_digest" else 1)
                self.assertEqual(attempts["attempt_records"][-1]["recovery_of_attempt_ids"], attempts["unterminated_attempt_ids"])
                self.assertEqual(replay_prepared(f.repo, result["workflow_id"])["status"], "MATCH")
                self.assertEqual(f.repo.conn.execute("SELECT count(*) FROM prov_records WHERE kind='interpretation'").fetchone()[0], 1)

    def test_changed_policy_qc_and_reference_keep_old_replay(self):
        f = self.prepared()
        path = f.fixture.table([f.row()])
        controls = {"line:2": f.controls()}
        old = run_prepared(f.repo, path, f.spec, f.config, (f.profile,), f.qc, controls)
        profile = replace(f.profile, ref=PolicyRef(f.profile.ref.policy_id, "2"))
        config = replace(f.config, selected_policies=(profile.ref,))
        policy_changed = run_prepared(f.repo, path, f.spec, config, (profile,), f.qc, controls)
        qc_changed = run_prepared(f.repo, path, f.spec, f.config, (f.profile,), replace(f.qc, version="2", min_depth=100), controls)
        reference = replace(f.spec.reference, fasta_sha256="b" * 64)
        ref_changed = run_prepared(f.repo, path, replace(f.spec, reference=reference),
            replace(f.config, reference=reference), (f.profile,), replace(f.qc, version="3", reference=reference), controls)
        self.assertEqual(len({r["workflow_id"] for r in (old, policy_changed, qc_changed, ref_changed)}), 4)
        self.assertEqual(qc_changed["entries"][0]["status"], "REVIEW_REQUIRED")
        for result in (old, policy_changed, qc_changed, ref_changed):
            self.assertEqual(replay_prepared(f.repo, result["workflow_id"])["status"], "MATCH")

    def test_policy_and_resource_versions_cannot_be_rebound(self):
        f = self.prepared()
        result = f.run_file([f.row()], {"line:2": f.controls()})
        before = tuple(f.repo.conn.iterdump())
        with self.assertRaises(sqlite3.IntegrityError):
            f.repo.put(replace(f.profile, automation_authorizations=("different",)))
        qc_id = result["entries"][0]["qc_result_id"]
        from full_acmg_engine.qc import QCMeasurements
        retained = f.repo.qc_report(qc_id)
        with self.assertRaises(IntegrityError):
            f.repo.assess_qc(retained["result"]["observation_id"], replace(f.qc, min_depth=100),
                            QCMeasurements(**retained["measurements"]))
        self.assertEqual(before, tuple(f.repo.conn.iterdump()))
        self.assertEqual(replay_prepared(f.repo, result["workflow_id"])["status"], "MATCH")

    def test_changed_computation_is_detected_and_prepared_reuse_blocked(self):
        f = self.prepared()
        result = f.run_file([f.row()], {"line:2": f.controls()})
        from full_acmg_engine.execution import combine
        def changed(*args, **kwargs):
            original = combine(*args, **kwargs)
            return replace(original, pending_count=original.pending_count + 1)
        with patch("full_acmg_engine.execution.combine", side_effect=changed):
            replay = replay_prepared(f.repo, result["workflow_id"])
            self.assertEqual(replay["status"], "MISMATCH")
            self.assertIn("execution:row:1", replay["differences"])
            self.assertNotIn("S1", canonical_json(replay))
            with self.assertRaises(ContractError):
                f.run_file([f.row()], {"line:2": f.controls()})

    def test_replay_cli_is_read_only_and_requires_known_target(self):
        f = self.prepared()
        result = f.run_file([f.row()], {"line:2": f.controls()})
        path = f.fixture.root / "audit.sqlite"
        conn = sqlite3.connect(str(path))
        f.repo.conn.backup(conn)
        conn.close()
        before = path.read_bytes()
        for flag, identifier in (("--workflow-id", result["workflow_id"]),
                                 ("--run-id", result["entries"][0]["execution"]["execution_run_id"])):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["--database", str(path), "replay", flag, identifier]), 0)
            self.assertEqual(json.loads(output.getvalue())["status"], "MATCH")
        self.assertEqual(before, path.read_bytes())

    def test_abrupt_process_exit_rolls_back_after_reopen(self):
        script = '''
import json, os, sqlite3, sys
from full_acmg_engine.execution import execute
from full_acmg_engine.storage import Repository
conn = sqlite3.connect(sys.argv[1])
repo = Repository(conn)
calls = []
def crash():
    calls.append(1)
    if len(calls) == 4:
        os._exit(73)
    return False
execute(repo, json.loads(sys.argv[2]), crash)
'''
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal), tempfile.TemporaryDirectory() as directory:
                f = self.execution()
                path = Path(directory) / "crash.sqlite"
                conn = sqlite3.connect(str(path))
                f.conn.backup(conn)
                conn.execute("PRAGMA journal_mode=" + journal)  # Fixed test allowlist.
                conn.close()
                child = subprocess.run([sys.executable, "-B", "-c", script, str(path), json.dumps(f.request)],
                    cwd=str(Path(__file__).resolve().parents[1]), capture_output=True, timeout=30)
                self.assertEqual(child.returncode, 73, child.stderr.decode("utf-8", errors="replace"))
                conn = sqlite3.connect(str(path))
                try:
                    repo = Repository(conn)
                    repo.check_integrity()
                    self.assertEqual(conn.execute("SELECT count(*) FROM prov_records WHERE kind='interpretation'").fetchone()[0], 0)
                    self.assertEqual(execute(repo, f.request)["status"], "BUSY")
                    expiry = conn.execute("SELECT expires FROM prov_execution_leases ORDER BY id DESC LIMIT 1").fetchone()[0]
                    with patch("full_acmg_engine.storage.leases._now", return_value=expiry + 1):
                        completed = execute(repo, f.request)
                    self.assertEqual(len(completed["recovery_of_attempt_ids"]), 1)
                    self.assertEqual(replay_execution(repo, completed["execution_run_id"])["status"], "MATCH")
                    self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                finally:
                    conn.close()
