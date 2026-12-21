"""C10: retained observation proposals and explicit, unapplied fact review."""
from collections.abc import Mapping
from datetime import date
import hashlib
import json

from . import code_digest
from . import observation_intake
from ..case_criteria.family import phase_fact, phenotype_fact
from ..errors import ContractError
from ..inheritance.family import FamilyMember, PhaseObservation, optional_bool
from ..inheritance.inference import assemble_pedigree, propose_phase, summarize_segregation
from ..models import Allele, EvidenceFact, InterpretationContext, ReferenceIdentity, SampleObservation, SourceRecord, text
from ..phenotype import PhenotypeObservation
from ..phenotype.review import PhenotypeReview
from ..qc import QCResult, QCStatus
from ..serialization import canonical_json, primitive, stable_id
from ..storage import IntegrityError
from ..storage.streams import definition

PROPOSAL = "family-observation-proposal-v1"
REVIEW = "family-observation-review-v1"
KINDS = ("PEDIGREE", "SEGREGATION", "PHASE", "PHENOTYPE")


def _exact(value, keys):
    if not isinstance(value, Mapping) or set(value) != set(keys):
        raise ContractError("Exact family workflow fields required")


def _bounded(values, maximum=1000):
    if type(values) not in (list, tuple) or len(values) > maximum:
        raise ContractError("Bounded family workflow list required")


def _source(repo, key):
    source = SourceRecord(**repo.get(key))
    if source.record_id != key:
        raise IntegrityError("Source identity mismatch")
    return source


def _allele(repo, key):
    value = dict(repo.get(key))
    value["reference"] = ReferenceIdentity(**value["reference"])
    allele = Allele(**value)
    if allele.allele_id != key:
        raise IntegrityError("Allele identity mismatch")
    return allele


def _inputs(repo, request):
    _exact(request, ("version", "kind", "context_id", "receipts", "qc_ids"))
    if request["version"] != PROPOSAL or request["kind"] not in KINDS:
        raise ContractError("Explicit supported family proposal version and kind required")
    _bounded(request["receipts"])
    _bounded(request["qc_ids"], 200)
    if not request["receipts"] or len(set(request["qc_ids"])) != len(request["qc_ids"]):
        raise ContractError("Nonempty receipts and unique QC IDs required")
    context = InterpretationContext(**repo.get(request["context_id"]))
    if context.context_id != request["context_id"]:
        raise IntegrityError("Context identity mismatch")
    scope = "family" if request["kind"] in ("PEDIGREE", "SEGREGATION") else "case"
    if context.scope_kind != scope:
        raise ContractError("Family proposal context scope mismatch")
    verified, selected, seen = set(), [], set()
    for binding in request["receipts"]:
        _exact(binding, ("stream_id", "ordinal"))
        key, index = binding["stream_id"], binding["ordinal"]
        text(key, "stream_id")
        if type(index) is not int or index < 0 or (key, index) in seen:
            raise ContractError("Unique explicit receipt ordinals required")
        seen.add((key, index))
        if key not in verified:
            observation_intake.replay(repo, key)
            verified.add(key)
        rows = observation_intake.records(repo, key, index, 1)["rows"]
        if not rows or rows[0]["ordinal"] != index:
            raise ContractError("Selected receipt unavailable")
        row = rows[0]
        if row["receipt"]["disposition"] != "ACCEPTED_FOR_REVIEW":
            raise ContractError("Rejected receipt cannot become a family observation")
        selected.append(dict(binding=primitive(binding), source_id=row["registered_source_id"],
            kind=definition(repo, key)["manifest"]["kind"],
            observation=primitive(row["receipt"]["observation"])))
    selected.sort(key=lambda r: (r["binding"]["stream_id"], r["binding"]["ordinal"]))
    return context, selected


