"""Read prepared local files. These adapters do not annotate or normalize variants."""

import csv
import gzip
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile


ADAPTER_VERSION = "prepared-input-v1"
DEFAULT_MAPPING = {
    "version": "prepared-input-v1", "upstream_version": "unspecified",
    "patient_id": "patient_id", "genome_build": "genome_build",
    "chromosome": "chromosome", "position": "position",
    "ref_allele": "ref_allele", "alt_allele": "alt_allele",
    "gene_symbol": "gene_symbol", "evidence": "evidence", "weights": "weights",
    "source_queries": "source_queries", "context": "context",
    "vcf_evidence": "ACMG_EVIDENCE", "vcf_weights": "ACMG_WEIGHTS",
    "vcf_gene": "GENE", "vcf_scope": "INFO", "genome_build_value": None,
    "patient_id_value": None, "sample": None, "table": "prepared_variants",
    "record_id": "record_id", "evidence_separator": "|",
    "lookup_providers": "", "gnomad_dataset": None,
    "clinvar_id": "clinvar_id", "vcf_clinvar_id": "CLNVID",
}


def json_object(value, field):
    if value in (None, "", "."):
        return {}
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError(field + " must be a JSON object")
    return value


def tokens(value, separator):
    if value in (None, "", "."):
        return {}
    if isinstance(value, dict) or (isinstance(value, str) and value.startswith("{")):
        return json_object(value, "evidence/weights")
    if not isinstance(value, str):
        raise ValueError("Evidence/weights must be text")
    result = {}
    for item in value.split(separator):
        key, sep, val = item.partition("=")
        if not sep or not key or key in result or not val:
            raise ValueError("Expected unique CODE=value evidence/weight tokens")
        result[key] = val
    return result


def evidence_values(value, weights, separator):
    states, evidence = {}, {}
    for code, state in tokens(value, separator).items():
        if type(state) is bool:
            state = "MET" if state else "NOT_MET"
        elif state in ("1", 1, "MET"):
            state = "MET"
        elif state in ("0", 0, "NOT_MET"):
            state = "NOT_MET"
        elif state in (None, ".", "", "NOT_EVALUATED"):
            state = "NOT_EVALUATED"
        else:
            raise ValueError("Invalid evidence status for " + str(code))
        states[code] = state
        evidence[code] = state == "MET"
    strengths = {code: val.replace("_", " ") if isinstance(val, str) else val
                 for code, val in tokens(weights, separator).items()}
    return evidence, states, strengths


def variant_identity(build, chromosome, position, ref_allele, alt_allele):
    ref, alt = ref_allele, alt_allele
    if build not in ("GRCh37", "GRCh38"):
        raise ValueError("Explicit genome build must be GRCh37 or GRCh38")
    if not isinstance(chromosome, str) or not re.fullmatch(r"[A-Za-z0-9_.]+", chromosome):
        raise ValueError("Invalid chromosome")
    if isinstance(position, bool) or not re.fullmatch(r"[1-9][0-9]*", str(position)):
        raise ValueError("position must be a positive integer")
    if any(not isinstance(a, str) or not re.fullmatch(r"[ACGTN]+", a) for a in (ref, alt)) or ref == alt:
        raise ValueError("Prepared SNV/indel alleles must be distinct uppercase sequences; symbolic alleles are unsupported")
    return "{}:{}:{}:{}:{}".format(build, chromosome, int(position), ref, alt)


