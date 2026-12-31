# agy worker

How an agy lane runs, regardless of which chef launches it. heighliner builds the
command from [providers/agy.json](../../providers/agy.json) and runs it;
never run it by hand. This file explains the caveats. See [fleet.md](../fleet.md) for launch, logging, and waiting.

## What "agy" means here

agy means Gemini models. agy can also run Claude models from a separate quota
pool; open those only on the fallback path ([routing.md](../routing.md)),
never as an ordinary agy lane. agy quota has two pools, Gemini and Claude plus
GPT, read separately ([quota.md](../quota.md)).

## The command

```bash
cd <lane-dir> && agy -p "<brief>" \
  --model <model> --effort medium \
  --output-format json < /dev/null > <lane>.log 2>&1
```

Tested on macOS: `-p`, `--model`, `--effort` and
`--output-format json` work; the output reports thinking tokens.

- Working folder: agy has no working-folder flag. heighliner starts the
  process in the lane folder (with Herdr, `hc --cwd`). Extra folders:
  `--add-dir <dir>` (repeatable).
- `<model>` is a Gemini ID from the tier table in
  [SKILL.md](../../SKILL.md#routing). Effort levels: `low`, `medium`, `high`,
  `xhigh`, `max`.
- `--print-timeout` defaults to 0 (wait until the turn ends); heighliner's
  own waiting rules apply ([fleet.md](../fleet.md)).
- Whether `agy -p` blocks on an open stdin in the background without
  `< /dev/null` is not yet tested; heighliner closes stdin regardless.
- `--output-format json` output is buffered: the log grows only at the end,
  so a log that does not grow is not a stall ([fleet.md](../fleet.md#running-a-fleet)).

## Mode C

A mode C lane runs `agy -i "<brief>"` with the model, effort, extra-folder and
permission flags above and no output format (`interactive` in
[providers/agy.json](../../providers/agy.json)). Tested: it opens, works and
writes its report; its first-open trust question is described in
[herdr.md](../herdr.md#where-it-starts).

## Permissions

- `--mode auto` was not available on the tested account: agy printed "not
  available for this account; continuing in the default mode". In the
  default mode the lane could still write files. heighliner therefore passes
  no `--mode` flag by default.
- `--mode accept-edits`, `--mode plan`, and `--sandbox`: not yet tested. A
  read-only lock for agy is therefore not yet available: `permission:
  read-only` runs with the default mode, enforced by the brief and checked
  against a snapshot of the repo after the lane ([fleet.md](../fleet.md),
  Permissions).
- `--dangerously-skip-permissions` is never a default; ask first ([fleet.md](../fleet.md)).

## Claude models through agy (fallback only)

A Claude ID maps to the agy ID `<id>-<effort>`:
`claude-opus-5-5` at medium effort is `--model claude-opus-5-5-medium`
(tested). Effort is part of the model ID, so heighliner omits `--effort` for
these IDs ([providers/agy.json](../../providers/agy.json)).
agy does not offer `claude-opus-5-6` yet (checked 2026-12-31), so the Opus
fallback through agy stays on `claude-opus-5-5`.
The Claude and GPT models agy offers can change; check with `agy models`.

## Resuming a discussion lane

`agy -p "<follow-up>" --conversation <id>` (alias `--resume`). heighliner
reads the conversation ID from the JSON output (tested); resuming a lane is
not yet tested.

## Images

agy's built-in `image-generator` sub-agent saves images where it is told;
see [image.md](../image.md).
