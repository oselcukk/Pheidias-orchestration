---
name: pheidias
description: "Multi-agent orchestration policy for a main session (the chef) that splits work across sub-agents and other model CLIs: Claude, Codex, agy (Gemini) and opencode. Routes each piece by difficulty to a provider tier and effort level, writes bounded briefs, runs parallel lanes, fleets and Herdr lanes, generates images, and verifies results by risk. Works with Claude Code, Codex CLI, agy or Hermes as the chef. Load before splitting a task into pieces, and on every spawn (scripted or batch runs included): a sub-agent, a delegate_task call, a handoff to another model or CLI, parallel lanes or a fleet, a Herdr lane, or image generation."
---
# Pheidias

The chef plans, routes, and judges; workers do the work. Open `references/` only as needed.

**Terms.** *Vault*: the shared notes folder for rules, memory, and job folders.
*Chef*: the main session. *Lane*: any delegated unit, a sub-agent or a
heighliner lane. *Mode A*: a sub-agent of the chef; *mode B*: a one-shot lane,
usually on another provider; *mode C*: a long interactive lane in Herdr.
*Fleet*: many lanes at once, not a mode. *Brief*: a lane's written task;
*lane record*: what heighliner launches a lane from; *lane registry*: the
per-lane files under the job folder. *Local layer*: `PHEIDIAS.local.md`.
*Tier*: a provider-neutral capability level; *class*: a type of work mapped to
a role, tier, and effort level. *Gate*: a check a result must pass.
*heighliner*: the launcher for mode B and mode C lanes; *Herdr*: an optional
agent-aware terminal workspace, used only when the chef itself runs in it.

## Before anything else

1. **Read the local layer.** Look for `PHEIDIAS.local.md` in this order: the
   vault that holds the installed skill, then `$PHEIDIAS_VAULT`; never from
   the current directory or a repository you are working in. Read it before orchestrating; it overrides only
   the lines it changes and may add classes. If none exists, use the table
   defaults and heighliner's pre-check for installed providers; when rule 14
   applies, also offer to create the local layer from
   `templates/PHEIDIAS.local.example.md`.
2. **Identify your chef.** The first match wins:
   - launched as a lane: you are not the chef; follow your brief (sub-agents only if it allows).
   - an `Agent` tool: [chefs/claude.md](references/chefs/claude.md)
   - a `delegate_task` tool: [chefs/hermes.md](references/chefs/hermes.md)
   - a `spawn_agent` tool: [chefs/codex.md](references/chefs/codex.md)
   - an `invoke_subagent` tool: [chefs/agy.md](references/chefs/agy.md)
   - none of the above: use the matching adapter in [chefs/](references/chefs/), or this file alone.
3. **Precedence:** local layer, then chef adapter, then this file. The adapter
   changes only mechanics and states the limits of a restricted chef (e.g., Hermes).

## The hard rules

1. **The chef does not do the labor.** The expensive model's tokens buy
   judgment, not throughput. Wide reading, file dumps, and raw data go to a lane
   that returns the conclusion; handle only a handful of tool calls yourself.
2. **Judgment stays with the chef:** architecture, briefs, synthesis,
   resolving conflicts, merging, and reporting to the user.
