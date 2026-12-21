"""Explicit policy registry; no scientific profiles are installed by default."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Optional, Tuple

from ..errors import MissingPolicyError, PolicyConflictError, UnsupportedCapabilityError
from ..models import (STANDARD_CODES, InterpretationContext, PolicyRef, Strength,
                      enum_value, metadata, strings, text)
from ..errors import ContractError
from ..serialization import stable_id


class PolicyLevel(str, Enum):
    GENERAL = "GENERAL"
    SVI = "SVI"
    VCEP = "VCEP"


@dataclass(frozen=True)
class PolicyProfile:
    ref: PolicyRef
    level: PolicyLevel
    strengths: Mapping
    source_ids: Tuple[str, ...]
    gene: Optional[str] = None
    disease: Optional[str] = None
    inheritance: Optional[str] = None
    automation_authorizations: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.ref, PolicyRef):
            raise ContractError("Policy reference required")
        enum_value(self.level, PolicyLevel)
        for name in ("gene", "disease", "inheritance"):
            value = getattr(self, name)
            if value is not None:
                text(value, name)
        if self.level == PolicyLevel.VCEP and any(
                getattr(self, name) is None for name in ("gene", "disease", "inheritance")):
            raise ContractError("VCEP profile requires gene, disease and inheritance")
        if not isinstance(self.strengths, Mapping) or not self.strengths:
            raise ContractError("Explicit criterion capabilities required")
        result = {}
        for code, values in self.strengths.items():
            if type(code) is not str or code not in STANDARD_CODES:
                raise ContractError("Unknown policy criterion")
            if type(values) not in (list, tuple):
                raise ContractError("Strength capabilities must be a sequence")
            for value in values:
                enum_value(value, Strength)
                if value == Strength.NONE:
                    raise ContractError("NONE is not a supported strength")
            if len(set(values)) != len(values):
                raise ContractError("Duplicate strength")
            if code in ("PP5", "BP6") and values:
                raise ContractError("Target profiles cannot enable prohibited criteria")
            # Capability order is not semantically significant.
            result[code] = tuple(sorted(values, key=lambda value: value.value))
        object.__setattr__(self, "strengths", MappingProxyType(result))
        object.__setattr__(self, "source_ids", strings(self.source_ids, "source_ids"))
        if not self.source_ids:
            raise ContractError("Policy source provenance required")
        object.__setattr__(self, "automation_authorizations",
                           strings(self.automation_authorizations, "automation_authorizations"))

    @property
    def profile_id(self) -> str:
        return stable_id("policy-profile-v1", self)

    def supports(self, criterion: str, strength: Strength) -> bool:
        return strength in self.strengths.get(criterion, ())


@dataclass(frozen=True, init=False)
class PolicyRegistry:
    """Immutable, explicitly selected GENERAL < SVI < VCEP capability lookup."""

    _profiles: Mapping

    def __init__(self, profiles: Tuple[PolicyProfile, ...] = ()) -> None:
        index = {}
        for profile in profiles:
            if not isinstance(profile, PolicyProfile):
                raise ContractError("Expected PolicyProfile")
            if profile.ref in index:
                raise PolicyConflictError("Duplicate policy identity")
            index[profile.ref] = profile
        object.__setattr__(self, "_profiles", MappingProxyType(index))

    def resolve(self, selected: Tuple[PolicyRef, ...], criterion: str,
                context: InterpretationContext) -> PolicyProfile:
        if type(criterion) is not str or criterion not in STANDARD_CODES:
            raise ContractError("Unknown criterion")
        if not isinstance(context, InterpretationContext):
            raise ContractError("Context required")
        if type(selected) not in (tuple, list) or any(
                not isinstance(ref, PolicyRef) for ref in selected):
            raise ContractError("Explicit policy references required")
        if len(set(selected)) != len(selected):
            raise PolicyConflictError("Duplicate policy selection")
        candidates = []
        for ref in selected:
            if ref not in self._profiles:
                raise MissingPolicyError("Selected policy is unavailable: " + ref.policy_id)
            profile = self._profiles[ref]
            for name in ("gene", "disease", "inheritance"):
                scope = getattr(profile, name)
                if scope is not None and scope != getattr(context, name):
                    raise PolicyConflictError("Selected policy does not match context")
            if criterion in profile.strengths:
                candidates.append(profile)
        if not candidates:
            raise MissingPolicyError("No selected policy covers " + criterion)
        priority = {PolicyLevel.GENERAL: 0, PolicyLevel.SVI: 1, PolicyLevel.VCEP: 2}
        highest = max(priority[p.level] for p in candidates)
        winners = [p for p in candidates if priority[p.level] == highest]
        if len(winners) != 1:
            raise PolicyConflictError("Ambiguous policies at the same precedence")
        return winners[0]

    def require_strength(self, selected: Tuple[PolicyRef, ...], criterion: str,
                         strength: Strength, context: InterpretationContext) -> PolicyProfile:
        enum_value(strength, Strength)
        profile = self.resolve(selected, criterion, context)
        if not profile.supports(criterion, strength):
            raise UnsupportedCapabilityError("Strength prohibited or unsupported by selected profile")
        return profile


@dataclass(frozen=True)
class CapabilityManifest:
    """Provider/combiner declaration only; never proof of installation or validation."""

    component_id: str
    version: str
    strengths: Mapping
    input_modes: Tuple[str, ...]
    result_cardinality: str
    provenance: Mapping

    def __post_init__(self) -> None:
        text(self.component_id, "component_id")
        text(self.version, "version")
        if not isinstance(self.strengths, Mapping) or not self.strengths:
            raise ContractError("Explicit capabilities required")
        checked = {}
        for code, strengths in self.strengths.items():
            if type(code) is not str or code not in STANDARD_CODES:
                raise ContractError("Unknown capability criterion")
            if type(strengths) not in (list, tuple):
                raise ContractError("Expected strength sequence")
            for strength in strengths:
                enum_value(strength, Strength)
                if strength == Strength.NONE:
                    raise ContractError("NONE is not a capability")
            if len(set(strengths)) != len(strengths):
                raise ContractError("Duplicate capability strength")
            checked[code] = tuple(sorted(strengths, key=lambda s: s.value))
        object.__setattr__(self, "strengths", MappingProxyType(checked))
        object.__setattr__(self, "input_modes", strings(self.input_modes, "input_modes"))
        if not self.input_modes or self.result_cardinality not in (
                "one_per_context", "many_contexts_per_allele"):
            raise ContractError("Explicit input modes and output cardinality required")
        object.__setattr__(self, "provenance", metadata(self.provenance))

    @property
    def capability_id(self) -> str:
        return stable_id("capability-v1", self)


def legacy_combiner_capabilities() -> CapabilityManifest:
    """Describe the current canonical-code strength domain, not scientific approval.

    The legacy PM2_Supporting spelling is an adapter alias, not a new criterion.
    PP5/BP6 can appear in raw legacy results but target profiles prohibit them.
    """
    strengths = {}
    for code in sorted(STANDARD_CODES):
        if code == "PVS1":
            values = (Strength.VERY_STRONG,)
        elif code == "BA1":
            values = (Strength.STAND_ALONE,)
        elif code.startswith("B"):
            values = (Strength.STRONG, Strength.SUPPORTING)
        else:
            values = (Strength.STRONG, Strength.MODERATE, Strength.SUPPORTING)
        strengths[code] = values
    return CapabilityManifest(
        "legacy-table5", "ACMG-AMP-2015/table-5/project-implementation-v1",
        strengths, ("supplied_evidence",), "one_per_context",
        {"scope": "code strength interface only; combinations need later validation"},
    )
