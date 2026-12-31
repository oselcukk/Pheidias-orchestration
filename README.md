# Pheidias

Pheidias is a multi-agent orchestration skill. A main session, the chef,
plans the work, splits it into bounded pieces, routes each piece to a lane
and checks the results. Lanes do the work: sub-agents of the chef, one-shot
runs on another provider's CLI, or long interactive sessions in Herdr.

- Providers (who runs a lane): Claude, Codex, agy (Gemini) and opencode.
- Chefs (who orchestrates): Claude Code, Codex, agy and Hermes.

Each piece of work is matched to a class; the class gives a role and a
provider-neutral tier and effort level, and a tier mapping turns that into a
model for each provider. Briefs state what a lane may write (OWNS) and what it
must not touch. Results pass gates according to risk. The full policy is in
[skills/pheidias/SKILL.md](skills/pheidias/SKILL.md).

## What it is not

- Not an agent framework or a runtime. It is a set of Markdown instructions,
  read by the agent tools you already use, plus a few small Python scripts.
- Not a model provider. You need your own subscriptions or accounts for each
  provider you want to use.
- Not a security boundary. The guard hook and the launch checks are brakes
  against mistakes; they do not sandbox agents.
- Not a memory system. It can record jobs in a notes folder, but it does not
  depend on one.

## Install

Pheidias installs into a vault: the shared notes folder that holds your rules,
memory and job folders. The vault folder must already exist.

```sh
git clone https://github.com/oselcukk/Pheidias-orchestration.git
cd Pheidias-orchestration
python3 install.py --vault <path>
```

The installer:

- places the single copy of the skill at `<vault>/.agents/skills/pheidias`
  (and `limit` beside it), with a relative link from
  `<vault>/.claude/skills/pheidias`;
- links heighliner as `~/.local/bin/heighliner`;
- writes the role files for Claude Code and the guard hook entry in the
  vault's `.claude/settings.json`;
- keeps a manifest, so running it again updates the installed copy and it can
  also remove it;
- never replaces or deletes a skill, agent or file it did not install (it
  warns instead; on an upgrade, a file you made at a path the new release
  ships is kept and that skill is not updated) and never touches
  `PHEIDIAS.local.md`.

Exit code: 0 when done, warnings included (read them); 1 when an error
stopped part of the install; 2 for an invalid invocation, such as an unknown
option or a `--vault` that is not an existing folder. Files it edits
(settings.json, config.toml, .gitignore) keep their symlinks, permissions and
UTF-8 text.

Installed copies are not committed to git; each machine runs its own install.
There is one install per machine: `~/.local/bin/heighliner` can link to only
one vault, and an install into a second vault warns and leaves the link as it
is. See `python3 install.py --help` for all options.

## Local layer

The open skill holds the defaults. Your own choices go in `PHEIDIAS.local.md`
at the root of the vault: installed providers and plans, routing overrides,
added classes, thresholds, habits and machine settings. Each line overrides
only the matching line of the skill.

Start from the example, with `python3 install.py --vault <path> --create-local`
or by copying it:

```sh
cp <vault>/.agents/skills/pheidias/templates/PHEIDIAS.local.example.md <vault>/PHEIDIAS.local.md
```

The skill looks for the local layer in the vault that holds the installed
skill, then in `$PHEIDIAS_VAULT`. It never reads one from the current
directory or from a repository you are working in. See
[the example](skills/pheidias/templates/PHEIDIAS.local.example.md).

## Layout

```text
install.py                      install, update, remove
skills/
  pheidias/
    SKILL.md                    core policy: hard rules, tiers, classes, flow
    references/                 routing, briefs, fleet, herdr, verify, quota,
                                memory, image, machines
      chefs/                    claude, codex, agy, hermes
      providers/                claude, codex, agy, opencode (prose)
    providers/                  provider command files (JSON)
    roles/                      six role definitions
    scripts/                    heighliner and the guard hook
    templates/                  PHEIDIAS.local.example.md
  limit/                        usage windows for Claude, Codex and agy
tests/                          unit tests
```

## Roles

There are six roles: worker, verifier, scout, adversary, peer and researcher.
A role is a behavior contract only. It names no model and carries no
defaults; the model and effort come from the class table and the lane record.

Each role is written once, in [skills/pheidias/roles/](skills/pheidias/roles/).
`install.py` converts them to each tool's own format; for Claude Code that is
`.claude/agents/pheidias-<role>.md`. Where a tool has no role format, the role
text is added to the brief. heighliner reads the role files directly.

## heighliner

heighliner is the launcher for mode B (one-shot) and mode C (Herdr) lanes. It
is a single Python file using only the standard library. It launches a lane
from a lane record, checks the provider and the OWNS boundary, records the
lane under the job folder, and offers `check`, `ls`, `wait`, `resume`,
`clean` and `adopt`. See [fleet.md](skills/pheidias/references/fleet.md).

Mode C needs Herdr: herdr-core, whose CLI is `hc` (Apache-2.0, as reported by
`hc --licenses`). It is a separate tool and is not included here. Without it,
or when the chef runs outside it (such as in the Claude desktop app), mode B
lanes run as background processes. See
[herdr.md](skills/pheidias/references/herdr.md).

## Status

Version 0.2.0. Parts are documented but not yet tested, and are marked so in
the files. In short:

- the Gemini (agy) column of the tier mapping;
- the Codex and agy chef adapters (their sub-agent tools);
- opencode as a provider, as a whole;
- some provider details, such as resuming a Claude lane by session ID;
- folder trust at install, `/compact` in a mode C lane, and the machine settings block of the local layer.

Model names change often. Check the tier mapping in
[SKILL.md](skills/pheidias/SKILL.md) against your providers before use.

## Requirements

- Python 3.10 or later, standard library only.
- macOS or Linux. Windows is not supported.
- git, and the CLI of each provider you use.
- Optional: Herdr (`hc`) for mode C lanes; CodexBar for live readings in the
  `limit` skill.

## License and attribution

MIT, see [LICENSE](LICENSE). Some parts are derived from
[Avenox skills](https://github.com/avenoxai/avenoxskills) (MIT); see
[NOTICE](NOTICE) for the list and the upstream copyright line.
