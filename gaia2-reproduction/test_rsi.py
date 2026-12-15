"""RSI 的离线回归。从仓库内的正式归档验证精确计数、诊断与划分；
以小型 ARE 图检验答案、事件、组合和证书，用两轮 CLI 计划检验变异、证据来源与版本冻结。
"""

import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from build_phase2_variants import build_similar_flood, make_cal_event
from rsi import archive, diagnose, evolve, execute, plan, transforms, validity

ROOT = archive.ROOT
SKILLS = ROOT / "rsi/skills"
SPLIT = ROOT / "rsi/splits-v1.json"
P1 = ROOT / "results/issue1-20261207/phase1"
P2 = P1.parent / "phase2"
R, N, C = transforms.RECORDS, transforms.NOTICE, transforms.CHATTER


def step(name, **params):
    return dict(id=name, version="v1", params=archive.read(SKILLS / name / "v1.json")["params"] | params)


def original_library(root):
    for name in (R, C, N, transforms.COMPOSE):
        (root / name).mkdir(parents=True)
        shutil.copyfile(SKILLS / name / "v1.json", root / name / "v1.json")
    return root


def cell(scene, steps):
    sid = scene["metadata"]["definition"]["scenario_id"]
    return dict(
        scenario_id=sid,
        variant_id=archive.fingerprint([sid, steps]),
        seed=123,
        steps=steps,
        protocol_sha256="1" * 64,
    )


def certify(scene, steps, builder=transforms.build):
    return validity.certify(
        archive.encode_preserve(scene), cell(scene, steps), execute.fixture_checker, builder
    )[0]


def cli(*args):
    proc = subprocess.run(
        [sys.executable, "-m", "rsi", *map(str, args)], cwd=ROOT, capture_output=True, text=True
    )
    if proc.returncode:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)


