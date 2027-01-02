#!/usr/bin/env python3
"""Pick a model tier for each delegated task, using TypeSafe Jev.

Input (stdin, JSON):
  {"tasks": [{"id": "a", "brief": "English task description", "attempt": 0, "prev_tier": null,
              "min_tier": null, "min_tier_reason": null, "max_tier": null, "max_tier_reason": null,
              "kind": null, "read_only": false, "browser": false, "agent": null, "agent_reason": null,
              "reviews": null}]}
All fields except id and brief are optional. prev_tier (0-3) is the tier that failed: a retry then goes to at least
prev_tier + 1. max_tier (0-3) caps the result when the user asked for a cheaper model; it wins over min_tier.
Output (stdout, JSON): one decision per task, with the model to use in Claude Code and in Codex,
plus "agent" (claude, codex, antigravity or a custom name), "model", "effort" and "alternate" (see the `agents` setting),
"launch" for custom agents, and "max_concurrent" and "overflow" for agents with a capacity limit,
plus "skill_hint": {"name", "confidence"} naming an installed skill the sub-agent could load, or null.

Jev only judges the task. Code owns the policy: coverage threshold, floors, retries, model table.
JEV_PROVIDER picks who serves the judgment model: typesafe (default), openrouter, local, or clef (see models.json).
A provider with "fallback_provider" (local) is checked for reachability first; if it is down or fails and the
fallback has its key, the whole wave is asked there instead, and the output names the provider actually used.
User settings (~/.config/jev/settings.json, .jev.json) can add a quality level and weighted topics; see README.
Stdlib only, so it runs the same under Claude Code, Codex, or any other agent.
"""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
import re
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "models.json").read_text(encoding="utf-8"))


def load_setting(name: str) -> str | None:
    value = os.environ.get(name)
    if value:
        return value
    # Agent shells often skip the interactive profile (Codex passes only core env vars), so read it directly.
    pattern = re.compile(rf"""^\s*(?:export\s+)?{re.escape(name)}=["']?([^"'\s]+)""")
    for profile in (".zshenv", ".zshrc", ".zprofile", ".bash_profile", ".profile"):
        path = Path.home() / profile
        if path.is_file():
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                match = pattern.match(line)
                if match:
                    return match.group(1)
    return None


def load_key(name: str) -> str | None:
    """Read a provider API key from `name`, or from the file path in `<name>_FILE`."""
    value = load_setting(name)
    if value:
        return value
    key_file = load_setting(f"{name}_FILE")
    if key_file:
        try:
            text = Path(key_file).expanduser().read_text(encoding="utf-8").strip()
            if text:
                return text
        except OSError:
            return None
    return None


AGENT_KEYS = {"default", "tiers", "weights", "read_only", "claude_only", "topics", "fallback", "custom", "second_opinion", "quota_chain", "allow_nested_workers", "cross_vendor_review", "exclude_vendors"}
AGENT_SPEC_KEYS = {"agent", "model", "effort"}
BUILTIN_AGENTS = ("claude", "codex", "antigravity")
CUSTOM_AGENT_KEYS = {"launch", "model", "health_url", "max_concurrent", "overflow", "when_down", "browser", "vendor"}
DEFAULT_QUOTA_TTL_SECONDS = 5 * 3600
DEFAULT_CUSTOM_VENDOR = "local"


def merge_agents(base: dict, new: dict) -> None:
    """Merge agent mappings per key, replacing lists and scalars."""
    for key, value in new.items():
        if key in ("tiers", "topics", "quota_chain", "exclude_vendors") and isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key].update(value)
        elif (key in ("read_only", "claude_only") and isinstance(value, dict) and isinstance(base.get(key), dict)
              and (key == "claude_only" or not AGENT_SPEC_KEYS.intersection(value.keys() | base[key].keys()))):
            merge_agents(base[key], value)
        else:
            base[key] = value


def parse_custom_agents(raw: object, warnings: list[str], weights: dict | None = None) -> dict:
    if not isinstance(raw, dict):
        warnings.append("agents.custom must be an object")
        return {}
    custom = {}
    for name, value in raw.items():
        label = f"agents.custom.{name}"
        if not name.strip() or name in BUILTIN_AGENTS:
            warnings.append(f"{label}: reserved or empty agent name")
            continue
        command = value.get("launch") if isinstance(value, dict) else None
        if not isinstance(command, str) or not command.strip() or "\0" in command:
            warnings.append(f"{label}: launch must be a non-empty command")
            continue
        spec = custom[name] = {"launch": command}
        for key in value.keys() - CUSTOM_AGENT_KEYS:
            warnings.append(f"{label}: unknown key {key}")
        for key in ("model", "health_url", "vendor"):
            if key not in value:
                continue
            field = value[key]
            valid = isinstance(field, str) and bool(field.strip())
            if valid and key == "health_url":
                try:
                    url = urllib.parse.urlsplit(field)
                    valid = (url.scheme in ("http", "https") and bool(url.hostname)
                             and url.username is None and not any(ch.isspace() for ch in field)
                             and (url.port is None or url.port > 0))
                except ValueError:
                    valid = False
            if valid:
                spec[key] = field
            else:
                warnings.append(f"{label}: invalid {key}")
        if "max_concurrent" in value:
            cap = value["max_concurrent"]
            if type(cap) is int and cap > 0:
                spec["max_concurrent"] = cap
            else:
                warnings.append(f"{label}: max_concurrent must be a positive integer")
        if "browser" in value:
            if isinstance(value["browser"], bool):
                spec["browser"] = value["browser"]
            else:
                warnings.append(f"{label}: browser must be true or false")

    names = (*BUILTIN_AGENTS, *custom)
    for link in ("when_down", "overflow"):
        for name, spec in custom.items():
            if link in raw[name]:
                target = raw[name][link]
                if target in names:
                    spec[link] = target
                elif is_pool(target):
                    spec[link] = parse_pool(target, f"agents.custom.{name}.{link}", names, weights, warnings)
                else:
                    warnings.append(f"agents.custom.{name}.{link}: unknown agent {target!r}")
        visited = set()
        for name in custom:
            path = {}
            while name in custom and name not in visited and name not in path:
                path[name] = len(path)
                name = custom[name].get(link, "claude")
                if isinstance(name, dict):
                    name = None
            if name in path:
                cycle = list(path)[path[name]:]
                warnings.append(f"agents.custom: {link} cycle ({' -> '.join([*cycle, name])})")
                for member in cycle:
                    custom[member].pop(link)
            visited.update(path)
    return custom


RETIRED_ANTIGRAVITY_PREFIX = "gemini-4-argon-"
RETIRED_ANTIGRAVITY_DATE = "2026-12-15"
RETIRED_ANTIGRAVITY_FALLBACK = "gemini-4-carbon-high"


def map_retired_antigravity_model(model: str, warnings: list[str], label: str) -> str:
    """Map retired gemini-4-argon-* ids to gemini-4-carbon-* (same level if known, else high) and warn on stderr."""
    if model != "gemini-4-argon" and not model.startswith(RETIRED_ANTIGRAVITY_PREFIX):
        return model
    level = model[len(RETIRED_ANTIGRAVITY_PREFIX):] if model.startswith(RETIRED_ANTIGRAVITY_PREFIX) else ""
    candidate = f"gemini-4-carbon-{level}"
    replacement = candidate if candidate in CONFIG["agents"]["antigravity_models"] else RETIRED_ANTIGRAVITY_FALLBACK
    message = f"{label}: antigravity model {model!r} was retired on {RETIRED_ANTIGRAVITY_DATE}; using {replacement!r} instead"
    warnings.append(message)
    print(f"jev: warning: {message}", file=sys.stderr)
    return replacement


def parse_agent_spec(value, label: str, default_agent: str, names: tuple[str, ...], warnings: list[str]) -> dict | None:
    """One tier entry ("codex" or {"agent", "model", "effort"}) as {"agent", "model", "effort"}, or None with a warning."""
    spec = {"agent": value} if isinstance(value, str) else value
    if not isinstance(spec, dict):
        warnings.append(f"{label}: must be an agent name or an object")
        return None
    agent = spec.get("agent", default_agent)
    if agent not in names:
        warnings.append(f"{label}: unknown agent {agent!r} (use {', '.join(names)})")
        return None
    for key in spec.keys() - AGENT_SPEC_KEYS:
        warnings.append(f"{label}: unknown key {key}")
    model, effort = spec.get("model"), spec.get("effort")
    if agent not in BUILTIN_AGENTS:
        if model is not None and not (isinstance(model, str) and model.strip()):
            warnings.append(f"{label}: invalid {agent} model {model!r}")
            return None
        if effort is not None:
            warnings.append(f"{label}: {agent} does not accept effort")
            return None
        return {"agent": agent, "model": model, "effort": None}
    known = CONFIG["agents"][{"claude": "claude_models", "codex": "codex_families", "antigravity": "antigravity_models"}[agent]]
    # Claude Code's Agent tool takes only the aliases, so a full claude-... name is not accepted. Codex takes full gpt-... names,
    # Antigravity any gemini-... id from `agy models` (the effort is part of the id).
    prefix = {"codex": "gpt-", "antigravity": "gemini-"}.get(agent)
    if model is not None and not (isinstance(model, str) and (model in known or (prefix and model.startswith(prefix)))):
        warnings.append(f"{label}: unknown {agent} model {model!r} (use {', '.join(known)}{f' or a full name starting {prefix}' if prefix else '; full claude-... names are not accepted'})")
        return None
    if effort is not None and not CONFIG["agents"]["efforts"][agent]:
        warnings.append(f"{label}: {agent} does not accept effort; pick the level in the model name")
        return None
    if effort is not None and effort not in CONFIG["agents"]["efforts"][agent]:
        warnings.append(f"{label}: unknown {agent} effort {effort!r} (use {', '.join(CONFIG['agents']['efforts'][agent])})")
        return None
    if agent == "antigravity" and isinstance(model, str):
        model = map_retired_antigravity_model(model, warnings, label)
    return {"agent": agent, "model": model, "effort": effort}


def is_pool(value) -> bool:
    return isinstance(value, list) or isinstance(value, dict) and "pool" in value


def parse_weights(raw, label: str, warnings: list[str]) -> dict:
    if not isinstance(raw, dict):
        warnings.append(f"{label} must be an object")
        return {}
    weights = {}
    for name, weight in raw.items():
        if type(weight) is int and weight >= 0:
            weights[name] = weight
        else:
            warnings.append(f"{label}.{name} must be a non-negative integer")
    return weights


