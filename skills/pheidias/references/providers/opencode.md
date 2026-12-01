# opencode worker

Open an opencode lane only when the user asks for opencode by name. Not yet
tested as a lane; the flags below come from `opencode run --help` (1.19.6).
heighliner builds the command from
[providers/opencode.json](../../providers/opencode.json) and runs it; never
run it by hand.

## The command

```bash
opencode run --dir <lane-dir> -m <provider>/<model> --variant medium \
  --format json "<brief>" < /dev/null > <lane>.log 2>&1
```

- `opencode run` is the one-shot form; plain `opencode` opens the TUI.
- Working folder: `--dir <dir>`. There is no `--add-dir`; a lane that needs
  a second folder cannot get one through a flag.
- Model: `-m provider/model`; list them with `opencode models`.
- Effort: `--variant`, whose values depend on the provider.
- Output: `--format json` prints raw JSON events.
- Mode C: opencode has no interactive command in its JSON (`interactive` is
  null), so heighliner refuses a mode C lane on it.

## Permissions

`--auto` approves every request not explicitly denied; opencode itself marks
it as dangerous. It is never the default; ask first ([fleet.md](../fleet.md)). How
a headless run behaves without `--auto` when a tool requires approval is not yet
tested.

## Not yet tested

Everything in this file: lane run, stdin, output parsing, resume
(`--session <id>`), and quota reading (none is wired up).
