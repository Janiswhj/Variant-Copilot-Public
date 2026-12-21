"""Ranking artifacts reference immutable interpretations, never update them."""

from ..errors import ContractError
from ..execution import code_digest
from ..models import InterpretationContext
from ..phenotype import PhenotypeObservation
from ..serialization import canonical_json, freeze
from ..storage.records import Interpretation
from . import Candidate, RankComponent, RankingProfile, rank
from .semantic import document, score_phenotype, VERSION as SEMANTIC_VERSION

VERSION = "stored-ranking-v1"


def rank_interpretations(repository, request: dict):
    original_request = request
    construction = None
    if type(request) is dict and set(request) == {"profile", "construction", "semantic"}:
        from .construction import construct_candidates
        candidates, construction = construct_candidates(repository, request["construction"])
        request = {"profile": request["profile"], "candidates": candidates, "semantic": request["semantic"]}
    if type(request) is not dict or set(request) != {"profile", "candidates", "semantic"}:
        raise ContractError("Explicit ranking request fields required")
    profile = RankingProfile(**request["profile"])
    if type(request["candidates"]) is not list or not 1 <= len(request["candidates"]) <= 10000:
        raise ContractError("Nonempty bounded ranking request required")
    if type(request["semantic"]) is not dict:
        raise ContractError("Explicit candidate-to-semantic-input map required")
    candidates, contexts_by_candidate, scores, retained = [], {}, {}, {}
    scopes, members, context_members = set(), set(), set()
    for raw in request["candidates"]:
        values = dict(raw)
        components = [RankComponent(**c) for c in values.pop("components")]
        candidate = Candidate(components=tuple(components), **values)
        identity = tuple(sorted(candidate.interpretation_ids))
        if identity in members:
            raise ContractError("Duplicate candidate interpretation membership")
        members.add(identity)
        contexts = []
        alleles = []
        for key in candidate.interpretation_ids:
            record = repository.get(key)
            interpretation = Interpretation(**record)
            context_record = repository.get(interpretation.context_id)
            context = InterpretationContext(**context_record)
            allele = repository.get(context.allele_id)
            retained.update({key: record, context.context_id: context_record, context.allele_id: allele})
            contexts.append(context)
            alleles.append(allele)
            scopes.add((context.scope_kind, context.scope_id))
        context_identity = tuple(sorted(c.context_id for c in contexts))
        if context_identity in context_members:
            raise ContractError("Multiple revisions of the same candidate context require reconciliation")
        context_members.add(context_identity)
        if len(contexts) == 2:
            first, second = contexts
            if (first.inheritance != "AR" or second.inheritance != "AR"
                    or first.allele_id == second.allele_id
                    or any(getattr(first, field) != getattr(second, field) for field in
                           ("gene", "disease", "transcript", "transcript_version", "mechanism"))
                    or alleles[0]["reference"] != alleles[1]["reference"]):
                raise ContractError("Pair requires distinct alleles in a compatible AR context/reference")
        elif candidate.phase not in ("UNKNOWN", "NOT_APPLICABLE"):
            raise ContractError("Single interpretation cannot assert inter-allele phase")
        context = contexts[0]
        semantic = request["semantic"].get(candidate.candidate_id)
        if semantic is not None:
            if type(semantic) is not dict or set(semantic) != {"model_sha256", "observations", "overlaps_classification"}:
                raise ContractError("Explicit semantic input fields required")
            if context.scope_kind != "case" or any(c.name == "phenotype" for c in components):
                raise ContractError("Semantic scoring requires case context and no duplicate phenotype component")
            observations = tuple(PhenotypeObservation(**o) for o in semantic["observations"])
            sha = semantic["model_sha256"]
            score = score_phenotype(repository.artifact(sha), sha, observations, context.scope_id, context.disease)
            scores[candidate.candidate_id] = score
            components.append(RankComponent("phenotype", score["score"], SEMANTIC_VERSION + ":" + sha,
                              tuple(sorted({sha} | {s for o in observations for s in o.source_ids})),
                              semantic["overlaps_classification"]))
            candidate = Candidate(candidate.candidate_id, candidate.interpretation_ids,
                                  tuple(components), candidate.phase)
        candidates.append(candidate)
        contexts_by_candidate[candidate.candidate_id] = tuple(c.context_id for c in contexts)
    if len(scopes) != 1:
        raise ContractError("Rank one case/scope at a time")
    if not set(request["semantic"]) <= {c.candidate_id for c in candidates}:
        raise ContractError("Unused semantic control")
    ranked = rank(candidates, profile)
    result = {"version": VERSION, "implementation_sha256": code_digest(),
              "request": original_request, "ranking": ranked, "semantic_scores": scores,
              "context_ids": contexts_by_candidate, "retained_records": retained}
    if construction is not None:
        result["construction"] = construction
    return freeze(result)


def persist_ranking(repository, request: dict) -> str:
    snapshot = rank_interpretations(repository, request)
    body = canonical_json(snapshot).encode("utf-8")
    if len(body) > 32 * 1024 * 1024:
        raise ContractError("Ranking snapshot exceeds 32 MiB")
    with repository.atomic():
        return repository.add_artifact(body)


def replay_ranking(repository, artifact_sha256: str):
    snapshot = document(repository.artifact(artifact_sha256), 32 * 1024 * 1024)
    if snapshot["version"] != VERSION or snapshot["implementation_sha256"] != code_digest():
        raise ContractError("Ranking requires corresponding code version")
    rebuilt = rank_interpretations(repository, snapshot["request"])
    if canonical_json(rebuilt) != canonical_json(snapshot):
        raise ContractError("Ranking recomputation mismatch")
    return rebuilt


def ranking_report(repository, artifact_sha256: str, include_private: bool = False):
    if type(include_private) is not bool:
        raise ContractError("Explicit privacy flag required")
    snapshot = replay_ranking(repository, artifact_sha256)
    rows = []
    for ordinal, row in enumerate(snapshot["ranking"]["rows"], 1):
        candidate = row["candidate"]
        interpretations = [snapshot["retained_records"][key] for key in candidate["interpretation_ids"]]
        output = {"record": ordinal, "score": row["score"], "phase": candidate["phase"],
                  "unknown_components": row["unknown_components"], "classification_overlap": row["classification_overlap"],
                  "project_results": [{"disposition": i["disposition"], "tier": i["tier"]} for i in interpretations]}
        if include_private:
            output["candidate"] = candidate
        if "construction" in snapshot:
            trace = snapshot["construction"]["candidates"][candidate["candidate_id"]]
            output["inheritance_construction"] = {"reason": trace["reason"], "review": trace["review"],
                                                   "evidence_eligibility": trace["evidence_eligibility"]}
        rows.append(output)
    result = {"schema_version": "ranking-report-v1", "research_only": True,
              "privacy": "local-identifiers-included" if include_private else "identifiers-omitted",
              "input_count": snapshot["ranking"]["input_count"], "output_rows": len(rows), "rows": rows,
              "validation": {"replay": "MATCH", "clinical_validity": "not_established"}}
    if include_private:
        result["ranking_artifact_sha256"] = artifact_sha256
    return freeze(result)
