Local layer for the Pheidias skill
Schema version: 1

Copy this file to the root of your vault as `PHEIDIAS.local.md`; its links
point to the installed skill under `.agents/skills/pheidias/`. It holds only
overrides and additions: each line overrides the matching line in the open
skill, and anything omitted defaults to [SKILL.md](.agents/skills/pheidias/SKILL.md) and its
references. Keep the schema version line as is (see
[fleet.md](.agents/skills/pheidias/references/fleet.md) for versioning). Delete any section you do not need;
the values below are placeholders, not recommendations.

## Installed providers and plan

One line. Columns for uninstalled providers are skipped.

- Installed: Claude (<plan>); Codex (<plan>); agy (<account>, plan unknown); opencode not installed.

## Routing overrides

One line per change, in the form `row · column: model · effort`. `row` is a
class number from the class table in [SKILL.md](.agents/skills/pheidias/SKILL.md#routing); `column`
is a provider column (Claude, Codex, Gemini) or `any` for every column. Any row
you omit keeps its default.

- `4 · Claude: <model> · medium`
- `12 · any: <model> · medium`

## Added classes

A new class gets the next free number and the same columns as the class table.

| # | Class | Role | Tier · effort | Risk |
|---|---|---|---|---|
| 14 | <your class> | worker | standard · medium | medium |

## Model use

Limits on top-tier sub-agents, free-model-only providers and similar personal
choices go here as plain sentences, for example:

- Top-tier sub-agents only on heavy work (class 9; classes 8 and 10 with a stated reason).
- opencode, if used: free models only.

## Thresholds and switches

Leave a line out to keep the default.

- Quota threshold: <percent> (default in [quota.md](.agents/skills/pheidias/references/quota.md)).
- Binding quota window: <provider window, e.g. a weekly window>.
- Paid image fallback with an API key: off | on request (default: on explicit request; [image.md](.agents/skills/pheidias/references/image.md)).

## Habits

Personal working habits the chef should follow, for example:

- How finished results are opened (which app for which file type).
- Which deletions or moves require confirmation first.
- Modes you want to avoid for a given type of work.

## Memory system

If a memory system is present, its specifics go here: who writes the session
record, and how session records or logs are named. The open skill stays independent of it.

## Rules kept outside the open skill

List personal or project-level gates and roles (for example, a domain-specific gate)
here; keep project-only rules in that project's notes.

## Reasons

Brief notes on the incidents behind your personal rules, one line each, so a future reader
knows why a rule exists: `<date> <project>: <what happened> (<rule it led to>)`.

## Machine settings

heighliner reads only this block (not yet tested). Keep the heading and the
`json` fence; the rest of the file is free prose. `vault` and `repos` are the
vault root and the folder that holds code checkouts on each remote machine
(see [machines.md](.agents/skills/pheidias/references/machines.md)). List only remote machines, each under the
name Herdr uses for `hc --on`, for example
`"server": {"vault": "~/notes", "repos": "~/code"}`; the chef's own machine is
`local` and needs no entry. `worktree_setup` is a list of command
strings run in each new worktree that needs them (for example copying an
untracked `.env`; see [fleet.md](.agents/skills/pheidias/references/fleet.md) for how secrets are
handled); `keep_awake` keeps the machine awake during lanes: `always`, `ask`
or `never` (default: ask once per job; `always` and `never` override
heighliner's `--keep-awake`, with a warning); `delete_merged_remote_branches`
(`true` or `false`, default `false`) waives the confirmation before deleting
merged lane branches on the remote ([fleet.md](.agents/skills/pheidias/references/fleet.md#merging)).
No secrets here.

```json
{
  "machines": {},
  "worktree_setup": [],
  "keep_awake": "ask",
  "delete_merged_remote_branches": false
}
```

## Hermes

Only a Hermes chef applies this section; every other chef skips it. Slot names
come from [chefs/hermes.md](.agents/skills/pheidias/references/chefs/hermes.md).

- Main and cron: `<model>`; review: `<model>`; sub-agents and helpers: `<model>`; image reading: `<model>`.
- Heavy work: switch the model at session start to `<model>`.
- Approvals: <channel>, timeout <minutes>.
- Tool threshold: <number> (default in [chefs/hermes.md](.agents/skills/pheidias/references/chefs/hermes.md)).
