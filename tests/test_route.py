"""Offline checks that default routing (no settings file) keeps its tier decisions.

Run: python3 -m unittest discover tests
No network: decide() gets fixed Jev answers. HOME points at an empty folder so no shell profile,
settings file or Codex cache is read.
"""

import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path

EMPTY = tempfile.mkdtemp()
os.environ.update({"HOME": EMPTY, "XDG_CONFIG_HOME": EMPTY, "JEV_PROVIDER": "typesafe",
                   "JEV_LOG": os.path.join(EMPTY, "log.jsonl"), "JEV_QUOTA_STATE": os.path.join(EMPTY, "quota.json")})
os.environ.pop("JEV_SETTINGS", None)
os.chdir(EMPTY)  # no .jev.json above the working directory

spec = importlib.util.spec_from_file_location("route", Path(__file__).resolve().parents[1] / "skills/jev/route.py")
route = importlib.util.module_from_spec(spec)
spec.loader.exec_module(route)


def answers(probabilities, confidence=0.8, risky=0.1, unclear=0.1, tid="t"):
    return {
        f"tier:{tid}": {"score": 1.0, "confidence": confidence, "probabilities": {str(k): v for k, v in enumerate(probabilities)}},
        f"risky:{tid}": {"noul": risky},
        f"unclear:{tid}": {"noul": unclear},
    }


MECHANICAL = [0.85, 0.1, 0.05, 0.0]
HARD = [0.05, 0.2, 0.6, 0.15]  # covers at tier 2, with a real chance of tier 1
FRONTIER_LEANING_HARD = [0.0, 0.05, 0.4, 0.55]  # covers at tier 3, P(tier <= 2) 0.45
FRONTIER = [0.0, 0.05, 0.3, 0.65]  # covers at tier 3, P(tier <= 2) 0.35
STANDARD = [0.1, 0.75, 0.15, 0.0]


class DefaultRouting(unittest.TestCase):
    def tier(self, task=None, **kwargs):
        probabilities = kwargs.pop("probabilities")
        return route.decide(task or {"id": "t"}, answers(probabilities, **kwargs), None)

    def test_settings_are_default(self):
        self.assertEqual((route.QUALITY, route.TOPICS, route.SETTINGS_WARNINGS), (0, {}, []))

    def test_mechanical(self):
        self.assertEqual(self.tier(probabilities=MECHANICAL)["tier"], 0)

    def test_hard_drops_to_standard(self):
        self.assertEqual(self.tier(probabilities=HARD)["tier"], 1)

    def test_hard_kept_when_somewhat_risky(self):
        self.assertEqual(self.tier(probabilities=HARD, risky=0.5)["tier"], 2)

    def test_risky_floor(self):
        self.assertEqual(self.tier(probabilities=MECHANICAL, risky=0.8)["tier"], 2)

    def test_frontier_drops_to_hard(self):
        self.assertEqual(self.tier(probabilities=FRONTIER_LEANING_HARD)["tier"], 2)

    def test_frontier_kept(self):
        self.assertEqual(self.tier(probabilities=FRONTIER)["tier"], 3)

    def test_low_confidence_drops_one(self):
        self.assertEqual(self.tier(probabilities=STANDARD, confidence=0.2)["tier"], 0)

    def test_unclear_asks_first(self):
        self.assertTrue(self.tier(probabilities=STANDARD, unclear=0.95)["clarify_first"])

    def test_fallback(self):
        decision = route.decide({"id": "t"}, None, "timeout")
        self.assertEqual((decision["tier"], decision["skill_hint"]), (1, None))

    def test_orchestrator_floor(self):
        self.assertEqual(self.tier({"id": "t", "min_tier": 3}, probabilities=MECHANICAL)["tier"], 3)

    def test_retry_at_top_escalates(self):
        decision = self.tier({"id": "t", "attempt": 1}, probabilities=FRONTIER)
        self.assertEqual((decision["tier"], decision["escalate_to_user"]), (3, True))

    def test_models(self):
        decision = self.tier(probabilities=HARD, risky=0.5)
        self.assertEqual(decision["claude"], {"model": "opus"})
        self.assertEqual(decision["codex"], {"model": "gpt-6-sol", "reasoning_effort": "high"})


    def test_frontier_claude_fallback(self):
        decision = self.tier(probabilities=FRONTIER)
        self.assertEqual(decision["tier"], 3)
        self.assertEqual(decision["claude"]["fallback"], ["opus"])


class RetryAndCap(unittest.TestCase):
    def decide(self, task, probabilities=STANDARD, **kwargs):
        return route.decide({"id": "t", **task}, answers(probabilities, **kwargs), None)

    def test_without_prev_tier_retry_is_unchanged(self):
        self.assertEqual(self.decide({"attempt": 1})["tier"], 2)  # fresh tier 1 + 1

    def test_prev_tier_steps_up_from_failed_tier(self):
        decision = self.decide({"attempt": 1, "prev_tier": 1}, probabilities=FRONTIER)
        self.assertEqual((decision["tier"], decision["escalate_to_user"]), (3, False))  # fresh tier 3 is already above
        decision = self.decide({"attempt": 1, "prev_tier": 1}, probabilities=STANDARD)
        self.assertEqual((decision["tier"], decision["escalate_to_user"]), (2, False))
        self.assertTrue(any("tier 1 failed" in line for line in decision["reasons"]))

    def test_prev_tier_does_not_double_count(self):
        # old behaviour would give 0 + 2 = 2 here; the failed tier was 0, so 1 is enough
        self.assertEqual(self.decide({"attempt": 2, "prev_tier": 0}, probabilities=MECHANICAL)["tier"], 1)

    def test_prev_tier_below_fresh_keeps_fresh(self):
        self.assertEqual(self.decide({"attempt": 1, "prev_tier": 0}, probabilities=FRONTIER)["tier"], 3)

    def test_escalates_only_when_prev_tier_is_top(self):
        self.assertFalse(self.decide({"attempt": 1, "prev_tier": 2}, probabilities=FRONTIER)["escalate_to_user"])
        self.assertTrue(self.decide({"attempt": 1, "prev_tier": 3}, probabilities=STANDARD)["escalate_to_user"])

    def test_prev_tier_ignored_on_first_attempt_and_when_invalid(self):
        self.assertEqual(self.decide({"prev_tier": 2})["tier"], 1)
        self.assertEqual(self.decide({"attempt": 1, "prev_tier": 7})["tier"], 2)

    def test_max_tier_caps_and_logs_reason(self):
        decision = self.decide({"max_tier": 1, "max_tier_reason": "user wants sonnet"}, probabilities=FRONTIER)
        self.assertEqual(decision["tier"], 1)
        self.assertTrue(any("user wants sonnet" in line for line in decision["reasons"]))

    def test_max_tier_wins_over_min_tier(self):
        decision = self.decide({"min_tier": 3, "max_tier": 1}, probabilities=MECHANICAL)
        self.assertEqual(decision["tier"], 1)
        self.assertTrue(any("overrides orchestrator floor" in line for line in decision["reasons"]))

    def test_max_tier_caps_retry(self):
        self.assertEqual(self.decide({"attempt": 1, "prev_tier": 1, "max_tier": 1})["tier"], 1)

    def test_max_tier_on_fallback(self):
        self.assertEqual(route.decide({"id": "t", "max_tier": 0}, None, "down")["tier"], 0)


def load_settings(user=None, project=None):
    """Run the settings loader on temp files. Returns (quality, topics, agents, warnings)."""
    folder = Path(tempfile.mkdtemp())
    env = {"JEV_SETTINGS": str(folder / "user.json")}
    if user is not None:
        (folder / "user.json").write_text(json.dumps(user))
    work = folder / "project/sub"
    work.mkdir(parents=True)
    if project is not None:
        (folder / "project/.jev.json").write_text(json.dumps(project))
    before = os.getcwd()
    os.chdir(work)
    try:
        with mock.patch.dict(os.environ, env):
            return route.load_all_settings()
    finally:
        os.chdir(before)


DAN = {
    "topics": {"security": 2, "visual": {"weight": 2, "description": "visual design"}},
    "agents": {
        "tiers": {"0": "codex", "1": "codex", "2": "claude", "3": "claude"},
        "claude_only": {"topics": ["security", "visual"]},
    },
}


class AgentSettings(unittest.TestCase):
    def test_no_section_is_unconfigured(self):
        _, _, agents, warnings = load_settings({"quality": 1})
        self.assertFalse(agents["configured"])
        self.assertEqual(warnings, [])
        self.assertFalse(route.AGENTS["configured"])

    def test_dan_config_parses_cleanly(self):
        _, _, agents, warnings = load_settings(DAN)
        self.assertEqual(warnings, [])
        self.assertTrue(agents["configured"])
        self.assertEqual({tier: spec["agent"] for tier, spec in agents["tiers"].items()}, {0: "codex", 1: "codex", 2: "claude", 3: "claude"})
        self.assertEqual(agents["claude_only_topics"], ["security", "visual"])
        self.assertEqual(agents["claude_only_kinds"], ["review", "check", "critic", "advisor"])
        self.assertTrue(agents["fallback"])

    def test_project_wins_per_tier_and_replaces_lists(self):
        project = {"agents": {"tiers": {"1": {"agent": "claude"}, "2": {"agent": "codex", "model": "astra", "effort": "high"}},
                              "claude_only": {"kinds": ["review"]}, "fallback": False}}
        _, _, agents, warnings = load_settings(DAN, project)
        self.assertEqual(warnings, [])
        self.assertEqual(agents["tiers"][0]["agent"], "codex")  # untouched user value
        self.assertEqual(agents["tiers"][1]["agent"], "claude")
        self.assertEqual(agents["tiers"][2], {"agent": "codex", "model": "astra", "effort": "high"})
        self.assertEqual(agents["claude_only_kinds"], ["review"])
        self.assertEqual(agents["claude_only_topics"], ["security", "visual"])
        self.assertFalse(agents["fallback"])

    def test_default_agent_and_read_only_tiers(self):
        _, _, agents, warnings = load_settings({"agents": {"default": "codex", "read_only": {"tiers": {"2": "claude"}}}})
        self.assertEqual(warnings, [])
        self.assertEqual(agents["default"], "codex")
        self.assertEqual(agents["read_only_tiers"][2]["agent"], "claude")

    def test_claude_only_browser_switch(self):
        _, _, agents, warnings = load_settings({"agents": {}})
        self.assertTrue(agents["claude_only_browser"])  # on by default
        self.assertEqual(warnings, [])
        _, _, agents, warnings = load_settings({"agents": {"claude_only": {"browser": False}}})
        self.assertFalse(agents["claude_only_browser"])
        self.assertEqual(warnings, [])
        _, _, agents, warnings = load_settings({"agents": {"claude_only": {"browser": "yes"}}})
        self.assertTrue(agents["claude_only_browser"])
        self.assertIn("browser must be true or false", "\n".join(warnings))

    def test_invalid_values_warn_and_are_skipped(self):
        bad = {"agents": {
            "default": "gemini",
            "tiers": {"0": "gemini", "7": "codex", "x": "codex", "1": {"agent": "codex", "model": "opus"},
                      "2": {"agent": "claude", "model": "sol"}, "3": {"agent": "codex", "effort": "turbo"}},
            "claude_only": {"topics": ["nonsense"], "kinds": "review"},
            "fallback": "yes", "bogus": 1}}
        _, _, agents, warnings = load_settings(bad)
        text = "\n".join(warnings)
        for needle in ("default", "tier 0", "tier key 7", "tier key x", "tier 1", "tier 2", "tier 3", "nonsense", "kinds", "fallback", "bogus"):
            self.assertIn(needle, text)
        self.assertEqual(agents["tiers"], {})
        self.assertEqual(agents["default"], "claude")

    def test_agents_not_an_object(self):
        _, _, agents, warnings = load_settings({"agents": ["codex"]})
        self.assertFalse(agents["configured"])
        self.assertTrue(any("agents must be an object" in line for line in warnings))


def with_agents(settings, topics=None):
    """Context manager: route uses the agent settings parsed from `settings`."""
    _, parsed_topics, agents, _ = load_settings(settings)
    stack = contextlib.ExitStack()
    stack.enter_context(mock.patch.object(route, "AGENTS", agents))
    stack.enter_context(mock.patch.object(route, "TOPICS", topics if topics is not None else parsed_topics))
    return stack


