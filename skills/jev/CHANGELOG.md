# Changelog

All notable changes to the jev skill. Newest first.

## Unreleased

### 1.10.0

- Add Gemini 4 Hydrogen low, medium, high and xhigh as explicit Antigravity choices. Keep all Neon defaults.
- Support weighted lists of agent/model/effort specs in individual tiers and custom `when_down` and `overflow` targets. Set shared ratios with `agents.weights`. Decisions include the eligible `weighted_pool` and an in-pool alternate. Empty pools escalate.
- Plan smooth weighted round-robin per tier and eligible set in memory. Only real launches reserve a turn in `balance.sqlite3`. Failed launches refund it. Quota updates now use a file lock.
- Add `spawn.py --use-alternate --failed-dispatch <id>` to mark the actual worker that hit its quota. Automatic matching uses prior spawn logs, including the worktree and brief hash when available.

## 1.9.0

- Add optional `agents.exclude_vendors` per active topic across routing, reviews, quota alternatives, custom fallbacks and second opinions. Decisions expose `matched_topics` and `excluded_vendors` when nonempty. Spawn logs retain matched topics for linked reviews. Missing scores without an inherited match warn and leave that rule inactive.
- Resolve unknown `--reviews` dispatch IDs through follow-up and retry links in Orca's read-only database. The routing reason names the ancestor found in `decisions.jsonl`. If lookup fails, normal routing still applies. Set `JEV_ORCA_DB` to override the default Orca database path.
- `backend_is_up()` now treats HTTP 5xx responses (500/502/503/504) as a down backend, so a reverse proxy answering for a dead backend (e.g. Tailscale Serve 502) triggers the `when_down` fallback instead of spawning a worker that fails immediately. 4xx responses (401/403/404) still count as a live backend.
- Add optional `agents.topics` map (`{"<topic>": "<agent>" | {"agent", "model", "effort"}}`, default `{}`) to route individual active weighted topics to a specific agent/model/effort when their score reaches `topic_threshold`. Applied after explicit task `agent` and `claude_only` (`browser`, `kinds`, `topics`), pins the routed agent (`alternate: null` unless `quota_chain` applies), merges per topic key across `settings.json` and `.jev.json`, and emits warnings on non-object values, invalid specs, or inactive topics.
- Add optional `agents.cross_vendor_review` (`{"order": [spec, ...], "by_author": {"<vendor>": [spec, ...]}}`, off by default): a review with `--reviews <dispatchId>` (`spawn.py`) or `"reviews"` (`route.py` task field) goes to the first usable reviewer from another vendor than the author, who is looked up in `decisions.jsonl`. Unknown authors and no usable reviewer fall back to normal routing with a reason. Vendors are mapped in `agents.vendors` in `models.json`; custom agents count as `local` unless they set the new optional `agents.custom.<name>.vendor`. Without the setting nothing changes.
- Add optional `agents.custom.<name>.browser` (`true`/`false`, default `true`): when `false` and a task has `"browser": true`, `route.py` skips the custom agent and follows its `when_down` target (default `claude`), logging `<name>: no browser, using <target>` in `reasons`. Useful when `agents.claude_only.browser` is turned off so browser tasks route by tier without landing on local custom agents that get stuck in the browser.
- Remove retired Antigravity `gemini-4-argon-*` models (retired 2026-12-15) from `models.json` and `SKILL.md` in favour of `gemini-4-carbon-low`/`-medium`/`-high`. `route.py` maps any legacy `gemini-4-argon-*` model in user settings to `gemini-4-carbon-<level>` (or `gemini-4-carbon-high` when that level does not exist) and prints a warning line to stderr.
- Add optional `agents.quota_chain` (ordered per-agent/model fallback chains for quota exhaustion, off by default) and persistent cross-session quota exhaustion state in `~/.local/state/jev/quota.json` (`JEV_QUOTA_STATE` override, default 5 h TTL, or `--until` parsing ISO-8601, relative durations like `5h`/`2h30m`, and clock/reset messages like `"try again at 3pm (Europe/Prague)"`). While a model's limit is active, `route.py` picks the first non-exhausted entry in its `quota_chain` and exposes the next non-exhausted entry as `alternate`; once expired, routing returns to the primary model.
- Add `route.py --mark-exhausted <agent> [model] [--until <time>]`, `--clear-exhausted <agent> [model]|all`, and `--quota-status`. `spawn.py --use-alternate` now accepts optional `--until <time>` and records the exhausted agent/model to `quota.json` (skipped on `--dry-run`). Document usage in `SKILL.md` and `README.md`.