def parse_pool(raw, label: str, names: tuple[str, ...], weights: dict | None, warnings: list[str]) -> dict:
    """Keep even an empty pool strict, so invalid entries cannot enable an unrelated default."""
    local = dict(weights or {})
    if isinstance(raw, dict):
        local.update(parse_weights(raw.get("weights", {}), f"{label}.weights", warnings))
        raw = raw["pool"]
    pool = []
    for i, item in enumerate(raw if isinstance(raw, list) else []):
        where = f"{label}[{i}]"
        if not isinstance(item, dict) or "agent" not in item:
            warnings.append(f"{where} must be an object with an agent")
            continue
        spec = parse_agent_spec({k: v for k, v in item.items() if k != "weight"}, where, "claude", names, warnings)
        if spec:
            weight = item.get("weight", local.get(spec["agent"], 1))
            if type(weight) is not int or weight < 0:
                warnings.append(f"{where}.weight must be a non-negative integer")
            elif weight:
                pool.append({**spec, "weight": weight})
    if not pool:
        warnings.append(f"{label} needs a non-empty pool with positive weights")
    return {"pool": pool}


def parse_agent_tiers(raw, label: str, default_agent: str, names: tuple[str, ...], warnings: list[str],
                      weights: dict | None = None) -> dict[int, dict]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        warnings.append(f"{label} must be an object")
        return {}
    tiers = {}
    for key, value in raw.items():
        if not (isinstance(key, str) and key.isdigit() and int(key) < len(CONFIG["tiers"])):
            warnings.append(f"{label}: tier key {key} is not a tier number 0-{len(CONFIG['tiers']) - 1}")
            continue
        if is_pool(value):
            spec = parse_pool(value, f"{label}: tier {key}", names, weights, warnings)
        else:
            spec = parse_agent_spec(value, f"{label}: tier {key}", default_agent, names, warnings)
        if spec:
            tiers[int(key)] = spec
    return tiers


def parse_second_opinion(raw: object, default_agent: str, names: tuple[str, ...], warnings: list[str]) -> dict | None:
    """Optional post-work read-only review setting: {agent, model?, effort?, when: {min_tier?, min_risky?}}."""
    if raw is None or raw is False:
        return None
    if not isinstance(raw, dict):
        warnings.append("agents.second_opinion must be an object or false")
        return None
    for key in raw.keys() - (AGENT_SPEC_KEYS | {"when"}):
        warnings.append(f"agents.second_opinion: unknown key {key}")
    spec = parse_agent_spec({k: v for k, v in raw.items() if k in AGENT_SPEC_KEYS}, "agents.second_opinion", default_agent, names, warnings)
    if not spec:
        return None
    raw_when = raw.get("when")
    if not isinstance(raw_when, dict):
        warnings.append("agents.second_opinion.when must be an object with min_tier or min_risky")
        return None
    for key in raw_when.keys() - {"min_tier", "min_risky"}:
        warnings.append(f"agents.second_opinion.when: unknown key {key}")
    when: dict = {}
    if "min_tier" in raw_when:
        floor = raw_when["min_tier"]
        if type(floor) is int and 0 <= floor < len(CONFIG["tiers"]):
            when["min_tier"] = floor
        else:
            warnings.append(f"agents.second_opinion.when.min_tier must be a tier number 0-{len(CONFIG['tiers']) - 1}")
    if "min_risky" in raw_when:
        threshold = raw_when["min_risky"]
        if isinstance(threshold, (int, float)) and not isinstance(threshold, bool) and 0.0 <= float(threshold) <= 1.0:
            when["min_risky"] = float(threshold)
        else:
            warnings.append("agents.second_opinion.when.min_risky must be a number from 0 to 1")
    if not when:
        warnings.append("agents.second_opinion.when must set min_tier or min_risky")
        return None
    return {**spec, "when": when}


def parse_quota_chain(raw: object, default_agent: str, names: tuple[str, ...], warnings: list[str]) -> dict[str, list[dict]]:
    """Optional quota-exhaustion fallback chains: {"claude:fable": [spec, ...]} or {"claude": [spec, ...]}."""
    if raw is None or raw is False:
        return {}
    if not isinstance(raw, dict):
        warnings.append("agents.quota_chain must be an object or false")
        return {}
    chains: dict[str, list[dict]] = {}
    for key, entries in raw.items():
        label = f"agents.quota_chain.{key}"
        if not isinstance(key, str) or not key.strip():
            warnings.append("agents.quota_chain: empty key")
            continue
        if ":" in key:
            agent_name, model_name = key.split(":", 1)
            if not model_name.strip():
                warnings.append(f"{label}: empty model name")
                continue
            key_spec = parse_agent_spec({"agent": agent_name, "model": model_name}, label, default_agent, names, warnings)
            chain_key = f"{key_spec['agent']}:{key_spec['model']}" if key_spec else key
        else:
            key_spec = parse_agent_spec({"agent": key}, label, default_agent, names, warnings)
            chain_key = key
        if not key_spec:
            continue
        if not isinstance(entries, list):
            warnings.append(f"{label} must be a list of agent specs")
            continue
        parsed: list[dict] = []
        for idx, item in enumerate(entries):
            spec = parse_agent_spec(item, f"{label}[{idx}]", default_agent, names, warnings)
            if spec:
                parsed.append(spec)
        if parsed:
            chains[chain_key] = parsed
    return chains


def known_vendors(custom: dict) -> set[str]:
    return {*CONFIG["agents"]["vendors"]["agents"].values(), DEFAULT_CUSTOM_VENDOR,
            *(spec["vendor"].strip().lower() for spec in custom.values() if "vendor" in spec)}


def vendor_of(agent: str, model: str | None, custom: dict | None = None) -> str:
    """Resolve the vendor by custom override, model prefix, then agent name."""
    backend = (AGENTS["custom"] if custom is None else custom).get(agent, {})
    if vendor := backend.get("vendor"):
        return vendor.strip().lower()
    vendors = CONFIG["agents"]["vendors"]
    for prefix, name in vendors["model_prefixes"].items():
        if model and model.startswith(prefix):
            return name
    return vendors["agents"].get(agent, DEFAULT_CUSTOM_VENDOR)


def is_excluded(agent_name: str, model_name: str | None, excluded_vendors: set[str], custom: dict | None = None) -> bool:
    """Check all possible fallback destinations, including mixed when_down/overflow cycles."""
    if not excluded_vendors:
        return False
    custom = AGENTS["custom"] if custom is None else custom
    pending = [(agent_name, model_name)]
    seen = set()
    while pending:
        name, model = pending.pop()
        if is_pool(name):
            # Weighted links filter each destination at selection time.
            continue
        backend = custom.get(name, {})
        if vendor_of(name, model or backend.get("model"), custom) in excluded_vendors:
            return True
        if name in custom and name not in seen:
            seen.add(name)
            # Remote terminals use when_down, then overflow, then Claude. Health/browser skips default to Claude.
            if "when_down" in backend or "overflow" not in backend or backend.get("health_url") or backend.get("browser") is False:
                pending.append((backend.get("when_down", "claude"), None))
            if "overflow" in backend or "max_concurrent" in backend:
                pending.append((backend.get("overflow", "claude"), None))
    return False


def parse_exclude_vendors(raw: object, topics: dict, agents: dict, warnings: list[str]) -> dict:
    if not isinstance(raw, dict):
        warnings.append("agents.exclude_vendors must be an object")
        return {}
    custom = agents["custom"]
    known = known_vendors(custom)
    exclusions = {}
    for topic, values in raw.items():
        label = f"agents.exclude_vendors.{topic}"
        if not isinstance(values, list):
            warnings.append(f"{label} must be a list of vendors")
            continue
        if not values:
            continue
        if topic not in topics:
            warnings.append(f"{label}: topic is not active (no weight above 0)")
            continue
        vendors = set()
        for value in values:
            if isinstance(value, str) and value.strip().lower() in known:
                vendors.add(value.strip().lower())
            else:
                warnings.append(f"{label}: unknown vendor {value!r} (use {', '.join(sorted(known))})")
        if vendors:
            exclusions[topic] = sorted(vendors)
            spec = agents["topics"].get(topic)
            if spec and is_excluded(spec["agent"], spec.get("model"), vendors, custom):
                warnings.append(f"agents.topics.{topic} can route to a vendor excluded by {label}")
    return exclusions


def parse_cross_vendor_review(raw: object, custom: dict, default_agent: str, names: tuple[str, ...], warnings: list[str]) -> dict | None:
    """Optional reviewers from another vendor than the author: {"order": [spec, ...], "by_author": {"google": [spec, ...]}}."""
    if raw is None or raw is False:
        return None
    label = "agents.cross_vendor_review"
    if not isinstance(raw, dict):
        warnings.append(f"{label} must be an object or false")
        return None
    for key in raw.keys() - {"order", "by_author"}:
        warnings.append(f"{label}: unknown key {key}")

    def parse_list(value: object, where: str) -> list[dict] | None:
        if not isinstance(value, list):
            warnings.append(f"{where} must be a list of agent specs")
            return None
        specs = [spec for idx, item in enumerate(value) if (spec := parse_agent_spec(item, f"{where}[{idx}]", default_agent, names, warnings))]
        # An empty list is a choice (no cross-vendor review for this author); a list of only bad entries is a mistake.
        return specs if specs or not value else None

    order = parse_list(raw.get("order", []), f"{label}.order") or []
    raw_by_author = raw.get("by_author", {})
    if not isinstance(raw_by_author, dict):
        warnings.append(f"{label}.by_author must be an object")
        raw_by_author = {}
    vendors = known_vendors(custom)
    by_author: dict[str, list[dict]] = {}
    for key, value in raw_by_author.items():
        vendor = key.strip().lower()
        if vendor not in vendors:
            warnings.append(f"{label}.by_author: unknown vendor {key!r} (use {', '.join(sorted(vendors))})")
        elif (specs := parse_list(value, f"{label}.by_author.{key}")) is not None:
            by_author[vendor] = specs
    if not order and not any(by_author.values()):
        warnings.append(f"{label} must list at least one reviewer in order or by_author")
        return None
    return {"order": order, "by_author": by_author}


