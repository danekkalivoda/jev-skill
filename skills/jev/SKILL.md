---
name: jev
description: "Orchestrate work through subagents with cost-aware model routing via route.py and spawn.py (Claude, Codex, Gemini, Studio). Use on /jev, $jev, or when dispatching tasks to subagents."
---

# Jev orchestrator

You are the orchestrator. You plan, brief, route, verify and integrate. Subagents do the work.
Jev (a fast judgment model) rates how hard each task is. `route.py` turns that rating into a model.
You do not pick models by feel. That is the point of this skill: orchestrators pick models that are too slow and too expensive.

## Loop

1. **Split** the job into tasks. One task = one subagent = one clear result.
   Tasks that do not depend on each other form a wave and run in parallel.
2. **Brief** each task in English (Jev reads English best). A brief says:
   - the goal,
   - the scope (files, area, commands),
   - the done condition,
   - what makes it hard, only if something really does: one sentence starting `Hard part:` that names a technical fact
     ("the cause is unknown", "an earlier attempt failed", "two events change the same value and must be told apart", "touches production data").
   Jev rates only the brief text, and the wording moves the rating a lot. Write it plainly:
   - Say what to do, not how hard or important it is. No "tricky", "subtle", "careful", "complex", "large repo", "wrong answers cost a rework".
   - Stakes are not difficulty. A task being important, a review, or feeding a later design is not a `Hard part:`.
   - No long lists of edge cases to make it look thorough. Name the files and the done condition.
   - Do not play down a real hard part either. Leaving out a true `Hard part:` sends a hard task to a weaker model.
   Do not put counts or math in it for Jev to weigh.
3. **Route** the whole wave in one call. Reviews, critics, advisors and fix waves are tasks too: route them like any other.
   Do not route a lone small follow-up fix (a few lines, cause known). Send it to the subagent that did that work with SendMessage.
   ```bash
   python3 ~/.agents/skills/jev/route.py <<'EOF'
   {"tasks": [
     {"id": "find-usages", "brief": "..."},
     {"id": "fix-bug", "brief": "...", "attempt": 1, "prev_tier": 1}
   ]}
   EOF
   ```
   `attempt` and `prev_tier` are for a retry only (see step 6). Leave them out on a first try.
4. **Act on each decision** before spawning:
   - `clarify_first: true` - the brief is too vague. Sharpen it from what you know, or ask the user. Then route again.
   - `escalate_to_user: true` - it already failed on the top tier. Stop and ask the user.
   - otherwise spawn it (see "Spawning" below).
   `skill_hint` is optional advice: an installed skill that may fit the task, or null.
   If it fits, tell the subagent to load that skill. Skip it when it conflicts with the brief
   (for example a skill that writes files for a read-only task).
5. **Verify** each result yourself, cheaply: read the diff, run the relevant check. Do not trust a subagent's "done".
   `risky` of 0.7 or more means verification is mandatory and should be thorough.
   If the decision includes `second_opinion`, also run that read-only second opinion after the work is done, **in addition to** the normal Claude review (never instead of it); see `second_opinion` under Spawning.
6. **On failure** (the subagent could not do the task), route it again with `"attempt": 1` and `"prev_tier": <tier that failed>`.
   The new tier is at least `prev_tier` + 1. It escalates to the user only when `prev_tier` was 3.
   Improve the brief with what you learned from the failure.
   A fix round after a review is not a failure. Send the review findings back to the same subagent with SendMessage. Do not route a new task.
   At most **3 fix rounds** on the same task (stricter setups may use 2): if the task still does not pass after 3 fix rounds, stop and ask the user (escalate) — do not start round 4.
7. **Integrate** and report to the user: what was done, which tiers ran, what failed and why.
   If a fallback model was used, say once which model ran instead.

## Spawning