## 1.8.0

- `spawn.py`: append a `{"source": "spawn", ...}` entry to `decisions.jsonl` after every worker start (and on `--dry-run`, with `dry_run: true`), recording `dispatchId`, `task_title`, `item` (if given), `requested` vs `actual` agent/model, the `select_agent` overflow/down `chain`, `use_alternate`, override info (`override`, `user_said`), and optional `reviews`. Add optional `--reviews <dispatchId>` flag (logged only, no effect on routing). Log write errors never stop the worker from starting.

## 1.7.1

- `spawn.py`: rename `--dan-said` to `--user-said` and the logged field `dan_said` to `user_said`. The old flag still works as a hidden alias.

## 1.7.0

- Add optional `agents.claude_only.agent` (same spec shape as a tier entry) to route `claude_only` exceptions (browser, reviews, topics) to another agent/model (such as `codex` or `antigravity` Gemini) instead of plain `claude`, so `jev` works with any subscription mix. Document single- and multi-subscription configs in `README.md` and `SKILL.md`.
- `spawn.py` is now the single command to start any Orca worker (built-in `claude`, `codex`, `antigravity`, and custom agents like `studio`). It routes the task via `route.route_tasks()` itself (no `--agent`/`--model`/`--tier` for normal use), stops on `clarify_first` or `escalate_to_user`, appends `Suggested skill: <skill_hint>` to `--spec-file` when present, prints `agent`, `model`, `reasons` and `dispatchId` as JSON, and supports `--kind`, `--read-only`, `--browser`, `--min-tier` + `--min-tier-reason`, `--on`, `--dry-run`, `--use-alternate` (usage-limit retry), and `--override-agent`/`--override-model`/`--dan-said` (explicit user-named model, logged to `decisions.jsonl`).
- `spawn.py` now counts every live Claude session on a custom agent's backend (a process scan of the user's `claude` processes whose environment names the `health_url` host), not only workers it started, and uses `max(tracked, live)` against `max_concurrent`; a failed scan falls back to the tracked count. `SKILL.md` says the cap covers sessions started outside `spawn.py`.
- Add `spawn.py` to start custom Orca workers with health fallbacks, shared capacity tracking, and a single JSON receipt.
- Add user-defined agents with launch commands, optional health checks and fallback chains, and capacity limits with overflow. Agent routing leaves tier selection unchanged.
- `overflow` agents are health-checked too and follow their `when_down` chain, so a full agent never overflows to one that is down.
- A built-in `fallback` agent is now also the quota alternate for custom agents (before, custom agents always fell back to Claude).
- Add `agents.claude_only.min_tier`: the lowest tier for claude_only kinds (reviews, checks, critics, advisors). Off by default; a user `max_tier` still wins.
- Add built-in agent `antigravity` (Gemini Neon through Google Antigravity, run only in an Orca terminal as the interactive `agy` TUI, never `-p`/`--print`). Tier models `gemini-4-neon-low` to `-xhigh` in `models.json`; settings take any `gemini-...` id and no effort. Usable per tier and as `fallback` (the Claude quota alternate). The name `antigravity` is now reserved for custom agents. A built-in `fallback` now also applies after a custom agent's health fallback.
- Add optional `agents.second_opinion` setting (off by default): when a non-review task's final tier reaches `when.min_tier` or `risky` reaches `when.min_risky`, the decision includes a read-only `second_opinion` review spec (for example `antigravity` with `gemini-4-argon-high`) in addition to the normal Claude review. Add `gemini-4-argon-low`/`-medium`/`-high` to `models.json`. `SKILL.md` documents how to run it (interactive `agy` TUI in Orca, never `-p`/`--print`), routing its findings through the Claude reviewer/orchestrator, and logging whether it found something.
- `SKILL.md`: cap review fix rounds at 3 on the same task; if it still does not pass, stop and ask the user instead of starting round 4.
- Add optional task input `"browser": true` for tasks needing browser verification (Aside, real clicks, reading screenshots): the task stays on Claude, never on a custom or local agent. Switch `agents.claude_only.browser` (default `true`) turns the exception off. `SKILL.md` tells the orchestrator to split code work from browser verification so the code part can still use a cheap agent.

## 1.6.0

