"""Bounded candidate construction and uncalibrated genotype compatibility."""

from itertools import combinations
from typing import Optional, Tuple

from ..errors import ContractError
from ..inheritance.inference import _check_call, propose_phase
from ..models import Allele, InterpretationContext, ReferenceIdentity, SampleObservation, strings, text
from ..qc import QCResult, QCStatus
from ..serialization import canonical_json, primitive, stable_id
from ..storage.records import Interpretation
from . import Candidate, RankComponent

VERSION = "candidate-inheritance-v1"
MAX_CANDIDATES = 10000
AUTOSOMES = {str(i) for i in range(1, 23)} | {"chr" + str(i) for i in range(1, 23)}


def construct_candidates(repository, request: dict) -> tuple:
    """Return rank-compatible candidates plus an auditable construction trace."""
    fields = {"version", "sample_id", "interpretation_ids", "calls", "overlaps_classification"}
    if type(request) is not dict or set(request) != fields or request["version"] != VERSION:
        raise ContractError("Explicit versioned candidate construction request required")
    text(request["sample_id"], "sample_id")
    if type(request["overlaps_classification"]) is not bool:
        raise ContractError("Explicit classification overlap flag required")
    ids = strings(request["interpretation_ids"], "interpretation_ids")
    if not 1 <= len(ids) <= MAX_CANDIDATES or len(set(ids)) != len(ids):
        raise ContractError("Bounded unique interpretations required")
    if type(request["calls"]) is not dict or not set(request["calls"]) <= set(ids):
        raise ContractError("Unused or malformed call controls")
    records, scopes, contexts, groups = {}, set(), set(), {}
    for key in sorted(ids):
        interpretation = Interpretation(**repository.get(key))
        context = InterpretationContext(**repository.get(interpretation.context_id))
        if context.scope_kind != "case" or context.context_id in contexts:
            raise ContractError("One revision per case context required")
        contexts.add(context.context_id)
        scopes.add(context.scope_id)
        raw = dict(repository.get(context.allele_id))
        raw["reference"] = ReferenceIdentity(**raw["reference"])
        allele = Allele(**raw)
        call = request["calls"].get(key)
        observation = qc = None
        if call is not None:
            if type(call) is not dict or set(call) != {"observation", "qc"}:
                raise ContractError("Explicit observation and QC required")
            observation = SampleObservation(**call["observation"])
            values = dict(call["qc"])
            values["status"] = QCStatus(values["status"])
            qc = QCResult(**values)
            _check_call(allele, observation, qc)
            if observation.sample_id != request["sample_id"]:
                raise ContractError("Candidate sample association mismatch")
        elif key in request["calls"]:
            raise ContractError("Omit missing calls rather than supply null")
        records[key] = (context, allele, observation, qc)
        if context.inheritance == "AR":
            group = tuple(getattr(context, f) for f in
                          ("gene", "disease", "transcript", "transcript_version", "mechanism"))
            group += (canonical_json(allele.reference), allele.contig)
            groups.setdefault(group, []).append(key)
    if len(scopes) != 1:
        raise ContractError("Construct candidates for one case at a time")
    # Preflight the upper bound before creating quadratic pair output.
    total = len(ids) + sum(len(g) * (len(g) - 1) // 2 for g in groups.values())
    if total > MAX_CANDIDATES:
        raise ContractError("Candidate expansion exceeds limit; no partial output produced")
    memberships = [(key,) for key in sorted(ids)]
    for group in groups.values():
        memberships.extend(pair for pair in combinations(group, 2)
                           if _sequence_key(records[pair[0]][1]) != _sequence_key(records[pair[1]][1]))
    candidates, traces = [], {}
    for members in sorted(memberships):
        items = [records[key] for key in members]
        value, reason, phase, phase_trace = _score(items)
        sources = tuple(sorted({source for _, _, obs, qc in items if obs is not None
                                for source in (obs.source_record_id, obs.observation_id, qc.result_id)}))
        identity = stable_id(VERSION, {"interpretation_ids": members, "sample_id": request["sample_id"]})
        candidate = Candidate(identity, members, (RankComponent(
            "inheritance", value, VERSION, sources, request["overlaps_classification"]),), phase)
        candidates.append(primitive(candidate))
        traces[identity] = {"reason": reason, "phase_proposal": phase_trace,
                            "review": "PENDING", "evidence_eligibility": "PENDING"}
    return candidates, {"version": VERSION, "input_count": len(ids), "singleton_count": len(ids),
                        "pair_count": len(candidates) - len(ids), "output_count": len(candidates),
                        "scientific_validation": "NOT_ESTABLISHED", "candidates": traces}


def _sequence_key(allele: Allele) -> tuple:
    return (allele.contig, allele.position, allele.ref, allele.alt)


def _score(items) -> Tuple[Optional[int], str, str, Optional[dict]]:
    phase = "NOT_APPLICABLE" if len(items) == 1 else "UNKNOWN"
    if any(c.inheritance not in ("AD", "AR") or a.contig not in AUTOSOMES for c, a, _, _ in items):
        return None, "UNSUPPORTED_INHERITANCE_OR_CONTIG", phase, None
    if any(qc is None or qc.status != QCStatus.ELIGIBLE for _, _, _, qc in items):
        return None, "MISSING_OR_INELIGIBLE_CALL", phase, None
    copies = [qc.filtered_genotype.count(qc.alternate_index) for _, _, _, qc in items]
    if 0 in copies:
        return 0, "QUERY_ALLELE_ABSENT", phase, None
    if len(items) == 1:
        if items[0][0].inheritance == "AD" or copies[0] == 2:
            return 10000, "GENOTYPE_COMPATIBLE", phase, None
        return None, "AR_SINGLE_HETEROZYGOTE_UNRESOLVED", phase, None
    if copies != [1, 1]:
        return None, "PAIR_REQUIRES_TWO_HETEROZYGOUS_CALLS", phase, None
    (_, a, oa, qa), (_, b, ob, qb) = items
    proposal = propose_phase(a, b, oa, ob, qa, qb)
    phase = proposal["proposed_phase"]
    return ({"TRANS": 10000, "CIS": 0, "UNKNOWN": None}[phase],
            "PAIR_PHASE_" + phase, phase, primitive(proposal))
