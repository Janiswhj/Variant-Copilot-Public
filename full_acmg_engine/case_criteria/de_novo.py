"""Explicit prepared-event PS2/PM6 proposals, using integer quarter-points."""

from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

from ..errors import ContractError
from ..models import (AssessmentState, CriterionAssessment, EvidenceFact,
                      InterpretationContext, PolicyRef, Strength, text)
from ..policies import PolicyLevel, PolicyProfile
from ..serialization import canonical_json, stable_id


POLICY = PolicyRef("project-de-novo-review", "svi-1.1-v1")
STRENGTHS = (Strength.SUPPORTING, Strength.MODERATE, Strength.STRONG, Strength.VERY_STRONG)
POINTS = {"specific": (8, 4), "consistent": (4, 2),
          "heterogeneous": (2, 1), "inconsistent": (0, 0)}


def review_profile() -> PolicyProfile:
    """Explicit opt-in proposal profile, never an automation authorization."""
    return PolicyProfile(POLICY, PolicyLevel.SVI,
                         {"PS2": STRENGTHS, "PM6": STRENGTHS},
                         ("ClinGen-SVI-de-novo-v1.1:2021-05-05:tables-1-2",))


@dataclass(frozen=True)
class DeNovoEvent:
    fact: EvidenceFact
    family_event_id: str
    relationship: str
    phenotype: str
    proband_qc: Optional[bool]
    mother_negative_qc: Optional[bool]
    father_negative_qc: Optional[bool]
    history_reviewed: Optional[bool]
    explanations_reviewed: Optional[bool]
    independence_reviewed: Optional[bool]
    shared_mosaic_event: Optional[bool] = False
    second_allele_plp: Optional[bool] = None

    def __post_init__(self) -> None:
        if not isinstance(self.fact, EvidenceFact):
            raise ContractError("Prepared EvidenceFact required")
        text(self.family_event_id, "family_event_id")
        if self.relationship not in ("confirmed", "assumed", "unknown"):
            raise ContractError("Explicit relationship state required")
        if self.phenotype not in (*POINTS, "unknown"):
            raise ContractError("Explicit phenotype category required")
        for name in ("proband_qc", "mother_negative_qc", "father_negative_qc",
                     "history_reviewed", "explanations_reviewed", "independence_reviewed",
                     "shared_mosaic_event", "second_allele_plp"):
            if getattr(self, name) is not None and type(getattr(self, name)) is not bool:
                raise ContractError(name + " requires bool or None")


@dataclass(frozen=True)
class DeNovoResult:
    assessment: CriterionAssessment
    events: Tuple[DeNovoEvent, ...]
    raw_quarter_points: int
    capped_quarter_points: int
    included: Tuple[str, ...]
    excluded: Tuple[Tuple[str, str], ...]
    dependencies: Tuple[str, ...]


