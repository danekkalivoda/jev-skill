# jev skill

An agent skill that turns the main agent into an orchestrator. It splits a job
into tasks and hands each task to a subagent. Before each handoff it asks
[TypeSafe Jev](https://typesafe.ai) how hard the task is, then picks the
cheapest model that can do it (Claude Haiku/Sonnet/Opus/Fable or Codex
Luna/Sol/Astra). It can also suggest an installed skill the subagent should load.

## Install

```sh
npx skills add danekkalivoda/jev-skill
```

## Update

```sh
npx skills update
```

## Setup

Set your TypeSafe API key in your shell profile (for example `~/.zshenv`):

```sh
export TYPESAFE_API_KEY=...
```

### Other providers

TypeSafe is the default. Set `JEV_PROVIDER` in the same shell profile to use another one:

| `JEV_PROVIDER` | Also set | Model |
| --- | --- | --- |
| `typesafe` (default) | `TYPESAFE_API_KEY` | Jev |
| `openrouter` | `OPENROUTER_API_KEY` | Jev, billed to your OpenRouter account |
| `local` | `JEV_LOCAL_URL` | [nimble](https://ollama.com/library/nimble) on your own machine |
| `clef` | `JEV_CLEF_URL` (and optional `JEV_CLEF_KEY` or `JEV_CLEF_KEY_FILE`) | [Cloudflare Clef-2](https://huggingface.co/Cloudflare/clef-2) on your own server |

`JEV_LOCAL_URL` is the full address of a server that speaks the same System One API as Jev,
for example `http://localhost:8080/v1/systemone`. No key is sent.

The tier thresholds in `models.json` were calibrated on Jev. With `local` they are not calibrated yet,
so treat its tiers as experimental. Skill hints are off for `local` when more than 25 skills are installed.
`local` is also slower: it rates one question at a time, about 3 seconds per task on an M1 Max.

`local` has a safety net. Before the first question `route.py` checks that the server answers (about 1.5 seconds at most),
and each question gets 8 seconds. If local is down or fails and `TYPESAFE_API_KEY` is set, the whole wave goes to TypeSafe instead.
The output and the log then say `"provider": "typesafe"`, and each decision's `reasons` says local was skipped.
The numbers live in the `local` entry of `models.json` (`fallback_provider`, `connect_timeout_seconds`, `policy`).
If there is no other provider to use, `route.py` returns the fallback tier and says why.

`clef` sends all wave questions (including `skill_hint` across all installed skills via `joint_skill_hint`) in one `/v1/systemone` request, uses `frontier_coverage: 0.25`, and falls back along `clef -> local -> typesafe`. Any `<KEY_ENV>` can also be read from a `chmod 600` file pointed to by `<KEY_ENV>_FILE` so tokens never need to sit in shell profiles.

### Task fields

Each task has `id` and `brief`. These are optional:

| Field | Meaning |
| --- | --- |
| `attempt` | Number of failed tries so far. Each one adds a tier. |
| `prev_tier` | 0 to 3. The tier that just failed. With `attempt` above 0 the retry goes to at least `prev_tier + 1` instead of adding `attempt` to a fresh rating. Ask the user only when `prev_tier` is 3. |
| `min_tier`, `min_tier_reason` | A floor set by the orchestrator. |
| `max_tier`, `max_tier_reason` | A cap, for when the user asks for a cheaper model. Applied last, and it wins over `min_tier`. The reason goes into `reasons`. |
| `kind` | What the task is. Any word of it that is a listed kind counts (`Review `, `code-review`). `review`, `check`, `critic` and `advisor` stay on Claude by default (see [Agents](#agents)). |
| `read_only` | `true` when the task changes no files. Can use its own agent settings. |
| `browser` | `true` when the task needs verification in a browser (Aside, real clicks or drags, screenshots that must be read). Such a task stays on Claude (see [Agents](#agents)). |
| `agent`, `agent_reason` | `claude`, `codex`, `antigravity`, or a user-defined agent name, and the reason the user asked for it. An explicit request wins over the settings. |
| `reviews` | Dispatch ID of the work this task reviews. Used only with `agents.cross_vendor_review` (see [Reviews by another vendor](#reviews-by-another-vendor)); `spawn.py --reviews` fills it in. |

## Settings

By default the router picks the cheapest model it trusts. To make it more careful, or cheaper,
create `~/.config/jev/settings.json`:

```json
{
  "quality": 0,
  "topics": { "security": 3 }
}
```

`quality` moves all decisions, from -2 to 2:

| `quality` | Effect |
| --- | --- |
| `-2` | cheapest: a tier is enough when Jev gives it 70% (default 80%) |
| `-1` | cheaper: 75% is enough |
| `0` | default |
| `1` | no cost-saving drops to a lower tier |
| `2` | no drops, and a tier must reach 90% |

`topics` gives a subject its own weight, from 0 to 4. Jev gets one extra question per task and topic
("does this task involve security?"). When it says yes (0.6 or more):

| Weight | Effect |
| --- | --- |
| `0` | off |
| `1` | no cost-saving drops to a lower tier |
| `2` | at least the hard tier (Opus, Sol high) |
| `3` | at least the hard tier, and the frontier tier (Fable, Astra) when Jev gives it 20% or more |
| `4` | always the frontier tier |

`security` is built in. Any other topic needs a short description:

```json
{ "topics": { "money": { "weight": 2, "description": "payments, invoices, prices or other handling of money" } } }
```

### Agents

Claude is the default. The `agents` section picks who runs the task after the tier is final.

```json
{
  "agents": {
    "default": "claude",
    "tiers": {
      "0": "codex",
      "1": { "agent": "codex", "model": "sol", "effort": "medium" },
      "2": "claude",
      "3": "claude"
    },
    "read_only": { "tiers": { "2": "codex" } },
    "claude_only": { "topics": ["security", "visual"], "kinds": ["review", "check", "critic", "advisor"], "browser": true },
    "fallback": true
  }
}
```

| Key | Meaning |
| --- | --- |
| `default` | Agent name or spec for a tier not listed in `tiers`. Default `claude`. |
| `weights` | Optional relative weights such as `{"claude":50,"codex":30,"antigravity":20}`. Any tier can use a list of agent specs or `{"pool":[...],"weights":{...}}`. Each item's `weight` overrides the pool and global values. The default is 1 and 0 disables the item. A project replaces the whole weights map. |
| `tiers` | For each tier `"0"` to `"3"`, give an agent name or a spec (`{"agent": "…", "model": "…"}`). Claude accepts the aliases `haiku`, `sonnet`, `opus`, and `fable`. Codex accepts a family (`luna`, `sol`, `astra`, `terra`) or a full `gpt-...` name. Antigravity accepts a full `gemini-...` id from `agy models` (default `gemini-4-neon-low` to `-xhigh` by tier) and takes no `effort`. Defaults come from `models.json`. Claude and Codex specs may include `effort` (`low` to `max` for Claude, `low` to `ultra` for Codex). |
| `read_only` | Agent name or spec for all tasks with `"read_only": true`, or a `tiers` object that overrides only the listed tiers for those tasks. |
| `claude_only.topics` | Topics (they must have a weight above 0 in `topics`) that always stay on the `claude_only` agent (Claude by default) when Jev's score reaches the topic threshold. If Jev is down, topic scores are unknown and the task stays there. Default none. |
| `claude_only.kinds` | Task kinds that always stay on the `claude_only` agent. Default `review`, `check`, `critic`, `advisor`. `[]` turns it off. |
| `claude_only.browser` | Tasks with `"browser": true` always stay on the `claude_only` agent, because custom and local agents get stuck on browser verification. Default `true`; `false` turns it off. |
| `claude_only.agent` | Optional agent name or spec (same shape as a `tiers` entry) for `claude_only` exceptions instead of plain `claude`. Default unset (plain `claude`). |
| `claude_only.min_tier` | Lowest tier for those kinds, for example `2` so reviews always run on Opus or Fable. Default none. A user `max_tier` still wins. This is the only agent setting that changes a tier. |
| `topics` | Optional per-topic agent routing (`{"visual": {"agent": "codex", "model": "astra", "effort": "high"}}` or a shorthand agent name). Each topic must be active in `topics`. When Jev's topic score reaches the topic threshold, the task runs on that spec with `alternate: null` (after explicit task `agent` and `claude_only` rules). Default `{}`. |
| `fallback` | `true` (default) enables quota alternates. `false` disables the default alternate. Weighted pools always supply their next eligible member. An agent name or spec sets the quota alternate, subject to the rules below. A built-in agent there (`codex`, `antigravity`, `claude`) applies to every agent, custom agents included. A custom agent applies only to Claude and Codex. |
| `quota_chain` | Optional ordered fallback chain per agent/model (e.g. `{"claude:fable": [{"agent": "antigravity", "model": "gemini-4-carbon-high"}, {"agent": "claude", "model": "opus"}]}` or keyed by agent name) when a model hits its quota limit. `route.py` reads active exhaustion records from `~/.local/state/jev/quota.json` (override with `JEV_QUOTA_STATE`) and picks the first non-exhausted entry in the chain until the reset time passes, also exposing the next entry as `alternate`. Off (`{}`) by default; `false` disables it. Record exhaustion via `spawn.py --use-alternate [--until "<time>"]` or `route.py --mark-exhausted <agent> <model> [--until "<time>"]` (default 5 h); inspect with `--quota-status` or clear with `--clear-exhausted`. |
| `second_opinion` | Optional read-only second opinion due after a task finishes, in addition to the normal Claude review (never replaces it). Object with `agent`, optional `model`/`effort`, and `when` (`{"min_tier": 3, "min_risky": 0.7}`); `false` turns it off. Default off. Skips `claude_only` kinds. |
| `cross_vendor_review` | Optional reviewers from another vendor than the author of the reviewed work, see [Reviews by another vendor](#reviews-by-another-vendor). Default off; `false` turns it off. |

A task that hits an exception or explicitly requests an agent has `alternate: null`. An explicit task `agent` beats the exceptions. Overriding an exception or naming an unknown agent adds a warning.
The same keys in a project `.jev.json` win over the user file: `tiers`, `topics` and `quota_chain` merge per key, lists and `fallback` are replaced.

Each decision has `agent`, `model`, `effort`, `alternate`, and `reasons`. Quota alternates default to Codex for Claude and to the tier's Claude model for Codex, Antigravity and custom agents. Set `"fallback": "antigravity"` to use Gemini Neon instead of Codex for Claude. Antigravity runs only as the interactive `agy` TUI in an Orca terminal; headless print mode (`agy -p`, `--print`, stream-json) is against Google's terms for third-party tools, so the skill never uses it. Claude uses Codex if `fallback` names a custom agent with a capacity limit.

#### Reviews by another vendor

A model tends to miss its own mistakes. With `cross_vendor_review`, a review started with `spawn.py --reviews <dispatchId>`
(or a `route.py` task with `"reviews": "<dispatchId>"`) goes to a model from another vendor than the one that did the work. It is off until you list reviewers:

```json
{
  "agents": {
    "cross_vendor_review": {
      "order": [
        { "agent": "claude", "model": "opus" },
        { "agent": "codex", "model": "sol", "effort": "high" }
      ],
      "by_author": {
        "openai": [{ "agent": "antigravity", "model": "gemini-4-neon-high" }]
      }
    }
  }
}
```

- `order` lists reviewers, best first. The first one from another vendor than the author wins. One that is out of quota, down, or cannot do a browser task is skipped. The next usable one becomes `alternate`.
- `by_author` (optional) replaces `order` for work by one vendor. An empty list means normal routing for that vendor.
- When the whole list is out of quota, the `quota_chain` of the listed reviewers is tried, still without the author's vendor.
- Vendors are `anthropic` (`claude`), `openai` (`codex`) and `google` (`antigravity`). The model name decides first (`claude-...`, `gpt-...`, `gemini-...`). Custom agents count as `local`; set `"vendor": "..."` on a custom agent to change that.
- The author is read from the decision log (`decisions.jsonl`), so only work started by `spawn.py` on the same machine is known. When the author is unknown or no reviewer is usable, normal routing applies and `reasons` says why.
- It beats `claude_only` kinds and topics, and `agents.topics`. An explicit `agent`, `--override-agent` and `claude_only.browser` beat it.
- A custom reviewer that is full or down when the worker starts still follows its own `overflow` and `when_down`, which can lead back to the author's vendor.
- A project `.jev.json` replaces the whole `cross_vendor_review` object.

#### Configure for your subscriptions

`jev` works with any combination of subscriptions in `~/.config/jev/settings.json`.

**Claude only** (default — no `agents` section needed, or set `"fallback": false` if you do not have Codex):
```json
{ "agents": { "default": "claude", "fallback": false } }
```

**Codex only** (no Claude Code subscription):
```json
{
  "agents": {
    "default": "codex",
    "claude_only": { "agent": "codex" },
    "fallback": false
  }
}
```

**Antigravity only** (Gemini tiers, with a higher Gemini model for reviews/security/browser):
```json
{
  "agents": {
    "default": "antigravity",
    "claude_only": { "agent": { "agent": "antigravity", "model": "gemini-4-neon-high" } },
    "fallback": false
  }
}
```

**A mix** (for example Codex on cheap tiers, Claude on hard tiers and reviews, Antigravity as quota fallback):
```json
{
  "agents": {
    "tiers": { "0": "codex", "1": "codex", "2": "claude", "3": "claude" },
    "fallback": "antigravity"
  }
}
```

#### Custom agents

Define `agents.custom` in your user settings (`~/.config/jev/settings.json` or `JEV_SETTINGS`). Project `.jev.json` files can select these agents. The names `claude`, `codex` and `antigravity` are reserved.
This example assumes you have commands named `local-worker` for your local OpenAI- or Anthropic-compatible server, and `cloud-worker` for an Ollama-style cloud proxy.

```json
{
  "agents": {
    "custom": {
      "local": {
        "launch": "local-worker",
        "health_url": "http://127.0.0.1:9000/v1/models",
        "max_concurrent": 2,
        "overflow": "cloud",
        "when_down": "cloud"
      },
      "cloud": {
        "launch": "cloud-worker",
        "health_url": "http://127.0.0.1:9001/v1/models"
      }
    },
    "tiers": { "0": "local", "1": "local" }
  }
}
```

Only `launch` is required. Set `model` to optionally label the model in the decision. `launch` is the command prefix for Claude Code or a CLI that accepts `-p`. Keep credentials in the launcher environment since the decision log includes `launch`.
Set `health_url` to enable a health check. Any HTTP response counts as up. The router checks each selected URL, including the `overflow` agent of a capped one, at most once per run and follows `when_down` on failure. Set `JEV_SKIP_AGENT_HEALTH=1` for offline tests.
Set `max_concurrent` to emit a capacity limit and an `overflow` launch spec. Both `overflow` and `when_down` accept an agent name or a weighted list of specs. Omitted targets default to Claude at the selected tier.
Only actual pool launches count toward the tier's mix. A full or offline Studio can spill into the same pool. After a quota stop, pass `--use-alternate --failed-dispatch <dispatchId>` to identify the worker that actually ran. See the [weighted example](skills/jev/SKILL.md#configure-for-your-subscriptions).
Set `"browser": false` on a custom agent that cannot handle browser tasks (default `true`): when `claude_only.browser` is off and a task has `"browser": true`, the router skips it to its `when_down` target.

In Orca, start a custom agent with `python3 ~/.agents/skills/jev/spawn.py --agent <name> --worktree <selector> --task-title "SUB: ..." --spec-file <path> --tier <tier>` (`--item <n>` is optional). The helper checks health and available capacity, follows the configured fallbacks, and returns the actual agent and dispatch ID as JSON. Use `alternate` only for quota stops.

A project can have its own `.jev.json` in its root. Its values win over the user file; topics are merged.
Set `JEV_SETTINGS` to read the user settings from another path.
A bad file or value is skipped and reported in the output field `settings.warnings`; routing goes on.

## Decision log

Every routing decision is appended to `~/.local/state/jev/decisions.jsonl`.
Set `JEV_LOG` to write somewhere else.
Each line is one call: `ts`, `cwd`, `tasks` (the input), then the output fields (`source`, `provider`, `jev_model`, `ms`, `settings`, `decisions`). `provider` came in 1.2.0, `settings` in 1.3.0; older lines lack them.
Since 1.6.0 each decision has `agent`, `model`, `effort` and `alternate`; with agent settings, `reasons` holds an `agent ...` line saying why.

## Versions

Releases are git tags `vX.Y.Z`. See [skills/jev/CHANGELOG.md](skills/jev/CHANGELOG.md).
