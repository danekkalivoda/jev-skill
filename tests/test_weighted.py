"""Offline end-to-end checks for planning, spillover and atomic mix reservations."""

import io
import json
import os
import sys
import tempfile
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

with mock.patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "skills/jev"), *sys.path]):
    import spawn

route = spawn.route
WEIGHTS = {"claude": 50, "codex": 30, "antigravity": 20}
POOL = [{"agent": "claude", "model": "sonnet", "effort": "medium"},
        {"agent": "codex", "model": "gpt-6-astra", "effort": "high"},
        {"agent": "antigravity", "model": "gemini-4-hydrogen-low"}]


class Weighted(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.spec = self.root / "spec.md"
        self.spec.write_text("Test task")
        self.log = self.root / "decisions.jsonl"
        self.tier = 0
        self.security = self.unclear = False
        for patch in (
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": temp.name, "JEV_SKIP_AGENT_HEALTH": "0",
                                         "JEV_LOG": str(self.log), "JEV_QUOTA_STATE": str(self.root / "quota.json")}),
            mock.patch.object(route, "LOG", self.log),
            mock.patch.object(route, "AGENTS", {}),
            mock.patch.object(route, "TOPICS", {"security": (1, "security")}),
            mock.patch.object(route, "PROVIDER", {}),
            mock.patch.object(route, "endpoint", return_value=("http://test", {}, "test")),
            mock.patch.object(route, "installed_skills", return_value={}),
            mock.patch.object(route, "ask_jev", side_effect=self.answers),
            mock.patch.object(route, "backend_is_up", return_value=True),
            mock.patch.object(spawn, "count_used", return_value=0),
            mock.patch.object(spawn, "start_worker", return_value=(None, "ctx_1")),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.configure()

    def configure(self, **overrides):
        settings = {"weights": WEIGHTS, "tiers": {str(n): POOL for n in range(4)}, "fallback": False,
                    "exclude_vendors": {"security": ["openai"]}, **overrides}
        warnings = []
        route.AGENTS = route.parse_agents(settings, route.TOPICS, warnings)
        self.assertEqual(warnings, [])

    def answers(self, tasks):
        result = {}
        for task in tasks:
            tid = task["id"]
            tier = task.get("test_tier", self.tier)
            result[f"tier:{tid}"] = {"score": tier, "confidence": 1, "probabilities": {str(tier): 1}}
            result[f"risky:{tid}"] = {"noul": 0}
            result[f"unclear:{tid}"] = {"noul": int(task.get("test_unclear", self.unclear))}
            result[f"topic:security:{tid}"] = {"noul": int(self.security)}
        return {"answers": result}

    def wave(self, *tasks):
        data = [{"id": str(i), "brief": "Test task", **task} for i, task in enumerate(tasks)]
        return route.route_tasks(data)["decisions"]

    def launch(self, *args, status=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = spawn.main(["--worktree", "current", "--task-title", "SUB: test", "--spec-file", str(self.spec),
                               "--brief", "Test task", *args])
        self.assertEqual(code, status, err.getvalue())
        return json.loads(out.getvalue()) if code == 0 else err.getvalue()

    def studio(self, **overrides):
        custom = {"launch": "studio", "model": "local-model", "health_url": "http://local.test",
                  "browser": False, "max_concurrent": 1, "when_down": POOL, "overflow": POOL}
        self.configure(tiers={"0": "studio"}, custom={"studio": custom}, claude_only={"browser": False}, **overrides)

    def test_hydrogen_opt_in_only(self):
        for tier, level in enumerate(("low", "medium", "high", "xhigh")):
            model = f"gemini-4-hydrogen-{level}"
            self.assertIn(model, route.CONFIG["agents"]["antigravity_models"])
            self.assertEqual(route.TIERS[tier]["antigravity"]["model"], f"gemini-4-neon-{level}")
            self.configure(tiers={str(tier): {"agent": "antigravity", "model": model}})
            self.assertEqual(self.wave({"test_tier": tier})[0]["model"], model)

    def test_independent_tiers_and_preview_only(self):
        tasks = [{"test_tier": n} for _ in range(10) for n in range(4)]
        wave = self.wave(*tasks)
        self.assertEqual(wave, self.wave(*tasks))
        for tier in range(4):
            picks = [d for d in wave if d["tier"] == tier]
            self.assertEqual(Counter(d["agent"] for d in picks), {"claude": 5, "codex": 3, "antigravity": 2})
            self.assertEqual([d["agent"] for d in picks[:2]], ["claude", "codex"])
            self.assertTrue(all(d["alternate"]["agent"] != d["agent"] for d in picks))
        self.assertFalse(route.balance_path().exists())

    def test_weights_replace_and_precedence_and_stale_state(self):
        base = {"weights": WEIGHTS}
        route.merge_agents(base, {"weights": {"codex": 2}})
        self.assertEqual(base["weights"], {"codex": 2})
        self.launch()
        self.assertEqual(self.wave({})[0]["agent"], "codex")
        self.configure(tiers={"0": {"pool": [{**POOL[0], "weight": 4}, *POOL[1:]], "weights": {"claude": 100, "codex": 0}}})
        pick = self.wave({})[0]
        self.assertEqual([p["weight"] for p in pick["weighted_pool"]], [4, 20])
        self.assertEqual(pick["agent"], "antigravity")
        self.configure(weights={"claude": 51, "codex": 30, "antigravity": 20})
        self.assertEqual(self.wave({})[0]["agent"], "claude")

    def test_no_credit_for_clarification_escalation_or_dry_run(self):
        wave = self.wave({"test_unclear": True}, {"attempt": 1, "prev_tier": 3, "max_tier": 0}, {})
        self.assertTrue(wave[0]["clarify_first"])
        self.assertTrue(wave[1]["escalate_to_user"])
        self.assertEqual(wave[2]["agent"], "claude")
        self.unclear = True
        self.launch(status=2)
        self.unclear = False
        self.launch("--dry-run")
        self.assertFalse(route.balance_path().exists())
        self.launch()
        before = route.balance_path().read_bytes()
        self.assertEqual(self.launch("--dry-run")["agent"], "codex")
        self.assertEqual(self.wave({})[0]["agent"], "codex")
        self.assertEqual(route.balance_path().read_bytes(), before)

    def test_parallel_reservations_and_quota_writers(self):
        pool = self.wave({})[0]["weighted_pool"]

        def reserve(i):
            with spawn.reserve_pool(0, pool) as pick:
                route.mark_exhausted("test", str(i))
                return pick["agent"]

        with ThreadPoolExecutor(max_workers=10) as workers:
            counts = Counter(workers.map(reserve, range(50)))
        self.assertEqual(counts, {"claude": 25, "codex": 15, "antigravity": 10})
        self.assertEqual(len(route.load_quota_state()), 50)
        self.assertEqual(list(route.balance_snapshot().values()), [[0, 0, 0]])

    def test_refund_preserves_an_interleaved_success(self):
        pool = self.wave({})[0]["weighted_pool"]

        def fail(*args, **kwargs):
            with spawn.reserve_pool(0, pool) as other:
                self.assertEqual(other["agent"], "codex")
            raise spawn.OrcaError("launch failed")

        spawn.start_worker.side_effect = fail
        self.assertIn("launch failed", self.launch(status=1))
        self.assertEqual(list(route.balance_snapshot().values()), [[50, -70, 20]])
        self.assertEqual(self.wave({})[0]["agent"], "claude")

    def test_implicit_retry_ignores_dry_run_and_rotation(self):
        self.launch()
        self.assertEqual(self.launch("--dry-run")["agent"], "codex")
        self.launch("--use-alternate", "--dry-run")
        self.assertFalse(route.load_quota_state())
        self.assertEqual(self.launch("--use-alternate")["agent"], "codex")
        self.assertEqual(set(route.load_quota_state()), {"claude:sonnet"})

    def test_explicit_retry_uses_the_named_actual_dispatch(self):
        self.launch("--use-alternate", status=1)
        self.launch("--use-alternate", "--failed-dispatch", "missing", status=1)
        self.assertFalse(route.load_quota_state())
        self.launch()
        spawn.start_worker.return_value = (None, "ctx_2")
        self.launch()
        retry = self.launch("--use-alternate", "--failed-dispatch", "ctx_1")
        self.assertEqual(set(route.load_quota_state()), {"claude:sonnet"})
        self.assertNotEqual(retry["agent"], "claude")

    def test_exclusions_quota_and_strict_exhaustion(self):
        self.security = True
        picks = self.wave(*([{}] * 14))
        self.assertEqual(Counter(d["agent"] for d in picks), {"claude": 10, "antigravity": 4})
        self.assertTrue(all(d["alternate"]["agent"] != "codex" for d in picks))
        route.mark_exhausted("claude", "sonnet")
        self.assertEqual(self.launch()["agent"], "antigravity")
        route.mark_exhausted("antigravity")
        before = route.balance_snapshot()
        self.assertIn("no eligible candidate", self.launch(status=2))
        self.assertEqual(route.balance_snapshot(), before)
        route.clear_exhausted("all")
        self.security = False
        self.assertEqual(self.launch()["agent"], "claude")

    def test_cross_vendor_and_browser_rules(self):
        self.configure(cross_vendor_review={"order": POOL})
        self.launch()
        review = self.wave({"kind": "review", "reviews": "ctx_1"})[0]
        self.assertEqual(review["agent"], "codex")
        self.assertEqual(review["alternate"]["agent"], "antigravity")
        self.configure(custom={"local": {"launch": "local", "browser": False}}, claude_only={"browser": False},
                       tiers={"0": [{"agent": "local", "weight": 500}, *POOL]})
        self.assertEqual(self.wave({"browser": True})[0]["agent"], "codex")

    def test_full_custom_reviewer_cannot_spill_back_to_the_author(self):
        self.studio(cross_vendor_review={"order": ["studio"]})
        route.log_entry({"source": "spawn", "dispatchId": "author", "actual": {"agent": "claude", "model": "opus"}})
        spawn.count_used.return_value = 1
        review = self.launch("--reviews", "author", "--kind", "review")
        self.assertEqual(review["agent"], "codex")

    def test_remote_spill_keeps_tier_zero_and_explicit_effort(self):
        self.studio()
        with mock.patch.object(spawn, "remote_accepts_terminal", return_value=False):
            pick = self.launch("--on", "server")
        self.assertEqual((pick["tier"], pick["model"], pick["effort"]), (0, "sonnet", "medium"))
        self.assertEqual(pick["why"], "remote_terminal_unsupported")
        spawn.count_used.assert_not_called()

    def test_disabled_or_invalid_pool_never_falls_through_to_defaults(self):
        warnings = []
        route.AGENTS = route.parse_agents({"tiers": {"0": [{"agent": "codex", "weight": 0},
                                                          {"agent": "claude", "weight": -1}]}}, {}, warnings)
        self.assertTrue(warnings)
        self.assertIn("no eligible candidate", self.launch(status=2))
        spawn.start_worker.assert_not_called()
        self.assertFalse(route.balance_path().exists())

    def test_retry_after_studio_recovers_identifies_the_cloud_worker(self):
        self.studio()
        route.backend_is_up.return_value = False
        self.assertEqual(self.launch()["agent"], "claude")
        route.backend_is_up.return_value = True
        self.assertEqual(self.launch("--use-alternate")["agent"], "codex")
        self.assertEqual(set(route.load_quota_state()), {"claude:sonnet"})

    def test_studio_does_not_consume_cloud_share_and_overflow_keeps_specs(self):
        self.studio()
        self.assertEqual(self.launch()["agent"], "studio")
        self.assertFalse(route.balance_path().exists())
        spawn.count_used.return_value = 1
        self.assertEqual(self.launch("--dry-run")["agent"], "claude")
        self.assertFalse(route.balance_path().exists())
        first = self.launch()
        self.assertEqual(first["chain"], [{"agent": "studio", "why": "overflow", "next": "claude"}])
        self.assertEqual((first["model"], first["effort"]), ("sonnet", "medium"))
        spawn.count_used.return_value = 0
        spawn.start_worker.return_value = (None, "ctx_3")
        self.assertEqual(self.launch()["agent"], "studio")
        route.backend_is_up.return_value = False
        second = self.launch()
        self.assertEqual((second["agent"], second["model"], second["effort"]), ("codex", "gpt-6-astra", "high"))
        self.assertEqual(spawn.start_worker.call_args.kwargs["effort"], "high")

    def test_studio_skip_and_overflow_apply_filters_and_retry(self):
        self.studio(exclude_vendors={"security": ["local", "openai"]})
        self.security = True
        self.assertEqual(self.launch()["agent"], "claude")
        self.security = False
        route.mark_exhausted("claude")
        self.assertEqual(self.launch("--browser")["agent"], "codex")
        self.security = True
        self.studio()
        spawn.count_used.return_value = 1
        self.assertEqual(self.launch()["model"], "gemini-4-hydrogen-low")
        self.assertIn("no eligible candidate", self.launch("--use-alternate", status=2))
        self.assertIn("antigravity:gemini-4-hydrogen-low", route.load_quota_state())
