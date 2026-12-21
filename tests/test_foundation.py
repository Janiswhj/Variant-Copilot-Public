"""Synthetic contract tests; no clinical thresholds or external installations."""

from dataclasses import FrozenInstanceError, replace
import json
import unittest

from full_acmg_engine.config import FoundationConfig
from full_acmg_engine.errors import (
    ConfigurationError, ContractError, MissingPolicyError, PolicyConflictError,
    UnsupportedCapabilityError,
)
from full_acmg_engine.interfaces import SourceResult
from full_acmg_engine.models import (
    Allele, AssessmentState, CriterionAssessment, Eligibility, EvidenceFact,
    InterpretationContext, PolicyRef, ReferenceIdentity, ReviewStatus, RunManifest,
    SampleObservation, SourceRecord, Strength,
)
from full_acmg_engine.policies import (
    CapabilityManifest, PolicyLevel, PolicyProfile, PolicyRegistry,
    legacy_combiner_capabilities,
)
from full_acmg_engine.serialization import canonical_json, freeze, stable_id


def context():
    return InterpretationContext("allele:synthetic", "GENE", "TX", "1",
                                 "DISEASE", "AD", "LOF", "case-1", "case")


def config_data():
    return {"schema_version": "foundation-config-v1",
            "reference": {"assembly": "GRCh38", "accession": "synthetic-reference",
                          "fasta_sha256": "a" * 64},
            "selected_policies": [{"policy_id": "synthetic", "version": "1"}],
            "combiner": {"policy_id": "test-combiner", "version": "1"}}


class SerializationTests(unittest.TestCase):
    def test_order_and_namespace_identity(self):
        self.assertEqual(stable_id("test", {"a": 1, "b": [False, None]}),
                         stable_id("test", {"b": (False, None), "a": 1}))
        self.assertNotEqual(stable_id("a", {}), stable_id("b", {}))
        self.assertNotEqual(stable_id("test", None), stable_id("test", 0))
        self.assertNotEqual(stable_id("test", False), stable_id("test", 0))
        self.assertEqual(canonical_json({"z": 1, "a": None}), '{"a":null,"z":1}')

    def test_nested_copy_and_write_protection(self):
        raw = {"nested": [{"value": 1}]}
        result = SourceRecord("a" * 64, "line:2", 1, raw)
        before = result.record_id
        raw["nested"][0]["value"] = 9
        self.assertEqual(result.original["nested"][0]["value"], 1)
        self.assertEqual(result.record_id, before)
        with self.assertRaises(TypeError):
            result.original["nested"][0]["value"] = 9
        with self.assertRaises(FrozenInstanceError):
            result.locator = "changed"

    def test_invalid_json_values(self):
        for value in (float("nan"), float("inf"), {1: "bad"}, {"x": {1, 2}},
                      {"x": object()}, b"raw"):
            with self.subTest(value=type(value)), self.assertRaises(ContractError):
                freeze(value)


class ModelTests(unittest.TestCase):
    def test_context_identity_separates_all_dimensions(self):
        original = context()
        for name in ("allele_id", "gene", "transcript", "transcript_version",
                     "disease", "inheritance", "mechanism", "scope_id"):
            with self.subTest(name=name):
                self.assertNotEqual(original.context_id,
                                    replace(original, **{name: "different"}).context_id)
        self.assertNotEqual(original.context_id, replace(original, scope_kind="family").context_id)
        with self.assertRaises(ContractError):
            replace(original, disease="")

    def test_allele_boundaries_and_reference_identity(self):
        ref = ReferenceIdentity("GRCh38", "synthetic", "a" * 64)
        allele = Allele(ref, "1", 1, "A", "G", "prepared-v1")
        self.assertNotEqual(allele.allele_id,
                            replace(allele, reference=replace(ref, fasta_sha256="b" * 64)).allele_id)
        for changes in ({"position": True}, {"position": 0}, {"ref": "a"}, {"alt": "A"},
                        {"alt": "<DEL>"}, {"contig": " 1"}):
            with self.subTest(changes=changes), self.assertRaises(ContractError):
                replace(allele, **changes)

    def test_observation_missing_is_not_reference(self):
        obs = SampleObservation("sample", None, "assay", "allele", "record", [None, None])
        self.assertEqual(obs.genotype, (None, None))
        self.assertNotEqual(obs.observation_id, replace(obs, genotype=(0, 0)).observation_id)
        self.assertNotEqual(obs.observation_id, replace(obs, sample_id="relative").observation_id)
        with self.assertRaises(ContractError):
            replace(obs, genotype=(True, 1))

    def test_fact_manifest_and_raw_source_snapshots(self):
        data = {"nested": [1]}
        fact = EvidenceFact("event", "context", ["source"], data)
        manifest = RunManifest("config", "code", ["a" * 64],
                               [PolicyRef("test", "1")], data)
        source = SourceResult("request", "context", "provider", "raw-label", data, ["artifact"])
        data["nested"].append(2)
        self.assertEqual(fact.observations["nested"], (1,))
        self.assertEqual(manifest.versions["nested"], (1,))
        self.assertEqual(source.raw_assessments["nested"], (1,))
        self.assertNotEqual(manifest.manifest_id, replace(manifest, code_version="next").manifest_id)


