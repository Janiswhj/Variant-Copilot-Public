"""Provider-neutral contracts; raw source results are not accepted evidence."""

from dataclasses import dataclass
from collections.abc import Mapping
from typing import Protocol, Sequence, Tuple

from .errors import ContractError
from .models import Allele, InterpretationContext, metadata, strings, text
from .policies import CapabilityManifest


@dataclass(frozen=True)
class SourceResult:
    request_id: str
    context_id: str
    provider_id: str
    raw_classification: str
    raw_assessments: Mapping
    artifact_ids: Tuple[str, ...]

    def __post_init__(self) -> None:
        for name in ("request_id", "context_id", "provider_id", "raw_classification"):
            text(getattr(self, name), name)
        object.__setattr__(self, "raw_assessments", metadata(self.raw_assessments))
        object.__setattr__(self, "artifact_ids", strings(self.artifact_ids, "artifact_ids"))
        if not self.artifact_ids:
            raise ContractError("Source results require artifact provenance")


class EvidenceProvider(Protocol):
    def capabilities(self) -> CapabilityManifest:
        ...

    def evaluate(self, alleles: Sequence[Allele],
                 contexts: Sequence[InterpretationContext]) -> Sequence[SourceResult]:
        """Return source results; implementations must validate request associations."""
        ...