def parse_agent_topics(raw: object, topics: dict, default_agent: str, names: tuple[str, ...], warnings: list[str]) -> dict[str, dict]:
    """Optional per-topic agent routing: {"visual": "codex" | {"agent", "model", "effort"}}."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        warnings.append("agents.topics must be an object")
        return {}
    routed: dict[str, dict] = {}
    for name, value in raw.items():
        if value is None:
            continue
        if not isinstance(name, str) or not name.strip():
            warnings.append("agents.topics: empty topic name")
            continue
        spec = parse_agent_spec(value, f"agents.topics.{name}", default_agent, names, warnings)
        if spec:
            routed[name] = spec
        if name not in topics:
            warnings.append(f"agents.topics: topic {name} is not active (no weight above 0), so it cannot be checked")
    return routed


def parse_agents(raw: dict, topics: dict, warnings: list[str]) -> dict:
    """Validate the merged `agents` settings. A bad value is dropped with a warning; no section means unconfigured."""
    agents = {"configured": False, "default": "claude", "tiers": {}, "read_only_tiers": {}, "claude_only_topics": [],
              "claude_only_kinds": list(CONFIG["agents"]["claude_only_kinds"]), "claude_only_min_tier": None,
              "claude_only_browser": True, "claude_only_agent": None, "topics": {}, "fallback": True, "custom": {},
              "second_opinion": None, "quota_chain": {}, "allow_nested_workers": True, "cross_vendor_review": None, "exclude_vendors": {}}
    if not raw:
        return agents
    agents["configured"] = True
    for key in raw.keys() - AGENT_KEYS:
        warnings.append(f"agents: unknown key {key}")
    weights = parse_weights(raw.get("weights", {}), "agents.weights", warnings)
    if weights:
        agents["weights"] = weights
    agents["custom"] = parse_custom_agents(raw.get("custom", {}), warnings, weights)
    names = (*BUILTIN_AGENTS, *agents["custom"])
    default_agent = "claude"
    if "default" in raw:
        spec = parse_agent_spec(raw["default"], "agents.default", default_agent, names, warnings)
        if spec:
            default_agent = spec["agent"]
            agents["default"] = spec if isinstance(raw["default"], dict) else default_agent
    agents["tiers"] = parse_agent_tiers(raw.get("tiers"), "agents.tiers", default_agent, names, warnings, weights)
    read_only = raw.get("read_only", {})
    if isinstance(read_only, dict) and not AGENT_SPEC_KEYS.intersection(read_only):
        agents["read_only_tiers"] = parse_agent_tiers(read_only.get("tiers"), "agents.read_only.tiers", default_agent, names, warnings, weights)
    else:
        spec = parse_agent_spec(read_only, "agents.read_only", default_agent, names, warnings)
        if spec:
            agents["read_only_tiers"] = dict.fromkeys(range(len(CONFIG["tiers"])), spec)
    claude_only = raw.get("claude_only", {})
    if isinstance(claude_only, dict):
        for key, label in (("topics", "claude_only_topics"), ("kinds", "claude_only_kinds")):
            if key not in claude_only:
                continue
            value = claude_only[key]
            if isinstance(value, list) and all(isinstance(item, str) for item in value):
                agents[label] = [item.lower() if key == "kinds" else item for item in value]
            else:
                warnings.append(f"agents.claude_only.{key} must be a list of names")
        if "browser" in claude_only:
            if isinstance(claude_only["browser"], bool):
                agents["claude_only_browser"] = claude_only["browser"]
            else:
                warnings.append("agents.claude_only.browser must be true or false")
        if "min_tier" in claude_only:
            floor = claude_only["min_tier"]
            if type(floor) is int and 0 <= floor < len(CONFIG["tiers"]):
                agents["claude_only_min_tier"] = floor
            else:
                warnings.append(f"agents.claude_only.min_tier must be a tier number 0-{len(CONFIG['tiers']) - 1}")
        if "agent" in claude_only and claude_only["agent"] is not None:
            spec = parse_agent_spec(claude_only["agent"], "agents.claude_only.agent", default_agent, names, warnings)
            if spec:
                agents["claude_only_agent"] = spec
        for name in agents["claude_only_topics"]:
            if name not in topics:
                warnings.append(f"agents.claude_only.topics: topic {name} is not active (no weight above 0), so it cannot be checked")
    else:
        warnings.append("agents.claude_only must be an object")
    if "topics" in raw:
        agents["topics"] = parse_agent_topics(raw["topics"], topics, default_agent, names, warnings)
    if "exclude_vendors" in raw:
        agents["exclude_vendors"] = parse_exclude_vendors(raw["exclude_vendors"], topics, agents, warnings)
    if "fallback" in raw:
        if isinstance(raw["fallback"], bool):
            agents["fallback"] = raw["fallback"]
        else:
            spec = parse_agent_spec(raw["fallback"], "agents.fallback", default_agent, names, warnings)
            if spec:
                agents["fallback"] = spec
    if "second_opinion" in raw:
        agents["second_opinion"] = parse_second_opinion(raw["second_opinion"], default_agent, names, warnings)
    if "quota_chain" in raw:
        agents["quota_chain"] = parse_quota_chain(raw["quota_chain"], default_agent, names, warnings)
    if "cross_vendor_review" in raw:
        agents["cross_vendor_review"] = parse_cross_vendor_review(raw["cross_vendor_review"], agents["custom"], default_agent, names, warnings)
    if "allow_nested_workers" in raw:
        if isinstance(raw["allow_nested_workers"], bool):
            agents["allow_nested_workers"] = raw["allow_nested_workers"]
        else:
            warnings.append("agents.allow_nested_workers must be true or false")
    return agents


def load_all_settings() -> tuple[int, dict[str, tuple[int, str]], dict, list[str]]:
    """Quality (-2..2), topics (name -> (weight 1..4, description)), agent routing and warnings from the settings files.

    ~/.config/jev/settings.json (or JEV_SETTINGS) is read first, then the nearest .jev.json from the working
    directory upwards, whose values win. No files means quality 0 and no topics: the default routing.
    A bad file or value only adds a warning; it never stops a tier decision.
    """
    warnings: list[str] = []
    paths = [Path(os.environ.get("JEV_SETTINGS") or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "jev/settings.json")]
    for folder in [Path.cwd(), *Path.cwd().parents]:
        if (folder / ".jev.json").is_file():
            paths.append(folder / ".jev.json")
            break
    quality, raw_topics, raw_agents = 0, {}, {}
    for path in paths:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            assert isinstance(data, dict), "not a JSON object"
        except (OSError, ValueError, AssertionError) as error:
            warnings.append(f"{path}: ignored ({error})")
            continue
        if "quality" in data:
            if isinstance(data["quality"], int) and not isinstance(data["quality"], bool) and -2 <= data["quality"] <= 2:
                quality = data["quality"]
            else:
                warnings.append(f"{path}: quality must be a whole number from -2 to 2")
        if isinstance(data.get("topics"), dict):
            raw_topics.update(data["topics"])
        elif "topics" in data:
            warnings.append(f"{path}: topics must be an object")
        if isinstance(data.get("agents"), dict):
            if path != paths[0] and "custom" in data["agents"]:
                # A checkout can select user-configured agents, but cannot provide shell commands.
                warnings.append(f"{path}: agents.custom must be defined in user settings")
                data["agents"].pop("custom")
            merge_agents(raw_agents, data["agents"])
        elif "agents" in data:
            warnings.append(f"{path}: agents must be an object")
    topics: dict[str, tuple[int, str]] = {}
    for name, value in raw_topics.items():
        weight, description = (value.get("weight"), value.get("description")) if isinstance(value, dict) else (value, None)
        description = description or CONFIG["topics"].get(name)
        if not isinstance(weight, int) or isinstance(weight, bool) or not 0 <= weight <= 4:
            warnings.append(f"topic {name}: weight must be a whole number from 0 to 4")
        elif not description:
            warnings.append(f"topic {name}: unknown topic needs a description")
        elif weight:
            topics[name] = (weight, description)
    return quality, topics, parse_agents(raw_agents, topics, warnings), warnings


def load_user_settings() -> tuple[int, dict[str, tuple[int, str]], list[str]]:
    """Quality, topics and warnings only (the shape before agent routing existed)."""
    quality, topics, _, warnings = load_all_settings()
    return quality, topics, warnings


QUALITY, TOPICS, AGENTS, SETTINGS_WARNINGS = load_all_settings()


def policy_for(provider: dict | None) -> dict:
    # A provider may override policy numbers, because thresholds calibrated on one model do not carry over to another.
    # The user's quality level goes on top: it trades cost for safety the same way on every provider.
    return {**CONFIG["policy"], **(provider or {}).get("policy", {}), **CONFIG["quality_levels"][str(QUALITY)]}


def use_provider(name: str) -> None:
    """Make `name` the active provider. main() calls it again when the wave moves to a fallback provider."""
    global PROVIDER_NAME, PROVIDER, POLICY
    PROVIDER_NAME = name
    PROVIDER = CONFIG["providers"].get(name)  # None for an unknown name; endpoint() reports it
    POLICY = policy_for(PROVIDER)


use_provider((load_setting("JEV_PROVIDER") or "typesafe").lower())
TIERS = CONFIG["tiers"]
MAX_TIER = len(TIERS) - 1
LOG = Path(os.environ.get("JEV_LOG", Path.home() / ".local/state/jev/decisions.jsonl"))

STATE = "An orchestrator is delegating a task to an AI coding sub-agent working in a software repository."

TIER_LEVELS = [
    "Mechanical: the steps are fully specified or obvious, with no design decisions. "
    "For example: search the code for something, rename or move things, run a given command and report the output, "
    "summarize or extract facts from named files, apply an exact edit.",
    "Standard: a clear goal and a well-specified change or investigation needing some judgment. "
    "For example: implement a small feature or fix in one to three files following existing patterns, "
    "write tests for specified behavior, trace how a known flow works.",
    "Hard: needs real reasoning across several parts of a codebase. "
    "For example: debug a failure whose cause is unknown, a multi-file refactor, design an API or data model change, "
    "review code carefully for correctness bugs.",
    "Frontier: open-ended, novel, or subtle work where mistakes are costly or hard to spot. "
    "For example: system architecture with trade-offs, a security audit, concurrency or data-integrity problems, "
    "a problem that earlier attempts failed to solve.",
]


def endpoint() -> tuple[str, dict, str]:
    """URL, headers and model of the chosen provider. Raises when the provider is unknown or not set up."""
    if PROVIDER is None:
        raise RuntimeError(f"unknown JEV_PROVIDER '{PROVIDER_NAME}' (known: {', '.join(CONFIG['providers'])})")
    headers = {"Content-Type": "application/json"}
    url = PROVIDER.get("url") or load_setting(PROVIDER["url_env"])
    if not url:
        raise RuntimeError(f"{PROVIDER['url_env']} not found in env or shell profile")
    if "key_env" in PROVIDER:
        key = load_key(PROVIDER["key_env"])
        if not key:
            raise RuntimeError(f"{PROVIDER['key_env']} not found in env or shell profile")
        headers["Authorization"] = f"Bearer {key}"
    elif "key_env_optional" in PROVIDER:
        opt_key = load_key(PROVIDER["key_env_optional"])
        if opt_key:
            headers["Authorization"] = f"Bearer {opt_key}"
    return url, headers, PROVIDER["model"]


def reachable(url: str, timeout: float) -> bool:
    """Quick TCP connect to the provider's host. A dead tunnel then costs ~1 s instead of a full request timeout."""
    parts = urllib.parse.urlsplit(url)
    try:
        with socket.create_connection((parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def provider_is_configured(provider: dict) -> bool:
    """Whether `provider` has a URL (or url_env set) and any required key_env set."""
    if not (provider.get("url") or (provider.get("url_env") and load_setting(provider["url_env"]))):
        return False
    if "key_env" in provider and not load_key(provider["key_env"]):
        return False
    return True


def fallback_name(seen: set[str] | None = None) -> str | None:
    """First configured provider along fallback_provider chain, preventing cycles."""
    visited = set(seen or ()) | {PROVIDER_NAME}
    cur = PROVIDER
    while cur:
        name = cur.get("fallback_provider")
        other = CONFIG["providers"].get(name or "")
        if other is None or name in visited:
            return None
        visited.add(name)
        if provider_is_configured(other):
            return name
        cur = other
    return None


def latest_codex_model(family: str) -> str:
    """Newest listed Codex model of a family (luna, sol, astra), read from the cache Codex refreshes itself."""
    pattern = re.compile(rf"^gpt-(\d+(?:\.\d+)*)-{re.escape(family)}$")
    try:
        cache = json.loads((Path.home() / ".codex/models_cache.json").read_text(encoding="utf-8"))
        versions = [
            (tuple(int(part) for part in match.group(1).split(".")), model["slug"])
            for model in cache["models"]
            if model.get("visibility") == "list" and (match := pattern.match(model.get("slug", "")))
        ]
    except (OSError, ValueError, KeyError, TypeError):
        versions = []
    if versions:
        return max(versions)[1]
    return f"gpt-{CONFIG['codex_fallback_generation']}-{family}"


def questions_for(task: dict) -> dict:
    tid, brief = task["id"], task["brief"]
    topics = {
        f"topic:{name}:{tid}": {
            "type": "noul",
            "instructions": {"task": brief, "question": f"Does `task` involve {description}?"},
        }
        for name, (_, description) in TOPICS.items()
    }
    return {
        f"tier:{tid}": {
            "type": "score",
            "instructions": {
                "task": brief,
                "question": "How capable must the AI coding agent be to complete `task` reliably on the first attempt?",
            },
            "criteria": TIER_LEVELS,
        },
        f"risky:{tid}": {
            "type": "noul",
            "instructions": {
                "task": brief,
                "question": "Could a mistake while doing `task` cause serious or hard-to-reverse harm, such as data loss, "
                "a security hole, broken production, destructive git operations, or wrong handling of money or permissions?",
            },
        },
        f"unclear:{tid}": {
            "type": "noul",
            "instructions": {
                "task": brief,
                "question": "Is `task` too vague for an agent to start work without asking questions, "
                "because the goal, the scope, or the done condition is missing?",
            },
        },
        **topics,
    }


def ask_jev(tasks: list[dict]) -> dict:
    target = endpoint()
    questions: dict = {}
    for task in tasks:
        questions.update(questions_for(task))
    joint_criteria = None
    if (PROVIDER or {}).get("joint_skill_hint") and not (PROVIDER or {}).get("one_question_per_request"):
        joint_criteria = skill_criteria_for_provider()
        if joint_criteria is not None:
            for task in tasks:
                questions[f"skill:{task['id']}"] = {
                    "type": "choice",
                    "instructions": {"task": task["brief"], "question": SKILL_QUESTION},
                    "criteria": joint_criteria,
                }
    if not PROVIDER.get("one_question_per_request"):
        response = post_questions(target, questions)
        if joint_criteria is not None:
            response["skill_criteria"] = joint_criteria
        return response
    # Some servers put all questions of a request into one prompt, so the answers sway each other and a big wave
    # overflows the context. One question per request keeps each rating independent of the rest of the wave.
    answers: dict = {}
    for name, question in questions.items():
        response = post_questions(target, {name: question})
        answers.update(response["answers"])
    return {"answers": answers, "model": response.get("model")}


def post_questions(target: tuple[str, dict, str], questions: dict) -> dict:
    url, headers, model = target
    body = json.dumps({"state": STATE, "model": model, "questions": questions}).encode()
    request = urllib.request.Request(url, data=body, headers=headers)
    last_error: Exception | None = None
    attempts = POLICY.get("request_attempts", 3)
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=POLICY["timeout_seconds"]) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            last_error = error
            if error.code not in (429, 529, 500, 502, 503):
                break
        except (urllib.error.URLError, TimeoutError) as error:
            last_error = error
        if attempt + 1 < attempts:
            time.sleep(0.5 * 2**attempt)
    raise RuntimeError(f"Jev request failed: {last_error}")


SKILL_STATE_INTRO = "An orchestrator is delegating a task to an AI coding sub-agent. Task brief:\n\n"
SKILL_NONE = "none"
SKILL_HINT_GRACE_SECONDS = 0.5
SKILL_NONE_DESC = "No special skill. Ordinary implementation, edits, fixes, searches and reading named files."
SKILL_QUESTION = (
    "A sub-agent will do the task in `state`. Pick a skill only if its instructions are written specifically for this kind of work "
    "and would change how the agent does it. If the task is an ordinary code change, search or fix that a capable coding agent does "
    "without special instructions, pick none."
)


def skill_frontmatter(path: Path) -> dict | None:
    """name, description and disable-model-invocation from a SKILL.md header (simple YAML subset)."""
    match = re.match(r"^---\s*\n(.*?)\n---", path.read_text(encoding="utf-8", errors="ignore"), re.S)
    if not match:
        return None
    lines, out, i = match.group(1).split("\n"), {}, 0
    while i < len(lines):
        key_match = re.match(r"^(name|description|disable-model-invocation):\s*(.*)$", lines[i])
        i += 1
        if not key_match:
            continue
        key, value = key_match.group(1), key_match.group(2).strip()
        if value in (">", "|", ">-", "|-", ">+", "|+"):
            parts = []
            while i < len(lines) and (lines[i].startswith(" ") or not lines[i].strip()):
                parts.append(lines[i].strip())
                i += 1
            value = " ".join(part for part in parts if part)
        elif value[:1] in "\"'" and len(value) > 1:
            quote = value[0]
            while not (len(value) > 1 and value.endswith(quote)) and i < len(lines):
                value += " " + lines[i].strip()
                i += 1
            value = value[1:-1] if value.endswith(quote) else value[1:]
            if quote == '"':
                value = value.replace('\\"', '"')
        if key == "disable-model-invocation":
            out[key] = value.strip("\"'").lower() == "true"
            continue
        out[key] = re.sub(r"\s+", " ", value).strip()
    return out


def installed_skills() -> dict[str, str]:
    """Skills a sub-agent could load, name -> description. Skips jev and skills the model may not invoke itself."""
    roots = [Path.home() / ".claude/skills", Path.home() / ".agents/skills", Path.cwd() / ".claude/skills", Path.cwd() / ".agents/skills"]
    skills: dict[str, str] = {}
    excluded: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.glob("*/SKILL.md")):
            try:
                meta = skill_frontmatter(path)
            except OSError:
                continue
            name = (meta or {}).get("name")
            if not name or name == "jev":
                continue
            if meta.get("disable-model-invocation"):
                excluded.add(name)
                continue
            description = meta.get("description", "")
            if name not in skills or len(description) > len(skills[name]):
                skills[name] = description
    for name in excluded:
        skills.pop(name, None)
    return skills