class AssessmentTests(unittest.TestCase):
    def base(self):
        return CriterionAssessment("assessment", context().context_id, "PS2",
                                   PolicyRef("synthetic", "1"))

    def approved(self):
        return replace(self.base(), state=AssessmentState.MET, review=ReviewStatus.APPROVED,
                       reviewer_id="reviewer", rationale="Synthetic review",
                       proposed_strength=Strength.STRONG, applied_strength=Strength.STRONG,
                       eligibility=Eligibility.ELIGIBLE, fact_ids=("fact",), source_ids=("source",))

    def test_unknown_and_proposed_do_not_acquire_weight(self):
        self.assertEqual(self.base().state, AssessmentState.NOT_EVALUATED)
        proposed = replace(self.base(), state=AssessmentState.MET, proposed_strength=Strength.STRONG)
        self.assertEqual(proposed.applied_strength, Strength.NONE)
        for obj in (self.base(), proposed):
            with self.assertRaises(ContractError):
                replace(obj, eligibility=Eligibility.ELIGIBLE)

    def test_approved_suppressed_is_valid_but_unweighted(self):
        approved = self.approved()
        suppressed = replace(approved, eligibility=Eligibility.SUPPRESSED,
                             applied_strength=Strength.NONE, reason_codes=("DUPLICATE_FACT",))
        self.assertEqual(suppressed.state, AssessmentState.MET)
        with self.assertRaises(ContractError):
            replace(suppressed, applied_strength=Strength.STRONG)
        with self.assertRaises(ContractError):
            replace(suppressed, reason_codes=())

    def test_gate_and_provenance_invariants(self):
        for changes in ({"reviewer_id": None}, {"rationale": ""}, {"fact_ids": ()},
                        {"state": AssessmentState.NOT_MET}, {"criterion": "PP5"},
                        {"criterion": "BP6"}, {"proposed_strength": Strength.MODERATE},
                        {"review": ReviewStatus.REJECTED}):
            with self.subTest(changes=changes), self.assertRaises(ContractError):
                replace(self.approved(), **changes)
        with self.assertRaises(ContractError):
            replace(self.base(), review=ReviewStatus.NOT_REQUIRED)
        with self.assertRaises(ContractError):
            replace(self.base(), state="MET")
        with self.assertRaises(ContractError):
            replace(self.base(), parent_id="assessment")

    def test_unsupported_strength_can_be_retained(self):
        obj = replace(self.base(), state=AssessmentState.MET,
                      proposed_strength=Strength.VERY_STRONG, eligibility=Eligibility.UNSUPPORTED,
                      reason_codes=("UNSUPPORTED_COMBINATION",))
        self.assertEqual(obj.applied_strength, Strength.NONE)


