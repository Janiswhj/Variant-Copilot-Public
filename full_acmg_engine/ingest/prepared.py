"""Wrap existing readers, retaining explicit associations and import dispositions."""

from collections.abc import Mapping
from contextlib import ExitStack
import csv
import gzip
from dataclasses import dataclass, field
import re
from typing import Any

from acmg_io import LocalInput
from ..errors import ContractError
from ..models import (ReferenceIdentity, Allele, SourceRecord, SampleObservation,
                      InterpretationContext, metadata, text)
from ..serialization import canonical_json
from ..storage import Repository


ADAPTER_VERSION = "context-ingestion-v1"
CONTEXT_FIELDS = {"gene", "transcript", "transcript_version", "disease", "inheritance",
                  "mechanism", "scope_id", "scope_kind"}
INPUT_FIELDS = {"assay_id", "family_id", "genotype", "contexts"}


@dataclass(frozen=True)
class IngestionSpec:
    reference: ReferenceIdentity
    mapping_version: str
    representation_policy: str
    reader_mapping: Mapping = field(default_factory=dict)
    context_by_locator: Mapping = field(default_factory=dict)
    max_bytes: int = 32 * 1024 * 1024
    max_records: int = 100000

    def __post_init__(self) -> None:
        if not isinstance(self.reference, ReferenceIdentity) or self.reference.assembly != "GRCh38":
            raise ContractError("Module 03 requires an explicit GRCh38 reference")
        text(self.mapping_version, "mapping_version")
        text(self.representation_policy, "representation_policy")
        object.__setattr__(self, "reader_mapping", metadata(self.reader_mapping))
        object.__setattr__(self, "context_by_locator", metadata(self.context_by_locator))
        for key in self.context_by_locator:
            text(key, "context locator")
        if self.reader_mapping.get("lookup_providers") or self.reader_mapping.get("patient_id_value"):
            raise ContractError("Ingestion cannot request lookups or override sample identities")
        for name in ("max_bytes", "max_records"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ContractError(name + " must be a positive integer")


class _PreparedReader(LocalInput):
    def _request(self, row, locator):
        mapping = self.mapping
        original_build = row.get(mapping["genome_build"])
        explicit_build = mapping["genome_build_value"]
        if original_build not in (None, "", ".") and explicit_build and original_build != explicit_build:
            raise ValueError("Input build conflicts with explicit mapping")
        request = super()._request(row, locator)
        if request["source_queries"]:
            raise ValueError("Source lookup requests are outside ingestion scope")
        request["original_row"] = row
        return request


def _genotype(value: Any, alternate_count: int):
    if type(value) is str:
        if not re.fullmatch(r"(?:\d+|\.)(?:[/|](?:\d+|\.))*", value):
            raise ContractError("Malformed genotype")
        if "/" in value and "|" in value:
            raise ContractError("Mixed genotype separators are unsupported")
        values = tuple(None if part == "." else int(part) for part in re.split(r"[/|]", value))
    elif type(value) in (list, tuple) and value:
        values = tuple(value)
    else:
        raise ContractError("Explicit genotype/ploidy required")
    if any(a is not None and (type(a) is not int or not 0 <= a <= alternate_count) for a in values):
        raise ContractError("Genotype allele index out of range")
    return values


def _contracts(request, locator: str, kind: str, spec: IngestionSpec, artifact: str, mapping_hash: str,
               context_slots=None):
    if request["source_versions"]["genome_build"] != "GRCh38":
        raise ContractError("Input is not prepared GRCh38")
    sample = request["patient_id"]
    text(sample, "sample_id")
    technical = request["context"]
    supplied = spec.context_by_locator.get(locator)
    if kind == "vcf":
        if supplied is None:
            raise ContractError("VCF requires explicit context_by_locator metadata")
        metadata_input = supplied
        alternate_index = technical["alternate_index"]
        alternate_count = technical["alternate_count"]
        genotype = _genotype(technical["genotype"], alternate_count)
        if "genotype" in supplied and _genotype(supplied["genotype"], alternate_count) != genotype:
            raise ContractError("Context genotype conflicts with VCF")
    else:
        if supplied is not None and technical:
            raise ContractError("Both row and sidecar specify context; choose one")
        metadata_input = supplied if supplied is not None else technical
        alternate_index, alternate_count = 1, 1
        genotype = _genotype(metadata_input.get("genotype"), alternate_count)
    if not isinstance(metadata_input, Mapping) or set(metadata_input) - INPUT_FIELDS:
        raise ContractError("Unknown context input fields")
    if alternate_index not in genotype or None in genotype:
        raise ContractError("Genotype does not unambiguously identify the supplied ALT")
    contexts = metadata_input.get("contexts")
    if context_slots is None and (not isinstance(contexts, (list, tuple)) or not contexts):
        raise ContractError("At least one explicit interpretation context is required")
    variant = request["variant"]
    allele = Allele(spec.reference, variant["chromosome"], variant["position"],
                    variant["ref_allele"], variant["alt_allele"], spec.representation_policy)
    source = SourceRecord(artifact, locator, alternate_index,
                          {"row": request["original_row"], "mapping_sha256": mapping_hash,
                           "sample_id": sample, "evidence_states": request["evidence_states"],
                           "supplied_weights": request["weights"], "adapter_version": ADAPTER_VERSION})
    if context_slots is not None:
        source = SourceRecord(artifact, locator, alternate_index,
                              dict(source.original, context_collection=contexts))
    observation = SampleObservation(sample, metadata_input.get("family_id"), metadata_input.get("assay_id"),
                                    allele.allele_id, source.record_id, genotype,
                                    {"input_context": technical})
    output = []
    if context_slots is not None:
        if contexts is None or (isinstance(contexts, (list, tuple)) and not contexts):
            contexts = [None]
        elif not isinstance(contexts, (list, tuple)):
            contexts = []
        if len(contexts) > 64:
            raise ContractError("Context slot limit exceeded")
    for index, item in enumerate(contexts):
        try:
            if not isinstance(item, Mapping) or set(item) != CONTEXT_FIELDS:
                raise ContractError("Context requires exactly the documented identity fields")
            context = InterpretationContext(allele_id=allele.allele_id, **item)
            if variant.get("gene_symbol") and context.gene != variant["gene_symbol"]:
                raise ContractError("Explicit context gene disagrees with supplied gene")
            if context.scope_kind == "case" and context.scope_id != sample:
                raise ContractError("Case context scope must equal the sample ID")
            if context.scope_kind == "family" and context.scope_id != observation.family_id:
                raise ContractError("Family context scope must equal the explicit family ID")
        except (ValueError, TypeError):
            if context_slots is None:
                raise
            context_slots.append(dict(slot_index=index, requested_context=item, context_id=None,
                                      resolution="UNRESOLVED", reason_codes=["CONTEXT_UNRESOLVED"]))
        else:
            output.append(context)
            if context_slots is not None:
                context_slots.append(dict(slot_index=index, requested_context=item, context_id=context.context_id,
                                          resolution="RESOLVED", reason_codes=[]))
    if context_slots is None and len({c.context_id for c in output}) != len(output):
        raise ContractError("Duplicate interpretation contexts")
    return allele, source, observation, output


def ingest_file(repository: Repository, path, spec: IngestionSpec, kind=None, *, context_accounting=False):
    """Return an immutable persisted report. No classification or external lookups.

    Row errors are retained as rejections. Parser failures retain a FAILED report
    and the completed prefix; storage failures roll back the entire import.
    A missing/unreadable file or invalid reader configuration raises before import.
    """
    if type(context_accounting) is not bool:
        raise ContractError("Explicit context accounting choice required")
    if not isinstance(spec, IngestionSpec):
        raise ContractError("IngestionSpec required")
    repository.assert_external_input(path)
    if kind is None and not str(path).endswith((".csv", ".tsv", ".vcf", ".vcf.gz", ".sqlite", ".sqlite3", ".db")):
        raise ContractError("Unknown input extension; choose an explicit supported format")
    with ExitStack() as cleanup:
        reader = cleanup.enter_context(_PreparedReader(
            path, kind, dict(spec.reader_mapping), audit_dispositions=True))
        with reader.snapshot.open("rb") as handle:
            body = handle.read(spec.max_bytes + 1)
        if len(body) > spec.max_bytes:
            raise ContractError("Input exceeds configured retained-artifact size limit")
        if reader.kind == "vcf" and reader.path.name.endswith(".gz"):
            with gzip.open(str(reader.snapshot), "rb") as handle:
                total = 0
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    total += len(chunk)
                    if total > spec.max_bytes:
                        raise ContractError("Decompressed VCF exceeds configured size limit")
        with repository.atomic():
            artifact = repository.add_artifact(body)
            mapping = {"spec": spec, "resolved_mapping": reader.mapping, "format": reader.kind,
                       "reader_version": reader.artifact["adapter_version"], "adapter_version": ADAPTER_VERSION}
            if context_accounting:
                mapping["context_accounting"] = "context-accounting-v1"
            mapping_hash = repository.add_artifact(canonical_json(mapping).encode("utf-8"))
            entries, used = [], set()
            failure = None
            iterator = iter(reader.records())
            cleanup.callback(iterator.close)
            while True:
                try:
                    locator, request, error = next(iterator)
                except StopIteration:
                    break
                except (ValueError, TypeError, KeyError, AttributeError, IndexError,
                        RuntimeError, OSError, EOFError, csv.Error) as exc:
                    failure = type(exc).__name__ + ": " + str(exc)
                    break
                if len(entries) >= spec.max_records:
                    failure = "Configured record limit reached; remaining records not enumerated"
                    break
                if locator in spec.context_by_locator:
                    used.add(locator)
                entry = {"locator": locator, "status": "REJECTED", "reason": error,
                         "source_id": None, "allele_id": None, "observation_id": None, "context_ids": []}
                if context_accounting:
                    entry.update(context_slots=[], context_enumeration_complete=False)
                if error == "ALT_NOT_CARRIED":
                    entry["status"] = "NOT_CARRIED"
                elif error == "SAMPLE_NOT_SELECTED":
                    entry["status"] = "NOT_SELECTED"
                elif error is None:
                    try:
                        allele, source, observation, contexts = _contracts(
                            request, locator, reader.kind, spec, artifact, mapping_hash,
                            entry["context_slots"] if context_accounting else None)
                    except (ValueError, TypeError, KeyError, AttributeError) as exc:
                        entry["reason"] = str(exc)
                    else:
                        # Only validated complete associations are stored; SQL failures
                        # are not converted to misleading input rejections.
                        with repository.atomic():
                            for model in (allele, source, observation, *contexts):
                                repository.put(model)
                        entry.update(status="ACCEPTED", source_id=source.record_id,
                                     allele_id=allele.allele_id, observation_id=observation.observation_id,
                                     context_ids=[c.context_id for c in contexts])
                        if context_accounting:
                            collection = source.original["context_collection"]
                            entry["context_enumeration_complete"] = isinstance(collection, (list, tuple)) and bool(collection)
                entries.append(entry)
            unused = sorted(set(spec.context_by_locator) - used)
            if unused and failure is None:
                failure = "Unmatched context locators; check the explicit context mapping"
            report = {"adapter_version": ADAPTER_VERSION, "status": "FAILED" if failure else "COMPLETE",
                      "error": failure, "unused_context_locators": unused, "entries": entries,
                      "counts": {state: sum(e["status"] == state for e in entries)
                                 for state in ("ACCEPTED", "REJECTED", "NOT_CARRIED", "NOT_SELECTED")}}
            if context_accounting:
                report["context_accounting"] = "context-accounting-v1"
            import_id = repository.save_import(artifact, mapping_hash, report)
        return repository.import_report(import_id)
