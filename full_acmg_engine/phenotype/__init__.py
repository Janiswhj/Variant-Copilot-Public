"""Supplied phenotype facts; HPO syntax checking is not ontology validation."""
from dataclasses import dataclass
import re
from typing import Optional, Tuple

from ..errors import ContractError
from ..models import strings, text
from ..serialization import stable_id


@dataclass(frozen=True)
class PhenotypeObservation:
    subject_id: str
    term_id: str
    ontology_version: str
    present: Optional[bool]
    onset: Optional[str]
    source_ids: Tuple[str, ...]

    def __post_init__(self):
        for name in ("subject_id", "ontology_version"):
            text(getattr(self, name), name)
        if type(self.term_id) is not str or re.fullmatch(r"HP:\d{7}", self.term_id, flags=re.ASCII) is None:
            raise ContractError("Expected explicit HPO identifier")
        if self.present is not None and type(self.present) is not bool:
            raise ContractError("Presence must be true, false or unknown")
        if self.onset is not None:
            text(self.onset, "onset")
        object.__setattr__(self, "source_ids", strings(self.source_ids, "source_ids"))
        if not self.source_ids:
            raise ContractError("Phenotype source provenance required")

    @property
    def observation_id(self):
        return stable_id("phenotype-observation-v1", self)
