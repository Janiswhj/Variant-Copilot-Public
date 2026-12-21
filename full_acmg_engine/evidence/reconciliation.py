"""Source-backed observation identity and dependency reconciliation, not scoring."""
from dataclasses import dataclass
from itertools import combinations, product
from typing import Tuple

from ..errors import ContractError
from ..models import (AssessmentState, CriterionAssessment, EvidenceFact,
                      InterpretationContext, SourceRecord, strings, text)
from ..serialization import canonical_json, freeze, primitive, stable_id

VERSION = "evidence-reconciliation-v1"
LIMITS = dict(assessments=128, observations=128, bindings=2048, relations=8128)
RELATIONS = frozenset(("SAME_OBSERVATION", "DEPENDENT", "INDEPENDENT", "UNKNOWN"))


@dataclass(frozen=True)
class ObservationIdentity:
    namespace: str
    key: str
    allele_id: str
    scope_kind: str
    scope_id: str
    source_ids: Tuple[str, ...]
    assertion_source_ids: Tuple[str, ...]
    rationale: str

    def __post_init__(self):
        for name in ("namespace", "key", "allele_id", "scope_kind", "scope_id", "rationale"):
            text(getattr(self, name), name)
        if self.scope_kind not in ("case", "family", "cohort"):
            raise ContractError("Explicit biological observation scope required")
        for name in ("source_ids", "assertion_source_ids"):
            values = strings(getattr(self, name), name)
            if not values or len(values) > 128:
                raise ContractError("Bounded identity source links required")
            object.__setattr__(self, name, tuple(sorted(values)))

    @property
    def observation_id(self) -> str:
        return stable_id("curated-observation-identity-v1", self)


def _exact(value, fields):
    if type(value) is not dict or set(value) != set(fields):
        raise ContractError("Unknown or missing reconciliation fields")