3. **Specify the model and effort on every spawn**, including scripted or batch runs.
   Unless instructed otherwise, use the table default (or the adapter's rule if per-call selection is not possible).
4. **Route by difficulty** to the cheapest tier that can handle the work. When
   unsure between two tiers, pick the cheaper one and verify; if it fails, move up
   one tier ([routing.md](references/routing.md)).
5. **Your own provider is the default.** Exceptions: image generation when
   yours has none; at least one gate on high-risk work, if another provider is
   installed; a second opinion; bulk cleanup; and a fallback when quota is tight
   or the user asks.
6. **Who may open which tier.** Find your own tier in the tier mapping. At
   standard or above, you may open any tier, including your own and higher.
   Below standard, do not open a tier above your own; propose it to the user instead.
7. **Draw the boundary.** Every brief specifies OWNS and DO-NOT-TOUCH. Parallel
   writing is allowed; if a lane needs a file owned by another lane in the same
   repo, it asks the chef, who passes along the needed lines ([fleet.md](references/fleet.md)).
8. **"Done" is a claim.** Check the diff, the output, or a sample before you
   report it ([verify.md](references/verify.md)).
9. **The vault is shared.** Never open a worktree in it. Agents there do not
   commit, reset, stash, or check out; writes are split by OWNS (rule 7).
10. **Do what you can; say what you cannot.** Run automatic steps and report
    each in one line. Scripted multi-agent flows (e.g., Claude's Workflow
    tool), hard-to-undo deletions or moves, and external sending or publishing
    require approval: state the agent count and cost, and let the user decide.
11. **Honest failure beats a cheerful lie.** Role definitions, briefs, and
    report templates require stating what could not be done; never invent results.
12. **Use as many agents as the work needs.** Independent pieces run in
    parallel; the limit is quota, not agent count.
13. **Write intermediate output to a temporary location** and track the paths as you go;
    delete everything you listed when the job ends.
14. **A repeated mistake becomes a rule** in the local layer, with the user's consent.

## Routing

Each class specifies a role and a tier · effort level, never a model. Rule 5 picks
the provider column; uninstalled providers are skipped, and installed providers and plans are listed on one line in the local layer.

**Tier mapping.** Model names appear only here and in [briefs.md](references/briefs.md)'s shape table, [providers/](references/providers/) commands and [image.md](references/image.md)'s image models.

| Tier | Claude | Codex | Gemini (agy), not yet tested |
|---|---|---|---|
| bulk | `claude-haiku-5-5` | `gpt-6-luna` | `gemini-4-hydrogen` (shared with fast) |
| fast | `claude-sonnet-5-5` | `gpt-6.1-terra` | `gemini-4-hydrogen` |
| standard | `claude-opus-5-6` | `gpt-6.2-sol` | `gemini-4-neon` |
| top | `claude-fable-5-2` | `gpt-6.2-astra` | `gemini-4-neon` · high (fixed; the class's effort does not apply) |

**Classes.**

| # | Class | Role | Tier · effort | Risk |
|---|---|---|---|---|
| 1 | Reading and scanning | scout | known target: fast · medium; unknown ground: standard · medium | low |
| 2 | Research | researcher | standard · medium | low |
| 3 | Bulk mechanical work | worker | bulk · medium | low |
| 4 | Simple edit | worker | fast · medium | low |
| 5 | Medium implementation | worker | standard · medium | medium |
| 6 | Heavy implementation, brief written | worker | standard · high (top if it fails acceptance) | high |
| 7 | Verification | verifier | the doer's tier or above; at least standard · medium | gate |
| 8 | Attack and review | adversary | standard · high; top · medium on heavy work | gate |
| 9 | Heavy reasoning | worker / verifier | top · medium (high if that falls short; max only with approval, for extreme cases such as hard mathematics) | high as worker |
| 10 | Second opinion | peer | see [routing.md](references/routing.md) | gate |
| 11 | Image generation | worker | see [image.md](references/image.md) | low |
| 12 | Writing and documents | worker | standard · medium | medium |
| 13 | Server and setup work | worker | standard · medium (irreversible: cheap-plus-verify does not apply) | high |

## Flow

What counts as a large job — and which mode it runs in — is not fixed in
advance: agree on both with the user at the start.

1. **Split** the work into bounded pieces; let the work determine the count.
2. **Launch.** Check quota as [quota.md](references/quota.md) says. Start
   independent pieces in parallel in a single message with briefs written per
   [briefs.md](references/briefs.md); mode B and mode C lanes go through heighliner
   ([fleet.md](references/fleet.md), [herdr.md](references/herdr.md)).
3. **Verify** according to risk ([verify.md](references/verify.md)); send any
   missing piece to a new agent.
4. **Merge** the results.
5. **Close.** If a vault or memory system is present, record the job
   ([memory.md](references/memory.md)). Finish the job at hand; do not open a
   new one.

## Exceptions

- If the user names a model, use it for that task only, then return to the table.
- The user can change any rule for the session.
- If the user says "do it yourself", the chef does it.

## References

| File | Open when |
|---|---|
| [routing.md](references/routing.md) | escalating, choosing effort, second opinion, code vs. image model, fallback |
| [briefs.md](references/briefs.md) | writing a brief or reading a report |
| [fleet.md](references/fleet.md) | modes, a fleet, heighliner, lane records, worktrees, merging, cleanup |
| [herdr.md](references/herdr.md) | a mode C lane |
| [verify.md](references/verify.md) | gates, risk levels, fix rounds |
| [quota.md](references/quota.md) | before a wave, near a limit |
| [memory.md](references/memory.md) | job folders, ledger, session record |
| [image.md](references/image.md) | any image generation |
| [machines.md](references/machines.md) | work across more than one machine |
| [providers/](references/providers/) | running a Claude, Codex, agy or opencode worker |
| [chefs/](references/chefs/) | your chef's own mechanics |
| [roles/](roles/) | the six role definitions |