class AgentChoice(unittest.TestCase):
    def decide(self, settings, task=None, probabilities=STANDARD, topic=None, **kwargs):
        data = answers(probabilities, **kwargs)
        data["topic:security:t"] = {"noul": 0.1 if topic is None else topic}
        data["topic:visual:t"] = {"noul": 0.1}
        with with_agents(settings, {"security": (1, "security work"), "visual": (1, "visual work")}):
            return route.decide({"id": "t", **(task or {})}, data, None)

    def test_default_output_unchanged_except_new_fields(self):
        decision = route.decide({"id": "t"}, answers(STANDARD), None)
        self.assertEqual((decision["agent"], decision["model"], decision["effort"], decision["alternate"]), ("claude", "sonnet", None, None))
        self.assertFalse(any(line.startswith("agent ") for line in decision["reasons"]))
        self.assertEqual(decision["claude"], {"model": "sonnet"})

    def test_configured_agents_never_change_tier(self):
        for probabilities in (MECHANICAL, STANDARD, HARD, FRONTIER_LEANING_HARD, FRONTIER):
            for extra in ({}, {"min_tier": 2}, {"attempt": 1, "prev_tier": 1}, {"max_tier": 1}):
                plain = route.decide({"id": "t", **extra}, answers(probabilities), None)
                routed = self.decide(DAN, extra, probabilities)
                self.assertEqual(routed["tier"], plain["tier"])
                self.assertEqual(routed["claude"], plain["claude"])
                self.assertEqual(routed["codex"], plain["codex"])

    def test_tier_one_goes_to_codex_with_claude_alternate(self):
        decision = self.decide(DAN)
        self.assertEqual(decision["tier"], 1)
        self.assertEqual((decision["agent"], decision["model"], decision["effort"]), ("codex", "gpt-6-sol", "medium"))
        self.assertEqual(decision["alternate"], {"agent": "claude", "model": "sonnet", "effort": None})
        self.assertTrue(any(line.startswith("agent codex") for line in decision["reasons"]))

    def test_tier_two_stays_claude_with_codex_alternate(self):
        decision = self.decide(DAN, probabilities=HARD, risky=0.5)
        self.assertEqual(decision["tier"], 2)
        self.assertEqual((decision["agent"], decision["model"], decision["effort"]), ("claude", "opus", None))
        self.assertEqual(decision["alternate"], {"agent": "codex", "model": "gpt-6-sol", "effort": "high"})

    def test_model_and_effort_override(self):
        settings = {"agents": {"tiers": {"2": {"agent": "codex", "model": "astra", "effort": "xhigh"}, "1": {"agent": "codex", "model": "gpt-6.2-sol"}}}}
        decision = self.decide(settings, probabilities=HARD, risky=0.5)
        self.assertEqual((decision["agent"], decision["model"], decision["effort"]), ("codex", "gpt-6-astra", "xhigh"))
        decision = self.decide(settings)
        self.assertEqual((decision["model"], decision["effort"]), ("gpt-6.2-sol", "medium"))

    def test_claude_model_override(self):
        decision = self.decide({"agents": {"tiers": {"1": {"agent": "claude", "model": "opus", "effort": "high"}}}})
        self.assertEqual((decision["agent"], decision["model"], decision["effort"]), ("claude", "opus", "high"))
        self.assertEqual(decision["alternate"]["agent"], "codex")

    def test_reviews_stay_on_claude(self):
        for kind in ("review", "Check", "critic", "advisor"):
            decision = self.decide(DAN, {"kind": kind})
            self.assertEqual((decision["agent"], decision["model"], decision["alternate"]), ("claude", "sonnet", None), kind)
            self.assertTrue(any("kind" in line for line in decision["reasons"] if line.startswith("agent ")))

    def test_reviews_exception_can_be_turned_off(self):
        settings = {"agents": {"tiers": {"1": "codex"}, "claude_only": {"kinds": []}}}
        self.assertEqual(self.decide(settings, {"kind": "review"})["agent"], "codex")

    def test_topic_match_stays_on_claude(self):
        decision = self.decide(DAN, topic=0.9)
        self.assertEqual((decision["agent"], decision["alternate"]), ("claude", None))
        self.assertTrue(any("security" in line for line in decision["reasons"] if line.startswith("agent ")))
        self.assertEqual(self.decide(DAN, topic=0.2)["agent"], "codex")

    def test_unknown_topics_stay_on_claude(self):
        with with_agents(DAN, {"security": (2, "security work")}):
            decision = route.decide({"id": "t"}, None, "jev down")
        self.assertEqual((decision["tier"], decision["agent"]), (1, "claude"))

    def test_unknown_topics_do_not_matter_without_topic_exceptions(self):
        settings = {"agents": {"tiers": {"1": "codex"}}}
        with with_agents(settings, {}):
            self.assertEqual(route.decide({"id": "t"}, None, "jev down")["agent"], "codex")

    def test_read_only_tasks_use_their_own_tiers(self):
        settings = {"agents": {"tiers": {"1": "claude"}, "read_only": {"tiers": {"1": "codex"}}}}
        self.assertEqual(self.decide(settings)["agent"], "claude")
        self.assertEqual(self.decide(settings, {"read_only": True})["agent"], "codex")

    def test_task_agent_wins(self):
        decision = self.decide(DAN, {"agent": "claude", "agent_reason": "user asked"})
        self.assertEqual((decision["agent"], decision["alternate"]), ("claude", None))
        self.assertTrue(any("user asked" in line for line in decision["reasons"]))
        decision = self.decide(DAN, {"agent": "codex", "kind": "review"})
        self.assertEqual(decision["agent"], "codex")
        self.assertEqual(self.decide(DAN, {"agent": "gemini"})["agent"], "codex")  # invalid value is ignored

    def test_claude_only_tasks_never_get_alternate(self):
        for tier_probabilities in (STANDARD, FRONTIER):
            decision = self.decide(DAN, {"kind": "review"}, probabilities=tier_probabilities)
            self.assertEqual((decision["agent"], decision["alternate"]), ("claude", None))
        decision = self.decide(DAN, probabilities=HARD, risky=0.5, topic=0.7)
        self.assertEqual((decision["tier"], decision["agent"], decision["alternate"]), (2, "claude", None))

    def test_missing_topic_score_stays_on_claude(self):
        settings = {"agents": {"tiers": {"1": "codex"}, "claude_only": {"topics": ["security", "visual"]}}}
        data = answers(STANDARD)
        data["topic:security:t"] = {"noul": 0.1}  # visual has no answer
        with with_agents(settings, {"security": (1, "s"), "visual": (1, "v")}):
            decision = route.decide({"id": "t"}, data, None)
        self.assertEqual((decision["agent"], decision["alternate"]), ("claude", None))
        self.assertTrue(any("visual unknown" in line for line in decision["reasons"]))

    def test_kind_is_normalized(self):
        for kind in ("Review ", "code-review", "PR_check", "final critic pass"):
            self.assertEqual(self.decide(DAN, {"kind": kind})["agent"], "claude", kind)
        self.assertEqual(self.decide(DAN, {"kind": "implementation"})["agent"], "codex")
        self.assertEqual(self.decide(DAN, {"kind": "preview"})["agent"], "codex")

    def test_browser_task_stays_on_claude(self):
        studio = {"agents": {"custom": {"studio": {"launch": "claude-studio qwen-flash", "model": "qwen-flash"}},
                             "tiers": {"0": "studio", "1": "studio", "2": "antigravity", "3": "claude"}}}
        for probabilities, tier in ((MECHANICAL, 0), (STANDARD, 1)):
            decision = self.decide(studio, {"browser": True}, probabilities=probabilities)
            self.assertEqual((decision["tier"], decision["agent"], decision["alternate"]), (tier, "claude", None))
            self.assertTrue(any("browser" in line for line in decision["reasons"] if line.startswith("agent ")))
        self.assertEqual(self.decide(studio, probabilities=STANDARD)["agent"], "studio")  # same task without the flag

    def test_browser_exception_can_be_turned_off(self):
        settings = {"agents": {"custom": {"studio": {"launch": "claude-studio qwen-flash"}},
                               "tiers": {"1": "studio"}, "claude_only": {"browser": False}}}
        self.assertEqual(self.decide(settings, {"browser": True})["agent"], "studio")

    def test_browser_plus_review_kind_stays_on_claude(self):
        settings = {"agents": {"custom": {"studio": {"launch": "claude-studio qwen-flash"}}, "tiers": {"1": "studio"}}}
        decision = self.decide(settings, {"browser": True, "kind": "review"})
        self.assertEqual((decision["agent"], decision["alternate"]), ("claude", None))

    def test_task_agent_warnings(self):
        decision = self.decide(DAN, {"agent": "gpt"})
        self.assertEqual(decision["agent"], "codex")
        self.assertTrue(any(line.startswith("warning:") and "gpt" in line for line in decision["reasons"]))
        decision = self.decide(DAN, {"agent": "codex", "kind": "review"})
        self.assertEqual((decision["agent"], decision["alternate"]), ("codex", None))
        self.assertTrue(any(line.startswith("warning:") and "overriding claude_only" in line for line in decision["reasons"]))
        self.assertFalse(any(line.startswith("warning:") for line in self.decide(DAN, {"agent": "codex"})["reasons"]))

    def test_full_claude_model_name_is_refused(self):
        _, _, agents, warnings = load_settings({"agents": {"tiers": {"1": {"agent": "claude", "model": "claude-opus-5-5"}}}})
        self.assertEqual(agents["tiers"], {})
        self.assertTrue(any("claude-" in line for line in warnings))

    def test_fallback_off_gives_no_alternate(self):
        settings = {"agents": {"tiers": {"1": "codex"}, "fallback": False}}
        self.assertIsNone(self.decide(settings)["alternate"])

    def test_default_codex_for_every_tier(self):
        decision = self.decide({"agents": {"default": "codex"}}, probabilities=FRONTIER)
        self.assertEqual((decision["tier"], decision["agent"], decision["model"], decision["effort"]), (3, "codex", "gpt-6-astra", "xhigh"))

    def test_legacy_agent_settings_keep_exact_decisions(self):
        for agent, model, effort, alternate in (
            ("claude", "sonnet", None, {"agent": "codex", "model": "gpt-6-sol", "effort": "medium"}),
            ("codex", "gpt-6-sol", "medium", {"agent": "claude", "model": "sonnet", "effort": None}),
        ):
            with self.subTest(agent=agent), with_agents({"agents": {"default": agent}}):
                self.assertEqual(route.decide({"id": "t"}, answers(STANDARD), None), {
                    "id": "t", "tier": 1, "label": "standard", "claude": {"model": "sonnet"},
                    "codex": {"model": "gpt-6-sol", "reasoning_effort": "medium"},
                    "agent": agent, "model": model, "effort": effort, "alternate": alternate,
                    "risky": 0.1, "unclear": 0.1, "clarify_first": False, "escalate_to_user": False,
                    "reasons": ["jev tier 1 (score 1.0, confidence 0.8)", f"agent {agent} ({model}): tier 1 setting"],
                    "probabilities": {"0": 0.1, "1": 0.75, "2": 0.15, "3": 0.0},
                    "topics": None, "skill_hint": None,
                })

    def test_antigravity_per_tier_and_model_override(self):
        settings = {"agents": {"tiers": {"0": "antigravity", "1": {"agent": "antigravity", "model": "gemini-4-carbon-high"}},
                               "default": "antigravity"}}
        self.assertEqual(load_settings(settings)[3], [])
        for probabilities, tier, model in ((MECHANICAL, 0, "gemini-4-neon-low"), (STANDARD, 1, "gemini-4-carbon-high"),
                                           (FRONTIER, 3, "gemini-4-neon-xhigh")):
            decision = self.decide(settings, probabilities=probabilities)
            self.assertEqual((decision["tier"], decision["agent"], decision["model"], decision["effort"]),
                             (tier, "antigravity", model, None))
            self.assertEqual(decision["alternate"]["agent"], "claude")

    def test_antigravity_as_claude_quota_alternate(self):
        settings = {"agents": {"tiers": {"2": "claude"}, "fallback": "antigravity"}}
        self.assertEqual(load_settings(settings)[3], [])
        decision = self.decide(settings, probabilities=HARD, risky=0.5)
        self.assertEqual((decision["tier"], decision["agent"]), (2, "claude"))
        self.assertEqual(decision["alternate"], {"agent": "antigravity", "model": "gemini-4-neon-high", "effort": None})
        self.assertIsNone(self.decide(settings, {"kind": "review"}, probabilities=HARD, risky=0.5)["alternate"])

    def test_antigravity_bad_values_warn(self):
        bad = {"agents": {"tiers": {"0": {"agent": "antigravity", "effort": "high"},
                                    "1": {"agent": "antigravity", "model": "gpt-6-sol"}}}}
        _, _, agents, warnings = load_settings(bad)
        self.assertEqual(agents["tiers"], {})
        self.assertIn("does not accept effort", warnings[0])
        self.assertIn("starting gemini-", warnings[1])

    def test_claude_only_agent_spec_routes_exceptions_and_preserves_default(self):
        agy_high = {"agent": "antigravity", "model": "gemini-4-neon-high"}
        settings = {
            "topics": {"security": 2},
            "agents": {
                "default": "antigravity",
                "tiers": {"1": {"agent": "antigravity", "model": "gemini-4-neon-medium"}},
                "claude_only": {
                    "topics": ["security"],
                    "kinds": ["review", "check", "critic", "advisor"],
                    "browser": True,
                    "agent": agy_high,
                },
                "fallback": False,
            },
        }
        self.assertEqual(load_settings(settings)[3], [])
        with with_agents(settings):
            self.assertEqual(route.agents_summary()["claude_only"]["agent"], {**agy_high, "effort": None})
            for task, extra in (
                ({"id": "t", "browser": True}, {"topic:security:t": {"noul": 0.1}}),
                ({"id": "t", "kind": "review"}, {"topic:security:t": {"noul": 0.1}}),
                ({"id": "t", "kind": "critic"}, {"topic:security:t": {"noul": 0.1}}),
                ({"id": "t"}, {"topic:security:t": {"noul": 0.8}}),
                ({"id": "t"}, None),  # unknown security topic (no Jev answer)
            ):
                ans = None if extra is None else {**answers(STANDARD), **extra}
                decision = route.decide(task, ans, "down" if ans is None else None)
                self.assertEqual((decision["agent"], decision["model"], decision["alternate"]),
                                 ("antigravity", "gemini-4-neon-high", None))
            forced = route.decide({"id": "t", "kind": "review", "agent": "codex"},
                                  {**answers(STANDARD), "topic:security:t": {"noul": 0.1}}, None)
            self.assertEqual(forced["agent"], "codex")
            self.assertTrue(any("overriding claude_only" in line for line in forced["reasons"]))
        # Default when claude_only.agent is absent stays plain claude and omits agent from summary.
        default_settings = {"agents": {"tiers": {"1": "antigravity"}, "claude_only": {"kinds": ["review"]}}}
        with with_agents(default_settings):
            self.assertNotIn("agent", route.agents_summary()["claude_only"])
            review = route.decide({"id": "t", "kind": "review"}, answers(STANDARD), None)
            self.assertEqual((review["agent"], review["model"], review["alternate"]), ("claude", "sonnet", None))
        # Invalid claude_only.agent warns and falls back to plain claude.
        _, _, agents, warnings = load_settings({"agents": {"claude_only": {"agent": {"agent": "antigravity", "model": "bad"}}}})
        self.assertIsNone(agents["claude_only_agent"])
        self.assertTrue(any("agents.claude_only.agent" in w for w in warnings))

    def test_single_subscription_configs_never_require_other_agents(self):
        # Claude-only: plain claude everywhere, no alternate.
        claude_only = {"agents": {"default": "claude", "fallback": False}}
        self.assertEqual(load_settings(claude_only)[3], [])
        for task in ({"id": "t"}, {"id": "t", "kind": "review"}, {"id": "t", "browser": True}):
            d = self.decide(claude_only, task, probabilities=STANDARD)
            self.assertEqual((d["agent"], d["model"], d["alternate"]), ("claude", "sonnet", None))

        # Codex-only: codex for normal work, reviews, browser and security; never routes to claude.
        codex_only = {"topics": {"security": 2}, "agents": {
            "default": "codex", "claude_only": {"topics": ["security"], "agent": "codex"}, "fallback": False,
        }}
        self.assertEqual(load_settings(codex_only)[3], [])
        with with_agents(codex_only):
            for task, extra in (
                ({"id": "t"}, {"topic:security:t": {"noul": 0.1}}),
                ({"id": "t", "kind": "review"}, {"topic:security:t": {"noul": 0.1}}),
                ({"id": "t", "browser": True}, {"topic:security:t": {"noul": 0.1}}),
                ({"id": "t"}, {"topic:security:t": {"noul": 0.9}}),
            ):
                d = route.decide(task, {**answers(STANDARD), **extra}, None)
                self.assertEqual((d["agent"], d["alternate"]), ("codex", None))

        # Antigravity-only: gemini-* on normal tiers and claude_only exceptions; never routes to claude.
        agy_high = {"agent": "antigravity", "model": "gemini-4-neon-high"}
        agy_only = {"topics": {"security": 2}, "agents": {
            "default": "antigravity",
            "claude_only": {"topics": ["security"], "agent": agy_high},
            "fallback": False,
        }}
        self.assertEqual(load_settings(agy_only)[3], [])
        with with_agents(agy_only):
            normal = route.decide({"id": "t"}, {**answers(STANDARD), "topic:security:t": {"noul": 0.1}}, None)
            self.assertEqual((normal["agent"], normal["model"], normal["alternate"]),
                             ("antigravity", "gemini-4-neon-medium", None))
            for task, extra in (
                ({"id": "t", "kind": "review"}, {"topic:security:t": {"noul": 0.1}}),
                ({"id": "t", "browser": True}, {"topic:security:t": {"noul": 0.1}}),
                ({"id": "t"}, {"topic:security:t": {"noul": 0.9}}),
            ):
                d = route.decide(task, {**answers(STANDARD), **extra}, None)
                self.assertEqual((d["agent"], d["model"], d["alternate"]),
                                 ("antigravity", "gemini-4-neon-high", None))

    def test_agents_topics_routes_matched_topic_and_pins(self):
        visual_spec = {"agent": "codex", "model": "astra", "effort": "high"}
        settings = {
            "topics": {
                "security": 2,
                "visual": {"weight": 2, "description": "visual design"},
                "db": {"weight": 1, "description": "database migrations"},
            },
            "agents": {
                "default": "claude",
                "tiers": {"0": "claude", "1": "claude", "2": "claude", "3": "claude"},
                "topics": {"visual": visual_spec, "db": "antigravity"},
                "fallback": True,
            },
        }
        _, _, agents, warnings = load_settings(settings)
        self.assertEqual(warnings, [])
        self.assertEqual(agents["topics"], {
            "visual": visual_spec,
            "db": {"agent": "antigravity", "model": None, "effort": None},
        })
        with with_agents(settings):
            self.assertEqual(route.agents_summary()["topics"], agents["topics"])
            matched = route.decide(
                {"id": "t"},
                {**answers(STANDARD), "topic:security:t": {"noul": 0.1}, "topic:visual:t": {"noul": 0.85}, "topic:db:t": {"noul": 0.1}},
                None,
            )
            shorthand = route.decide(
                {"id": "t"},
                {**answers(STANDARD), "topic:security:t": {"noul": 0.1}, "topic:visual:t": {"noul": 0.1}, "topic:db:t": {"noul": 0.7}},
                None,
            )
            unmatched = route.decide(
                {"id": "t"},
                {**answers(STANDARD), "topic:security:t": {"noul": 0.1}, "topic:visual:t": {"noul": 0.2}, "topic:db:t": {"noul": 0.1}},
                None,
            )
            jev_down = route.decide({"id": "t"}, None, "down")
            forced = route.decide(
                {"id": "t", "agent": "claude", "agent_reason": "user asked"},
                {**answers(STANDARD), "topic:security:t": {"noul": 0.1}, "topic:visual:t": {"noul": 0.85}, "topic:db:t": {"noul": 0.1}},
                None,
            )
            forced_same = route.decide(
                {"id": "t", "agent": "codex"},
                {**answers(STANDARD), "topic:security:t": {"noul": 0.1}, "topic:visual:t": {"noul": 0.85}, "topic:db:t": {"noul": 0.1}},
                None,
            )
        self.assertEqual((matched["agent"], matched["model"], matched["effort"], matched["alternate"]),
                         ("codex", "gpt-6-astra", "high", None))
        self.assertTrue(any("topic visual 0.85 routed to codex" in line for line in matched["reasons"]))
        self.assertEqual((shorthand["agent"], shorthand["model"], shorthand["alternate"]),
                         ("antigravity", "gemini-4-neon-medium", None))
        self.assertEqual(unmatched["agent"], "claude")
        self.assertIsNotNone(unmatched["alternate"])
        self.assertEqual(jev_down["agent"], "claude")
        self.assertEqual((forced["agent"], forced["alternate"]), ("claude", None))
        self.assertTrue(any("overriding agents.topics" in line for line in forced["reasons"]))
        self.assertFalse(any(line.startswith("warning:") for line in forced_same["reasons"]))

    def test_agents_topics_precedence_below_claude_only(self):
        settings = {
            "topics": {"security": 2, "visual": {"weight": 2, "description": "visual design"}},
            "agents": {
                "default": "claude",
                "claude_only": {
                    "topics": ["security"],
                    "kinds": ["review"],
                    "browser": True,
                    "agent": {"agent": "codex", "model": "astra", "effort": "xhigh"},
                },
                "topics": {"visual": {"agent": "codex", "model": "astra", "effort": "high"}},
            },
        }
        self.assertEqual(load_settings(settings)[3], [])
        both_topics = {**answers(STANDARD), "topic:security:t": {"noul": 0.9}, "topic:visual:t": {"noul": 0.9}}
        visual_only = {**answers(STANDARD), "topic:security:t": {"noul": 0.1}, "topic:visual:t": {"noul": 0.9}}
        with with_agents(settings):
            by_review = route.decide({"id": "t", "kind": "review"}, visual_only, None)
            by_security = route.decide({"id": "t"}, both_topics, None)
            by_browser = route.decide({"id": "t", "browser": True}, visual_only, None)
            by_visual = route.decide({"id": "t"}, visual_only, None)
        for d in (by_review, by_security, by_browser):
            self.assertEqual((d["agent"], d["model"], d["effort"], d["alternate"]),
                             ("codex", "gpt-6-astra", "xhigh", None))
        self.assertEqual((by_visual["agent"], by_visual["model"], by_visual["effort"], by_visual["alternate"]),
                         ("codex", "gpt-6-astra", "high", None))

    def test_agents_topics_merge_validation_and_omitted_default(self):
        user = {
            "topics": {"security": 2, "visual": {"weight": 2, "description": "ui"}, "db": {"weight": 1, "description": "sql"}},
            "agents": {"topics": {"visual": "codex", "db": "antigravity"}},
        }
        project = {"agents": {"topics": {"visual": {"agent": "codex", "model": "astra", "effort": "high"}, "db": None}}}
        _, _, merged, warnings = load_settings(user, project)
        self.assertEqual(warnings, [])
        self.assertEqual(merged["topics"], {"visual": {"agent": "codex", "model": "astra", "effort": "high"}})

        # Project can clear agents.topics completely with null.
        _, _, cleared, warnings = load_settings(user, {"agents": {"topics": None}})
        self.assertEqual((cleared["topics"], warnings), ({}, []))

        # Omitted agents.topics keeps empty dict and omits key from agents_summary.
        _, _, omitted, warnings = load_settings(DAN)
        self.assertEqual((omitted["topics"], warnings), ({}, []))
        with with_agents(DAN):
            self.assertNotIn("topics", route.agents_summary())

        # Validation warnings: not an object, inactive topic, invalid spec.
        _, _, not_obj, w_obj = load_settings({"agents": {"topics": ["visual"]}})
        self.assertEqual(not_obj["topics"], {})
        self.assertTrue(any("agents.topics must be an object" in w for w in w_obj))

        bad = {
            "topics": {"visual": {"weight": 2, "description": "ui"}},
            "agents": {"topics": {
                "inactive": "codex",
                "visual": {"agent": "codex", "effort": "turbo"},
            }},
        }
        _, _, parsed, w_bad = load_settings(bad)
        text = "\n".join(w_bad)
        self.assertIn("inactive is not active", text)
        self.assertIn("agents.topics.visual", text)
        self.assertNotIn("visual", parsed["topics"])


