# Herdr lanes

Herdr runs programs and agents in persistent terminals; its CLI is `hc`.
Here, Herdr refers to the agent-aware workspace behind `hc` (herdr-core), not the
older terminal multiplexer of the same name. Users can attach to a terminal,
read it, and take it over. Pheidias uses it for two modes
([fleet.md](fleet.md)): a mode B lane runs in a Herdr terminal when the
chef itself does, and a mode C lane always does. This file covers mode C and the `hc` rules shared by both.
See [fleet.md](fleet.md) for lane records, states, permissions, worktrees,
questions, and closing, and [machines.md](machines.md) for work across machines.

## When to open a mode C lane

Normal use does not change: work runs through the chef's own sub-agents. Open
a mode C lane only when the user asks for one, or when the work needs an agent
from another provider.

Mode C suits a long job, a job on a remote machine, or a job someone wants to
watch and steer. A short task that only needs an answer back stays a mode A
or a mode B lane.

## Depth

Only the chef opens mode B and mode C lanes. A mode C lane never opens
another mode B or mode C lane. Whether it may open its own sub-agents is
written in its brief, yes or no; there is no default.

A mode C lane handles its own building, checking, and fixing using its own sub-agents
when its brief allows them; it never opens a new mode C lane for any of this.

## Launch through heighliner, never `hc run`

Three brakes discourage manual or untracked launches; they remind, and none is a guarantee:

1. Lanes are opened with `heighliner launch`, not with `hc run`. heighliner
   records the lane, checks ownership, and starts the terminal
   ([fleet.md](fleet.md)).
2. Under a Claude chef, a hook refuses a direct `hc run` agent launch and
   shows the heighliner command instead; it is a brake, not a security
   boundary ([chefs/claude.md](chefs/claude.md)).
3. The checklist below, which acts as a final check but is not a guarantee on its
   own.

heighliner starts a mode C lane with the provider's interactive command (the
`interactive` entry of its JSON in [providers/](providers/)): Claude, Codex and
agy have one; opencode has none, so heighliner refuses a mode C lane on it.
The agent CLI is the terminal's foreground program, so Herdr recognizes the
agent and `hc get` reports its status (working, blocked on a question, done).
The Herdr terminal is the lane's log.

**Before opening a mode C lane:**

