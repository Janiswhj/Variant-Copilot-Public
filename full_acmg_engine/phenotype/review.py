"""Context-specific supplied phenotype review, separate from similarity ranking."""
from dataclasses import dataclass
from typing import Optional, Tuple

from . import PhenotypeObservation
from ..errors import ContractError
from ..inheritance.family import optional_bool, sources
from ..models import text


@dataclass(frozen=True)
class PhenotypeReview:
    context_id: str
    sample_id: str
    observations: Tuple[PhenotypeObservation, ...]
    category: str
    independent_of_query: Optional[bool]
    confounders_reviewed: Optional[bool]
    reviewer_id: Optional[str]
    rationale: str
    source_ids: Tuple[str, ...]

    def __post_init__(self):
        text(self.context_id, "context_id")
        text(self.sample_id, "sample_id")
        if type(self.observations) not in (tuple, list) or len(self.observations) > 1000:
            raise ContractError("Bounded phenotype observations required")
        if any(not isinstance(o, PhenotypeObservation) or o.subject_id != self.sample_id for o in self.observations):
            raise ContractError("Phenotype subject mismatch")
        if len({o.term_id for o in self.observations}) != len(self.observations):
            raise ContractError("Reconcile duplicate or conflicting phenotype terms explicitly")
        object.__setattr__(self, "observations", tuple(sorted(self.observations, key=lambda o: o.observation_id)))
        if self.category not in ("specific", "consistent", "heterogeneous", "inconsistent", "unknown"):
            raise ContractError("Reviewed phenotype category required; HPO scores are not categories")
        for name in ("independent_of_query", "confounders_reviewed"):
            optional_bool(getattr(self, name), name)
        if self.reviewer_id is not None:
            text(self.reviewer_id, "reviewer_id")
        if type(self.rationale) is not str:
            raise ContractError("Rationale must be text")
        if self.category != "unknown":
            if self.reviewer_id is None:
                raise ContractError("A known phenotype category requires a reviewer")
            text(self.rationale, "rationale")
        object.__setattr__(self, "source_ids", sources(self.source_ids))

    @property
    def usable_category(self) -> str:
        if self.independent_of_query is not True or self.confounders_reviewed is not True:
            return "unknown"
        return self.category
