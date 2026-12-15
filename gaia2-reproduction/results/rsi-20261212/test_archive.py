"""Offline regression checks for the portable GAIA2 evidence. No model clients or raw traces required."""

import csv
import io
import json
import unittest
from pathlib import Path

from accept_series import summarize
from audit_attempts import reconcile, units
from paired_table import write_table
from recompute import recompute
from verify_campaign import verify_ledger, verify_matrix

ROOT = Path(__file__).resolve().parent


def load(name):
    return json.loads((ROOT / name).read_text())


class Accounting(unittest.TestCase):
    def test_identical_charges_use_each_response_once(self):
        price = units("0.1")
        result = reconcile([(10, price), (12, price)], {price: [(10, 12), (10, 11)]}, [])
        self.assertEqual((result["paid_charges"], result["ledger_only"]), (2, []))
        with self.assertRaisesRegex(ValueError, "multiplicities"):
            reconcile([(10, price), (12, price)], {price: [(10, 12)]}, [(9, 14, "retry")])

    def test_only_charge_during_verified_pause_can_lack_metadata(self):
        price = units("0.1")
        with self.assertRaisesRegex(ValueError, "outside paused"):
            reconcile([(12, price)], {}, [(9, 11, "a/1")])
        result = reconcile([(12, price)], {}, [(9, 13, "a/1"), (11, 14, "b/1")])
        self.assertEqual(result["ledger_only"][0]["overlapping_attempts"], ["a/1", "b/1"])
        self.assertEqual(result["ledger_only_units"], 0.1)

    def test_clock_or_amount_change_breaks_reconciliation(self):
        data = load("index-16.json")
        campaign = load("campaign-audit.json")
        for key, value, why in [
            ("at", "2000-01-01T00:00:00+08:00", "pause overlap"),
            ("provider_units", 0.5, "ledger-only amounts"),
        ]:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, why):
                ledger = load("attempts-16.json")
                ledger["ledger_only"][0][key] = value
                verify_ledger(ledger, data["rounds"][-1], campaign)

    def test_restarted_unit_must_reach_matching_terminal_status(self):
        ledger = load("attempts-15.json")
        ledger["attempts"][0]["final_status"] = "failed"
        with self.assertRaisesRegex(ValueError, "retry outcome"):
            verify_ledger(ledger, load("index-16.json")["rounds"][2], load("campaign-audit.json"))


class FrozenSeries(unittest.TestCase):
    def test_duplicate_and_changed_cell(self):
        for field in ("pair_id", "run_id", "steps"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "cell identity|frozen steps"):
                data = load("index-16.json")
                rows = data["rounds"][-1]["runs"]
                rows[0][field] = next(r[field] for r in rows if r[field] != rows[0][field])
                verify_matrix(ROOT, data, load("campaign-audit.json"))

    def test_selection_uses_only_complete_discovery_blocks(self):
        data = load("index-16.json")
        data["selection"]["selected"] = data["comparison"]["parent"]
        with self.assertRaisesRegex(ValueError, "frozen selection"):
            summarize(data)

    def test_reproduce_and_review(self):
        result = recompute(ROOT / "index-16.json")
        encoded = json.dumps(result, sort_keys=True, indent=2) + "\n"
        self.assertEqual(encoded, (ROOT / "summary-16.json").read_text())
        self.assertEqual((result["totals"]["terminal"], result["totals"]["scored"]), (136, 130))
        self.assertEqual(result["totals"]["ledger_only_charges"], 7)
        self.assertEqual(result["total_including_holds"], 36.3138152)
        paired = result["post_selection_vs_original"]
        self.assertEqual((paired["pairs"], paired["gains"], paired["drops"]), (24, 4, 0))
        self.assertEqual(paired["first_attempt_both"]["pairs"], 17)

    def test_table_makes_missing_scores_explicit(self):
        buffer = io.StringIO()
        write_table(ROOT, buffer)
        self.assertEqual(buffer.getvalue(), (ROOT / "paired.csv").read_text())
        rows = list(csv.DictReader(io.StringIO(buffer.getvalue())))
        self.assertEqual(len(rows), 48)
        values = [r[k] for r in rows for k in ("original", "v4", "v8", "v9") if r[k]]
        self.assertEqual((values.count("1"), values.count("0"), values.count("NA")), (106, 24, 6))

    def test_other_application_is_visible(self):
        (row,) = [
            r
            for r in load("evidence-16.json")
            if r["scenario"].endswith("kb5ah9") and r["skill"].endswith("/v4")
        ]
        (item,) = [a for a in row["actions"] if a["tool"] == "send_message"]
        self.assertEqual(
            (item["app"], item["observed"], item["same_tool_other_apps"]), ("Chats", 0, {"Messages": 1})
        )


if __name__ == "__main__":
    unittest.main()