def reconcile(repository, context: InterpretationContext, assessments: tuple,
              active_ids: tuple, document: dict):
    """Resolve one complete context snapshot; no identity/approval crosses contexts.

    SAME_OBSERVATION is transitive. Dependence and independence are not. All
    observation pairs supporting two active assessments must be independent.
    """
    _exact(document, ("version", "context_id", "observations", "bindings", "relations"))
    if document["version"] != VERSION or document["context_id"] != context.context_id:
        raise ContractError("Reconciliation version or target context mismatch")
    if (type(assessments) is not tuple or len(assessments) > LIMITS["assessments"]
            or any(not isinstance(a, CriterionAssessment) or a.context_id != context.context_id for a in assessments)):
        raise ContractError("Bounded context-local assessments required")
    index = {a.assessment_id: a for a in assessments}
    if len(index) != len(assessments):
        raise ContractError("Duplicate reconciliation assessment")
    active = set(strings(active_ids, "active assessments"))
    if not active <= set(index) or any(index[key].state != AssessmentState.MET for key in active):
        raise ContractError("Only explicit MET heads can be active")
    for name, kind in (("observations", dict), ("bindings", list), ("relations", list)):
        if type(document[name]) is not kind or len(document[name]) > LIMITS[name]:
            raise ContractError("Reconciliation collection exceeds its declared limit")
    if len(canonical_json(document).encode("utf-8")) > 1024 * 1024:
        raise ContractError("Reconciliation exceeds byte limit")
    sources = set()
    def source(key):
        if key not in sources:
            record = SourceRecord(**repository.get(key))
            if record.record_id != key:
                raise ContractError("Identity assertion source is not a source record")
            repository.artifact(record.artifact_sha256)
            sources.add(key)
    observations = {}
    available_sources = {s for a in assessments for s in a.source_ids}
    for key, raw in document["observations"].items():
        _exact(raw, ObservationIdentity.__dataclass_fields__)
        identity = ObservationIdentity(**raw)
        if identity.observation_id != key or identity.allele_id != context.allele_id:
            raise ContractError("Observation identity or allele mismatch")
        if not set(identity.source_ids) <= available_sources:
            raise ContractError("Observation cites an unbound evidence source")
        for ref in identity.source_ids + identity.assertion_source_ids:
            source(ref)
        observations[key] = identity
    expected = {(a.assessment_id, fact) for a in assessments for fact in a.fact_ids}
    bindings, seen, used = {key: set() for key in index}, set(), set()
    normalized_bindings = []
    for binding in document["bindings"]:
        _exact(binding, ("assessment_id", "fact_id", "observation_ids", "rationale"))
        text(binding["rationale"], "binding rationale")
        pair = (binding["assessment_id"], binding["fact_id"])
        if pair not in expected or pair in seen:
            raise ContractError("Duplicate, foreign or unbound assessment fact")
        seen.add(pair)
        ids = strings(binding["observation_ids"], "observation binding")
        if not ids or not set(ids) <= set(observations):
            raise ContractError("Every fact requires retained observation identities")
        fact = EvidenceFact(**repository.get(binding["fact_id"]))
        if fact.context_id != context.context_id:
            raise ContractError("Cross-context fact binding")
        if not set(fact.source_ids) <= set(index[pair[0]].source_ids):
            raise ContractError("Assessment omits bound fact provenance")
        linked = set()
        for key in ids:
            if not set(observations[key].source_ids) & set(fact.source_ids):
                raise ContractError("Observation binding has no fact source support")
            linked.update(observations[key].source_ids)
        if not set(fact.source_ids) <= linked:
            raise ContractError("Observation bindings omit fact source provenance")
        bindings[pair[0]].update(ids)
        used.update(ids)
        normalized_bindings.append(dict(binding, observation_ids=sorted(ids)))
    if seen != expected or used != set(observations):
        raise ContractError("Incomplete fact accounting or unused observation identities")
    relations, seen = [], set()
    for assertion in document["relations"]:
        _exact(assertion, ("left", "right", "relation", "source_ids", "rationale"))
        text(assertion["rationale"], "dependency rationale")
        pair = tuple(sorted((assertion["left"], assertion["right"])))
        if pair[0] == pair[1] or not set(pair) <= set(observations) or assertion["relation"] not in RELATIONS:
            raise ContractError("Invalid dependency endpoints or relation")
        refs = strings(assertion["source_ids"], "dependency sources")
        if not refs or len(refs) > 128:
            raise ContractError("Bounded dependency assertion sources required")
        for key in refs:
            source(key)
        value = dict(assertion, left=pair[0], right=pair[1], source_ids=sorted(refs))
        signature = canonical_json(value)
        if signature in seen:
            raise ContractError("Duplicate dependency assertion")
        seen.add(signature)
        relations.append(value)

    parent = {key: key for key in observations}
    def root(key):
        while parent[key] != key:
            key = parent[key]
        return key
    conflicts = set()
    def same(left, right):
        a, b = observations[left], observations[right]
        if (a.allele_id, a.scope_kind, a.scope_id) != (b.allele_id, b.scope_kind, b.scope_id):
            conflicts.update((left, right))
            return
        first, second = sorted((root(left), root(right)))
        parent[second] = first
    declared = {}
    for key, identity in sorted(observations.items()):
        name = (identity.namespace, identity.key)
        if name in declared:
            same(declared[name], key)
        else:
            declared[name] = key
    for assertion in relations:
        if assertion["relation"] == "SAME_OBSERVATION":
            same(assertion["left"], assertion["right"])
    grouped = {}
    for assertion in relations:
        left, right = root(assertion["left"]), root(assertion["right"])
        if left == right:
            if assertion["relation"] == "INDEPENDENT":
                conflicts.add(left)
            continue
        grouped.setdefault(tuple(sorted((left, right))), set()).add(assertion["relation"])
    conflict_roots = {root(key) for key in conflicts}
    for pair, values in grouped.items():
        if {"INDEPENDENT", "DEPENDENT"} <= values:
            conflict_roots.update(pair)
    blocked = {key: set() for key in active}
    for key in active:
        if {root(i) for i in bindings[key]} & conflict_roots:
            blocked[key].add("IDENTITY_RELATION_CONFLICT")
    pairs = []
    for left, right in combinations(sorted(active), 2):
        outcomes = set()
        if not bindings[left] or not bindings[right]:
            outcomes.add("UNKNOWN")
        for a, b in product(bindings[left], bindings[right]):
            a, b = root(a), root(b)
            if a in conflict_roots or b in conflict_roots:
                outcomes.add("CONFLICT")
            elif a == b:
                outcomes.add("SAME_OBSERVATION")
            else:
                values = grouped.get(tuple(sorted((a, b))), {"UNKNOWN"})
                outcomes.add("INDEPENDENT" if values == {"INDEPENDENT"} else
                             "DEPENDENT" if values == {"DEPENDENT"} else "UNKNOWN")
        relation = next(r for r in ("CONFLICT", "SAME_OBSERVATION", "DEPENDENT", "UNKNOWN", "INDEPENDENT") if r in outcomes)
        pairs.append(dict(left=left, right=right, relation=relation))
        if relation != "INDEPENDENT":
            for key in (left, right):
                blocked[key].add("OBSERVATIONS_" + relation)
    normalized = dict(version=VERSION, context_id=context.context_id,
        observations={key: primitive(observations[key]) for key in sorted(observations)},
        bindings=sorted(normalized_bindings, key=canonical_json), relations=sorted(relations, key=canonical_json))
    return freeze(dict(version=VERSION, reconciliation_id=stable_id(VERSION,
        [context, sorted(assessments, key=lambda a: a.assessment_id), sorted(active), normalized]),
        limits=LIMITS, observation_count=len(observations), identity_group_count=len({root(i) for i in observations}),
        binding_count=len(normalized_bindings), relation_count=len(relations), pairs=pairs,
        blocked={key: sorted(reasons) for key, reasons in sorted(blocked.items()) if reasons}))
