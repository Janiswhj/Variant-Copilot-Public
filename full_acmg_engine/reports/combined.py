"""Read-only, ranking-scoped provenance graph with report-local references."""
import json

from ..errors import ContractError
from ..execution.replay import _latest, replay_execution
from ..ranking.workflow import replay_ranking
from ..serialization import freeze


def build_combined_report(repository, artifact_sha256: str, *, include_private: bool = False):
    """Link exact ranked revisions and their ancestors; never select latest heads."""
    from ..execution.case_review import case_review_report

    if type(include_private) is not bool:
        raise ContractError("Explicit privacy flag required")
    repository.check_integrity()
    snapshot = replay_ranking(repository, artifact_sha256)
    rows, references, active = [], {}, set()

    def node(kind, key, loader):
        identity = (kind, key)
        if identity in active:
            raise ContractError("Cyclic report provenance")
        if identity in references:
            return references[identity]
        if len(active) >= 64:
            raise ContractError("Combined report provenance depth exceeds limit")
        if len(rows) >= 100000:
            raise ContractError("Combined report exceeds node limit")
        reference = "r" + str(len(rows) + 1)
        references[identity] = reference
        row = dict(record=reference, kind=kind, links=[], details={})
        rows.append(row)
        active.add(identity)
        details, links = loader()
        row.update(details=details, links=list(dict.fromkeys(links)))
        if include_private:
            row["local_id"] = key
        active.remove(identity)
        return reference

    def source(key):
        def load():
            record = repository.get(key)
            repository.artifact(record["artifact_sha256"])
            return ({"retained_artifact": True, **({"source": record} if include_private else {})}, [])
        return node("source", key, load)

    def fact(key):
        def load():
            record = repository.get(key)
            return ({"fact": record} if include_private else {}, [source(s) for s in record["source_ids"]])
        return node("fact", key, load)

    def assessment(key):
        def load():
            record = repository.get(key)
            details = {f: record[f] for f in ("criterion", "state", "review", "eligibility",
                                             "proposed_strength", "applied_strength")}
            links = [fact(f) for f in record["fact_ids"]] + [source(s) for s in record["source_ids"]]
            if record["parent_id"]:
                details["parent"] = assessment(record["parent_id"])
                links.append(details["parent"])
            if include_private:
                details["assessment"] = record
            return details, links
        return node("assessment", key, load)

    def interpretation(key):
        def load():
            record = repository.get(key)
            manifest = repository.get(record["manifest_id"])
            versions = manifest["versions"]
            review_id, run_id = versions.get("case_review_id"), versions.get("execution_run_id")
            if bool(review_id) == bool(run_id) or versions.get("stage") != "interpretation":
                raise ContractError("Unsupported interpretation producer")
            review = None
            if review_id:
                review = case_review_report(repository, review_id, include_private=include_private)
                if review["interpretation_id"] != key:
                    raise ContractError("Review interpretation mismatch")
            elif replay_execution(repository, run_id)["status"] != "MATCH":
                raise ContractError("Execution replay mismatch")
            elif _latest(repository, "execution_run_id", run_id)["versions"]["interpretation_id"] != key:
                raise ContractError("Execution interpretation mismatch")
            if len(manifest["input_sha256"]) != 3:
                raise ContractError("Unsupported interpretation artifacts")
            bundle = json.loads(repository.artifact(manifest["input_sha256"][1]))
            trace = json.loads(repository.artifact(manifest["input_sha256"][2]))

            def review_node():
                inputs = [assessment(a["assessment_id"]) for a in bundle["inputs"]]
                gated = [assessment(a["assessment_id"]) for a in bundle["assessments"]]
                accepted = [assessment(a) for a in bundle["accepted"]["assessment_ids"]]
                details = dict(inputs=inputs, gated=gated, accepted=accepted)
                links = inputs + gated + accepted
                if review is not None:
                    decisions = []
                    for item in review["assessments"]:
                        original, revision = assessment(item["assessment_id"]), assessment(item["revision_id"])
                        decisions.append(dict(original=original, revision=revision,
                                              decision=item["decision"], included=item["included"]))
                        links += [original, revision]
                    details.update(decisions=decisions, blocked_requests=len(review["blocked_requests"]),
                                   synthetic_test=review["synthetic_test"], scientific_activation=False)
                    if "reconciliation" in review:
                        summary = review["reconciliation"]
                        details["reconciliation"] = {f: summary[f] for f in
                            ("observation_count", "identity_group_count", "binding_count", "relation_count")}
                        details["reconciliation"]["blocked_assessments"] = len(summary["blocked"])
                        request = json.loads(repository.artifact(manifest["input_sha256"][0]))
                        graph = request["reconciliation"]
                        source_ids = {s for o in graph["observations"].values()
                                      for s in o["source_ids"] + o["assertion_source_ids"]}
                        source_ids.update(s for relation in graph["relations"] for s in relation["source_ids"])
                        details["reconciliation_sources"] = [source(s) for s in sorted(source_ids)]
                        links += details["reconciliation_sources"]
                if include_private:
                    details.update(bundle=bundle, case_review=review)
                return details, links

            review_ref = node("review", key, review_node)
            details = dict(tier=record["tier"], disposition=record["disposition"], review=review_ref,
                           parent=None, ranked=key in ranked_ids)
            links = [review_ref]
            if record["parent_id"]:
                details["parent"] = interpretation(record["parent_id"])
                links.append(details["parent"])
            if include_private:
                details.update(interpretation=record, manifest=manifest, classification_trace=trace,
                               context=repository.get(record["context_id"]))
            return details, links
        return node("classification", key, load)

    ranked_ids = {key for row in snapshot["ranking"]["rows"] for key in row["candidate"]["interpretation_ids"]}
    for ordinal, row in enumerate(snapshot["ranking"]["rows"], 1):
        def load(row=row, ordinal=ordinal):
            candidate = row["candidate"]
            links = [interpretation(key) for key in candidate["interpretation_ids"]]
            details = dict(rank=ordinal, score=row["score"], phase=candidate["phase"],
                           unknown_components=row["unknown_components"],
                           classification_overlap=row["classification_overlap"], classifications=links)
            if include_private:
                details["candidate"] = candidate
            return details, links
        node("ranking", row["candidate"]["candidate_id"], load)
    result = dict(schema_version="combined-report-v1", research_only=True,
                  privacy="local-identifiers-included" if include_private else "identifiers-omitted",
                  scope="retained-ranking-and-interpretation-ancestors", input_count=snapshot["ranking"]["input_count"],
                  output_rows=len(rows), rows=rows,
                  validation=dict(replay="MATCH", clinical_validity="not_established"))
    if include_private:
        result["ranking_artifact_sha256"] = artifact_sha256
    return freeze(result)
