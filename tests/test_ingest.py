"""Prepared ingestion contracts and durable dispositions; synthetic offline inputs."""

import csv
from dataclasses import replace
import gzip
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from full_acmg_engine.ingest import IngestionSpec, ingest_file
from full_acmg_engine.ingest.prepared import _PreparedReader
from full_acmg_engine.models import ReferenceIdentity
from full_acmg_engine.storage import Repository, migrate, IntegrityError
from full_acmg_engine.storage import repository as storage
from test_inputs_sources import HAS_VCF


def input_context(sample="S1", disease="D1"):
    return {"assay_id": "assay-1", "family_id": "F1", "genotype": "0/1",
            "contexts": [{"gene": "GENE", "transcript": "TX", "transcript_version": "1",
                          "disease": disease, "inheritance": "AD", "mechanism": "LOF",
                          "scope_id": sample, "scope_kind": "case"}]}


def row(sample="S1", **updates):
    values = dict(patient_id=sample, genome_build="GRCh38", chromosome="chr1", position="123",
                  ref_allele="A", alt_allele="G", evidence="PS1=MET|PM2=.|BS1=0",
                  weights="PS1=Strong", context=json.dumps(input_context(sample)))
    values.update(updates)
    return values


VCF = '''##fileformat=VCFv4.2
##reference=GRCh38
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">
##FORMAT=<ID=ACMG_EVIDENCE,Number=A,Type=String,Description="Evidence per ALT">
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2
chr1\t123\t.\tA\tG,T\t60\tPASS\t.\tGT:ACMG_EVIDENCE\t0/1:PS1=1,PS2=1\t0/2:PS1=0,PS2=1
'''


class IngestionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        migrate(self.conn)
        self.repo = Repository(self.conn)
        self.spec = IngestionSpec(ReferenceIdentity("GRCh38", "synthetic-ref", "a" * 64),
                                  "synthetic-map-v1", "prepared-no-normalization-v1")

    def table(self, rows, kind="csv"):
        path = self.root / ("input." + kind)
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]), delimiter="\t" if kind == "tsv" else ",")
            writer.writeheader()
            writer.writerows(rows)
        return path

    def test_csv_retains_context_and_original_evidence_without_decisions(self):
        path = self.table([row()])
        original = path.read_bytes()
        report = ingest_file(self.repo, path, self.spec)
        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual(dict(report["counts"]), {"ACCEPTED": 1, "REJECTED": 0, "NOT_CARRIED": 0, "NOT_SELECTED": 0})
        entry = report["entries"][0]
        source = self.repo.get(entry["source_id"])
        self.assertEqual(source["original"]["row"]["evidence"], "PS1=MET|PM2=.|BS1=0")
        self.assertEqual(source["original"]["evidence_states"]["PM2"], "NOT_EVALUATED")
        self.assertEqual(source["original"]["evidence_states"]["BS1"], "NOT_MET")
        self.assertEqual(self.repo.get(entry["allele_id"])["contig"], "chr1")
        self.assertEqual(self.repo.artifact(report["input_sha256"]), original)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM prov_records WHERE kind IN "
                                          "('assessment','accepted','interpretation')").fetchone()[0], 0)
        self.repo.check_integrity()

    def test_relatives_deduplicate_allele_not_observations_or_contexts(self):
        report = ingest_file(self.repo, self.table([row("S1"), row("S2")]), self.spec)
        one, two = report["entries"]
        self.assertEqual(one["allele_id"], two["allele_id"])
        self.assertNotEqual(one["observation_id"], two["observation_id"])
        self.assertNotEqual(one["context_ids"], two["context_ids"])
        self.assertNotEqual(one["source_id"], two["source_id"])

    def test_multiple_disease_contexts_and_tsv(self):
        context = input_context()
        context["contexts"].extend(input_context(disease="D2")["contexts"])
        report = ingest_file(self.repo, self.table([row(context=json.dumps(context))], "tsv"), self.spec)
        self.assertEqual(len(report["entries"][0]["context_ids"]), 2)
        self.assertEqual(report["counts"]["ACCEPTED"], 1)

    def test_rejects_build_alleles_missing_context_and_ambiguous_genotypes(self):
        records = [row(genome_build="unknown"), row(genome_build="GRCh37"), row(alt_allele="<DEL>"),
                   row(ref_allele="a"), row(context="{}"), row(context=json.dumps(dict(input_context(), genotype="./1"))),
                   row(context=json.dumps(dict(input_context(), genotype="0/2"))), row()]
        report = ingest_file(self.repo, self.table(records), self.spec)
        self.assertEqual(report["counts"]["REJECTED"], 7)
        self.assertEqual(report["counts"]["ACCEPTED"], 1)
        for entry in report["entries"][:-1]:
            self.assertTrue(entry["reason"])
            self.assertIsNone(entry["source_id"])

    def test_context_identity_conflicts_are_rejected(self):
        wrong = input_context("wrong-sample")
        family = input_context()
        family["contexts"][0].update(scope_kind="family", scope_id="wrong-family")
        duplicate = input_context()
        duplicate["contexts"] *= 2
        unknown = dict(input_context(), typo="ignored?")
        records = [row(context=json.dumps(value)) for value in (wrong, family, duplicate, unknown)]
        records.append(row(gene_symbol="OTHER"))
        # All tabular records must share the same columns.
        for record in records:
            record.setdefault("gene_symbol", "")
        report = ingest_file(self.repo, self.table(records), self.spec)
        self.assertEqual(report["counts"]["REJECTED"], 5)

    def test_build_override_does_not_hide_conflict(self):
        spec = replace(self.spec, reader_mapping={"genome_build_value": "GRCh38"})
        report = ingest_file(self.repo, self.table([row(genome_build="GRCh37")]), spec)
        self.assertEqual(report["counts"]["REJECTED"], 1)

    def test_sidecar_is_explicit_and_mapping_versions_affect_identity(self):
        path = self.table([row(context="")])
        sidecar = {"line:2": input_context()}
        spec = replace(self.spec, context_by_locator=sidecar)
        sidecar["line:2"]["assay_id"] = "mutated"
        first = ingest_file(self.repo, path, spec)
        same = ingest_file(self.repo, path, spec)
        revised = ingest_file(self.repo, path, replace(spec, mapping_version="v2"))
        self.assertEqual(first["import_id"], same["import_id"])
        self.assertNotEqual(first["import_id"], revised["import_id"])
        self.assertNotEqual(first["entries"][0]["source_id"], revised["entries"][0]["source_id"])
        self.assertEqual(self.repo.get(first["entries"][0]["observation_id"])["assay_id"], "assay-1")

    def test_unmatched_and_conflicting_sidecar_never_silent(self):
        path = self.table([row()])
        report = ingest_file(self.repo, path, replace(self.spec, context_by_locator={"line:2": input_context()}))
        self.assertEqual(report["counts"]["REJECTED"], 1)
        report = ingest_file(self.repo, path, replace(self.spec, context_by_locator={"line:999": input_context()}))
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["unused_context_locators"], ("line:999",))

    def test_structural_failure_retains_failed_report_and_prefix(self):
        path = self.table([row()])
        original = _PreparedReader.records

        def broken(reader):
            yield from original(reader)
            raise ValueError("synthetic broken next record")

        with patch.object(_PreparedReader, "records", broken):
            report = ingest_file(self.repo, path, self.spec)
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["counts"]["ACCEPTED"], 1)
        self.assertIn("synthetic broken", report["error"])
        self.repo.check_integrity()

    def test_limits_and_bad_header(self):
        path = self.table([row(), row("S2")])
        with self.assertRaises(ValueError):
            ingest_file(self.repo, path, replace(self.spec, max_bytes=2))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM prov_artifacts").fetchone()[0], 0)
        report = ingest_file(self.repo, path, replace(self.spec, max_records=1))
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["counts"]["ACCEPTED"], 1)
        path.write_text("duplicate,duplicate\n1,2\n", encoding="utf-8")
        report = ingest_file(self.repo, path, self.spec)
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(len(report["entries"]), 0)

    def test_storage_failure_rolls_back_whole_import(self):
        self.conn.execute("CREATE TRIGGER injected BEFORE INSERT ON prov_imports "
                          "BEGIN SELECT RAISE(ABORT,'injected failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            ingest_file(self.repo, self.table([row()]), self.spec)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM prov_records").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM prov_artifacts").fetchone()[0], 0)

    def test_caller_transaction_owns_import(self):
        self.conn.execute("BEGIN")
        ingest_file(self.repo, self.table([row()]), self.spec)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM prov_imports").fetchone()[0], 0)

    def test_offline_only_and_no_identifier_override(self):
        for mapping in ({"lookup_providers": "gnomad"}, {"patient_id_value": "other"}):
            with self.assertRaises(ValueError):
                replace(self.spec, reader_mapping=mapping)
        report = ingest_file(self.repo, self.table([row(source_queries='[{"provider":"gnomad"}]')]), self.spec)
        self.assertEqual(report["counts"]["REJECTED"], 1)

    def test_sqlite_read_only_source(self):
        path = self.root / "prepared.sqlite"
        conn = sqlite3.connect(str(path))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            values = row()
            columns = list(values)
            conn.execute("CREATE TABLE prepared_variants (record_id INTEGER PRIMARY KEY," +
                         ",".join(columns) + ")")
            conn.execute("INSERT INTO prepared_variants VALUES (" + ",".join("?" for _ in range(len(values)+1)) + ")",
                         [1] + list(values.values()))
            conn.commit()
            report = ingest_file(self.repo, path, self.spec)
            self.assertEqual(report["counts"]["ACCEPTED"], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM prepared_variants").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'prov_%'").fetchall(), [])
        finally:
            conn.close()

    @unittest.skipUnless(HAS_VCF, "Install requirements.txt for VCF tests")
    def test_vcf_and_gzip_preserve_alt_indices_and_account_for_noncarriers(self):
        metadata = {"record:1:alt:1:sample:S1": input_context("S1"),
                    "record:1:alt:2:sample:S2": dict(input_context("S2"), genotype="0/2")}
        spec = replace(self.spec, reader_mapping={"vcf_scope": "FORMAT"}, context_by_locator=metadata)
        for suffix in ("vcf", "vcf.gz"):
            with self.subTest(suffix=suffix):
                path = self.root / ("input." + suffix)
                path.write_bytes(gzip.compress(VCF.encode()) if suffix.endswith("gz") else VCF.encode())
                report = ingest_file(self.repo, path, spec)
                self.assertEqual(dict(report["counts"]), {"ACCEPTED": 2, "REJECTED": 0, "NOT_CARRIED": 2, "NOT_SELECTED": 0})
                accepted = [e for e in report["entries"] if e["status"] == "ACCEPTED"]
                self.assertEqual([self.repo.get(e["source_id"])["alternate_index"] for e in accepted], [1, 2])
                self.assertEqual([self.repo.get(e["observation_id"])["sample_id"] for e in accepted], ["S1", "S2"])

    @unittest.skipUnless(HAS_VCF, "Install requirements.txt for VCF tests")
    def test_vcf_missing_genotype_and_ambiguous_cardinality_rejected(self):
        path = self.root / "bad.vcf"
        path.write_text(VCF.replace("0/1:", "./1:"), encoding="utf-8")
        spec = replace(self.spec, reader_mapping={"vcf_scope": "FORMAT"})
        report = ingest_file(self.repo, path, spec)
        self.assertEqual(report["counts"]["REJECTED"], 3)
        path.write_text(VCF.replace("Number=A", "Number=1"), encoding="utf-8")
        report = ingest_file(self.repo, path, spec)
        self.assertEqual(report["counts"]["ACCEPTED"], 0)
        self.assertEqual(report["counts"]["REJECTED"], 2)

    def test_report_guards_and_corruption(self):
        report = ingest_file(self.repo, self.table([row()]), self.spec)
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("DELETE FROM prov_imports")
        self.conn.rollback()
        self.conn.execute("DROP TRIGGER prov_artifacts_update")
        self.conn.execute("UPDATE prov_artifacts SET body=? WHERE sha256=?", (b"bad", report["mapping_sha256"]))
        self.conn.commit()
        with self.assertRaises(IntegrityError):
            self.repo.import_report(report["import_id"])
        with self.assertRaises(IntegrityError):
            self.repo.get(report["entries"][0]["source_id"])

    @unittest.skipUnless(HAS_VCF, "Install requirements.txt for VCF tests")
    def test_selected_vcf_samples_have_explicit_dispositions(self):
        path = self.root / "selected.vcf"
        path.write_text(VCF, encoding="utf-8")
        spec = replace(self.spec, reader_mapping={"vcf_scope": "FORMAT", "sample": "S1"},
                       context_by_locator={"record:1:alt:1:sample:S1": input_context()})
        report = ingest_file(self.repo, path, spec)
        self.assertEqual(dict(report["counts"]),
                         {"ACCEPTED": 1, "REJECTED": 0, "NOT_CARRIED": 1, "NOT_SELECTED": 2})

    @unittest.skipUnless(HAS_VCF, "Install requirements.txt for VCF tests")
    def test_duplicate_samples_and_vcf_context_genotype_conflict(self):
        path = self.root / "bad.vcf"
        path.write_text(VCF.replace("\tS1\tS2", "\tS1\tS1"), encoding="utf-8")
        spec = replace(self.spec, reader_mapping={"vcf_scope": "FORMAT"})
        report = ingest_file(self.repo, path, spec)
        self.assertEqual(report["status"], "FAILED")
        path.write_text(VCF, encoding="utf-8")
        spec = replace(spec, context_by_locator={"record:1:alt:1:sample:S1": dict(input_context(), genotype="1/1")})
        report = ingest_file(self.repo, path, spec)
        self.assertEqual(report["counts"]["ACCEPTED"], 0)

    def test_gzip_decompressed_size_limit(self):
        path = self.root / "oversize.vcf.gz"
        path.write_bytes(gzip.compress(b"x" * 10000))
        with self.assertRaisesRegex(ValueError, "Decompressed"):
            ingest_file(self.repo, path, replace(self.spec, max_bytes=1000))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM prov_artifacts").fetchone()[0], 0)

    def test_checked_in_example_and_unknown_extensions(self):
        root = Path(__file__).resolve().parents[1]
        sidecar = json.loads((root / "examples/ingestion_contexts.json").read_text(encoding="utf-8"))
        report = ingest_file(self.repo, root / "examples/context_ingestion.csv",
                             replace(self.spec, context_by_locator=sidecar))
        self.assertEqual(report["counts"]["ACCEPTED"], 1)
        with self.assertRaises(ValueError):
            ingest_file(self.repo, self.root / "input.bcf", self.spec)

    def test_source_cannot_be_destination_database(self):
        path = self.root / "destination.sqlite"
        conn = sqlite3.connect(str(path))
        try:
            migrate(conn)
            with self.assertRaisesRegex(ValueError, "destination"):
                ingest_file(Repository(conn), path, self.spec)
            self.assertEqual(conn.execute("SELECT count(*) FROM prov_imports").fetchone()[0], 0)
        finally:
            conn.close()