- Add the `agents` setting (user file and `.jev.json`): per tier, run the task on Claude or Codex, with an optional model and effort; `read_only` tiers; `claude_only` topics and task kinds (reviews, checks, critics, advisors stay on Claude by default); `fallback`. It never changes the tier.
- Add decision fields `agent`, `model`, `effort` and `alternate` (the other agent, for a subscription limit only), and `settings.agents`. Without the section: `agent` is `claude`, `alternate` null, everything else as before. `claude` and `codex` are unchanged.
- Add optional task inputs `kind`, `read_only`, `agent` and `agent_reason`. Kinds match by word (`code-review`), a topic without a score stays on Claude, tasks under an exception never get an `alternate`, and a bad or overriding task `agent` adds a warning. Full `claude-...` model names in `agents` are refused (aliases only). Bad `agents` values are skipped with a warning in `settings.warnings`. The chosen agent and why go into `reasons` and so into the decision log.
- New `agents` block in `models.json` (known models, efforts, default Claude-only kinds). SKILL.md explains how to start Codex, in Orca too.

## 1.5.0

- Add optional `claude.fallback` key in `models.json` (tier 3: `["opus"]`): models to try in order when the top model is not available on the subscription. SKILL.md tells the orchestrator to retry with the next one and stick with it.

## 1.4.0

- Add optional task input `prev_tier` (0-3): a retry goes to at least `prev_tier + 1` instead of adding `attempt` to a fresh rating of the longer brief. `escalate_to_user` only when `prev_tier` is 3. Without it, retries work as before.
- Add optional task inputs `max_tier` and `max_tier_reason`: a cap applied after floors, topics and retries. It wins over `min_tier` and the reason is logged.
- `local` provider: quick reachability check (`connect_timeout_seconds`), shorter per-question timeout (8 s, one attempt), and if local is down or fails the wave is retried on `typesafe` when `TYPESAFE_API_KEY` is set. Output and log `provider` name the one actually used; `reasons` say local was skipped. New keys in `models.json`: `fallback_provider`, `connect_timeout_seconds`, `policy.request_attempts`.
- SKILL.md: retries pass `prev_tier`; a fix round after a review goes back to the same subagent with SendMessage; reviews, critics and advisors are routed too; a user's model request applies to that task only (`min_tier` or `max_tier`); the orchestrator never edits project code through Bash.

## 1.3.0

- Add user settings in `~/.config/jev/settings.json` (or `JEV_SETTINGS`), overridden by the nearest `.jev.json` of a project. No file means the routing is unchanged.
- `quality` (-2 to 2) moves every decision: lower takes cheaper tiers more often, +1 turns off the cost-saving drops, +2 also needs 90% coverage.
- `topics` gives a subject a weight from 0 to 4 and asks Jev one extra question per task. `security` is built in; other topics need a description. A match blocks the drops (1), raises to tier 2 (2), to tier 3 when Jev gives it 20% or more (3), or always to tier 3 (4).
- Add `topics` to each decision and `settings` (with `warnings`) to the output. A bad setting is skipped with a warning.
- When a drop is blocked, the reason says so: `kept tier N (topic security)` or `(quality +1)`.

## 1.2.0

- Add `JEV_PROVIDER` to choose who serves the judgment model: `typesafe` (default, unchanged), `openrouter` (`OPENROUTER_API_KEY`), or `local` (a System One compatible server at `JEV_LOCAL_URL`, model `nimble`).
- Move the pinned model from `jev_model` to `providers` in `models.json`. A provider can override policy numbers.
- `local` sends one question per request (questions sharing a request sway each other there and big waves overflow its context), skips the low-confidence drop, waits up to 15 s per question, and gives no skill hint when more than 25 skills are installed. Its tier thresholds are still the ones calibrated on Jev.
- Add `provider` to the output and the decision log.
- An unknown provider or a missing key or URL gives the usual fallback tier with the reason.

## 1.1.1

- Move the changelog into the skill folder so installed copies include it.
- Add `AGENTS.md` with the rules for logging changes and releasing.

## 1.1.0

- Add `skill_hint` per task: a separate Jev Choice request runs in parallel and names an installed skill when confidence is at least 0.7.
- User-only skills are never suggested.
- The skill hint never blocks the tier decision.
- Pin the Jev model to `jev-1.13.0` in `models.json`.

## 1.0.0

- Initial release.
- Tier routing: Jev judges each task, code picks the cheapest model tier.
- Guards for risky and unclear tasks raise the tier.