class LocalInput:
    """Take a stable temporary snapshot; SQLite backup includes committed WAL data.

    Row-level mapping errors are yielded for the coordinator to reject or abort.
    Structural file/parser errors abort the import. Original files are never written.
    """

    def __init__(self, path, kind=None, mapping=None, audit_dispositions=False):
        self.path = Path(path).resolve()
        self.kind = kind or ("vcf" if self.path.name.endswith((".vcf", ".vcf.gz")) else
                             "sqlite" if self.path.suffix in (".db", ".sqlite", ".sqlite3") else
                             "tsv" if self.path.suffix == ".tsv" else "csv")
        if self.kind not in ("vcf", "csv", "tsv", "sqlite"):
            raise ValueError("Supported formats: vcf, csv, tsv, sqlite")
        if mapping is not None and not isinstance(mapping, dict):
            raise ValueError("mapping must be an object")
        if set(mapping or {}) - set(DEFAULT_MAPPING):
            raise ValueError("Unknown mapping settings")
        self.mapping = dict(DEFAULT_MAPPING, **(mapping or {}))
        for key, value in self.mapping.items():
            if value is not None and not isinstance(value, str):
                raise ValueError("Mapping settings must be strings or null: " + key)
        if not self.mapping["version"] or self.mapping["evidence_separator"] not in ("|", ";"):
            raise ValueError("A mapping version and a supported evidence separator are required")
        if set(filter(None, self.mapping["lookup_providers"].split(","))) - {"clinvar", "clingen", "gnomad"}:
            raise ValueError("Unsupported lookup provider in mapping")
        self.temp = None
        self.audit_dispositions = audit_dispositions

    def __enter__(self):
        if not self.path.is_file():
            raise ValueError("Input file does not exist")
        self.temp = tempfile.TemporaryDirectory(prefix="acmg-input-")
        try:
            self.snapshot = Path(self.temp.name) / self.path.name
            if self.kind == "sqlite":
                source = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
                target = sqlite3.connect(str(self.snapshot))
                try:
                    source.backup(target)
                finally:
                    target.close()
                    source.close()
            else:
                before = self.path.stat()
                shutil.copyfile(str(self.path), str(self.snapshot))
                after = self.path.stat()
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise ValueError("Input changed while being snapshotted; retry with a stable file")
            digest = hashlib.sha256()
            with self.snapshot.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            self.artifact = {"name": self.path.name, "format": self.kind,
                             "sha256": digest.hexdigest(), "mapping": self.mapping,
                             "adapter_version": ADAPTER_VERSION}
            return self
        except Exception:
            self.temp.cleanup()
            raise

    def __exit__(self, *exc):
        self.temp.cleanup()

    def _request(self, row, locator):
        m = self.mapping
        build = m["genome_build_value"] or row.get(m["genome_build"])
        patient = m["patient_id_value"] or row.get(m["patient_id"])
        variant = {key: row.get(m[key]) for key in
                   ("chromosome", "position", "ref_allele", "alt_allele")}
        key = variant_identity(build, **variant)
        variant["position"] = int(variant["position"])
        if row.get(m["gene_symbol"]):
            variant["gene_symbol"] = row[m["gene_symbol"]]
        if m["evidence"] not in row:
            raise ValueError("Configured evidence column/field is absent")
        evidence, states, weights = evidence_values(row[m["evidence"]], row.get(m["weights"]), m["evidence_separator"])
        queries = row.get(m["source_queries"], []) or []
        if isinstance(queries, str):
            queries = json.loads(queries)
        if not isinstance(queries, list):
            raise ValueError("source_queries must be a JSON list")
        for provider in filter(None, m["lookup_providers"].split(",")):
            if provider == "clinvar":
                if row.get(m["clinvar_id"]) in (None, "", "."):
                    raise ValueError("ClinVar lookup requires the mapped variation ID")
                query = {"variation_id": str(row[m["clinvar_id"]])}
            elif provider == "clingen":
                if not variant.get("gene_symbol"):
                    raise ValueError("ClinGen lookup requires a gene symbol")
                query = {"gene": variant["gene_symbol"]}
            else:
                chromosome = variant["chromosome"]
                if chromosome.startswith("chr"):
                    chromosome = chromosome[3:]
                query = {"variant_id": "{}-{}-{}-{}".format(chromosome, variant["position"], variant["ref_allele"], variant["alt_allele"]),
                         "dataset": m["gnomad_dataset"] or ("gnomad_r4" if build == "GRCh38" else "gnomad_r2_1"),
                         "genome_build": build}
            queries.append({"provider": provider, "query": query})
        return {"patient_id": patient, "variant_id": key, "variant": variant,
                "evidence": evidence, "evidence_states": states, "weights": weights,
                "context": json_object(row.get(m["context"]), "context"),
                "source_queries": queries,
                "source_versions": {"genome_build": build, "upstream_pipeline": m["upstream_version"]},
                "input_record": {"artifact": self.artifact, "locator": locator}}

    def records(self):
        if self.kind == "vcf":
            yield from self._vcf()
            return
        if self.kind == "sqlite":
            m = self.mapping
            if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", m[key]) for key in ("table", "record_id")):
                raise ValueError("Invalid SQLite table or record ID column")
            conn = sqlite3.connect(self.snapshot.as_uri() + "?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                cursor = conn.execute('SELECT * FROM "' + m["table"] + '" ORDER BY "' + m["record_id"] + '"')
                names = [column[0] for column in cursor.description]
                if m["record_id"] not in names:
                    raise ValueError("SQLite input requires the configured record ID column")
                for number, row in enumerate(cursor, 1):
                    locator = "{}:{}:row:{}".format(m["table"], row[m["record_id"]], number)
                    yield self._convert(dict(row), locator)
            finally:
                conn.close()
        else:
            with self.snapshot.open(encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle, delimiter="\t" if self.kind == "tsv" else ",")
                if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
                    raise ValueError("CSV/TSV requires unique column headers")
                for row in reader:
                    yield self._convert(row, "line:" + str(reader.line_num))

    def _convert(self, row, locator):
        try:
            if None in row:
                raise ValueError("More values than column headers")
            return locator, self._request(row, locator), None
        except (ValueError, TypeError, KeyError) as exc:
            return locator, None, str(exc)

    def _vcf(self):
        try:
            import vcf
        except ImportError:
            raise RuntimeError("VCF input requires: python -m pip install -r requirements.txt") from None
        m = self.mapping
        if m["vcf_scope"] not in ("INFO", "FORMAT"):
            raise ValueError("vcf_scope must be INFO or FORMAT")
        opener = gzip.open if self.path.name.endswith(".gz") else open
        with opener(str(self.snapshot), "rt", encoding="utf-8") as handle:
            reader = vcf.Reader(handle, compressed=False, strict_whitespace=True)
            if self.audit_dispositions and len(set(reader.samples)) != len(reader.samples):
                raise ValueError("VCF sample identifiers must be unique")
            scope = reader.infos if m["vcf_scope"] == "INFO" else reader.formats
            field = scope.get(m["vcf_evidence"])
            if field is None or field.type != "String" or field.num not in (1, -1):
                raise ValueError("Evidence header must declare String, Number=1 or Number=A")
            if m["sample"] and m["sample"] not in reader.samples:
                raise ValueError("Configured sample is absent from VCF")
            if len(reader.samples) > 1 and m["vcf_scope"] == "INFO" and not m["sample"]:
                raise ValueError("Select one sample for site-level INFO evidence, or use FORMAT evidence")
            if not reader.samples and not m["patient_id_value"]:
                raise ValueError("Sites-only VCF requires patient_id_value")
            header_build = reader.metadata.get("reference", [])
            if isinstance(header_build, str):
                header_build = [header_build]
            if len(header_build) == 1 and header_build[0] in ("GRCh37", "GRCh38"):
                if m["genome_build_value"] and m["genome_build_value"] != header_build[0]:
                    raise ValueError("Mapping genome build disagrees with VCF reference header")
                build = m["genome_build_value"] or header_build[0]
            else:
                build = m["genome_build_value"]
            if build not in ("GRCh37", "GRCh38"):
                raise ValueError("VCF requires an explicit GRCh37/GRCh38 mapping or reference header")
            for number, record in enumerate(reader, 1):
                calls = [call for call in record.samples if self.audit_dispositions or not m["sample"] or call.sample == m["sample"]] or [None]
                if m["patient_id_value"] and len(calls) > 1:
                    raise ValueError("patient_id_value cannot merge multiple VCF samples")
                for call in calls:
                    for index, alt in enumerate(record.ALT):
                        locator = "record:{}:alt:{}:sample:{}".format(number, index + 1, call.sample if call else "sites")
                        try:
                            if self.audit_dispositions and call is not None and m["sample"] and call.sample != m["sample"]:
                                yield locator, None, "SAMPLE_NOT_SELECTED"
                                continue
                            if call is not None:
                                gt = call["GT"]
                                alleles = re.split(r"[/|]", gt or ".")
                                if any(a != "." and (not a.isdigit() or int(a) > len(record.ALT)) for a in alleles):
                                    raise ValueError("Invalid genotype allele index")
                                if "." in alleles:
                                    raise ValueError("Missing or partial genotype cannot identify carried alleles")
                                if str(index + 1) not in alleles:
                                    if self.audit_dispositions:
                                        yield locator, None, "ALT_NOT_CARRIED"
                                    continue
                            values = record.INFO if m["vcf_scope"] == "INFO" else call.data._asdict() if call else {}
                            def allele_value(name, required=False):
                                definition = scope.get(name)
                                if definition is None:
                                    if required:
                                        raise ValueError("Missing evidence header")
                                    return None
                                if definition.type != "String" or definition.num not in (1, -1):
                                    raise ValueError("Evidence/weight fields require String, Number=1 or A")
                                value = values.get(name)
                                if definition.num == -1:
                                    if value is None:
                                        return None
                                    if not isinstance(value, list) or len(value) != len(record.ALT):
                                        raise ValueError("Number=A field does not match alternate allele count")
                                    return value[index]
                                if len(record.ALT) != 1:
                                    raise ValueError("Multiallelic records require Number=A evidence/weights")
                                return value
                            row = {m["patient_id"]: call.sample if call else m["patient_id_value"],
                                   m["genome_build"]: build, m["chromosome"]: record.CHROM,
                                   m["position"]: record.POS, m["ref_allele"]: record.REF,
                                   m["alt_allele"]: str(alt), m["evidence"]: allele_value(m["vcf_evidence"], True),
                                   m["weights"]: allele_value(m["vcf_weights"]),
                                   m["context"]: {"genotype": call["GT"] if call else None,
                                                  "sample_fields": call.data._asdict() if call else {},
                                                  "vcf_source": reader.metadata.get("source", []),
                                                  "vcf_reference": header_build,
                                                  "filter": record.FILTER, "quality": record.QUAL,
                                                  "original_id": record.ID}}
                            if self.audit_dispositions:
                                row[m["context"]]["alternate_index"] = index + 1
                                row[m["context"]]["alternate_count"] = len(record.ALT)
                            gene = record.INFO.get(m["vcf_gene"])
                            if isinstance(gene, str):
                                row[m["gene_symbol"]] = gene
                            elif isinstance(gene, list) and reader.infos[m["vcf_gene"]].num == -1 and len(gene) == len(record.ALT):
                                row[m["gene_symbol"]] = gene[index]
                            clinvar = record.INFO.get(m["vcf_clinvar_id"])
                            definition = reader.infos.get(m["vcf_clinvar_id"])
                            if definition and definition.num == -1 and isinstance(clinvar, list) and len(clinvar) == len(record.ALT):
                                row[m["clinvar_id"]] = clinvar[index]
                            elif definition and definition.num == 1 and len(record.ALT) == 1:
                                row[m["clinvar_id"]] = clinvar
                            yield locator, self._request(row, locator), None
                        except (ValueError, TypeError, KeyError, AttributeError) as exc:
                            yield locator, None, str(exc)