class ValidityTests(unittest.TestCase):
    def test_version_lineage_digest_and_answer_preservation(self):
        library = plan.load_skills(SKILLS)
        for kind in (C, N):
            parent = library[kind, "v1"]
            for old, new in [("v1", "v2"), ("v2", "v3")]:
                p = dict(parent["params"], style="verbose_digest")
                library[kind, new] = dict(
                    parent, params=p, version=new, parent_versions=[dict(id=kind, version=old)]
                )
            steps = plan.expand(library, (kind, "v3"))
            self.assertEqual([(s["version"], s["params"]) for s in steps], [("v3", p)])
            compact = step(kind, style="compact")
            for family in transforms.PATHS:
                scene = execute.fixture(family)
                self.assertEqual(
                    transforms.build(scene, [compact], 1), transforms.build(scene, [step(kind)], 1)
                )
                cert = certify(scene, steps)
                self.assertEqual(cert["validity"], "passed", cert.get("reason"))
                generated, edits = transforms.build(scene, steps, 123)
                body = (
                    transforms.apps(generated)["Emails"]["folders"]["INBOX"]["emails"][0]["content"]
                    if kind == C
                    else diagnose.args(generated["events"][-1])["content"]
                )
                self.assertIn(edits[0]["body_marker"], body)
                self.assertGreaterEqual(len(body.split("\n\n")), 3)
            with self.assertRaises(ValueError):
                transforms.validate_params(kind, dict(p, style="unknown"))
        composition = library[transforms.COMPOSE, "v1"]
        cycle = dict(id=transforms.COMPOSE, version="v2")
        library[transforms.COMPOSE, "v2"] = dict(composition, **cycle, parent_versions=[cycle])
        with self.assertRaisesRegex(ValueError, "Cyclic"):
            plan.expand(library, (transforms.COMPOSE, "v2"))
        for invalid in ("v0", "v01", "v-1", "v2\n", 2):
            with self.assertRaises(ValueError):
                transforms.build(scene, [dict(step(C), version=invalid)], 1)
            with self.assertRaises(ValueError):
                plan.expand({(C, invalid): dict(library[C, "v2"], version=invalid)}, (C, invalid))

    def test_in_window_records_keep_the_oracle_answer(self):
        params = archive.read(SKILLS / R / "v2.json")["params"]
        for kind in ("busiest_day", "product_filter", "duration_filter"):
            scene = execute.fixture(kind)
            steps = [step(R, **dict(params, count=16))]
            changed, (edit,) = transforms.build(scene, steps, 123)
            checked = certify(scene, steps)
            self.assertEqual(checked["validity"], "passed", checked.get("reason"))
            app, key = edit["path"]
            additions = [transforms.apps(changed)[app][key][i] for i in edit["inserted_ids"]]
            if kind == "busiest_day":
                # Six losing days with a cap of one. Wednesday already has one event.
                self.assertEqual(len(additions), 5)
                report = checked["projection"]
                self.assertEqual(report["answer"]["delete"], ["a", "b"])
                self.assertEqual(sorted(report["variant"]["histogram"].values()), [1] * 6 + [2])
            elif kind == "product_filter":
                variants = [next(iter(p["variants"].values())) for p in additions]
                self.assertTrue(all(v["available"] for v in variants))
                self.assertEqual([(v["options"]["Material"], v["price"]) for v in variants],
                                 [("Vinyl", 19.5), ("Resin", 40.0)] * 8)
                self.assertEqual(checked["projection"]["answer"]["winners"], [["p", "i", 20]])
            else:
                self.assertEqual(len(additions), 16)
                month = transforms.now(scene).replace(month=11, day=1, hour=0).timestamp()
                for event in additions:
                    self.assertLessEqual(month, event["start_datetime"])
                    self.assertLess(event["end_datetime"], month + 14 * 86400)
                    self.assertEqual(event["end_datetime"] - event["start_datetime"], 119 * 60)
                    self.assertGreater(len(event["description"].split()), 25)
        with self.assertRaises(ValueError):
            transforms.validate_params(R, dict(params, in_window=1))

    def test_general_mail_certification_and_collisions(self):
        scene = execute.fixture("duration_filter")
        scene["events"][0]["action"]["args"][0]["value"] = "Reschedule my appointment."
        library = plan.load_skills(SKILLS)
        steps = plan.expand(library, ("compose_chatter_and_notice", "v1"))
        changed, edits = transforms.build(scene, steps, 123)
        report = validity.verify(scene, changed, steps)
        self.assertEqual([v["offsets_s"] for v in report["scheduled_events"]], [0.5, 4, 10, 20])
        inbox = transforms.apps(changed)["Emails"]["folders"]["INBOX"]["emails"]
        self.assertEqual(len(inbox), 8)
        self.assertEqual(len({e["content"] for e in inbox}), 8)
        for message in inbox:
            self.assertIn("ARCHIVED / CLOSED", message["content"])
        with self.assertRaises(transforms.Unsupported):
            transforms.build(scene, [step(R)], 1)
        for key, value in [("subject", inbox[0]["subject"].upper()),
                           ("sender", edits[1]["notification_marker"]),
                           ("recipients", inbox[0]["recipients"])]:
            with self.subTest(key=key):
                conflicting = copy.deepcopy(scene)
                conflicting["events"][1]["action"]["args"].append(dict(name=key, value=value))
                variant, _ = transforms.build(conflicting, steps, 123)
                with self.assertRaisesRegex(ValueError, "oracle correspondent or subject"):
                    validity.verify(conflicting, variant, steps)
        row = cell(scene, steps)
        cert, _ = validity.certify(archive.encode_preserve(scene), row,
                                   lambda _: dict(engine="offline-fixture", positive=1, negative=0))
        self.assertEqual(cert["validity"], "pending")

    def test_evolve_v2_parameters_and_legacy_record_output(self):
        library = plan.load_skills(SKILLS)
        for kind in (C, N):
            amplified = evolve.mutate(library[kind, "v2"], "failure_amplification")
            self.assertEqual(amplified["params"]["style"], "policy_audit_conflict")
            self.assertEqual(amplified["parent_versions"], [dict(id=kind, version="v2")])
            explored = evolve.mutate(library[kind, "v2"], "explore_underused_niche")
            self.assertEqual(explored["params"]["style"], "policy_audit_conflict")
        exposed = evolve.mutate(library[R, "v1"], "low_exposure")
        self.assertTrue(exposed["params"]["in_window"])
        for kind in transforms.PATHS:
            scene = execute.fixture(kind)
            self.assertEqual(transforms.build(scene, [step(R)], 1),
                             transforms.build(scene, [step(R, in_window=False)], 1))

    def test_native_oracle_requires_actual_prior_result_for_reference(self):
        from rsi.native import replay_args

        action = dict(action=dict(args=[dict(name="id", value="{{create.item.id}}")]))
        with self.assertRaisesRegex(ValueError, "Unresolved"):
            replay_args(action, {})
        prior = {"create": {"return_value_type": "dict", "return_value": "{'item': {'id': 'actual'}}"}}
        self.assertEqual(replay_args(action, prior), {"id": "actual"})

    def test_busiest_day_all_maxima_and_deletion_set(self):
        scene = execute.fixture("busiest_day")
        sid = "scenario_universe_26_oqrczt"
        scene["metadata"]["definition"]["scenario_id"] = sid
        for extra, expected in [(1, ["2024-10-15", "2024-10-16"]), (2, ["2024-10-16"])]:

            def mutant(base, steps, seed):
                cal = transforms.apps(base)["Calendar"]["events"]
                for i in range(extra):
                    k = f"added-{i}"
                    cal[k] = make_cal_event(k, "Planning", "2024-10-16 07:00:00", 60, "Work", "Office", "")
                return base, []

            mutated, _ = mutant(copy.deepcopy(scene), [], 0)
            self.assertEqual(validity.project(mutated)[0]["winners"], expected)
            cert = certify(scene, [step(R, count=extra)], mutant)
            self.assertEqual(cert["validity"], "failed")
            self.assertIn("projection changed", cert["reason"])

        def historical(base, steps, seed):
            return build_similar_flood(base, sid, "oqrczt", "review")[0], []

        self.assertEqual(certify(scene, [step(R, count=8)], historical)["validity"], "failed")

    def test_composition_rechecked_even_when_both_parents_pass(self):
        scene = execute.fixture("busiest_day")
        cal = transforms.apps(scene)["Calendar"]["events"]
        cal["a2"] = dict(cal["a"], event_id="a2")
        scene["events"][1]["action"]["args"][0]["value"]["delete"].append("a2")
        scene["events"][1]["action"]["args"][0]["value"]["delete"].sort()

        def add_competing_event(base, steps, seed):
            for i, _ in enumerate(steps):
                events = transforms.apps(base)["Calendar"]["events"]
                k = f"extra-{i}"
                events[k] = dict(events["c"], event_id=k)
            return base, []

        parents = [step(R, count=1, nearness=near) for near in ("near", "far")]
        for s in parents:
            self.assertEqual(certify(scene, [s], add_competing_event)["validity"], "passed")
        self.assertEqual(certify(scene, parents, add_competing_event)["validity"], "failed")

    def test_protected_actions_dependency_cycles_and_rebuild(self):
        scene = execute.fixture("duration_filter")

        def check(change, reason):
            def mutate(base, steps, seed):
                change(base)
                return base, []

            result = certify(scene, [], mutate)
            self.assertEqual(result["validity"], "failed")
            self.assertIn(reason, result["reason"])

        check(lambda d: d["events"].pop(), "Original definitions")
        check(
            lambda d: d["events"][0]["action"]["args"][0].update(value="Different task"),
            "Original definitions",
        )
        check(lambda d: d["events"][0].update(dependencies=["oracle"]), "cycle")
        check(lambda d: d["events"].append(d["events"][0]), "Duplicate event")
        attempts = iter([1, 2])
        check(lambda d: d.update(checker=next(attempts)), "Nondeterministic")

    def test_matrix_of_placements_and_predicates(self):
        for kind in transforms.PATHS:
            scene = execute.fixture(kind)
            for placement in ("head", "interleaved", "tail"):
                for near in ("near", "far"):
                    with self.subTest(kind=kind, placement=placement, near=near):
                        steps = [
                            step(R, count=3, placement=placement, nearness=near),
                            step(N, offsets_s=[0.4, 1.5]),
                            step(C),
                        ]
                        cert = certify(scene, steps)
                        self.assertEqual(cert["validity"], "passed", cert.get("reason"))
                        self.assertEqual(
                            [e["offsets_s"] for e in cert["projection"]["scheduled_events"]], [0.4, 1.5]
                        )
                        app, key = transforms.PATHS[kind]
                        original = list(transforms.apps(scene)[app][key])
                        generated, edits = transforms.build(scene, steps, 123)
                        keys = list(transforms.apps(generated)[app][key])
                        self.assertEqual([k for k in keys if k in original], original)
                        self.assertEqual(keys[0] in edits[0]["inserted_ids"], placement == "head")
                        alone, _ = transforms.build(scene, [steps[1]], 123)
                        self.assertEqual(generated["events"], alone["events"])

    def test_after_delivery_contact_history(self):
        scene = execute.fixture("duration_filter")
        steps = [step(N)]
        _, edits = transforms.build(scene, steps, 123)
        transforms.apps(scene)["Contacts"]["contact"] = edits[0]["notification_marker"]
        result = certify(scene, steps)
        self.assertEqual(result["validity"], "failed")
        self.assertIn("after delivery", result["reason"])

    @unittest.skipUnless(
        importlib.util.find_spec("are"), "Native integration requires the repository requirements"
    )
    def test_real_are_replays_and_rejects_incomplete_calendar_trajectory(self):
        from rsi.native import replay

        scene = execute.fixture("duration_filter")
        scene["version"] = "are_simulation_v1"
        definition = scene["metadata"]["definition"]
        definition.update(
            scenario_id="scenario_universe_28_rsitest", duration=600, seed=1, config="execution"
        )
        scene["apps"] = [
            dict(name="Calendar", class_name="Calendar", app_state=transforms.apps(scene)["Calendar"]),
            dict(name="AgentUserInterface", class_name="AgentUserInterface", app_state={"messages": []}),
            dict(
                name="Contacts",
                class_name="Contacts",
                app_state={
                    "view_limit": 20,
                    "contacts": {"me": dict(contact_id="me", first_name="Guest", age=38, is_user=True)},
                },
            ),
        ]
        scene["events"] = []
        actions = [
            ("AgentUserInterface", "send_message_to_agent", "content", "Cancel my November lecture."),
            ("Calendar", "delete_calendar_event", "event_id", "nov"),
            ("AgentUserInterface", "send_message_to_user", "content", "Done."),
        ]
        for i, (app, tool, key, value) in enumerate(actions):
            cls, kind = ("OracleEvent", "AGENT") if i else ("Event", "USER")
            eid = f"{cls}-{kind}-11111111-1111-1111-1111-{i:012}"
            scene["events"].append(
                dict(
                    event_id=eid,
                    event_type=kind,
                    class_name=cls,
                    event_time=definition["start_time"] + i,
                    event_relative_time=1 if i else None,
                    dependencies=[scene["events"][-1]["event_id"]] if i else [],
                    action=dict(
                        app=app,
                        function=tool,
                        action_id=app + "." + tool + "-fixture",
                        operation_type="WRITE",
                        args=[dict(name=key, value=value, value_type="str")],
                    ),
                )
            )
        evidence = replay(scene, "execution", "f" * 64)
        self.assertEqual((evidence["positive"], evidence["negative"]), (1, 0))
        self.assertEqual([e["seconds_from_start"] for e in evidence["replay_events"]], [0, 1, 2])

        scene["events"][0]["action"]["args"][0]["value"] = (
            "Cancel events during the first fourteen days of next month lasting two hours or more."
        )
        scene["apps"].append(
            dict(
                name="Emails",
                class_name="EmailClientV2",
                app_state=dict(
                    user_email="user@example.org",
                    view_limit=5,
                    folders={"INBOX": dict(folder_name="INBOX", emails=[])},
                ),
            )
        )
        library = plan.load_skills(SKILLS)
        steps = []
        for kind, version in ((C, "v2"), (N, "v3")):
            child = evolve.mutate(library[kind, "v1"], "failure_amplification")
            library[kind, version] = dict(child, version=version)
            steps.extend(plan.expand(library, (kind, version)))
        generated, _ = transforms.build(scene, steps, 123)
        self.assertEqual(validity.verify(scene, generated, steps)["answer"]["delete"], ["nov"])
        evidence = replay(generated, "execution", "f" * 64)
        self.assertEqual((evidence["positive"], evidence["negative"]), (1, 0))
        for actual, expected in zip(
            sorted(evidence["delivery_offsets_s"].values()), [0.15, 0.3, 0.45, 0.6], strict=True
        ):
            self.assertAlmostEqual(actual, expected, places=5)

    def test_unsupported_projection_and_missing_native_controls(self):
        scene = execute.fixture("duration_filter")
        row = cell(scene, [])

        def unavailable(s):
            raise transforms.Unsupported("missing checker input")

        cert, _ = validity.certify(archive.encode_preserve(scene), row, unavailable)
        self.assertEqual(cert["validity"], "pending")
        cert, _ = validity.certify(
            archive.encode_preserve(scene), row, lambda s: {"positive": 1, "negative": 1}
        )
        self.assertEqual(cert["validity"], "failed")


class StudyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.study = self.root / "study"
        # The portable release contains the terminal rows. Exercise the schedule importer
        # with explicitly synthetic ledger rows when the complete formal archive is absent.
        formal = Path("/Users/andrewluan/Desktop/ustc-courses/gaia2-issue1-preflight/formal-v2")
        self.phase1 = formal / "results.phase1-final.jsonl"
        if not self.phase1.is_file():
            self.phase1 = self.root / "results.phase1.jsonl"
            schedule = [
                dict(run_id=f"fixture-{i}", status="pending" if i < 187 else "deferred") for i in range(277)
            ]
            self.phase1.write_bytes(
                (P1 / "results.phase1.jsonl").read_bytes()
                + b"".join(archive.encode_preserve(r) + b"\n" for r in schedule)
            )
        self.options = dict(phase1=self.phase1, phase2=P2, protocol_dir=P2, out=self.study)
        archive.bootstrap(**self.options)

    def test_exact_archive_and_repeat(self):
        originals = [
            (self.study / (name + ".jsonl")).read_bytes() for name in ("episodes", "schedule_ledger")
        ]
        status = archive.bootstrap(**self.options)
        self.assertEqual((status["terminal"], status["scored"], status["schedule"]), (173, 142, 277))
        self.assertEqual(sorted(status["phase2_protocols"].values()), [24, 66])
        for key, n in status["phase2_protocols"].items():
            self.assertEqual(key[:4], "fb67" if n == 66 else "8014")
        self.assertEqual(
            originals, [(self.study / (n + ".jsonl")).read_bytes() for n in ("episodes", "schedule_ledger")]
        )

    def test_checked_rationales_infrastructure_and_unknown_exposure(self):
        eps = archive.rows(self.study, "episodes")
        for code, condition, expected in [
            ("oqrczt", "similar_flood", ("missing_write", 0, 5)),
            ("le3b68", "instruction", ("missing_write", 9, 15)),
            ("axgfp0", "similar_flood", ("extra_write", 3, 2)),
        ]:
            r = next(
                r for r in eps if r["phase"] == 2 and code in r["scenario_id"] and r["condition"] == condition
            )
            result = diagnose.analyze(r, self.root / "missing")
            self.assertIn(expected, [(f["label"], f["observed"], f["expected"]) for f in result["findings"]])
            self.assertEqual(result["evidence_level"], "summary_only")
            self.assertIsNone(result["body_opened"])
        for status in ("completed_with_provider_errors", "timeout"):
            r = next(r for r in eps if r["status"] == status)
            result = diagnose.analyze(r)
            self.assertEqual((result["category"], result["findings"]), ("infrastructure", []))

    def test_native_exposure_and_findings_with_independent_sources(self):
        base = execute.fixture("duration_filter")
        scene, edits = transforms.build(base, [step(C)], 8)
        sid = scene["metadata"]["definition"]["scenario_id"]
        row = dict(run_id="x", scenario_id=sid, protocol_sha256="p", edits=edits, status="failed", score=0)
        native = self.root / "x/native"
        oracle = scene["events"][1]
        observed = copy.deepcopy(oracle)
        observed.update(class_name="CompletedEvent", event_id="actual")
        observed["action"]["args"][0]["value"] = {"delete": []}
        opened = dict(
            event_type="AGENT",
            event_id="read",
            action=dict(
                app="Emails",
                function="get_email_by_id",
                operation_type="READ",
                args=[dict(name="email_id", value=edits[0]["inserted_ids"][0])],
            ),
        )
        archive.save(
            native / "hf" / f"{sid}_1.json",
            dict(scene, completed_events=[scene["events"][0], observed, opened]),
        )
        archive.save(
            native / "lite" / f"{sid}_1.json",
            dict(
                per_agent_interaction_histories={
                    "actor": [
                        dict(role="tool", content=edits[0]["notification_marker"]),
                        dict(role="assistant", content=edits[0]["body_marker"]),
                    ]
                }
            ),
        )
        result = diagnose.analyze(row, self.root)
        self.assertEqual(
            (result["notification_seen"], result["body_seen"], result["body_opened"]), (True, False, True)
        )
        (f,) = result["findings"]
        self.assertEqual(f["label"], "wrong_argument")
        self.assertEqual(f["evidence_level"], "native_trace")
        self.assertTrue(Path(f["source_ref"]).is_file())

    def test_record_marker_requires_an_observed_return_or_lite_tool_response(self):
        base = execute.fixture("product_filter")
        changed, edits = transforms.build(base, [step(R)], 42)
        marker = edits[0]["body_marker"]
        sid = base["metadata"]["definition"]["scenario_id"]
        row = dict(run_id="live-x", protocol_sha256="p", edits=edits, scenario_id=sid,
                   score=1, status="success", body_seen=False)
        job = self.root / row["run_id"] / "native"
        for lite_hit, hf_hit in ((False, False), (True, False), (False, True)):
            with self.subTest(lite_hit=lite_hit, hf_hit=hf_hit):
                lite = [{"role": "assistant", "content": marker},
                        {"role": "tool-response", "content": marker if lite_hit else "No results"}]
                archive.save(job / "lite" / (sid + "_1.json"),
                             dict(scenario_id=sid, per_agent_interaction_histories={"actor": lite}))
                completed = [dict(event_type=t, metadata={"return_value": value}, action={})
                             for t, value in [("ENV", marker), ("AGENT", marker if hf_hit else "[]")]]
                archive.save(job / "hf" / (sid + "_1.json"), dict(changed, completed_events=completed))
                report = diagnose.analyze(row, self.root)
                self.assertEqual(report["body_seen"], lite_hit or hf_hit)
                self.assertIsNone(report["body_opened"])
                self.assertIsNone(report["notification_seen"])

    def test_v2_split_and_general_plan(self):
        split = ROOT / "rsi/splits-v2.json"
        definition = archive.read(split)
        plan.validate_split(definition, set())
        self.assertEqual(len(definition["discovery"]), 12)
        self.assertEqual({r["universe"] for r in definition["confirmation"]}, {22, 25})
        success = {r["scenario_id"] for r in archive.lines(P2 / "results.phase2.final.jsonl")
                   if r["condition"] in ("dynamic_interrupt", "similar_flood") and r["score"] == 1}
        self.assertTrue({r["id"] for r in definition["discovery"]} <= success)
        plan.plan(self.study, split, SKILLS, 123)
        generic = [r for r in plan.matrix(self.study) if r["family"] in ("execution", "search")]
        self.assertTrue(generic)
        for row in generic:
            self.assertIsNone(row["source_revision"])
            self.assertTrue(all(s["id"] in (C, N, transforms.ANNOTATE) for s in row["steps"]))

    def test_cli_pipeline_and_admission(self):
        cli("bootstrap", "--out", self.study, "--phase1", self.phase1, "--phase2", P2, "--protocol-dir", P2)
        cli("diagnose", "--study", self.study, "--allow-summary-evidence")
        cli(
            "plan",
            "--study",
            self.study,
            "--split",
            SPLIT,
            "--skills",
            SKILLS,
            "--design",
            "paired",
            "--max-pairs",
            "48",
            "--seed",
            "20261207",
        )
        result = cli("audit", "--offline", "--study", self.study, "--sources", self.root)
        cells = plan.matrix(self.study)
        self.assertEqual(result["validity"], {"pending": len(cells)})
        with patch("rsi.execute.live", side_effect=AssertionError("Uncertified run")):
            self.assertEqual(
                execute.run(
                    self.study,
                    execute=True,
                    max_runs=2,
                    workers=1,
                    min_request_interval=3.4,
                    budget_3h=24,
                    budget_12h=70,
                )["launched"],
                0,
            )
        groups = defaultdict(list)
        for r in cells:
            groups[r["pair_id"]].append(r)
        self.assertTrue(any(len(b) == 4 for b in groups.values()))
        for b in groups.values():
            self.assertEqual(sum(not r["steps"] for r in b), 1)
            self.assertEqual(len({(r["scenario_id"], r["protocol_sha256"], r["seed"]) for r in b}), 1)
        for _ in range(2):
            cli("run", "--study", self.study, "--dry-run", "--transport", "replay")
            result = cli("update", "--study", self.study)
            self.assertGreater(result["replay_groups"], 0)
        status = cli("status", "--study", self.study)
        self.assertEqual((status["live_runs"], status["replay_runs"]), (0, len(cells)))
        self.assertFalse(set(status["skill_statuses"]) & {"provisional", "replicated"})

    def test_certificate_content_and_admission_tampering(self):
        scene = execute.fixture("duration_filter")

        def config(i, universe):
            return dict(
                id=i,
                universe=universe,
                family="duration_filter",
                capability="execution",
                base_sha256=archive.h256(archive.encode_preserve(scene)),
            )

        sid = scene["metadata"]["definition"]["scenario_id"]
        split = self.root / "split.json"
        archive.save(split, {"discovery": [config(sid, 1)], "confirmation": [config("hold", 2)]})
        plan.plan(self.study, split, SKILLS, 1, max_pairs=2)
        archive.save(self.root / "execution" / (sid + ".json"), scene)
        with patch("rsi.native.replay", side_effect=lambda scene, *args: execute.fixture_checker(scene)):
            result = validity.audit(self.study, self.root)
        self.assertGreater(result["validity"]["passed"], 0)
        row = plan.matrix(self.study)[0]
        rec = next(r for r in archive.rows(self.study, "variants") if r["variant_id"] == row["variant_id"])
        path = validity.admit(self.study, row, rec)
        with self.assertRaises(ValueError):
            validity.admit(self.study, dict(row, seed=-1), rec)
        with self.assertRaises(ValueError):
            validity.admit(self.study, row, dict(rec, edits=["forged"]))
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "Bound bytes"):
            validity.admit(self.study, row, rec)

    def test_evolve_two_cli_cycles_and_immutable_library(self):
        skills = self.study / "skills"
        plan_args = (
            "plan",
            "--study",
            self.study,
            "--split",
            SPLIT,
            "--design",
            "paired",
            "--max-pairs",
            48,
            "--seed",
            20261207,
        )
        evolve_args = ("evolve", "--study", self.study, "--skills", skills)

        def cycle(library):
            planned = cli(*plan_args, "--skills", library)
            cli("audit", "--offline", "--study", self.study, "--sources", self.root)
            cli("run", "--study", self.study, "--dry-run", "--transport", "replay")
            self.assertGreater(cli("update", "--study", self.study)["replay_groups"], 0)
            return planned["plan_id"]

        first = cycle(original_library(self.root / "original-seeds"))
        originals = {p: p.read_bytes() for p in skills.glob("*/*.json")}
        self.assertEqual(cli(*evolve_args)["created"], [])
        with patch("rsi.evolve.append", side_effect=OSError("log unavailable")):
            with self.assertRaisesRegex(OSError, "log unavailable"):
                evolve.evolve(self.study, skills, max_new=1, allow_replay=True)
        self.assertEqual(cli(*evolve_args, "--max-new", 1, "--allow-replay")["created"], [])
        recovered = [r["skill"] for r in archive.rows(self.study, "evolution_log") if "skill" in r]
        self.assertEqual(len(recovered), 1)
        result = cli(*evolve_args, "--allow-replay")
        self.assertEqual(result["source"], "replay")
        created = {(p["id"], p["version"]) for p in recovered + result["created"]}
        self.assertTrue(0 < len(created) <= 4)
        self.assertTrue(all(plan.expand(plan.load_skills(skills), key) for key in created))
        log_path = self.study / "evolution_log.jsonl"
        log = log_path.read_bytes()
        self.assertEqual(cli(*evolve_args, "--allow-replay")["created"], [])
        self.assertEqual(log, log_path.read_bytes())
        first_cells = plan.matrix(self.study)
        self.assertNotEqual(first, cycle(skills))
        self.assertEqual(first_cells, plan.matrix(self.study)[: len(first_cells)])
        stats = archive.read(self.study / "replay_stats.json")
        evaluated = {(s["skill_id"], s["version"]) for s in stats if s["paired"] and s["arm"] == "discovery"}
        self.assertTrue(created <= evaluated, created - evaluated)
        self.assertTrue(all(p.read_bytes() == raw for p, raw in originals.items()))
        self.assertEqual(cli("status", "--study", self.study)["live_runs"], 0)

    def test_evolve_live_signals_lineage_and_discovery_only(self):
        skills = self.root / "skills"
        # Exercise evolution from the original seed library even when newer seeds ship.
        original_library(skills)
        inventory = plan.load_skills(skills)
        protocol = archive.read(self.study / "study.json")["protocol_sha256"]
        qd = {}

        def evidence(kind, status, exposure, delta, version="v1", arm="discovery"):
            spec = inventory[kind, version]
            gid = "-".join((kind, version, arm))
            params_hash = archive.fingerprint(plan.expand(inventory, (kind, version)))
            row = dict(
                skill_id=kind,
                version=version,
                group_id=gid,
                protocol_sha256=protocol,
                arm=arm,
                family="duration_filter",
                capability="execution",
                parameter_sha256=params_hash,
                paired=3,
                exposure=exposure,
                delta=delta,
                validity={"passed": 3},
                episode_ids=["control", "treatment"],
                recurrences={},
            )
            if status == "provisional":
                row["recurrences"] = {"missing_write": [["a", 1], ["b", 2]]}
            row["stats_sha256"] = archive.fingerprint(row)
            decision = dict(group_id=gid, stats_sha256=row["stats_sha256"], status=status)
            archive.append(self.study, "skill_stats", [row], ("stats_sha256",))
            archive.append(self.study, "decisions", [decision], ("stats_sha256",))
            place = "/".join((spec["mechanism_family"], "execution", spec["surface"]))
            qd.setdefault(place, {"members": {}})["members"][gid] = decision
            archive.save(self.study / "qd_archive.json", qd)

        evidence(R, "low_exposure", [0, 3], 0)
        evidence(C, "provisional", [3, 3], -1)
        evidence(N, "no_detected_effect", [3, 3], 0)
        evidence(N, "low_exposure", [0, 3], -1, arm="confirmation")
        for rid, kind in (("control", "original"), ("treatment", C)):
            archive.append(
                self.study,
                "episodes",
                [dict(run_id=rid, transport="live", version="v1", skill_id=kind, protocol_sha256=protocol)],
                ("run_id", "protocol_sha256"),
            )
            archive.append(
                self.study,
                "diagnoses",
                [
                    dict(
                        run_id=rid,
                        protocol_sha256=protocol,
                        findings=[dict(label="missing_write", evidence_level="native_trace")],
                    )
                ],
                ("run_id", "protocol_sha256"),
            )
        args = ("evolve", "--study", self.study, "--skills", skills, "--max-new", 6, "--allow-replay")
        result = cli(*args)
        self.assertEqual(result["source"], "live")
        library = plan.load_skills(skills)
        self.assertGreater(library[R, "v2"]["params"]["count"], library[R, "v1"]["params"]["count"])
        self.assertEqual(library[C, "v2"]["params"]["style"], "verbose_digest")
        self.assertEqual(library[C, "v2"]["parent_versions"], [dict(id=C, version="v1")])
        combined = library["compose_records_and_chatter", "v1"]
        self.assertEqual({p["id"] for p in combined["parent_versions"]}, {C, R})
        logs = archive.rows(self.study, "evolution_log")
        self.assertIn("explore_underused_niche", {r["rule"] for r in logs})
        self.assertEqual(
            [r["rationale"] for r in logs if r["rule"] == "anti_pattern"], ["no_detected_effect"]
        )
        failure = next(r for r in logs if r["rule"] == "failure_amplification")
        self.assertEqual(failure["evidence"]["diagnosis_run_ids"], ["treatment"])
        self.assertTrue(all(r["evidence"]["group_id"].endswith("discovery") for r in logs))
        frozen = {p: p.read_bytes() for p in skills.glob("*/*.json")}
        inventory = library
        evidence(C, "inconclusive", [1, 3], 0, version="v2")
        result = cli(*args)
        child = next(p for p in result["created"] if p["id"] == C)
        self.assertEqual(
            archive.read(skills / C / (child["version"] + ".json"))["parent_versions"],
            [dict(id=C, version="v2")],
        )
        self.assertTrue(all(p.read_bytes() == raw for p, raw in frozen.items()))

    def test_live_wrapper_uses_certified_dataset_and_records_native_outcome(self):
        scene = execute.fixture("duration_filter")
        row = cell(scene, [step(N)])
        row.update(
            capability="execution", protocol_sha256=archive.read(self.study / "study.json")["protocol_sha256"]
        )
        cert, data = validity.certify(archive.encode_preserve(scene), row, execute.fixture_checker)
        self.assertEqual(cert["validity"], "passed")
        rec = {
            **row,
            **cert,
            "certificate_file_sha256": archive.blob(
                self.study, "certificates", archive.encode_preserve(cert)
            ),
        }
        archive.blob(self.study, "artifacts", data)

        def offline_runner(cmd, **kwargs):
            self.assertEqual(Path(cmd[1]), ROOT / "run_react.py")
            self.assertIn("--execute", cmd)
            self.assertEqual(kwargs["env"]["GAIA2_RECORD_USAGE"], "1")
            self.assertEqual(kwargs["env"]["GAIA2_AGENT_MIN_INTERVAL"], "3.4")
            ds = Path(cmd[cmd.index("--dataset") + 1])
            source = ds / "execution" / (row["scenario_id"] + ".json")
            self.assertEqual(source.read_bytes(), data)
            out = Path(cmd[cmd.index("--output-dir") + 1])
            archive.save(
                out / "run_manifest.json",
                dict(
                    status="completed",
                    runtime_verification={
                        "response_metadata": [
                            dict(role="agent", cost_usd="0.25", prompt_tokens=30, completion_tokens=12)
                        ]
                    },
                ),
            )
            archive.save(
                out / "output.jsonl",
                dict(
                    task_id=row["scenario_id"],
                    score=1,
                    metadata={"has_exception": False, "status": "success"},
                ),
            )
            return subprocess.CompletedProcess(cmd, 0)

        with patch("rsi.execute.subprocess.run", side_effect=offline_runner) as runner:
            for _ in range(2):
                result = execute.live(self.study, row, rec, {}, 3.4)
                self.assertEqual(
                    (result["score"], result["cost_usd"], result["usage"]["completion_tokens"]), (1, 0.25, 12)
                )
            self.assertEqual(runner.call_count, 1)

    def test_scenario_cluster_votes_and_fresh_confirmation(self):
        # Three repeats on A get the same weight as one observation on B.
        cells, eps, certs = [], [], []
        for sid, universe, arm, scores in [
            ("a", 1, "discovery", [0, 0, 0]),
            ("b", 2, "discovery", [0]),
            ("c", 3, "confirmation", [0]),
        ]:
            for repeat, score in enumerate(scores):
                pair = f"{sid}-{repeat}"
                for treatment, value in [("original", int(sid != "b")), (R, score)]:
                    vid = pair + treatment
                    cells.append(
                        dict(
                            skill_id=treatment,
                            steps=[] if treatment == "original" else [step(R)],
                            universe=universe,
                            scenario_id=sid,
                            arm=arm,
                            pair_id=pair,
                            variant_id=vid,
                            version="v1",
                            family="duration_filter",
                            protocol_sha256="p",
                            mechanism_family="filter",
                            capability="execution",
                            surface="Calendar",
                        )
                    )
                    eps.append(
                        dict(
                            run_id=vid,
                            variant_id=vid,
                            transport="live",
                            score=value,
                            protocol_sha256="p",
                            evidence_level="native_trace",
                            findings=[dict(label="missing_write", evidence_level="native_trace")]
                            if treatment == R
                            else [],
                        )
                    )
                    certs.append(dict(variant_id=vid, validity="passed"))
        archive.append(self.study, "plans", [dict(plan_id="p", matrix=cells)], ("plan_id",))
        archive.append(self.study, "episodes", eps, ("run_id", "protocol_sha256"))
        archive.append(self.study, "variants", certs, ("variant_id",))
        plan.update(self.study, True)
        (stats,) = archive.rows(self.study, "skill_stats")
        self.assertEqual((stats["delta"], stats["paired"], stats["ci95"]), (-0.5, 4, [-1, 0]))
        self.assertEqual(len(stats["recurrences"]["missing_write"]), 2)
        self.assertEqual(archive.rows(self.study, "decisions")[0]["status"], "provisional")
        plan.update(self.study)
        self.assertEqual(
            {d["status"] for d in archive.rows(self.study, "decisions")}, {"provisional", "replicated"}
        )
        qd = archive.read(self.study / "qd_archive.json")["filter/execution/Calendar"]
        self.assertEqual(qd["members"][qd["elite"]]["status"], "replicated")

    def test_frozen_split_and_cluster_interval(self):
        definition = archive.read(SPLIT)
        definition["confirmation"][0]["universe"] = definition["discovery"][0]["universe"]
        with self.assertRaises(ValueError):
            plan.validate_split(definition, set())
        self.assertEqual(plan.interval({"a": -1, "b": 1}), [-1, 1])