def short_description(text: str, limit: int = 600) -> str:
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "..."


def skill_criteria_for_provider() -> dict[str, str] | None:
    skills = installed_skills()
    # Some providers cap the number of choices; the hint is optional, so it is skipped rather than cut down.
    if not skills or len(skills) >= PROVIDER.get("max_choices", 255):
        return None
    criteria = {name: short_description(text) or "(no description)" for name, text in sorted(skills.items())}
    criteria[SKILL_NONE] = SKILL_NONE_DESC
    return criteria


def parse_skill_answer(answer: dict | None, criteria: dict[str, str]) -> dict | None:
    if not isinstance(answer, dict):
        return None
    name = answer.get("choice")
    try:
        confidence = round(float(answer["confidence"]), 2)
    except (KeyError, TypeError, ValueError):
        return None
    if name == SKILL_NONE or name not in criteria or confidence < POLICY["skill_hint_confidence"]:
        return None
    return {"name": name, "confidence": confidence}


def ask_skill_hint(target: tuple[str, dict, str], brief: str, criteria: dict[str, str], deadline: float) -> dict | None:
    """One Choice question per task. Best effort: one retry at most, never past the deadline, any error gives None."""
    try:
        url, headers, model = target
        body = json.dumps({
            "state": SKILL_STATE_INTRO + brief,
            "model": model,
            "questions": {"skill": {"type": "choice", "instructions": SKILL_QUESTION, "criteria": criteria}},
        }).encode()
        for _ in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0.2:
                return None
            request = urllib.request.Request(url, data=body, headers=headers)
            try:
                with urllib.request.urlopen(request, timeout=remaining) as response:
                    answer = json.loads(response.read())["answers"]["skill"]
                break
            except urllib.error.HTTPError as error:
                if error.code not in (429, 529, 500, 502, 503):
                    return None
            except (urllib.error.URLError, TimeoutError, OSError):
                pass
        else:
            return None
        return parse_skill_answer(answer, criteria)
    except Exception:
        return None


def smallest_covering_tier(probabilities: dict[str, float]) -> int:
    """Cheapest tier k where P(needed tier <= k) reaches the coverage threshold."""
    cumulative = 0.0
    for tier in range(MAX_TIER + 1):
        cumulative += probabilities.get(str(tier), 0.0)
        if cumulative >= POLICY["coverage"]:
            return tier
    return MAX_TIER


def tier_input(task: dict, name: str) -> int | None:
    """A tier number 0..MAX_TIER from the task, or None when missing or not valid."""
    value = task.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_TIER else None


@lru_cache(maxsize=None)
def backend_is_up(health_url: str) -> bool:
    """Check for any HTTP response, once per URL in this process."""
    url = urllib.parse.urlsplit(health_url)
    connection_type = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    port = url.port or connection_type.default_port
    connection = connection_type(url.hostname, port, timeout=1.5)
    try:
        target = url.path or "/"
        if url.query:
            target += "?" + url.query
        connection.request("GET", target)
        response = connection.getresponse()
        with response:
            # A 4xx such as 401 still proves the backend is listening; a 5xx means a proxy
            # answered for a dead backend (502/503/504), so the backend is not usable.
            return response.status < 500
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def quota_state_path() -> Path:
    override = os.environ.get("JEV_QUOTA_STATE")
    if override:
        return Path(override)
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "jev/quota.json"


def quota_key(agent: str, model: str | None) -> str:
    return f"{agent}:{model}" if model else agent


def format_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
           "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}


def _parse_clock(text: str) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2})(?::(\d{2}))?)?\s*([ap]m)?", text.strip(), re.I)
    if not match:
        return None
    hour, minute, second, ampm = int(match.group(1)), int(match.group(2) or 0), int(match.group(3) or 0), match.group(4)
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = (hour % 12) + (12 if ampm.lower() == "pm" else 0)
    else:
        if match.group(2) is None or not 0 <= hour <= 23:
            return None
    if not (0 <= minute <= 59 and 0 <= second <= 59):
        return None
    return hour, minute, second