def evaluate_de_novo(context: InterpretationContext, events: Sequence[DeNovoEvent],
                     profile: Optional[PolicyProfile] = None) -> DeNovoResult:
    """Propose one aggregate; incomplete/ambiguous events block aggregate scoring.

    Callers curate shared-event identities; no relationship or QC inference is
    performed from genotypes, a trio label, or absent variant-only VCF records.
    """
    if not isinstance(context, InterpretationContext):
        raise ContractError("Explicit context required")
    if type(events) not in (list, tuple) or len(events) > 10000:
        raise ContractError("Bounded event sequence required")
    if any(not isinstance(e, DeNovoEvent) for e in events):
        raise ContractError("DeNovoEvent required")
    if profile is not None and profile != review_profile():
        raise ContractError("Unimplemented profile; never fall back from VCEP rules")
    ordered = tuple(sorted(events, key=lambda e: e.fact.event_id))
    if len({e.fact.event_id for e in ordered}) != len(ordered):
        raise ContractError("Duplicate fact IDs; consolidate source links first")
    if any(e.fact.context_id != context.context_id for e in ordered):
        raise ContractError("Cross-context de novo event")
    excluded, included, reasons = [], [], []
    groups = {}
    for event in ordered:
        groups.setdefault(event.family_event_id, []).append(event)
    raw = heterogeneous = confirmed = 0
    for group in groups.values():
        event = group[0]
        # Different statements about one biological event cannot be strongest-wins.
        signatures = {canonical_json({k: v for k, v in e.__dict__.items() if k != "fact"})
                      for e in group}
        reason = None
        if len(signatures) != 1:
            reason = "CONFLICTING_EVENT"
        elif any(getattr(event, name) is not True for name in
                 ("proband_qc", "mother_negative_qc", "father_negative_qc",
                  "history_reviewed", "explanations_reviewed", "independence_reviewed")):
            reason = "INCOMPLETE_EVENT"
        elif event.relationship == "unknown" or event.phenotype == "unknown":
            reason = "INCOMPLETE_EVENT"
        elif event.shared_mosaic_event is None:
            reason = "MOSAICISM_UNREVIEWED"
        elif event.shared_mosaic_event and event.relationship != "confirmed":
            reason = "MOSAICISM_PARENTAGE_UNCONFIRMED"
        if reason:
            reasons.append(reason)
            excluded.extend((e.fact.event_id, reason) for e in group)
            continue
        excluded.extend((e.fact.event_id, "DUPLICATE_EVENT") for e in group[1:])
        points = POINTS[event.phenotype][event.relationship == "assumed"]
        if not points:
            excluded.append((event.fact.event_id, "INCONSISTENT_PHENOTYPE"))
            continue
        included.append(event.fact.event_id)
        raw += points
        if event.phenotype == "heterogeneous":
            heterogeneous += points
        if event.relationship == "confirmed":
            confirmed += points
    capped = raw - max(0, heterogeneous - 4)
    if profile is None:
        reasons.append("MISSING_PROFILE")
    if not ordered:
        reasons.append("MISSING_EVENTS")
    if context.inheritance not in ("AD", "AR"):
        reasons.append("UNIMPLEMENTED_INHERITANCE_PROFILE")
    contributing = [e for e in ordered if e.fact.event_id in included]
    if context.inheritance == "AR" and contributing:
        partners = {e.second_allele_plp for e in contributing}
        if None in partners or len(partners) != 1:
            reasons.append("AR_PARTNER_REVIEW_REQUIRED")
    strength = Strength.NONE
    if not reasons:
        for threshold, candidate in zip((2, 4, 8, 16), STRENGTHS):
            if capped >= threshold:
                strength = candidate
        if context.inheritance == "AR" and contributing and contributing[0].second_allele_plp is False:
            levels = (Strength.NONE,) + STRENGTHS
            strength = levels[max(0, levels.index(strength) - 1)]
    state = (AssessmentState.NOT_EVALUATED if reasons else
             AssessmentState.NOT_MET if strength == Strength.NONE else AssessmentState.MET)
    codes = tuple(sorted(set(reasons))) or (
        "BELOW_THRESHOLD" if state == AssessmentState.NOT_MET else "REVIEW_REQUIRED",)
    if context.inheritance == "AR" and contributing and not reasons and contributing[0].second_allele_plp is False:
        codes += ("AR_ONE_LEVEL_DOWNGRADE",)
    criterion = "PS2" if confirmed else "PM6"
    identity = stable_id("de-novo-assessment-v1", [context, ordered, profile])
    assessment = CriterionAssessment(
        identity, context.context_id, criterion, POLICY, state=state,
        proposed_strength=strength, reason_codes=codes,
        fact_ids=tuple(e.fact.event_id for e in ordered),
        source_ids=tuple(sorted({s for e in ordered for s in e.fact.source_ids})),
        rationale="Prepared-event proposal only; review and dependency resolution required. "
                  + ", ".join(codes))
    return DeNovoResult(assessment, ordered, raw, capped, tuple(included),
                        tuple(sorted(excluded)), tuple("phenotype:" + e for e in included))