def _calls(repo, request, selected, context, members):
    calls = [r for r in selected if r["kind"] == "calls"]
    results, observations, used, sources = [], [], set(), set()
    for key in request["qc_ids"]:
        report = repo.qc_report(key)
        raw = dict(report["result"])
        raw["status"] = QCStatus(raw["status"])
        qc = QCResult(**raw)
        observation = SampleObservation(**repo.get(qc.observation_id))
        source = _source(repo, observation.source_record_id)
        parent = source.original.get("c09_source_id", source.record_id)
        candidates = [r for r in calls if r["source_id"] == parent]
        if len(candidates) != 1:
            raise ContractError("QC must bind one selected C09 call receipt")
        row = candidates[0]
        supplied = row["observation"]
        retained_source = _source(repo, row["source_id"])
        if source.artifact_sha256 != retained_source.artifact_sha256 or source.locator != retained_source.locator:
            raise ContractError("Derived ALT source differs from C09 receipt")
        allele = _allele(repo, observation.allele_id)
        index = qc.alternate_index
        if (not 1 <= index <= len(supplied["alts"]) or
                (allele.reference.assembly, allele.contig, allele.position, allele.ref, allele.alt) !=
                (supplied["assembly"], supplied["contig"], supplied["position"], supplied["ref"], supplied["alts"][index - 1])
                or observation.sample_id != supplied["sample_id"] or observation.assay_id != supplied["assay_id"]
                or observation.genotype != tuple(supplied["allele_indices"])):
            raise ContractError("Call sample/assay/build/allele/ALT/genotype association mismatch")
        if request["kind"] == "SEGREGATION":
            if (observation.sample_id not in members or observation.family_id != context.scope_id
                    or observation.allele_id != context.allele_id):
                raise ContractError("Segregation family/query association mismatch")
        else:
            if observation.sample_id != context.scope_id:
                raise ContractError("Phase sample differs from context")
            if observation.measurements.get("phased") is True and "|" not in supplied["genotype"]:
                raise ContractError("Unphased input cannot be relabeled as phased")
        results.append(qc)
        observations.append(observation)
        used.add(row["source_id"])
        sources.add(source.record_id)
    if request["kind"] == "PHASE" and used != {r["source_id"] for r in calls}:
        raise ContractError("Every selected phase receipt must bind QC")
    return results, observations, sources


def compute(repo, request: dict) -> dict:
    """Read-only recomputation of a selected, not implicitly whole-cohort, roster."""
    context, selected = _inputs(repo, request)
    kind = request["kind"]
    allowed = {"PEDIGREE": {"pedigree"}, "SEGREGATION": {"pedigree", "calls"},
               "PHASE": {"calls"}, "PHENOTYPE": {"phenotype"}}[kind]
    if any(r["kind"] not in allowed for r in selected):
        raise ContractError("Receipt kind does not match requested family proposal")
    sources = {r["source_id"] for r in selected}
    if kind in ("PEDIGREE", "PHENOTYPE") and request["qc_ids"]:
        raise ContractError("QC IDs not applicable to this proposal")
    if kind in ("PEDIGREE", "SEGREGATION"):
        rows = [dict(r["observation"], source_ids=[r["source_id"]]) for r in selected if r["kind"] == "pedigree"]
        if not rows or any(r["family_id"] != context.scope_id for r in rows):
            raise ContractError("Exact family pedigree roster required")
        pedigree = primitive(assemble_pedigree(rows))
        members = [FamilyMember(**r["child"]) for r in pedigree["relationships"]]
        if kind == "PEDIGREE":
            output = pedigree
        else:
            qc, _, extra = _calls(repo, request, selected, context, {m.sample_id for m in members})
            sources.update(extra)
            # Unbound/no-query calls remain retained but never establish absence.
            for row in selected:
                if row["kind"] == "calls" and row["observation"]["sample_id"] not in {m.sample_id for m in members}:
                    raise ContractError("Call outside the selected family roster")
            output = dict(primitive(summarize_segregation(context, members, qc)), pedigree=pedigree)
    elif kind == "PHENOTYPE":
        observations = [dict(r["observation"], source_ids=[r["source_id"]]) for r in selected]
        if any(o["subject_id"] != context.scope_id for o in observations):
            raise ContractError("Phenotype subject differs from context")
        output = dict(observations=observations, category="unknown")
    else:
        qc, observations, extra = _calls(repo, request, selected, context, set())
        if len(qc) != 2 or qc[0].allele_id != context.allele_id or observations[0].family_id != observations[1].family_id:
            raise ContractError("Two same-family phase calls, query first, required")
        sources.update(extra)
        output = primitive(propose_phase(_allele(repo, qc[0].allele_id), _allele(repo, qc[1].allele_id),
                                         observations[0], observations[1], qc[0], qc[1]))
    return dict(version=PROPOSAL, implementation_sha256=code_digest(), request=primitive(request),
                context=primitive(context), selected=selected, source_ids=sorted(sources), output=output,
                status="REVIEW_REQUIRED", applied_strength="NONE", classification=None)


