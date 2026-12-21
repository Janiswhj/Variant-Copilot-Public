"""Disk-backed, review-only intake; no classification or pedigree inference."""

import argparse
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path
import re
from typing import BinaryIO, Iterator

from ..phenotype import PhenotypeObservation
from ..execution import code_digest
from ..serialization import primitive
from .prepared import _genotype


VERSION = "streamed-observations-v1"
HEADERS = {
    "phenotype": "subject_id term_id ontology_version present onset".split(),
    "calls": "sample_id assay_id assembly contig position ref alts genotype".split(),
}


def _required(value: str) -> str:
    if not value or value.strip() != value or any(ord(c) < 32 for c in value):
        raise ValueError("INVALID_REQUIRED_TEXT")
    return value


def parse_pedigree(values: list, source_id: str) -> dict:
    """Strict six-column binary-trait PED/FAM subset; no marker columns."""
    if len(values) != 6:
        raise ValueError("EXPECTED_SIX_PED_COLUMNS")
    family, sample, father, mother, sex, trait = map(_required, values)
    if family == "0" or sample == "0":
        raise ValueError("EXPLICIT_FAMILY_AND_SAMPLE_REQUIRED")
    if sex not in ("0", "1", "2") or trait not in ("-9", "0", "1", "2"):
        raise ValueError("UNSUPPORTED_PED_ENCODING")
    father = None if father == "0" else father
    mother = None if mother == "0" else mother
    if sample in (father, mother) or (father is not None and father == mother):
        raise ValueError("INVALID_PARENT_IDENTITIES")
    return {"family_id": family, "sample_id": sample, "father_id": father,
            "mother_id": mother, "sex_code": sex,
            "affected": {"-9": None, "0": None, "1": False, "2": True}[trait],
            "parentage_confirmation": "UNKNOWN", "source_ids": [source_id],
            "cross_record_pedigree_review": "REQUIRED"}


def parse_phenotype(values: list, source_id: str) -> dict:
    if len(values) != len(HEADERS["phenotype"]):
        raise ValueError("PHENOTYPE_COLUMN_COUNT")
    subject, term, version, present, onset = values
    for value in (subject, term, version):
        _required(value)
    if present not in ("true", "false", "unknown"):
        raise ValueError("EXPLICIT_PHENOTYPE_PRESENCE_REQUIRED")
    result = PhenotypeObservation(subject, term, version,
                                  {"true": True, "false": False, "unknown": None}[present],
                                  onset if onset else None, (source_id,))
    return primitive(result)


def parse_call(values: list, source_id: str) -> dict:
    if len(values) != len(HEADERS["calls"]):
        raise ValueError("CALL_COLUMN_COUNT")
    row = dict(zip(HEADERS["calls"], map(_required, values)))
    if row["assembly"] not in ("GRCh37", "GRCh38"):
        raise ValueError("UNSUPPORTED_ASSEMBLY")
    if re.fullmatch(r"[1-9][0-9]*", row["position"]) is None:
        raise ValueError("ONE_BASED_POSITION_REQUIRED")
    row["position"] = int(row["position"])
    alts = [] if row["alts"] == "." else row["alts"].split(",")
    if (any(re.fullmatch(r"[ACGT]+", a) is None for a in [row["ref"]] + alts)
            or row["ref"] in alts or len(set(alts)) != len(alts)):
        raise ValueError("UNSUPPORTED_OR_AMBIGUOUS_ALLELES")
    gt = _genotype(row["genotype"], len(alts))
    state = ("NO_CALL" if all(a is None for a in gt) else
             "PARTIAL_CALL" if any(a is None for a in gt) else
             "REFERENCE_CALL" if all(a == 0 for a in gt) else "ALTERNATE_CALL")
    row.update({"alts": alts, "allele_indices": list(gt), "call_state": state,
                "ploidy": len(gt), "source_ids": [source_id], "qc": "NOT_EVALUATED",
                "alternate_observations": [{"alternate_index": i, "alt": alt,
                    "presence": "PRESENT" if i in gt else
                    "UNKNOWN" if None in gt else "NOT_CARRIED"}
                    for i, alt in enumerate(alts, 1)]})
    return row


def _lines(stream: BinaryIO, max_line_bytes: int, max_decoded_bytes: int) -> Iterator[tuple]:
    total = 0
    number = 0
    while True:
        body = stream.readline(max_line_bytes + 1)
        if not body:
            return
        number += 1
        total += len(body)
        if len(body) > max_line_bytes:
            raise ValueError("LINE_BYTE_LIMIT")
        if total > max_decoded_bytes:
            raise ValueError("DECOMPRESSED_BYTE_LIMIT")
        yield number, body.decode("utf-8").rstrip("\r\n")


def _write_json(path: Path, value: dict) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, sort_keys=True, indent=2, ensure_ascii=True)
        stream.write("\n")