class BackendRouting(unittest.TestCase):
    local_url = "https://worker.example.test/v1/models?check=1"
    proxy_url = "http://127.0.0.1:9001/v1/models"
    custom = {
        "local": {"launch": "local-worker --model local-small", "model": "local-small", "health_url": local_url,
                  "max_concurrent": 2, "when_down": "proxy", "overflow": "proxy"},
        "proxy": {"launch": "proxy-worker", "model": "cloud-small", "health_url": proxy_url},
    }
    settings = {"agents": {"custom": custom, "tiers": {"0": "local", "1": "local"}}}

    def test_settings_and_launch_specs(self):
        settings = {"agents": {
            "custom": self.custom,
            "default": {"agent": "proxy", "model": "cloud:flash"},
            "tiers": {"0": "local"},
            "read_only": {"agent": "proxy"},
        }}
        _, _, _, warnings = load_settings(settings)
        self.assertEqual(warnings, [])
        with with_agents(settings), mock.patch.dict(os.environ, {"JEV_SKIP_AGENT_HEALTH": "1"}), \
                mock.patch.object(route, "backend_is_up") as probe:
            local = route.decide({"id": "t"}, answers(MECHANICAL), None)
            proxy = route.decide({"id": "t"}, answers(STANDARD), None)
            read_only = route.decide({"id": "t", "read_only": True}, answers(MECHANICAL), None)
        self.assertEqual((local["agent"], local["model"], local["launch"], local["max_concurrent"]),
                         ("local", "local-small", "local-worker --model local-small", 2))
        self.assertEqual(local["overflow"], {"agent": "proxy", "model": "cloud-small", "launch": "proxy-worker"})
        self.assertEqual(local["alternate"], {"agent": "claude", "model": "haiku", "effort": None})
        self.assertEqual((proxy["agent"], proxy["model"], proxy["launch"]), ("proxy", "cloud:flash", "proxy-worker"))
        self.assertEqual(proxy["alternate"], {"agent": "claude", "model": "sonnet", "effort": None})
        self.assertNotIn("overflow", proxy)
        self.assertEqual(read_only["model"], "cloud-small")
        probe.assert_not_called()

    def test_health_fallback_keeps_tier_and_uses_default_claude(self):
        self.addCleanup(route.backend_is_up.cache_clear)
        for proxy_error, expected, notes in (
            (None, "proxy", ["agent local down: trying proxy"]),
            (TimeoutError(), "claude", ["agent local down: trying proxy", "agent proxy down: trying claude"]),
        ):
            route.backend_is_up.cache_clear()
            with self.subTest(expected=expected), with_agents(self.settings), \
                    mock.patch.dict(os.environ, {"JEV_SKIP_AGENT_HEALTH": "0"}), \
                    mock.patch.object(route.http.client, "HTTPSConnection") as https, \
                    mock.patch.object(route.http.client, "HTTPConnection") as http:
                https.return_value.request.side_effect = ConnectionRefusedError()
                http.return_value.getresponse.return_value.status = 200
                http.return_value.getresponse.side_effect = proxy_error
                for _ in range(2):
                    decision = route.decide({"id": "t"}, answers(STANDARD), None)
                    self.assertEqual((decision["tier"], decision["agent"]), (1, expected))
                    self.assertEqual([line for line in decision["reasons"] if " down:" in line], notes)
                    self.assertEqual(decision["model"], "sonnet" if expected == "claude" else "cloud-small")
                https.assert_called_once()
                http.assert_called_once_with("127.0.0.1", 9001, timeout=1.5)

    def test_health_accepts_401_and_checks_each_agent_once(self):
        route.backend_is_up.cache_clear()
        self.addCleanup(route.backend_is_up.cache_clear)
        with with_agents(self.settings), mock.patch.dict(os.environ, {"JEV_SKIP_AGENT_HEALTH": "0"}), \
                mock.patch.object(route.http.client, "HTTPSConnection") as https, \
                mock.patch.object(route.http.client, "HTTPConnection") as http:
            https.return_value.getresponse.return_value.status = 401
            http.return_value.getresponse.return_value.status = 401
            for probabilities in (MECHANICAL, STANDARD):
                self.assertEqual(route.decide({"id": "t"}, answers(probabilities), None)["agent"], "local")
            https.assert_called_once()
            https.return_value.request.assert_called_once_with("GET", "/v1/models?check=1")
            http.assert_called_once_with("127.0.0.1", 9001, timeout=1.5)  # the overflow agent, cached after the first decision

    def test_health_treats_5xx_as_down_and_4xx_as_up(self):
        self.addCleanup(route.backend_is_up.cache_clear)
        for status, expected in ((200, True), (401, True), (404, True),
                                 (500, False), (502, False), (503, False), (504, False)):
            route.backend_is_up.cache_clear()
            with self.subTest(status=status), mock.patch.object(route.http.client, "HTTPConnection") as http:
                http.return_value.getresponse.return_value.status = status
                self.assertIs(route.backend_is_up(self.proxy_url), expected)

    def test_claude_only_rules_and_explicit_requests(self):
        settings = {"topics": {"security": 1}, "agents": {
            "custom": self.custom, "default": "local", "claude_only": {"topics": ["security"]},
        }}
        with with_agents(settings), mock.patch.dict(os.environ, {"JEV_SKIP_AGENT_HEALTH": "0"}), \
                mock.patch.object(route, "backend_is_up", return_value=True) as probe:
            for kind in ("code-review", "check", "critic", "advisor", None):
                decision = route.decide({"id": "t", "kind": kind}, answers(STANDARD), None)
                self.assertEqual((decision["agent"], decision["alternate"]), ("claude", None))
            probe.assert_not_called()
            decision = route.decide({"id": "t", "agent": "proxy", "kind": "review"}, answers(STANDARD), None)
            self.assertEqual((decision["agent"], decision["alternate"]), ("proxy", None))
            self.assertTrue(any("overriding claude_only" in line for line in decision["reasons"]))
            probe.assert_called_once_with(self.proxy_url)

    def test_quota_alternates_accept_custom_specs_and_skip_capped_agents_for_claude(self):
        for fallback, expected in (("local", "codex"), ({"agent": "proxy", "model": "cloud:flash"}, "proxy")):
            settings = {"agents": {"custom": self.custom, "fallback": fallback}}
            self.assertEqual(load_settings(settings)[3], [])
            with with_agents(settings), mock.patch.object(route, "backend_is_up") as probe:
                decision = route.decide({"id": "t"}, answers(STANDARD), None)
                self.assertEqual(decision["alternate"]["agent"], expected)
                if expected == "proxy":
                    self.assertEqual(decision["alternate"]["launch"], "proxy-worker")
                probe.assert_not_called()

    def test_builtin_fallback_survives_health_fallback(self):
        settings = {"agents": {**self.settings["agents"], "fallback": "antigravity"}}
        with with_agents(settings), mock.patch.dict(os.environ, {"JEV_SKIP_AGENT_HEALTH": "0"}), \
                mock.patch.object(route, "backend_is_up", return_value=False):
            decision = route.decide({"id": "t"}, answers(STANDARD), None)
        self.assertEqual(decision["agent"], "claude")
        self.assertEqual(decision["alternate"], {"agent": "antigravity", "model": "gemini-4-neon-medium", "effort": None})

    def test_neon_middle_routing(self):
        custom = {"studio": {"launch": "studio-worker", "health_url": self.local_url, "max_concurrent": 2,
                             "overflow": "ollama", "when_down": "ollama"},
                  "ollama": {"launch": "ollama-worker", "health_url": self.proxy_url, "when_down": "antigravity"}}
        settings = {"agents": {"custom": custom, "fallback": "antigravity",
                               "tiers": {"0": "studio", "1": "studio", "2": "antigravity", "3": "claude"}}}
        self.assertEqual(load_settings(settings)[3], [])
        with with_agents(settings), mock.patch.dict(os.environ, {"JEV_SKIP_AGENT_HEALTH": "0"}), \
                mock.patch.object(route, "backend_is_up", return_value=False):
            down = route.decide({"id": "t"}, answers(STANDARD), None)
        self.assertEqual((down["agent"], down["model"]), ("antigravity", "gemini-4-neon-medium"))
        self.assertEqual(down["alternate"]["agent"], "claude")
        with with_agents(settings), mock.patch.dict(os.environ, {"JEV_SKIP_AGENT_HEALTH": "1"}):
            hard = route.decide({"id": "t"}, answers(HARD, risky=0.5), None)
            frontier = route.decide({"id": "t"}, answers(FRONTIER), None)
            review = route.decide({"id": "t", "kind": "review"}, answers(HARD, risky=0.5), None)
        self.assertEqual((hard["agent"], hard["model"], hard["alternate"]),
                         ("antigravity", "gemini-4-neon-high", {"agent": "claude", "model": "opus", "effort": None}))
        self.assertEqual((frontier["agent"], frontier["model"], frontier["alternate"]["model"]), ("claude", "fable", "gemini-4-neon-xhigh"))
        self.assertEqual((review["agent"], review["model"], review["alternate"]), ("claude", "opus", None))

    def test_overflow_is_health_checked_and_custom_agents_take_builtin_fallback(self):
        custom = {"studio": {"launch": "studio-worker", "health_url": self.local_url, "max_concurrent": 2,
                             "overflow": "ollama", "when_down": "ollama"},
                  "ollama": {"launch": "ollama-worker", "health_url": self.proxy_url, "when_down": "antigravity"}}
        settings = {"agents": {"custom": custom, "fallback": "antigravity", "tiers": {"0": "studio", "1": "studio"}}}
        with with_agents(settings), mock.patch.dict(os.environ, {"JEV_SKIP_AGENT_HEALTH": "0"}), \
                mock.patch.object(route, "backend_is_up", side_effect=lambda url: url == self.local_url):
            decision = route.decide({"id": "t"}, answers(MECHANICAL), None)
        self.assertEqual((decision["agent"], decision["max_concurrent"]), ("studio", 2))
        self.assertEqual(decision["overflow"], {"agent": "antigravity", "model": "gemini-4-neon-low", "effort": None})
        self.assertIn("overflow agent ollama down: trying antigravity", decision["reasons"])
        self.assertEqual(decision["alternate"], {"agent": "antigravity", "model": "gemini-4-neon-low", "effort": None})
        with with_agents({"agents": {"custom": custom, "tiers": {"0": "studio"}}}), \
                mock.patch.dict(os.environ, {"JEV_SKIP_AGENT_HEALTH": "1"}):
            self.assertEqual(route.decide({"id": "t"}, answers(MECHANICAL), None)["alternate"]["agent"], "claude")  # no fallback set

    def test_claude_only_min_tier_raises_reviews(self):
        settings = {"agents": {"claude_only": {"min_tier": 2}}}
        self.assertEqual(load_settings(settings)[3], [])
        with with_agents(settings):
            review = route.decide({"id": "t", "kind": "code-review"}, answers(MECHANICAL), None)
            work = route.decide({"id": "t"}, answers(MECHANICAL), None)
            capped = route.decide({"id": "t", "kind": "review", "max_tier": 1}, answers(MECHANICAL), None)
            top = route.decide({"id": "t", "kind": "critic"}, answers(FRONTIER), None)
        self.assertEqual((review["tier"], review["agent"], review["model"]), (2, "claude", "opus"))
        self.assertIn("kind review: claude_only min_tier 2", review["reasons"])
        self.assertEqual((work["tier"], top["tier"], top["model"], capped["tier"]), (0, 3, "fable", 1))
        warnings = load_settings({"agents": {"claude_only": {"min_tier": 5}}})[3]
        self.assertTrue(any("min_tier must be" in line for line in warnings))

    def test_only_launch_is_required_and_overflow_can_have_its_own_cap(self):
        settings = {"agents": {"custom": {
            "first": {"launch": "first-worker", "max_concurrent": 1, "overflow": "second"},
            "second": {"launch": "second-worker", "max_concurrent": 2},
            "bare": {"launch": "bare-worker"},
        }, "default": "first"}}
        with with_agents(settings), mock.patch.object(route, "backend_is_up") as probe:
            decision = route.decide({"id": "t"}, answers(STANDARD), None)
            bare = route.decide({"id": "t", "agent": "bare"}, answers(STANDARD), None)
        self.assertIsNone(decision["model"])
        self.assertEqual(decision["overflow"], {
            "agent": "second", "launch": "second-worker", "model": None, "max_concurrent": 2,
            "overflow": {"agent": "claude", "model": "sonnet", "effort": None},
        })
        self.assertEqual(bare["launch"], "bare-worker")
        probe.assert_not_called()

    def test_invalid_custom_fields_and_cycles_warn_without_breaking_routing(self):
        settings = {"agents": {"custom": {
            "claude": {"launch": "other-worker"}, "missing": {"model": "small"},
            "a": {"launch": "a-worker", "max_concurrent": 1, "when_down": "a", "overflow": "b"},
            "b": {"launch": "b-worker", "health_url": "bad://url", "max_concurrent": False, "overflow": "a"},
            "c": {"launch": "c-worker", "when_down": "missing"},
        }, "tiers": {"1": "missing"}}}
        _, _, agents, warnings = load_settings(settings)
        self.assertEqual(set(agents["custom"]), {"a", "b", "c"})
        self.assertEqual(agents["tiers"], {})
        self.assertEqual(agents["custom"]["a"], {"launch": "a-worker", "max_concurrent": 1})
        self.assertEqual(agents["custom"]["b"], {"launch": "b-worker"})
        for message in ("reserved", "launch must", "invalid health_url", "positive integer", "when_down cycle",
                        "overflow cycle", "c.when_down: unknown agent", "tier 1: unknown agent"):
            self.assertIn(message, "\n".join(warnings))
        with with_agents(settings):
            decision = route.decide({"id": "t", "agent": "a"}, answers(STANDARD), None)
        self.assertEqual(decision["overflow"]["agent"], "claude")

    def test_project_can_select_custom_agents_from_user_settings(self):
        project = {"agents": {"tiers": {"1": "proxy"}, "custom": {"proxy": {"launch": "project-worker"}}}}
        _, _, agents, warnings = load_settings(self.settings, project)
        self.assertEqual(agents["tiers"][1]["agent"], "proxy")
        self.assertEqual(agents["custom"]["proxy"]["launch"], "proxy-worker")
        self.assertIn("agents.custom must be defined in user settings", warnings[0])

    def test_custom_agent_browser_false_uses_when_down(self):
        custom = {
            "studio": {"launch": "studio-worker", "health_url": self.local_url, "when_down": "antigravity", "browser": False},
            "ollama": {"launch": "ollama-worker", "health_url": self.proxy_url, "when_down": "antigravity"},
            "chain": {"launch": "chain-worker", "when_down": "studio", "browser": False},
            "bare": {"launch": "bare-worker", "browser": False},
        }
        settings = {"agents": {
            "custom": custom,
            "claude_only": {"browser": False},
            "tiers": {"0": "studio", "1": "ollama"},
            "read_only": {"tiers": {"0": "studio"}},
        }}
        _, _, _, warnings = load_settings(settings)
        self.assertEqual(warnings, [])
        with with_agents(settings), mock.patch.dict(os.environ, {"JEV_SKIP_AGENT_HEALTH": "1"}):
            browser_task = route.decide({"id": "t", "browser": True, "read_only": True}, answers(MECHANICAL), None)
            plain_task = route.decide({"id": "t", "read_only": True}, answers(MECHANICAL), None)
            default_custom = route.decide({"id": "t", "browser": True}, answers(STANDARD), None)
            chained = route.decide({"id": "t", "browser": True, "agent": "chain"}, answers(MECHANICAL), None)
            bare = route.decide({"id": "t", "browser": True, "agent": "bare"}, answers(MECHANICAL), None)
            review = route.decide({"id": "t", "browser": True, "kind": "review"}, answers(MECHANICAL), None)
        self.assertEqual((browser_task["agent"], browser_task["model"]), ("antigravity", "gemini-4-neon-low"))
        self.assertIn("studio: no browser, using antigravity", browser_task["reasons"])
        self.assertEqual(plain_task["agent"], "studio")
        self.assertEqual(default_custom["agent"], "ollama")
        self.assertEqual(chained["agent"], "antigravity")
        self.assertIn("chain: no browser, using studio", chained["reasons"])
        self.assertIn("studio: no browser, using antigravity", chained["reasons"])
        self.assertEqual((bare["agent"], bare["model"]), ("claude", "haiku"))
        self.assertIn("bare: no browser, using claude", bare["reasons"])
        self.assertEqual(review["agent"], "claude")
        bad = {"agents": {"custom": {"studio": {"launch": "studio-worker", "browser": "no"}}}}
        _, _, agents, bad_warnings = load_settings(bad)
        self.assertEqual(agents["custom"]["studio"], {"launch": "studio-worker"})
        self.assertTrue(any("agents.custom.studio: browser must be true or false" in line for line in bad_warnings))


