"""Read-only bound PAH model-use preflight, separate from generic ranking.

Caller pins are trust anchors, not signatures. This module neither grants rights
nor converts raw resources; current provisional project records cannot pass it.
"""
from datetime import date
import hashlib
from pathlib import Path, PurePosixPath
import re
from typing import Sequence

from ..errors import ContractError
from ..models import digest, strings, text
from ..phenotype import PhenotypeObservation
from ..serialization import canonical_json, freeze
from .semantic import document, score_phenotype

VERSION = "pah-bound-preparation-v1"
ROOT_TERM = "HP:0000118"
CONTEXT = freeze({"gene": "PAH", "gene_id": "HGNC:8582", "disease": "MONDO:0009861",
           "transcript": "NM_000277.3", "inheritance": "AR", "mechanism": "LOF",
           "target_build": "GRCh38", "representation": "PREPARED_DIPLOID_SNV"})
ROLES = frozenset(("ontology", "annotations", "mappings", "annotation_policy", "ic_policy",
                   "roster", "converter", "fixture_expectations"))
DECISIONS = frozenset(("R01", "R02", "R03", "R04", "R05", "R06",
                       "REFERENCE_COMPATIBILITY", "BACKGROUND_R03"))


def _object(value: object, fields: set, name: str) -> dict:
    if type(value) is not dict or set(value) != fields:
        raise ContractError("Explicit " + name + " fields required")
    return value


def _json(body: bytes, limit: int = 8 * 1024 * 1024):
    try:
        return document(body, limit)
    except ContractError:
        raise
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ContractError("Invalid bound JSON") from exc


def _path(root: Path, value: str) -> Path:
    text(value, "relative artifact path")
    if "\\" in value or ":" in value or PurePosixPath(value).is_absolute():
        raise ContractError("Artifact path must be relative POSIX syntax")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ContractError("Unsafe artifact path")
    target = root.joinpath(*parts).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ContractError("Artifact escapes bundle root") from exc
    return target


def _read(root: Path, name: str, expected_sha256: str, limit: int) -> bytes:
    digest(expected_sha256)
    try:
        with _path(root, name).open("rb") as handle:
            body = handle.read(limit + 1)
    except OSError as exc:
        raise ContractError("Bound artifact missing or unreadable: " + name) from exc
    if len(body) > limit or hashlib.sha256(body).hexdigest() != expected_sha256:
        raise ContractError("Bound artifact size/hash mismatch: " + name)
    return body


def _source(root: Path, record: dict, retain: bool = False) -> bytes:
    _object(record, {"path", "sha256", "size_bytes"}, "source record")
    digest(record["sha256"])
    size = record["size_bytes"]
    if type(size) is not int or not 0 < size <= (8 if retain else 64) * 1024 * 1024:
        raise ContractError("Bounded source size required")
    hasher, total, chunks = hashlib.sha256(), 0, []
    try:
        with _path(root, record["path"]).open("rb") as handle:
            while True:
                part = handle.read(min(1024 * 1024, size + 1 - total))
                if not part:
                    break
                total += len(part)
                hasher.update(part)
                if retain:
                    chunks.append(part)
                if total > size:
                    break
    except OSError as exc:
        raise ContractError("Bound source missing or unreadable: " + record["path"]) from exc
    if total != size or hasher.hexdigest() != record["sha256"]:
        raise ContractError("Bound source size/hash mismatch: " + record["path"])
    return b"".join(chunks) if retain else b""


