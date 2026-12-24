import unittest

from recompute import summarize


def matrix(n=3):
    rows = []
    for label, seed in [(f"H{i + 1:02d}", 1) for i in range(n)] + [
        ("HX1", 2),
        ("HX2", 3),
    ]:
        for arm in ("original", "wide", "close"):
            hit = arm == "close"
            rows.append(
                {
                    "label": label,
                    "seed": seed,
                    "phase": f"p{seed}",
                    "scenario": "scenario_universe_27_h8ur1b",
                    "runner": "r",
                    "condition": arm,
                    "scene_sha256": "orig" if arm == "original" else f"{arm}{seed}",
                    "trace_sha256": label + arm,
                    "calls": 4,
                    "score": int(not hit),
                    "replies": 1,
                    "cost": 0.1,
                    "truth": "2024/08/06",
                    "keyword_date": "2024/08/16" if hit else "2024/08/06",
                    "correct_in_reply": not hit,
                    "ordered": True,
                    "title_search": True,
                    "first_hit_visible": True,
                    "keyword_event_visible": True,
                    "keyword_in_reply": True,
                    "unmatched": ["AgentUserInterface__send_message_to_user"]
                    if hit
                    else [],
                }
            )
    return {"rows": rows, "spent": len(rows) * 0.1}


class AuditTests(unittest.TestCase):
    def test_gate(self):
        d = matrix()
        self.assertTrue(summarize(d)["passed"])
        self.assertEqual(summarize(d)["path_count"], 5)
        d["rows"][2]["replies"] = 0
        self.assertFalse(summarize(d)["passed"])
        d = matrix(5)
        d["rows"][5]["score"] = 1
        self.assertTrue(summarize(d)["passed"])
        d["rows"][7]["score"] = 0
        self.assertFalse(summarize(d)["passed"])

    def test_heldout(self):
        d = matrix()
        d["rows"][-1]["score"] = 1
        self.assertFalse(summarize(d)["passed"])
        d["rows"].pop()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            summarize(d)

    def test_no_service_failure(self):
        d = matrix()
        d["rows"][2]["score"] = None
        with self.assertRaisesRegex(ValueError, "missing"):
            summarize(d)

    def test_no_reuse(self):
        d = matrix()
        d["rows"][3]["trace_sha256"] = d["rows"][0]["trace_sha256"]
        with self.assertRaisesRegex(ValueError, "duplicate trace"):
            summarize(d)
        d = matrix()
        d["rows"][-1]["scene_sha256"] = d["rows"][2]["scene_sha256"]
        with self.assertRaisesRegex(ValueError, "reused variant"):
            summarize(d)

    def test_no_mechanism_inference_from_score(self):
        d = matrix()
        d["rows"][2]["keyword_in_reply"] = False
        out = summarize(d)
        self.assertTrue(out["passed"])
        self.assertEqual(out["path_count"], 4)
