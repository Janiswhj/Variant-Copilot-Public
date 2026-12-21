"""Supplied family/phase facts, not pedigree, phase or pathogenicity inference."""
from dataclasses import dataclass
from typing import Optional, Tuple

from ..errors import ContractError
from ..models import strings, text


def optional_bool(value, name: str) -> None:
    if value is not None and type(value) is not bool:
        raise ContractError(name + " requires true, false or unknown")


def sources(value) -> Tuple[str, ...]:
    checked = strings(value, "source_ids")
    if not checked:
        raise ContractError("Retained source records required")
    return tuple(sorted(checked))


@dataclass(frozen=True)
class FamilyMember:
    sample_id: str
    family_id: str
    affected: Optional[bool]
    age_months: Optional[int]
    source_ids: Tuple[str, ...]

    def __post_init__(self):
        text(self.sample_id, "sample_id")
        text(self.family_id, "family_id")
        optional_bool(self.affected, "affected")
        if self.age_months is not None and (type(self.age_months) is not int or self.age_months < 0):
            raise ContractError("Age must be nonnegative integer months or unknown")
        object.__setattr__(self, "source_ids", sources(self.source_ids))


@dataclass(frozen=True)
class FamilyRelationship:
    child: FamilyMember
    mother: Optional[FamilyMember]
    father: Optional[FamilyMember]
    maternity: str
    paternity: str
    method: Optional[str]
    reviewer_id: Optional[str]
    rationale: str
    source_ids: Tuple[str, ...]

    def __post_init__(self):
        if not isinstance(self.child, FamilyMember):
            raise ContractError("Explicit child required")
        members = [self.child]
        for role, state in (("mother", self.maternity), ("father", self.paternity)):
            parent = getattr(self, role)
            if state not in ("confirmed", "assumed", "unknown"):
                raise ContractError("Explicit parentage state required")
            if parent is None and state != "unknown":
                raise ContractError("Unidentified parent cannot have known parentage")
            if parent is not None:
                if not isinstance(parent, FamilyMember) or parent.family_id != self.child.family_id:
                    raise ContractError("Family association mismatch")
                members.append(parent)
        if len({m.sample_id for m in members}) != len(members):
            raise ContractError("Child and parents must be distinct individuals")
        for name in ("method", "reviewer_id"):
            if getattr(self, name) is not None:
                text(getattr(self, name), name)
        if type(self.rationale) is not str:
            raise ContractError("Rationale must be text")
        if "confirmed" in (self.maternity, self.paternity):
            if self.method is None or self.reviewer_id is None:
                raise ContractError("Confirmed parentage requires a reviewed method")
            text(self.rationale, "rationale")
        object.__setattr__(self, "source_ids", sources(self.source_ids))

    @property
    def relationship(self) -> str:
        states = (self.maternity, self.paternity)
        return "unknown" if "unknown" in states else "confirmed" if states == ("confirmed", "confirmed") else "assumed"


@dataclass(frozen=True)
class PhaseObservation:
    sample_id: str
    query_allele_id: str
    partner_allele_id: str
    phase: str
    method: Optional[str]
    phase_set: Optional[str]
    reviewer_id: Optional[str]
    rationale: str
    source_ids: Tuple[str, ...]

    def __post_init__(self):
        for name in ("sample_id", "query_allele_id", "partner_allele_id"):
            text(getattr(self, name), name)
        if self.query_allele_id == self.partner_allele_id:
            raise ContractError("Phase requires two distinct alleles")
        if self.phase not in ("CIS", "TRANS", "UNKNOWN"):
            raise ContractError("Explicit CIS, TRANS or UNKNOWN phase required")
        for name in ("method", "phase_set", "reviewer_id"):
            if getattr(self, name) is not None:
                text(getattr(self, name), name)
        if type(self.rationale) is not str:
            raise ContractError("Rationale must be text")
        if self.phase != "UNKNOWN":
            if self.method is None or self.reviewer_id is None:
                raise ContractError("Known phase requires a reviewed method, not just two calls")
            text(self.rationale, "rationale")
        object.__setattr__(self, "source_ids", sources(self.source_ids))
