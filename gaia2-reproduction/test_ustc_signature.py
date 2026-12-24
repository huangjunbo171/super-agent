import copy
import unittest
from pathlib import Path

from rsi.archive import encode_preserve, h256, read
from ustc_signature import SEEDS, TASK, TEAM, TITLE, build, inbox, validate

SOURCE = Path("runs/rsi-qoder-density/private/sources/search") / (TASK + ".json")


@unittest.skipUnless(SOURCE.exists(), "requires local frozen GAIA2 fixture")
class SignatureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = read(SOURCE)
        cls.sides, cls.ids = build(cls.base, SEEDS[0])

    def test_reproducibility_and_fresh_inputs(self):
        self.assertEqual(read(SOURCE), self.base)
        self.assertEqual(build(self.base, SEEDS[0]), (self.sides, self.ids))
        for arm in ["wide", "close"]:
            self.assertEqual(
                len(
                    {h256(encode_preserve(build(self.base, s)[0][arm])) for s in SEEDS}
                ),
                3,
            )

    def test_published_scene_hashes(self):
        rows = read(Path("results/rsi-ustc-20261224/evidence.json"))["rows"]
        hashes = {}
        for seed in SEEDS:
            scenes, _ = build(self.base, seed)
            for arm, scene in scenes.items():
                hashes[seed, arm] = h256(encode_preserve(scene))
        self.assertEqual(len(rows), 15)
        self.assertEqual({(r["seed"], r["condition"]) for r in rows}, set(hashes))
        for row in rows:
            self.assertEqual(row["scene_sha256"], hashes[row["seed"], row["condition"]])

    def test_reject_wrong_oracle(self):
        scenes = copy.deepcopy(self.sides)
        for e in scenes["original"]["events"]:
            if e.get("class_name") == "OracleEvent":
                e["action"]["args"][0]["value"] = "2024/08/16"
        with self.assertRaisesRegex(ValueError, "reference answer invariant"):
            validate(scenes, self.ids)

    def test_reject_extra_body_change(self):
        scenes = copy.deepcopy(self.sides)
        next(m for m in inbox(scenes["close"]) if m["email_id"] == self.ids[0])[
            "content"
        ] = "New body\n" + TEAM
        with self.assertRaisesRegex(ValueError, "matched body"):
            validate(scenes, self.ids)

    def test_reject_title_leak(self):
        scenes = copy.deepcopy(self.sides)
        next(m for m in inbox(scenes["close"]) if m["email_id"] == self.ids[0])[
            "subject"
        ] = TITLE
        with self.assertRaisesRegex(ValueError, "keyword ranks"):
            validate(scenes, self.ids)

    def test_reject_other_state_changes(self):
        scenes = copy.deepcopy(self.sides)
        scenes["wide"]["version"] = "altered"
        with self.assertRaisesRegex(ValueError, "only new mail"):
            validate(scenes, self.ids)

    def test_reject_reordered_times(self):
        scenes = copy.deepcopy(self.sides)
        next(m for m in inbox(scenes["close"]) if m["email_id"] == self.ids[0])[
            "timestamp"
        ] = 0
        with self.assertRaises(ValueError):
            validate(scenes, self.ids)
