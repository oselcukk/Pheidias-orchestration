# Fleet: lanes, heighliner, worktrees

How lanes run, how they are launched and tracked, how parallel writers share a
repo, and how a job is merged and cleaned up. Gates and fix rounds are in
[verify.md](verify.md); Herdr mechanics in [herdr.md](herdr.md); provider
flags in [providers/](providers/); work across machines in
[machines.md](machines.md).

## One skill, any provider

There is one `pheidias` skill for every provider and every chef; no provider
gets its own fleet skill. A fleet is provider-neutral and may mix providers.

There are two kinds of adapters. A provider adapter ([providers/](providers/)) defines
how to run one provider, regardless of which chef calls it. A chef adapter
([chefs/](chefs/)) defines how that chef starts background work, waits,
and opens its own sub-agents. No file is written per chef–provider pair.

## Modes

- **Mode A: a sub-agent of the chef.** No lane registry.
- **Mode B: a one-shot lane**, usually on another provider. Treat it like a
  batch program: it is not steered and has no second round; any fix goes to a fresh lane.
- **Mode C: a long interactive lane in Herdr**, for long work, work on
  another machine, or work someone will watch ([herdr.md](herdr.md)).

Agree on the mode with the user at the start (SKILL.md, Flow).

**Where lanes run.** Lanes follow the chef; heighliner decides, the chef does
not have to:

| Chef runs in | Local mode B lane | Mode C lane | Remote lane |
|---|---|---|---|
| a Herdr terminal | a Herdr terminal | a Herdr terminal | the remote machine's Herdr |
| anything else (the Claude desktop app, a plain terminal, an IDE) | a background process | refused | the remote machine's Herdr |

heighliner knows it is in Herdr by `HC_TERMINAL_ID`; an installed `hc` alone
does not count, and `CLAUDE_CODE_ENTRYPOINT=claude-desktop` always means the
desktop app. Everything except watching and steering is the same in both:
other providers, parallel lanes, worktrees, quota, reports, `wait`, `resume`.
Outside Herdr, do long work on another provider as mode B lanes, split into
bounded pieces. `launch --runner herdr` or `--runner background` overrides the
choice for one local lane, only when the user asks for it.

**Discussion lane (mode B exception).** A discussion lane is a mode B lane
with `role: "peer"`, asked for an opinion, an idea, or feedback. Continue its
session with `heighliner resume`
(Commands below), which reads the session ID from the lane registry. Treat it as a
peer: discuss, and verify anything you are unsure of. Never resume a mechanical one-shot lane.

**Fresh agents.** Every job, and every fix round, gets a fresh agent. A
crashed mode A sub-agent may be resumed; a crashed mode B lane gets one fresh
retry instead (States below). The exceptions are the discussion lane above
and the long-lived mode C lane ([herdr.md](herdr.md)).

An agent that is only waiting on a long run files its closing report and stops
rather than growing its context while idle.

## heighliner

heighliner is the only way to start mode B and mode C lanes: one Python 3
file, standard library only, data in JSON, called by name from `PATH`.
`install.py` links it as `~/.local/bin/heighliner`; where that folder is not
on `PATH`, run `python3 <vault>/.agents/skills/pheidias/scripts/heighliner.py`.
`heighliner` in this skill means either form.

### Lane record

Every mode B and mode C lane is launched from a lane record, with
`heighliner launch <lane-record>` (Commands below).

