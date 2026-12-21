#!/usr/bin/env python
# coding: utf-8

import logging
import hashlib
import importlib.util
import json
import math
from pathlib import Path
from typing import Any, Dict


logger = logging.getLogger(__name__)
RULE_VERSION = "ACMG-AMP-2015/table-5/project-implementation-v1"
EVALUATOR_VERSION = "local-annotations-v1-validated"
PIPELINE_VERSION = "3.0.0"
_SCHEMA_PATH = Path(__file__).with_name("schema.sql.py")
_ENGINE_SHA256 = hashlib.sha256(b"\0".join(
    Path(__file__).with_name(name).read_bytes()
    for name in (Path(__file__).name, "acmg_io.py", "acmg_sources.py")
)).hexdigest()
_SCHEMA_SHA256 = hashlib.sha256(_SCHEMA_PATH.read_bytes()).hexdigest()
_schema_spec = importlib.util.spec_from_file_location("acmg_schema", _SCHEMA_PATH)
schema = importlib.util.module_from_spec(_schema_spec)
_schema_spec.loader.exec_module(schema)


def _load_support(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


file_io = _load_support("acmg_io")
source_api = _load_support("acmg_sources")


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class FullACMGClassifier:
    """
    Full-scale ACMG variant interpretation and classification engine.

    This class maps supplied variant evidence into ACMG-style evidence codes and
    applies the ACMG 2015 combining rules. It is intended as a software engine,
    not as a substitute for expert clinical interpretation.
    """

    DEFAULT_EVIDENCE_STATUS = {
        # Pathogenic rules
        "PVS1": False,
        "PS1": False,
        "PS2": False,
        "PS3": False,
        "PS4": False,
        "PM1": False,
        "PM2": False,
        "PM2_Supporting": False,
        "PM3": False,
        "PM4": False,
        "PM5": False,
        "PM6": False,
        "PP1": False,
        "PP2": False,
        "PP3": False,
        "PP4": False,
        "PP5": False,
        # Benign rules
        "BA1": False,
        "BS1": False,
        "BS2": False,
        "BS3": False,
        "BS4": False,
        "BP1": False,
        "BP2": False,
        "BP3": False,
        "BP4": False,
        "BP5": False,
        "BP6": False,
        "BP7": False,
    }

    def __init__(self):
        self.evidence_status = self._fresh_evidence_status()
        self.evidence_weights = self.default_weights()

    @classmethod
    def default_weights(cls):
        return {
            code: ("Very Strong" if code == "PVS1" else
                   "Stand-alone" if code == "BA1" else
                   "Supporting" if code == "PM2_Supporting" or code.startswith(("PP", "BP")) else
                   "Moderate" if code.startswith("PM") else "Strong")
            for code in cls.DEFAULT_EVIDENCE_STATUS
        }

    def evaluate_evidence(self, evidence, weights=None):
        """Combine supplied evidence without running local annotation heuristics.

        Missing codes are NOT_MET. Supply PM2 for moderate strength, or use
        PM2_Supporting for the existing project's explicit supporting alias.
        """
        self.evidence_status = self._fresh_evidence_status()
        self.evidence_weights = self.default_weights()
        if not isinstance(evidence, dict) or (weights is not None and not isinstance(weights, dict)):
            raise ValueError("Evidence and weights must be objects")
        for code, met in evidence.items():
            if code not in self.evidence_status or type(met) is not bool:
                raise ValueError("Unknown evidence code or non-boolean status: " + str(code))
            self.evidence_status[code] = met
        if self.evidence_status["PM2"] and self.evidence_status["PM2_Supporting"]:
            raise ValueError("PM2 cannot be counted at two strengths")
        for code, weight in (weights or {}).items():
            if code not in self.evidence_status or not isinstance(weight, str):
                raise ValueError("Invalid evidence weight: " + str(code))
            allowed = ({"Very Strong"} if code == "PVS1" else
                       {"Stand-alone"} if code == "BA1" else
                       {"Strong", "Supporting"} if code.startswith("B") else
                       {"Strong", "Moderate", "Supporting"})
            if code not in self.evidence_status or weight not in allowed:
                raise ValueError("Invalid evidence weight: " + str(code))
            self.evidence_weights[code] = weight
        return dict(self.evidence_status)

    @classmethod
    def _fresh_evidence_status(cls) -> Dict[str, bool]:
        return dict(cls.DEFAULT_EVIDENCE_STATUS)

    @staticmethod
    def _as_float(value: Any, default: float = 0.0) -> float:
        if value in (None, ""):
            return default
        try:
            return float(value)
        except (TypeError, ValueError, OverflowError):
            logger.warning("Could not convert %r to float; using %s", value, default)
            return default

    def evaluate_all_rules(self, data: Dict[str, Any]) -> Dict[str, bool]:
        """
        Evaluate multi-dimensional genomic inputs and toggle corresponding ACMG codes.
        """
        self.evidence_status = self._fresh_evidence_status()
        self.evidence_weights = self.default_weights()
        self.validate_payload(data)

        af_global = self._as_float(data.get("af_global", 0.0))
        af_eas = self._as_float(data.get("af_eas", 0.0))
        max_af = max(af_global, af_eas)

        consequence = str(data.get("consequence", "") or "").lower()
        revel_score = self._as_float(data.get("revel_score", 0.0))
        cadd_score = self._as_float(data.get("cadd_score", 0.0))
        splice_ai_score = self._as_float(data.get("splice_ai_score", 0.0))

        clinvar_pathogenic_same_aa = data.get("clinvar_pathogenic_same_aa", False)
        clinvar_pathogenic_diff_aa = data.get("clinvar_pathogenic_diff_aa", False)
        is_in_hotspot = data.get("is_in_functional_hotspot", False)
        is_lof_gene = data.get("is_haploinsufficiency_gene", False)

        is_de_novo_confirmed = data.get("is_de_novo_confirmed", False)
        is_de_novo_unconfirmed = data.get("is_de_novo_unconfirmed", False)
        well_established_functional_harmful = data.get("functional_assay_harmful", False)
        well_established_functional_benign = data.get("functional_assay_benign", False)
        patient_phenotype_highly_specific = data.get("phenotype_highly_specific", False)
        segregation_pathogenic = data.get("family_segregation_pathogenic", False)
        in_trans_with_pathogenic = data.get("in_trans_with_pathogenic", False)

        # Population frequency rules.
        if max_af > 0.05:
            self.evidence_status["BA1"] = True
        if 0.005 < max_af <= 0.05:
            self.evidence_status["BS1"] = True
        if max_af == 0.0:
            self.evidence_status["PM2_Supporting"] = True
        if max_af > 0.01 and not data.get("is_ethnic_specific_high", False):
            self.evidence_status["BS2"] = True

        # Loss of function and genomic hotspot rules.
        lof_effects = [
            "stop_gained",
            "frameshift_variant",
            "splice_donor_variant",
            "splice_acceptor_variant",
        ]
        if any(effect in consequence for effect in lof_effects) and is_lof_gene:
            self.evidence_status["PVS1"] = True
        if is_in_hotspot and "missense" in consequence:
            self.evidence_status["PM1"] = True
        if "missense" in consequence and clinvar_pathogenic_diff_aa:
            self.evidence_status["PM5"] = True
        if "missense" in consequence and not is_in_hotspot and revel_score < 0.4:
            self.evidence_status["BP1"] = True
        if "synonymous" in consequence and splice_ai_score < 0.1:
            self.evidence_status["BP7"] = True
        if consequence in ["inframe_indel", "inframe_deletion", "inframe_insertion"]:
            self.evidence_status["PM4"] = True
        if consequence in ["inframe_indel", "inframe_deletion"] and revel_score < 0.3:
            self.evidence_status["BP3"] = True

        # Same codon and amino acid changes.
        if clinvar_pathogenic_same_aa:
            self.evidence_status["PS1"] = True

        # In silico and computational predictions.
        if revel_score >= 0.75 or cadd_score >= 22 or splice_ai_score >= 0.8:
            self.evidence_status["PP3"] = True
        if (0.0 < revel_score < 0.4) or (0.0 < cadd_score < 10):
            self.evidence_status["BP4"] = True

        # Phenotype and case-control literature constraints.
        if data.get("case_control_odds_ratio_high", False):
            self.evidence_status["PS4"] = True
        if patient_phenotype_highly_specific:
            self.evidence_status["PP4"] = True
        if data.get("missense_is_common_cause_of_disease", False) and "missense" in consequence:
            self.evidence_status["PP2"] = True

        # Pedigree, co-segregation, and trio analysis mode.
        if is_de_novo_confirmed:
            self.evidence_status["PS2"] = True
        if is_de_novo_unconfirmed:
            self.evidence_status["PM6"] = True
        if segregation_pathogenic:
            self.evidence_status["PP1"] = True
        if in_trans_with_pathogenic:
            self.evidence_status["PM3"] = True
        if data.get("in_trans_with_benign_or_cis", False):
            self.evidence_status["BP2"] = True
        if data.get("family_segregation_failed", False):
            self.evidence_status["BS4"] = True
        if data.get("alternate_locus_explains_phenotype", False):
            self.evidence_status["BP5"] = True

        # Functional assay confirmations.
        if well_established_functional_harmful:
            self.evidence_status["PS3"] = True
        if well_established_functional_benign:
            self.evidence_status["BS3"] = True

        # Reputable source overrides. PP5/BP6 are clinically deprecated.
        if data.get("reputable_source_pathogenic", False):
            self.evidence_status["PP5"] = True
        if data.get("reputable_source_benign", False):
            self.evidence_status["BP6"] = True

        return dict(self.evidence_status)

    @staticmethod
    def validate_payload(data):
        """Validate supplied values; retain legacy missing-value defaults explicitly."""
        if not isinstance(data, dict):
            raise ValueError("payload must be an object")
        numeric = {"af_global": 1, "af_eas": 1, "revel_score": 1,
                   "splice_ai_score": 1, "cadd_score": None}
        for key, maximum in numeric.items():
            value = data.get(key)
            if value is None or value == "":
                continue
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(key + " must be numeric") from None
            if isinstance(value, bool) or not math.isfinite(number) or number < 0 or (
                maximum is not None and number > maximum
            ):
                raise ValueError(key + " is outside its valid range")
        boolean_fields = (
            "clinvar_pathogenic_same_aa", "clinvar_pathogenic_diff_aa",
            "is_in_functional_hotspot", "is_haploinsufficiency_gene",
            "is_de_novo_confirmed", "is_de_novo_unconfirmed", "functional_assay_harmful",
            "functional_assay_benign", "phenotype_highly_specific",
            "family_segregation_pathogenic", "in_trans_with_pathogenic",
            "is_ethnic_specific_high", "case_control_odds_ratio_high",
            "missense_is_common_cause_of_disease", "in_trans_with_benign_or_cis",
            "family_segregation_failed", "alternate_locus_explains_phenotype",
            "reputable_source_pathogenic", "reputable_source_benign",
        )
        for key in boolean_fields:
            if key in data and type(data[key]) is not bool:
                raise ValueError(key + " must be a boolean")
        if "consequence" in data and not isinstance(data["consequence"], str):
            raise ValueError("consequence must be text")

    def calculate_final_tier(self) -> str:
        """Apply the project implementation of ACMG/AMP 2015 Table 5."""
        if self.evidence_status["PM2"] and self.evidence_status["PM2_Supporting"]:
            raise ValueError("PM2 cannot be counted at two strengths")
        pathogenic_codes = [
            code for code in self.evidence_status
            if code.startswith("P") and code != "PVS1"
        ]
        benign_codes = [
            code for code in self.evidence_status
            if code.startswith("B") and code != "BA1"
        ]

        def count(codes, strength):
            return sum(
                self.evidence_status[code] and self.evidence_weights[code] == strength
                for code in codes
            )

        pvs = int(self.evidence_status["PVS1"])
        ps = count(pathogenic_codes, "Strong")
        pm = count(pathogenic_codes, "Moderate")
        pp = count(pathogenic_codes, "Supporting")
        ba = int(self.evidence_status["BA1"])
        bs = count(benign_codes, "Strong")
        bp = count(benign_codes, "Supporting")

        pathogenic = any((
            pvs == 1 and (ps >= 1 or pm >= 2 or (pm >= 1 and pp >= 1) or pp >= 2),
            ps >= 2,
            ps >= 1 and (pm >= 3 or (pm >= 2 and pp >= 2) or (pm >= 1 and pp >= 4)),
        ))
        likely_pathogenic = any((
            pvs == 1 and pm >= 1,
            ps >= 1 and 1 <= pm <= 2,
            ps >= 1 and pp >= 2,
            pm >= 3,
            pm >= 2 and pp >= 2,
            pm >= 1 and pp >= 4,
        ))
        benign = ba >= 1 or bs >= 2
        likely_benign = (bs >= 1 and bp >= 1) or bp >= 2

        pathogenic_tier = "Pathogenic" if pathogenic else (
            "Likely Pathogenic" if likely_pathogenic else None
        )
        benign_tier = "Benign" if benign else (
            "Likely Benign" if likely_benign else None
        )
        if pathogenic_tier and benign_tier:
            return "Uncertain Significance (VUS)"
        return pathogenic_tier or benign_tier or "Uncertain Significance (VUS)"


class PipelineCoordinator:
    def __init__(self, db_file: str):
        self.db_file = db_file
        self._conn = None
        self._sources = None

    @property
    def connection(self):
        if self._conn is None:
            conn = schema.connect_database(self.db_file)
            try:
                schema.initialize_connection(conn)
            except Exception:
                conn.close()
                raise
            self._conn = conn
        return self._conn

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None
            self._sources = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def process_and_store(self, patient_id: str, variant_id: str, mock_api_payload: Dict[str, Any]) -> str:
        """
        Capture variant attributes, execute the classification engine, and store the result in SQLite.
        """
        return self.process_batch([{
            "patient_id": patient_id, "variant_id": variant_id,
            "payload": mock_api_payload,
        }])[0]["final_tier"]

    @staticmethod
    def _prepare(request):
        if not isinstance(request, dict):
            raise ValueError("Each request must be an object")
        allowed = {"patient_id", "variant_id", "payload", "evidence", "weights",
                   "patient", "variant", "source_versions", "evidence_states", "context",
                   "input_record", "source_queries", "source_retrieval_ids", "source_manifest",
                   "assessments", "parent_interpretation_id", "revision_rationale"}
        if set(request) - allowed:
            raise ValueError("Unknown request fields: " + str(sorted(set(request) - allowed)))
        for key in ("patient_id", "variant_id"):
            if not isinstance(request.get(key), str) or not request[key].strip():
                raise ValueError(key + " must be nonempty text")
        if ("payload" in request) == ("evidence" in request):
            raise ValueError("Supply exactly one of payload or evidence")
        if "weights" in request and "evidence" not in request:
            raise ValueError("weights require evidence input")
        if "evidence_states" in request and "evidence" not in request:
            raise ValueError("evidence_states require evidence input")
        # Freeze JSON now so callers cannot mutate a request during persistence.
        try:
            snapshot = _json(request)
            request = json.loads(snapshot)
        except (TypeError, ValueError):
            raise ValueError("Requests must contain finite JSON-compatible values") from None
        for key in ("patient", "variant", "source_versions"):
            if key in request and not isinstance(request[key], dict):
                raise ValueError(key + " must be an object")
        for key in ("context", "evidence_states", "assessments", "source_manifest"):
            if key in request and not isinstance(request[key], dict):
                raise ValueError(key + " must be an object")
        queries = request.get("source_queries", [])
        if not isinstance(queries, list):
            raise ValueError("source_queries must be a list")
        for item in queries:
            if not isinstance(item, dict) or set(item) - {"provider", "query", "retrieval_id"} or not {"provider", "query"}.issubset(item):
                raise ValueError("Source queries require provider and query")
            source_api.EvidenceSources(None)._identity(item["provider"], item["query"])
        ids = request.get("source_retrieval_ids", [])
        if not isinstance(ids, list) or any(type(i) is not int or i < 1 for i in ids) or len(ids) != len(set(ids)):
            raise ValueError("Source retrieval IDs must be unique positive integers")
        if "input_record" in request:
            record = request["input_record"]
            if not isinstance(record, dict) or set(record) != {"artifact", "locator"} or not isinstance(record["locator"], str):
                raise ValueError("Invalid input record provenance")
            artifact = record["artifact"]
            if not isinstance(artifact, dict) or set(artifact) != {"name", "format", "sha256", "mapping", "adapter_version"}:
                raise ValueError("Invalid artifact provenance")
            if any(not isinstance(artifact[k], str) or not artifact[k] for k in ("name", "format", "sha256", "adapter_version")) or not isinstance(artifact["mapping"], dict):
                raise ValueError("Invalid artifact fields")
            if len(artifact["sha256"]) != 64 or any(c not in "0123456789abcdef" for c in artifact["sha256"]):
                raise ValueError("Invalid artifact checksum")
        if "parent_interpretation_id" in request:
            if type(request["parent_interpretation_id"]) is not int or request["parent_interpretation_id"] < 1 or not isinstance(request.get("revision_rationale"), str) or not request["revision_rationale"].strip():
                raise ValueError("Revisions require a parent interpretation and rationale")
        patient = request.get("patient", {})
        variant = request.get("variant", {})
        if set(patient) - {"phenotype_hpo", "gender", "referred_date"}:
            raise ValueError("Unknown patient metadata")
        variant_keys = {"chromosome", "position", "ref_allele", "alt_allele", "gene_symbol",
                        "consequence", "gnomad_af_global", "gnomad_af_eas", "revel_score",
                        "cadd_score", "splice_ai_score", "clinvar_significance"}
        if set(variant) - variant_keys:
            raise ValueError("Unknown variant metadata")
        for key, value in patient.items():
            if not isinstance(value, str):
                raise ValueError("Patient metadata must be text")
        if "gender" in patient and patient["gender"] not in {"Male", "Female", "Unknown"}:
            raise ValueError("Invalid gender")
        numeric = {"gnomad_af_global", "gnomad_af_eas", "revel_score", "cadd_score", "splice_ai_score"}
        for key, value in variant.items():
            if value is None:
                continue
            if key == "position":
                if type(value) is not int or value < 1:
                    raise ValueError("position must be a positive integer")
            elif key in numeric:
                if type(value) not in (int, float) or value < 0 or (key != "cadd_score" and value > 1):
                    raise ValueError("Invalid " + key)
            elif not isinstance(value, str):
                raise ValueError(key + " must be text")
        classifier = FullACMGClassifier()
        if "evidence" in request:
            evidence = classifier.evaluate_evidence(request["evidence"], request.get("weights"))
        else:
            evidence = classifier.evaluate_all_rules(request["payload"])
        for code, state in request.get("evidence_states", {}).items():
            if code not in evidence or state not in ("MET", "NOT_MET", "NOT_EVALUATED") or evidence[code] != (state == "MET"):
                raise ValueError("Evidence status disagrees with code: " + str(code))
        for code, assessment in request.get("assessments", {}).items():
            if code not in evidence or not isinstance(assessment, dict) or set(assessment) != {"rationale", "policy_version", "source_retrieval_ids"}:
                raise ValueError("Invalid criterion assessment")
            if any(not isinstance(assessment[key], str) or not assessment[key].strip() for key in ("rationale", "policy_version")):
                raise ValueError("Assessment needs rationale and policy_version")
            links = assessment["source_retrieval_ids"]
            if not isinstance(links, list) or any(type(i) is not int or i not in ids for i in links) or len(links) != len(set(links)):
                raise ValueError("Assessment source must be linked to the interpretation")
        return request, snapshot, evidence, dict(classifier.evidence_weights), classifier.calculate_final_tier()

    def process_batch(self, requests):
        """Validate and store a bounded iterable of requests atomically, in input order."""
        prepared = []
        for request in requests:
            self._prepare(request)
            frozen = json.loads(_json(request))
            if frozen.get("source_retrieval_ids"):
                manifest = self._source_manifest(frozen["source_retrieval_ids"])
                if "source_manifest" in frozen and frozen["source_manifest"] != manifest:
                    raise ValueError("Source provenance changed")
                frozen["source_manifest"] = manifest
            prepared.append(self._prepare(frozen))
        if not prepared:
            return []
        conn = self.connection
        if conn.in_transaction:
            raise ValueError("Coordinator requires ownership of its transaction")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            return [self._store(conn, item) for item in prepared]

    @staticmethod
    def _store(conn, prepared):
        request, snapshot, evidence, weights, tier = prepared
        if request.get("source_retrieval_ids"):
            service = source_api.EvidenceSources(conn)
            manifest = {str(i): _digest(_json(service.get(i))) for i in request["source_retrieval_ids"]}
            if "source_manifest" in request and request["source_manifest"] != manifest:
                raise ValueError("Source provenance changed before storage")
            request = dict(request, source_manifest=manifest)
            snapshot = _json(request)
        patient_id, variant_id = request["patient_id"], request["variant_id"]
        patient = {"phenotype_hpo": ""}
        patient.update(request.get("patient", {}))
        patient_keys = list(patient)
        conn.execute(
            "INSERT INTO clinical_patients(patient_id, " + ", ".join(patient_keys) + ") VALUES (" +
            ",".join("?" for _ in range(len(patient_keys) + 1)) + ") "
            "ON CONFLICT(patient_id) DO NOTHING",
            [patient_id] + [patient[key] for key in patient_keys],
        )
        # Do not rewrite shared annotations: each run retains its exact metadata
        # in input_json. Populate only missing registry fields on later requests.
        for key, value in patient.items():
            conn.execute('UPDATE clinical_patients SET "' + key + '" = ? '
                         'WHERE patient_id = ? AND ("' + key + '" IS NULL OR "' + key + '" = \'\')',
                         (value, patient_id))
        payload = request.get("payload", {})
        variant = {
            "consequence": payload.get("consequence"),
            "gnomad_af_global": payload.get("af_global"),
            "gnomad_af_eas": payload.get("af_eas"),
            "revel_score": payload.get("revel_score"),
            "cadd_score": payload.get("cadd_score"),
            "splice_ai_score": payload.get("splice_ai_score"),
        }
        variant.update(request.get("variant", {}))
        for key in ("gnomad_af_global", "gnomad_af_eas", "revel_score", "cadd_score", "splice_ai_score"):
            value = variant.get(key)
            variant[key] = None if value in (None, "") else float(value)
        keys = list(variant)
        conn.execute(
            'INSERT INTO variant_annotations(variant_id, ' + ', '.join('"' + key + '"' for key in keys) +
            ') VALUES (' + ','.join('?' for _ in range(len(keys) + 1)) + ') '
            'ON CONFLICT(variant_id) DO NOTHING',
            [variant_id] + [variant[key] for key in keys],
        )
        for key, value in variant.items():
            if value is not None:
                conn.execute('UPDATE variant_annotations SET "' + key + '" = ? '
                             'WHERE variant_id = ? AND "' + key + '" IS NULL', (value, variant_id))
        cursor = conn.execute(
            "INSERT INTO automated_acmg_interpretations "
            "(patient_id, variant_id, computed_final_tier, pipeline_version) VALUES (?, ?, ?, ?)",
            (patient_id, variant_id, tier, PIPELINE_VERSION),
        )
        interpretation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO acmg_run_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (interpretation_id, snapshot, _digest(snapshot), _json(evidence), _json(weights),
             RULE_VERSION, EVALUATOR_VERSION if "payload" in request else "supplied-evidence-v1",
             _ENGINE_SHA256, _SCHEMA_SHA256),
        )
        conn.executemany(
            "INSERT INTO acmg_evidence_audit_trails "
            "(interpretation_id, patient_id, variant_id, acmg_code, evaluation_status, "
            "assigned_weight, triggered_feature_value) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(interpretation_id, patient_id, variant_id, code, "MET" if met else "NOT_MET",
              weights[code], _json({"mode": "supplied" if "evidence" in request else "local",
                                   "input": request.get("evidence", request.get("payload")),
                                   "code": code, "met": met})) for code, met in evidence.items()],
        )
        if "input_record" in request:
            item = request["input_record"]
            artifact_id = schema.register_artifact(conn, item["artifact"])
            conn.execute("INSERT INTO interpretation_inputs VALUES (?,?,?)",
                         (interpretation_id, artifact_id, item["locator"]))
        for retrieval_id in request.get("source_retrieval_ids", []):
            conn.execute("INSERT INTO interpretation_sources VALUES (?,?)", (interpretation_id, retrieval_id))
        for code, met in evidence.items():
            default_state = ("MET" if met else "NOT_MET") if "payload" in request or code in request.get("evidence", {}) else "NOT_EVALUATED"
            state = request.get("evidence_states", {}).get(code, default_state)
            assessment = request.get("assessments", {}).get(code, {})
            rationale = assessment.get("rationale", "Local annotation rule" if "payload" in request else
                                       "Not evaluated in supplied evidence" if state == "NOT_EVALUATED" else "Supplied upstream assessment")
            policy = assessment.get("policy_version", EVALUATOR_VERSION if "payload" in request else
                                    str(request.get("source_versions", {}).get("upstream_pipeline", "supplied-evidence-v1")))
            row = conn.execute("INSERT INTO criterion_assessments(interpretation_id,acmg_code,status,weight,rationale,policy_version) "
                               "VALUES (?,?,?,?,?,?)", (interpretation_id, code, state, weights[code], rationale, policy))
            conn.executemany("INSERT INTO assessment_sources VALUES (?,?)",
                             [(row.lastrowid, rid) for rid in assessment.get("source_retrieval_ids", [])])
        if "parent_interpretation_id" in request:
            parent = conn.execute("SELECT patient_id,variant_id FROM automated_acmg_interpretations WHERE interpretation_id=?",
                                  (request["parent_interpretation_id"],)).fetchone()
            if parent is None or (parent["patient_id"], parent["variant_id"]) != (patient_id, variant_id):
                raise ValueError("Revision parent must identify the same patient and variant")
            conn.execute("INSERT INTO interpretation_revisions VALUES (?,?,?)",
                         (interpretation_id, request["parent_interpretation_id"], request["revision_rationale"]))
        # Preserve the original compact table for existing consumers.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS variant_clinical_summary ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, patient_id TEXT NOT NULL, "
            "variant_id TEXT NOT NULL, final_tier TEXT NOT NULL, evidence_codes TEXT NOT NULL, "
            "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO variant_clinical_summary(patient_id, variant_id, final_tier, evidence_codes) "
            "VALUES (?, ?, ?, ?)",
            (patient_id, variant_id, tier, ",".join(sorted(code for code, met in evidence.items() if met))),
        )
        return {"interpretation_id": interpretation_id, "patient_id": patient_id,
                "variant_id": variant_id, "final_tier": tier, "evidence": evidence,
                "rule_version": RULE_VERSION}

    def enqueue_batch(self, requests):
        """Validate requests and enqueue JSON without accepting executable SQL."""
        prepared = [self._prepare(request) for request in requests]
        conn = self.connection
        if conn.in_transaction:
            raise ValueError("Coordinator requires ownership of its transaction")
        with conn:
            return [conn.execute("INSERT INTO acmg_input_queue(request_json) VALUES (?)",
                                 (item[1],)).lastrowid for item in prepared]

    def process_pending_batch(self, limit=100, mode="offline"):
        """Fetch outside write locks, then claim and store still-pending rows atomically."""
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        conn = self.connection
        if conn.in_transaction:
            raise ValueError("Coordinator requires ownership of its transaction")
        rows = conn.execute("SELECT queue_id, request_json FROM acmg_input_queue "
                            "WHERE interpretation_id IS NULL ORDER BY queue_id LIMIT ?", (limit,)).fetchall()
        requests = self._enrich_requests([json.loads(row["request_json"]) for row in rows], mode)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            results = []
            for row, request in zip(rows, requests):
                current = conn.execute("SELECT request_json,interpretation_id FROM acmg_input_queue WHERE queue_id=?",
                                       (row["queue_id"],)).fetchone()
                if current is None or current["interpretation_id"] is not None:
                    continue
                if current["request_json"] != row["request_json"]:
                    raise ValueError("Queued request changed during evidence retrieval; retry")
                result = self._store(conn, self._prepare(request))
                conn.execute("UPDATE acmg_input_queue SET interpretation_id = ? WHERE queue_id = ?",
                             (result["interpretation_id"], row["queue_id"]))
                result["queue_id"] = row["queue_id"]
                results.append(result)
            return results

    def replay_interpretation(self, interpretation_id):
        """Re-evaluate a snapshot without writes; refuse incompatible source versions."""
        row = self.connection.execute(
            "SELECT s.*, i.computed_final_tier FROM acmg_run_snapshots s "
            "JOIN automated_acmg_interpretations i USING (interpretation_id) "
            "WHERE interpretation_id = ?", (interpretation_id,),
        ).fetchone()
        if row is None:
            raise ValueError("No reproducible snapshot for this interpretation")
        if row["rule_version"] != RULE_VERSION or row["engine_sha256"] != _ENGINE_SHA256 or (
            row["schema_sha256"] != _SCHEMA_SHA256
        ):
            raise ValueError("Replay requires the original engine and schema source versions")
        if row["input_sha256"] != _digest(row["input_json"]):
            raise ValueError("Input snapshot checksum mismatch")
        request, _, evidence, weights, tier = self._prepare(json.loads(row["input_json"]))
        if request.get("source_retrieval_ids") and request.get("source_manifest") != self._source_manifest(request["source_retrieval_ids"]):
            raise ValueError("Source provenance no longer matches the snapshot")
        expected_evaluator = EVALUATOR_VERSION if "payload" in request else "supplied-evidence-v1"
        if row["evaluator_version"] != expected_evaluator:
            raise ValueError("Evaluator version mismatch")
        if evidence != json.loads(row["evidence_json"]) or weights != json.loads(row["weights_json"]) or (
            tier != row["computed_final_tier"]
        ):
            raise ValueError("Replay does not match stored evidence or classification")
        return {"interpretation_id": interpretation_id, "final_tier": tier, "matches": True}

    def _source_manifest(self, ids):
        sources = source_api.EvidenceSources(self.connection)
        return {str(i): _digest(_json(sources.get(i))) for i in ids}

    def process_enriched_batch(self, requests, mode="offline", sources=None):
        """Retrieve review context before writes. Existing evidence is never changed."""
        return self.process_batch(self._enrich_requests(requests, mode, sources))

    def _enrich_requests(self, requests, mode, sources=None):
        requests = [json.loads(self._prepare(r)[1]) for r in requests]
        if sources is None:
            if self._sources is None:
                self._sources = source_api.EvidenceSources(self.connection)
            sources = self._sources
        service = sources
        if service.conn is not self.connection:
            raise ValueError("Source service must use the coordinator's database")
        if mode not in ("offline", "cached", "refresh", "reproduce"):
            raise ValueError("Invalid source lookup mode")
        for request in requests:
            ids = list(request.get("source_retrieval_ids", []))
            for item in request.get("source_queries", []):
                result = service.lookup(item["provider"], item["query"], mode, item.get("retrieval_id"))
                if result["retrieval_id"] not in ids:
                    ids.append(result["retrieval_id"])
            request["source_retrieval_ids"] = ids
            request.pop("source_manifest", None)
        return requests

    def revise_interpretation(self, interpretation_id, evidence, rationale, weights=None,
                              assessments=None, source_retrieval_ids=None):
        """Create an explicit reassessment; retain the old interpretation unchanged."""
        row = self.connection.execute("SELECT input_json FROM acmg_run_snapshots WHERE interpretation_id=?",
                                      (interpretation_id,)).fetchone()
        if row is None:
            raise ValueError("Parent snapshot does not exist")
        request = json.loads(row["input_json"])
        previous = self._prepare(request)
        for key in ("payload", "evidence_states", "source_manifest", "source_queries"):
            request.pop(key, None)
        request.update(evidence=evidence, weights=weights or {}, assessments=assessments or {},
                       parent_interpretation_id=interpretation_id, revision_rationale=rationale)
        if source_retrieval_ids is not None:
            request["source_retrieval_ids"] = source_retrieval_ids
        current = self._prepare(request)
        for code in current[2]:
            if (previous[2][code], previous[3][code]) != (current[2][code], current[3][code]):
                request["assessments"].setdefault(code, {"rationale": rationale,
                    "policy_version": "manual-reassessment-v1", "source_retrieval_ids": []})
        return self.process_batch([request])[0]

    def import_file(self, path, kind=None, mapping=None, batch_size=100, on_error="raise", mode="offline"):
        """Import in bounded atomic chunks; a failed later chunk preserves prior chunks."""
        if type(batch_size) is not int or batch_size < 1 or on_error not in ("raise", "reject"):
            raise ValueError("Invalid batch size or error policy")
        if mode not in ("offline", "cached", "refresh", "reproduce"):
            raise ValueError("Invalid lookup mode")
        if Path(path).resolve() == Path(self.db_file).resolve():
            raise ValueError("Use separate input and results databases")
        conn = self.connection
        if conn.in_transaction:
            raise ValueError("Import requires ownership of its transaction")
        with file_io.LocalInput(path, kind, mapping) as source:
            with conn:
                artifact_id = schema.register_artifact(conn, source.artifact)
                import_id = conn.execute("INSERT INTO input_imports(artifact_id,status) VALUES (?, 'RUNNING')",
                                         (artifact_id,)).lastrowid
            processed, rejected, pending = 0, 0, []
            try:
                for locator, request, error in source.records():
                    if error is None:
                        try:
                            self._prepare(request)
                        except (ValueError, TypeError) as exc:
                            error = str(exc)
                    if error is not None:
                        rejected += 1
                        with conn:
                            conn.execute("INSERT INTO input_rejections(import_id,record_locator,reason) VALUES (?,?,?)",
                                         (import_id, locator, error))
                        if on_error == "raise":
                            raise ValueError("{}: {}".format(locator, error))
                        continue
                    pending.append(request)
                    if len(pending) >= batch_size:
                        self.process_enriched_batch(pending, mode=mode)
                        processed += len(pending)
                        pending = []
                        with conn:
                            conn.execute("UPDATE input_imports SET processed=?,rejected=? WHERE import_id=?",
                                         (processed, rejected, import_id))
                if pending:
                    self.process_enriched_batch(pending, mode=mode)
                    processed += len(pending)
                with conn:
                    conn.execute("UPDATE input_imports SET status='COMPLETE',processed=?,rejected=? WHERE import_id=?",
                                 (processed, rejected, import_id))
            except Exception as exc:
                with conn:
                    conn.execute("UPDATE input_imports SET status='FAILED',processed=?,rejected=?,error=? WHERE import_id=?",
                                 (processed, rejected, str(exc), import_id))
                raise ValueError("Import {} failed: {}".format(import_id, exc)) from exc
        return {"import_id": import_id, "processed": processed, "rejected": rejected}


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Classify prepared local variant evidence")
    parser.add_argument("--input", help="Prepared VCF/VCF.gz, CSV/TSV, or SQLite file")
    parser.add_argument("--format", choices=("vcf", "csv", "tsv", "sqlite"))
    parser.add_argument("--mapping", help="JSON field mapping; see examples/mapping.json")
    parser.add_argument("--db", default="variant_results.db")
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument("--on-error", choices=("raise", "reject"), default="raise")
    parser.add_argument("--lookup-mode", choices=("offline", "cached", "refresh", "reproduce"), default="offline")
    args = parser.parse_args()
    if args.input:
        mapping = json.loads(Path(args.mapping).read_text(encoding="utf-8")) if args.mapping else None
        if Path(args.input).resolve() == Path(args.db).resolve():
            parser.error("Use separate input and results databases")
        with PipelineCoordinator(args.db) as coordinator:
            print(_json(coordinator.import_file(args.input, args.format, mapping, args.batch_size, args.on_error, args.lookup_mode)))
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    sample_payload = {
        "af_global": 0.0,
        "af_eas": 0.0,
        "consequence": "stop_gained",
        "is_haploinsufficiency_gene": True,
        "phenotype_highly_specific": True,
        "functional_assay_harmful": True,
    }

    with PipelineCoordinator(":memory:") as coordinator:
        result = coordinator.process_and_store("demo-patient", "demo-variant", sample_payload)
    print(result)


if __name__ == "__main__":
    main()
