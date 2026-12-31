# Changelog

All notable changes to this project are recorded here. Versions follow
[Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-31

### Changed

- Lanes follow the chef. A mode B lane opens in a Herdr terminal only when the
  chef itself runs in Herdr; from the Claude desktop app or a plain terminal it
  runs as a background process, even if `hc` is installed. Remote lanes still
  run in the remote machine's Herdr.
- A mode C lane from a chef outside Herdr is refused unless `--runner herdr` is
  given.

### Added

- `heighliner launch --runner herdr|background` overrides the choice for one
  local lane.

## [0.1.1] - 2026-12-31

### Changed

- The standard Claude tier is now `claude-opus-5-6`. The Opus fallback through
  agy stays on `claude-opus-5-5`, which is what agy offers.

## [0.1.0] - 2026-12-01

First release.

### Added

- `pheidias` skill: core policy (`SKILL.md`) with tier mapping and class table,
  references (routing, briefs, fleet, Herdr, verification, quota, memory,
  images, machines), provider files for Claude, Codex, agy and opencode, and
  chef adapters for Claude Code, Codex, agy and Hermes.
- Six roles: worker, verifier, scout, adversary, peer, researcher.
- Local layer template: `PHEIDIAS.local.example.md`.
- heighliner, the launcher for mode B and mode C lanes, with `launch`,
  `check`, `resume`, `ls`, `wait`, `clean` and `adopt`:
  - lanes open under the chef's Herdr terminal; a mode B terminal closes when
    its process ends, a mode C terminal stays until the chef closes it, and
    `clean` closes a finished one; without Herdr, mode B lanes run as
    background processes;
  - the lane prompt is the role text, a lane marker (the report's absolute
    path on the lane's machine, OWNS, DO-NOT-TOUCH and whether sub-agents are
    allowed) and the brief; `sub_agents: true` is refused on a provider that
    cannot open them;
  - the report folder and, for a lane that may write, the parts of the shared
    git folder a commit needs are attached with `--add-dir`; a read-only Codex
    or Claude mode B lane's report is saved from its last message, and a
    read-only mode C lane on them is refused;
  - `permission: read-only` on a provider without a read-only lock (agy,
    opencode) runs with a READ-ONLY prompt line and a snapshot of the repo;
    if the repo changed during the lane, `wait` reports `done` with a warning;
  - `resume` continues a discussion lane with the recorded session, model,
    effort and permission, sets the previous turn's report aside and takes a
    new read-only snapshot;
  - `wait --job` also counts lanes that failed in an earlier wait;
  - the pre-check counts a login as checked only from a live quota reading,
    shows the age of a cached reading, binds a model's own window only to
    that model, and `check --mode C` fails a provider without an interactive
    command;
  - mode C lanes report stalled (4) and awaiting permission (5) from Herdr's
    status;
  - a mode C lane on a provider other than the chef's, or on any provider
    when the chef's is unknown (`--chef-provider`,
    `$PHEIDIAS_CHEF_PROVIDER` or the chef CLI's environment), or a mode B
    lane inside the vault, needs the user's approval (`--confirm-vault`); a
    job name used in two projects needs `--project`;
  - remote lanes run through `hc --on`, create their folders on the remote
    machine and copy the report back, retried on every `wait` if it fails;
    `check --machine` measures that machine;
  - sleep inhibition while lanes run (`caffeinate` on macOS, idle-only
    `systemd-inhibit` on Linux), asked once per job.
- Guard hook for Claude Code that refuses a direct `hc run` agent launch or a
  bare provider CLI call and shows the matching `heighliner` command.
- `limit` skill: Claude, Codex and agy usage windows.
- `install.py`: install, update and remove in a vault.
- Tests and CI for macOS and Linux.