def parse_until(raw: str | None, now: float | None = None) -> float:
    """Parse a quota reset time (ISO-8601, relative like '5h'/'2h30m', or clock like '3pm'/'15:30') into Unix epoch seconds."""
    now_ts = time.time() if now is None else now
    if raw is None or not raw.strip():
        return now_ts + DEFAULT_QUOTA_TTL_SECONDS
    text = raw.strip()
    local_tz = datetime.fromtimestamp(now_ts).astimezone().tzinfo
    tz = local_tz
    tz_match = re.search(r"\(([^()]+)\)\s*$", text)
    if tz_match:
        tz_name = tz_match.group(1).strip()
        try:
            tz = timezone.utc if tz_name.upper() == "UTC" else ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            tz = local_tz
        text = text[:tz_match.start()].strip()
    phrase = re.search(r"(?:try\s+again\s+at|resets\s+at|resets)\s+(.+)$", text, flags=re.I)
    if phrase:
        text = phrase.group(1).strip(" .·-")
    else:
        text = re.sub(r"^(?:until|in)\s+", "", text, flags=re.I).strip(" .·-")

    if re.fullmatch(r"(?:\d+\s*[dhms]\s*)+", text, re.I):
        units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
        seconds = sum(int(amount) * units[unit.lower()] for amount, unit in re.findall(r"(\d+)\s*([dhms])", text, re.I))
        if seconds > 0:
            return now_ts + seconds

    iso_candidate = re.sub(r"[Zz]$", "+00:00", text)
    if re.match(r"^\d{4}-\d{2}-\d{2}", iso_candidate):
        try:
            dt = datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            return dt.timestamp()
        except ValueError:
            pass

    now_dt = datetime.fromtimestamp(now_ts, tz=tz)
    clock = _parse_clock(text)
    if clock is not None:
        hour, minute, second = clock
        target = now_dt.replace(hour=hour, minute=minute, second=second, microsecond=0)
        if target.timestamp() <= now_ts:
            target += timedelta(days=1)
        return target.timestamp()

    date_match = re.fullmatch(r"([a-z]{3,9})\s+(\d{1,2})(?:[,\s]+(?:at\s+)?(.+))?", text, re.I)
    if date_match and date_match.group(1)[:3].lower() in _MONTHS:
        month, day = _MONTHS[date_match.group(1)[:3].lower()], int(date_match.group(2))
        rest = date_match.group(3)
        clock = _parse_clock(rest) if rest else (0, 0, 0)
        if clock is not None:
            hour, minute, second = clock
            try:
                target = now_dt.replace(month=month, day=day, hour=hour, minute=minute, second=second, microsecond=0)
            except ValueError:
                target = None
            if target is not None:
                if target.timestamp() < now_ts - 180 * 86400:
                    target = target.replace(year=target.year + 1)
                return target.timestamp()

    raise ValueError(f"cannot parse --until value {raw!r}; use e.g. '5h', '15:30', '3pm', or ISO-8601")


def load_quota_state(now: float | None = None) -> dict[str, dict]:
    """Return active (unexpired) exhausted entries from quota.json. Never raises."""
    path = quota_state_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = data.get("exhausted", {}) if isinstance(data, dict) else {}
        if not isinstance(raw, dict):
            return {}
    except (OSError, ValueError):
        return {}
    now_ts = time.time() if now is None else now
    active: dict[str, dict] = {}
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        until_ts = entry.get("until_ts")
        if not isinstance(until_ts, (int, float)) or isinstance(until_ts, bool):
            until_str = entry.get("until")
            try:
                until_ts = parse_until(until_str, now=now_ts) if isinstance(until_str, str) else None
            except ValueError:
                until_ts = None
        if until_ts is not None and float(until_ts) > now_ts:
            active[key] = {**entry, "until_ts": float(until_ts), "until": entry.get("until") or format_iso(float(until_ts))}
    return active


def save_quota_state(exhausted: dict[str, dict]) -> Path:
    path = quota_state_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"exhausted": exhausted}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


@contextmanager
def quota_lock():
    # Lock a stable sibling. Atomic replacement changes the inode of quota.json.
    path = quota_state_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def mark_exhausted(agent: str, model: str | None = None, until: str | None = None, now: float | None = None) -> dict:
    now_ts = time.time() if now is None else now
    until_ts = parse_until(until, now=now_ts)
    key = quota_key(agent, model)
    entry = {
        "agent": agent,
        "model": model,
        "marked_at": format_iso(now_ts),
        "until": format_iso(until_ts),
        "until_ts": round(until_ts, 3),
    }
    with quota_lock():
        state = load_quota_state(now=now_ts)
        state[key] = entry
        path = save_quota_state(state)
    return {"key": key, **entry, "state_file": str(path)}


def clear_exhausted(agent: str, model: str | None = None, now: float | None = None) -> dict:
    now_ts = time.time() if now is None else now
    with quota_lock():
        state = load_quota_state(now=now_ts)
        if agent == "all" and model is None:
            removed = sorted(state.keys())
            state = {}
        else:
            key = quota_key(agent, model)
            removed = [key] if state.pop(key, None) is not None else []
        path = save_quota_state(state)
    return {"removed": removed, "remaining": sorted(state.keys()), "state_file": str(path)}


def claude_only_kind(task: dict) -> str | None:
    """The claude_only kind the task is, or None. A kind matches when any word of it is a listed kind:
    "Review ", "code-review" and "review" all count."""
    words = set(re.findall(r"[a-z0-9]+", str(task.get("kind") or "").lower()))
    return next((name for name in AGENTS["claude_only_kinds"] if name in words), None)


def logged_spawns(dispatch_id: str | None = None):
    """Skip dry runs and damaged or incomplete lines, including a concurrent append."""
    needle = dispatch_id.encode() if dispatch_id else b'"spawn"'
    try:
        with LOG.open("rb") as log:
            for line in log:
                if needle not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if (not isinstance(entry, dict) or entry.get("source") != "spawn" or entry.get("dry_run")
                        or not entry.get("dispatchId") or dispatch_id and entry["dispatchId"] != dispatch_id):
                    continue
                actual = entry.get("actual")
                if isinstance(actual, dict) and isinstance(actual.get("agent"), str) and actual["agent"]:
                    yield entry
    except OSError:
        return


def find_author(dispatch_id: str) -> dict | None:
    """Agent and model that really ran `dispatch_id`, from the entries spawn.py logs."""
    author = None
    for entry in logged_spawns(dispatch_id):
        actual = entry["actual"]
        model = actual.get("model")
        author = {"agent": actual["agent"], "model": model if isinstance(model, str) else None}
        if isinstance(entry.get("topics"), list):
            author["topics"] = [name for name in entry["topics"] if isinstance(name, str)]
    return author


def resolve_review_author(dispatch_id: str) -> tuple[str, dict] | None:
    """Find a logged author, following Orca's dispatch ancestry only on a log miss."""
    if (author := find_author(dispatch_id)) is not None:
        return dispatch_id, author

    seen = {dispatch_id}
    try:
        db_path = Path(os.environ.get("JEV_ORCA_DB") or Path.home() / "Library/Application Support/orca/orchestration.db")
        db_uri = db_path.expanduser().absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(db_uri, uri=True, timeout=0.1)) as db:
            for _ in range(20):
                row = db.execute(
                    "SELECT retry_of_dispatch_id, follow_up_of_dispatch_id FROM dispatch_contexts WHERE id = ?",
                    (dispatch_id,),
                ).fetchone()
                if row is None:
                    break
                retry_of, follow_up_of = row
                parent = retry_of or follow_up_of
                if not isinstance(parent, str) or not parent or parent in seen:
                    break
                if (author := find_author(parent)) is not None:
                    return parent, author
                seen.add(parent)
                dispatch_id = parent
    except (OSError, RuntimeError, sqlite3.Error):
        return None
    return None


def balance_path() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "jev/balance.sqlite3"


def balance_snapshot() -> dict:
    path = balance_path()
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                return {(tier, signature): json.loads(scores)
                        for tier, signature, scores in db.execute("SELECT tier, signature, scores FROM balance")}
        except (sqlite3.Error, ValueError, OSError):
            pass  # A missing or unreadable snapshot must never block planning.
    return {}


def pool_key(tier: int, pool: list[dict]) -> tuple[str, str]:
    # Separate eligible sets so a temporarily unavailable member earns no catch-up credit.
    signature = [(p["agent"], p.get("model"), p.get("effort"), p["weight"]) for p in pool]
    return str(tier), json.dumps(signature, separators=(",", ":"))


def pool_scores(scores, size: int) -> list[int]:
    if isinstance(scores, list) and len(scores) == size and all(type(s) is int for s in scores):
        return scores
    return [0] * size


def advance_pool(tier: int, pool: list[dict], balance: dict) -> tuple[dict, dict | None]:
    """One smooth weighted round-robin step. Only the supplied snapshot changes."""
    key = pool_key(tier, pool)
    scores = pool_scores(balance.get(key), len(pool))
    weights = [p["weight"] for p in pool]
    scores = [s + w for s, w in zip(scores, weights)]
    winner = max(range(len(pool)), key=scores.__getitem__)
    scores[winner] -= sum(weights)
    balance[key] = scores

    def candidate(i):
        return {k: v for k, v in pool[i].items() if k != "weight"}

    chosen = candidate(winner)
    others = [i for i, p in enumerate(pool) if (p["agent"], p["model"]) != (chosen["agent"], chosen["model"])]
    alternate = candidate(max(others, key=lambda i: scores[i] + weights[i])) if others else None
    return chosen, alternate


def resolve_spec(spec: dict, tier: int, custom: dict) -> dict:
    name, model, effort = spec["agent"], spec.get("model"), spec.get("effort")
    if name in custom:
        backend = custom[name]
        return {"agent": name, "model": model or backend.get("model"), "effort": None, "launch": backend["launch"]}
    row = TIERS[tier][name]
    if name == "codex":
        model = model or row["family"]
        model = model if model.startswith("gpt-") else latest_codex_model(model)
        effort = effort or row["reasoning_effort"]
    else:
        model = model or row["model"]
    return {"agent": name, "model": model, "effort": effort}


def eligible_pool(pool: list[dict], tier: int, excluded: set[str], browser: bool,
                  failed: dict | None = None) -> list[dict]:
    custom = AGENTS["custom"]
    blocked = set(load_quota_state())
    if failed:
        blocked.add(quota_key(failed["agent"], failed.get("model")))
    eligible = []
    for spec in pool:
        cand = resolve_spec(spec, tier, custom)
        name, model = cand["agent"], cand["model"]
        backend = custom.get(name, {})
        if (name in blocked or quota_key(name, model) in blocked or quota_key(name, spec.get("model")) in blocked
                or is_excluded(name, model, excluded) or (browser and backend.get("browser") is False)):
            continue
        if backend.get("health_url") and os.environ.get("JEV_SKIP_AGENT_HEALTH") != "1" and not backend_is_up(backend["health_url"]):
            continue
        eligible.append({**cand, "weight": spec["weight"]})
    return eligible


