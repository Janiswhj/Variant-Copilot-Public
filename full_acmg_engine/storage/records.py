"""Storage envelopes for decisions made by later review/combining modules."""

from dataclasses import dataclass
from typing import Optional, Tuple

from ..errors import ContractError
from ..models import strings, text
from ..serialization import stable_id


@dataclass(frozen=True)
class AcceptedSet:
    context_id: str
    assessment_ids: Tuple[str, ...]
    gate_version: str

    def __post_init__(self) -> None:
        text(self.context_id, "context_id")
        text(self.gate_version, "gate_version")
        object.__setattr__(self, "assessment_ids", tuple(sorted(
            strings(self.assessment_ids, "assessment_ids"))))

    @property
    def accepted_set_id(self) -> str:
        return stable_id("accepted-set-v1", self)


@dataclass(frozen=True)
class Interpretation:
    interpretation_id: str
    context_id: str
    manifest_id: str
    accepted_set_id: str
    disposition: str
    tier: Optional[str] = None
    parent_id: Optional[str] = None
    rationale: str = ""

    def __post_init__(self) -> None:
        for name in ("interpretation_id", "context_id", "manifest_id", "accepted_set_id"):
            text(getattr(self, name), name)
        if self.parent_id is not None:
            text(self.parent_id, "parent_id")
        if self.parent_id == self.interpretation_id:
            raise ContractError("Self-parent interpretation")
        if type(self.rationale) is not str:
            raise ContractError("Rationale must be text")
        if self.disposition == "CLASSIFIED":
            if self.tier not in ("Pathogenic", "Likely Pathogenic",
                                 "Uncertain Significance (VUS)", "Likely Benign", "Benign"):
                raise ContractError("Classified result requires a five-tier value")
        elif self.disposition == "REVIEW_REQUIRED":
            if self.tier is not None or not self.rationale.strip():
                raise ContractError("Review outcome requires rationale and no final tier")
        else:
            raise ContractError("Unknown interpretation disposition")
