"""Explicit reference validation; conversion is gated, never inferred."""

from dataclasses import dataclass
import hashlib
from typing import Optional

from ..errors import ContractError
from ..models import Allele, ReferenceIdentity
from ..serialization import stable_id

VERSION = "reference-validation-v2"
MAX_LINE = 1024 * 1024


@dataclass(frozen=True)
class ReferenceResult:
    source: Allele
    requested_reference: ReferenceIdentity
    status: str
    reason: str
    target: Optional[Allele]
    observed_ref: Optional[str]
    observed_fasta_sha256: Optional[str]
    validator_version: str = VERSION

    @property
    def result_id(self) -> str:
        return stable_id(self.validator_version, self)


def validate_reference(allele: Allele, reference: ReferenceIdentity, fasta_path) -> ReferenceResult:
    """Validate a 1-based REF against an explicitly declared plain FASTA.

    One sequential pass hashes the exact same bytes used for validation. Memory
    is bounded by line size, header names and the requested REF, not genome size.
    Assembly/accession labels are asserted by the caller, not discovered here.
    """
    if not isinstance(allele, Allele) or not isinstance(reference, ReferenceIdentity):
        raise ContractError("Explicit allele and reference contracts required")
    def outcome(reason, observed=None, checksum=None):
        return ReferenceResult(allele, reference, "VALIDATED" if reason == "REF_MATCH" else "QUARANTINED",
                               reason, allele if reason == "REF_MATCH" else None, observed, checksum)
    if allele.reference != reference:
        return outcome("REFERENCE_IDENTITY_MISMATCH")
    if len(allele.ref) > MAX_LINE:
        return outcome("REF_LENGTH_LIMIT")
    digest = hashlib.sha256()
    seen = set()
    contig = None
    offset = 0
    length = None
    fragments = []
    malformed = False
    try:
        with open(fasta_path, "rb") as handle:
            while True:
                raw = handle.readline(MAX_LINE + 1)
                if not raw:
                    break
                if len(raw) > MAX_LINE:
                    return outcome("FASTA_LINE_LIMIT")
                digest.update(raw)
                line = raw.rstrip(b"\r\n")
                if line.startswith(b">"):
                    if contig is not None and offset == 0:
                        malformed = True
                    if contig == allele.contig:
                        length = offset
                    try:
                        name = line[1:].decode("ascii").split()[0]
                    except (UnicodeDecodeError, IndexError):
                        return outcome("MALFORMED_FASTA")
                    if name in seen:
                        return outcome("MALFORMED_FASTA")
                    if len(seen) >= 100000:
                        return outcome("FASTA_CONTIG_LIMIT")
                    seen.add(name)
                    contig, offset = name, 0
                else:
                    if contig is None or not line or any(c not in b"ACGTRYSWKMBDHVNacgtryswkmbdhvn" for c in line):
                        malformed = True
                    if contig == allele.contig:
                        start = max(allele.position - 1 - offset, 0)
                        end = min(allele.position - 1 + len(allele.ref) - offset, len(line))
                        if end > start:
                            fragments.append(line[start:end])
                    offset += len(line)
            if contig == allele.contig:
                length = offset
            if contig is None or offset == 0:
                malformed = True
    except OSError:
        return outcome("REFERENCE_UNAVAILABLE")
    checksum = digest.hexdigest()
    if checksum != reference.fasta_sha256:
        return outcome("FASTA_CHECKSUM_MISMATCH", checksum=checksum)
    if malformed:
        return outcome("MALFORMED_FASTA", checksum=checksum)
    if length is None:
        return outcome("CONTIG_NOT_FOUND", checksum=checksum)
    if allele.position - 1 + len(allele.ref) > length:
        return outcome("REFERENCE_RANGE_ERROR", checksum=checksum)
    # FASTA lowercase masking is case-insensitive; variant alleles stay unchanged.
    observed = b"".join(fragments).decode("ascii").upper()
    if any(c not in "ACGT" for c in observed) or "N" in allele.ref:
        return outcome("AMBIGUOUS_REFERENCE_BASE", observed, checksum)
    return outcome("REF_MATCH" if observed == allele.ref else "REF_MISMATCH", observed, checksum)


def convert_reference(allele: Allele, target_reference: ReferenceIdentity, *, fasta_path=None) -> ReferenceResult:
    """Identity validation only; no liftover, normalization or ALT/GT remapping."""
    if not isinstance(allele, Allele) or not isinstance(target_reference, ReferenceIdentity):
        raise ContractError("Explicit allele and target reference required")
    if allele.reference != target_reference:
        return ReferenceResult(allele, target_reference, "QUARANTINED",
                               "CONVERSION_NOT_PROVISIONED", None, None, None)
    if fasta_path is None:
        return ReferenceResult(allele, target_reference, "QUARANTINED",
                               "REFERENCE_UNAVAILABLE", None, None, None)
    return validate_reference(allele, target_reference, fasta_path)
