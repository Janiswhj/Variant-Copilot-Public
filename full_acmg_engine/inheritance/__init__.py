"""Conservative query-allele observations; family/phase inference is deferred."""

from dataclasses import dataclass
from typing import Optional, Tuple

from ..errors import ContractError
from ..qc import QCResult, QCStatus


@dataclass(frozen=True)
class AllelePresence:
    qc_result_id: str
    sample_id: str
    allele_id: str
    status: str
    copies: Optional[int]
    reason_codes: Tuple[str, ...]


def observe_allele(result: QCResult) -> AllelePresence:
    """ABSENT is query-ALT absence in an eligible supplied call, not parental inference."""
    if not isinstance(result, QCResult):
        raise ContractError("Explicit QC result required; absence of a record is not a call")
    if result.status != QCStatus.ELIGIBLE:
        return AllelePresence(result.result_id, result.sample_id, result.allele_id,
                              "UNKNOWN", None, result.reason_codes)
    copies = result.filtered_genotype.count(result.alternate_index)
    return AllelePresence(result.result_id, result.sample_id, result.allele_id,
                          "PRESENT" if copies else "ABSENT", copies, ())
