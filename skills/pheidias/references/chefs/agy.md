# Chef: agy

Open this when your session has an `invoke_subagent` tool. It covers only how
an agy chef spawns and waits; everything else comes from
[SKILL.md](../../SKILL.md) and the other references. Most of this file is
documented, not yet tested.

The class table, tier mapping, fleet and gates are the same for every chef;
only the mechanics below differ.

## Opening a sub-agent

- **Tools.** agy lists `invoke_subagent`, `define_subagent`,
  `manage_subagents`, `swarm` and `run_workflow` among its own tools (seen in
  the tool list). `invoke_subagent` opens a mode A lane. The argument names
  below come from the tool descriptions; none is tested yet.
- **Type and workspace.** `invoke_subagent` takes a `TypeName` (`self`,
  `research`, `image-generator`); a worker is `self`. `Workspace` is `share`
  or `branch`; see [fleet.md](../fleet.md#worktrees) for when a lane needs its own tree.
- **Model and effort.** `invoke_subagent` takes `Model` as `inherit` or one
  of the family keywords its tool description lists, not a tier-table name,
  and has no effort argument. Use your own sub-agent when the class's tier is your own
  (`inherit`) and its effort is your session's; otherwise the lane goes
  through heighliner as an agy worker
  ([providers/agy.md](../providers/agy.md)).
- **Roles.** `.claude/agents/` is not visible to agy. Role equivalents are
  defined here; candidates are `define_subagent` (its `EnableWriteTools`
  is off by default, creating a read-only agent; a worker needs it enabled) and
  the `--agent` flag (listed by `agy --help`). Until one is tested, include the
  role text from [roles/](../../roles/) in the brief.
- **Images.** An agy chef calls its own `image-generator` sub-agent directly;
  it does not open a second agy through heighliner for an image
  ([image.md](../image.md)).

## Waiting in the background

- Mode A: agy wakes you when a sub-agent finishes; end the turn instead of
  waiting. `manage_subagents` only lists and stops sub-agents (`list`,
  `kill`, `kill_all`); do not poll it. Not yet tested.
- heighliner lanes: use `heighliner wait`; see [fleet.md](../fleet.md) for what
  it must report, including failures. Run it through `run_command` with
  `WaitMsBeforeAsync` so it detaches and you are notified on exit (not yet
  tested); if that fails, run it in the foreground, or check `heighliner ls`
  between steps.

## run_workflow and swarm

`run_workflow` may be agy's counterpart of Claude's Workflow tool (not yet
tested). Treat it as a scripted multi-agent flow: propose it with the agent
count and cost, and run it only with the user's approval (hard rule 10 in
[SKILL.md](../../SKILL.md)).

`swarm` is not a Workflow counterpart and is not part of a Pheidias flow. Use
it only when the user types `/swarm`. Its workers stay alive, each with its
own workspace, until `swarm(action="kill")`; kill them when the job ends so
none are left running (not yet tested).

## Not available

No guard hook: an agent opened outside heighliner is caught afterward in
`heighliner ls` ([chefs/claude.md](claude.md#the-guard-hook)).
