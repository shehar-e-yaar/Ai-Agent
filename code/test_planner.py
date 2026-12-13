"""Regression checks for decisions that change when one signed constraint changes."""

import csv
import json
from pathlib import Path
import unittest

from main import run


DATASET = Path(__file__).resolve().parent.parent / "dataset"


def allocations(plan):
    return {
        (row["ad_variant_id"], row["scope"]["scope_id"]): row["allocation_usd"]
        for row in plan["allocations_json"]
    }


class CampaignPlanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plans, traces = run(DATASET, DATASET / "marketing_requests.csv")
        cls.scored = {plan["case_id"]: plan for plan in plans}
        cls.traces = {trace["case_id"]: trace for trace in traces}

    def test_worked_sample_allocation_and_balance(self):
        plans, _ = run(DATASET, DATASET / "sample_marketing_requests.csv")
        with (DATASET / "sample_output.csv").open(encoding="utf-8", newline="") as handle:
            expected = {row["case_id"]: row for row in csv.DictReader(handle)}
        self.assertEqual({plan["case_id"] for plan in plans}, expected.keys())
        for plan in plans:
            with self.subTest(case=plan["case_id"]):
                sample = expected[plan["case_id"]]
                self.assertEqual(allocations(plan), allocations({
                    "allocations_json": json.loads(sample["allocations_json"]),
                }))
                self.assertAlmostEqual(plan["unallocated_budget_usd"], float(sample["unallocated_budget_usd"]))

    def test_signed_booking_constraint_changes_selected_options(self):
        self.assertEqual(allocations(self.scored["case_293"]), {
            ("ad_13", "scope_291"): 60, ("ad_12", "scope_292"): 60,
        })
        self.assertEqual(allocations(self.scored["case_442"]), {
            ("ad_13", "scope_293"): 42, ("ad_12", "scope_294"): 58,
        })
        self.assertEqual(self.scored["case_442"]["unallocated_budget_usd"], 20)
        for candidate in self.traces["case_293"]["candidates"]:
            self.assertNotEqual(candidate["limit_id"], "ad-limit_17")

    def test_audit_upper_bound_changes_clearance(self):
        for case, funded_ad, upper_bound in (("case_642", "ad_191", 2), ("case_643", "ad_107", 3)):
            with self.subTest(case=case):
                plan = self.scored[case]
                secondary = next(
                    row["secondary"] for row in plan["decision_metrics_json"]
                    if row["ad_variant_id"] == "ad_191"
                )
                self.assertIsNone(secondary["value"])
                self.assertEqual(secondary["upper_bound_pct"], upper_bound)
                self.assertEqual(plan["allocations_json"][0]["ad_variant_id"], funded_ad)

    def test_verified_crop_changes_eligibility(self):
        crop = self.scored["case_638"]
        self.assertEqual(allocations(crop), {("ad_188", "scope_1453"): 150})
        self.assertTrue(crop["creative_recommendations_json"])
        self.assertEqual(allocations(self.scored["case_639"]), {})

    def test_signed_creative_rule_changes_the_approved_cut(self):
        for case_id, ad, window in (("case_71", "ad_200", [400, 4400]), ("case_192", "ad_201", [31700, 35800])):
            with self.subTest(case=case_id):
                plan = self.scored[case_id]
                self.assertEqual(plan["allocations_json"][0]["ad_variant_id"], ad)
                checks = [check for c in self.traces[case_id]["candidates"] for check in c["creative"]]
                self.assertEqual([check["window_ms"] for check in checks if check["status"] == "approved"], [window])
                completed, proposed = plan["comparisons_json"]
                self.assertIn("served video window", completed["varied"])
                self.assertEqual(proposed["varied"], ["first line of the body copy"])
                self.assertIn("approved asset and cue", proposed["held_fixed"])

    def test_visible_sku_changes_the_approved_still(self):
        self.assertEqual(self.scored["case_78"]["allocations_json"][0]["ad_variant_id"], "ad_219")
        self.assertEqual(self.scored["case_588"]["allocations_json"][0]["ad_variant_id"], "ad_218")

    def test_opening_shot_brief_uses_original_timestamp_and_engagement(self):
        plans, _ = run(DATASET, DATASET / "sample_marketing_requests.csv")
        plan = next(p for p in plans if p["case_id"] == "case_34")
        brief = plan["creative_recommendations_json"][0]["production_brief"]
        shot = brief["reference_shots"][0]
        self.assertEqual((shot["start"], shot["end"]), ("00:04.000", "00:07.800"))
        self.assertIn("5.28 CTA clicks per 100", plan["rationale"])
        self.assertEqual(plan["allocations_json"], [])

    def test_approved_inventory_changes_test_feasibility(self):
        for case, feasible in (("case_433", True), ("case_459", False)):
            with self.subTest(case=case):
                plan = self.scored[case]
                comparison = next(c for c in plan["comparisons_json"] if c["status"] == "proposed")
                self.assertEqual(comparison["estimated_cost_usd"], 22)
                self.assertTrue(comparison["fits_deadline"])
                self.assertIs(comparison["fits_inventory"], feasible)
                self.assertEqual(comparison["result_date"], "2026-02-25")


if __name__ == "__main__":
    unittest.main()
