# Claude worker

How a Claude Code mode B lane runs through heighliner, regardless of which chef
launches it. A Claude chef's own sub-agents are mode A lanes, not heighliner
lanes; see [chefs/claude.md](../chefs/claude.md). heighliner builds the command from
[providers/claude.json](../../providers/claude.json) and runs it; never run it
by hand. This file explains the caveats. See [fleet.md](../fleet.md) for launch, logging, and waiting.

## The command

```bash
cd <lane-dir> && env -u ANTHROPIC_API_KEY \
  claude -p --model <model> --effort medium \
  --permission-mode auto --output-format json \
  "<brief>" < /dev/null > <lane>.log 2>&1
```

- `-p` (`--print`): one-shot; the process exits when the answer is printed.
  A long or interactive Claude agent is a mode C lane instead ([herdr.md](../herdr.md)).
- `--output-format json` output is buffered: the log grows only at the end,
  so a log that does not grow is not a stall ([fleet.md](../fleet.md#running-a-fleet)).
- Working folder: Claude has no working-folder flag; heighliner starts the
  process in the lane folder. Extra folders: `--add-dir <dir>`.
- Model and effort: `--model` and `--effort <level>`; levels `low`, `medium`,
  `high`, `xhigh`, `max`. `<model>` is a Claude ID from the tier table in
  [SKILL.md](../../SKILL.md#routing).
- `--output-format json`: one JSON result object, easy for heighliner to parse.
- Where a mode B lane starts (outside the vault, so no vault hooks load) is
  set in [herdr.md](../herdr.md).
- Whether `claude -p` blocks on an open stdin in the background without
  `< /dev/null` is not yet tested; heighliner closes stdin regardless.

## The API key is removed from the environment

If `ANTHROPIC_API_KEY` is set, Claude Code uses that key instead of the
user's signed-in plan. heighliner removes it from the lane's environment
(`env -u ANTHROPIC_API_KEY`) so the lane uses the signed-in plan, and its
quota is the one [quota.md](../quota.md) reads.

## Do not use `--bare`

`--bare` skips hooks, but it also stops reading the signed-in account: it
authenticates only with an API key, never OAuth or the keychain. With the key
removed, the lane cannot sign in. A clean start comes from where the lane
starts, not from `--bare`.

## Permissions

- Default: `--permission-mode auto`, as for sub-agents ([fleet.md](../fleet.md)).
  How auto mode behaves in a headless `-p` run when a request is refused: not
  yet tested.
- Read-only lock, when the chef wants it: `--permission-mode plan`. Tested
  in a real run: plan mode writes no file, so heighliner saves the report
  from the JSON `result` ([fleet.md](../fleet.md#commits)).
- `--dangerously-skip-permissions` and `--permission-mode bypassPermissions`
  are never a default; ask first.

## Mode C

A mode C lane runs `claude --model <model> --effort <level> "<brief>"`, with
the extra-folder and permission flags above and without `-p` or an output
format (`interactive` in [providers/claude.json](../../providers/claude.json)).
On its first open it may ask whether to trust the `--add-dir` repo
([herdr.md](../herdr.md#where-it-starts)). A read-only mode C lane is
refused, since plan mode writes no report there; run it as mode B
([fleet.md](../fleet.md#commits)).

## Resuming a discussion lane

`claude -p --resume <session-id> "<follow-up>"`. heighliner reads the session
ID from the `--output-format json` result; resuming a lane is not yet tested.

## Do not use

- `claude -w`: worktrees come from heighliner ([fleet.md](../fleet.md)).
- `--bare` (above).
