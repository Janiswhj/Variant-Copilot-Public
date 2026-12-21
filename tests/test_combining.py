"""Synthetic Module 08 supported-domain and explicit-failure tests."""
from dataclasses import replace
import itertools
import unittest

from full_acmg_engine.combining import combine, POLICY, STRICT_POLICY, VUS
from full_acmg_engine.evidence import harmonize
from full_acmg_engine.errors import ContractError
from full_acmg_engine.models import (InterpretationContext, EvidenceFact, CriterionAssessment,
    AssessmentState, Strength, PolicyRef, ReviewStatus)
from full_acmg_engine.policies import PolicyProfile, PolicyLevel, PolicyRegistry, legacy_combiner_capabilities
from test_engine import engine


class CombiningTests(unittest.TestCase):
    def bundle(self, values, pending=False):
        context = InterpretationContext("allele", "G", "T", "1", "D", "AD", "LOF", "C", "case")
        caps = legacy_combiner_capabilities()
        strengths = dict(caps.strengths)
        strengths.update({c: tuple(Strength(s) for s in ("VERY_STRONG", "STRONG", "MODERATE", "SUPPORTING"))
                          for c in ("PS2", "PM6", "PM3", "PVS1")})
        strengths["PP5"] = strengths["BP6"] = ()
        profile = PolicyProfile(PolicyRef("test", "1"), PolicyLevel.GENERAL, strengths, ("synthetic",))
        facts, assessments = [], []
        for code, strength in values.items():
            fact = EvidenceFact("fact-" + code, context.context_id, ("source-" + code,), {})
            facts.append(fact)
            assessments.append(CriterionAssessment("assessment-" + code, context.context_id, code, profile.ref,
                state=AssessmentState.MET, proposed_strength=strength,
                review=ReviewStatus.PENDING if pending else ReviewStatus.APPROVED,
                reviewer_id=None if pending else "synthetic-reviewer", rationale="Synthetic test",
                fact_ids=(fact.event_id,), source_ids=fact.source_ids))
        return harmonize(context, assessments, facts, PolicyRegistry((profile,)), (profile.ref,), caps)

    def test_five_tiers(self):
        for values, tier in (({"PS1": Strength.STRONG, "PS2": Strength.STRONG}, "Pathogenic"),
                             ({"PS1": Strength.STRONG, "PM1": Strength.MODERATE}, "Likely Pathogenic"),
                             ({"BA1": Strength.STAND_ALONE}, "Benign"),
                             ({"BP1": Strength.SUPPORTING, "BP2": Strength.SUPPORTING}, "Likely Benign"),
                             ({}, VUS)):
            result = combine(self.bundle(values), complete=True)
            self.assertEqual(result.tier, tier)
            self.assertEqual(result.disposition, "CLASSIFIED")

    def test_supported_subsets_match_existing_engine(self):
        codes = ("PVS1", "PS1", "PM1", "PM2", "PP1", "PP2", "BA1", "BS1", "BP1")
        defaults = engine.FullACMGClassifier.default_weights()
        mapping = {"Very Strong": Strength.VERY_STRONG, "Strong": Strength.STRONG,
                   "Moderate": Strength.MODERATE, "Supporting": Strength.SUPPORTING,
                   "Stand-alone": Strength.STAND_ALONE}
        classifier = engine.FullACMGClassifier()
        for flags in itertools.product((False, True), repeat=len(codes)):
            values = {c: mapping[defaults[c]] for c, enabled in zip(codes, flags) if enabled}
            classifier.evaluate_evidence({c: True for c in values})
            result = combine(self.bundle(values), complete=True)
            self.assertEqual(result.tier, classifier.calculate_final_tier())

    def test_opposing_combinations_trace(self):
        result = combine(self.bundle({"PS1": Strength.STRONG, "PS2": Strength.STRONG,
                                      "BA1": Strength.STAND_ALONE}), complete=True)
        self.assertEqual(result.tier, VUS)
        self.assertEqual((result.pathogenic_tier, result.benign_tier), ("Pathogenic", "Benign"))
        self.assertIn("OPPOSING_QUALIFYING_COMBINATIONS", result.reason_codes)
        self.assertEqual(dict(result.counts)["PS"], 2)

    def test_unsupported_not_silently_omitted(self):
        for code, strength in (("PS2", Strength.VERY_STRONG), ("PM6", Strength.VERY_STRONG),
                               ("PM3", Strength.VERY_STRONG), ("PVS1", Strength.STRONG)):
            result = combine(self.bundle({code: strength, "BA1": Strength.STAND_ALONE}), complete=True)
            self.assertIsNone(result.tier)
            self.assertEqual(result.disposition, "REVIEW_REQUIRED")
            self.assertTrue(result.unsupported_ids)
            self.assertIn("UNSUPPORTED_COMBINATION", result.reason_codes)

    def test_incomplete_and_failure(self):
        for complete, failures in ((False, ()), (True, ("required-provider-failed",))):
            result = combine(self.bundle({}), complete=complete, operational_failures=failures)
            self.assertIsNone(result.tier)
            self.assertEqual(result.disposition, "REVIEW_REQUIRED")

    def test_pending_empty_is_not_failure(self):
        result = combine(self.bundle({"PS1": Strength.STRONG}, pending=True), complete=True)
        self.assertEqual(result.tier, VUS)
        self.assertEqual(result.pending_count, 1)
        self.assertIn("INSUFFICIENT_ACCEPTED_EVIDENCE", result.reason_codes)

    def test_adjusted_strength(self):
        result = combine(self.bundle({"PVS1": Strength.VERY_STRONG, "PM2": Strength.SUPPORTING}), complete=True)
        self.assertEqual(result.tier, VUS)
        self.assertEqual(dict(result.counts)["PP"], 1)

    def test_forged_bundle_and_policy(self):
        bundle = self.bundle({"PS1": Strength.STRONG})
        with self.assertRaises(ContractError):
            combine(replace(bundle, issues=(("fake", "fake", "fake"),)), complete=True)
        with self.assertRaises(ContractError):
            combine(bundle, complete=1)
        with self.assertRaises(ContractError):
            combine(bundle, complete=True, policy=PolicyRef("other", "1"))

    def test_identity_and_interpretation(self):
        bundle = self.bundle({})
        result = combine(bundle, complete=True)
        self.assertEqual(result, combine(bundle, complete=True))
        self.assertEqual(result.policy, POLICY)
        self.assertEqual(result.accepted_set_id, bundle.accepted.accepted_set_id)
        self.assertNotEqual(result.result_id, combine(bundle, complete=False).result_id)
        self.assertEqual(result.interpretation("manifest").tier, VUS)
        self.assertIsNone(combine(bundle, complete=False).interpretation("manifest").tier)

    def test_strict_review_pending_and_conflict_are_not_classified(self):
        pending = self.bundle({"PS1": Strength.STRONG}, pending=True)
        baseline = combine(pending, complete=True)
        strict = combine(pending, complete=True, policy=STRICT_POLICY)
        self.assertEqual(baseline.tier, VUS)
        self.assertIsNone(strict.tier)
        self.assertEqual(strict.disposition, "REVIEW_REQUIRED")
        self.assertIn("PENDING_REVIEW_BLOCKS_CLASSIFICATION", strict.reason_codes)
        conflict = self.bundle({"PS1": Strength.STRONG, "PS2": Strength.STRONG, "BA1": Strength.STAND_ALONE})
        strict = combine(conflict, complete=True, policy=STRICT_POLICY)
        self.assertIsNone(strict.tier)
        self.assertEqual((strict.pathogenic_tier, strict.benign_tier), ("Pathogenic", "Benign"))
        clean = self.bundle({"BA1": Strength.STAND_ALONE})
        self.assertEqual(combine(clean, complete=True, policy=STRICT_POLICY).tier, "Benign")
