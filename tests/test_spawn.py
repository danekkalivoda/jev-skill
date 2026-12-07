"""Offline checks for spawning custom agents in Orca."""

import argparse
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

with mock.patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "skills/jev"), *sys.path]):
    import spawn


class Spawn(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log_file = Path(tmp.name) / "decisions.jsonl"
        self.quota_file = Path(tmp.name) / "quota.json"
        log_patcher = mock.patch.object(spawn.route, "LOG", self.log_file)
        log_patcher.start()
        self.addCleanup(log_patcher.stop)
        quota_patcher = mock.patch.dict(os.environ, {"JEV_QUOTA_STATE": str(self.quota_file)})
        quota_patcher.start()
        self.addCleanup(quota_patcher.stop)

    def test_counts_only_unsettled_workers_and_prunes_closed_records(self):
        records = {
            "working": {"state": "ready", "liveness": "live", "terminalState": "active"},
            "done": {"state": "succeeded", "liveness": "live"},
            "failed": {"state": "failed"},
            "closed": {"state": "ready", "terminalState": "released"},
        }

        def show(*args):
            if args[-1] == "missing":
                raise spawn.OrcaError("not found", "dispatch_not_found")
            return records[args[-1]]

        with closing(sqlite3.connect(":memory:")) as state, mock.patch.object(spawn, "orca", side_effect=show) as cli:
            state.execute("CREATE TABLE workers (host, agent, dispatch)")
            state.executemany("INSERT INTO workers VALUES ('local', 'small', ?)", [(id,) for id in (*records, "missing")])
            state.execute("INSERT INTO workers VALUES ('other', 'small', 'remote')")
            self.assertEqual(spawn.count_running(state, "local", "small"), 1)
            self.assertEqual(cli.call_count, 5)
            self.assertEqual(state.execute("SELECT dispatch FROM workers ORDER BY dispatch").fetchall(), [("remote",), ("working",)])

    def test_down_then_full_then_healthy(self):
        custom = {
            "local": {"health_url": "http://local.example.test", "when_down": "proxy"},
            "proxy": {"max_concurrent": 2, "overflow": "other"},
            "other": {"health_url": "http://other.example.test"},
        }
        with mock.patch.dict(spawn.os.environ, {"JEV_SKIP_AGENT_HEALTH": "0"}), \
                mock.patch.object(spawn.route, "backend_is_up", side_effect=[False, True]) as health, \
                mock.patch.object(spawn, "count_running", return_value=2) as count:
            name, reasons = spawn.select_agent("local", custom, None, "here")
        self.assertEqual(name, "other")
        self.assertEqual([reason["why"] for reason in reasons], ["down", "overflow"])
        self.assertEqual(health.call_count, 2)
        count.assert_called_once_with(None, "here", "proxy")

    def test_backend_host_keeps_port_only_for_loopback(self):
        self.assertEqual(spawn.backend_host("https://studio.example.ts.net:8443/v1/models"),
                         "studio.example.ts.net")
        self.assertEqual(spawn.backend_host("http://127.0.0.1:8317/v1/models"), "127.0.0.1:8317")
        self.assertIsNone(spawn.backend_host(None))

    def test_live_scan_counts_one_per_session_and_ignores_other_processes(self):
        uid = os.getuid()
        output = "\n".join([
            f"  100   99 {uid} claude --model x ANTHROPIC_BASE_URL=https://studio.example.ts.net:8443",
            f"  101  100 {uid} claude --child ANTHROPIC_BASE_URL=https://studio.example.ts.net:8443",
            f"  102  100 {uid} node mcp-server.js ANTHROPIC_BASE_URL=https://studio.example.ts.net:8443",
            f"  103    1 {uid} claude-studio qwen-flash ANTHROPIC_BASE_URL=https://studio.example.ts.net:8443",
            f"  104  103 {uid} /Users/me/.local/bin/claude ANTHROPIC_BASE_URL=https://studio.example.ts.net:8443",
            f"  105    1 {uid} claude ANTHROPIC_BASE_URL=http://127.0.0.1:8317",
            f"  106    1 {uid + 1} claude ANTHROPIC_BASE_URL=https://studio.example.ts.net:8443",
            f"  107    1 {uid} /bin/zsh -c curl https://studio.example.ts.net:8443/v1/models",
            "bad line",
        ])
        self.assertEqual(spawn.parse_live_sessions(output, "studio.example.ts.net", uid), 2)
        self.assertEqual(spawn.parse_live_sessions(output, "127.0.0.1:8317", uid), 1)

    def test_live_scan_falls_back_when_ps_fails(self):
        studio = {"health_url": "https://studio.example.ts.net:8443/v1/models"}
        with mock.patch.object(spawn.subprocess, "run", side_effect=OSError("no ps")):
            self.assertIsNone(spawn.count_live_sessions(studio["health_url"]))
        failed = mock.Mock(returncode=1, stdout="")
        with mock.patch.object(spawn.subprocess, "run", return_value=failed):
            self.assertIsNone(spawn.count_live_sessions(studio["health_url"]))
        self.assertIsNone(spawn.count_live_sessions(None))

    @mock.patch.object(spawn.route, "backend_is_up", return_value=True)
    def test_cap_uses_the_larger_of_tracked_and_live(self, _up):
        custom = {"studio": {"health_url": "https://studio.example.ts.net:8443/v1/models",
                             "max_concurrent": 2, "overflow": "ollama"}}
        with mock.patch.object(spawn, "count_running", return_value=1), \
                mock.patch.object(spawn, "count_live_sessions", return_value=7):
            name, reasons = spawn.select_agent("studio", custom, None, "here")
        self.assertEqual((name, reasons[0]["why"]), ("ollama", "overflow"))
        with mock.patch.object(spawn, "count_running", return_value=2), \
                mock.patch.object(spawn, "count_live_sessions", return_value=None):
            name, reasons = spawn.select_agent("studio", custom, None, "here")
        self.assertEqual((name, reasons[0]["why"]), ("ollama", "overflow"))
        with mock.patch.object(spawn, "count_running", return_value=1), \
                mock.patch.object(spawn, "count_live_sessions", return_value=1):
            name, reasons = spawn.select_agent("studio", custom, None, "here")
        self.assertEqual((name, reasons), ("studio", []))

    def test_custom_worker_uses_terminal_and_item(self):
        args = argparse.Namespace(task_title="SUB: task", spec_file="/path/brief", item=7, tier=0, worktree="current")
        results = [{"terminal": {"handle": "term_one"}}, {},
                   {"terminal": {"source": "screen", "tail": ["❯ "]}}, {"dispatchId": "ctx_one"}]
        with mock.patch.object(spawn, "orca", side_effect=results) as cli:
            self.assertEqual(spawn.start_worker(args, "custom", {"custom": {"launch": "custom-cli"}}), ("term_one", "ctx_one"))
        self.assertIn("custom-cli --permission-mode bypassPermissions", cli.call_args_list[0].args)
        self.assertEqual(cli.call_args.args, ("orchestration", "worker-start", "--task-title", "SUB: task",
                                             "--spec-file", "/path/brief", "--item", "7", "--terminal", "term_one"))

    def test_builtin_fallback_uses_selected_tier(self):
        args = argparse.Namespace(task_title="SUB: task", spec_file="/path/brief", item=None, tier=0, worktree="current")
        with mock.patch.object(spawn, "orca", return_value={"dispatchId": "ctx_one", "terminal": "term_one"}) as cli:
            self.assertEqual(spawn.start_worker(args, "claude", {}), ("term_one", "ctx_one"))
        self.assertEqual(cli.call_args.args[-6:], ("--agent", "claude", "--model", "haiku", "--worktree", "current"))

    def _run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = spawn.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_routes_and_starts_builtin_worker_with_skill_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("GOAL: fix bug\n", encoding="utf-8")
            decision = {
                "id": "t1", "tier": 3, "agent": "claude", "model": "opus", "effort": None,
                "alternate": None, "reasons": ["jev tier 3"], "clarify_first": False,
                "escalate_to_user": False, "skill_hint": {"name": "tdd", "confidence": 0.9},
            }
            with mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [decision]}) as rt, \
                    mock.patch.object(spawn, "orca", return_value={"dispatchId": "ctx_42", "terminal": "term_42"}) as cli:
                code, out, err = self._run_main([
                    "--worktree", "path:/repo", "--task-title", "SUB: review",
                    "--spec-file", str(spec), "--brief", "Review auth patch",
                    "--kind", "review", "--read-only", "--browser",
                    "--min-tier", "1", "--min-tier-reason", "user: no studio",
                    "--on", "mac-studio",
                ])
            self.assertEqual(code, 0, err)
            self.assertEqual(rt.call_args.args[0], [{
                "id": "t1", "brief": "Review auth patch", "kind": "review",
                "read_only": True, "browser": True, "min_tier": 1, "min_tier_reason": "user: no studio",
            }])
            self.assertEqual(cli.call_args.args, (
                "orchestration", "worker-start", "--task-title", "SUB: review",
                "--spec-file", str(spec.resolve()), "--on", "mac-studio",
                "--agent", "claude", "--model", "opus", "--worktree", "path:/repo",
            ))
            self.assertIn("Suggested skill: tdd", spec.read_text(encoding="utf-8").splitlines())
            payload = json.loads(out)
            self.assertEqual((payload["agent"], payload["model"], payload["dispatchId"]), ("claude", "opus", "ctx_42"))
            self.assertEqual(payload["reasons"], ["jev tier 3"])

    def test_routes_codex_passes_effort(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("GOAL: refactor\n", encoding="utf-8")
            decision = {
                "id": "t1", "tier": 2, "agent": "codex", "model": "gpt-5-sol", "effort": "medium",
                "alternate": None, "reasons": ["jev tier 2"], "clarify_first": False,
                "escalate_to_user": False, "skill_hint": None,
            }
            with mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [decision]}), \
                    mock.patch.object(spawn, "orca", return_value={"dispatchId": "ctx_9"}) as cli:
                code, out, err = self._run_main([
                    "--worktree", "current", "--task-title", "SUB: refactor",
                    "--spec-file", str(spec), "--brief", "Refactor module",
                ])
            self.assertEqual(code, 0, err)
            self.assertIn("--effort", cli.call_args.args)
            self.assertIn("medium", cli.call_args.args)
            self.assertEqual(json.loads(out)["effort"], "medium")

    def test_use_alternate_starts_alternate_or_fails_when_null(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("GOAL: edit\n", encoding="utf-8")
            with_alt = {
                "id": "t1", "tier": 3, "agent": "claude", "model": "fable", "effort": None,
                "alternate": {"agent": "antigravity", "model": "gemini-4-neon-medium", "effort": None},
                "reasons": ["jev tier 3"], "clarify_first": False, "escalate_to_user": False, "skill_hint": None,
            }
            with mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [with_alt]}), \
                    mock.patch.object(spawn, "orca", return_value={"dispatchId": "ctx_alt"}) as cli:
                code, out, err = self._run_main([
                    "--worktree", "current", "--task-title", "SUB: retry",
                    "--spec-file", str(spec), "--brief", "Do task", "--use-alternate",
                ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["agent"], "antigravity")
            self.assertEqual(json.loads(out)["model"], "gemini-4-neon-medium")
            self.assertIn("antigravity", cli.call_args.args)

            no_alt = {**with_alt, "alternate": None}
            with mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [no_alt]}), \
                    mock.patch.object(spawn, "orca") as cli:
                code, _, err = self._run_main([
                    "--worktree", "current", "--task-title", "SUB: retry",
                    "--spec-file", str(spec), "--brief", "Do task", "--use-alternate",
                ])
            self.assertNotEqual(code, 0)
            self.assertIn("alternate", err.lower())
            cli.assert_not_called()

    def test_old_dan_said_flag_still_works(self):
        args = spawn.build_parser().parse_args([
            "--worktree", "current", "--task-title", "SUB: x", "--spec-file", "s.md", "--brief", "b",
            "--override-agent", "claude", "--override-model", "opus", "--dan-said", "use opus"])
        self.assertEqual(args.user_said, "use opus")

    def test_override_requires_user_said_and_logs_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("GOAL: task\n", encoding="utf-8")
            log_file = Path(tmp) / "decisions.jsonl"

            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    spawn.main(["--worktree", "current", "--task-title", "SUB: x", "--spec-file", str(spec),
                                "--override-agent", "claude", "--override-model", "opus"])
            self.assertEqual(ctx.exception.code, 2)

            with mock.patch.object(spawn.route, "LOG", log_file), \
                    mock.patch.object(spawn.route, "route_tasks") as rt, \
                    mock.patch.object(spawn, "orca", return_value={"dispatchId": "ctx_ov"}) as cli:
                code, out, err = self._run_main([
                    "--worktree", "current", "--task-title", "SUB: x", "--spec-file", str(spec),
                    "--override-agent", "claude", "--override-model", "opus", "--user-said", "pusť to na opus",
                ])
            self.assertEqual(code, 0, err)
            rt.assert_not_called()
            self.assertIn("opus", cli.call_args.args)
            self.assertEqual(json.loads(out)["dispatchId"], "ctx_ov")
            logged = json.loads(log_file.read_text(encoding="utf-8").strip())
            self.assertEqual(logged["source"], "spawn")
            self.assertTrue(logged["override"])
            self.assertEqual(logged["user_said"], "pusť to na opus")
            self.assertEqual(logged["dispatchId"], "ctx_ov")
            self.assertEqual(logged["actual"], {"agent": "claude", "model": "opus", "effort": None})

    def test_studio_path_routed_keeps_terminal_and_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("GOAL: read files\n", encoding="utf-8")
            custom = {"studio": {"launch": "claude-studio qwen-flash", "model": "qwen-flash", "max_concurrent": 2}}
            decision = {
                "id": "t1", "tier": 0, "agent": "studio", "model": "qwen-flash", "effort": None,
                "alternate": None, "reasons": ["jev tier 0"], "clarify_first": False,
                "escalate_to_user": False, "skill_hint": None,
            }
            orca_replies = [
                {"terminal": {"handle": "term_st"}},
                {},
                {"terminal": {"source": "screen", "tail": ["❯ "]}},
                {"dispatchId": "ctx_st"},
            ]
            with mock.patch.dict(spawn.os.environ, {"XDG_STATE_HOME": tmp}), \
                    mock.patch.dict(spawn.route.AGENTS, {"custom": custom}), \
                    mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [decision]}), \
                    mock.patch.object(spawn, "count_live_sessions", return_value=0), \
                    mock.patch.object(spawn, "orca", side_effect=orca_replies) as cli:
                code, out, err = self._run_main([
                    "--worktree", "path:/repo", "--task-title", "SUB: read",
                    "--spec-file", str(spec), "--brief", "Read config files", "--read-only",
                ])
            self.assertEqual(code, 0, err)
            self.assertIn("claude-studio qwen-flash --permission-mode bypassPermissions", cli.call_args_list[0].args)
            self.assertIn("--terminal", cli.call_args_list[-1].args)
            payload = json.loads(out)
            self.assertEqual((payload["agent"], payload["model"], payload["dispatchId"]), ("studio", "qwen-flash", "ctx_st"))

    def test_clarify_first_and_escalate_stop_without_starting(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("GOAL: vague\n", encoding="utf-8")
            for flag in ("clarify_first", "escalate_to_user"):
                decision = {
                    "id": "t1", "tier": 2, "agent": "claude", "model": "sonnet", "effort": None,
                    "alternate": None, "reasons": ["too vague"], "unclear": 0.9,
                    "clarify_first": flag == "clarify_first",
                    "escalate_to_user": flag == "escalate_to_user",
                    "skill_hint": {"name": "tdd", "confidence": 0.9},
                }
                with mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [decision]}), \
                        mock.patch.object(spawn, "orca") as cli:
                    code, _, err = self._run_main([
                        "--worktree", "current", "--task-title", "SUB: x",
                        "--spec-file", str(spec), "--brief", "Fix it",
                    ])
                self.assertNotEqual(code, 0)
                self.assertIn(flag, err)
                cli.assert_not_called()
            self.assertEqual(spec.read_text(encoding="utf-8"), "GOAL: vague\n")

    def test_dry_run_starts_nothing_and_preserves_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("GOAL: check\n", encoding="utf-8")
            decision = {
                "id": "t1", "tier": 1, "agent": "antigravity", "model": "gemini-4-neon-medium", "effort": None,
                "alternate": {"agent": "claude", "model": "sonnet", "effort": None},
                "reasons": ["jev tier 1"], "clarify_first": False, "escalate_to_user": False,
                "skill_hint": {"name": "tdd", "confidence": 0.85},
            }
            with mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [decision]}), \
                    mock.patch.object(spawn, "orca") as cli:
                code, out, err = self._run_main([
                    "--worktree", "path:/repo", "--task-title", "SUB: check",
                    "--spec-file", str(spec), "--brief", "Check config", "--dry-run",
                ])
            self.assertEqual(code, 0, err)
            cli.assert_not_called()
            payload = json.loads(out)
            self.assertTrue(payload["dry_run"])
            self.assertEqual((payload["agent"], payload["model"], payload["dispatchId"]), ("antigravity", "gemini-4-neon-medium", None))
            self.assertEqual(spec.read_text(encoding="utf-8"), "GOAL: check\n")
            logged = json.loads(self.log_file.read_text(encoding="utf-8").strip())
            self.assertEqual(logged["source"], "spawn")
            self.assertTrue(logged["dry_run"])
            self.assertIsNone(logged["dispatchId"])
            self.assertEqual(logged["requested"]["agent"], "antigravity")
            self.assertEqual(logged["actual"], {"agent": "antigravity", "model": "gemini-4-neon-medium", "effort": None})

    def test_logs_actual_agent_and_overflow_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("GOAL: read files\n", encoding="utf-8")
            custom = {
                "studio": {"launch": "claude-studio qwen-flash", "model": "qwen-flash",
                           "max_concurrent": 2, "overflow": "ollama"},
                "ollama": {"launch": "claude-ollama deepseek", "model": "deepseek-v4"},
            }
            decision = {
                "id": "t1", "tier": 0, "agent": "studio", "model": "qwen-flash", "effort": None,
                "alternate": None, "reasons": ["jev tier 0"], "clarify_first": False,
                "escalate_to_user": False, "skill_hint": None,
            }
            orca_replies = [
                {"terminal": {"handle": "term_ol"}},
                {},
                {"terminal": {"source": "screen", "tail": ["❯ "]}},
                {"dispatchId": "ctx_ol"},
            ]
            with mock.patch.dict(spawn.os.environ, {"XDG_STATE_HOME": tmp}), \
                    mock.patch.dict(spawn.route.AGENTS, {"custom": custom}), \
                    mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [decision]}), \
                    mock.patch.object(spawn, "count_running", return_value=2), \
                    mock.patch.object(spawn, "count_live_sessions", return_value=2), \
                    mock.patch.object(spawn, "orca", side_effect=orca_replies):
                code, out, err = self._run_main([
                    "--worktree", "path:/repo", "--task-title", "SUB: read", "--item", "17",
                    "--spec-file", str(spec), "--brief", "Read config files",
                ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["agent"], "ollama")
            logged = json.loads(self.log_file.read_text(encoding="utf-8").strip())
            self.assertEqual(logged["source"], "spawn")
            self.assertFalse(logged["dry_run"])
            self.assertEqual(logged["dispatchId"], "ctx_ol")
            self.assertEqual(logged["task_title"], "SUB: read")
            self.assertEqual(logged["item"], 17)
            self.assertEqual(logged["requested"], {"agent": "studio", "model": "qwen-flash", "effort": None, "tier": 0})
            self.assertEqual(logged["actual"], {"agent": "ollama", "model": "deepseek-v4", "effort": None})
            self.assertEqual(logged["chain"], [{"agent": "studio", "why": "overflow", "next": "ollama"}])
            self.assertEqual(logged["why"], "overflow")
            self.assertFalse(logged["use_alternate"])
            self.assertFalse(logged["override"])

    def test_reviews_flag_logged_without_affecting_routing(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("GOAL: review work\n", encoding="utf-8")
            decision = {
                "id": "t1", "tier": 2, "agent": "claude", "model": "opus", "effort": None,
                "alternate": None, "reasons": ["jev tier 2"], "clarify_first": False,
                "escalate_to_user": False, "skill_hint": None,
            }
            with mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [decision]}) as rt, \
                    mock.patch.object(spawn, "orca", return_value={"dispatchId": "ctx_rev"}):
                code, _, err = self._run_main([
                    "--worktree", "current", "--task-title", "SUB: review",
                    "--spec-file", str(spec), "--brief", "Review auth patch",
                    "--kind", "review", "--reviews", "ctx_work123",
                ])
            self.assertEqual(code, 0, err)
            self.assertNotIn("reviews", rt.call_args.args[0][0])
            logged = json.loads(self.log_file.read_text(encoding="utf-8").strip())
            self.assertEqual(logged["dispatchId"], "ctx_rev")
            self.assertEqual(logged["reviews"], "ctx_work123")

    def test_log_write_failure_does_not_stop_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("GOAL: fix\n", encoding="utf-8")
            decision = {
                "id": "t1", "tier": 1, "agent": "claude", "model": "sonnet", "effort": None,
                "alternate": None, "reasons": ["jev tier 1"], "clarify_first": False,
                "escalate_to_user": False, "skill_hint": None,
            }
            with mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [decision]}), \
                    mock.patch.object(spawn.route, "log_entry", side_effect=OSError("disk full")), \
                    mock.patch.object(spawn, "orca", return_value={"dispatchId": "ctx_ok"}):
                code, out, err = self._run_main([
                    "--worktree", "current", "--task-title", "SUB: fix",
                    "--spec-file", str(spec), "--brief", "Fix typo",
                ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["dispatchId"], "ctx_ok")

    def test_use_alternate_records_quota_exhaustion_and_dry_run_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("GOAL: hard task\n", encoding="utf-8")
            decision = {
                "id": "t1", "tier": 3, "agent": "claude", "model": "fable", "effort": None,
                "alternate": {"agent": "antigravity", "model": "gemini-4-carbon-high", "effort": None},
                "reasons": ["jev tier 3"], "clarify_first": False, "escalate_to_user": False, "skill_hint": None,
            }
            # --dry-run must not write quota state
            with mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [decision]}), \
                    mock.patch.object(spawn, "orca") as cli:
                code, _, err = self._run_main([
                    "--worktree", "current", "--task-title", "SUB: hard",
                    "--spec-file", str(spec), "--brief", "Hard task",
                    "--use-alternate", "--until", "3h", "--dry-run",
                ])
            self.assertEqual(code, 0, err)
            cli.assert_not_called()
            self.assertFalse(self.quota_file.exists())

            # Real --use-alternate records exhaustion with --until and starts alternate
            with mock.patch.object(spawn.route, "route_tasks", return_value={"decisions": [decision]}), \
                    mock.patch.object(spawn, "orca", return_value={"dispatchId": "ctx_c"}) as cli:
                code, out, err = self._run_main([
                    "--worktree", "current", "--task-title", "SUB: hard",
                    "--spec-file", str(spec), "--brief", "Hard task",
                    "--use-alternate", "--until", "3h",
                ])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual((payload["agent"], payload["model"]), ("antigravity", "gemini-4-carbon-high"))
            self.assertTrue(any("marked quota exhausted: claude:fable" in r for r in payload["reasons"]))
            state = spawn.route.load_quota_state()
            self.assertIn("claude:fable", state)

            # --until without --use-alternate is rejected
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    spawn.main(["--worktree", "current", "--task-title", "SUB: hard",
                                "--spec-file", str(spec), "--brief", "Hard task", "--until", "3h"])
            self.assertEqual(ctx.exception.code, 2)