def propose(repo, request: dict) -> dict:
    with repo.atomic():
        result = compute(repo, request)
        sha = repo.add_artifact(canonical_json(result).encode("utf-8"))
    return dict(proposal_sha256=sha, status="REVIEW_REQUIRED", selected_records=len(result["selected"]),
                applied_strength="NONE")


def proposal(repo, sha: str) -> dict:
    stored = json.loads(repo.artifact(sha))
    if stored.get("version") != PROPOSAL or stored.get("implementation_sha256") != code_digest():
        raise ContractError("Changed or unsupported family proposal implementation")
    actual = compute(repo, stored["request"])
    if canonical_json(actual) != canonical_json(stored):
        raise IntegrityError("Family proposal failed retained recomputation")
    return actual


def _review_facts(repo, request, value, review_source):
    context = InterpretationContext(**value["context"])
    ids = tuple(sorted(set(value["source_ids"] + request["source_ids"] + [review_source.record_id])))
    kind, output = value["request"]["kind"], value["output"]
    interpretation = request["interpretation"]
    if kind in ("PEDIGREE", "SEGREGATION"):
        if interpretation is not None:
            raise ContractError("Descriptive family review cannot supply inferred scientific conclusions")
        payload = dict(kind="reviewed-family-observations-v1", value=output,
                       proposal_sha256=request["proposal_sha256"], review_source_id=review_source.record_id,
                       review="ACCEPTED_DESCRIPTIVE_ONLY", criterion_eligibility="NOT_EVALUATED")
        return [EvidenceFact(stable_id("reviewed-family-observations-v1", [context.context_id, ids, payload]),
                             context.context_id, ids, payload)]
    if kind == "PHENOTYPE":
        _exact(interpretation, ("category", "independent_of_query", "confounders_reviewed"))
        observations = tuple(PhenotypeObservation(**o) for o in output["observations"])
        if interpretation["category"] != "unknown" and any(o.present is None for o in observations):
            raise ContractError("Unknown observations require reconciliation before known specificity")
        review = PhenotypeReview(context.context_id, context.scope_id, observations,
            reviewer_id=request["reviewer_id"], rationale=request["rationale"], source_ids=ids, **interpretation)
        return [phenotype_fact(repo, context, review)]
    _exact(interpretation, ("phase", "method"))
    if interpretation["phase"] != output["proposed_phase"]:
        raise ContractError("Review cannot override an unresolved or different phase proposal")
    phase = PhaseObservation(context.scope_id, output["query_allele_id"], output["partner_allele_id"],
        interpretation["phase"], interpretation["method"], output["calls"][0]["measurements"].get("phase_set"),
        request["reviewer_id"], request["rationale"], ids)
    return [phase_fact(repo, context, phase)]


