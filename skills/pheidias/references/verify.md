# Verification and gates

"Done" is a claim ([SKILL.md](../SKILL.md), rule 8). This file specifies which gates
a result must pass based on risk, and how fixes are checked.

## Gates

- **Acceptance check.** An executable check: tests, a build, a count, or a link
  check. The chef runs it. Full output goes to a file; the chef reads the exit
  code and the last lines. After a merge, it includes one end-to-end run with
  the real modules, not stubs.
- **Verifier** ([roles/verifier.md](../roles/verifier.md)). Tests the
  acceptance criteria from scratch on a clean copy. It is worth its cost when
  no executable check exists (notes, documents), or when the tests are the
  worker's own or pass against fake dependencies. For code, it also reviews the
  diff.
- **Adversary** ([roles/adversary.md](../roles/adversary.md)). Tries to break
  the work. Its brief must include a scope statement (the public interface and
  documented use; anything outside is "exotic" and goes on a separate list)
  and a cap on the number of findings. When the work needs a specialist, use
  an adversary with a domain brief at the top tier; it is not a separate gate.
- **Diff reading.** A separate agent from the verifier (class 8), used at high risk only; at
  medium risk, the verifier reads the diff. Chef-specific tools are listed in the
  chef adapter (e.g., [chefs/claude.md](chefs/claude.md)); a chef without one
  (Codex, agy) runs diff reading as a separate agent.
- **Pre-gate.** For irreversible work (publishing, deletion, server changes),
  review the plan or the commands, or do a dry run, *before* executing. A gate
  after the fact is useless here.

Gate agents get their tier from classes 7 and 8 of the class table in
[SKILL.md](../SKILL.md).

## Risk and gates

Risk is reversibility plus blast radius. "Before merge" is a point in time,
not a risk level.

| Risk | Examples (the class sets the risk) | Gates |
|---|---|---|
| low | reading, scanning, reports, small reversible changes | acceptance check (plus a sample if needed) |
| medium | code changes, writes to the shared vault | acceptance check + one verifier |
| high | irreversible, publishing, wide impact, mathematical correctness | pre-gate (if needed) + acceptance check + verifier + adversary + diff reading |

At high risk, at least one agent gate runs on another provider, if one is
installed.

The default risk comes from the class (the Risk column of the class table).
Ask the user only at high risk, and when raising a level above the default.

## Flow

1. Each lane runs its own acceptance check in its own worktree.
2. Lanes merge into the merge branch ([fleet.md](fleet.md)). A round is a
   merge point: agent gates run once there before the work goes to the main
   branch. Do not leave a lane that others depend on for last.
3. Gates run in a disposable, separate worktree of the code repository, so a
   probe or a gate's own output cannot overwrite a lane's work. Never in the
   vault (hard rule 9 in [SKILL.md](../SKILL.md#the-hard-rules)): for work in
   the vault, the gate runs in the same vault, read-only, without a worktree.
4. Do not open any agent gate while the acceptance check is failing. At high risk,
   run the agent gates in parallel in one wave; the chef deduplicates the
   findings.

By mode:

- **Mode B lane.** At low risk, its result passes the
  acceptance check only. A gate that must run on another provider is itself a
  read-only mode B lane. For a provider without a read-only lock (agy),
  heighliner adds the READ-ONLY line and checks the tree after the lane
  ([fleet.md](fleet.md), Permissions).
- **Mode C lane** ([herdr.md](herdr.md)). The agent's own internal check,
  with evidence in its report (command plus output), counts as the verifier.
  The chef reruns the acceptance check; at high risk, the chef adds the
  adversary and diff reading.

Splitting and duplication:

- **Split verification by topic.** Send unrelated claims to separate agents with
  separate outputs, each using a model suited to its group.
- **Assigning the same task to two agents** is reserved for work with no executable
  criterion, and only with the user's approval. The default defense against blind
  spots is a gate on another provider plus an adversary.

## Fixes and limits

- **After a fix, do not rerun the full gate set from the start.** Run the
  acceptance check, reproduce the finding (the reproduction becomes a
  regression test), and read the diff of the fix.
- **A fix is accepted** when its test is red at the base commit and green on
  the fix. This is the chef's acceptance check, not a separate agent.
- **A finding is not a bug until it is reproduced.** Do not say "fixed" before
  the diagnosis is certain.
- **One counter.** This is the only definition; other files link here. At
  most two rounds in total per piece of work (the original lane and its fix
  lanes count together): one fresh retry ([fleet.md](fleet.md)) and
  one gate fix round. After that, the user decides.
- **An error-class list** (the kinds of mistake a project keeps making) is an
  optional add-on for long projects.

## Flaws already in the base

Do not patch in this round a flaw found by a gate if it already exists at the base commit;
record it for its owner instead. Stricter project rules for such records
belong in the local layer.
