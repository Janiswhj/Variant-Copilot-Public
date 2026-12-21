"""Criterion-specific prepared-input checks; no scientific strength inference."""
from typing import Tuple

from ..errors import ContractError
from ..inheritance.family import optional_bool
from ..models import EvidenceFact, SourceRecord, digest, text

CODES = ("BS4", "PM3", "BP2", "PP4", "PS4", "BS2", "BP5")
FIELDS = {
    "BS4": ("members", "pedigree_sha256", "penetrance_reviewed", "phenocopies_reviewed", "nonsegregation_confirmed"),
    "PM3": ("phase_fact_id", "partner", "query_qc_id", "partner_qc_id", "independence_reviewed"),
    "BP2": ("phase_fact_id", "partner", "query_qc_id", "partner_qc_id", "independence_reviewed", "penetrance_reviewed"),
    "PP4": ("phenotype_fact_id", "specificity_reviewed", "overlap_reviewed"),
    "PS4": ("cases_with_variant", "case_total", "controls_with_variant", "control_total", "cohort_sha256",
            "analysis_sha256", "comparable_cohorts_reviewed", "overlap_reviewed", "ascertainment_reviewed"),
    "BS2": ("member", "ascertainment_sha256", "age_appropriate_reviewed", "penetrance_reviewed"),
    "BP5": ("alternative", "alternative_qc_id", "diagnosis_sha256", "explains_phenotype", "dual_diagnosis_reviewed"),
}


def _exact(value, keys, label):
    from collections.abc import Mapping
    if not isinstance(value, Mapping) or set(value) != set(keys):
        raise ContractError("Exact " + label + " fields required")


def _flag(value) -> bool:
    optional_bool(value, "review flag")
    return value is True


def _count(value):
    if value is not None and (type(value) is not int or not 0 <= value <= 10**9):
        raise ContractError("Bounded nonnegative integer or unknown required")
    return value


