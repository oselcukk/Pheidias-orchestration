# Memory and job folders

Open this when a job starts in the vault, when a report comes back, and when a
job closes.

## With or without a memory system

Pheidias does not require a memory system. If one is present, use it: its session
record, search, and note conventions take precedence over the plain layout
below. Otherwise, the ledger and reports are plain Markdown files
in the job folder below, under the vault root (on a remote machine,
`machines.<name>.vault` in the local layer). If there is no local layer, ask
the user once where the vault is.

## Large jobs run in the vault

Run a large job from the vault, not from the code repository: rules,
memory, and job folders live in the vault, and code repositories are simply attached to
the agent. See [herdr.md](herdr.md) for how this works in a mode C lane.
One-shot tasks do not need this.

## The job folder

Each job gets its own folder in the vault:

```
<project>/jobs/<job>/
  ledger.md            the job's decisions, open items and merge items
  questions.md         lane questions, see fleet.md
  lanes/<lane>.json    lane registry, written by heighliner
  lanes/<lane>.state.json   lane state, written by heighliner
  lanes/<lane>.ledger.md    a mode C lane's own ledger, written by that lane
  reports/<lane>.md    one report per lane
```

- If the project folder does not exist, the chef creates it when the job
  starts.
- The job folder never goes into a code repository.
- When the job ends, the chef writes the result into the project note and
  moves the job folder to `<project>/jobs/_archive/<job>/`. This move needs
  no approval; the chef reports it in one line.

Lanes that keep their own ledger are described in [herdr.md](herdr.md). The
`questions.md` format and the lane registry fields are in [fleet.md](fleet.md).

## Writing reports

Write reports to a temporary dot-prefixed filename
(`reports/.<lane>.md`) first, and rename to the final name only when complete. A
reader that sees `reports/<lane>.md` can assume it is finished; a dot-prefixed file
is still in progress.

## Everything ends up in the vault

Nothing stays outside the vault. Any report or result left by a lane in a temporary folder,
terminal log, or another tool's output directory must be processed by the chef into
the vault — into the job folder, the project note, or the memory system.

## The session record

Only the chef writes the session record (for example, a session card in the
memory system). A lane never writes it; its own record is its report and, in
mode C, its ledger ([briefs.md](briefs.md)).

1. The chef reads each lane report and processes it.
2. The chef writes a single session record and links it to the job ledger
   and to the reports it drew on.
3. A job does not close while a lane report is still unprocessed. If the
   chef that launched the lane has ended, the next chef session processes the
   report before anything else on that job.