class SecondOpinion(unittest.TestCase):
    settings = {
        "agents": {
            "tiers": {"0": "codex", "1": "codex", "2": "antigravity", "3": "claude"},
            "claude_only": {"kinds": ["review", "check", "critic", "advisor"], "min_tier": 2},
            "second_opinion": {
                "agent": "antigravity",
                "model": "gemini-4-carbon-high",
                "when": {"min_tier": 3, "min_risky": 0.7},
            },
        }
    }

    def test_off_by_default(self):
        for probabilities, risky in ((FRONTIER, 0.1), (HARD, 0.8)):
            decision = route.decide({"id": "t"}, answers(probabilities, risky=risky), None)
            self.assertNotIn("second_opinion", decision)

    def test_triggers_on_min_tier_and_min_risky(self):
        self.assertEqual(load_settings(self.settings)[3], [])
        with with_agents(self.settings):
            tier3 = route.decide({"id": "t"}, answers(FRONTIER, risky=0.1), None)
            risky_t2 = route.decide({"id": "t"}, answers(HARD, risky=0.8), None)
            both = route.decide({"id": "t"}, answers(FRONTIER, risky=0.8), None)
            plain_t1 = route.decide({"id": "t"}, answers(STANDARD, risky=0.1), None)
            mild_t2 = route.decide({"id": "t"}, answers(HARD, risky=0.5), None)
        expected = {"agent": "antigravity", "model": "gemini-4-carbon-high", "effort": None, "read_only": True}
        self.assertEqual(tier3["second_opinion"], {**expected, "reason": "tier 3"})
        self.assertIn("second_opinion antigravity (gemini-4-carbon-high): tier 3", tier3["reasons"])
        self.assertEqual(risky_t2["tier"], 2)
        self.assertEqual(risky_t2["second_opinion"], {**expected, "reason": "risky 0.8"})
        self.assertEqual(both["second_opinion"], {**expected, "reason": "tier 3, risky 0.8"})
        self.assertNotIn("second_opinion", plain_t1)
        self.assertNotIn("second_opinion", mild_t2)

    def test_claude_only_reviews_stay_claude_and_do_not_trigger_second_opinion(self):
        with with_agents(self.settings):
            review = route.decide({"id": "t", "kind": "review"}, answers(FRONTIER, risky=0.8), None)
            low_review = route.decide({"id": "t", "kind": "code-review"}, answers(MECHANICAL, risky=0.1), None)
        self.assertEqual((review["tier"], review["agent"], review["model"]), (3, "claude", "fable"))
        self.assertNotIn("second_opinion", review)
        self.assertEqual((low_review["tier"], low_review["agent"], low_review["model"]), (2, "claude", "opus"))
        self.assertNotIn("second_opinion", low_review)

    def test_uses_final_tier_after_floors_and_caps(self):
        with with_agents(self.settings):
            raised = route.decide({"id": "t", "min_tier": 3}, answers(MECHANICAL, risky=0.1), None)
            capped = route.decide({"id": "t", "max_tier": 2}, answers(FRONTIER, risky=0.1), None)
        self.assertEqual(raised["second_opinion"]["reason"], "tier 3")
        self.assertNotIn("second_opinion", capped)

    def test_project_can_disable_second_opinion(self):
        _, _, agents, warnings = load_settings(self.settings, {"agents": {"second_opinion": False}})
        self.assertEqual(warnings, [])
        self.assertIsNone(agents["second_opinion"])

    def test_invalid_second_opinion_warns_without_breaking_routing(self):
        for bad, needle in (
            ("antigravity", "must be an object or false"),
            ({"agent": "antigravity", "model": "gemini-4-carbon-high"}, "when must be an object"),
            ({"agent": "antigravity", "model": "gemini-4-carbon-high", "when": {}}, "must set min_tier or min_risky"),
            ({"agent": "antigravity", "model": "gemini-4-carbon-high", "when": {"min_tier": 9}}, "min_tier must be"),
            ({"agent": "antigravity", "model": "gemini-4-carbon-high", "when": {"min_risky": 1.5}}, "min_risky must be"),
            ({"agent": "antigravity", "effort": "high", "when": {"min_tier": 3}}, "does not accept effort"),
        ):
            with self.subTest(bad=bad):
                _, _, agents, warnings = load_settings({"agents": {"second_opinion": bad}})
                self.assertIsNone(agents["second_opinion"])
                self.assertTrue(any(needle in line for line in warnings), warnings)

    def test_settings_summary_includes_second_opinion_when_configured(self):
        with with_agents(self.settings):
            summary = route.agents_summary()
        self.assertEqual(summary["second_opinion"]["model"], "gemini-4-carbon-high")
        self.assertEqual(summary["second_opinion"]["when"], {"min_tier": 3, "min_risky": 0.7})
        with with_agents(DAN):
            self.assertNotIn("second_opinion", route.agents_summary())

    def test_retired_argon_model_maps_to_carbon_and_warns_on_stderr(self):
        catalog = route.CONFIG["agents"]["antigravity_models"]
        self.assertFalse(any("argon" in model for model in catalog))
        for expected_model in ("gemini-4-carbon-low", "gemini-4-carbon-medium", "gemini-4-carbon-high"):
            self.assertIn(expected_model, catalog)

        legacy = {
            "agents": {
                "second_opinion": {
                    "agent": "antigravity",
                    "model": "gemini-4-argon-high",
                    "when": {"min_tier": 3, "min_risky": 0.7},
                }
            }
        }
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            _, _, agents, warnings = load_settings(legacy)
        self.assertEqual(agents["second_opinion"]["model"], "gemini-4-carbon-high")
        lines = [line for line in err.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertIn("gemini-4-argon-high", lines[0])
        self.assertIn("2026-12-15", lines[0])
        self.assertIn("gemini-4-carbon-high", lines[0])
        self.assertTrue(any("2026-12-15" in w and "gemini-4-carbon-high" in w for w in warnings), warnings)

        with mock.patch.object(route, "AGENTS", agents):
            decision = route.decide({"id": "t"}, answers(FRONTIER, risky=0.8), None)
        self.assertEqual(decision["second_opinion"]["model"], "gemini-4-carbon-high")

        for old_model, mapped in (
            ("gemini-4-argon-low", "gemini-4-carbon-low"),
            ("gemini-4-argon-medium", "gemini-4-carbon-medium"),
            ("gemini-4-argon-xhigh", "gemini-4-carbon-high"),
        ):
            with self.subTest(old_model=old_model):
                tier_err = io.StringIO()
                with contextlib.redirect_stderr(tier_err):
                    _, _, tier_agents, _ = load_settings(
                        {"agents": {"tiers": {"2": {"agent": "antigravity", "model": old_model}}}}
                    )
                self.assertEqual(tier_agents["tiers"][2]["model"], mapped)
                tier_lines = [line for line in tier_err.getvalue().splitlines() if line.strip()]
                self.assertEqual(len(tier_lines), 1)
                self.assertIn(old_model, tier_lines[0])
                self.assertIn("2026-12-15", tier_lines[0])
                self.assertIn(mapped, tier_lines[0])


class AgentOutputAndLog(unittest.TestCase):
    def run_main(self, settings):
        _, _, agents, warnings = load_settings(settings)
        out = io.StringIO()
        stdin = io.StringIO(json.dumps({"tasks": [{"id": "t", "brief": "do it", "kind": "review"}, {"id": "u", "brief": "do that"}]}))
        both = {**answers(STANDARD), **answers(STANDARD, tid="u")}
        for tid in "tu":
            both.update({f"topic:security:{tid}": {"noul": 0.1}, f"topic:visual:{tid}": {"noul": 0.1}})
        log = Path(tempfile.mkdtemp()) / "log.jsonl"
        with mock.patch.object(route, "AGENTS", agents), mock.patch.object(route, "SETTINGS_WARNINGS", warnings), \
                mock.patch.object(route, "TOPICS", {"security": (1, "s"), "visual": (1, "v")}), \
                mock.patch.object(route, "LOG", log), \
                mock.patch.object(route, "endpoint", return_value=("http://x", {}, "m")), \
                mock.patch.object(route, "ask_jev", return_value={"answers": both, "model": "m"}), \
                mock.patch.object(route, "installed_skills", return_value={}), \
                mock.patch("sys.stdin", stdin), contextlib.redirect_stdout(out):
            self.assertEqual(route.main(), 0)
        return json.loads(out.getvalue()), json.loads(log.read_text().splitlines()[-1])

    def test_output_and_log(self):
        output, logged = self.run_main(DAN)
        review, work = output["decisions"]
        self.assertEqual((review["agent"], work["agent"]), ("claude", "codex"))
        self.assertEqual(output["settings"]["agents"]["tiers"]["1"], {"agent": "codex", "model": None, "effort": None})
        self.assertEqual([d["agent"] for d in logged["decisions"]], ["claude", "codex"])
        self.assertTrue(any(line.startswith("agent codex") for line in logged["decisions"][1]["reasons"]))
        self.assertEqual(logged["tasks"][0]["kind"], "review")

    def test_task_warnings_reach_settings(self):
        output, _ = self.run_main(DAN)  # task t is a review, no warning
        self.assertEqual(output["settings"]["warnings"], [])

    def test_unconfigured_output(self):
        output, _ = self.run_main({})
        self.assertIsNone(output["settings"]["agents"])
        self.assertEqual({d["agent"] for d in output["decisions"]}, {"claude"})


class ProviderFallback(unittest.TestCase):
    """main() with the network mocked: local is probed, then typesafe takes over when local is down."""

    def setUp(self):
        self.addCleanup(route.use_provider, route.PROVIDER_NAME)
        route.use_provider("local")
        self.asked = []

    def run_main(self, up=True, local_fails=False, key="k"):
        settings = {"JEV_LOCAL_URL": "http://nimble.ts.net:8080/v1/systemone", "TYPESAFE_API_KEY": key}

        def ask(tasks):
            self.asked.append(route.PROVIDER_NAME)
            if route.PROVIDER_NAME == "local" and local_fails:
                raise RuntimeError("Jev request failed: boom")
            return {"answers": answers(STANDARD), "model": route.PROVIDER["model"]}

        out = io.StringIO()
        stdin = io.StringIO(json.dumps({"tasks": [{"id": "t", "brief": "do it"}]}))
        with mock.patch.object(route, "load_setting", side_effect=settings.get), \
                mock.patch.object(route, "reachable", return_value=up) as probe, \
                mock.patch.object(route, "ask_jev", side_effect=ask), \
                mock.patch.object(route, "installed_skills", return_value={}), \
                mock.patch("sys.stdin", stdin), contextlib.redirect_stdout(out):
            self.assertEqual(route.main(), 0)
        self.probe = probe
        return json.loads(out.getvalue())

    def test_local_up_stays_local(self):
        output = self.run_main()
        self.assertEqual((output["provider"], output["source"], self.asked), ("local", "jev", ["local"]))
        self.probe.assert_called_once_with("http://nimble.ts.net:8080/v1/systemone", route.PROVIDER["connect_timeout_seconds"])

    def test_local_unreachable_uses_typesafe(self):
        output = self.run_main(up=False)
        self.assertEqual((output["provider"], output["source"], self.asked), ("typesafe", "jev", ["typesafe"]))
        self.assertTrue(any("local skipped" in line for line in output["decisions"][0]["reasons"]))

    def test_local_failing_retries_wave_on_typesafe(self):
        output = self.run_main(local_fails=True)
        self.assertEqual((output["provider"], output["source"], self.asked), ("typesafe", "jev", ["local", "typesafe"]))
        self.assertTrue(any("local skipped" in line for line in output["decisions"][0]["reasons"]))

    def test_no_key_falls_back_to_tier_one(self):
        output = self.run_main(up=False, key=None)
        self.assertEqual((output["provider"], output["source"], self.asked), ("local", "fallback", []))
        self.assertEqual(output["decisions"][0]["tier"], 1)

    def test_typesafe_policy_used_after_switch(self):
        self.run_main(up=False)
        self.assertEqual(route.POLICY["low_confidence_threshold"], route.CONFIG["policy"]["low_confidence_threshold"])

    def test_local_numbers_come_from_config(self):
        local = route.CONFIG["providers"]["local"]
        self.assertEqual(local["fallback_provider"], "typesafe")
        self.assertLessEqual(local["connect_timeout_seconds"], 2)
        self.assertLess(local["policy"]["timeout_seconds"], 15)


class QuotaChain(unittest.TestCase):
    FABLE_CHAIN = {
        "agents": {
            "default": "claude",
            "tiers": {"0": "claude", "1": "claude", "2": "claude", "3": "claude"},
            "fallback": False,
            "quota_chain": {
                "claude:fable": [
                    {"agent": "antigravity", "model": "gemini-4-carbon-high"},
                    {"agent": "claude", "model": "opus"},
                ]
            },
        }
    }

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_file = Path(tmp.name) / "quota.json"
        patcher = mock.patch.dict(os.environ, {"JEV_QUOTA_STATE": str(self.state_file)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def decide_frontier(self, settings=None, task=None):
        with with_agents(settings or self.FABLE_CHAIN):
            return route.decide({"id": "t", **(task or {})}, answers(FRONTIER), None)

    def test_settings_parse_merge_disable_and_warn(self):
        _, _, agents, warnings = load_settings(self.FABLE_CHAIN)
        self.assertEqual(warnings, [])
        self.assertEqual(agents["quota_chain"]["claude:fable"], [
            {"agent": "antigravity", "model": "gemini-4-carbon-high", "effort": None},
            {"agent": "claude", "model": "opus", "effort": None},
        ])
        with with_agents(self.FABLE_CHAIN):
            self.assertIn("quota_chain", route.agents_summary())
        with with_agents(DAN):
            self.assertNotIn("quota_chain", route.agents_summary())

        # Project .jev.json can disable quota_chain with false or per key with []
        _, _, disabled, warnings = load_settings(self.FABLE_CHAIN, {"agents": {"quota_chain": False}})
        self.assertEqual((disabled["quota_chain"], warnings), ({}, []))
        _, _, cleared, warnings = load_settings(self.FABLE_CHAIN, {"agents": {"quota_chain": {"claude:fable": []}}})
        self.assertEqual((cleared["quota_chain"], warnings), ({}, []))

        # Bad entries warn and are skipped without breaking routing
        bad = {"agents": {"quota_chain": {
            "bogus:x": [{"agent": "claude", "model": "opus"}],
            "claude:": [{"agent": "claude", "model": "opus"}],
            "claude:fable": [{"agent": "claude", "model": "sol"}, {"agent": "claude", "model": "opus"}],
            "claude": "not-a-list",
        }}}
        _, _, parsed, warnings = load_settings(bad)
        text = "\n".join(warnings)
        for needle in ("bogus", "empty model", "sol", "list of agent specs"):
            self.assertIn(needle, text)
        self.assertEqual(parsed["quota_chain"], {"claude:fable": [{"agent": "claude", "model": "opus", "effort": None}]})

    def test_chain_steps_fable_to_carbon_to_opus_and_returns_after_expiry(self):
        # 1. Nothing exhausted -> Fable, with Carbon as alternate (even with fallback: false)
        d0 = self.decide_frontier()
        self.assertEqual((d0["tier"], d0["agent"], d0["model"]), (3, "claude", "fable"))
        self.assertEqual(d0["alternate"], {"agent": "antigravity", "model": "gemini-4-carbon-high", "effort": None})

        # 2. Fable exhausted -> Carbon, with Opus as alternate
        route.mark_exhausted("claude", "fable", until="5h")
        d1 = self.decide_frontier()
        self.assertEqual((d1["tier"], d1["agent"], d1["model"]), (3, "antigravity", "gemini-4-carbon-high"))
        self.assertEqual(d1["alternate"], {"agent": "claude", "model": "opus", "effort": None})
        self.assertTrue(any("quota exhausted: claude (fable)" in r for r in d1["reasons"]))

        # 3. Fable + Carbon exhausted -> Opus, no alternate left (fallback: false)
        route.mark_exhausted("antigravity", "gemini-4-carbon-high", until="5h")
        d2 = self.decide_frontier()
        self.assertEqual((d2["tier"], d2["agent"], d2["model"]), (3, "claude", "opus"))
        self.assertIsNone(d2["alternate"])
        self.assertTrue(any("quota exhausted: antigravity (gemini-4-carbon-high)" in r for r in d2["reasons"]))

        # 4. After Fable's limit expires -> back to Fable (Carbon still exhausted, so alternate skips to Opus)
        route.mark_exhausted("claude", "fable", until="2020-01-01T00:00:00+00:00")
        d3 = self.decide_frontier()
        self.assertEqual((d3["tier"], d3["agent"], d3["model"]), (3, "claude", "fable"))
        self.assertEqual(d3["alternate"], {"agent": "claude", "model": "opus", "effort": None})

    def test_all_candidates_exhausted_warns_and_keeps_primary(self):
        route.mark_exhausted("claude", "fable", until="5h")
        route.mark_exhausted("antigravity", "gemini-4-carbon-high", until="5h")
        route.mark_exhausted("claude", "opus", until="5h")
        d = self.decide_frontier()
        self.assertEqual((d["agent"], d["model"], d["alternate"]), ("claude", "fable", None))
        self.assertTrue(any("all quota_chain candidates exhausted" in r for r in d["reasons"]))

    def test_claude_only_review_still_uses_quota_chain_when_fable_exhausted(self):
        route.mark_exhausted("claude", "fable", until="5h")
        d = self.decide_frontier(task={"kind": "review"})
        self.assertEqual((d["agent"], d["model"]), ("antigravity", "gemini-4-carbon-high"))
        self.assertEqual(d["alternate"], {"agent": "claude", "model": "opus", "effort": None})

    def test_unconfigured_quota_chain_is_noop_even_with_state(self):
        route.mark_exhausted("claude", "fable", until="5h")
        d = route.decide({"id": "t"}, answers(FRONTIER), None)
        self.assertEqual((d["agent"], d["model"], d["alternate"]), ("claude", "fable", None))

    def test_agent_wide_mark_and_agent_keyed_chain(self):
        settings = {"agents": {"default": "claude", "fallback": False,
                               "quota_chain": {"claude": [{"agent": "antigravity", "model": "gemini-4-neon-high"}]}}}
        route.mark_exhausted("claude", None, until="5h")
        d = self.decide_frontier(settings)
        self.assertEqual((d["agent"], d["model"]), ("antigravity", "gemini-4-neon-high"))

    def test_parse_until_formats(self):
        from datetime import datetime, timezone
        # Fixed reference: 2026-12-05 10:00:00 UTC (11:00 Europe/Prague)
        now = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(route.parse_until(None, now=now), now + 5 * 3600)
        self.assertEqual(route.parse_until("5h", now=now), now + 5 * 3600)
        self.assertEqual(route.parse_until("2h30m", now=now), now + 9000)
        self.assertEqual(route.parse_until("2026-12-05T15:30:00Z", now=now),
                         datetime(2026, 12, 5, 15, 30, 0, tzinfo=timezone.utc).timestamp())
        self.assertEqual(route.parse_until("2026-12-05T15:30:00+01:00", now=now),
                         datetime(2026, 12, 5, 14, 30, 0, tzinfo=timezone.utc).timestamp())
        # 3pm Europe/Prague = 14:00 UTC (same day, since now is 10:00 UTC)
        self.assertEqual(route.parse_until("You've hit your limit · resets 3pm (Europe/Prague)", now=now),
                         datetime(2026, 12, 5, 14, 0, 0, tzinfo=timezone.utc).timestamp())
        # 9am UTC is before 10:00 UTC, so it rolls over to the next day
        self.assertEqual(route.parse_until("try again at 9am (UTC)", now=now),
                         datetime(2026, 12, 6, 9, 0, 0, tzinfo=timezone.utc).timestamp())
        self.assertEqual(route.parse_until("resets Dec 6 at 2:30pm (UTC)", now=now),
                         datetime(2026, 12, 6, 14, 30, 0, tzinfo=timezone.utc).timestamp())
        with self.assertRaises(ValueError):
            route.parse_until("sometime later", now=now)

    def test_cli_mark_status_and_clear_exhausted(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(route.main(["--mark-exhausted", "claude", "fable", "--until", "3h"]), 0)
        marked = json.loads(out.getvalue())
        self.assertEqual((marked["key"], marked["agent"], marked["model"]), ("claude:fable", "claude", "fable"))

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(route.main(["--quota-status"]), 0)
        status = json.loads(out.getvalue())
        self.assertIn("claude:fable", status["exhausted"])

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(route.main(["--clear-exhausted", "claude", "fable"]), 0)
        cleared = json.loads(out.getvalue())
        self.assertEqual((cleared["removed"], cleared["remaining"]), (["claude:fable"], []))


class VendorExclusions(unittest.TestCase):
    opus = {"agent": "claude", "model": "opus"}
    neon = {"agent": "antigravity", "model": "gemini-4-neon-xhigh"}

    def settings(self, **agents):
        return {"topics": {"security": 1, "visual": {"weight": 1, "description": "visual design"}},
                "agents": {"exclude_vendors": {"security": ["openai"]}, **agents}}

    def decide(self, task=None, security=0.6, visual=0.1, **agents):
        data = answers(STANDARD)
        data["topic:security:t"] = {"noul": security}
        data["topic:visual:t"] = {"noul": visual}
        with with_agents(self.settings(**agents)):
            return route.decide({"id": "t", **(task or {})}, data, None)

    def test_merge_clear_and_summary(self):
        settings = self.settings(exclude_vendors={"security": [" OpenAI ", "openai"], "visual": ["google"]})
        _, _, agents, warnings = load_settings(settings, {"agents": {"exclude_vendors": {"visual": []}}})
        self.assertEqual(warnings, [])
        with mock.patch.object(route, "AGENTS", agents):
            self.assertEqual(route.agents_summary()["exclude_vendors"], {"security": ["openai"]})
        with with_agents(self.settings(exclude_vendors={"security": []})):
            self.assertNotIn("exclude_vendors", route.agents_summary())

    def test_validation_and_custom_vendor_conflict(self):
        settings = self.settings(custom={"mine": {"vendor": "Acme", "launch": "run"}},
                                 topics={"security": "mine"},
                                 exclude_vendors={"security": ["ACME", "bad", {}], "visual": "google", "off": ["local"]})
        _, _, agents, warnings = load_settings(settings)
        self.assertEqual(agents["exclude_vendors"], {"security": ["acme"]})
        for expected in ("unknown vendor", "not active", "must be a list", "agents.topics.security"):
            self.assertIn(expected, " ".join(warnings))
        self.assertIn("must be an object", " ".join(load_settings(self.settings(exclude_vendors=[]))[3]))

    def test_overlapping_topics_skip_excluded_route_in_either_order(self):
        for topics in ({"visual": "codex", "security": self.opus}, {"security": self.opus, "visual": "codex"}):
            decision = self.decide(visual=0.9, topics=topics)
            self.assertEqual(decision["model"], "opus")
            self.assertEqual(decision["matched_topics"], ["security", "visual"])
            self.assertEqual(decision["excluded_vendors"], ["openai"])
            self.assertIn("topic security", " ".join(decision["reasons"]))

    def test_redirect_before_quota_chain_and_pin(self):
        config = {"claude_only": {"agent": "codex"}, "topics": {"security": self.opus}}
        task = {"kind": "review"}
        self.assertIsNone(self.decide(task, fallback="antigravity", **config)["alternate"])
        chain = {"claude:opus": ["codex", self.neon]}
        decision = self.decide(task, quota_chain=chain, **config)
        self.assertEqual(decision["model"], "opus")
        self.assertEqual(decision["alternate"]["model"], self.neon["model"])
        with mock.patch.object(route, "load_quota_state", return_value={"claude:opus": {"until": "later"}}):
            switched = self.decide(task, quota_chain=chain, **config)
        self.assertEqual(switched["model"], self.neon["model"])
        self.assertIsNone(switched["alternate"])

    def test_fallback_and_builtin_redirect(self):
        self.assertIsNone(self.decide(fallback=True)["alternate"])
        self.assertEqual(self.decide(fallback="antigravity")["alternate"]["agent"], "antigravity")
        self.assertEqual(self.decide(default="codex")["agent"], "claude")
        self.assertEqual(self.decide(default="codex", security=0.59)["agent"], "codex")

    def test_no_allowed_vendor_keeps_pick_with_warning(self):
        decision = self.decide(default="codex", exclude_vendors={"security": ["google", "anthropic", "openai"]})
        self.assertEqual(decision["agent"], "codex")
        self.assertIsNone(decision["alternate"])
        self.assertTrue(any(line.startswith("warning:") for line in decision["reasons"]))

    def test_no_score_fails_open_with_warning(self):
        with with_agents(self.settings(default="codex")):
            for data in (None, answers(STANDARD)):
                decision = route.decide({"id": "t"}, data, "timeout")
                self.assertEqual(decision["agent"], "codex")
                self.assertNotIn("excluded_vendors", decision)
                self.assertTrue(any(line.startswith("warning:") and "security" in line for line in decision["reasons"]))

    def test_partial_score_warns_in_settings_and_applies_other_rule(self):
        data = {**answers(STANDARD), "topic:visual:t": {"noul": 0.8}}
        settings = self.settings(default="codex", exclude_vendors={"security": ["openai"], "visual": ["google"]})
        with with_agents(settings), mock.patch.object(route, "ask_jev", return_value={"answers": data}), \
                mock.patch.object(route, "installed_skills", return_value={}):
            output = route.route_tasks([{"id": "t", "brief": "Update layout"}])
        self.assertIn("agents.exclude_vendors.security", " ".join(output["settings"]["warnings"]))
        self.assertEqual(output["decisions"][0]["excluded_vendors"], ["google"])
        self.assertEqual(output["decisions"][0]["agent"], "codex")

    def test_review_inherits_without_scoring_or_cross_vendor_and_even_when_forced(self):
        author = ("ctx_a", {"agent": "claude", "model": "opus", "topics": ["security"]})
        with with_agents(self.settings(default="codex", topics={"security": self.neon})), \
                mock.patch.object(route, "resolve_review_author", return_value=author):
            task = {"id": "t", "reviews": "ctx_a"}
            decision = route.decide(task, None, "timeout")
            self.assertIsNone(decision["topics"])
            self.assertEqual(decision["tier"], 1)
            self.assertEqual(decision["model"], self.neon["model"])
            self.assertEqual(decision["matched_topics"], ["security"])
            self.assertFalse(any(line.startswith("warning:") for line in decision["reasons"]))
            forced = route.decide({**task, "agent": "codex"}, None, "timeout")
            self.assertEqual(forced["agent"], "codex")
            self.assertEqual(forced["excluded_vendors"], ["openai"])
            self.assertTrue(any(line.startswith("warning:") for line in forced["reasons"]))

    def test_inheritance_does_not_activate_claude_only_or_topic_floor(self):
        settings = self.settings(default="antigravity", claude_only={"topics": ["security"]})
        settings["topics"]["security"] = 4
        data = {**answers(STANDARD), "topic:security:t": {"noul": 0.1}}
        with with_agents(settings), mock.patch.object(route, "find_author", return_value={"topics": ["security"]}):
            decision = route.decide({"id": "t", "reviews": "ctx_a"}, data, None)
        self.assertEqual((decision["agent"], decision["tier"]), ("antigravity", 1))
        self.assertEqual(decision["topics"], {"security": 0.1})
        self.assertEqual(decision["excluded_vendors"], ["openai"])

    def test_second_opinion_suppressed_only_for_excluded_vendor(self):
        opinion = {"agent": "codex", "when": {"min_tier": 1}}
        decision = self.decide(second_opinion=opinion)
        self.assertNotIn("second_opinion", decision)
        self.assertIn("second_opinion codex skipped", " ".join(decision["reasons"]))
        self.assertIn("second_opinion", self.decide(second_opinion={**opinion, "agent": "antigravity"}))

    def test_custom_mixed_fallback_chain_and_model_prefix(self):
        custom = {"a": {"launch": "a", "when_down": "b"},
                  "b": {"launch": "b", "max_concurrent": 1, "overflow": "c"},
                  "c": {"launch": "c", "model": "gpt-6-sol", "when_down": "a"}}
        self.assertEqual(self.decide(custom=custom, default="a")["agent"], "claude")
        self.assertIsNone(self.decide(custom=custom, fallback="a")["alternate"])
        self.assertEqual(self.decide(custom=custom, default="a", exclude_vendors={"security": ["google"]})["agent"], "a")


class CrossVendorReview(unittest.TestCase):
    NEON, SOL, OPUS = ({"agent": "antigravity", "model": "gemini-4-neon-high"}, {"agent": "codex", "model": "sol", "effort": "high"},
                       {"agent": "claude", "model": "opus"})
    AUTHORS = {"ctx_gemini": ("antigravity", "gemini-4-neon-medium"), "ctx_codex": ("codex", "gpt-6-sol"),
               "ctx_claude": ("claude", "sonnet"), "ctx_local": ("small", "some-model")}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "decisions.jsonl"
        self.db = Path(tmp.name) / "orchestration.db"
        self.write_log(*(self.spawned(id, *who) for id, who in self.AUTHORS.items()))
        for patcher in (mock.patch.object(route, "LOG", self.log),
                        mock.patch.dict(os.environ, {"JEV_QUOTA_STATE": str(Path(tmp.name) / "quota.json"),
                                                     "JEV_ORCA_DB": str(self.db)})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def spawned(self, dispatch_id, agent, model, **extra):
        return json.dumps({"source": "spawn", "dispatchId": dispatch_id, "requested": {"agent": "claude", "model": "haiku"},
                           "actual": {"agent": agent, "model": model, "effort": None}, **extra})

    def write_log(self, *lines):
        self.log.write_text("".join(line + "\n" for line in lines), encoding="utf-8")

    def settings(self, review, **agents):
        return {"agents": {"default": "claude", "fallback": False, "cross_vendor_review": review, **agents}}

    def review(self, reviews, review=None, task=None, **agents):
        settings = self.settings(review or {"order": [self.NEON, self.SOL, self.OPUS]}, **agents)
        with with_agents(settings):
            return route.decide({"id": "t", "kind": "review", "reviews": reviews, **(task or {})}, answers(STANDARD), None)

    def picked(self, decision):
        return decision["agent"], decision["model"]

    def write_dispatches(self, *rows):
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE dispatch_contexts (id TEXT PRIMARY KEY, follow_up_of_dispatch_id TEXT, retry_of_dispatch_id TEXT)")
            db.executemany("INSERT INTO dispatch_contexts VALUES (?, ?, ?)", rows)

    def test_direct_author_does_not_open_orca_db(self):
        with mock.patch.object(sqlite3, "connect", side_effect=AssertionError("direct hits must skip SQLite")):
            decision = self.review("ctx_gemini")
        self.assertEqual(self.picked(decision), ("codex", "gpt-6-sol"))
        self.assertTrue(any("ctx_gemini was written by antigravity (gemini-4-neon-medium, google)" in r
                            for r in decision["reasons"]))

    def test_exclusions_inherit_from_spawn_and_filter_reviewers_with_one_lookup(self):
        self.write_log(self.spawned("ctx_work", "claude", "opus", topics=["security"]),
                       self.spawned("ctx_work", "codex", "gpt-6-sol", source="other"))
        settings = self.settings({"order": [self.SOL, self.OPUS, self.NEON]}, exclude_vendors={"security": ["openai"]})
        settings["topics"] = {"security": 1}
        with with_agents(settings), mock.patch.object(route, "find_author", wraps=route.find_author) as lookup:
            decision = route.decide({"id": "t", "reviews": "ctx_work"}, None, "timeout")
        lookup.assert_called_once_with("ctx_work")
        self.assertEqual(decision["agent"], "antigravity")
        self.assertIsNone(decision["alternate"])
        self.assertEqual(decision["matched_topics"], ["security"])

    def test_follow_up_resolves_author(self):
        self.write_dispatches(("ctx_child", "ctx_gemini", None))
        decision = self.review("ctx_child")
        self.assertEqual(self.picked(decision), ("codex", "gpt-6-sol"))
        self.assertTrue(any("ctx_child (via ctx_gemini) was written by antigravity (gemini-4-neon-medium, google)" in r
                            for r in decision["reasons"]))

    def test_follow_up_and_retry_chain_resolves_author(self):
        self.write_dispatches(("ctx_child", "ctx_retry", None), ("ctx_retry", None, "ctx_codex"))
        decision = self.review("ctx_child", {"order": [self.SOL, self.NEON]})
        self.assertEqual(self.picked(decision), ("antigravity", "gemini-4-neon-high"))
        self.assertTrue(any("ctx_child (via ctx_codex) was written by codex (gpt-6-sol, openai)" in r
                            for r in decision["reasons"]))

    def test_dispatch_cycle_stops_before_revisiting_a_parent(self):
        self.write_dispatches(("ctx_child", "ctx_retry", None), ("ctx_retry", None, "ctx_child"))
        with mock.patch.object(route, "find_author", wraps=route.find_author) as lookup:
            decision = self.review("ctx_child")
        self.assertEqual(lookup.call_args_list, [mock.call("ctx_child"), mock.call("ctx_retry")])
        self.assertTrue(any("author of ctx_child not found" in r for r in decision["reasons"]))

    def test_missing_orca_db_falls_back_without_creating_it(self):
        decision = self.review("ctx_child")
        self.assertEqual(self.picked(decision), self.picked(self.review(None)))
        self.assertTrue(any("author of ctx_child not found" in r for r in decision["reasons"]))
        self.assertFalse(self.db.exists())

    def test_old_orca_schema_falls_back(self):
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE dispatch_contexts (id TEXT PRIMARY KEY, retry_of_dispatch_id TEXT)")
        decision = self.review("ctx_child")
        self.assertEqual(self.picked(decision), self.picked(self.review(None)))
        self.assertTrue(any("author of ctx_child not found" in r for r in decision["reasons"]))

    def test_off_by_default_and_when_disabled(self):
        for agents in ({"default": "codex"}, {"default": "codex", "cross_vendor_review": False}):
            with self.subTest(agents=agents), with_agents({"agents": agents}), \
                    mock.patch.object(route, "find_author", side_effect=AssertionError("log must not be read")):
                task = {"id": "t", "kind": "review"}
                plain = route.decide(task, answers(STANDARD), None)
                self.assertEqual(route.decide({**task, "reviews": "ctx_claude"}, answers(STANDARD), None), plain)
                self.assertNotIn("cross_vendor_review", route.agents_summary())
        self.assertEqual(route.decide({"id": "t", "reviews": "ctx_claude"}, answers(STANDARD), None),
                         route.decide({"id": "t"}, answers(STANDARD), None))

    def test_enabled_setting_leaves_other_tasks_alone(self):
        for task in ({"id": "t"}, {"id": "t", "kind": "review"}):
            with with_agents(self.settings(False)):
                plain = route.decide(task, answers(STANDARD), None)
            with with_agents(self.settings({"order": [self.SOL]})):
                self.assertEqual(route.decide(task, answers(STANDARD), None), plain)

    def test_every_author_vendor_gets_another_vendor(self):
        neon, sol, opus = ("antigravity", "gemini-4-neon-high"), ("codex", "gpt-6-sol"), ("claude", "opus")
        cases = [
            ("ctx_gemini", [self.NEON, self.SOL, self.OPUS], sol, opus),
            ("ctx_gemini", [self.NEON, self.OPUS, self.SOL], opus, sol),
            ("ctx_codex", [self.SOL, self.NEON, self.OPUS], neon, opus),
            ("ctx_codex", [self.SOL, self.OPUS, self.NEON], opus, neon),
            ("ctx_claude", [self.OPUS, self.NEON, self.SOL], neon, sol),
            ("ctx_claude", [self.OPUS, self.SOL, self.NEON], sol, neon),
        ]
        for author, order, first, second in cases:
            with self.subTest(author=author, first=first):
                decision = self.review(author, {"order": order})
                self.assertEqual(self.picked(decision), first)
                self.assertEqual((decision["alternate"]["agent"], decision["alternate"]["model"]), second)
                reason = next(r for r in decision["reasons"] if "cross-vendor review" in r)
                self.assertIn(author, reason)
                self.assertIn(self.AUTHORS[author][1], reason)
        self.assertEqual(self.review("ctx_gemini")["effort"], "high")

    def test_by_author_replaces_the_order(self):
        review = {"order": [self.SOL, self.OPUS], "by_author": {"google": [self.OPUS], "local": []}}
        self.assertEqual(self.picked(self.review("ctx_gemini", review)), ("claude", "opus"))
        self.assertEqual(self.picked(self.review("ctx_claude", review)), ("codex", "gpt-6-sol"))
        local = self.review("ctx_local", review)
        self.assertEqual(self.picked(local), ("claude", "sonnet"))
        self.assertTrue(any("no reviewers set for local" in r for r in local["reasons"]))

    def test_unknown_author_uses_normal_routing(self):
        normal = self.review(None)
        logs = {
            "unknown id": lambda: None,
            "empty": lambda: self.write_log(),
            "no agent": lambda: self.write_log('{"dispatchId": "ctx_x", "actual": null}', '{"dispatchId": "ctx_x", "actual": {"agent": 3}}'),
            "missing": self.log.unlink,
        }
        for name, prepare in logs.items():
            with self.subTest(name):
                prepare()
                decision = self.review("ctx_x")
                self.assertTrue(any("author of ctx_x not found" in r for r in decision["reasons"]))
                without_note = [r for r in decision["reasons"] if "ctx_x" not in r]
                self.assertEqual({**decision, "reasons": without_note}, normal)
        for bad in (7, "", "  ", ["ctx_gemini"]):
            self.assertEqual(self.review(bad), normal)

    def test_damaged_lines_are_skipped_and_the_last_start_wins(self):
        self.write_log(self.spawned("ctx_x", "claude", "opus"), '{"dispatchId": "ctx_x", "actual": {"agent"', '["ctx_x"]', '"ctx_x"', "",
                       self.spawned("ctx_review", "claude", "opus", reviews="ctx_x"),
                       self.spawned("ctx_x", "antigravity", "gemini-4-neon-low"))
        with self.log.open("ab") as log:
            log.write(b'\xff\xfe ctx_x\n{"dispatchId": "ctx_x", "actual": {"agent": "codex", "mo')  # another process is still writing
        self.assertEqual(route.find_author("ctx_x"), {"agent": "antigravity", "model": "gemini-4-neon-low"})
        self.assertEqual(self.picked(self.review("ctx_x")), ("codex", "gpt-6-sol"))

    def test_explicit_agent_and_browser_rule_win(self):
        asked = self.review("ctx_gemini", task={"agent": "antigravity", "agent_reason": "user said so"})
        self.assertEqual(asked["agent"], "antigravity")
        self.assertFalse(any("cross-vendor" in r for r in asked["reasons"]))
        browser = self.review("ctx_claude", task={"browser": True})
        self.assertEqual(browser["agent"], "claude")
        self.assertTrue(any("cross-vendor review skipped: browser" in r for r in browser["reasons"]))
        self.assertEqual(self.review("ctx_claude", task={"browser": True}, claude_only={"browser": False})["agent"], "antigravity")

    def test_topic_rule_does_not_bring_the_author_vendor_back(self):
        with with_agents(self.settings({"order": [self.SOL]}, claude_only={"topics": ["security"]}), {"security": (1, "security work")}):
            decision = route.decide({"id": "t", "reviews": "ctx_claude"}, {**answers(STANDARD), "topic:security:t": {"noul": 0.9}}, None)
        self.assertEqual(decision["agent"], "codex")

    def test_quota_skips_to_the_next_vendor_never_to_the_author(self):
        chain = {"codex:sol": [self.NEON, {"agent": "codex", "model": "luna"}]}
        route.mark_exhausted("codex", "gpt-6-sol", until="5h")
        decision = self.review("ctx_gemini", quota_chain=chain)
        self.assertEqual(self.picked(decision), ("claude", "opus"))
        self.assertTrue(any("codex (gpt-6-sol) skipped, quota exhausted" in r for r in decision["reasons"]))
        # Only when the whole list is used up does the quota_chain of a listed reviewer help, still without the author's vendor.
        route.mark_exhausted("claude", until="5h")
        decision = self.review("ctx_gemini", quota_chain=chain)
        self.assertEqual((self.picked(decision), decision["alternate"]), (("codex", "gpt-6-luna"), None))
        route.mark_exhausted("codex", until="5h")
        decision = self.review("ctx_gemini", quota_chain=chain)
        self.assertEqual(self.picked(decision), ("claude", "sonnet"))
        self.assertTrue(any(r.startswith("warning: cross-vendor review") for r in decision["reasons"]))

    def test_custom_agents_availability_and_vendor(self):
        custom = {"small": {"launch": "small"}, "proxy": {"launch": "proxy", "vendor": "Anthropic", "health_url": "http://proxy.example.test"},
                  "nobrowser": {"launch": "nb", "browser": False}}
        order = {"order": ["proxy", "nobrowser", self.SOL], "by_author": {"anthropic": ["proxy", self.SOL]}}
        settings = {"custom": custom, "claude_only": {"browser": False}}
        with mock.patch.dict(os.environ, {"JEV_SKIP_AGENT_HEALTH": "0"}), mock.patch.object(route, "backend_is_up", return_value=False):
            decision = self.review("ctx_gemini", order, {"browser": True}, **settings)
        self.assertEqual(self.picked(decision), ("codex", "gpt-6-sol"))
        self.assertTrue(any("proxy (None) skipped, down" in r for r in decision["reasons"]))
        self.assertTrue(any("nobrowser (None) skipped, no browser" in r for r in decision["reasons"]))
        with mock.patch.object(route, "backend_is_up", return_value=True):
            self.assertEqual(self.review("ctx_claude", order, **settings)["agent"], "codex")  # proxy serves the author's vendor
            self.assertEqual(self.review("ctx_local", order, **settings)["agent"], "proxy")

    def test_bad_settings_warn_and_are_skipped(self):
        for review, needle, usable in (
            ("codex", "must be an object or false", False),
            ({}, "at least one reviewer", False),
            ({"order": "codex"}, "must be a list", False),
            ({"order": ["nope"]}, "unknown agent", False),
            ({"order": ["codex"], "by_author": []}, "by_author must be an object", True),
            ({"order": ["codex"], "by_author": {"gemini": ["codex"]}}, "unknown vendor", True),
            ({"order": ["codex"], "x": 1}, "unknown key x", True),
        ):
            with self.subTest(review=review):
                _, _, agents, warnings = load_settings(self.settings(review))
                self.assertIn(needle, "\n".join(warnings))
                self.assertEqual(agents["cross_vendor_review"] is not None, usable)
        # A list with only bad entries is a mistake, so that author still gets the general order.
        _, _, agents, _ = load_settings(self.settings({"order": ["codex"], "by_author": {"google": ["nope"]}}))
        self.assertEqual(agents["cross_vendor_review"]["by_author"], {})
        # A project can turn it off.
        _, _, agents, warnings = load_settings(self.settings({"order": ["codex"]}), {"agents": {"cross_vendor_review": False}})
        self.assertEqual((agents["cross_vendor_review"], warnings), (None, []))


class ClefProviderTests(unittest.TestCase):
    """Optional `clef` provider: joint skill_hint in 1 request, frontier_coverage 0.25, and clef -> local -> typesafe fallback."""

    def setUp(self):
        self.addCleanup(route.use_provider, route.PROVIDER_NAME)
        route.use_provider("clef")

    def test_clef_joint_skill_hint_and_frontier_coverage(self):
        seen_questions = []
        settings = {"JEV_CLEF_URL": "https://studio.ts.net:8447/v1/systemone"}

        def fake_post(target, questions):
            seen_questions.append(dict(questions))
            # P(tier<=2)=0.30 (>=0.25 -> drops to tier 2 on clef) vs P(tier<=2)=0.15 (<0.25 -> stays tier 3)
            ans = {
                "tier:a": {"score": 2.6, "confidence": 0.9, "probabilities": {"0": 0.0, "1": 0.05, "2": 0.25, "3": 0.70}},
                "risky:a": {"noul": 0.1},
                "unclear:a": {"noul": 0.05},
                "topic:security:a": {"noul": 0.05},
                "skill:a": {"choice": "tdd", "confidence": 0.85},
                "tier:b": {"score": 2.8, "confidence": 0.9, "probabilities": {"0": 0.0, "1": 0.05, "2": 0.10, "3": 0.85}},
                "risky:b": {"noul": 0.1},
                "unclear:b": {"noul": 0.05},
                "topic:security:b": {"noul": 0.05},
                "skill:b": {"choice": "none", "confidence": 0.92},
            }
            return {"answers": ans, "model": "clef-2"}

        out = io.StringIO()
        stdin = io.StringIO(json.dumps({"tasks": [{"id": "a", "brief": "write unit test"}, {"id": "b", "brief": "design architecture"}]}))
        with mock.patch.object(route, "load_setting", side_effect=settings.get), \
                mock.patch.object(route, "reachable", return_value=True), \
                mock.patch.object(route, "installed_skills", return_value={"debugging": "find bug", "tdd": "test first"}), \
                mock.patch.object(route, "ask_skill_hint", side_effect=AssertionError("must not spawn ask_skill_hint threads")), \
                mock.patch.object(route, "post_questions", side_effect=fake_post), \
                mock.patch("sys.stdin", stdin), contextlib.redirect_stdout(out):
            self.assertEqual(route.main(), 0)

        self.assertEqual(len(seen_questions), 1)
        self.assertIn("skill:a", seen_questions[0])
        self.assertIn("skill:b", seen_questions[0])
        output = json.loads(out.getvalue())
        self.assertEqual(output["provider"], "clef")
        by_id = {d["id"]: d for d in output["decisions"]}
        self.assertEqual(by_id["a"]["tier"], 2)
        self.assertEqual(by_id["a"]["skill_hint"], {"name": "tdd", "confidence": 0.85})
        self.assertEqual(by_id["b"]["tier"], 3)
        self.assertIsNone(by_id["b"]["skill_hint"])

    def test_clef_optional_bearer_key(self):
        with mock.patch.object(route, "load_setting", side_effect={"JEV_CLEF_URL": "https://studio.ts.net:8447/v1/systemone"}.get):
            _, headers_no_key, model = route.endpoint()
            self.assertNotIn("Authorization", headers_no_key)
            self.assertEqual(model, "clef-2")
        with mock.patch.object(route, "load_setting", side_effect={"JEV_CLEF_URL": "https://studio.ts.net:8447/v1/systemone", "JEV_CLEF_KEY": "tok"}.get):
            _, headers_with_key, _ = route.endpoint()
            self.assertEqual(headers_with_key["Authorization"], "Bearer tok")
        with tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "clef.key"
            key_path.write_text("file-tok\n", encoding="utf-8")
            with mock.patch.object(route, "load_setting", side_effect={
                "JEV_CLEF_URL": "https://studio.ts.net:8447/v1/systemone",
                "JEV_CLEF_KEY_FILE": str(key_path),
            }.get):
                _, headers_from_file, _ = route.endpoint()
                self.assertEqual(headers_from_file["Authorization"], "Bearer file-tok")
            with mock.patch.object(route, "load_setting", side_effect={
                "JEV_CLEF_URL": "https://studio.ts.net:8447/v1/systemone",
                "JEV_CLEF_KEY": "explicit-tok",
                "JEV_CLEF_KEY_FILE": str(key_path),
            }.get):
                _, headers_override, _ = route.endpoint()
                self.assertEqual(headers_override["Authorization"], "Bearer explicit-tok")

    def test_clef_multi_hop_fallback_chain(self):
        cases = [
            (
                {"JEV_CLEF_URL": "https://clef/v1/systemone", "JEV_LOCAL_URL": "http://local/v1/systemone", "TYPESAFE_API_KEY": "k"},
                lambda url, _: "local" in url,
                "local",
                ["local"],
            ),
            (
                {"JEV_CLEF_URL": "https://clef/v1/systemone", "JEV_LOCAL_URL": "http://local/v1/systemone", "TYPESAFE_API_KEY": "k"},
                lambda url, _: False,
                "typesafe",
                ["typesafe"],
            ),
            (
                {"JEV_CLEF_URL": "https://clef/v1/systemone", "TYPESAFE_API_KEY": "k"},
                lambda url, _: False,
                "typesafe",
                ["typesafe"],
            ),
        ]
        for settings, probe_fn, expected_provider, expected_asked in cases:
            route.use_provider("clef")
            asked = []

            def ask(tasks):
                asked.append(route.PROVIDER_NAME)
                return {"answers": answers(STANDARD), "model": route.PROVIDER["model"]}

            out = io.StringIO()
            stdin = io.StringIO(json.dumps({"tasks": [{"id": "t", "brief": "do it"}]}))
            with mock.patch.object(route, "load_setting", side_effect=settings.get), \
                    mock.patch.object(route, "reachable", side_effect=probe_fn), \
                    mock.patch.object(route, "ask_jev", side_effect=ask), \
                    mock.patch.object(route, "installed_skills", return_value={}), \
                    mock.patch("sys.stdin", stdin), contextlib.redirect_stdout(out):
                self.assertEqual(route.main(), 0)
            output = json.loads(out.getvalue())
            self.assertEqual((output["provider"], output["source"], asked), (expected_provider, "jev", expected_asked))


if __name__ == "__main__":
    unittest.main()