def prepare_facts(repository, context, case) -> Tuple[tuple, tuple, tuple, tuple, bool]:
    """Return retained dependencies, query QC, resources, sources and completeness.

    Missing/unreviewed values never become scientific negative findings. Positive
    assertions have conservative capability checks; NOT_MET is supplied, not inferred.
    """
    code, p = case.criterion, case.payload
    _exact(p, FIELDS[code], code)
    for key, value in p.items():
        if key.endswith("_reviewed") or key in ("nonsegregation_confirmed", "explains_phenotype"):
            optional_bool(value, key)
    source_ids, resources, query_qcs, facts = set(case.source_ids), set(), set(), {}
    positive = case.state.value == "MET"

    def artifact(sha):
        digest(sha)
        repository.artifact(sha)
        resources.add(sha)

    def source(key):
        text(key, "source ID")
        record = SourceRecord(**repository.get(key))
        if record.record_id != key:
            raise ContractError("Source identity mismatch")
        repository.artifact(record.artifact_sha256)
        source_ids.add(key)

    def fact(key, kind=None):
        text(key, "fact ID")
        f = EvidenceFact(**repository.get(key))
        if f.event_id != key or f.context_id != context.context_id:
            raise ContractError("Cross-context or mismatched fact")
        if kind is not None and f.observations.get("kind") != kind:
            raise ContractError("Unexpected prepared fact kind")
        for s in f.source_ids:
            source(s)
        facts[key] = f
        return f.observations.get("value")

    def qc(key, sample, allele, family=None):
        if key is None:
            return "UNKNOWN"
        text(key, "QC ID")
        report = repository.qc_report(key)
        observation = repository.get(report["result"]["observation_id"])
        if (observation["sample_id"] != sample or observation["allele_id"] != allele
                or (family is not None and observation["family_id"] != family)):
            raise ContractError("QC sample/family/allele mismatch")
        source(observation["source_record_id"])
        if allele == context.allele_id:
            query_qcs.add(key)
        return report["allele_presence"]["status"] if report["result"]["status"] == "ELIGIBLE" else "UNKNOWN"

    def member(raw):
        _exact(raw, ("sample_id", "family_id", "affected", "age_months", "qc_id"), "member")
        text(raw["sample_id"], "sample ID")
        text(raw["family_id"], "family ID")
        optional_bool(raw["affected"], "affected")
        _count(raw["age_months"])
        presence = qc(raw["qc_id"], raw["sample_id"], context.allele_id, raw["family_id"])
        return presence

    def assertion(raw):
        _exact(raw, ("allele_id", "gene", "disease", "inheritance", "classification", "source_id",
                     "reviewer_id", "rationale", "independent_of_query"), "external interpretation")
        for name in ("allele_id", "gene", "disease", "inheritance", "rationale"):
            text(raw[name], name)
        if raw["allele_id"] == context.allele_id:
            raise ContractError("Query allele cannot be its own alternative or partner")
        allele = repository.get(raw["allele_id"])
        if "reference" not in allele:
            raise ContractError("Retained partner allele required")
        if raw["classification"] not in ("Pathogenic", "Likely Pathogenic", "Uncertain Significance (VUS)",
                                         "Likely Benign", "Benign", "UNKNOWN"):
            raise ContractError("Explicit external classification required")
        if raw["reviewer_id"] is not None:
            text(raw["reviewer_id"], "reviewer ID")
        source(raw["source_id"])
        return _flag(raw["independent_of_query"]) and raw["reviewer_id"] is not None

    for s in case.source_ids:
        source(s)
    for key in case.dependency_fact_ids:
        fact(key)
    if code == "PS4":
        if context.scope_kind != "cohort" or context.scope_id != case.subject_id:
            raise ContractError("PS4 requires an explicit cohort context")
    elif context.scope_kind != "case" or context.scope_id != case.subject_id:
        raise ContractError("This adapter requires an exact individual case context")

    if code == "BS4":
        if context.inheritance != "AD":
            raise ContractError("This BS4 slice supports only AD")
        members = p["members"]
        if type(members) not in (list, tuple) or not 1 <= len(members) <= 100:
            raise ContractError("Bounded explicit family members required")
        presences = [member(m) for m in members]
        ids = [m["sample_id"] for m in members]
        if len(set(ids)) != len(ids) or case.subject_id not in ids or len({m["family_id"] for m in members}) != 1:
            raise ContractError("Unique same-family members including proband required")
        artifact(p["pedigree_sha256"])
        reviewed = [_flag(p[k]) for k in ("penetrance_reviewed", "phenocopies_reviewed")]
        confirmed = _flag(p["nonsegregation_confirmed"])
        complete = len(members) >= 2 and all(m["affected"] is not None for m in members) and "UNKNOWN" not in presences
        complete = complete and all(reviewed) and (not positive or confirmed)
        if positive:
            discordant = any((m["affected"] is True and presence == "ABSENT") or
                             (m["affected"] is False and presence == "PRESENT" and m["age_months"] is not None)
                             for m, presence in zip(members, presences))
            complete = complete and discordant
    elif code in ("PM3", "BP2"):
        phase = fact(p["phase_fact_id"], "case-phase-v1")
        from ..inheritance.family import PhaseObservation
        from .family import phase_fact
        phase = PhaseObservation(**phase)
        if phase_fact(repository, context, phase).event_id != p["phase_fact_id"]:
            raise ContractError("Phase fact does not reproduce")
        partner = p["partner"]
        independent = assertion(partner)
        if (phase.sample_id != case.subject_id or phase.partner_allele_id != partner["allele_id"]
                or partner["gene"] != context.gene or partner["disease"] != context.disease
                or partner["inheritance"] != context.inheritance):
            raise ContractError("Partner/phase context mismatch")
        a = qc(p["query_qc_id"], case.subject_id, context.allele_id)
        b = qc(p["partner_qc_id"], case.subject_id, phase.partner_allele_id)
        complete = independent and _flag(p["independence_reviewed"]) and phase.phase != "UNKNOWN" and "UNKNOWN" not in (a, b)
        if code == "PM3" and context.inheritance != "AR":
            raise ContractError("This PM3 slice supports only AR")
        penetrance = _flag(p["penetrance_reviewed"]) if code == "BP2" else True
        if positive:
            allowed_phase = phase.phase == "TRANS" if code == "PM3" else (
                phase.phase == "CIS" or (phase.phase == "TRANS" and context.inheritance == "AD" and penetrance))
            complete = complete and allowed_phase and a == b == "PRESENT" and partner["classification"] in ("Pathogenic", "Likely Pathogenic")
    elif code == "PP4":
        from ..phenotype import PhenotypeObservation
        from ..phenotype.review import PhenotypeReview
        raw = dict(fact(p["phenotype_fact_id"], "case-phenotype-v1"))
        raw["observations"] = tuple(PhenotypeObservation(**o) for o in raw["observations"])
        review = PhenotypeReview(**raw)
        from .family import phenotype_fact
        if phenotype_fact(repository, context, review).event_id != p["phenotype_fact_id"]:
            raise ContractError("Phenotype fact does not reproduce")
        flags = [_flag(p[k]) for k in ("specificity_reviewed", "overlap_reviewed")]
        complete = bool(review.observations) and review.usable_category != "unknown" and all(flags)
        if positive:
            complete = complete and review.usable_category == "specific"
    elif code == "PS4":
        values = [_count(p[k]) for k in ("cases_with_variant", "case_total", "controls_with_variant", "control_total")]
        artifact(p["cohort_sha256"])
        artifact(p["analysis_sha256"])
        flags = [_flag(p[k]) for k in ("comparable_cohorts_reviewed", "overlap_reviewed", "ascertainment_reviewed")]
        for count, total in (values[:2], values[2:]):
            if count is not None and total is not None and count > total:
                raise ContractError("Variant count exceeds denominator")
        complete = None not in values and all(flags) and values[1] > 0 and values[3] > 0
        if positive:
            complete = complete and values[0] > 0
    elif code == "BS2":
        presence = member(p["member"])
        if p["member"]["sample_id"] != case.subject_id:
            raise ContractError("Healthy observation subject mismatch")
        artifact(p["ascertainment_sha256"])
        flags = [_flag(p[k]) for k in ("age_appropriate_reviewed", "penetrance_reviewed")]
        complete = (presence != "UNKNOWN" and p["member"]["affected"] is not None
                    and p["member"]["age_months"] is not None and all(flags))
        if positive:
            complete = complete and presence == "PRESENT" and p["member"]["affected"] is False
    else:
        alternative = p["alternative"]
        independent = assertion(alternative)
        presence = qc(p["alternative_qc_id"], case.subject_id, alternative["allele_id"])
        artifact(p["diagnosis_sha256"])
        flags = [_flag(p[k]) for k in ("explains_phenotype", "dual_diagnosis_reviewed")]
        complete = independent and presence != "UNKNOWN" and flags[1]
        if positive:
            complete = complete and flags[0] and presence == "PRESENT" and alternative["classification"] in ("Pathogenic", "Likely Pathogenic")
    return tuple(facts[k] for k in sorted(facts)), tuple(sorted(query_qcs)), tuple(sorted(resources)), tuple(sorted(source_ids)), bool(complete)
