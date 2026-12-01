# Machines: work across more than one machine

How a job runs when lanes or development span machines. Launching, branches
and merging are in [fleet.md](fleet.md); long remote Herdr lanes in
[herdr.md](herdr.md).

## Paths

Each remote machine's vault root and repo root are mapped in the local layer
(`PHEIDIAS.local.md`, `machines.<name>.vault` and `.repos`, under the name
Herdr uses for `--on`), not here; the chef's machine is `local`. For `hc run --on <machine>`, always pass the
path explicitly; never rely on the remote machine's current directory.
A leading `~` in those paths means the remote machine's home.

## Remote lanes

- Send the task to the remote machine with `hc file write --on`; bring the
  report back with `hc file read --on`. For a heighliner lane
  this is automatic: it creates the job's `lanes/` and `reports/` folders on
  the remote machine before launch and, when the lane ends, copies the report
  into the job's local `reports/` (`report_local` in the lane registry); a
  copy that fails is retried on every later `wait` until it succeeds. Its
  pre-check, `check --machine <name>` included, measures the provider and
  quota on that machine ([fleet.md](fleet.md#pre-check)).
- git is the lasting record of the work.
- One writer per file: write to any given file from one machine only.
- Push, fetch, and merge: [fleet.md](fleet.md#merging).
- heighliner reaches a remote machine only through `hc --on`, never over its
  own SSH connection, so there is no SSH connection cap to set.

## Developing one repo on two machines

A git project may be developed on two machines; both hold clones of the same
remote repo.

- **Code location.** Each machine keeps its own clone at the path the local
  layer maps. Code does not go into the vault ([herdr.md](herdr.md)).
- **Branches.** An agent running on a machine other than the chef's works on
  its own branch and never writes directly to the main branch; only the chef
  merges (or approves a merge). Branch names follow
  [fleet.md](fleet.md#layout-and-names).
- **Handover.** Before work moves between machines, commit and push; the machine
  taking over pulls first. A lane pushes its own branch as in
  [fleet.md](fleet.md#merging), so no uncommitted work is stranded on one
  machine. Before resuming on the
  chef's machine, run `git fetch` and check the other machine's branch.
- **Environment.** Pin dependencies in lock files. Virtual environments and
  package folders are installed per machine and kept out of git. Commands
  that differ between macOS and Linux (`sed`, `open`, path separators) are
  written for both in scripts.
- **Outside git.** Secrets and `.env` files are placed on each machine
  separately, never in the vault or in git. Large data and model files live
  on cloud storage or the machine's own disk, with their paths in a settings
  file.
- **Single chain of command.** The user gives instructions through one chef,
  which tracks the work and push/pull state on both machines (or delegates
  tracking to a lane).
- **Parallel work.** Both machines may work simultaneously on different branches,
  never on the same branch at the same time. If a conflict occurs,
  the agent must not resolve it with `reset` or `checkout`; it stops and
  reports.