def _decision(body: bytes, manifest_sha256: str, context: dict) -> dict:
    value = _object(_json(body, 1024 * 1024), {
        "schema", "manifest_sha256", "context", "purpose", "reviewer", "reviewed_on",
        "decisions", "release_authorized", "activation_authorized"}, "model-use decision")
    if (value["schema"] != "pah-model-use-decision-v1" or value["manifest_sha256"] != manifest_sha256
            or value["context"] != context or value["purpose"] != "LOCAL_NONCOMMERCIAL_RESEARCH_MODEL_USE"):
        raise ContractError("Decision scope/manifest mismatch")
    reviewer = _object(value["reviewer"], {"id", "role", "qualifications", "disclosures"}, "reviewer")
    for key, item in reviewer.items():
        text(item, "reviewer " + key)
    try:
        if date.fromisoformat(value["reviewed_on"]).isoformat() != value["reviewed_on"]:
            raise ValueError()
    except (ValueError, TypeError) as exc:
        raise ContractError("ISO review date required") from exc
    _object(value["decisions"], DECISIONS, "review decisions")
    for key in sorted(DECISIONS):
        if value["decisions"][key] != "APPROVED":
            raise ContractError("Model-use decision not approved: " + key)
    if value["release_authorized"] is not False or value["activation_authorized"] is not False:
        raise ContractError("Wrapper cannot authorize release or activation")
    return value


def _roster(body: bytes, model: dict) -> None:
    value = _object(_json(body), {"schema", "units"}, "roster")
    units = value["units"]
    if value["schema"] != "pah-ic-roster-v1" or type(units) is not list or not 2 <= len(units) <= 50000:
        raise ContractError("Frozen multi-disease roster required")
    diseases, aliases, target = set(), set(), None
    term_ids = set(model["parents"])
    for unit in units:
        _object(unit, {"disease", "native_ids", "direct_terms"}, "roster unit")
        text(unit["disease"], "roster disease")
        if re.fullmatch(r"MONDO:[0-9]{7}", unit["disease"]) is None:
            raise ContractError("Explicit MONDO disease unit required")
        if unit["disease"] in diseases:
            raise ContractError("Duplicate roster disease unit")
        diseases.add(unit["disease"])
        native = strings(unit["native_ids"], "native IDs")
        terms = strings(unit["direct_terms"], "direct terms")
        if not native or aliases.intersection(native):
            raise ContractError("Missing or conflicting native disease mapping")
        aliases.update(native)
        if (not 1 <= len(terms) <= 1000 or ROOT_TERM in terms
                or not set(terms) <= term_ids):
            raise ContractError("Roster positive-term coverage invalid")
        if unit["disease"] == CONTEXT["disease"]:
            target = set(terms)
            if set(native) != {"OMIM:261600", "ORPHA:716"}:
                raise ContractError("Selected PAH native mapping mismatch")
    if target is None or target != set(model["diseases"][CONTEXT["disease"]]):
        raise ContractError("PAH target differs from frozen roster")


def _graph(model: dict) -> None:
    parents = model["parents"]
    if ROOT_TERM not in parents or parents[ROOT_TERM] or model["ic"][ROOT_TERM] != 0:
        raise ContractError("Explicit zero-IC phenotype root required")
    children = {key: [] for key in parents}
    remaining = {key: len(values) for key, values in parents.items()}
    for child, values in parents.items():
        for parent in values:
            children[parent].append(child)
    ready = [key for key, count in remaining.items() if count == 0]
    reaches = {}
    while ready:
        key = ready.pop()
        reaches[key] = key == ROOT_TERM or any(reaches[p] for p in parents[key])
        for child in children[key]:
            remaining[child] -= 1
            if remaining[child] == 0:
                ready.append(child)
    if len(reaches) != len(parents) or not all(reaches.values()):
        raise ContractError("Graph is not rooted in selected phenotype hierarchy")