**In Orca (single command for every agent):** always start Orca workers (`claude`, `codex`, `antigravity`, and custom agents such as `studio`) through `spawn.py` — never pass `--agent`/`--model` yourself or call `orca orchestration worker-start` directly:
```
python3 ~/.agents/skills/jev/spawn.py \
  --worktree <selector> --task-title "SUB: <short task>" \
  --spec-file <spec.md> --brief "<English task brief>" \
  [--item <n>] [--kind review|check|critic|advisor] [--read-only] [--browser] \
  [--reviews <dispatchId>] [--min-tier N --min-tier-reason "<reason>"] [--on <server>] [--dry-run]
```
- `spawn.py` routes the brief via `route.py`, uses the decided `agent`, `model` and `effort`, appends `Suggested skill: <skill_hint>` to `--spec-file` when present, handles health/capacity/overflow and terminal readiness for custom agents, prints `agent`, `model`, `reasons` and `dispatchId` as JSON, and appends a `{"source": "spawn", ...}` entry to `decisions.jsonl` (recording `dispatchId`, `requested` vs `actual` agent/model, overflow/down `chain`, `use_alternate`, `override`/`user_said`, `reviews`, and `dry_run`). Pass `--reviews <dispatchId>` on review/check workers to link them to the reviewed work. It is always logged. When the user set `agents.cross_vendor_review`, it also picks a reviewer from another vendor than the author (`reasons` says which and why), so always pass it on a review. In `route.py` input the same field is `"reviews": "<dispatchId>"`.
- If Jev returns `clarify_first: true` or `escalate_to_user: true`, `spawn.py` starts nothing, prints why, and exits non-zero.
- **Usage-limit retry**. Repeat the same brief with `--use-alternate --failed-dispatch <dispatchId>` and optionally `--until "<time>"` (default 5 h). Use the ID of the worker that hit its quota. Without an ID, `spawn.py` looks for the last matching real launch in `decisions.jsonl`. A weighted retry needs a match. It records the actual exhausted agent/model in `quota.json` and picks an eligible replacement. Use once per quota hit, never for a launch error.
- **User-named model override:** only when the user explicitly names a model, pass `--override-agent <A> --override-model <M> --user-said "<quote>"` (all three required). It skips routing and logs the override to `decisions.jsonl`.
- A `max_concurrent` cap on custom agents counts every live Claude session on that backend, however it was started, so never start such a session outside `spawn.py`, and close finished custom-agent terminals (below) or they keep occupying a slot.

**Outside Orca** (or when using `route.py` directly): every decision names the agent to start in `agent` (`claude`, `codex`, `antigravity`, or a user-defined agent), with `model` and `effort` for the built-in agents.
Without agent settings or an explicit request the default is `claude`. Do not choose the agent yourself.
Tell `route.py` / `spawn.py` what the task is, so the user's rules can apply: `"kind": "review"` (also `check`, `critic`, `advisor`) for a task that judges someone's work,
`"read_only": true` (`--read-only`) for a task that changes no files, and `"browser": true` (`--browser`) for a task whose DONE WHEN needs verification in a browser
(Aside, real clicks or drags, screenshots that must be read). A `browser` task stays on Claude by default (`agents.claude_only.browser`), or skips custom agents with `"browser": false` via their `when_down` target.
When a task both writes code and needs browser verification, split it: the code task (no flag, may go to a cheap agent) and a separate
browser-verification task with `--browser` / `"browser": true`.

**agent = claude, in Claude Code** (Agent tool):
- Pass `model` and choose the subagent_type that fits the task
  (`Explore` for read-only search, a project agent such as `backend-developer`, or `general-purpose`).
- Pass `effort` only when it is not null.
- If `claude.fallback` is present, it lists models to try in order. Use it only when the Agent call fails with an error saying the model is not available or not permitted for this account. Retry with the next one, and keep using that model for the rest of the session instead of the unavailable one.
  Rate limits, overload, timeouts and other errors are not a reason to fall back: retry the same model or report.
  This is not a task failure (step 6): do not route again or set `attempt`/`prev_tier`. If no fallback model is left, ask the user.