class ConfigTests(unittest.TestCase):
    def test_valid_json_and_semantic_changes(self):
        data = config_data()
        cfg = FoundationConfig.from_json(json.dumps(data))
        self.assertEqual(cfg.network_mode, "offline")
        self.assertEqual(cfg.config_id, FoundationConfig.from_mapping(data).config_id)
        self.assertNotEqual(cfg.config_id, replace(cfg, combiner=PolicyRef("test", "2")).config_id)
        data["reference"]["fasta_sha256"] = "b" * 64
        self.assertEqual(cfg.reference.fasta_sha256, "a" * 64)

    def test_strict_fields_and_values(self):
        for update in ({"workers": True}, {"workers": 2}, {"network_mode": "online"},
                       {"typo": 1}, {"selected_policies": []}, {"schema_version": "future"},
                       {"reference": {"assembly": "GRCh38"}}, {"combiner": "implicit"}):
            data = config_data()
            data.update(update)
            with self.subTest(update=update), self.assertRaises(ConfigurationError):
                FoundationConfig.from_mapping(data)
        for data in ("{}", "[]", '{"workers":1,"workers":2}', '{"x":NaN}', "null", "{"):
            with self.subTest(data=data), self.assertRaises(ConfigurationError):
                FoundationConfig.from_json(data)

    def test_policy_selection_order_is_not_semantic(self):
        data = config_data()
        data["selected_policies"].append({"policy_id": "another", "version": "1"})
        first = FoundationConfig.from_mapping(data)
        data["selected_policies"].reverse()
        self.assertEqual(first.config_id, FoundationConfig.from_mapping(data).config_id)


class PolicyTests(unittest.TestCase):
    def test_registry_cannot_be_rebound(self):
        registry = PolicyRegistry()
        with self.assertRaises(FrozenInstanceError):
            registry._profiles = {}

    def profile(self, name="general", level=PolicyLevel.GENERAL, **kwargs):
        return PolicyProfile(PolicyRef(name, "1"), level,
                             kwargs.pop("strengths", {"PS2": [Strength.STRONG]}),
                             ["synthetic-source"], **kwargs)

    def test_precedence_and_prohibition_no_fallback(self):
        general = self.profile()
        svi = self.profile("svi", PolicyLevel.SVI)
        vcep = self.profile("vcep", PolicyLevel.VCEP, gene="GENE", disease="DISEASE",
                            inheritance="AD", strengths={"PS2": []})
        registry = PolicyRegistry((general, svi, vcep))
        selected = (general.ref, svi.ref, vcep.ref)
        self.assertEqual(registry.resolve(selected, "PS2", context()), vcep)
        with self.assertRaises(UnsupportedCapabilityError):
            registry.require_strength(selected, "PS2", Strength.STRONG, context())

    def test_missing_mismatch_and_ambiguity_are_explicit(self):
        general = self.profile()
        other = self.profile("other")
        scoped = self.profile("scoped", PolicyLevel.VCEP, gene="OTHER",
                              disease="DISEASE", inheritance="AD")
        registry = PolicyRegistry((general, other, scoped))
        for refs, error in (((PolicyRef("missing", "1"),), MissingPolicyError),
                            ((), MissingPolicyError),
                            ((general.ref, other.ref), PolicyConflictError),
                            ((scoped.ref,), PolicyConflictError)):
            with self.subTest(refs=refs), self.assertRaises(error):
                registry.resolve(refs, "PS2", context())
        with self.assertRaises(PolicyConflictError):
            PolicyRegistry((general, general))

    def test_profile_snapshots_and_no_prohibited_activation(self):
        raw = {"PS2": [Strength.STRONG]}
        profile = self.profile(strengths=raw)
        raw["PS2"].append(Strength.VERY_STRONG)
        self.assertFalse(profile.supports("PS2", Strength.VERY_STRONG))
        with self.assertRaises(TypeError):
            profile.strengths["PS2"] = ()
        with self.assertRaises(ContractError):
            self.profile(strengths={"PP5": [Strength.SUPPORTING]})

    def test_capabilities_match_legacy_strength_domain(self):
        from test_engine import engine
        manifest = legacy_combiner_capabilities()
        labels = {Strength.STRONG: "Strong", Strength.MODERATE: "Moderate",
                  Strength.SUPPORTING: "Supporting", Strength.VERY_STRONG: "Very Strong",
                  Strength.STAND_ALONE: "Stand-alone"}
        for code, strengths in manifest.strengths.items():
            for strength, label in labels.items():
                with self.subTest(code=code, strength=strength):
                    classifier = engine.FullACMGClassifier()
                    if strength in strengths:
                        classifier.evaluate_evidence({code: True}, {code: label})
                    else:
                        with self.assertRaises(ValueError):
                            classifier.evaluate_evidence({code: True}, {code: label})
        self.assertNotIn(Strength.VERY_STRONG, manifest.strengths["PS2"])


if __name__ == "__main__":
    unittest.main()
