"""Offline synthetic harmonization and review boundary tests."""
from dataclasses import replace
import sqlite3
import unittest
from unittest.mock import patch

from full_acmg_engine.evidence import harmonize, review, persist
from full_acmg_engine.models import (Allele, ReferenceIdentity, InterpretationContext,
    EvidenceFact, SourceRecord, CriterionAssessment, AssessmentState, Strength,
    PolicyRef, ReviewStatus, Eligibility)
from full_acmg_engine.policies import PolicyProfile, PolicyLevel, PolicyRegistry, legacy_combiner_capabilities
from full_acmg_engine.storage import Repository, migrate
from full_acmg_engine.errors import ContractError


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.allele = Allele(ReferenceIdentity("GRCh38", "test", "a" * 64), "1", 1, "A", "G", "prepared")
        self.context = InterpretationContext(self.allele.allele_id, "G", "T", "1", "D", "AD", "LOF", "C", "case")
        self.source = SourceRecord("b" * 64, "synthetic", 1, {})
        self.fact = EvidenceFact("fact", self.context.context_id, (self.source.record_id,), {})
        self.profile = PolicyProfile(PolicyRef("test", "1"), PolicyLevel.GENERAL,
            {c: (() if c in ("PP5", "BP6") else (Strength.STRONG, Strength.VERY_STRONG))
             for c in ("PS1", "PS2", "PM6", "PS4", "PP5", "BP6")}, ("synthetic",),
            automation_authorizations=("validated-test",))
        self.a = CriterionAssessment("input", self.context.context_id, "PS1", self.profile.ref,
            state=AssessmentState.MET, proposed_strength=Strength.STRONG,
            fact_ids=(self.fact.event_id,), source_ids=(self.source.record_id,))

    def gate(self, *items, facts=None):
        return harmonize(self.context, items, [self.fact] if facts is None else facts,
                         PolicyRegistry((self.profile,)), (self.profile.ref,), legacy_combiner_capabilities())

    def approved(self, a=None):
        return review(a or self.a, "research-reviewer", "Synthetic decision", True)

    def test_pending_and_approved(self):
        self.assertFalse(self.gate(self.a).accepted.assessment_ids)
        approved = self.approved()
        self.assertEqual(approved.applied_strength, Strength.NONE)
        result = self.gate(approved)
        self.assertEqual(len(result.accepted.assessment_ids), 1)
        self.assertEqual(result.assessments[0].applied_strength, Strength.STRONG)
        self.assertEqual(result, self.gate(approved))

    def test_rejection_and_suppression_persist(self):
        rejected = review(self.a, "r", "reject", False)
        self.assertFalse(self.gate(rejected).accepted.assessment_ids)
        approved = self.approved(rejected)
        self.assertEqual(self.gate(approved).assessments[0].eligibility, Eligibility.SUPPRESSED)
        self.assertEqual(rejected.parent_id, self.a.assessment_id)
        review(rejected, "r", "reject again", False)

    def test_prohibited(self):
        for code in ("PP5", "BP6"):
            result = self.gate(self.approved(replace(self.a, criterion=code)))
            self.assertEqual(result.assessments[0].eligibility, Eligibility.SUPPRESSED)
            self.assertIn("PROHIBITED_CRITERION", result.assessments[0].reason_codes)

    def test_conflict_not_strongest(self):
        other = self.approved(replace(self.a, assessment_id="other", proposed_strength=Strength.VERY_STRONG))
        result = self.gate(self.approved(), other)
        self.assertFalse(result.accepted.assessment_ids)
        self.assertEqual(result.issues[0][2], "CRITERION_CONFLICT")

    def test_duplicates_and_order(self):
        a, b = self.approved(), self.approved(replace(self.a, assessment_id="other"))
        self.assertEqual(self.gate(a, b), self.gate(b, a))
        self.assertFalse(self.gate(a, b).accepted.assessment_ids)

    def test_shared_fact_and_exclusive_aggregate(self):
        for code, reason in (("PS4", "SHARED_FACT"), ("PM6", "EXCLUSIVE_DE_NOVO_AGGREGATE")):
            a = self.approved(replace(self.a, criterion="PS2"))
            b = self.approved(replace(self.a, assessment_id="other", criterion=code))
            result = self.gate(a, b)
            self.assertFalse(result.accepted.assessment_ids)
            self.assertEqual(result.issues[0][2], reason)

    def test_automation_authorization(self):
        for token, accepted in (("claimed", False), ("validated-test", True)):
            a = replace(self.a, review=ReviewStatus.NOT_REQUIRED, automation_authorization=token)
            self.assertEqual(bool(self.gate(a).accepted.assessment_ids), accepted)

    def test_unsupported_preserved(self):
        a = self.approved(replace(self.a, proposed_strength=Strength.VERY_STRONG))
        out = self.gate(a).assessments[0]
        self.assertEqual(out.eligibility, Eligibility.UNSUPPORTED)
        self.assertEqual(out.proposed_strength, Strength.VERY_STRONG)
        self.assertEqual(out.applied_strength, Strength.NONE)

    def test_nonmet(self):
        for state in (AssessmentState.NOT_MET, AssessmentState.NOT_EVALUATED, AssessmentState.INAPPLICABLE):
            self.assertFalse(self.gate(self.approved(replace(self.a, state=state))).accepted.assessment_ids)

    def test_input_integrity(self):
        for items in ((self.a, self.a), (self.a, self.approved()),
                      (replace(self.a, context_id="other"),),
                      (replace(self.a, fact_ids=("missing",)),),
                      (replace(self.a, source_ids=()),)):
            with self.assertRaises(ContractError):
                self.gate(*items)

    def test_empty(self):
        self.assertFalse(self.gate().accepted.assessment_ids)

    def test_atomic_persistence(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        migrate(conn)
        repo = Repository(conn)
        artifact = repo.add_artifact(b"synthetic")
        self.source = replace(self.source, artifact_sha256=artifact)
        self.fact = replace(self.fact, source_ids=(self.source.record_id,))
        self.a = replace(self.a, source_ids=self.fact.source_ids)
        for obj in (self.allele, self.context, self.profile, self.source, self.fact, self.a):
            repo.put(obj)
        approved = self.approved()
        repo.put(approved)
        result = self.gate(approved)
        before = tuple(conn.iterdump())
        with patch.object(repo, "add_artifact", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError):
                persist(repo, result)
        self.assertEqual(before, tuple(conn.iterdump()))
        sha = persist(repo, result)
        self.assertIn(b"evidence-review-v1", repo.artifact(sha))
        self.assertEqual(repo.get(self.a.assessment_id)["review"], "PENDING")
        repo.check_integrity()
        self.assertEqual(sha, persist(repo, result))