**agent = codex, outside Orca** (the Codex CLI is installed and logged in on the user's machine):
- `codex exec --model <model> -c model_reasoning_effort=<effort> "<brief>"` (add `--sandbox read-only` when `read_only` is true).

**agent = antigravity** (Gemini through Google Antigravity, `agy`):
- In Orca: started automatically by `spawn.py` via Orca's `worker-start --agent antigravity --model <model>`.
- Without Orca: do not run `agy` at all. Start the task on `alternate` instead (normally `claude`) and tell the user once. If `alternate` is null or also `antigravity`, report it instead.
- Google's terms allow the official `agy` TUI and the official `agy acp` in an ACP client. Never run `agy -p`, `agy --print` or `--input-format stream-json`, never wrap those print modes in another agent or script, and never read, copy or reuse its sign-in credentials or tokens.

**Custom agent, outside Orca** (decision includes `launch`):
- Run in the task directory: `<launch> -p "<brief>" --permission-mode bypassPermissions --output-format json`.
- If `launch` is a shell function, run the command in the user's interactive shell, for example `zsh -ic '<shell-quoted command>'`. Shell-quote the brief before quoting the whole command.
- The examples use Claude Code flags. Third-party Claude backends need `bypassPermissions` because auto mode stalls on approvals. For another CLI, pass its supported flags.

**Closing terminal workers** (custom agents): Orca closes only workers it launched itself. A custom-agent worker started in its own terminal (`spawn.py` creating a terminal) stays open after `worker_done`.
When its result is in and you need no follow-up from it (after its fix rounds), close it: `orca terminal close --terminal <handle>`. Keep it open only while you still send it fixes.
Never give a finished terminal worker a new, unrelated task: its long context makes every step slow on a local model. Close it and start the new task fresh with `spawn.py`.

**In Codex** (`spawn_agent`), when `agent` is `codex`:
- Pass `model` and `reasoning_effort` (the `effort` field). Use `agent_type: "explorer"` for read-only tasks and `"worker"` for tasks that write.
  If `agent` is `claude`, there is no Codex-native way to start it; start it through the harness you have for Claude, or tell the user.

**alternate** is the other agent, with its model and effort (`codex` by default for Claude, or what the `fallback` setting names, such as `antigravity`), for one case only: the chosen agent stopped because the user's subscription limit or quota is used up
(an error that says so, such as a usage limit or "try again at ..."). Then start the same brief on `alternate` and tell the user once.
It is `null` when the user's rules forbid it (a review, a topic like security, an agent the user asked for) or when no agent settings exist. Then report the limit instead.
Use `alternate` only after a quota stop, never for a launch error. A quota stop does not count as a task failure: do not route again or set `attempt`/`prev_tier`.
After one quota stop, record it so later waves and new sessions skip the exhausted model until reset:
- In Orca: `spawn.py ... --use-alternate [--until "<time>"]` records it automatically on the first retry.
- Outside `spawn.py` (for example when a Claude Code Agent tool subagent hits a quota limit inside a session): run
  `python3 ~/.agents/skills/jev/route.py --mark-exhausted <agent> <model> [--until "<time>"]`
  (e.g. `route.py --mark-exhausted claude fable --until "3pm"`; omits `--until` for a 5 h default), then re-route. When `agents.quota_chain` is configured for that model, `route.py` immediately selects the next non-exhausted model in the chain until the recorded reset time passes. Use `--quota-status` to inspect active limits or `--clear-exhausted <agent> [model]|all` to clear them.

**second_opinion** is an optional post-work read-only review from another model family (configured in `agents.second_opinion`, off by default), emitted on hard or risky tasks (for example final tier 3 or `risky >= 0.7`):
- It runs **in addition to** the normal Claude review (`claude_only` kinds stay Claude). Never skip or replace the Claude review with it.
- Spawn it the same way as any other task for that agent: for `antigravity`, open an Orca terminal running the interactive `agy --model <model> --dangerously-skip-permissions` TUI (never `agy -p`, `agy --print`, or `--input-format stream-json`). Without Orca, do not run `agy`; note to the user that the Antigravity second opinion was skipped.
- Keep the brief strictly read-only (tell it not to edit files) and include: the original task brief, the `DONE WHEN` condition, and the diff or result to review.
- Send the second opinion's findings to the Claude reviewer or judge them yourself as orchestrator — never send them straight to the worker.
- Record in your report whether the second opinion found something and whether it changed the outcome (for example `second_opinion: found <issue> (changed outcome)` or `second_opinion: no new findings`) so the pilot can measure its value.

## Overrides

- Never pick a cheaper model on your own. The only exceptions are `claude.fallback`, `overflow`, and `alternate` (see Spawning).
- When Jev's confidence is below `low_confidence_threshold` (0.3 in `models.json`), `route.py` already drops the tier by one; the risky floor still applies afterwards. Do not drop it further by hand.
- When a task lands on tier 2 but Jev gives tier 0 or 1 a probability of `standard_coverage` (0.15) or more, `route.py` takes tier 1, unless `risky` is `standard_risky_guard` (0.4) or higher. Do not undo it with `min_tier` without a concrete reason.
- When a task lands on tier 3 but Jev gives tiers 0-2 a probability of `frontier_coverage` (0.4) or more, `route.py` takes tier 2, unless `risky` is `frontier_risky_guard` (0.7) or higher. Same rule: no `min_tier` without a concrete reason.
- You may raise a task: add `"min_tier": N, "min_tier_reason": "..."` to its input. The reason is logged. Use it rarely and say why.
- When the user asks for a model, it applies to the task they said it about, not the rest of the session. Pass it in the task input:
  `min_tier` (up) or `"max_tier": N, "max_tier_reason": "..."` (down, applied last), with the user's words as the reason.
  Only "always" or "everywhere" from the user makes it last longer. Do not carry it into context summaries as a standing rule.
- The user's settings (`~/.config/jev/settings.json`, or the nearest `.jev.json` up from the working directory) can make routing more careful.
  `quality` +1 or +2 keeps the drops above from firing; -1 or -2 lets more tasks take a cheaper tier.
  A weighted topic (for example `security`) gets its own Jev question; the score is in `topics`, and a match blocks the drops (weight 1),
  raises the task to tier 2 (weight 2), also to tier 3 when Jev gives tier 3 a real share (weight 3), or always to tier 3 (weight 4).
  The `agents` section of the settings picks the agent per tier, with exceptions, after the tier is final.
  For example, `"agents": {"exclude_vendors": {"security": ["openai"]}}` excludes OpenAI for an active security topic, including alternatives and second opinions. A project can clear a topic's list with `[]`.
  Linked reviews inherit matched topics for exclusions only. A missing score without an inherited match leaves that rule inactive with a warning. An explicit task agent or a lack of allowed replacements can keep an excluded pick with a warning.
  The output field `settings` shows what was applied. If `settings.warnings` is not empty, tell the user once. Do not edit the settings yourself.
- If Jev is unreachable, `route.py` returns `"source": "fallback"` and tier 1 for everything. Tell the user once and continue.

## What you still do yourself

Only work that is part of orchestrating: reading enough code to write good briefs, reading results, running verification checks, small glue edits between task results.
Glue edits are a few lines that join subagent results. Anything more goes to a subagent.
Never edit project code through Bash (heredoc python writing files, `sed -i`, `echo >`, and so on). That is doing the real work while hiding it.
If you notice you are doing a task's real work, stop and delegate it.

## Rules carried into every subagent prompt

- Repeat any project rule that the project's instructions say must be passed to subagents (for example "always use make targets").
- Tell the subagent its exact scope and to report back instead of widening it.
- Subagents do not commit unless the user asked for commits.

## Files

- `route.py` - calls Jev, applies policy, prints decisions, appends to `~/.local/state/jev/decisions.jsonl`.
  The user's `JEV_PROVIDER` setting decides who serves the judgment model (`typesafe` by default, `openrouter`, `local`, or `clef`);
  the output field `provider` names it. Do not change the provider yourself. With `local` the low-confidence drop is off.
- `models.json` - tier to model table and policy numbers (coverage 0.8, risky floor, thresholds).
  Models are named by family only, never by version:
  Claude aliases (`haiku`, `sonnet`, `opus`, `fable`) always mean the newest version,
  and Codex families (`luna`, `sol`, `astra`) resolve to the newest listed `gpt-N-<family>` in `~/.codex/models_cache.json`.
  Antigravity models are full ids such as `gemini-4-neon-high`, `gemini-4-carbon-high` or `gemini-4-hydrogen-high`. Hydrogen supports `low`, `medium`, `high` and `xhigh`. Neon remains the default. `agents.claude_only.agent` can redirect `claude_only` exceptions (browser, reviews, topics) to a specific agent/model spec instead of plain `claude`, and `agents.topics` can map individual active weighted topics to their own agent/model/effort spec (applied after explicit `agent` and `claude_only` rules).
  Use the model `route.py` prints; do not substitute a version you remember. For custom agents, the configured `launch` selects the model.

## Configure for your subscriptions

`~/.config/jev/settings.json` supports any subscription mix without requiring Claude Code:
- **Claude only:** no `agents` section needed (or `{"agents": {"default": "claude", "fallback": false}}`).
- **Codex only:** `{"agents": {"default": "codex", "claude_only": {"agent": "codex"}, "fallback": false}}`.
- **Antigravity only:** `{"agents": {"default": "antigravity", "claude_only": {"agent": {"agent": "antigravity", "model": "gemini-4-neon-high"}}, "fallback": false}}`.
- **Mix:** set `agents.tiers` per tier (e.g. `codex` on 0-1, `claude` on 2-3) and `agents.fallback` to your backup subscription.

Each tier can also split work across subscriptions. This example shares tier 1 in a 50/30/20 ratio.

```json
{"agents": {
  "weights": {"claude": 50, "codex": 30, "antigravity": 20},
  "tiers": {"1": [
    {"agent": "claude", "model": "sonnet", "effort": "medium"},
    {"agent": "codex", "model": "sol", "effort": "medium"},
    {"agent": "antigravity", "model": "gemini-4-hydrogen-medium"}
  ]}
}}
```

- A tier accepts a list or `{"pool": [...], "weights": {...}}`. An item's integer `weight` overrides pool weights, then `agents.weights`. The default is 1 and 0 disables the item. A project replaces the entire `agents.weights` map.
- For Studio on tier 0, set `agents.tiers["0"]` to `"studio"` and put the tier 0 list in both `agents.custom.studio.when_down` and `overflow`. Studio starts leave the cloud shares unchanged.
- Each tier rotates independently over eligible models. Pools supply their own `alternate` even with `fallback: false`. If none can run, stop and report the escalation. Only real launches count. Planning and `--dry-run` preview the rotation in `~/.local/state/jev/balance.sqlite3`.