| Field | Required | Notes |
|---|---|---|
| name | yes | the lane name (rules in [herdr.md](herdr.md#the-hc-rules)) |
| job | yes | the job folder the lane belongs to |
| project | yes | the project the job belongs to, as a path relative to the vault root, without `..` |
| repo | yes | the code repo the lane works in |
| mode | yes | `B` or `C` |
| role | yes | one of the six roles ([roles/](../roles/)) |
| class | yes | the class number from the class table in SKILL.md |
| provider | yes | from the class table and tier mapping in SKILL.md |
| model | yes | written by the chef from the tier mapping in SKILL.md |
| effort | yes | written by the chef from the class table in SKILL.md |
| machine | yes | local, or a remote one ([machines.md](machines.md)) |
| worktree | yes | true or false (Worktrees below) |
| permission | yes | `auto`, `read-only` or `bypass` (Permissions below) |
| owns | yes | OWNS: paths in the repo, as a list; `[]` only on a read-only lane |
| do_not_touch | yes | DO-NOT-TOUCH, as a list; not empty |
| sub_agents | yes | true or false: whether the lane may open its own sub-agents; the lane marker says "Sub-agents: allowed" or "not allowed"; `true` is refused on a provider whose JSON says it cannot (`capabilities.sub_agents: false`) |
| brief | yes | path to the brief file, read from the job folder when relative; it stays inside the vault ([briefs.md](briefs.md)) |
| report | yes | a path, or `{"path": ..., "format": ...}` with a role's format from [briefs.md](briefs.md#report-formats); read from the job folder when relative and stays inside it |
| time_limit | no | see below |
| setup | no | commands to run in the worktree; a subset of the local layer's `worktree_setup` |
| secrets | no | untracked files the lane needs, such as `.env` |

A read-only second opinion from Codex, with its brief at
`<vault>/Projects/demo/jobs/calc-review/brief-peer.md`:

```json
{"name": "calc-peer", "job": "calc-review", "project": "Projects/demo",
 "repo": "~/code/demo", "mode": "B", "role": "peer", "class": 10,
 "provider": "codex", "model": "<Codex ID of the top tier>", "effort": "medium",
 "machine": "local", "worktree": false, "permission": "read-only",
 "owns": [], "do_not_touch": ["src/"], "sub_agents": false,
 "brief": "brief-peer.md",
 "report": {"path": "reports/calc-peer.md", "format": "peer"}}
```

The chef writes model and effort from the class table on every launch. A role
is fixed text only and carries no defaults; every variable setting is in the
record ([herdr.md](herdr.md#roles)). If a required field is missing,
heighliner does not launch and names the missing field.

A time limit is optional. When it expires, nothing closes automatically; the
chef is alerted and checks the lane. This applies to both mode B and mode C.

### Lane registry

Each lane has its own registry file, `<project>/jobs/<job>/lanes/<lane>.json`:
terminal, machine, provider, model, provider CLI version, worktree, branch,
base commit, state, start time, `session_id` (the provider session, used by
`heighliner resume`), `last_touched_by` (the chef session ID), `pid`, and
`inhibitor_pid` (the sleep inhibitor), `report` and `report_local` (the
report's path on the lane's machine and in the local job folder; they differ
only for a remote lane), `repo_on_host`, `repo_top` and
`repo_prefix` (the repo path on the lane's machine, its Git top level, and the
repo's path inside it, used for the OWNS overlap check), `output_buffered`
(Stall detection below), and `observed_at` (the last Herdr status seen for a
mode C lane). Only heighliner writes it. heighliner is also the only writer of
the lane's state file, `lanes/<lane>.state.json`, built from the process exit,
the Herdr status and the report file; a lane writes only its report,
`questions.md` and, in mode C, its own ledger `lanes/<lane>.ledger.md`.

`lanes/<lane>.state.json`:

| Field | Notes |
|---|---|
| status | one of the states below |
| updated_at | ISO 8601 time of the last change |
| exit_code | the process exit code once it has ended, otherwise null |
| report | path to the report file once written, otherwise null |
| question_ids | IDs of the lane's entries in `questions.md` |

A project has one chef. The job owns the work, not any single session: the chef's
session ID is recorded as `last_touched_by`, and another session takes over only
via an explicit `heighliner adopt`. Without a chef session ID (`--chef-session`
or `$PHEIDIAS_CHEF_SESSION`), heighliner cannot check ownership; it does not
skip this silently, but warns and suggests `heighliner adopt <job>`.

### Commands

heighliner's code follows this contract. `--vault <path>`,
`--chef-session <id>` and `--chef-provider <provider>` (the chef's provider,
for the vault check in [herdr.md](herdr.md#where-it-starts); default
`$PHEIDIAS_CHEF_PROVIDER`, else the chef CLI's environment: `CLAUDECODE`
means Claude, `CODEX_THREAD_ID` Codex, and neither or both leave it unknown)
work before or after the command name. A job name is matched anywhere in the
vault; when two projects hold a job of that name, `wait`, `clean`, `adopt`
and `resume` refuse and list them, and `--project <project>` picks one (`ls`
takes it as a filter). A lane name found in two jobs needs `--job` too.

- `heighliner launch <lane-record>`: checks the record's required fields
  (above), runs the pre-check, writes the lane registry, and starts the lane.
  Flags, each set only on the user's or the chef's explicit decision:
  `--confirm-effort` (the user asked for an effort level above `high`),
  `--confirm-permission` (the user approved the bypass permission mode),
  `--confirm-vault` (the user approved starting this lane in the vault;
  [herdr.md](herdr.md#where-it-starts) says when it is needed),
  `--accept-overlap` (the chef resolved an OWNS overlap with a live lane),
  `--runner herdr|background` (Where lanes run, above), and
  `--keep-awake yes|no` (Sleep inhibition below). A refusal that needs the
  user, such as a missing `--confirm-vault`, comes before the pre-check, so no
  quota is read for a refused lane.
- `heighliner check`: runs the pre-check on its own, without launching
  anything. Without a local layer, it checks the installed providers.
  `--provider <p> --machine <m> --mode B|C --model <model>` narrow it to one
  lane's settings; the model picks the quota pool on agy.
- `heighliner resume <lane> <message-file>`: sends the message file as the
  next turn of a discussion lane, using the session ID, model, effort and
  permission from the lane registry. It refuses any other lane. Before the
  new turn it moves the previous report aside as `<report>.turn<N>` (and
  deletes the local copy of a remote lane's report), so only the new turn's
  answer counts as its result; a read-only lane's check takes a new snapshot
  (Permissions below). A resume
  makes the provider read the whole session again, so every turn is
  expensive (in a trial, a one-word Codex follow-up cost about 35,000 to
  59,000 tokens): send few messages, each batching what you have.
- `heighliner ls`: combines the lane registry with `hc ls`. It also shows
  unregistered agents, open questions, orphaned sleep inhibitors, and
  lanes whose report is written but whose process is still running.
- `heighliner wait <lane>`, `heighliner wait --job <job>`, or
  `heighliner wait <lane> --job <job>`: waits on one lane, on every lane of a
  job, or on one lane of that job; see stall detection below. `wait --job`
  does not wait again on lanes that settled in an earlier wait (done, failed,
  lost, quota), but its result counts them: once the rest are done, it exits
  with the code of the first earlier lane that is not done, and 0 only when
  every lane is done. A remote lane's report that could not be copied back is
  retried on every `wait` ([machines.md](machines.md#remote-lanes)).
  `--timeout <s>` is a check-in, not a failure: the lane keeps running
  (exit 9); `--timeout 0` checks once. `--stall-after <s>` sets the stall
  window (default 600 s).
- `heighliner clean <job>`: removes a job's worktrees and branches (see
  Cleanup). `--delete-remote` means the user confirmed deleting the lanes'
  remote branches; `--include-failed` also removes the kept worktrees of lanes
  that are not done. It refuses while a lane is still running, except a mode
  C lane whose report is in place: `clean` closes that terminal itself
  (Cleanup below).
- `heighliner adopt <job>`: takes over a job from another chef session.

Exit codes of `wait`: 0 done, 1 failed, 2 usage/refusal, 3 lost, 4 stalled,
5 awaiting permission, 6 awaiting answer, 7 quota, 8 time limit, 9 check-in
timeout. `launch` and `resume` exit 2 when they refuse.

### Pre-check

Before launching, heighliner checks that the provider is installed and logged
in (login is ok only from a live quota reading, the codexbar CLI or the
provider's own usage endpoint, with a valid window; a cache, an observation
file or session files leave it "could not read"), that `hc` exists, that the
machine is reachable, and that quota can be read. "Could not read" is its own
result, not a pass or a fail. Without
`hc`, mode B lanes still run ([herdr.md](herdr.md#without-herdr)); mode C
lanes do not, nor does a provider without an interactive command
([herdr.md](herdr.md#launch-through-heighliner-never-hc-run)); `check --mode
C` fails such a provider too. For a remote
machine, the checks run on that machine through `hc exec`: the provider
version, login and quota are measured there, not on the chef's machine
(`check --machine <m>` too). Quota is read through the sibling `limit` skill
folder, on a remote machine the one installed in that machine's vault; if it
is absent, the result is "could not read". `launch` caches the reading in
`<job>/.quota.json` for 30 minutes, one reading per wave
([quota.md](quota.md)); `check` always reads fresh. A quota result built on
a cached reading says how old it is ("reading from N min ago"). A full valid
window in the lane's pool is a fail; a `partial` reading is "could not read".
A window that belongs to one model (such as a weekly window for one model
family; [limit](../../limit/SKILL.md#reading-a-window)) binds only lanes on
that model; `check` without `--model` counts it for none. On agy the pool
follows the model: Gemini models use the `gemini` pool, every other model the
`claude-gpt` pool.

### States

starting (the registry is written, the process has not started yet),
running, done, failed, awaiting permission, awaiting answer, lost, quota.
"Done" is proven by the report file and exit code, not by the agent's
word.

On failure, never retry blindly: stop and report. At most one fresh retry is allowed:
a crashed process retries on the same model, while work that failed acceptance
retries one tier up. This counts toward the single counter for retries and fix
rounds in [verify.md](verify.md#fixes-and-limits); once reached, the user
decides.

### Questions

An agent with a question appends it to the job's `questions.md` with an ID
and a state (open or answered). Lanes only append and never rewrite the file;
each ID starts with the lane name (`<lane>-1`), and only the chef updates
states, so parallel lanes do not overwrite each other. `questions.md` is the
channel that always works: the chef sees an open question in `heighliner
wait` (awaiting answer, exit 6) and in `heighliner ls`. With Herdr, the agent
also notifies a running chef with `hc send`, or leaves a Herdr notification
for the chef's next session. The brief states whether the agent should
continue independent work while waiting.

### Permissions

Every mode runs with the same auto permission mode that sub-agents use; permissions are
not reduced. Flags that bypass all permission checks, and other dangerous flags, are
never the default: ask the user first. See [providers/](providers/) for exact
per-provider flags. A read-only lock is optional and chosen by the chef
(e.g., for a verifier or an agent inspecting a critical file). On a provider without
one (agy, opencode), heighliner runs `read-only` with the default permission and
adds a READ-ONLY line to the prompt that allows only the report and
`questions.md`. It snapshots the repo at launch and at every resume: the file
tree, tracked and untracked, and HEAD, with the whole job folder left out.
Branches, git config, hooks and ignored files are outside the check. If the
snapshot differs when the lane ends, `wait` still reports `done`, with the line
"! repo changed during the lane: …; check it" (a moved HEAD and up to ten
paths): a sibling lane, the chef or an autosave may have made the change, so
the chef reads it before using the report. If a mode C lane stalls on a permission prompt, the chef does not force it; notify the user.

### Version

The installed copy carries a version stamp (`VERSION`). The local layer starts
with a schema version; if it is newer than what this copy supports, read it but
do not write to it. The provider CLI version is recorded in the lane registry.

## Running a fleet

- Long work runs in the background, and independent pieces run together.
- Each lane starts in a clean shell, without the user's shell configuration;
  stdin is `/dev/null`; stderr is never discarded but goes to the lane log.
  Its environment carries `PHEIDIAS_LANE`, `PHEIDIAS_JOB` and `PHEIDIAS_MODE`
  (`B` or `C`), so a hook or a Herdr panel can tell a lane from a user's agent.
- Stagger launches 2–5 seconds apart. Starting all lanes simultaneously can leave
  some wedged on dead connections at startup.
- Keep to about 20 concurrent lanes; beyond that, queue them.
- A check that passed only against a mock or demo environment proves nothing;
  verify against the real one.
- Touch only the processes and logs you started; the machine has other work.

**Stall detection.** The wait command reports errors, process death and
stalls, not only success. A log that has stopped growing, or a log line
showing the process waiting on stdin, counts as a stall. A provider whose
output is buffered (`output.buffered` in its JSON: claude and agy) writes its
log only at the end, so for its mode B lanes a log that does not grow is not
a stall. A mode C lane has no log of its own: heighliner polls its Herdr status
with `hc get`, and if it ends without a report, keeps the terminal's last
output (`hc read`) as its log. A blocked terminal (a permission or trust
question Herdr recognizes) is awaiting permission (exit 5). A mode C lane
that shows no Herdr status, because Herdr does not recognize the agent or the
agent sits at a question Herdr does not report, is stalled (exit 4) after
`--stall-after`. A lane with an open question in `questions.md`
is reported as awaiting answer (exit 6), not as stalled. Stall detection
works whether or not a time limit is set; a time limit only alerts the
chef.

**Sleep inhibition.** On macOS, `caffeinate -i -w <pid>` bound to the lane's
process; on Linux, `systemd-inhibit --what=idle` (blocking system sleep needs a
polkit grant that an SSH session does not have; idle is what such a session
can block). If the inhibitor exits at once, heighliner warns instead of
recording it. Only lanes on the chef's machine get one. The inhibitor ends
when the process ends or when the final report file is in place; there is no
upper time limit: a hung process is caught by stall detection above, and
when the chef stops that lane its inhibitor ends with it. If
the local layer's `keep_awake` is `always` or `never`, follow it; it overrides
`--keep-awake`, with a warning. Otherwise (`ask`, or not set) ask the user once
per job and pass the answer with `--keep-awake yes|no`; later lanes of the job
reuse it.

## Worktrees

### When

Parallel code lanes get one worktree and one branch per lane by default.
With a single writer, do not open a worktree. Never open a worktree
in the vault (SKILL.md, rule 9).

`codex exec --worktree` and `claude -w` are not used; heighliner is the only
path. In mode A, Claude's Agent worktree isolation follows the same rule:
parallel code writers yes, a single writer no.

Folder trust for the worktree root is set once at install time
([herdr.md](herdr.md)).

heighliner runs the commands in the lane record's `setup` field, and copies
the files in its `secrets` field, only in that lane's worktree. It deletes
those secrets from a failed lane's kept worktree.

### Layout and names

- Worktree: `~/.pheidias/worktrees/<repo>/<job>-<lane>`
- Lane branch: `pheidias/<job>/<lane>`
- Merge branch: `pheidias/<job>/main`; for this reason `main` is not allowed
  as a lane name.

### Sharing a file

If a lane needs a file owned by another lane, the chef passes along the needed lines,
notifies the owning lane, and resolves the overlap at merge time. Never move code to another file
just to work around ownership. Write a shared function in one lane and call it by name from
the other. Any change that depends on something not yet in the base branch becomes
a "merge item" in the job ledger.

When opening a lane, heighliner compares its OWNS list against active lanes in the
same repo; if they overlap, it stops and asks the chef.

### Commits

A lane with its own worktree and branch commits to that branch at each
meaningful step. A parallel lane without a worktree never commits, stashes or
checks out; the chef commits. Nobody resets, checks out or stashes another
session's or lane's work. A sandboxed lane (Codex, agy)
writes only inside its working folder and its extra folders. A linked
worktree keeps its git data in the main repo's shared git folder, and the
report goes to the job folder, so heighliner attaches both with `--add-dir`
whenever they lie outside the lane's working folder: for a lane that may
write, only the parts of the shared git folder a commit needs (`objects`,
`refs`, `logs` and the lane's own `worktrees/<name>`), not the whole folder
with its config and hooks; the report folder for every lane. A read-only
lock that writes no file (Codex's `--sandbox read-only`, which ignores extra
folders, and Claude's plan mode) leaves the report to the provider's last
message: when such a mode B lane exits 0 without a report, heighliner saves
its last message (Codex's `-o` file, Claude's JSON `result`) as the report.
A mode C lane has no last message, so heighliner refuses a read-only mode C
lane on these providers.

### Tips

- The base commit must pass its checks before any lane starts.
- Conflicts gather in append zones (import blocks, lists); resolve them by
  keeping both sides.
- For moved code, check the owner: look for the moved code in its new file
  before deleting anything.

### Without worktrees

When lanes write disjoint files in one checkout:

- Shared files (entry points, indexes, registries) are append-only.
- Lanes do not run git or the full test suite; they run only targeted checks.
- The chef runs the full check once all lanes have settled.
- When a lane changes a shared file others import, run a quiet rebuild every
  few minutes so the other lanes keep building.

## Merging

The base commit is recorded in the lane registry. Run `git fetch` first. A
lane on another machine pushes its branch; the chef fetches and merges.
Always merge; cherry-pick only when accepting a lane partially.
A lane pushes its own branch at each meaningful step; this is part of its
normal flow, not external publishing that needs approval. Ask before deleting
a remote branch during cleanup; the local layer may waive this confirmation for
merged lane branches (`delete_merged_remote_branches: true`).

Lanes merge into the job's merge branch, and the gates run there before it
goes to the main branch; see [verify.md](verify.md) for when and which gates run.

## Cleanup

- A mode B lane's Herdr terminal closes by itself when its process ends.
- A mode C lane's terminal stays open until the chef closes it after its report.
  `heighliner clean <job>` closes a finished one (report in place) with
  `hc rm`. heighliner has no command that stops a live mode C lane: the chef
  runs `hc kill <terminal>` (the terminal is in the lane registry), then
  `heighliner clean <job>`.
- After merging, the chef removes worktrees and branches with
  `heighliner clean <job>` and reports it. If a branch has unmerged commits, it
  stops and asks. It checks remote branches by exact ref and
  stops if one is unmerged. It also deletes `pheidias/<job>/main` once that
  branch is merged into HEAD and not checked out, stops the sleep inhibitors of
  every lane, and closes any mode B terminal still open.
- A failed lane's worktree is kept so it can be inspected. `clean`
  keeps the worktree of any lane that is not done (an unsettled crash
  included) unless `--include-failed` is given.
- The user never has to close anything by hand.
