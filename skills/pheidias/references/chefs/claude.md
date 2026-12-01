# Chef: Claude Code

Open this when your session has an `Agent` tool. It covers only how a Claude
chef spawns, waits and checks; everything else comes from
[SKILL.md](../../SKILL.md) and the other references.

The class table, tier mapping, fleet and gates are the same for every chef;
only the mechanics below differ.

## Opening a sub-agent

- **Tool.** Mode A lanes are `Agent` calls. Start independent pieces as
  several `Agent` calls in one message so they run concurrently.
- **Model and effort.** The `Agent` tool takes a family alias, not a CLI ID:
  the family word of the Claude column entry for the class's tier (the ID
  without `claude-` and the version). Set `effort` to the class's level. Hard rule 3 of
  [SKILL.md](../../SKILL.md) satisfies the explicit instruction the tool
  requires before setting `effort`. Role files carry no model; the model is
  always given in the call.
- **Brief.** The `prompt` is a brief written from the base template and the
  model's shape in [briefs.md](../briefs.md).
- **Roles.** `install.py` builds `.claude/agents/pheidias-<role>.md` from
  [roles/](../../roles/); pass the role as `subagent_type`
  (`pheidias-worker`, `pheidias-verifier`, ...). These files are visible only
  to a Claude chef; other chefs define roles in their own adapter.
- **Forks.** `subagent_type: "fork"` inherits your context and always runs on
  your own model; a `model` override is ignored. Use a fork only when the
  class's tier is your own; otherwise open a fresh agent with a full brief.
- **Worktree.** `isolation: "worktree"` gives a sub-agent its own git
  worktree; see [fleet.md](../fleet.md) for when to use one.
- **Continuing an agent.** `SendMessage` with the agent's ID resumes it with
  its context. Use it only where [fleet.md](../fleet.md#modes) allows
  continuing an agent.

## Waiting in the background

- Sub-agents run in the background and you are notified when each one
  finishes. Do not poll; keep working or end the turn.
- heighliner lanes: run `heighliner wait` through `Bash` with
  `run_in_background: true`; you are notified when it exits. See
  [fleet.md](../fleet.md) for what it must report, including failures.

## Workflow

Claude Code's `Workflow` tool runs a scripted multi-agent flow.
There is no fixed agent threshold: when a job
would need more than 10 agents, propose a Workflow with the agent count and
cost (hard rule 10), and open it only when the user explicitly requests it.
Agents in a Workflow run at `medium` effort unless the user asks for another
level.

## Diff reading

When [verify.md](../verify.md) calls for diff reading, a Claude chef runs the
`code-review` skill on the diff if its Claude Code has one; Pheidias does not
ship it. Specify the effort level explicitly; its `max` and `ultra` levels
launch many reviewer agents and are used only when the user asks for them.
Without the skill, diff reading is a class 8 adversary sub-agent given the
diff, as in [verify.md](../verify.md).

## The guard hook

The hook is a brake against forgetting, not a security boundary. It sees
only Claude Code's own tool calls: a direct `hc run`, or a bare
`codex exec`, `agy -p`, `agy -i`, `claude -p`, or `opencode run` (also behind
`env`, `xargs`, `npx` or `bash -lc`), is refused and the matching `heighliner`
command is shown; resuming such a session by hand points to `heighliner
resume`; heredoc text is not treated as a command; if the hook script itself
fails, the call goes through with a warning. Under any other chef there is no hook; an
agent opened outside heighliner shows up afterward in `heighliner ls` as
unregistered ([fleet.md](../fleet.md)).