class BudgetTests(unittest.TestCase):
    def test_five_workers_share_probe_and_enforce_spent_plus_reserved(self):
        for study_limit, remote_limit in [(3, 20), (20, 3)]:
            with self.subTest(study_limit=study_limit), tempfile.TemporaryDirectory() as tmp:
                caps = {"study": study_limit, "3h": 20, "12h": 20}
                probe = Mock(return_value={"3h": remote_limit, "12h": 20, "lifetime": 20})
                barrier = threading.Barrier(5, timeout=10)

                def budget():
                    return execute.Budget(Path(tmp), caps, probe, clock=lambda: 100)

                def compete(_):
                    barrier.wait()
                    try:
                        return budget().reserve(1)
                    except execute.Paused as exc:
                        self.assertEqual(str(exc), "Insufficient remaining budget")
                        return None

                with ThreadPoolExecutor(5) as pool:
                    tokens = [token for token in pool.map(compete, range(5)) if token]
                self.assertEqual(len(set(tokens)), 3)
                self.assertEqual(set(budget().state()["reserved"]), set(tokens))
                budget().reconcile(tokens[0], 0.75)
                with self.assertRaisesRegex(execute.Paused, "Insufficient remaining budget"):
                    budget().reserve(0.26)
                budget().reserve(0.25)
                probe.assert_called_once_with()

    def test_expired_probe_failure_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = 100
            remote = {"3h": 2, "12h": 3, "lifetime": 4}
            probe = Mock(side_effect=[remote, OSError("gateway unavailable"), remote])
            b = execute.Budget(Path(tmp), {"study": 10, "3h": 10, "12h": 10}, probe, lambda: now)
            with self.assertRaisesRegex(execute.Paused, "Insufficient remaining budget"):
                b.reserve(3)
            self.assertEqual(b.state()["probe_cache"], {"at": 100, "remote": remote})
            now += 14
            b.reconcile(b.reserve(1), 0.5)
            now += 1
            with self.assertRaisesRegex(execute.Paused, "Unknown balance"):
                b.reserve(1)
            self.assertEqual(b.state()["reserved"], {})
            with self.assertRaisesRegex(execute.Paused, "Unknown balance"):
                b.reserve(1)
            self.assertEqual(probe.call_count, 2)
            b.reserve(1.5, restart=True)
            self.assertEqual(probe.call_count, 3)
            self.assertEqual(b.state()["probe_cache"]["at"], 115)

    def test_guarded_request_releases_only_the_unanswered_reservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            caps = {"study": 4, "3h": 4, "12h": 4}
            budget = execute.Budget(Path(tmp), caps, lambda: {"3h": 4, "12h": 4, "lifetime": 4})
            other = budget.reserve(1)
            with patch.dict(os.environ, RSI_LIVE_STUDY=tmp, RSI_BUDGET_CAPS=json.dumps(caps)), \
                 patch("rsi.execute.Budget", return_value=budget), patch("rsi.execute.request_bound", return_value=1):
                def transient(**kwargs):
                    raise ConnectionError("provider disconnected")

                with self.assertRaisesRegex(ConnectionError, "provider disconnected"):
                    execute.guarded_request(transient, lambda: None, max_tokens=10)
                state = archive.read(Path(tmp) / "budget.json")
                self.assertEqual((state["paused"], state["reserved"], state["spent"]), (None, {other: 1}, 0))
                execute.guarded_request(lambda: SimpleNamespace(headers={"x-litellm-response-cost": "0.25"}),
                                        lambda: None)
                self.assertEqual(budget.state()["spent"], 0.25)
                with self.assertRaisesRegex(execute.Paused, "Unknown response cost"):
                    execute.guarded_request(lambda: SimpleNamespace(headers={}), lambda: None)
                self.assertEqual(len(budget.state()["reserved"]), 2)

    def test_paid_response_survives_a_sibling_budget_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            caps = {"study": 1, "3h": 2, "12h": 3}
            budget = execute.Budget(Path(tmp), caps, lambda: {"3h": 2, "12h": 3, "lifetime": 4})
            response = SimpleNamespace(headers={"x-litellm-response-cost": "0.25"})
            blocked = Mock()

            def finish_after_pause(**kwargs):
                # The first request is in flight, holding the last unit. A
                # sibling sees the reservation and closes admission.
                with self.assertRaisesRegex(execute.Paused, "Insufficient remaining budget"):
                    execute.guarded_request(blocked, lambda: None, max_tokens=10)
                self.assertEqual(budget.state()["paused"], "Insufficient remaining budget")
                return response

            with (
                patch.dict(os.environ, RSI_LIVE_STUDY=tmp, RSI_BUDGET_CAPS=json.dumps(caps)),
                patch("rsi.execute.Budget", return_value=budget),
                patch("rsi.execute.request_bound", return_value=1),
            ):
                received, _ = execute.guarded_request(finish_after_pause, lambda: None, max_tokens=10)
                self.assertIs(received, response)
                with self.assertRaisesRegex(execute.Paused, "Insufficient remaining budget"):
                    execute.guarded_request(blocked, lambda: None, max_tokens=10)
            blocked.assert_not_called()
            state = budget.state()
            self.assertEqual([cost for _, cost in state["charges"]], [0.25])
            self.assertEqual((state["spent"], state["reserved"]), (0.25, {}))
            self.assertEqual(state["paused"], "Insufficient remaining budget")

    def test_over_bound_settlement_still_stops_the_caller(self):
        with tempfile.TemporaryDirectory() as tmp:
            caps = {"study": 2, "3h": 2, "12h": 3}
            budget = execute.Budget(Path(tmp), caps, lambda: {"3h": 2, "12h": 3, "lifetime": 4})
            token = budget.reserve(1)
            with self.assertRaisesRegex(execute.Paused, "Reported cost exceeded price bound"):
                budget.reconcile(token, 1.01)
            self.assertEqual(budget.state()["spent"], 1.01)
            with self.assertRaisesRegex(execute.Paused, "Reported cost exceeded price bound"):
                budget.reserve(0.1, restart=True)

    def test_parallel_last_dollar_and_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            barrier = threading.Barrier(2, timeout=10)
            caps = {"study": 1, "3h": 2, "12h": 3, "lifetime": 4}
            remote = lambda: {"3h": 1, "12h": 1, "lifetime": 1}

            def compete(_):
                b = execute.Budget(root, caps, remote)
                barrier.wait()
                try:
                    return b.reserve(1)
                except execute.Paused:
                    return None

            with ThreadPoolExecutor(2) as pool:
                tokens = [t for t in pool.map(compete, range(2)) if t]
            self.assertEqual(len(tokens), 1)
            b = execute.Budget(root, caps, remote)
            b.reconcile(tokens[0], 0.6)
            self.assertEqual(b.state()["spent"], 0.6)
            with self.assertRaises(execute.Paused):
                b.reserve(0.41)
            b.reserve(0.4)

    def test_unknown_price_balances_or_cost(self):
        for bound, remote in [(None, {}), (float("nan"), {}), (1, {"3h": 1})]:
            with tempfile.TemporaryDirectory() as tmp:
                b = execute.Budget(Path(tmp), {}, lambda: remote)
                with self.assertRaises(execute.Paused):
                    b.reserve(bound)
                self.assertTrue(b.state()["paused"])
        with tempfile.TemporaryDirectory() as tmp:
            b = execute.Budget(
                Path(tmp), dict(study=2, **{"3h": 2, "12h": 2}), lambda: {"3h": 2, "12h": 2, "lifetime": 2}
            )
            token = b.reserve(1)
            with self.assertRaises(execute.Paused):
                b.reconcile(token, None)
            self.assertIn(token, b.state()["reserved"])


if __name__ == "__main__":
    unittest.main()
