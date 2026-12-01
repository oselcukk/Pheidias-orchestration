---
name: limit
description: "Show subscription usage windows for Claude, Codex and agy (Antigravity) on one colored screen, live where possible, with each window marked valid or unknown. Use when the user asks \"limit\", \"quota\" or \"how much usage is left\", and before choosing which provider or pool to delegate work to."
---

# Limit

A standalone skill that reads and interprets quota windows. When Pheidias is
installed, see its [quota.md](../pheidias/references/quota.md) for how to act on
a reading.

## Run

Run `scripts/limit.py` from this skill's folder (macOS and Linux):

```bash
python3 scripts/limit.py --color always
```

Flags: `--json` for machine-readable output, `--color auto|always|never`,
`--codex-account ID`, `--claude-observation PATH` (below).

Show the output verbatim before summarizing it; do not paraphrase the numbers.

## `--json` output

`{schema_version, claude, codex, agy}`; each block: `source`, `plan`,
`age_minutes`, `stale`, `status` (`ok`|`partial`|`unknown`), `full`, `pools`,
`models`, `warnings`, `windows`; each window: `name`, `pool`, `model`,
`used_percent`, `resets_at`, `resets_in`, `window_minutes`, `expired`,
`unused`, `full`, `valid`, `unknown_reason`.

## Reading a window

- A window marked `stale`, `window expired`, or `live fetch failed` (the
  cache after a failed live fetch) is **unknown, not empty**. A fresh
  `--claude-observation` reading (under 45 minutes) is valid even when the
  live fetch failed. A 1970 reset time with 0% used is an **unused** window:
  valid and empty. A valid window at or above 100% is marked `full`.
- The fullest *valid* window of a pool binds: a 12% 5-hour window next to an
  exhausted weekly window means the pool is exhausted.
- Any extra windows returned by the source are shown. A window named after
  one model family carries that family in `model` (null otherwise) and binds
  only for that model: it sets the block's `models` entry
  (`{family: {status, full}}`), never the block's or the pool's `full`.
- In agy, Claude and GPT models share a pool separate from Gemini, with
  their own 5-hour and weekly windows. Read and evaluate them separately.

## Sources, in order

**First for every pool: the `codexbar` CLI** (the CodexBar app; on macOS
`brew install --cask steipete/tap/codexbar`; on Linux its CLI build). The
script looks on `PATH`, then in `~/.local/bin`, `/usr/local/bin` and
`/opt/homebrew/bin`, so a non-interactive SSH, cron or systemd shell still
finds it. It passes `USER` to codexbar when the environment lacks it; without
`USER` codexbar's Claude reading fails. When codexbar fails, its own error
message is shown among the block's warnings. Calls run in parallel; the Claude
query can take about 30 s, so run the script once per decision rather than in
a loop.

- **Claude** is queried with `--source cli` (the Claude Code login). Never use
  the default `auto`: it can read browser cookies from a *different* claude.ai
  account. The script also rejects the result if its email differs from
  `oauthAccount.emailAddress` in `~/.claude.json`.
- **agy** is read through CodexBar's `antigravity` provider;
  `limit.py` reads its summary windows, then `usage.primary/secondary` for any
  that is missing. If agy cannot be read, its
  windows are unknown ([quota.md](../pheidias/references/quota.md) says what
  to do then).
- Plans without a 5-hour window show only weekly windows.
- If `codexbar` is missing or fails, the sources below are used.

**Claude, fallback:** a live `https://api.anthropic.com/api/oauth/usage` call
using the Claude Code login: `~/.claude/.credentials.json`; when that file is
missing or its token has expired, also the macOS Keychain item `Claude
Code-credentials` (read with `security find-generic-password`), and the login
that expires later wins. Then an optional
`--claude-observation PATH` file, then the `~/.claude.json` cache
(`cachedUsageUtilization`, refreshed only by an interactive `/usage` call and
often hours stale).

**Codex, fallback:** CodexBar's local cache
(`~/Library/Application Support/CodexBar/codex-account-snapshots.json` on
macOS; `$XDG_CONFIG_HOME/CodexBar/codex-accounts/snapshots.json` on Linux,
`~/.config` by default, when a compatible writer exists), then the newest dated
core `rate_limits` event in up to 40 recent files under
`$CODEX_HOME/sessions/**/*.jsonl` (`~/.codex` by default). File modification
time never stands in for measurement time. A malformed trailing line does not
erase the last valid event. A newer empty measurement stays unknown.

CodexBar cache files are not live fetches. Measurements older than 45 minutes,
future-dated, undated, or expired are unknown. `limitReached` sentinels carry no
trustworthy per-window percentages and are shown as unknown. Multiple accounts
require `--codex-account ID`, using the ID from the local snapshot file;
records from different accounts are never combined. An unavailable selected
account does not fall through to unscoped session data. Session fallback cannot
prove that an event belongs to the account currently signed in.

If the login cannot be read, the Claude live path falls back to the observation
file or cache with a warning. The token stays in memory: the script never
prints, logs or writes it, and does not follow authenticated HTTP redirects.

## `--claude-observation` file schema

Have your own statusline or hook write a small JSON snapshot more often than
the `/usage` cache refreshes, then pass its path with `--claude-observation`:

```json
{"epoch": 1758100000, "five": 18.0, "seven": 92.0, "five_reset": 1758113500, "seven_reset": 1758350000}
```

`epoch` (unix seconds) and `five`/`seven` (the 5-hour and 7-day percentages
used, 0 or more; 100 or more is full) are required; `five_reset`/`seven_reset` (unix seconds) are
optional. A snapshot older than 45 minutes is ignored. All-zero values are
treated as **unreadable**, not as an empty pool: an upstream HTTP 429 can write
`0` where it means "could not measure".

## Limits

- No per-model weekly windows for Claude are synthesized; whatever extra
  windows the source returns are shown, nothing more.
- CodexBar is optional; without it Codex falls back to session rollout files,
  which are written only while `codex` runs and can be days stale.
- These are subscription usage windows (percent of a rolling quota), not token
  counts.
