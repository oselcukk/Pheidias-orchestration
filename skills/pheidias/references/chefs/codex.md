# Chef: Codex CLI

Open this when your session has a `spawn_agent` tool. It covers only how a
Codex chef spawns and waits; everything else comes from
[SKILL.md](../../SKILL.md) and the other references. Most of this file is
documented, not yet tested.

The class table, tier mapping, fleet and gates are the same for every chef;
only the mechanics below differ.

## Opening a sub-agent

- **Tools.** Codex lists `spawn_agent`, `wait_agent`, and `send_message` among
  its own tools (seen in the tool list; behavior not yet tested).
  `spawn_agent` opens a mode A lane, `wait_agent` waits for it, and
  `send_message` talks to a running one.
- **Model and effort.** Whether `spawn_agent` takes a model and effort per
  call is not yet tested. If it does not, its agents run on your session's
  model; a lane that needs another tier goes through heighliner as a Codex
  worker ([providers/codex.md](../providers/codex.md)).
- **Roles.** `.claude/agents/` is not visible to Codex. Role equivalents
  are defined here; the candidate is the `multi_agent_v2` feature flag (listed
  by `codex features list`; not yet tested). Until it is tested, include the role text
  from [roles/](../../roles/) in the brief.
- **Continuing an agent.** `send_message` to a finished agent is allowed only
  where [fleet.md](../fleet.md) allows continuing an agent; otherwise open a
  fresh one.

## Waiting in the background

- Mode A: `wait_agent` (not yet tested).
- heighliner lanes: use `heighliner wait`; see [fleet.md](../fleet.md) for what
  it must report, including failures. Whether Codex can run it detached
  and be notified on exit is not yet tested; if not, run it in the
  foreground, or check `heighliner ls` between steps.

## Not available

- No scripted multi-agent flow equivalent to Claude's Workflow is known.
- No guard hook: an agent opened outside heighliner is caught afterward in
  `heighliner ls` ([chefs/claude.md](claude.md#the-guard-hook)).