- The user asked for it, or the work needs another provider.
- You are the chef, not a lane.
- The lane record is complete ([fleet.md](fleet.md#lane-record)).
- The brief carries the mode C addition ([briefs.md](briefs.md)).
- Where it starts: the vault or outside it (next section).
- On a remote machine or for a long run: `--outlive-parent` (below).

## Where it starts

A mode C lane starts in the vault, so it can read the rules, memory, and job
folder as data. A mode B lane on Claude starts cleanly outside the vault with no
hooks, just like a sub-agent. Starting a lane on a provider other than the
chef's in the vault opens the whole vault to that provider: ask the user
first. heighliner refuses such a mode C lane without `--confirm-vault`; when
it cannot tell the chef's provider ([fleet.md](fleet.md#commands)), it
refuses every mode C lane without it. A mode B lane whose repo is inside the
vault also needs it. The chef rule: on that refusal, ask the user, and pass
`--confirm-vault` only after the user approves this lane. A chef whose
provider heighliner cannot detect (an agy or Hermes chef) names it with
`--chef-provider` or `$PHEIDIAS_CHEF_PROVIDER` instead of confirming by
habit.

A lane running a large job starts in the vault and attaches the code repo with
`--add-dir`; the code stays outside the vault. One-shot work does not need
this. See [providers/](providers/) for which providers support `--add-dir` and how
others receive their working directory.

Folder trust: at install, with the user's consent, `install.py` writes
`~/.pheidias/worktrees` once into the trust settings of Codex and agy, so lanes
in worktrees do not stop at a trust dialog. Claude needs no entry. Not yet
tested. The vault is not added, so a mode C lane asks a trust question on its
first open: Codex and agy about the vault, Claude about the repo it receives
with `--add-dir`. Only the user answers it; tell them before launching. Codex
and Claude wait at the question and Herdr shows no status for them meanwhile
(`heighliner wait` reports a stall, exit 4, after `--stall-after`); agy shows
as blocked (exit 5) yet already starts the task while the question is on
screen.

## Roles

Each role has a single definition in [roles/](../roles/), which heighliner reads
directly. A role contains only its fixed instructions and carries no defaults. Variable settings (model, effort,
machine, worktree, permission, setup) live in the lane record, not in the role. Any one-off override for
a single job goes in the task text.

A lane's prompt is the role text, a `[Pheidias lane]` marker, and the brief.
heighliner makes the role's skill paths (`references/...`) absolute on the
lane's machine, since a lane does not start in the skill folder, and the
marker names the absolute path, on the lane's machine, where the report goes.

## The `hc` rules

heighliner runs these for you; they are documented here so you can understand what
runs and interact with a live agent.

- Always run `hc run` with `--bg`. Without `--bg`, the
  agent's entire screen streams into the caller's output. heighliner then
  follows the lane by polling `hc get`; `hc wait` is for a chef waiting by hand.
- Lane names: 1 to 32 characters of `a-z 0-9 - _`, unique among live
  terminals.
- `--on <machine>` runs it on another machine; `--cwd` sets its folder
  (always given explicitly with `--on`; [machines.md](machines.md#paths)).
- Placement: a lane's terminal opens under the terminal that ran heighliner
  (its Herdr parent is the chef), so it shows under the chef; there is no
  separate tab. When each terminal closes: [fleet.md](fleet.md#cleanup).
- `--outlive-parent`: by default a terminal ends when the program that started
  it ends. heighliner passes this flag for every mode C lane and every remote
  lane, and the report is also written to
  a file in the vault, so the result survives the chef closing.

Talking to a live agent:

| Command | Use |
|---|---|
| `hc wait <lane>` | for a chef waiting by hand, until it stops working; a timeout is a check-in, not a failure: run stall detection, then wait again; stall detection needs no time limit, and a passed time limit only alerts the chef |
| `hc wait --children any` / `all` | the next child's news / until none is working |
| `hc send <lane> "<text>"` | a short message or a follow-up turn; add `--wait` to wait for that turn |
| `hc ls` | live terminals; `heighliner ls` adds the lane registry ([fleet.md](fleet.md)) |
| `hc read <lane>` | its screen and history, after a wait |
| `hc file read` / `write --on <machine>` | move a task or report to and from a machine ([machines.md](machines.md)) |

Wait through `heighliner wait`, or by hand with `hc wait`; never sleep or
write your own polling loop. What a wait must also report (errors, a dead
process, a stall): [fleet.md](fleet.md#running-a-fleet).

## A mode C lane's life

Its brief, its questions to `questions.md` and its closing:
[briefs.md](briefs.md) and [fleet.md](fleet.md); the session record belongs to the chef
([memory.md](memory.md)).

**It lives until the job ends.** Do not close and replace it on
compaction. It keeps its own ledger, `lanes/<lane>.ledger.md` in the job
folder (the job's `ledger.md` belongs to the chef), and reads it after every
compaction. Hand the work off to a new mode C lane (starting from the ledger)
only if it degrades — repeating the same mistake, drifting from the task, or
contradicting its own decisions.

**Compaction.** A mode C lane starts with its default context; no early
threshold is set. While the same job continues, the chef decides when to compact: first
use `hc send` to have it update its ledger, then send `/compact` (whether
every provider accepts this is not yet tested). For a different job, open a new
lane instead.

## Without Herdr

If Herdr is not installed, or the chef does not run in it (for example in the
Claude desktop app; [fleet.md](fleet.md#modes), Where lanes run), a mode B lane
runs as a background process with `.log`, `.pid` and `.exit` files beside it.
Mode C needs Herdr: from a chef outside it, heighliner refuses unless the user
asked for a Herdr terminal (`--runner herdr`).
Questions then reach the chef only through `questions.md`
([fleet.md](fleet.md#questions)).
