import csv
import gzip
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_engine import engine, ROOT


HAS_VCF = importlib.util.find_spec("vcf") is not None
VCV = b'''<?xml version="1.0"?><ClinVarResult-Set><VariationArchive VariationID="9" Accession="VCV000000009" Version="3" VariationName="synthetic"><ClassifiedRecord><Classifications><GermlineClassification><ReviewStatus>criteria provided</ReviewStatus><Description>Uncertain significance</Description></GermlineClassification></Classifications></ClassifiedRecord></VariationArchive></ClinVarResult-Set>'''
GENES = b'''"FILE CREATED: 2026-09-10"\n"GENE SYMBOL","DISEASE ID (MONDO)","CLASSIFICATION","MOI"\n"GENE1","MONDO:1","Definitive","AD"\n"GENE2","MONDO:2","Limited","AR"\n'''
GNOMAD_QUERY = {"variant_id": "1-123-A-G", "dataset": "gnomad_r4", "genome_build": "GRCh38"}
GNOMAD = json.dumps({"data": {"variant": {"variant_id": "1-123-A-G", "reference_genome": "GRCh38",
    "exome": {"ac": 1, "an": 100, "filters": [], "populations": [{"id": "eas", "ac": 0, "an": 0}]}, "genome": None}}}).encode()