def stream_bundle(source: Path, output: Path, kind: str, *,
                  compressed: bool = False, max_source_bytes: int = 1024 ** 3,
                  max_decoded_bytes: int = 4 * 1024 ** 3,
                  max_line_bytes: int = 1024 ** 2, max_records: int = 10000000) -> dict:
    """Retain raw snapshot + JSONL receipts with bounded RAM and explicit limits.

    Accepted rows are unreviewed observations. Cross-row identity/pedigree checks
    and database/workflow integration are deliberately separate.
    """
    if kind not in ("pedigree", "phenotype", "calls") or type(compressed) is not bool:
        raise ValueError("EXPLICIT_SUPPORTED_FORMAT_REQUIRED")
    limits = {"max_source_bytes": max_source_bytes, "max_decoded_bytes": max_decoded_bytes,
              "max_line_bytes": max_line_bytes, "max_records": max_records}
    if any(type(v) is not int or v < 1 for v in limits.values()):
        raise ValueError("POSITIVE_INTEGER_LIMITS_REQUIRED")
    source, output = Path(source), Path(output)
    before = source.stat()
    if not source.is_file():
        raise ValueError("REGULAR_SOURCE_FILE_REQUIRED")
    output.mkdir(parents=True, exist_ok=False)
    _write_json(output / "started.json", {"version": VERSION, "status": "RUNNING",
        "kind": kind, "gzip": compressed, "limits": limits,
        "interrupted_run": "No final manifest means incomplete; never accept as completed"})
    source_hash, ledger_hash = hashlib.sha256(), hashlib.sha256()
    size, rows, metadata_lines = 0, 0, 0
    source_complete = False
    counts = Counter()
    failure = None
    parsers = {"pedigree": parse_pedigree, "phenotype": parse_phenotype, "calls": parse_call}
    try:
        with source.open("rb") as incoming, (output / "source.bin").open("xb") as retained:
            while True:
                body = incoming.read(min(1024 ** 2, max_source_bytes - size + 1))
                if not body:
                    break
                if size + len(body) > max_source_bytes:
                    raise ValueError("SOURCE_BYTE_LIMIT")
                retained.write(body)
                source_hash.update(body)
                size += len(body)
        after = source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("SOURCE_CHANGED_DURING_SNAPSHOT")
        source_complete = True
        sha = source_hash.hexdigest()
        opener = gzip.open if compressed else open
        with opener(output / "source.bin", "rb") as stream, (output / "records.jsonl").open("xb") as ledger:
            header_seen = kind == "pedigree"
            for line, text in _lines(stream, max_line_bytes, max_decoded_bytes):
                if kind == "pedigree" and (not text or text.startswith("#")):
                    metadata_lines += 1
                    continue
                if not header_seen:
                    if text.split("\t") != HEADERS[kind]:
                        raise ValueError("EXACT_TSV_HEADER_REQUIRED")
                    header_seen = True
                    metadata_lines += 1
                    continue
                if rows >= max_records:
                    raise ValueError("RECORD_LIMIT")
                locator = "line:" + str(line)
                source_id = "sha256:" + sha + "#" + locator
                receipt = {"locator": locator, "source_id": source_id, "review": "PENDING"}
                try:
                    values = text.split() if kind == "pedigree" else text.split("\t")
                    receipt["observation"] = parsers[kind](values, source_id)
                    receipt["disposition"] = "ACCEPTED_FOR_REVIEW"
                except (ValueError, TypeError) as exc:
                    receipt.update(disposition="REJECTED", reason=str(exc))
                counts[receipt["disposition"]] += 1
                body = (json.dumps(receipt, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")
                ledger.write(body)
                ledger_hash.update(body)
                rows += 1
            if not header_seen or not rows:
                raise ValueError("NO_DATA_RECORDS")
    except (ValueError, OSError, EOFError) as exc:
        failure = str(exc) if type(exc) is ValueError else type(exc).__name__
    manifest = {"version": VERSION, "kind": kind, "gzip": compressed, "limits": limits,
        "implementation_sha256": code_digest(),
        "status": "FAILED" if failure else "COMPLETE", "reason": failure,
        "enumeration_complete": failure is None, "unprocessed_remainder": "UNKNOWN" if failure else "NONE",
        "source_complete": source_complete, "retained_source_bytes": size,
        "source_sha256": source_hash.hexdigest(), "ledger_sha256": ledger_hash.hexdigest(),
        "enumerated_rows": rows, "metadata_lines": metadata_lines, "counts": dict(counts),
        "scientific_approval": "PENDING", "cross_record_reconciliation": "REQUIRED",
        "coordinate_convention": "ONE_BASED_POSITION" if kind == "calls" else None,
        "reader_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    _write_json(output / "manifest.json", manifest)
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--kind", required=True, choices=("pedigree", "phenotype", "calls"))
    parser.add_argument("--gzip", action="store_true")
    args = parser.parse_args()
    result = stream_bundle(args.source, args.output, args.kind, compressed=args.gzip)
    print(json.dumps({k: result[k] for k in ("status", "enumerated_rows", "counts", "reason")}))
    return 0 if result["status"] == "COMPLETE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
