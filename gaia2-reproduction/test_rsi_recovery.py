"""No network: exercise the supervisor with the real ledger and a controllable clock."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import rsi_recovery as recovery
from rsi import archive as a
from rsi import execute

CAP = {"study": 24, "3h": 30, "12h": 70, "lifetime": 100}
FULL = {"lifetime": 100, "3h": 30, "12h": 70}


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.study = Path(tmp.name).resolve() / "round"
        self.now = 100000.0
        self.delays = []
        self.rows = [{"protocol_sha256": "p", "variant_id": str(i)} for i in range(3)]
        a.save(self.study / "study.json", {"protocol_sha256": "p"})
        a.save(self.study / "protocols/p.json", {"study_cap_usd": 24, "agent_max_tokens": 2048})
        a.append(self.study, "plans", [{"plan_id": "x", "matrix": self.rows}], ("plan_id",))
        a.append(
            self.study,
            "variants",
            [dict(r, replay=[{"runtime_identity": "r"}]) for r in self.rows],
            ("variant_id",),
        )
        for target, value in (
            ("rsi_recovery.runtime_identity", "r"),
            ("rsi.execute.admit", None),
            ("rsi.execute.request_bound", 2.0),
        ):
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def advance(self, delay):
        self.delays.append(delay)
        self.assertLess(len(self.delays), 15)
        self.assertGreater(delay, 0)
        self.now += delay

    def run_tasks(self, live, probe, count=1, workers=1, sleep=None):
        with patch.object(execute, "live", side_effect=live):
            return recovery.run(
                self.study,
                cells=self.rows[:count],
                workers=workers,
                previous=[],
                ceiling=CAP,
                probe=probe,
                clock=lambda: self.now,
                sleep=sleep or self.advance,
            )

    def finish(self, row, error=None, score=None):
        rid = "live-" + row["variant_id"]
        job = self.study / "runs" / rid
        job.mkdir(parents=True, exist_ok=False)
        (job / "launched").touch()
        a.save(job / "native/run_manifest.json", {"request_counts": {error: 1} if error else {}})
        result = dict(
            row,
            transport="live",
            run_id=rid,
            score=score,
            status="completed_with_provider_errors" if error else "success",
        )
        a.save(job / "result.json", result)
        return result

    def test_timeout_quota_reset_and_no_duplicate_publication(self):
        calls = []

        def live(study, row, cert, caps, interval):
            calls.append(row["variant_id"])
            self.assertEqual(interval, 3.4)
            if len(calls) == 1:
                return self.finish(row, "agent_error_APITimeoutError")
            self.assertEqual(caps["study"], 22)
            self.assertEqual(caps["lifetime"], 98)
            return self.finish(row, score=1)

        def observe(delay):
            self.assertEqual(a.rows(self.study, "episodes"), [])
            self.assertEqual(calls, ["0"])
            self.assertTrue((self.study / "waiting.json").exists())
            self.advance(delay)

        probe = Mock(
            side_effect=[FULL, TimeoutError(), dict(FULL, lifetime=0), dict(FULL, **{"3h": 0}), FULL]
        )
        self.run_tasks(live, probe, count=2, sleep=observe)
        self.assertEqual(calls, ["0", "0", "1"])
        self.assertEqual(len(a.rows(self.study, "episodes")), 2)
        self.assertEqual(self.delays, [30, 30, 60, 120])
        self.assertFalse((self.study / "waiting.json").exists())
        self.assertEqual(recovery.holds(self.study), 2)
        self.assertEqual(self.run_tasks(live, probe, count=2)["launched"], 0)
        self.assertEqual(probe.call_count, 5)

    def test_crash_during_wait_then_restart(self):
        def stop(_):
            raise InterruptedError()

        with self.assertRaises(InterruptedError):
            self.run_tasks(
                lambda _, row, *args: self.finish(row, "agent_error_RateLimitError"), lambda: FULL, sleep=stop
            )
        self.assertEqual(recovery.holds(self.study), 0)
        self.assertTrue((self.study / "attempts/live-0/1/result.json").exists())
        self.run_tasks(
            lambda _, row, *args: self.finish(row, score=1), Mock(side_effect=[dict(FULL, lifetime=0), FULL])
        )
        self.assertEqual(len(a.rows(self.study, "episodes")), 1)
        self.assertEqual(self.delays, [30, 30])

    def test_concurrent_sibling_finishes_before_resume(self):
        barrier = threading.Barrier(2, timeout=10)
        calls = []

        def live(_, row, *args):
            vid = row["variant_id"]
            calls.append(vid)
            if calls.count(vid) == 1:
                barrier.wait()
                return (
                    self.finish(row, "agent_error_TimeoutError") if vid == "0" else self.finish(row, score=1)
                )
            self.assertEqual(vid, "0")
            self.assertEqual([r["variant_id"] for r in a.rows(self.study, "episodes")], ["1"])
            return self.finish(row, score=1)

        self.run_tasks(live, lambda: FULL, count=2, workers=2)
        self.assertEqual(sorted(calls), ["0", "0", "1"])
        self.assertEqual(len(a.rows(self.study, "episodes")), 2)

    def test_only_actor_timeouts_retry(self):
        for i, error in enumerate(
            ["judge_error_APITimeoutError", "agent_error_AuthenticationError", "agent_error_APITimeoutError"]
        ):
            row = self.rows[i]
            result = self.finish(row, error, score=0 if i == 2 else None)
            self.assertFalse(recovery.suspend(self.study, row, result, 2, self.now))
        self.assertEqual(len(a.rows(self.study, "episodes")), 3)
        self.assertEqual(recovery.holds(self.study), 0)

    def test_local_windows_expire_but_campaign_never_resets(self):
        prior = self.study.parent / "other"

        def set_prior(spent):
            a.save(
                prior / "budget.json",
                {"spent": spent, "reserved": {}, "charges": [[self.now - 10780, spent]]},
            )

        set_prior(29)
        caps, slots = recovery.admit_wave(
            self.study, [prior], CAP, 2, 3, lambda: FULL, lambda: self.now, self.advance
        )
        self.assertEqual((caps["lifetime"], caps["3h"], slots), (71, 30, 3))
        self.assertEqual(self.delays, [30])
        set_prior(99)
        with self.assertRaisesRegex(execute.Paused, "limit reached"):
            recovery.admit_wave(self.study, [prior], CAP, 2, 3, lambda: FULL, lambda: self.now, self.advance)

    def test_insufficient_balance_pause_clears_after_new_snapshot(self):
        b = execute.Budget(self.study, CAP, balances=lambda: dict(FULL, lifetime=0.1))
        with self.assertRaises(execute.Paused):
            b.reserve(2)
        b.pause("Insufficient remaining budget")
        result = self.finish(self.rows[0], "agent_error_Paused")
        self.assertTrue(recovery.suspend(self.study, self.rows[0], result, 2, self.now))

        def live(_, row, *args):
            budget = execute.Budget(self.study, CAP, balances=lambda: FULL)
            budget.reconcile(budget.reserve(2), 0.25)
            return self.finish(row, score=1)

        self.run_tasks(live, Mock(side_effect=[dict(FULL, lifetime=0), FULL]))
        self.assertEqual(b.state()["spent"], 0.25)
        self.assertIsNone(b.state()["paused"])
        self.assertEqual(b.state()["reserved"], {})

    def test_ambiguous_reservations_and_permanent_errors_stop(self):
        probe = Mock(side_effect=HTTPError("https://example.invalid", 403, "forbidden", {}, None))
        with self.assertRaises(HTTPError):
            self.run_tasks(None, probe)
        budget = execute.Budget(self.study, CAP, balances=lambda: FULL)
        token = budget.reserve(1)
        with self.assertRaisesRegex(execute.Paused, "reservations"):
            self.run_tasks(None, probe)
        self.assertEqual(budget.state()["reserved"], {token: 1})
        budget.release(token)
        budget.pause("Unknown response cost")
        with self.assertRaisesRegex(execute.Paused, "Unknown response cost"):
            self.run_tasks(None, probe)
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(self.delays, [])

    def test_timeout_hold_expires_only_from_rolling_allowances(self):
        result = self.finish(self.rows[0], "agent_error_APITimeoutError")
        self.assertTrue(recovery.suspend(self.study, self.rows[0], result, 2, self.now))
        caps, _ = recovery.remaining(self.study, [], CAP, self.now + 10801)
        self.assertEqual(caps, {"3h": 30, "12h": 68, "lifetime": 98, "study": 22})
        caps, _ = recovery.remaining(self.study, [], CAP, self.now + 86401)
        self.assertEqual(caps, {"3h": 30, "12h": 70, "lifetime": 98, "study": 22})

    def test_generic_server_error_requires_confirmed_depletion(self):
        for row, left, suspended in zip(self.rows, (50, 0, -0.01), (False, True, True), strict=True):
            result = self.finish(row, "agent_error_InternalServerError")
            probe = Mock(return_value=dict(FULL, lifetime=left))
            self.assertEqual(recovery.suspend(self.study, row, result, 2, self.now, probe), suspended)
            probe.assert_called_once_with()
        self.assertEqual(len(a.rows(self.study, "episodes")), 1)
        self.assertEqual(recovery.holds(self.study), 0)
