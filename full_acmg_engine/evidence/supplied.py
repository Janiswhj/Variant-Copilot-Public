"""Explicit prepared-evidence adapter; no scientific criterion inference."""
from dataclasses import replace

from ..errors import ContractError
from ..models import (AssessmentState, CriterionAssessment, EvidenceFact, InterpretationContext,
                      SourceRecord, STANDARD_CODES, Strength, ReviewStatus, text)
from ..policies import PolicyRegistry
from ..serialization import stable_id
from . import review

VERSION = "supplied-assessments-v1"
STRENGTHS = {"Very Strong": Strength.VERY_STRONG, "Strong": Strength.STRONG,
             "Moderate": Strength.MODERATE, "Supporting": Strength.SUPPORTING,
             "Stand-alone": Strength.STAND_ALONE}


def adapt_supplied(context: InterpretationContext, source: SourceRecord, control: SourceRecord,
                   profiles, selected, fact_groups, decisions):
    """Return facts, original proposals and review heads, without writing.

    Missing selected-profile codes are NOT_EVALUATED. MET requires an explicit
    supplied strength. Unspecified fact groups share one row-level fact, so the
    gate cannot accidentally count correlated evidence independently.
    """
    if not isinstance(context, InterpretationContext) or not isinstance(source, SourceRecord) or not isinstance(control, SourceRecord):
        raise ContractError("Typed context and source records required")
    if type(fact_groups) is not dict or type(decisions) is not dict:
        raise ContractError("Explicit fact groups and review decisions required")
    states = dict(source.original["evidence_states"])
    weights = dict(source.original["supplied_weights"])
    if "PM2_Supporting" in states:
        if "PM2" in states or "PM2" in weights:
            raise ContractError("Duplicate PM2 alias/canonical evidence")
        states["PM2"] = states.pop("PM2_Supporting")
        alias_weight = weights.pop("PM2_Supporting", "Supporting")
        if alias_weight != "Supporting":
            raise ContractError("PM2_Supporting alias contradicts strength")
        weights["PM2"] = "Supporting"
    if set(states) - STANDARD_CODES or set(weights) - set(states):
        raise ContractError("Unknown supplied criterion or weight without assessment")
    registry = PolicyRegistry(tuple(profiles))
    codes = set(states) | {c for p in profiles for c in p.strengths}
    if set(fact_groups) - codes or set(decisions) - codes:
        raise ContractError("Decision or fact group references an unknown criterion")
    for group in fact_groups.values():
        text(group, "fact group")
    grouped = {}
    for code in sorted(codes):
        grouped.setdefault(fact_groups.get(code, "unspecified-shared-row"), []).append(code)
    facts, by_code = [], {}
    for group, members in sorted(grouped.items()):
        observations = {"adapter_version": VERSION, "group": group, "criteria": members,
                        "states": {c: states.get(c, "NOT_EVALUATED") for c in members}}
        fact = EvidenceFact(stable_id("supplied-fact-v1", [context.context_id, source.record_id,
                            control.record_id, observations]), context.context_id,
                            (source.record_id, control.record_id), observations)
        facts.append(fact)
        by_code.update({c: fact for c in members})
    proposals, heads = [], []
    for code in sorted(codes):
        profile = registry.resolve(selected, code, context)
        state = AssessmentState(states.get(code, "NOT_EVALUATED"))
        strength = Strength.NONE
        if code in weights and weights[code] not in STRENGTHS:
            raise ContractError("Unrecognized explicit strength")
        if state == AssessmentState.MET:
            if code not in weights:
                raise ContractError("MET evidence requires an explicit strength")
            strength = STRENGTHS[weights[code]]
        fact = by_code[code]
        proposal = CriterionAssessment(
            stable_id(VERSION, [context.context_id, fact, code, state, strength, profile.ref]),
            context.context_id, code, profile.ref, state=state, proposed_strength=strength,
            fact_ids=(fact.event_id,), source_ids=fact.source_ids,
            reason_codes=("SUPPLIED_EVIDENCE",), rationale="Explicit prepared evidence; no inferred criteria.")
        head = proposal
        if code in decisions:
            decision = decisions[code]
            if type(decision) is not dict:
                raise ContractError("Structured review decision required")
            if set(decision) == {"approve", "reviewer_id", "rationale"}:
                head = review(proposal, **decision)
            elif set(decision) == {"authorization"}:
                token = decision["authorization"]
                if token not in profile.automation_authorizations:
                    raise ContractError("Automation not authorized by selected policy")
                head = replace(proposal, assessment_id=stable_id("supplied-automation-v1", [proposal, token]),
                               parent_id=proposal.assessment_id, review=ReviewStatus.NOT_REQUIRED,
                               automation_authorization=token)
            else:
                raise ContractError("Unknown review decision fields")
        proposals.append(proposal)
        heads.append(head)
    return tuple(facts), tuple(proposals), tuple(heads)