class FakeHTTP:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, spec, timeout):
        self.calls.append((spec, timeout))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class InputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.c = engine.PipelineCoordinator(str(self.root / "results.db"))
        self.addCleanup(self.c.close)

    def test_csv_and_mapping_provenance_replay(self):
        result = self.c.import_file(ROOT / "examples/prepared.csv", batch_size=1)
        self.assertEqual((result["processed"], result["rejected"]), (2, 0))
        conn = self.c.connection
        states = dict(conn.execute("SELECT acmg_code,status FROM criterion_assessments WHERE interpretation_id=2"))
        self.assertEqual(states["PS3"], "NOT_EVALUATED")
        self.assertEqual(states["PM1"], "NOT_EVALUATED")
        self.assertTrue(self.c.replay_interpretation(1)["matches"])
        provenance = engine.schema.get_interpretation_provenance(conn, 1)
        self.assertEqual(provenance["input"][0]["record_locator"], "line:2")

    def test_custom_columns_and_rejections(self):
        path = self.root / "input.csv"
        path.write_text("person,build,chrom,pos,ref,alt,codes\nP1,GRCh38,1,123,A,G,BA1=1\nP1,GRCh38,1,bad,A,G,BA1=1\n", encoding="utf-8")
        mapping = dict(patient_id="person", genome_build="build", chromosome="chrom", position="pos",
                       ref_allele="ref", alt_allele="alt", evidence="codes")
        result = self.c.import_file(path, mapping=mapping, on_error="reject")
        self.assertEqual((result["processed"], result["rejected"]), (1, 1))
        self.assertEqual(self.c.connection.execute("SELECT COUNT(*) FROM input_rejections").fetchone()[0], 1)

    def test_failed_import_retains_only_prior_chunks(self):
        path = self.root / "input.csv"
        content = (ROOT / "examples/prepared.csv").read_text()
        path.write_text(content + "SYNTHETIC_001,GRCh38,1,bad,A,G,EXAMPLE,BA1=MET,\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.c.import_file(path, batch_size=1)
        self.assertEqual(self.c.connection.execute("SELECT status,processed,rejected FROM input_imports").fetchone()[:], ("FAILED", 2, 1))

    def test_sqlite_snapshot_includes_wal_and_does_not_modify_source(self):
        path = self.root / "input.db"
        conn = sqlite3.connect(str(path))
        self.addCleanup(conn.close)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE prepared_variants(record_id INTEGER PRIMARY KEY,patient_id,genome_build,chromosome,position,ref_allele,alt_allele,evidence)")
        with conn:
            conn.execute("INSERT INTO prepared_variants VALUES (1,'P1','GRCh38','1',123,'A','G','BA1=1')")
        self.assertEqual(self.c.import_file(path)["processed"], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM prepared_variants").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='automated_acmg_interpretations'").fetchone()[0], 0)
        with self.assertRaises(ValueError):
            self.c.import_file(self.root / "results.db")

    def test_empty_fields_preserve_unknown(self):
        evidence, states, weights = engine.file_io.evidence_values("PM2=.|PS1=0", "", "|")
        self.assertEqual(states, {"PM2": "NOT_EVALUATED", "PS1": "NOT_MET"})
        self.assertEqual(evidence, {"PM2": False, "PS1": False})

    @unittest.skipUnless(HAS_VCF, "Install requirements.txt for VCF tests")
    def test_vcf_and_gzip(self):
        self.assertEqual(self.c.import_file(ROOT / "examples/prepared.vcf")["processed"], 2)
        path = self.root / "input.vcf.gz"
        with gzip.open(str(path), "wb") as handle:
            handle.write((ROOT / "examples/prepared.vcf").read_bytes())
        self.assertEqual(self.c.import_file(path)["processed"], 2)

    @unittest.skipUnless(HAS_VCF, "Install requirements.txt for VCF tests")
    def test_format_multiallelic_sample_association(self):
        path = self.root / "input.vcf"
        path.write_text('''##fileformat=VCFv4.2
##reference=GRCh38
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">
##FORMAT=<ID=ACMG_EVIDENCE,Number=A,Type=String,Description="Evidence per ALT">
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tP1\tP2
1\t123\t.\tA\tG,T\t60\tPASS\t.\tGT:ACMG_EVIDENCE\t0/1:BA1=1,PS1=1\t0/2:PS2=1,PS1=1|PS2=1
''', encoding="utf-8")
        result = self.c.import_file(path, mapping={"vcf_scope": "FORMAT"})
        self.assertEqual(result["processed"], 2)
        rows = self.c.connection.execute("SELECT patient_id,variant_id,computed_final_tier FROM automated_acmg_interpretations ORDER BY interpretation_id").fetchall()
        self.assertEqual(rows[0][:], ("P1", "GRCh38:1:123:A:G", "Benign"))
        self.assertEqual(rows[1][:], ("P2", "GRCh38:1:123:A:T", "Pathogenic"))

    @unittest.skipUnless(HAS_VCF, "Install requirements.txt for VCF tests")
    def test_ambiguous_vcf_and_build_rejected(self):
        with self.assertRaises(ValueError):
            self.c.import_file(ROOT / "examples/prepared.vcf", mapping={"genome_build_value": "GRCh37"})
        path = self.root / "input.vcf"
        text = (ROOT / "examples/prepared.vcf").read_text().replace("Number=A", "Number=1").replace("\tG\t", "\tG,T\t")
        path.write_text(text, encoding="utf-8")
        result = self.c.import_file(path, on_error="reject")
        self.assertGreater(result["rejected"], 0)

    def test_generated_source_queries_offline(self):
        result = self.c.import_file(ROOT / "examples/prepared.csv", mapping={"lookup_providers": "gnomad,clingen"})
        self.assertEqual(result["processed"], 2)
        states = self.c.connection.execute("SELECT DISTINCT status FROM source_retrievals").fetchall()
        self.assertEqual([r[0] for r in states], ["UNAVAILABLE"])


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.c = engine.PipelineCoordinator(":memory:")
        self.addCleanup(self.c.close)

    def service(self, responses, **kwargs):
        self.http = FakeHTTP(responses)
        self.sleeps = []
        return engine.source_api.EvidenceSources(self.c.connection, http=self.http, sleep=self.sleeps.append, **kwargs)

    def test_cache_offline_and_reproduce(self):
        s = self.service([(200, {}, VCV)])
        missing = s.lookup("clinvar", {"variation_id": "9"})
        self.assertEqual(missing["status"], "UNAVAILABLE")
        self.assertEqual(self.http.calls, [])
        found = s.lookup("clinvar", {"variation_id": "9"}, "cached")
        self.assertEqual(found["dataset_version"], "VCV000000009.3")
        self.assertEqual(s.lookup("clinvar", {"variation_id": "9"}, "offline")["retrieval_id"], found["retrieval_id"])
        self.assertEqual(len(self.http.calls), 1)
        self.assertEqual(s.lookup("clinvar", {"variation_id": "9"}, "reproduce", found["retrieval_id"])["status"], "FOUND")
        with self.assertRaises(ValueError):
            s.lookup("clinvar", {"variation_id": "10"}, "reproduce", found["retrieval_id"])

    def test_expiry_does_not_delete_provenance(self):
        s = self.service([(200, {}, VCV)], ttl_seconds=0)
        found = s.lookup("clinvar", {"variation_id": "9"}, "refresh")
        self.assertEqual(s.lookup("clinvar", {"variation_id": "9"}, "offline")["status"], "UNAVAILABLE")
        self.assertEqual(s.lookup("clinvar", {"variation_id": "9"}, "reproduce", found["retrieval_id"])["status"], "FOUND")

    def test_gnomad_null_is_not_zero_and_errors_not_absence(self):
        s = self.service([(200, {}, GNOMAD), (200, {}, b'{"errors":[{"message":"failure"}]}'),
                          (200, {}, b'{"data":{"variant":null}}')])
        found = s.lookup("gnomad", GNOMAD_QUERY, "refresh")
        self.assertEqual(found["observations"][0]["af"], 0.01)
        self.assertIsNone(found["observations"][0]["populations"][0]["af"])
        self.assertEqual(s.lookup("gnomad", GNOMAD_QUERY, "refresh")["status"], "INVALID_RESPONSE")
        self.assertEqual(s.lookup("gnomad", GNOMAD_QUERY, "refresh")["status"], "NOT_FOUND")

    def test_retries_and_retry_after(self):
        s = self.service([(429, {"Retry-After": "2"}, b"busy"), (200, {}, VCV)])
        self.assertEqual(s.lookup("clinvar", {"variation_id": "9"}, "refresh")["attempts"], 2)
        self.assertGreaterEqual(self.sleeps[0], 2)
        s = self.service([(429, {"Retry-After": "120"}, b"busy")])
        self.assertEqual(s.lookup("clinvar", {"variation_id": "9"}, "refresh")["status"], "UNAVAILABLE")
        self.assertEqual(len(self.http.calls), 1)

    def test_gnomad_pacing_across_retries_and_lookups(self):
        now = [0.0]
        starts = []
        responses = iter([(429, {"Retry-After": "8"}, b"busy"),
                          (200, {}, GNOMAD), (200, {}, GNOMAD)])

        def sleep(seconds):
            self.assertGreaterEqual(seconds, 0)
            now[0] += seconds

        def http(spec, timeout):
            starts.append(now[0])
            return next(responses)

        s = engine.source_api.EvidenceSources(
            self.c.connection, http=http, sleep=sleep, clock=lambda: now[0])
        first = s.lookup("gnomad", GNOMAD_QUERY, "refresh")
        second = s.lookup("gnomad", GNOMAD_QUERY, "refresh")
        self.assertEqual(first["attempts"], 2)
        self.assertEqual(second["status"], "FOUND")
        self.assertEqual(len(starts), 3)
        self.assertGreaterEqual(starts[1] - starts[0], 8)
        self.assertGreaterEqual(starts[2] - starts[1], 6.1 - 1e-9)

    def test_offline_all_providers_never_call_transport(self):
        def forbidden_http(*args, **kwargs):
            self.fail("Offline lookup attempted HTTP")

        s = engine.source_api.EvidenceSources(self.c.connection, http=forbidden_http)
        cases = [("clinvar", {"variation_id": "9"}, VCV),
                 ("clingen", {"gene": "GENE1"}, GENES),
                 ("gnomad", GNOMAD_QUERY, GNOMAD)]
        with tempfile.TemporaryDirectory() as directory:
            for provider, query, body in cases:
                with self.subTest(provider=provider):
                    missing = s.lookup(provider, query)
                    self.assertEqual(missing["status"], "UNAVAILABLE")
                    self.assertEqual(missing["attempts"], 0)
                    path = Path(directory) / (provider + ".response")
                    path.write_bytes(body)
                    imported = s.import_response(provider, query, path)
                    self.assertEqual(imported["status"], "FOUND")
                    cached = s.lookup(provider, query, "offline")
                    self.assertEqual(cached["retrieval_id"], imported["retrieval_id"])
                    replay = s.lookup(provider, query, "reproduce", imported["retrieval_id"])
                    self.assertEqual(replay["payload_sha256"], imported["payload_sha256"])

    def test_invalid_ids_and_privacy_fields_never_sent(self):
        s = self.service([])
        for provider, query in [("clinvar", {"variation_id": "9", "patient_id": "P1"}),
                                ("gnomad", dict(GNOMAD_QUERY, genome_build="GRCh37")),
                                ("clingen", {"gene": "https://private"})]:
            with self.assertRaises(ValueError):
                s.lookup(provider, query, "refresh")
        self.assertEqual(self.http.calls, [])

    def test_api_key_is_not_saved(self):
        s = self.service([(200, {"Set-Cookie": "secret"}, VCV)])
        with patch.dict(os.environ, {"NCBI_API_KEY": "synthetic-secret"}):
            result = s.lookup("clinvar", {"variation_id": "9"}, "refresh")
        self.assertEqual(self.http.calls[0][0]["params"]["api_key"], "synthetic-secret")
        self.assertNotIn("synthetic-secret", result["request_json"])
        self.assertNotIn("set-cookie", result["headers_json"])

    def test_clingen_local_file_reuse_across_genes(self):
        s = self.service([])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "genes.csv"
            path.write_bytes(GENES)
            first = s.import_response("clingen", {"gene": "GENE1"}, path)
        second = s.lookup("clingen", {"gene": "GENE2"}, "offline")
        self.assertEqual(first["payload_sha256"], second["payload_sha256"])
        self.assertEqual(second["observations"][0]["CLASSIFICATION"], "Limited")
        self.assertEqual(self.http.calls, [])

    def test_enrichment_and_explicit_revision(self):
        s = self.service([(200, {}, VCV)])
        request = {"patient_id": "P1", "variant_id": "V1", "evidence": {"PS1": True, "PS2": True},
                   "source_queries": [{"provider": "clinvar", "query": {"variation_id": "9"}}]}
        first = self.c.process_enriched_batch([request], mode="cached", sources=s)[0]
        self.assertEqual(first["final_tier"], "Pathogenic")
        self.assertTrue(self.c.replay_interpretation(first["interpretation_id"])["matches"])
        rid = self.c.connection.execute("SELECT retrieval_id FROM interpretation_sources").fetchone()[0]
        second = self.c.revise_interpretation(first["interpretation_id"], {"BA1": True}, "Synthetic reviewer change",
            assessments={"BA1": {"rationale": "Synthetic example only", "policy_version": "test-v1", "source_retrieval_ids": [rid]}})
        self.assertEqual(second["final_tier"], "Benign")
        self.assertEqual(self.c.replay_interpretation(first["interpretation_id"])["final_tier"], "Pathogenic")
        self.assertEqual(self.c.connection.execute("SELECT COUNT(*) FROM assessment_sources").fetchone()[0], 1)

    def test_queue_enrichment_runs_outside_write_transaction(self):
        s = self.service([(200, {}, VCV)])
        original_http = s.http

        def checked_http(*args, **kwargs):
            self.assertFalse(self.c.connection.in_transaction)
            return original_http(*args, **kwargs)

        s.http = checked_http
        self.c._sources = s
        self.c.enqueue_batch([{"patient_id": "P1", "variant_id": "V1",
            "evidence": {"BA1": True}, "source_queries": [
                {"provider": "clinvar", "query": {"variation_id": "9"}}]}])
        result = self.c.process_pending_batch(mode="cached")[0]
        self.assertEqual(result["final_tier"], "Benign")
        self.assertEqual(len(self.http.calls), 1)
        self.assertTrue(self.c.replay_interpretation(result["interpretation_id"])["matches"])
        self.assertEqual(self.c.process_pending_batch(), [])

    def test_missing_source_or_bad_assessment_rolls_back(self):
        with self.assertRaises(ValueError):
            self.c.process_batch([{"patient_id": "P", "variant_id": "V", "evidence": {}, "source_retrieval_ids": [999]}])
        self.assertEqual(self.c.connection.execute("SELECT COUNT(*) FROM automated_acmg_interpretations").fetchone()[0], 0)

    def test_response_corruption_detected(self):
        s = self.service([(200, {}, VCV)])
        row = s.lookup("clinvar", {"variation_id": "9"}, "refresh")
        with self.c.connection:
            self.c.connection.execute("UPDATE source_payloads SET body=?", (b"changed",))
        with self.assertRaises(ValueError):
            s.get(row["retrieval_id"])


if __name__ == "__main__":
    unittest.main()