def _decision(repo, request, depth=0):
    if depth >= 32:
        raise ContractError("Family review revision chain exceeds limit")
    _exact(request, ("version", "proposal_sha256", "decision", "reviewer_id", "reviewed_on", "rationale",
                     "source_ids", "roster_complete", "interpretation", "previous_review_sha256"))
    if request["version"] != REVIEW or request["decision"] not in ("ACCEPT", "DEFER", "REJECT"):
        raise ContractError("Explicit family review decision required")
    for name in ("reviewer_id", "rationale", "reviewed_on"):
        text(request[name], name)
    if date.fromisoformat(request["reviewed_on"]).isoformat() != request["reviewed_on"]:
        raise ContractError("Canonical review date required")
    optional_bool(request["roster_complete"], "roster completeness")
    _bounded(request["source_ids"], 100)
    if not request["source_ids"] or len(set(request["source_ids"])) != len(request["source_ids"]):
        raise ContractError("Distinct retained review sources required")
    for key in request["source_ids"]:
        _source(repo, key)
    value = proposal(repo, request["proposal_sha256"])
    previous = request["previous_review_sha256"]
    if previous is not None:
        old = json.loads(repo.artifact(previous))
        if old.get("version") != REVIEW or old["request"]["proposal_sha256"] != request["proposal_sha256"]:
            raise ContractError("Review revision must retain the exact proposal")
        replay_review(repo, previous, depth + 1)
    if request["decision"] == "ACCEPT" and request["roster_complete"] is not True:
        raise ContractError("Acceptance requires explicit selected-roster completeness review")
    if request["decision"] != "ACCEPT" and request["interpretation"] is not None:
        raise ContractError("Nonaccepted review cannot supply a scientific interpretation")
    body = canonical_json(dict(version=REVIEW, request=request, implementation_sha256=code_digest())).encode("utf-8")
    source = SourceRecord(hashlib.sha256(body).hexdigest(), "family-review:" + request["proposal_sha256"], 1,
                          dict(kind=REVIEW, meaning="REVIEW_RECORD_NOT_GENOMIC_ALT"))
    return value, body, source


def review(repo, request: dict) -> dict:
    with repo.atomic():
        value, body, source = _decision(repo, request)
        repo.add_artifact(body)
        repo.put(source)
        facts = _review_facts(repo, request, value, source) if request["decision"] == "ACCEPT" else []
        ids = [repo.put(fact) for fact in facts]
        result = dict(version=REVIEW, request=primitive(request), implementation_sha256=code_digest(),
                      review_source_id=source.record_id, fact_ids=ids, applied_strength="NONE",
                      classification=None, criterion_eligibility="NOT_EVALUATED")
        sha = repo.add_artifact(canonical_json(result).encode("utf-8"))
    return dict(review_sha256=sha, decision=request["decision"], fact_ids=ids, applied_strength="NONE")


def replay_review(repo, sha: str, depth=0) -> dict:
    stored = json.loads(repo.artifact(sha))
    if stored.get("version") != REVIEW or stored.get("implementation_sha256") != code_digest():
        raise ContractError("Changed or unsupported family review implementation")
    value, body, source = _decision(repo, stored["request"], depth)
    if repo.artifact(source.artifact_sha256) != body or canonical_json(repo.get(source.record_id)) != canonical_json(source):
        raise IntegrityError("Review source changed")
    facts = _review_facts(repo, stored["request"], value, source) if stored["request"]["decision"] == "ACCEPT" else []
    expected = dict(version=REVIEW, request=stored["request"], implementation_sha256=code_digest(),
                    review_source_id=source.record_id, fact_ids=[f.event_id for f in facts],
                    applied_strength="NONE", classification=None, criterion_eligibility="NOT_EVALUATED")
    if canonical_json(expected) != canonical_json(stored):
        raise IntegrityError("Review result changed")
    for fact in facts:
        if canonical_json(repo.get(fact.event_id)) != canonical_json(fact):
            raise IntegrityError("Reviewed fact changed")
    return dict(review_sha256=sha, status="MATCH", decision=stored["request"]["decision"],
                fact_ids=stored["fact_ids"], applied_strength="NONE")