class IngestionMigrationTests(unittest.TestCase):
    def test_v1_upgrade_preserves_existing_snapshots_and_guards(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("CREATE TABLE prov_migrations (version INTEGER PRIMARY KEY,label TEXT NOT NULL)")
        for statement in storage.DDL:
            conn.execute(statement)
        storage._guards(conn, storage.TABLES)
        conn.execute("INSERT INTO prov_migrations VALUES (1,'storage-v1')")
        conn.execute("INSERT INTO prov_artifacts VALUES (?,?)", (storage._hash(b"old"), b"old"))
        conn.commit()
        before = conn.execute("SELECT * FROM prov_artifacts").fetchall()
        migrate(conn)
        self.assertEqual(conn.execute("SELECT * FROM prov_artifacts").fetchall(), before)
        Repository(conn).check_integrity()

    def test_failed_v2_upgrade_keeps_v1_usable(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("CREATE TABLE prov_migrations (version INTEGER PRIMARY KEY,label TEXT NOT NULL)")
        for statement in storage.DDL:
            conn.execute(statement)
        storage._guards(conn, storage.TABLES)
        conn.execute("INSERT INTO prov_migrations VALUES (1,'storage-v1')")
        conn.commit()
        with patch.object(storage, "IMPORT_DDL", storage.IMPORT_DDL + ("INVALID SQL",)):
            with self.assertRaises(sqlite3.OperationalError):
                migrate(conn)
        self.assertEqual(conn.execute("SELECT version FROM prov_migrations").fetchall(), [(1,)])
        self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='prov_imports'").fetchone())
        migrate(conn)
