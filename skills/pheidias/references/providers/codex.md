# Codex worker

How a Codex lane runs, regardless of which chef launches it. heighliner builds the
command from [providers/codex.json](../../providers/codex.json) and runs it;
never run it by hand. This file explains the choices and caveats. See [fleet.md](../fleet.md) for launch, logging, and waiting.

## The command

```bash
codex exec --skip-git-repo-check -C <lane-dir> --color never \
  -m <model> -c model_reasoning_effort=medium \
  --approve-for-me \
  -o <lanes-dir>/<lane>.last-message.md \
  "<brief>" < /dev/null > <lane>.log 2>&1
```

- `--skip-git-repo-check`: always; a lane may run outside a Git repository.
- `-C <dir>`: the lane's working root (its worktree or claimed folder).
  Extra writable folders: `--add-dir <dir>`; heighliner adds the shared git
  folder and the report folder ([fleet.md](../fleet.md#commits)).
- `--color never`: clean log for heighliner to read.
- `< /dev/null`: in the background, always. Without it `codex exec` waits on
  stdin and the lane hangs silently.
- Model and effort: `-m` and `-c model_reasoning_effort=<level>`. Pass both
  on every call; the model's own cached default may be lower than you expect.
  Levels: `low`, `medium`, `high`, `xhigh`, `max`, `ultra`. `<model>` is a
  Codex ID from the tier table in [SKILL.md](../../SKILL.md#routing).
- `-o <file>`: the last message lands in a file; the full event stream is the
  log. A read-only lane's report is saved from this file
  ([fleet.md](../fleet.md#commits)).

## Mode C

A mode C lane runs the interactive `codex -m <model> ... "<brief>"`, with the
effort, working-folder, extra-folder and permission flags above and without
`exec` or an output file (`interactive` in
[providers/codex.json](../../providers/codex.json)). Tested up to its
first-open trust question ([herdr.md](../herdr.md#where-it-starts)); a full
mode C run is not yet tested. heighliner refuses a read-only mode C lane on
Codex, as on Claude: there is no output file and the read-only sandbox
ignores extra folders, so the lane could not deliver its report. Run it as
mode B ([fleet.md](../fleet.md#commits)).

## Fast service tier is off

The fast service tier costs more quota for less wall-clock gain in background
work. heighliner never adds `-c service_tier=fast`. Use it only when the user
asks for one foreground result.

## Permissions

- **Default: `--approve-for-me`.** Writes inside the working root and routes
  approval requests through automatic review; a request can still be refused.
- **Never combine it with `--sandbox` / `-s`.** Codex rejects the pair and
  the lane exits without doing anything.
- **`--full-auto` is gone** (codex-cli 0.172 rejects it). Older notes and
  scripts that use it fail immediately.
- **Read-only lock**, when the chef wants it (verifier, a lane looking at a
  critical file): `--sandbox read-only` instead of `--approve-for-me`. It
  ignores `--add-dir`, so the lane writes no report file itself.
- `--sandbox danger-full-access` and
  `--dangerously-bypass-approvals-and-sandbox` are never a default; ask
  first ([fleet.md](../fleet.md)).
- Image generation did not need full access under `--approve-for-me` (tested
  on macOS); details in [image.md](../image.md).
- SSH and network under `--approve-for-me`: not yet tested.

## `ultra` effort

`ultra` turns on Codex's own automatic task delegation. Use it only when the
user asks for it by name. `xhigh` and `max` follow [routing.md](../routing.md).

## Attaching images: the `-i … --` trap

`-i, --image <FILE>...` is greedy: it takes every following argument as
another file, the prompt included. Codex then reads the prompt from stdin,
finds `/dev/null`, and exits with "No prompt provided via stdin".

```bash
# wrong: the prompt is swallowed as an image path
codex exec [opts] -i ref1.png -i ref2.png "prompt"
# right: end the image list with --
codex exec [opts] -i ref1.png -i ref2.png -- "prompt"
```

Always end the image list with `--` when the prompt follows.

## Resuming a discussion lane

Only a discussion lane is resumed ([fleet.md](../fleet.md)); a mechanical
one-shot is not.

```bash
codex exec --skip-git-repo-check resume <session-id> \
  -m <model> -c model_reasoning_effort=<level> -c sandbox_mode="read-only" \
  -o <lanes-dir>/<lane>.last-message.md "<follow-up>" < /dev/null
```

- heighliner passes the model, effort and permission recorded in the lane
  registry. `exec resume` takes no `--sandbox`, so the permission goes as
  `-c sandbox_mode="read-only"` (read-only lane) or `"workspace-write"`
  (default), the latter with the report folder as
  `-c sandbox_workspace_write.writable_roots=[...]`, since `exec resume` takes
  no `--add-dir` (resuming such a lane is not yet tested).
- Resume by ID, not `--last`: in a fleet the most recent session may belong
  to another lane.
- heighliner reads the session ID from the plain `session id: <id>` line in
  the header Codex prints at the start of the current turn's output, before
  the echoed prompt, so text the agent prints later is never taken; no
  `--json` is needed.
- Each resume re-reads the whole session and is expensive; see
  [fleet.md](../fleet.md#commands).

## Do not use

- `codex exec --worktree`: worktrees come from heighliner ([fleet.md](../fleet.md)).
- `2>/dev/null`: errors go to the lane log, not `/dev/null`.
