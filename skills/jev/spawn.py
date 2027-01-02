#!/usr/bin/env python3
"""Route a task with Jev and start an Orca worker (built-in or custom agent)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from contextlib import closing, contextmanager, ExitStack
from pathlib import Path

import route


class OrcaError(RuntimeError):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


def orca(*args: str) -> dict:
    executable = os.environ.get("ORCA_CLI_COMMAND") or "orca"
    process = subprocess.run([executable, *args, "--json"], capture_output=True, text=True, timeout=70)
    action = " ".join(args[:2])
    try:
        reply = json.loads(process.stdout)
    except ValueError as error:
        raise OrcaError(f"{action}: {process.stderr.strip() or 'Orca did not return JSON'}") from error
    result = reply.get("result", {})
    if process.returncode or not reply.get("ok"):
        error = reply.get("error") or {}
        detail = error.get("message") or result.get("lastError") or process.stderr.strip() or "Orca rejected the request"
        dispatch = result.get("dispatchId")
        if dispatch:
            detail = f"{detail} (dispatch {dispatch})"
        raise OrcaError(f"{action}: {detail}", error.get("code"))
    return result


def count_running(state: sqlite3.Connection, host: str, agent: str) -> int:
    running = 0
    for (dispatch,) in state.execute("SELECT dispatch FROM workers WHERE host = ? AND agent = ?", (host, agent)).fetchall():
        try:
            info = orca("orchestration", "worker-show", "--dispatch", dispatch)
        except OrcaError as error:
            if error.code != "dispatch_not_found":
                raise
            info = {"terminalState": "released"}
        if (info.get("state") in {"succeeded", "failed", "cancelled", "abandoned"}
                or info.get("liveness") == "exited" or info.get("terminalState") in {"closed", "released"}):
            state.execute("DELETE FROM workers WHERE host = ? AND dispatch = ?", (host, dispatch))
        else:
            running += 1
    return running


def backend_host(health_url: str | None) -> str | None:
    # Health and inference URLs can have different paths on the same endpoint.
    if not health_url:
        return None
    try:
        url = urllib.parse.urlsplit(health_url)
        host = (url.hostname or "").lower()
        port = url.port or {"http": 80, "https": 443}.get(url.scheme)
    except ValueError:
        return None
    if not host or port is None:
        return None
    return f"{host}:{port}"


def parse_live_sessions(output: str, host: str, uid: int) -> int:
    # One line per process from `ps axww -eww -o pid=,ppid=,uid=,command=`: the command
    # followed by its environment. Count Claude processes for this backend, one per
    # session: a Claude process started by another Claude process is a helper, not a session.
    sessions = {}
    for line in output.splitlines():
        fields = line.split(None, 3)
        if len(fields) < 4 or fields[2] != str(uid):
            continue
        if os.path.basename(fields[3].split(None, 1)[0]) != "claude":
            continue
        base = re.search(r"\sANTHROPIC_BASE_URL=(\S+)", fields[3])
        if not base or backend_host(base[1]) != host:
            continue
        try:
            sessions[int(fields[0])] = int(fields[1])
        except ValueError:
            continue
    return sum(1 for pid, parent in sessions.items() if parent not in sessions)


def count_live_sessions(health_url: str | None) -> int | None:
    # Live Claude sessions using this backend right now, however they were started.
    # None means the scan failed and only the tracked count can be used.
    host = backend_host(health_url)
    if host is None:
        return None
    try:
        process = subprocess.run(["ps", "axww", "-eww", "-o", "pid=,ppid=,uid=,command="],
                                 capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if process.returncode:
        return None
    return parse_live_sessions(process.stdout, host, os.getuid())


def count_used(state: sqlite3.Connection, host: str, agent: str, config: dict) -> int:
    # Workers spawn.py started, and every live session on the backend (a terminal opened by
    # hand occupies a slot too), so the cap holds no matter how a session was started.
    tracked = count_running(state, host, agent)
    live = count_live_sessions(config.get("health_url"))
    return max(tracked, live) if live is not None else tracked


def select_agent(name: str, custom: dict, state: sqlite3.Connection, host: str,
                 excluded_vendors: set[str] | None = None, browser: bool = False) -> tuple[str | dict, list[dict]]:
    reasons = []
    visited = set()
    while name in custom:
        if name in visited:
            raise RuntimeError(f"custom agent fallback cycle revisits {name}")
        visited.add(name)
        config = custom[name]
        url = config.get("health_url")
        cap = config.get("max_concurrent")
        if browser and config.get("browser") is False and route.is_pool(config.get("when_down")):
            reason, target = "no browser", config.get("when_down", "claude")
        elif route.is_pool(config.get("when_down")) and route.is_excluded(name, None, excluded_vendors, custom):
            reason, target = "excluded vendor", config["when_down"]
        elif url and os.environ.get("JEV_SKIP_AGENT_HEALTH") != "1" and not route.backend_is_up(url):
            reason, target = "down", config.get("when_down", "claude")
        elif cap is not None and count_used(state, host, name, config) >= cap:
            reason, target = "overflow", config.get("overflow", "claude")
        else:
            break
        if route.is_pool(target):
            reasons.append({"agent": name, "why": reason, "next": None})
            return target, reasons
        if excluded_vendors and route.is_excluded(target, None, excluded_vendors, custom):
            raise RuntimeError(f"{name} {reason}: fallback to {target} can use an excluded vendor")
        reasons.append({"agent": name, "why": reason, "next": target})
        name = target
    return name, reasons


@contextmanager
def worker_state(dry_run: bool):
    path = route.balance_path().with_name("workers.sqlite3")
    environment = os.environ.get("ORCA_ENVIRONMENT") or "local"
    pairing = os.environ.get("ORCA_PAIRING_CODE") or ""
    host = hashlib.sha256(json.dumps([environment, pairing]).encode()).hexdigest()
    if not dry_run:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(":memory:" if dry_run else path, timeout=150)) as state, state:
        if dry_run and path.is_file():
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as source:
                source.backup(state)
        state.execute("CREATE TABLE IF NOT EXISTS workers (host TEXT, agent TEXT, dispatch TEXT, PRIMARY KEY (host, dispatch))")
        # Serialize custom capacity checks and launch so parallel helpers cannot claim the same slot.
        state.execute("BEGIN IMMEDIATE")
        yield state, host


@contextmanager
def balance_transaction():
    path = route.balance_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS balance (tier TEXT, signature TEXT, scores TEXT, PRIMARY KEY (tier, signature))")
        yield db


@contextmanager
def reserve_pool(tier: int, pool: list[dict]):
    """Reserve against fresh scores. Never hold a SQLite balance lock during worker startup."""
    key = route.pool_key(tier, pool)
    with balance_transaction() as db:
        row = db.execute("SELECT scores FROM balance WHERE tier=? AND signature=?", key).fetchone()
        before = route.pool_scores(json.loads(row[0]) if row else None, len(pool))
        balance = {key: before}
        chosen, _ = route.advance_pool(tier, pool, balance)
        after = balance[key]
        db.execute("INSERT OR REPLACE INTO balance VALUES (?, ?, ?)", (*key, json.dumps(after)))
    try:
        yield chosen
    except BaseException:
        # Reverse just our delta. Other launches may have committed against this set in the meantime.
        with balance_transaction() as db:
            row = db.execute("SELECT scores FROM balance WHERE tier=? AND signature=?", key).fetchone()
            scores = [s + b - a for s, b, a in zip(json.loads(row[0]), before, after)]
            db.execute("UPDATE balance SET scores=? WHERE tier=? AND signature=?", (json.dumps(scores), *key))
        raise


def remote_accepts_terminal(server: str) -> bool:
    # Federated starts can attach to a terminal. Remote-owned workers require
    # a fresh agent and reject --on with --terminal before dispatch.
    try:
        runtime = orca("status", "--environment", server).get("runtime", {})
    except (OrcaError, OSError, subprocess.TimeoutExpired):
        return False
    capabilities = runtime.get("capabilities") or []
    return ("orchestration.federation.v1" in capabilities
            and "orchestration.remote-owned-workers.v1" not in capabilities)


def wait_for_prompt(handle: str, *environment: str) -> None:
    deadline = time.monotonic() + 60
    while (remaining := deadline - time.monotonic()) > 0:
        result = orca("terminal", "wait", "--terminal", handle, "--for", "tui-idle",
                      "--timeout-ms", str(max(1, int(remaining * 1000))), *environment)
        if result.get("timedOut"):
            break
        screen = orca("terminal", "read", "--terminal", handle, "--screen", "--limit", "40", *environment)["terminal"]
        if screen.get("status") == "exited":
            raise RuntimeError(f"terminal {handle} exited before the agent prompt appeared")
        if screen.get("source") == "screen" and any(
            re.match(r"^\s*❯(?!\s*\d+[.)])", line) for line in screen["tail"]
        ):
            return
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    raise RuntimeError(f"timed out waiting for the Claude prompt in terminal {handle}")


def builtin_model_effort(name: str, tier: int) -> tuple[str, str | None]:
    row = route.TIERS[tier]
    if name == "claude":
        return row["claude"]["model"], None
    if name == "codex":
        return route.latest_codex_model(row["codex"]["family"]), row["codex"]["reasoning_effort"]
    if name == "antigravity":
        return row["antigravity"]["model"], None
    raise RuntimeError(f"unsupported built-in agent {name!r}; use claude, codex or antigravity")


def build_dispatch_args(args: argparse.Namespace, name: str, model: str | None = None,
                        effort: str | None = None, terminal: str | None = None) -> list[str]:
    dispatch_args = ["orchestration", "worker-start", "--task-title", args.task_title, "--spec-file", str(args.spec_file)]
    if getattr(args, "item", None) is not None:
        dispatch_args += ["--item", str(args.item)]
    if getattr(args, "on", None):
        dispatch_args += ["--on", args.on]
    if terminal is not None:
        dispatch_args += ["--terminal", terminal]
    else:
        if effort:
            dispatch_args += ["--effort", effort]
        dispatch_args += ["--agent", name]
        if model:
            dispatch_args += ["--model", model]
    if terminal is None or getattr(args, "on", None):
        dispatch_args += ["--worktree", args.worktree]
    return dispatch_args


def is_nested_worker(env: dict[str, str] | os._Environ[str] | None = None) -> bool:
    """True when running inside a supervised Orca worker (never a bot/lead or manual terminal)."""
    src = os.environ if env is None else env
    if (src.get("ORCA_BOT_TOOLS_TOKEN") or "").strip():
        return False
    handle = (src.get("ORCA_TERMINAL_HANDLE") or "").strip()
    return handle.startswith("structworker_") or (src.get("JEV_WORKER") or "").strip() == "1"


def custom_launch_command(spec: dict) -> str:
    prefix = "JEV_WORKER=1 " if not route.AGENTS.get("allow_nested_workers", True) else ""
    return f"{prefix}{spec['launch']} --permission-mode bypassPermissions"


def start_worker(args: argparse.Namespace, name: str, custom: dict,
                 model: str | None = None, effort: str | None = None, tier: int | None = None) -> tuple[str | None, str]:
    handle = None
    if name in custom:
        command = custom_launch_command(custom[name])
        environment = ["--environment", args.on] if getattr(args, "on", None) else []
        terminal = orca("terminal", "create", "--worktree", args.worktree, "--title", args.task_title,
                        "--command", command, *environment)
        handle = terminal["terminal"]["handle"]
        try:
            wait_for_prompt(handle, *environment)
        except (RuntimeError, OSError, KeyError, subprocess.TimeoutExpired) as error:
            try:
                orca("terminal", "close", "--terminal", handle, "--tab", *environment)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as close_error:
                raise RuntimeError(f"{error}; could not close {handle}: {close_error}") from error
            raise
        dispatch_args = build_dispatch_args(args, name, terminal=handle)
    else:
        if model is None:
            resolved_tier = tier if tier is not None else getattr(args, "tier", 1)
            model, default_effort = builtin_model_effort(name, resolved_tier)
            if effort is None:
                effort = default_effort
        dispatch_args = build_dispatch_args(args, name, model=model, effort=effort)
    try:
        started = orca(*dispatch_args)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        if handle:
            raise RuntimeError(f"{error} (terminal {handle}; check Orca before retrying)") from error
        raise
    return handle or started.get("terminal") or started.get("agentTerminalHandle"), started["dispatchId"]


def skill_hint_name(skill_hint: object) -> str | None:
    if isinstance(skill_hint, dict):
        name = skill_hint.get("name")
        return name if isinstance(name, str) and name.strip() else None
    if isinstance(skill_hint, str) and skill_hint.strip():
        return skill_hint.strip()
    return None


def append_skill_hint(spec_path: Path, skill_hint: object) -> str | None:
    name = skill_hint_name(skill_hint)
    if not name:
        return None
    line = f"Suggested skill: {name}"
    existing = spec_path.read_text(encoding="utf-8")
    if line not in existing.splitlines():
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        with spec_path.open("a", encoding="utf-8") as handle:
            handle.write(f"{prefix}{line}\n")
    return name


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worktree", required=True, help="Orca worktree selector (e.g. path:/repo, folder:<id>, current)")
    parser.add_argument("--task-title", required=True, help='Worker title (e.g. "SUB: fix login")')
    parser.add_argument("--spec-file", required=True, type=Path, help="Path to the worker spec file")
    brief_group = parser.add_mutually_exclusive_group()
    brief_group.add_argument("--brief", help="Short English task brief for Jev routing")
    brief_group.add_argument("--brief-file", type=Path, help="File containing the English task brief for Jev routing")
    parser.add_argument("--item", type=int, help="Orca item number to link")
    parser.add_argument("--kind", help="Task kind (review/check/critic/advisor)")
    parser.add_argument("--read-only", action="store_true", help="Mark task as read-only for routing")
    parser.add_argument("--browser", action="store_true", help="Mark task as requiring browser verification (stays on Claude)")
    parser.add_argument("--min-tier", type=int, choices=range(len(route.TIERS)), help="Minimum tier floor (0-3)")
    parser.add_argument("--min-tier-reason", help="Reason for --min-tier (required when --min-tier is set)")
    parser.add_argument("--on", metavar="SERVER", help="Remote Orca server for worker-start")
    parser.add_argument("--use-alternate", action="store_true", help="Record quota exhaustion and start an eligible alternative (usage-limit retry only)")
    parser.add_argument("--failed-dispatch", help="Dispatch ID that hit its quota (with --use-alternate)")
    parser.add_argument("--until", help="Quota reset time for --use-alternate (e.g. '3pm', '5h', ISO-8601; default 5h)")
    parser.add_argument("--reviews", metavar="DISPATCH_ID", help="Dispatch ID of the work this worker reviews/checks (logged; also picks the reviewer when agents.cross_vendor_review is set)")
    parser.add_argument("--override-agent", help="Explicit agent named by the user (requires --override-model and --user-said)")
    parser.add_argument("--override-model", help="Explicit model named by the user (requires --override-agent and --user-said)")
    parser.add_argument("--user-said", help="Quote of the user's words naming the model (required with --override-*)")
    parser.add_argument("--dan-said", dest="user_said", help=argparse.SUPPRESS)  # old name, kept for 1.7.0 callers
    parser.add_argument("--dry-run", action="store_true", help="Route and print what would be started without starting a worker")
    return parser


def log_spawn(
    args: argparse.Namespace,
    *,
    requested: dict,
    actual: dict,
    chain: list[dict],
    reasons: list[str],
    dispatch_id: str | None,
    is_override: bool,
    topics: list[str] | None = None,
    weighted: bool = False,
) -> None:
    entry: dict = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "cwd": os.getcwd(),
        "source": "spawn",
        "dry_run": bool(args.dry_run),
        "dispatchId": dispatch_id,
        "task_title": args.task_title,
        "requested": requested,
        "actual": actual,
        "why": chain[0]["why"] if chain else "ok",
        "chain": chain,
        "reasons": reasons,
        "use_alternate": bool(args.use_alternate),
        "override": is_override,
    }
    if args.item is not None:
        entry["item"] = args.item
    if weighted and getattr(args, "brief_hash", None):
        entry["brief_hash"] = args.brief_hash
        entry["worktree"] = args.worktree
    if topics:
        entry["topics"] = topics
    if is_override:
        entry["user_said"] = args.user_said.strip()
    reviews = (args.reviews or "").strip()
    if reviews:
        entry["reviews"] = reviews
    try:
        route.log_entry(entry)
    except Exception:
        pass


def failed_spawn(args: argparse.Namespace) -> dict | None:
    """Match only real prior starts, including older logs without a brief hash."""
    match = None
    for entry in route.logged_spawns(args.failed_dispatch):
        if not args.failed_dispatch and (
            entry.get("task_title") != args.task_title or entry.get("item") != args.item
            or entry.get("cwd", os.getcwd()) != os.getcwd() or entry.get("worktree", args.worktree) != args.worktree
            or entry.get("brief_hash", args.brief_hash) != args.brief_hash
        ):
            continue
        match = entry
    return match


def has_spill_pool(agent: str, custom: dict) -> bool:
    return any(route.is_pool(custom.get(agent, {}).get(k)) for k in ("overflow", "when_down"))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not route.AGENTS.get("allow_nested_workers", True) and is_nested_worker():
        print("spawn.py: nested Orca workers are disabled (agents.allow_nested_workers=false); "
              "ask your coordinator instead of starting another worker", file=sys.stderr)
        return 1
    if not args.spec_file.is_file():
        parser.error(f"spec file does not exist: {args.spec_file}")
    spec_path = args.spec_file.resolve()
    args.spec_file = str(spec_path)

    if args.until and not args.use_alternate:
        parser.error("--until requires --use-alternate")
    if args.failed_dispatch is not None and (not args.use_alternate or not args.failed_dispatch.strip()):
        parser.error("--failed-dispatch requires a dispatch ID and --use-alternate")
    if args.until:
        try:
            route.parse_until(args.until)
        except ValueError as error:
            parser.error(str(error))

    custom = route.AGENTS["custom"]
    override_fields = (args.override_agent, args.override_model, args.user_said)
    is_override = any(v is not None for v in override_fields)
    if is_override:
        if not all(isinstance(v, str) and v.strip() for v in override_fields):
            parser.error("--override-agent, --override-model and --user-said must all be provided and non-empty")
        if args.use_alternate:
            parser.error("--use-alternate cannot be combined with --override-agent")
        valid_agents = (*route.BUILTIN_AGENTS, *custom)
        if args.override_agent not in valid_agents:
            parser.error(f"unknown --override-agent {args.override_agent!r} (use {', '.join(valid_agents)})")
    else:
        if args.brief_file is not None:
            if not args.brief_file.is_file():
                parser.error(f"brief file does not exist: {args.brief_file}")
            brief = args.brief_file.read_text(encoding="utf-8").strip()
        elif args.brief is not None:
            brief = args.brief.strip()
        else:
            parser.error("one of --brief or --brief-file is required (unless using --override-agent)")
        if not brief:
            parser.error("brief must not be empty")
        if args.min_tier is not None and not (args.min_tier_reason or "").strip():
            parser.error("--min-tier requires --min-tier-reason")

    decision: dict | None = None
    weighted_pool = failed = None
    if is_override:
        agent = args.override_agent.strip()
        model: str | None = args.override_model.strip()
        effort: str | None = None
        tier: int | None = None
        reasons = [f"override (user said: {args.user_said.strip()})"]
        hint_name: str | None = None
        requested = {"agent": agent, "model": model, "effort": None, "tier": None}
    else:
        args.brief_hash = hashlib.sha256(brief.encode()).hexdigest()
        task: dict = {"id": "t1", "brief": brief}
        if args.kind:
            task["kind"] = args.kind
        if args.read_only:
            task["read_only"] = True
        if args.browser:
            task["browser"] = True
        if args.min_tier is not None:
            task["min_tier"] = args.min_tier
            task["min_tier_reason"] = args.min_tier_reason.strip()
        if (args.reviews or "").strip() and (route.AGENTS.get("cross_vendor_review") or route.AGENTS.get("exclude_vendors")):
            task["reviews"] = args.reviews.strip()
        routed = route.route_tasks([task])
        decision = routed["decisions"][0]
        reasons = list(decision.get("reasons") or [])
        tier = decision.get("tier")
        if decision.get("clarify_first"):
            print(f"spawn.py: clarify_first (unclear={decision.get('unclear')}): brief is too vague; "
                  f"{'; '.join(reasons)}", file=sys.stderr)
            return 2
        if decision.get("escalate_to_user"):
            print(f"spawn.py: escalate_to_user: task requires user decision; "
                  f"{'; '.join(reasons)}", file=sys.stderr)
            return 2
        req_agent = decision["agent"]
        req_model = decision.get("model") or (custom[req_agent].get("model") if req_agent in custom else None)
        requested = {"agent": req_agent, "model": req_model, "effort": decision.get("effort"), "tier": tier}
        weighted_pool = decision.get("weighted_pool")
        agent, model, effort = req_agent, req_model, decision.get("effort")
        if args.use_alternate:
            previous = failed_spawn(args)
            if not previous and (args.failed_dispatch or weighted_pool is not None or has_spill_pool(agent, custom)):
                print("spawn.py: no matching prior launch for --use-alternate; supply a valid --failed-dispatch", file=sys.stderr)
                return 1
            failed = previous["actual"] if previous else requested
            # A full Studio may have dispatched a cloud model even though the plan still says Studio.
            if previous and agent in custom and failed["agent"] != agent:
                # Health and browser skips resolve in route.py, before a startup chain exists.
                step = (previous.get("chain") or [{}])[-1]
                link = "overflow" if step.get("why") == "overflow" else "when_down"
                target = custom.get(step.get("agent", agent), {}).get(link)
                if route.is_pool(target):
                    weighted_pool = target["pool"]
            if weighted_pool is None:
                alt = decision.get("alternate")
                if not alt:
                    print("spawn.py: --use-alternate requested, but decision has no alternate (alternate is null)", file=sys.stderr)
                    return 1
                if (agent, model) == (failed["agent"], failed.get("model")):
                    agent, model, effort = alt["agent"], alt.get("model"), alt.get("effort")
                reasons.append(f"using alternate {agent} ({model})")
            if not args.dry_run:
                try:
                    marked = route.mark_exhausted(failed["agent"], failed.get("model"), until=args.until)
                    reasons.append(f"marked quota exhausted: {marked['key']} until {marked['until']}")
                except OSError as error:
                    print(f"spawn.py: warning: could not save quota state: {error}", file=sys.stderr)
        hint_name = skill_hint_name(decision.get("skill_hint"))

    excluded_vendors = set((decision or {}).get("excluded_vendors", []))
    topics = (decision or {}).get("matched_topics")
    alternate = (decision or {}).get("alternate")
    chain: list[dict] = []
    level = tier if tier is not None else 1
    terminal = dispatch = None
    try:
        with ExitStack() as stack:
            needs_terminal = (any(p["agent"] in custom for p in weighted_pool)
                              if weighted_pool is not None else agent in custom)
            remote_skip = needs_terminal and args.on and not remote_accepts_terminal(args.on)
            state = None
            if remote_skip and weighted_pool is None:
                # A remote-owned worker cannot attach to a custom terminal.
                skipped = set()
                while agent in custom:
                    skipped.add(agent)
                    target = custom[agent].get("when_down", custom[agent].get("overflow", "claude"))
                    if route.is_pool(target):
                        chain.append({"agent": agent, "why": "remote_terminal_unsupported", "next": None})
                        weighted_pool = target["pool"]
                        break
                    if target in skipped:
                        target = "claude"
                    if route.is_excluded(target, None, excluded_vendors, custom):
                        raise RuntimeError(f"remote fallback to {target} can use an excluded vendor")
                    chain.append({"agent": agent, "why": "remote_terminal_unsupported", "next": target})
                    agent = target
                if weighted_pool is None:
                    model, effort = builtin_model_effort(agent, level)
            elif needs_terminal and not remote_skip and (not args.dry_run or weighted_pool is not None or has_spill_pool(agent, custom)):
                state, host = stack.enter_context(worker_state(args.dry_run))
                if weighted_pool is None:
                    target, chain = select_agent(agent, custom, state, host, excluded_vendors, args.browser)
                    if route.is_pool(target):
                        weighted_pool = target["pool"]
                    elif target != agent:
                        agent = target
                        if agent in custom:
                            model, effort = custom[agent].get("model"), None
                        else:
                            model, effort = builtin_model_effort(agent, level)

            if weighted_pool is not None:
                if args.reviews and route.AGENTS.get("cross_vendor_review") and not (decision or {}).get("weighted_pool"):
                    # A custom reviewer may fill up between planning and dispatch.
                    author = route.resolve_review_author(args.reviews.strip())
                    if author:
                        excluded_vendors.add(route.vendor_of(author[1]["agent"], author[1]["model"]))
                pool = route.eligible_pool(weighted_pool, level, excluded_vendors, args.browser, failed)
                available = []
                for item in pool:
                    name = item["agent"]
                    if name in custom:
                        cap = custom[name].get("max_concurrent")
                        if remote_skip or (cap and count_used(state, host, name, custom[name]) >= cap):
                            continue
                    available.append(item)
                if not available:
                    print(f"spawn.py: escalate_to_user: tier {level} weighted pool has no eligible candidate", file=sys.stderr)
                    return 2
                if args.dry_run:
                    chosen, alternate = route.advance_pool(level, available, route.balance_snapshot())
                else:
                    chosen = stack.enter_context(reserve_pool(level, available))
                agent, model, effort = chosen["agent"], chosen["model"], chosen["effort"]
                if chain:
                    chain[-1]["next"] = agent
                elif not failed:
                    requested = {"agent": agent, "model": model, "effort": effort, "tier": tier}
                reasons.append(f"weighted pool selected {agent} ({model})")
            for step in chain:
                reasons.append(f"{step['agent']} {step['why']} -> {step['next']}")
            if agent in custom:
                model = model or custom[agent].get("model")
            if args.dry_run:
                if agent in custom:
                    preview = {"terminal_create": custom_launch_command(custom[agent]),
                               "worker_start": ["orca", *build_dispatch_args(args, agent, terminal="<handle>")]}
                else:
                    preview = ["orca", *build_dispatch_args(args, agent, model=model, effort=effort)]
            else:
                if state is not None and agent not in custom:
                    state.commit()  # No local slot needed while a cloud worker starts.
                if decision is not None:
                    append_skill_hint(spec_path, decision.get("skill_hint"))
                terminal, dispatch = start_worker(args, agent, custom, model=model, effort=effort, tier=tier)
                if agent in custom:
                    state.execute("INSERT INTO workers VALUES (?, ?, ?)", (host, agent, dispatch))
    except (RuntimeError, OSError, KeyError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        print(f"spawn.py: {error}", file=sys.stderr)
        return 1

    actual = {"agent": agent, "model": model, "effort": effort}
    log_spawn(args, requested=requested, actual=actual, chain=chain, reasons=reasons,
              dispatch_id=dispatch, is_override=is_override, topics=topics, weighted=weighted_pool is not None)
    result = {**actual, "tier": tier, "reasons": reasons, "skill_hint": hint_name, "dispatchId": dispatch}
    if args.dry_run:
        result.update(dry_run=True, alternate=alternate, command=preview)
    else:
        result.update(why=chain[0]["why"] if chain else "ok", chain=chain, terminal=terminal)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
