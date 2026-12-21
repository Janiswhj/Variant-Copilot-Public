"""Explicit supplied-score prioritization; never alters or excludes interpretations."""
from dataclasses import dataclass
from typing import Optional, Tuple

from ..errors import ContractError
from ..models import strings, text
from ..serialization import stable_id


@dataclass(frozen=True)
class RankComponent:
    name: str
    value: Optional[int]
    model_version: str
    source_ids: Tuple[str, ...]
    overlaps_classification: bool = False

    def __post_init__(self):
        text(self.name, "component name")
        text(self.model_version, "model_version")
        if self.value is not None and (type(self.value) is not int or not 0 <= self.value <= 10000):
            raise ContractError("Supplied score must be integer 0..10000 or unknown")
        if type(self.overlaps_classification) is not bool:
            raise ContractError("Explicit overlap flag required")
        object.__setattr__(self, "source_ids", strings(self.source_ids, "source_ids"))
        if self.value is not None and not self.source_ids:
            raise ContractError("Known score requires sources")


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    interpretation_ids: Tuple[str, ...]
    components: Tuple[RankComponent, ...]
    phase: str = "UNKNOWN"

    def __post_init__(self):
        text(self.candidate_id, "candidate_id")
        object.__setattr__(self, "interpretation_ids", strings(self.interpretation_ids, "interpretation_ids"))
        if len(self.interpretation_ids) not in (1, 2):
            raise ContractError("Candidate requires one interpretation or explicit pair")
        if self.phase not in ("UNKNOWN", "CIS", "TRANS", "NOT_APPLICABLE"):
            raise ContractError("Explicit phase required")
        if type(self.components) not in (list, tuple) or any(not isinstance(c, RankComponent) for c in self.components):
            raise ContractError("Typed components required")
        if len({c.name for c in self.components}) != len(self.components):
            raise ContractError("Duplicate ranking component")
        known = [c for c in self.components if c.value is not None]
        if any(set(a.source_ids) & set(b.source_ids) for i, a in enumerate(known) for b in known[i+1:]):
            raise ContractError("Repeated source contribution requires explicit upstream reconciliation")
        object.__setattr__(self, "components", tuple(sorted(self.components, key=lambda c: c.name)))


@dataclass(frozen=True)
class RankingProfile:
    name: str
    version: str
    weights: Tuple[Tuple[str, int], ...]

    def __post_init__(self):
        text(self.name, "profile name")
        text(self.version, "profile version")
        if type(self.weights) not in (list, tuple) or not self.weights:
            raise ContractError("Explicit weights required")
        weights = []
        for item in self.weights:
            if type(item) not in (list, tuple) or len(item) != 2:
                raise ContractError("Expected named integer weight")
            name, weight = item
            text(name, "weight name")
            if type(weight) is not int or not 0 <= weight <= 10000:
                raise ContractError("Weight must be integer 0..10000")
            weights.append((name, weight))
        if len({n for n, _ in weights}) != len(weights):
            raise ContractError("Duplicate weight")
        object.__setattr__(self, "weights", tuple(sorted(weights)))


def rank(candidates, profile: RankingProfile):
    """Return all candidates, scores and missingness; no top-k filtering."""
    from ..serialization import freeze, primitive
    if not isinstance(profile, RankingProfile) or type(candidates) not in (list, tuple):
        raise ContractError("Explicit profile and candidate sequence required")
    if len(candidates) > 10000 or any(not isinstance(c, Candidate) for c in candidates):
        raise ContractError("Bounded typed candidates required")
    if len({c.candidate_id for c in candidates}) != len(candidates):
        raise ContractError("Duplicate candidate identity")
    weights = dict(profile.weights)
    rows = []
    for candidate in candidates:
        components = {c.name: c for c in candidate.components}
        if set(components) != set(weights):
            raise ContractError("Supply every profile component explicitly, using None for unknown")
        rows.append({"candidate": primitive(candidate),
                     "score": sum((c.value or 0) * weights[c.name] for c in candidate.components),
                     "unknown_components": sorted(c.name for c in candidate.components if c.value is None),
                     "classification_overlap": sorted(c.name for c in candidate.components if c.overlaps_classification)})
    rows.sort(key=lambda row: (-row["score"], row["candidate"]["candidate_id"]))
    payload = {"version": "supplied-ranking-v1", "profile": primitive(profile), "rows": rows,
               "input_count": len(candidates), "output_count": len(rows)}
    return freeze(dict(payload, ranking_id=stable_id("supplied-ranking-v1", payload)))