def score_bound_pah(root: Path, manifest_sha256: str, decision_sha256: str,
                    context: dict, observations: Sequence[PhenotypeObservation], subject_id: str):
    """Score only after caller-trusted bindings and scoped decisions pass.

    No files are written. ContractError preserves a fail-closed outcome; the
    caller must retain the case/failure rather than silently exclude it.
    """
    root = Path(root).resolve()
    if type(context) is not dict or context != CONTEXT:
        raise ContractError("Exact restricted PAH context required")
    context = dict(context)
    manifest = _object(_json(_read(root, "manifest.json", manifest_sha256, 1024 * 1024), 1024 * 1024),
        {"schema", "context", "ontology_version", "model", "sources", "source_ids"}, "preparation manifest")
    if manifest["schema"] != "pah-prepared-binding-v1" or manifest["context"] != context:
        raise ContractError("Preparation manifest context/schema mismatch")
    _decision(_read(root, "decision.json", decision_sha256, 1024 * 1024), manifest_sha256, context)
    if type(manifest["sources"]) is not dict or set(manifest["sources"]) != ROLES:
        raise ContractError("Complete bound preparation sources required")
    source_ids = strings(manifest["source_ids"], "source IDs")
    if set(source_ids) != ROLES:
        raise ContractError("Model provenance IDs must resolve to source roles")
    paths = []
    for source in manifest["sources"].values():
        _object(source, {"path", "sha256", "size_bytes"}, "source record")
        _path(root, source["path"])
        paths.append(source["path"])
    if len(paths) != len(ROLES) or len(set(paths)) != len(ROLES) or set(paths) & {"manifest.json", "decision.json"}:
        raise ContractError("Distinct source artifact paths required")
    roster = None
    for role in sorted(ROLES):
        body = _source(root, manifest["sources"][role], retain=role == "roster")
        if role == "roster":
            roster = body
    record = _object(manifest["model"], {"path", "sha256", "size_bytes"}, "model record")
    if record["path"] in paths or record["path"] in ("manifest.json", "decision.json"):
        raise ContractError("Distinct model artifact path required")
    if type(record["size_bytes"]) is not int or not 0 < record["size_bytes"] <= 8 * 1024 * 1024:
        raise ContractError("Bounded model size required")
    model_body = _read(root, record["path"], record["sha256"], record["size_bytes"])
    if len(model_body) != record["size_bytes"]:
        raise ContractError("Model byte size mismatch")
    model = _json(model_body)
    if type(model) is not dict or model_body != canonical_json(model).encode("utf-8"):
        raise ContractError("Canonical prepared model bytes required")
    if (model.get("ontology_version") != manifest["ontology_version"]
            or model.get("disease_version") != "c13-roster-v1:sha256:" + manifest["sources"]["roster"]["sha256"]
            or model.get("ic_version") != "c13-normalized-ic-v2:sha256:" + manifest["sources"]["ic_policy"]["sha256"]
            or model.get("source_ids") != sorted(source_ids)):
        raise ContractError("Prepared model versions/provenance mismatch")
    if type(model.get("diseases")) is not dict or set(model["diseases"]) != {CONTEXT["disease"]}:
        raise ContractError("Selected PAH model target required")
    target = model["diseases"][CONTEXT["disease"]]
    if type(target) is not list or not target or ROOT_TERM in target:
        raise ContractError("Nonempty non-root PAH target required")
    # Reuse every existing structural/closure/IC bound before graph/roster inspection.
    score_phenotype(model_body, record["sha256"], [], subject_id, CONTEXT["disease"])
    _graph(model)
    _roster(roster, model)
    if type(observations) not in (list, tuple) or len(observations) > 1000:
        raise ContractError("Bounded typed query required")
    observations = tuple(observations)
    for observation in observations:
        if (not isinstance(observation, PhenotypeObservation) or observation.term_id == ROOT_TERM
                or observation.term_id not in model["parents"]):
            raise ContractError("Unsupported query requires explicit review")
    result = score_phenotype(model_body, record["sha256"], observations, subject_id, CONTEXT["disease"])
    return freeze({"version": VERSION, "manifest_sha256": manifest_sha256,
                   "decision_sha256": decision_sha256, "context": context, "semantic": result,
                   "release_authorized": False, "activation_authorized": False})