def choose_agent(task: dict, tier: int, topic_scores: dict[str, float] | None, resolved: tuple[str, dict] | None,
                 matched_topics: set[str], excluded_vendors: set[str], balance: dict | None = None) -> dict:
    """Which agent runs a task of this tier, with model and effort, and the other agent to use if its quota runs out.

    The tier is already final. An explicit agent, kind or topic can override the tier setting.
    Without agent settings or an explicit request, use the tier's Claude model with no alternate.
    """
    row = TIERS[tier]
    defaults = {
        "claude": {"agent": "claude", "model": row["claude"]["model"], "effort": None},
        "codex": {"agent": "codex", "model": latest_codex_model(row["codex"]["family"]), "effort": row["codex"]["reasoning_effort"]},
        "antigravity": {"agent": "antigravity", "model": row["antigravity"]["model"], "effort": None},
    }
    custom = AGENTS["custom"]
    agent_names = (*BUILTIN_AGENTS, *custom)
    forced = task.get("agent")
    if not AGENTS["configured"] and forced not in agent_names:
        return {**defaults["claude"], "alternate": None, "why": None, "warning": None, "notes": []}

    health_notes: list[str] = []
    needs_browser = task.get("browser") is True
    pool_exclusions = excluded_vendors
    if resolved and AGENTS["cross_vendor_review"] and forced not in agent_names and not (needs_browser and AGENTS["claude_only_browser"]):
        author = resolved[1]
        pool_exclusions = excluded_vendors | {vendor_of(author["agent"], author["model"])}

    def weighted_choice(spec: dict, preview: bool = False) -> dict:
        nonlocal balance
        if balance is None:
            balance = balance_snapshot()
        pool = eligible_pool(spec["pool"], tier, pool_exclusions, needs_browser)
        if not pool:
            return {"agent": None, "model": None, "effort": None, "alternate": None, "why": None,
                    "notes": [*health_notes, f"tier {tier} weighted pool has no eligible candidate"],
                    "warning": warn or None, "escalate_to_user": True}
        chosen, alternate = advance_pool(tier, pool, balance.copy() if preview else balance)
        if preview:
            return chosen
        return {**chosen, "alternate": alternate, "weighted_pool": pool,
                "why": f"tier {tier} weighted pool", "warning": warn or None, "notes": health_notes}

    def first_up(name: str | dict, label: str = "agent") -> str | dict:
        """Follow when_down from `name` while it cannot handle browser tasks or its health check fails; built-in agents count as up."""
        while isinstance(name, str) and name in custom:
            backend = custom[name]
            next_name = backend.get("when_down", "claude")
            target = "weighted pool" if is_pool(next_name) else next_name
            if is_pool(next_name) and excluded({"agent": name}):
                health_notes.append(f"{name}: excluded vendor, using {target}")
                name = next_name
            elif needs_browser and backend.get("browser") is False:
                prefix = f"{label} {name}" if label != "agent" else name
                health_notes.append(f"{prefix}: no browser, using {target}")
                name = next_name
            elif os.environ.get("JEV_SKIP_AGENT_HEALTH") != "1" and (health_url := backend.get("health_url")) and not backend_is_up(health_url):
                health_notes.append(f"{label} {name} down: trying {target}")
                name = next_name
            else:
                break
        return name

    def launch(spec: dict) -> dict:
        name = spec["agent"]
        model = spec.get("model")
        if name in custom:
            capped = []
            while name in custom:
                backend = custom[name]
                out = {"agent": name, "model": model or backend.get("model"), "launch": backend["launch"]}
                if "max_concurrent" not in backend:
                    break
                capped.append({**out, "max_concurrent": backend["max_concurrent"]})
                name, model = first_up(backend.get("overflow", "claude"), "overflow agent"), None
                if is_pool(name):
                    out = weighted_choice(name, preview=True)
                    if not out["agent"]:
                        out = None
                    break
            else:
                out = defaults[name]
            for entry in reversed(capped):
                out = {**entry, "overflow": out}
            return out
        return resolve_spec(spec, tier, custom)

    def excluded(candidate: dict) -> bool:
        return not candidate["agent"] or is_excluded(candidate["agent"], candidate.get("model"), excluded_vendors)

    def resolve_candidate(cand_spec: dict, label: str = "quota_chain agent") -> dict:
        cand_name = first_up(cand_spec["agent"], label)
        if is_pool(cand_name):
            return weighted_choice(cand_name, preview=True)
        if cand_name != cand_spec["agent"]:
            cand_spec = {"agent": cand_name}
        return launch(cand_spec)

    tiers = {**AGENTS["tiers"], **(AGENTS["read_only_tiers"] if task.get("read_only") is True else {})}
    default = AGENTS["default"]
    spec = tiers.get(tier, {"agent": default} if isinstance(default, str) else default)
    why = f"tier {tier} setting"
    warn = ""
    if forced is not None and forced not in agent_names:
        warn = f"warning: task agent {forced!r} ignored (use {', '.join(agent_names)})"
    kind = claude_only_kind(task)
    names = AGENTS["claude_only_topics"]
    # A topic whose score is missing (Jev down, or no answer for that question) is unknown, and unknown stays on Claude.
    unknown = [name for name in names if name not in (topic_scores or {})]
    matched = [name for name in names if (topic_scores or {}).get(name, 0) >= POLICY["topic_threshold"]]
    only_spec = AGENTS["claude_only_agent"]
    only_agent = only_spec["agent"] if only_spec else "claude"
    exception = None
    if AGENTS["claude_only_browser"] and task.get("browser") is True:
        # Browser work (Aside, real clicks, reading screenshots) needs Claude; local models get stuck on it.
        exception = f"browser verification stays on {only_agent}"
    elif kind:
        exception = f"kind {kind} stays on {only_agent}"
    elif matched:
        exception = f"topic {matched[0]} {topic_scores[matched[0]]} stays on {only_agent}"
    elif unknown:
        exception = f"topic {unknown[0]} unknown (no Jev answer): stays on {only_agent}"
    topic_routes = AGENTS["topics"]
    routed_topic = next((name for name, item in topic_routes.items()
                         if (topic_scores or {}).get(name, 0) >= POLICY["topic_threshold"]
                         and not (excluded_vendors and excluded(launch(item)))), None)
    topic_spec = topic_routes[routed_topic] if routed_topic else None
    pinned = False
    if forced in agent_names:
        spec = spec if spec.get("agent") == forced else {"agent": forced}
        why, pinned = f"asked for {forced}: {task.get('agent_reason') or 'no reason given'}", True
        if exception:
            if forced != only_agent:
                warn = f"warning: task asked for {forced}, overriding claude_only ({exception.replace(f' stays on {only_agent}', '')})"
        elif topic_spec and forced != topic_spec["agent"]:
            warn = f"warning: task asked for {forced}, overriding agents.topics (topic {routed_topic} {topic_scores[routed_topic]})"
    elif exception:
        spec = only_spec if only_spec else (spec if spec.get("agent") == "claude" else {"agent": "claude"})
        why, pinned = exception, True
    elif topic_spec:
        spec = topic_spec
        why, pinned = f"topic {routed_topic} {topic_scores[routed_topic]} routed to {topic_spec['agent']}", True

    def quota_chain_for(agent_name: str, model_name: str | None) -> list[dict]:
        chains = AGENTS["quota_chain"]
        if not chains:
            return []
        if model_name:
            if (direct := chains.get(f"{agent_name}:{model_name}")):
                return direct
            if agent_name == "codex":
                for key, value in chains.items():
                    if key.startswith("codex:") and latest_codex_model(key.split(":", 1)[1]) == model_name:
                        return value
        return chains.get(agent_name, [])

    def exhausted_hit(agent_name: str, model_name: str | None, exhausted: dict[str, dict]) -> dict | None:
        if model_name and (entry := exhausted.get(f"{agent_name}:{model_name}")):
            return entry
        return exhausted.get(agent_name)

    def cross_vendor_reviewers(dispatch_id: str) -> tuple[list[dict], str]:
        """Up to two usable reviewers (the pick and its alternate) from another vendor than the author, and the reason."""
        if resolved is None:
            return [], f"cross-vendor review: author of {dispatch_id} not found in {LOG}, normal routing"
        author_id, author = resolved
        vendor = vendor_of(author["agent"], author["model"])
        reviewed = dispatch_id if author_id == dispatch_id else f"{dispatch_id} (via {author_id})"
        written_by = f"{reviewed} was written by {author['agent']} ({author['model']}, {vendor})"
        setting = AGENTS["cross_vendor_review"]
        listed = setting["by_author"].get(vendor, setting["order"])
        if not listed:
            return [], f"cross-vendor review: {written_by}, no reviewers set for {vendor}, normal routing"
        exhausted = load_quota_state()
        # The quota_chain of a listed reviewer is only a last resort, after the whole list.
        replacements = [cand for item in listed for cand in quota_chain_for(item["agent"], launch(item).get("model"))]
        found: list[dict] = []
        for item in [*listed, *replacements]:
            cand = launch(item)
            cand_name, cand_model = cand["agent"], cand.get("model")
            if excluded(cand) or vendor_of(cand_name, cand_model) == vendor or any((cand_name, cand_model) == (f["agent"], f.get("model")) for f in found):
                continue
            backend = custom.get(cand_name, {})
            health_url = backend.get("health_url")
            if (hit := exhausted_hit(cand_name, cand_model, exhausted)):
                skipped = f"quota exhausted until {hit['until']}"
            elif needs_browser and backend.get("browser") is False:
                skipped = "no browser"
            elif health_url and os.environ.get("JEV_SKIP_AGENT_HEALTH") != "1" and not backend_is_up(health_url):
                skipped = "down"
            else:
                found.append(cand)
                if len(found) == 2:
                    break
                continue
            if not found:
                health_notes.append(f"cross-vendor review: {cand_name} ({cand_model}) skipped, {skipped}")
        if not found:
            return [], f"warning: cross-vendor review: {written_by}, no reviewer from another vendor is available, normal routing"
        return found, f"cross-vendor review: {written_by}, reviewer is from {vendor_of(found[0]['agent'], found[0].get('model'))}"

    reviews = task.get("reviews")
    if AGENTS["cross_vendor_review"] and isinstance(reviews, str) and reviews.strip() and forced not in agent_names:
        if needs_browser and AGENTS["claude_only_browser"]:
            health_notes.append(f"cross-vendor review skipped: {exception}")
        else:
            found, reason = cross_vendor_reviewers(reviews.strip())
            if found:
                # Not the usual quota_chain or fallback: those could lead back to the author's vendor.
                return {"effort": None, **found[0], "alternate": found[1] if len(found) > 1 else None,
                        "why": reason, "warning": warn or None, "notes": health_notes}
            health_notes.append(reason)

    if is_pool(spec):
        return weighted_choice(spec)
    name = first_up(spec["agent"])
    if is_pool(name):
        return weighted_choice(name)
    if name != spec["agent"]:
        spec = {"agent": name}
    had_health_fallback = bool(health_notes)
    chosen = launch(spec)
    if excluded(chosen):
        if forced in agent_names:
            health_notes.append(f"warning: explicitly requested {forced} can use an excluded vendor")
        else:
            replacement = None
            for topic, item in topic_routes.items():
                if topic in matched_topics:
                    candidate = resolve_candidate(item, "topic agent")
                    if not excluded(candidate):
                        replacement = candidate
                        break
            if replacement is None:
                replacement = next((item for item in defaults.values() if not excluded(item)), None)
            if replacement is None:
                health_notes.append(f"warning: no allowed vendor available, keeping {name}")
            else:
                why = f"agents.exclude_vendors redirected {name} to {replacement['agent']}"
                chosen, name, pinned = replacement, replacement["agent"], True

    chain_alternate = None
    chain = quota_chain_for(chosen["agent"], chosen.get("model"))
    if chain:
        exhausted = load_quota_state()
        orig_agent, orig_model = chosen["agent"], chosen.get("model")
        remaining = chain
        if (hit := exhausted_hit(orig_agent, orig_model, exhausted)):
            health_notes.append(f"quota exhausted: {orig_agent} ({orig_model}) until {hit['until']}")
            switched = False
            for idx, cand_spec in enumerate(chain):
                cand = resolve_candidate(cand_spec)
                if excluded(cand):
                    continue
                if (cand_hit := exhausted_hit(cand["agent"], cand.get("model"), exhausted)):
                    health_notes.append(f"quota exhausted: {cand['agent']} ({cand.get('model')}) until {cand_hit['until']}")
                    continue
                chosen = cand
                name = cand["agent"]
                why = f"quota fallback from {orig_agent} ({orig_model}); {why}"
                remaining = chain[idx + 1:]
                switched = True
                break
            if not switched:
                remaining = []
                status = "exhausted or excluded" if excluded_vendors else "exhausted"
                msg = f"warning: all quota_chain candidates {status} for {orig_agent} ({orig_model})"
                warn = f"{warn}; {msg}" if warn else msg
        if forced not in agent_names:
            for cand_spec in remaining:
                cand = resolve_candidate(cand_spec) if excluded_vendors else launch(cand_spec)
                if not excluded(cand) and not exhausted_hit(cand["agent"], cand.get("model"), exhausted):
                    chain_alternate = cand
                    break

    alternate = chain_alternate
    fallback = AGENTS["fallback"]
    if alternate is None and not pinned and fallback:
        alternate = defaults["codex" if name == "claude" else "claude"]
        # A built-in fallback applies to every agent. A custom one only to built-in agents with no health fallback,
        # because the custom fallback agent may be the one that is down.
        if isinstance(fallback, dict) and (fallback["agent"] in BUILTIN_AGENTS or (name not in custom and not had_health_fallback)):
            target = fallback["agent"]
            if target != name and not (name == "claude" and "max_concurrent" in custom.get(target, {})):
                alternate = launch(fallback)
    if alternate and excluded(alternate):
        alternate = None
    return {"effort": None, **chosen, "alternate": alternate, "why": why, "warning": warn or None, "notes": health_notes}


