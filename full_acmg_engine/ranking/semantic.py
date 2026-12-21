"""Offline Resnik-style symmetric best-match average on a pinned prepared model."""

from fractions import Fraction
import hashlib
import heapq
import json
import re

from ..errors import ContractError
from ..models import digest, strings, text
from ..phenotype import PhenotypeObservation
from ..serialization import freeze, primitive

VERSION = "prepared-ic-bma-v1"


def document(body: bytes, limit: int = 8 * 1024 * 1024):
    if type(body) is not bytes or len(body) > limit:
        raise ContractError("Bounded JSON bytes required")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ContractError("Duplicate JSON key")
            result[key] = value
        return result
    def invalid(value):
        raise ContractError("Nonfinite JSON value")
    return json.loads(body, object_pairs_hook=pairs, parse_constant=invalid)


def score_phenotype(body: bytes, expected_sha256: str, observations, subject_id: str, disease: str):
    """No fetching, diagnostic inference, age weighting, or negation penalties."""
    digest(expected_sha256)
    if hashlib.sha256(body).hexdigest() != expected_sha256:
        raise ContractError("Phenotype model checksum mismatch")
    model = document(body)
    required = {"schema", "ontology_version", "disease_version", "ic_version",
                "source_ids", "parents", "ic", "diseases"}
    if type(model) is not dict or set(model) != required or model["schema"] != "semantic-model-v1":
        raise ContractError("Explicit prepared semantic model required")
    for key in ("ontology_version", "disease_version", "ic_version"):
        text(model[key], key)
    if not strings(model["source_ids"], "source_ids"):
        raise ContractError("Model provenance required")
    parents, ic, diseases = (model[k] for k in ("parents", "ic", "diseases"))
    if any(type(x) is not dict for x in (parents, ic, diseases)) or not 1 <= len(parents) <= 50000:
        raise ContractError("Bounded ontology mappings required")
    if set(ic) != set(parents) or len(diseases) > 50000:
        raise ContractError("Term/model coverage mismatch")
    children = {term: [] for term in parents}
    term_ids = set(parents)
    degrees = {}
    edges = 0
    for term, values in parents.items():
        if re.fullmatch(r"HP:[0-9]{7}", term) is None:
            raise ContractError("Invalid ontology term")
        values = strings(values, "parents")
        if not set(values) <= term_ids:
            raise ContractError("Dangling ontology parent")
        if type(ic[term]) is not int or not 0 <= ic[term] <= 10000:
            raise ContractError("Prepared IC must be integer 0..10000")
        degrees[term] = len(values)
        edges += len(values)
        for parent in values:
            children[parent].append(term)
    if edges > 200000:
        raise ContractError("Ontology edge limit exceeded")
    ready = [term for term, count in degrees.items() if count == 0]
    heapq.heapify(ready)
    ancestors = {}
    entries = 0
    while ready:
        term = heapq.heappop(ready)
        values = {term}
        for parent in parents[term]:
            if ic[term] < ic[parent]:
                raise ContractError("IC decreases along an ontology edge")
            values.update(ancestors[parent])
        ancestors[term] = values
        entries += len(values)
        if entries > 2000000:
            raise ContractError("Ontology closure limit exceeded")
        for child in children[term]:
            degrees[child] -= 1
            if degrees[child] == 0:
                heapq.heappush(ready, child)
    if len(ancestors) != len(parents):
        raise ContractError("Cyclic ontology")
    for name, terms in diseases.items():
        text(name, "disease")
        terms = strings(terms, "disease terms")
        if len(terms) > 1000 or not set(terms) <= term_ids:
            raise ContractError("Invalid disease annotations")
    text(subject_id, "subject_id")
    if disease not in diseases:
        raise ContractError("Disease not covered by pinned model")
    if type(observations) not in (list, tuple) or len(observations) > 1000:
        raise ContractError("Bounded phenotype observations required")
    seen = set()
    for observation in observations:
        if not isinstance(observation, PhenotypeObservation):
            raise ContractError("Typed phenotype observation required")
        if (observation.subject_id != subject_id or observation.ontology_version != model["ontology_version"]
                or observation.term_id not in parents or observation.term_id in seen):
            raise ContractError("Phenotype subject/version/term mismatch or duplicate")
        seen.add(observation.term_id)
    query = sorted(o.term_id for o in observations if o.present is True)
    target = sorted(diseases[disease])
    if len(query) * len(target) > 250000:
        raise ContractError("Semantic comparison limit exceeded")
    matches = []
    score = None
    if query and target:
        left, right = {}, {}
        for q in query:
            for t in target:
                common = ancestors[q] & ancestors[t]
                ancestor = min(common, key=lambda x: (-ic[x], x)) if common else None
                value = ic[ancestor] if ancestor else 0
                for index, term, partner in ((left, q, t), (right, t, q)):
                    row = (value, partner, ancestor)
                    if term not in index or (-value, partner) < (-index[term][0], index[term][1]):
                        index[term] = row
        average = (Fraction(sum(v[0] for v in left.values()), len(left))
                   + Fraction(sum(v[0] for v in right.values()), len(right))) / 2
        score = (2 * average.numerator + average.denominator) // (2 * average.denominator)
        for direction, index in (("query", left), ("disease", right)):
            matches.extend({"direction": direction, "term": term, "match": row[1],
                            "ancestor": row[2], "ic": row[0]} for term, row in sorted(index.items()))
    return freeze({"version": VERSION, "model_sha256": expected_sha256,
                   "subject_id": subject_id, "disease": disease, "score": score,
                   "observations": primitive(sorted(observations, key=lambda o: o.term_id)),
                   "matches": matches, "unknown_reason": None if score is not None else "NO_POSITIVE_QUERY_OR_MODEL_TERMS",
                   "limitations": ["Prepared IC scaling requires scientific review", "Negation and onset retained, not scored",
                                   "Similarity is not PP4 or a diagnostic probability"]})