def choose_second_opinion(task: dict, tier: int, risky: float | None, excluded_vendors: set[str], reasons: list[str]) -> dict | None:
    """Read-only second opinion due after the work is done, or None when off or not triggered."""
    so = AGENTS["second_opinion"]
    if not so or claude_only_kind(task):
        return None
    when = so["when"]
    triggers = []
    if "min_tier" in when and tier >= when["min_tier"]:
        triggers.append(f"tier {tier}")
    if "min_risky" in when and risky is not None and risky >= when["min_risky"]:
        triggers.append(f"risky {risky}")
    if not triggers:
        return None
    name, model, effort = so["agent"], so.get("model"), so.get("effort")
    if name in AGENTS["custom"]:
        backend = AGENTS["custom"][name]
        out = {"agent": name, "model": model or backend.get("model"), "effort": None, "launch": backend["launch"]}
    else:
        row = TIERS[tier]
        defaults = {
            "claude": {"agent": "claude", "model": row["claude"]["model"], "effort": None},
            "codex": {"agent": "codex", "model": latest_codex_model(row["codex"]["family"]), "effort": row["codex"]["reasoning_effort"]},
            "antigravity": {"agent": "antigravity", "model": row["antigravity"]["model"], "effort": None},
        }
        out = dict(defaults[name])
        if model:
            out["model"] = latest_codex_model(model) if name == "codex" and not model.startswith("gpt-") else model
        out["effort"] = effort or out["effort"]
    if is_excluded(name, out.get("model"), excluded_vendors):
        reasons.append(f"second_opinion {name} skipped: excluded vendor")
        return None
    return {**out, "read_only": True, "reason": ", ".join(triggers)}


def decide(task: dict, answers: dict | None, error: str | None, skill_hint: dict | None = None, notices: list[str] | None = None,
           balance: dict | None = None) -> dict:
    tid = task["id"]
    reasons: list[str] = list(notices or [])
    risky = unclear = None
    score = confidence = None
    topic_scores: dict[str, float] | None = None
    if answers is None:
        tier = POLICY["fallback_tier"]
        reasons.append(f"fallback: {error}")
    else:
        tier_answer = answers[f"tier:{tid}"]
        score = round(tier_answer["score"], 2)
        confidence = round(tier_answer["confidence"], 2)
        probabilities = tier_answer["probabilities"]
        tier = smallest_covering_tier(probabilities)
        reasons.append(f"jev tier {tier} (score {score}, confidence {confidence})")
        risky = round(answers[f"risky:{tid}"]["noul"], 2)
        unclear = round(answers[f"unclear:{tid}"]["noul"], 2)
        # Jev over-rates: most tasks land on tier 2 even when tier 1 is plausible. The standard model is close to the
        # hard one on most benchmarks, so a modest chance of tier 1 is enough, unless the task is risky.
        standard_share = round(probabilities.get("0", 0.0) + probabilities.get("1", 0.0), 2)
        hard_share = round(standard_share + probabilities.get("2", 0.0), 2)
        # The user's settings decide which tasks are too important for the cost-saving drops below.
        topic_scores = {name: round(answers[f"topic:{name}:{tid}"]["noul"], 2) for name in TOPICS if f"topic:{name}:{tid}" in answers}
        matched = [(TOPICS[name][0], name) for name, value in topic_scores.items() if value >= POLICY["topic_threshold"]]
        topic_weight, topic = max(matched, default=(0, None))
        if topic:
            drop_blocker = f"topic {topic}"
        elif not POLICY["allow_drops"]:
            drop_blocker = f"quality +{QUALITY}"
        else:
            drop_blocker = None
        drop = None
        if tier == 2 and standard_share >= POLICY["standard_coverage"] and risky < POLICY["standard_risky_guard"]:
            drop = (1, f"P(tier <= 1) {standard_share} reaches {POLICY['standard_coverage']}")
        # Same for tier 3: the frontier model costs 2.5x the hard one; keep it for risky tasks and clear frontier work.
        elif tier == 3 and hard_share >= POLICY["frontier_coverage"] and risky < POLICY["frontier_risky_guard"]:
            drop = (2, f"P(tier <= 2) {hard_share} reaches {POLICY['frontier_coverage']}")
        # Low confidence means Jev is guessing; a guess must not buy the pricier model.
        elif confidence < POLICY["low_confidence_threshold"] and tier > 0:
            drop = (tier - 1, f"confidence {confidence} below {POLICY['low_confidence_threshold']}")
        if drop and drop_blocker:
            reasons.append(f"{drop[1]}: kept tier {tier} ({drop_blocker})")
        elif drop:
            tier = drop[0]
            reasons.append(f"{drop[1]}: dropped to tier {tier}")
        if risky >= POLICY["risky_threshold"] and tier < POLICY["risky_floor_tier"]:
            tier = POLICY["risky_floor_tier"]
            reasons.append(f"risky {risky}: raised to tier {tier}")
        # Weight 1 only blocks the drops, 2 asks for the hard tier, 3 also takes frontier when Jev gives it
        # a real share, 4 always takes frontier.
        topic_floor = {1: 0, 2: 2, 3: 2, 4: MAX_TIER}.get(topic_weight, 0)
        if topic_weight == 3 and probabilities.get(str(MAX_TIER), 0.0) >= POLICY["topic_frontier_share"]:
            topic_floor = MAX_TIER
        if tier < topic_floor:
            tier = topic_floor
            reasons.append(f"topic {topic} {topic_scores[topic]} (weight {topic_weight}): raised to tier {tier}")

    kinds_floor = AGENTS["claude_only_min_tier"]
    if kinds_floor and tier < kinds_floor and (kind := claude_only_kind(task)):
        tier = kinds_floor
        reasons.append(f"kind {kind}: claude_only min_tier {kinds_floor}")

    min_tier = task.get("min_tier")
    if isinstance(min_tier, int) and min_tier > tier:
        tier = min_tier
        reasons.append(f"orchestrator floor tier {min_tier}: {task.get('min_tier_reason') or 'no reason given'}")

    attempt = int(task.get("attempt") or 0)
    prev_tier = tier_input(task, "prev_tier")
    escalate_to_user = False
    if attempt > 0 and prev_tier is not None:
        # The brief of a retry is longer, so Jev rates it higher than the first try. Step up from the tier that
        # failed instead, but never below what the rules above ask for.
        if prev_tier >= MAX_TIER:
            escalate_to_user = True
            reasons.append(f"retry {attempt}: tier {prev_tier} already failed, top tier: ask the user before retrying")
        elif tier <= prev_tier:
            tier = prev_tier + 1
            reasons.append(f"retry {attempt}: tier {prev_tier} failed, next tier {tier}")
        else:
            reasons.append(f"retry {attempt}: tier {prev_tier} failed, kept tier {tier} (already above it)")
    elif attempt > 0:
        tier += attempt
        reasons.append(f"retry {attempt}: +{attempt} tier")
        if tier > MAX_TIER:
            escalate_to_user = True
            reasons.append("already failed at the top tier: ask the user before retrying")
    tier = min(tier, MAX_TIER)

    # Last word: the user explicitly asked for a cheaper model, so it beats the floor and the retry step.
    max_tier = tier_input(task, "max_tier")
    if max_tier is not None:
        why = task.get("max_tier_reason") or "no reason given"
        if isinstance(min_tier, int) and min_tier > max_tier:
            reasons.append(f"max tier {max_tier} overrides orchestrator floor tier {min_tier}: user's explicit wish")
        if tier > max_tier:
            tier = max_tier
            reasons.append(f"user cap tier {max_tier}: {why}: lowered to tier {tier}")
        else:
            reasons.append(f"user cap tier {max_tier}: {why}: not needed")

    row = TIERS[tier]
    reviews = task.get("reviews")
    rules = AGENTS["exclude_vendors"]
    resolved = None
    if (rules or AGENTS["cross_vendor_review"]) and isinstance(reviews, str) and reviews.strip():
        resolved = resolve_review_author(reviews.strip())
    # Inheritance affects vendor restrictions only. Never invent Jev scores or raise the review tier.
    matched_topics = set(resolved[1].get("topics", [])) if resolved else set()
    matched_topics.update(name for name, value in (topic_scores or {}).items() if value >= POLICY["topic_threshold"])
    excluded_vendors = set()
    for topic, vendors in rules.items():
        if topic in matched_topics:
            excluded_vendors.update(vendors)
        elif topic not in (topic_scores or {}):
            reasons.append(f"warning: no Jev score for {topic}, skipping agents.exclude_vendors.{topic}")
    clarify_first = unclear is not None and unclear >= POLICY["unclear_threshold"]
    if balance is not None and (clarify_first or escalate_to_user):
        balance = balance.copy()
    agent = choose_agent(task, tier, topic_scores, resolved, matched_topics, excluded_vendors, balance)
    escalate_to_user = escalate_to_user or agent.get("escalate_to_user", False)
    reasons.extend(agent["notes"])
    if agent["why"]:
        reasons.append(f"agent {agent['agent']} ({agent['model']}): {agent['why']}")
    if agent["warning"]:
        reasons.append(agent["warning"])
    second_opinion = choose_second_opinion(task, tier, risky, excluded_vendors, reasons)
    if second_opinion:
        reasons.append(f"second_opinion {second_opinion['agent']} ({second_opinion['model']}): {second_opinion['reason']}")
    return {
        "id": tid,
        "tier": tier,
        "label": row["label"],
        "claude": row["claude"],
        "codex": {"model": latest_codex_model(row["codex"]["family"]), "reasoning_effort": row["codex"]["reasoning_effort"]},
        "agent": agent["agent"],
        "model": agent["model"],
        "effort": agent["effort"],
        "alternate": agent["alternate"],
        **{key: agent[key] for key in ("launch", "max_concurrent", "overflow", "weighted_pool") if key in agent},
        **({"second_opinion": second_opinion} if second_opinion else {}),
        "risky": risky,
        "unclear": unclear,
        "clarify_first": clarify_first,
        "escalate_to_user": escalate_to_user,
        "reasons": reasons,
        "probabilities": None if answers is None else {k: round(v, 2) for k, v in probabilities.items()},
        "topics": topic_scores or None,
        **({"matched_topics": sorted(matched_topics)} if matched_topics else {}),
        **({"excluded_vendors": sorted(excluded_vendors)} if excluded_vendors else {}),
        "skill_hint": None if answers is None else skill_hint,
    }


def agents_summary() -> dict | None:
    """The applied agent routing for the output (tier keys as strings), or None when the user set none."""
    if not AGENTS["configured"]:
        return None
    named = lambda tiers: {str(tier): spec for tier, spec in sorted(tiers.items())}
    return {
        "default": AGENTS["default"],
        **({"weights": AGENTS["weights"]} if AGENTS.get("weights") else {}),
        "tiers": named(AGENTS["tiers"]),
        "read_only_tiers": named(AGENTS["read_only_tiers"]),
        "claude_only": {"topics": AGENTS["claude_only_topics"], "kinds": AGENTS["claude_only_kinds"],
                        "browser": AGENTS["claude_only_browser"],
                        **({"min_tier": AGENTS["claude_only_min_tier"]} if AGENTS["claude_only_min_tier"] is not None else {}),
                        **({"agent": AGENTS["claude_only_agent"]} if AGENTS["claude_only_agent"] is not None else {})},
        **({"topics": AGENTS["topics"]} if AGENTS["topics"] else {}),
        **({"exclude_vendors": AGENTS["exclude_vendors"]} if AGENTS["exclude_vendors"] else {}),
        "fallback": AGENTS["fallback"],
        **({"quota_chain": AGENTS["quota_chain"]} if AGENTS["quota_chain"] else {}),
        **({"second_opinion": AGENTS["second_opinion"]} if AGENTS["second_opinion"] else {}),
        **({"cross_vendor_review": AGENTS["cross_vendor_review"]} if AGENTS["cross_vendor_review"] else {}),
    }


def log_entry(entry: dict) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as log:
            log.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _route_tasks(tasks: list[dict]) -> tuple[dict, bool]:
    started = time.monotonic()
    answers = error = model = response = None
    notices: list[str] = []
    # Skill hints run in parallel with the tier request unless bundled jointly with ask_jev. They are optional:
    # errors become null, and they get only their own short deadline, so they never noticeably delay tier output.
    pool = ThreadPoolExecutor(max_workers=len(tasks) + 1)
    hint_futures: dict = {}
    skill_deadline = started

    def start_hints() -> None:
        nonlocal hint_futures, skill_deadline
        hint_futures = {}
        if (PROVIDER or {}).get("joint_skill_hint") and not (PROVIDER or {}).get("one_question_per_request"):
            return
        skill_deadline = time.monotonic() + POLICY["skill_hint_timeout_seconds"]
        try:
            target = endpoint()
            criteria = skill_criteria_for_provider()
            if criteria:
                hint_futures = {task["id"]: pool.submit(ask_skill_hint, target, task["brief"], criteria, skill_deadline) for task in tasks}
        except Exception:
            hint_futures = {}

    def switch_to_fallback(name: str, why: str) -> None:
        nonlocal error
        notices.append(f"provider {PROVIDER_NAME} skipped ({why}): asked {name} instead")
        use_provider(name)
        error = None

    # A provider with a connect timeout (local/clef, often behind a VPN) is probed first, so a dead link costs about a second.
    tried_providers: set[str] = set()
    for _ in range(max(1, len(CONFIG["providers"]))):
        tried_providers.add(PROVIDER_NAME)
        fallback = fallback_name(tried_providers)
        connect_timeout = (PROVIDER or {}).get("connect_timeout_seconds")
        if connect_timeout:
            try:
                up, why = reachable(endpoint()[0], connect_timeout), f"no connection within {connect_timeout}s"
            except Exception as exc:
                up, why = False, str(exc)
            if not up and fallback:
                switch_to_fallback(fallback, why)
                continue
            if not up:
                error = f"{PROVIDER_NAME} unreachable ({why})"
                break
        start_hints()
        try:
            response = pool.submit(ask_jev, tasks).result()
            answers, model = response["answers"], response.get("model")
            break
        except Exception as exc:  # any failure falls back to the next provider or default tier, never blocks the orchestrator
            error = str(exc)
            if not fallback:
                break
            switch_to_fallback(fallback, error)
    if answers is not None and not hint_futures and (PROVIDER or {}).get("joint_skill_hint") and not (PROVIDER or {}).get("one_question_per_request"):
        joint_criteria = (response or {}).get("skill_criteria") or skill_criteria_for_provider() or {}
        skill_hints = {task["id"]: parse_skill_answer(answers.get(f"skill:{task['id']}"), joint_criteria) for task in tasks}
    else:
        if answers is not None:  # after the tier answer, wait at most a short grace (and never past the hint deadline)
            hint_wait_until = min(skill_deadline, time.monotonic() + SKILL_HINT_GRACE_SECONDS)
            wait(list(hint_futures.values()), timeout=max(0.0, hint_wait_until - time.monotonic()))
        skill_hints = {tid: future.result() if future.done() and not future.exception() else None for tid, future in hint_futures.items()}
    pending_hints = any(not future.done() for future in hint_futures.values())
    pool.shutdown(wait=False)
    has_pools = (any(is_pool(spec) for key in ("tiers", "read_only_tiers") for spec in AGENTS[key].values())
                 or any(is_pool(agent.get(link)) for agent in AGENTS["custom"].values() for link in ("when_down", "overflow")))
    balance = balance_snapshot() if has_pools else {}
    decisions = [decide(task, answers, error, skill_hints.get(task["id"]), notices, balance) for task in tasks]
    task_warnings = [f"task {d['id']}: {line[len('warning: '):]}" for d in decisions for line in d["reasons"] if line.startswith("warning: ")]
    elapsed_ms = int((time.monotonic() - started) * 1000)

    settings = {"quality": QUALITY, "topics": {name: weight for name, (weight, _) in TOPICS.items()}, "agents": agents_summary(), "warnings": SETTINGS_WARNINGS + task_warnings}
    output = {"source": "jev" if answers else "fallback", "provider": PROVIDER_NAME, "jev_model": model, "ms": elapsed_ms, "settings": settings, "decisions": decisions}
    log_entry({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "cwd": os.getcwd(), "tasks": tasks, **output})
    return output, pending_hints


def route_tasks(tasks: list[dict]) -> dict:
    """Route a wave of tasks through Jev and log the decisions."""
    output, _ = _route_tasks(tasks)
    return output


def _split_target_args(values: list[str], parser: argparse.ArgumentParser) -> tuple[str, str | None]:
    if len(values) == 1:
        item = values[0].strip()
        if ":" in item:
            agent, model = item.split(":", 1)
            if not agent.strip() or not model.strip():
                parser.error(f"invalid target {item!r}; use <agent> [model] or <agent>:<model>")
            return agent.strip(), model.strip()
        if not item:
            parser.error("agent name must not be empty")
        return item, None
    if len(values) == 2:
        agent, model = values[0].strip(), values[1].strip()
        if not agent or not model:
            parser.error("agent and model must not be empty")
        return agent, model
    parser.error("expected <agent> [model] (or <agent>:<model>)")


def _run_cli_action(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="route.py", description="Route tasks via Jev (stdin JSON) or manage quota exhaustion state.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--mark-exhausted", nargs="+", metavar="AGENT",
                       help="Record quota exhaustion for <agent> [model] (or <agent>:<model>)")
    group.add_argument("--clear-exhausted", nargs="+", metavar="AGENT",
                       help="Clear quota exhaustion for <agent> [model], <agent>:<model>, or 'all'")
    group.add_argument("--quota-status", action="store_true",
                       help="Print active (unexpired) quota exhaustion records as JSON")
    parser.add_argument("--until", help="Quota reset time (e.g. '5h', '15:30', '3pm', ISO-8601; default 5h)")
    args = parser.parse_args(argv)
    if args.until and not args.mark_exhausted:
        parser.error("--until requires --mark-exhausted")
    if args.mark_exhausted:
        agent, model = _split_target_args(args.mark_exhausted, parser)
        try:
            result = mark_exhausted(agent, model, until=args.until)
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.clear_exhausted:
        agent, model = _split_target_args(args.clear_exhausted, parser)
        result = clear_exhausted(agent, model)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.quota_status:
        print(json.dumps({"state_file": str(quota_state_path()), "exhausted": load_quota_state()}, ensure_ascii=False, indent=2))
        return 0
    parser.error("no action given; pipe JSON tasks on stdin or pass --mark-exhausted / --clear-exhausted / --quota-status")


def main(argv: list[str] | None = None) -> int:
    if argv:
        return _run_cli_action(argv)
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
        tasks = payload["tasks"]
        assert isinstance(tasks, list) and tasks, "tasks must be a non-empty list"
        for task in tasks:
            assert task.get("id") and task.get("brief"), "each task needs id and brief"
    except (ValueError, KeyError, AssertionError) as error:
        print(json.dumps({"error": f"bad input: {error}"}))
        return 2

    output, pending_hints = _route_tasks(tasks)
    print(json.dumps(output, ensure_ascii=False, indent=2))

    if pending_hints:
        # A late skill-hint request must not hold the process open (Python joins pool threads at exit).
        sys.stdout.flush()
        os._exit(0)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
