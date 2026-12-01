#!/usr/bin/env python3
"""Show Claude, Codex and agy (Antigravity) subscription usage windows on one screen.

Runs on macOS and Linux with the Python 3 standard library only. Every
provider is first read through the `codexbar` CLI (PATH first, then
~/.local/bin, /usr/local/bin, /opt/homebrew/bin; USER is set for it when
missing); the calls run in parallel. A codexbar failure reason appears in the
block's warnings.

  Claude : codexbar `--source cli`, then LIVE ->
           https://api.anthropic.com/api/oauth/usage with the token from
           ~/.claude/.credentials.json (macOS: the Keychain item
           "Claude Code-credentials"), then an optional --claude-observation
           file, then ~/.claude.json -> cachedUsageUtilization (refreshed only
           by an interactive `/usage` call, often hours stale).

  Codex  : codexbar, then CodexBar's local snapshot cache, then dated core
           rate-limit events under $CODEX_HOME/sessions (default
           ~/.codex/sessions). Multiple cached accounts require
           --codex-account; measurements are never combined.

  agy    : codexbar `--provider antigravity`. Two separate pools, each with a
           5-hour and a weekly window: Gemini, and Claude/GPT. The
           `antigravity-quota-summary-*` windows are read first, then
           usage.primary/secondary/tertiary for any that is missing. A reset
           time at the Unix epoch (1970) with 0% used means the window is
           unused: valid and empty. Without codexbar every agy window is
           unknown.

A window that cannot be read is reported as unknown, never as empty. A valid
window at 100% or more is marked full. A window named after one model family
(such as a weekly Opus window) carries that family in `model`; it binds only
for that model, so it sets the block's `models` entry, not the block's `full`.

--json schema (schema_version 1): {schema_version, claude, codex, agy}; each
block has source, plan, age_minutes, stale, status (ok | partial | unknown),
full, pools, models, warnings, windows; each window has name, pool, model,
used_percent, resets_at, resets_in, window_minutes, expired, unused, full,
valid, unknown_reason.

Usage: python3 limit.py [--json] [--color auto|always|never]
                        [--codex-account ID] [--claude-observation PATH]
"""

from __future__ import annotations

import argparse
import copy
import getpass
import glob
import json
import math
import os
import shutil
import subprocess
import sys
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
import urllib.request
from datetime import datetime, timezone

# Force UTF-8 output whatever the locale says.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Claude's cache is considered "untrustworthy" after this age.
CLAUDE_MAX_AGE_MIN = 45
CODEX_MAX_AGE_MIN = 45
# Optional --claude-observation file: same staleness threshold.
OBSERVATION_MAX_AGE_MIN = 45


def _now() -> float:
    return time.time()


def _fmt_delta(seconds: float) -> str:
    """Format seconds as a short duration like '3d 4h' / '2h 15m'."""
    seconds = int(abs(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    return f"{minutes}m"


def _number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _percent(value):
    """A usage percentage; above 100 stays (an over-limit pool is full)."""
    value = _number(value)
    return value if value is not None and value >= 0 else None


def _parse_iso(value: str | None) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _iso_timestamp(value):
    value = _number(value)
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(value, timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _warn_age(out, stamp, label):
    age = _now() - stamp if stamp is not None else None
    out["age_minutes"] = round(age / 60) if age is not None else None
    out["stale"] = age is None or age < 0 or age > CODEX_MAX_AGE_MIN * 60
    if out["stale"]:
        out["warnings"].append(f"{label} timestamp stale/invalid -- current quota is unknown")


def read_claude_observation(path: str | None,
                             max_age_min: float = OBSERVATION_MAX_AGE_MIN) -> dict | None:
    """Read an optional user-supplied observation file for Claude usage.

    This is a second source ahead of the local cache, meant for anyone who
    wires their own statusline/hook to sample usage percentages more often
    than the interactive `/usage` cache refreshes. See SKILL.md for the
    3-field JSON schema this expects.

    ALL-ZERO MEANS UNREADABLE, NOT EMPTY: if the upstream sampler saw an
    HTTP 429 when it captured this snapshot, it may have written
    `used_percentage: 0`, which looks like an empty pool but is not one.
    """
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    epoch = payload.get("epoch")
    if _number(epoch) is None:
        return None
    age = _now() - float(epoch)
    if age < 0 or age > max_age_min * 60:
        return None
    values = {
        key: float(payload[key])
        for key in ("five", "seven")
        if isinstance(payload.get(key), (int, float))
        and not isinstance(payload[key], bool)
        and math.isfinite(payload[key])
        and payload[key] >= 0
    }
    if len(values) != 2 or max(values.values()) <= 0:
        return None
    resets = {
        f"{key}_reset": float(payload[f"{key}_reset"])
        for key in ("five", "seven")
        if isinstance(payload.get(f"{key}_reset"), (int, float))
        and not isinstance(payload[f"{key}_reset"], bool)
        and math.isfinite(payload[f"{key}_reset"])
    }
    return {"epoch": float(epoch), **values, **resets}


CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"


# On macOS Claude Code keeps its login in the Keychain under this service
# name, not in ~/.claude/.credentials.json.
CLAUDE_KEYCHAIN_SERVICE = "Claude Code-credentials"


def _oauth_block(data) -> dict:
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    return oauth if isinstance(oauth, dict) else {}


def _claude_keychain() -> dict:
    """Read the login JSON from the macOS Keychain ({} elsewhere or if unreadable).

    The secret only lives in this process's memory: it is never printed,
    logged or written to a file.
    """
    if sys.platform != "darwin":
        return {}
    try:
        proc = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", CLAUDE_KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True, timeout=10,
        )
        return _oauth_block(json.loads(proc.stdout)) if proc.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}


def _oauth_expired(oauth: dict) -> bool:
    expires_at = _number(oauth.get("expiresAt"))
    return expires_at is not None and expires_at / 1000 < _now()


def _oauth_usable(oauth: dict) -> bool:
    token = oauth.get("accessToken")
    return isinstance(token, str) and bool(token) and not _oauth_expired(oauth)


def _claude_oauth() -> dict:
    """Return the `claudeAiOauth` login block ({} if unreadable).

    ~/.claude/.credentials.json first (Linux). When that file is missing or
    its token has expired (a leftover from an old login), the macOS Keychain
    is read too and the login that expires later wins, so a stale file never
    hides the current Keychain login. Call it once per reading: every call
    may read the Keychain.
    """
    try:
        with open(
            os.path.expanduser("~/.claude/.credentials.json"), encoding="utf-8"
        ) as handle:
            oauth = _oauth_block(json.load(handle))
    except (OSError, json.JSONDecodeError):
        oauth = {}
    if _oauth_usable(oauth):
        return oauth
    keychain = _claude_keychain()
    if not keychain:
        return oauth
    if not oauth or _oauth_usable(keychain):
        return keychain
    file_exp = _number(oauth.get("expiresAt")) or 0
    keychain_exp = _number(keychain.get("expiresAt")) or 0
    return keychain if keychain_exp >= file_exp else oauth


def _claude_token(oauth: dict | None = None) -> str | None:
    """Return the OAuth access token, or None if missing or expired.

    The token is NEVER written to disk or logged; it only goes out as the
    Authorization header of Anthropic's own usage endpoint -- the same call
    the CLI itself makes.
    """
    oauth = _claude_oauth() if oauth is None else oauth
    return oauth["accessToken"] if _oauth_usable(oauth) else None


def _claude_plan(oauth: dict | None = None) -> str | None:
    """Return the subscription plan the token carries (`pro`, `max`, ...)."""
    plan = (_claude_oauth() if oauth is None else oauth).get("subscriptionType")
    return plan if isinstance(plan, str) and plan else None


def _fetch_claude_live_detailed(oauth: dict | None = None) -> tuple[dict | None, str | None]:
    """Fetch usage LIVE from the API; on failure, return the reason too.

    The local cache (~/.claude.json -> cachedUsageUtilization) only refreshes
    on an interactive `/usage` call and can be stale for hours; this path
    returns the current numbers on every call. On network/token trouble it
    returns (None, reason) and the caller falls back -- better to say "stale"
    than to print a wrong number.
    """
    token = _claude_token(oauth)
    if not token:
        return None, "token missing or expired: run `claude auth login`"
    # Never forward an OAuth Authorization header to a redirected origin.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    request = urllib.request.Request(
        CLAUDE_USAGE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "limit-skill/1.0",
        },
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=15) as response:
            if response.status != 200:
                return None, f"endpoint returned HTTP {response.status}"
            data = json.loads(response.read().decode("utf-8"))
            return (data, None) if isinstance(data, dict) else (None, "invalid usage response")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return None, f"token rejected (HTTP {exc.code}): run `claude auth login`"
        if exc.code == 429:
            # This is a RATE LIMIT on the endpoint, not a quota reading.
            # "429" here does not mean "your window is full" -- it means
            # "could not read the number right now".
            return None, (
                "endpoint returned HTTP 429 -- this is NOT a quota reading, "
                "it is the endpoint's own rate limit. Run /usage in an "
                "interactive session; if it persists, refresh the token "
                "with `claude auth login`"
            )
        return None, f"endpoint returned HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return None, (
            f"network unreachable ({exc.__class__.__name__}) -- this is a "
            "network problem, not a token problem. If you're running inside "
            "a sandbox with network access disabled, Claude usage cannot be "
            "read live from there"
        )
    except (ValueError, UnicodeError):
        return None, "endpoint did not return valid JSON"


def _append_windows(out: dict, utilization: dict) -> None:
    if not isinstance(utilization, dict):
        return
    # Known windows first in a fixed order, then any EXTRA window the
    # endpoint returns. Some plans add model-specific windows (e.g. a
    # weekly Opus window) and a fixed key list would silently swallow it --
    # an invisible wall is the worst kind of wall.
    known = (("five_hour", "5-hour"), ("seven_day", "7-day"))
    extra = tuple(
        (key, key.replace("_", " "))
        for key in utilization
        if key not in {name for name, _ in known}
    )
    for key, label in known + extra:
        window = utilization.get(key)
        if not isinstance(window, dict) or window.get("utilization") is None:
            continue
        resets_ts = _parse_iso(window.get("resets_at"))
        expired = resets_ts is not None and resets_ts < _now()
        if expired:
            out["warnings"].append(
                f"{label} window expired {_fmt_delta(_now() - resets_ts)} ago -- "
                "the percentage below is for that old window, not the current state"
            )
        out["windows"].append(
            {
                "name": label,
                "used_percent": _percent(window["utilization"]),
                "resets_at": window.get("resets_at"),
                "resets_in": _fmt_delta(resets_ts - _now()) if resets_ts and not expired else None,
                "expired": expired,
            }
        )


def read_claude(observation_path: str | None = None) -> dict:
    """Read Claude usage: codexbar CLI, live API, observation file, then cache."""
    via_cli, cli_reason = read_codexbar_cli("claude")
    if via_cli is not None and _has_valid(via_cli):
        return via_cli
    out = _read_claude_fallbacks(observation_path)
    if cli_reason:
        out["warnings"].insert(0, f"codexbar not used -- {cli_reason}")
    if via_cli is not None and not out["windows"]:
        return via_cli
    return out


def _read_claude_fallbacks(observation_path: str | None) -> dict:
    """Live API, then the observation file, then the ~/.claude.json cache."""
    oauth = _claude_oauth()  # one login read (and at most one Keychain read)
    live, reason = _fetch_claude_live_detailed(oauth)
    plan = _claude_plan(oauth)
    if live:
        out: dict = {"source": CLAUDE_USAGE_URL, "windows": [], "warnings": []}
        out["plan"] = plan
        out["age_minutes"] = 0
        _append_windows(out, live)
        if out["windows"]:
            return out

    # Second source: the caller's own observation file, if given. It comes
    # BEFORE ~/.claude.json because that cache only refreshes on an
    # interactive `/usage` call and can be stale for hours.
    observation = read_claude_observation(observation_path)
    if observation:
        out = {"source": observation_path, "windows": [], "warnings": []}
        out["plan"] = plan
        out["age_minutes"] = round((_now() - observation["epoch"]) / 60)
        utilization = {}
        for key, name in (("five", "five_hour"), ("seven", "seven_day")):
            if key not in observation:
                continue
            window = {"utilization": observation[key]}
            reset = observation.get(f"{key}_reset")
            if reset is not None:
                try:
                    window["resets_at"] = datetime.fromtimestamp(
                        reset, timezone.utc).isoformat()
                except (OSError, OverflowError, ValueError):
                    pass
            utilization[name] = window
        # The tail of `reason` ("run /usage to refresh") is WRONG on this
        # branch: the number WAS read. Only its first sentence applies here,
        # the rest belongs to the live-API branch.
        short_reason = (reason or "unknown reason").split(". ", 1)[0]
        reset_note = (
            "reset times come from the observation file"
            if any("resets_at" in window for window in utilization.values())
            else "reset times are not available from this source"
        )
        out["warnings"].append(
            f"live reading unavailable ({short_reason}); numbers are from the "
            f"OBSERVATION FILE -- fresh (under {OBSERVATION_MAX_AGE_MIN} min), but {reset_note}"
        )
        _append_windows(out, utilization)
        if out["windows"]:
            return out

    path = os.path.expanduser("~/.claude.json")
    out = {"source": path, "windows": [], "warnings": [], "_live_failed": True}
    out["plan"] = plan
    out["warnings"].append(
        f"live fetch failed -- {reason or 'unknown reason'}. "
        "Numbers below are from the LOCAL CACHE and may be stale"
    )
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        out["warnings"].append(f"could not read cache: {exc}")
        return out

    cached = data.get("cachedUsageUtilization") if isinstance(data, dict) else None
    if not isinstance(cached, dict) or not cached:
        out["warnings"].append("no cachedUsageUtilization -- /usage may never have run")
        return out

    fetched_ms = _number(cached.get("fetchedAtMs"))
    _warn_age(out, fetched_ms / 1000 if fetched_ms is not None else None, "Claude cache")

    _append_windows(out, cached.get("utilization") or {})
    return out


# Claude: `--source cli` reads the Claude Code login. The default (`auto`) may
# pick browser cookies of a DIFFERENT claude.ai account -- never use it here.
CODEXBAR_ARGS = {
    "claude": ["--provider", "claude", "--source", "cli"],
    "codex": ["--provider", "codex"],
    "antigravity": ["--provider", "antigravity"],
}
CODEXBAR_TIMEOUT_S = 60
_CODEXBAR_FUTURES: dict = {}
_POOL = ThreadPoolExecutor(max_workers=len(CODEXBAR_ARGS))


# A non-interactive SSH, cron or systemd shell often lacks ~/.local/bin on PATH.
CODEXBAR_FALLBACK_PATHS = (
    "~/.local/bin/codexbar", "/usr/local/bin/codexbar", "/opt/homebrew/bin/codexbar",
)


def _codexbar_exe() -> str | None:
    """codexbar on PATH, else at one of the usual install locations."""
    found = shutil.which("codexbar")
    if found:
        return found
    for candidate in CODEXBAR_FALLBACK_PATHS:
        path = os.path.expanduser(candidate)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _codexbar_env() -> dict:
    """The caller's environment; USER is added when missing.

    codexbar's Claude `--source cli` reading fails without USER ("No
    available fetch strategy for claude.").
    """
    env = dict(os.environ)
    if not env.get("USER"):
        try:
            env["USER"] = getpass.getuser()
        except (KeyError, OSError):
            pass
    return env


def _run_codexbar(provider: str) -> dict:
    exe = _codexbar_exe()
    if exe is None:
        return {"_error": "codexbar CLI not installed"}
    try:
        proc = subprocess.run(
            [exe, "usage", *CODEXBAR_ARGS[provider], "--format", "json", "--no-credits", "--no-color"],
            capture_output=True, text=True, timeout=CODEXBAR_TIMEOUT_S, env=_codexbar_env(),
        )
        payload = json.loads(proc.stdout or "null")
    except subprocess.TimeoutExpired:
        return {"_error": "codexbar CLI timed out"}
    except (OSError, ValueError, UnicodeError) as exc:
        return {"_error": f"codexbar CLI failed: {type(exc).__name__}"}
    if isinstance(payload, list):
        for entry in payload:
            if isinstance(entry, dict) and entry.get("provider") == provider:
                return entry
    return {"_error": f"codexbar CLI exit {proc.returncode}, no {provider} entry"}


def prefetch_codexbar() -> None:
    """Start every codexbar call in parallel (each can take seconds)."""
    for provider in CODEXBAR_ARGS:
        if provider not in _CODEXBAR_FUTURES:
            _CODEXBAR_FUTURES[provider] = _POOL.submit(_run_codexbar, provider)


def _claude_code_email() -> str | None:
    try:
        with open(os.path.expanduser("~/.claude.json"), encoding="utf-8") as handle:
            account = json.load(handle).get("oauthAccount") or {}
    except (OSError, ValueError, AttributeError):
        return None
    email = account.get("emailAddress") if isinstance(account, dict) else None
    return email.lower() if isinstance(email, str) else None


def _codexbar_entry(provider: str) -> tuple[dict | None, str | None]:
    """Return this provider's codexbar entry, or (None, reason)."""
    prefetch_codexbar()
    try:
        entry = _CODEXBAR_FUTURES[provider].result(timeout=CODEXBAR_TIMEOUT_S + 5)
    except Exception as exc:  # noqa: BLE001 - any failure means "fall back"
        return None, f"codexbar CLI failed: {type(exc).__name__}"
    if not isinstance(entry, dict):
        return None, f"codexbar CLI {provider} returned no entry"
    if "_error" in entry:
        return None, entry["_error"]
    if entry.get("error") or not isinstance(entry.get("usage"), dict):
        return None, f"codexbar CLI {provider} error{_codexbar_error_text(entry.get('error'))}"
    return entry, None


def _codexbar_error_text(error) -> str:
    """codexbar's own error message as `: <message>` (one line, capped), or ''."""
    message = error.get("message") if isinstance(error, dict) else error
    if not isinstance(message, str) or not message.strip():
        return ""
    return ": " + " ".join(message.split())[:200]


def read_codexbar_cli(provider: str) -> tuple[dict | None, str | None]:
    """Live usage through CodexBar's CLI (reads Keychain/OAuth itself)."""
    entry, reason = _codexbar_entry(provider)
    if entry is None:
        return None, reason
    usage = entry["usage"]
    if provider == "claude":
        identity = usage.get("identity") if isinstance(usage.get("identity"), dict) else {}
        got = str(usage.get("accountEmail") or identity.get("accountEmail") or "").lower()
        want = _claude_code_email()
        if want and got != want:
            return None, "codexbar returned a different Claude account than Claude Code's login"
    out = {"source": f"codexbar CLI ({entry.get('source') or 'auto'})", "windows": [], "warnings": []}
    out["plan"] = _codexbar_plan(usage)
    _warn_age(out, _parse_iso(usage.get("updatedAt")), "codexbar")
    labels = entry.get("rateWindowLabels") or {}
    windows = [(labels.get(k) or k, usage.get(k)) for k in ("primary", "secondary", "tertiary")]
    windows += [(w.get("title") or w.get("id") or f"extra window {n}", w.get("window"))
                for n, w in enumerate(usage.get("extraRateWindows") or [], 1) if isinstance(w, dict)]
    for label, window in windows:
        if isinstance(window, dict):
            _add_codex_window(out, str(label), window.get("usedPercent"),
                              _parse_iso(window.get("resetsAt")), window.get("windowMinutes"))
    _pace_warnings(out, entry, labels)
    if not out["windows"]:
        return None, f"codexbar CLI {provider} had no windows"
    return out, None


def _codexbar_plan(usage: dict):
    identity = usage.get("identity") if isinstance(usage.get("identity"), dict) else {}
    return usage.get("loginMethod") or identity.get("loginMethod")


def _pace_warnings(out: dict, entry: dict, labels: dict) -> None:
    pace = entry.get("pace") if isinstance(entry.get("pace"), dict) else {}
    for key in ("primary", "secondary", "tertiary"):
        p = pace.get(key)
        if isinstance(p, dict) and p.get("willLastToReset") is False:
            out["warnings"].append(f"{labels.get(key) or key}: pace says it will NOT last to reset ({p.get('summary')})")


def _has_valid(block: dict) -> bool:
    """True if at least one window of a reader's block would be valid."""
    return any(w["valid"] for w in finalize(copy.deepcopy(block))["windows"])


def _codexbar_snapshot_paths() -> list[str]:
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return [
        os.path.expanduser("~/Library/Application Support/CodexBar/codex-account-snapshots.json"),
        os.path.join(config, "CodexBar", "codex-accounts", "snapshots.json"),
    ]


def read_codexbar(account: str | None = None) -> dict | None:
    """Read supported CodexBar caches without combining account measurements.

    The macOS Swift Codable format uses seconds since 2001-01-01; the
    Linux snapshots map uses ISO dates. Neither file is a live API call.
    """
    for path in _codexbar_snapshot_paths():
        try:
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        swift = isinstance(payload.get("records"), list) and payload.get("version") == 1
        if swift:
            records = {r["id"]: r for r in payload["records"]
                       if isinstance(r, dict) and isinstance(r.get("id"), str)}
        else:
            records = payload.get("snapshots")
        if not isinstance(records, dict) or not records:
            continue
        out = {"source": path, "windows": [], "warnings": []}
        if account is None and len(records) > 1:
            out["warnings"].append("multiple CodexBar accounts -- select --codex-account ID; current quota is unknown")
            return out
        record = records.get(account) if account is not None else next(iter(records.values()))
        if not isinstance(record, dict):
            continue
        if record.get("limitReached"):
            out["warnings"].append("limitReached sentinel is not a measured percentage; current windows are unknown")
            return out
        if record.get("error"):
            out["warnings"].append("CodexBar fetch failed; current quota is unknown")
            return out
        source = record.get("snapshot") if swift else record
        if not isinstance(source, dict):
            continue
        stamp = source.get("updatedAt")
        stamp = (_number(stamp) + 978307200 if _number(stamp) is not None else None) if swift else _parse_iso(stamp)
        _warn_age(out, stamp, "CodexBar snapshot")
        out["plan"] = None if swift else source.get("plan")
        for key, label in (("primary" if swift else "primaryWindow", "primary"),
                           ("secondary" if swift else "secondaryWindow", "weekly")):
            window = source.get(key)
            if not isinstance(window, dict):
                continue
            reset = window.get("resetsAt" if swift else "resetAt")
            reset = (_number(reset) + 978307200 if _number(reset) is not None else None) if swift else _parse_iso(reset)
            minutes = _number(window.get("windowMinutes")) if swift else _number(window.get("limitWindowSeconds"))
            if minutes is not None and not swift:
                minutes /= 60
            _add_codex_window(out, label, window.get("usedPercent"), reset, minutes)
        if out["windows"]:
            if len(out["windows"]) < 2:
                out["warnings"].append("one core window is missing -- full pool availability is unknown")
            return out
    return None


def read_codex(scan_limit: int = 40, account: str | None = None) -> dict:
    """codexbar CLI (live) first, then cache, then the latest dated core-quota event."""
    live, cli_reason = None, None
    if account is None:
        live, cli_reason = read_codexbar_cli("codex")
        if live is not None and _has_valid(live):
            return live
    out = _read_codex_fallbacks(scan_limit, account)
    if cli_reason:
        out["warnings"].insert(0, f"codexbar not used -- {cli_reason}")
    if live is not None and not out["windows"]:
        return live
    return out


def _read_codex_fallbacks(scan_limit: int, account: str | None) -> dict:
    cached = read_codexbar(account)
    if cached is not None:
        return cached
    root = os.path.join(os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex")), "sessions")
    out = {"source": root, "windows": [], "warnings": []}
    if account is not None:
        out["warnings"].append("selected CodexBar account unavailable; unscoped session fallback disabled")
        return out
    out["warnings"].append("CodexBar snapshot unreadable; using session measurements (active account not verified)")
    files = glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)
    # mtime bounds the search only; it must never determine measurement freshness.
    def mtime(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0
    files.sort(key=mtime, reverse=True)
    newest = None
    undated = None
    for path in files[:scan_limit]:
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    if '"rate_limits"' not in line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "event_msg":
                        continue
                    payload = event.get("payload")
                    if not isinstance(payload, dict) or payload.get("type") != "token_count":
                        continue
                    limits = payload.get("rate_limits")
                    if not isinstance(limits, dict) or limits.get("limit_id") not in (None, "codex"):
                        continue
                    stamp = _parse_iso(event.get("timestamp"))
                    if stamp is None:
                        undated = (limits, None, path)
                    elif newest is None or stamp >= newest[1]:
                        newest = (limits, stamp, path)
        except (OSError, UnicodeError):
            continue
    measurement = newest or undated
    if measurement is None:
        out["warnings"].append("no core rate_limits measurement found in scanned session files")
        return out
    limits, stamp, out["source"] = measurement
    _warn_age(out, stamp, "Codex measurement")
    _fill_codex(out, limits)
    if len(out["windows"]) < 2:
        out["warnings"].append("latest core rate_limits fields are missing/empty -- full pool availability is unknown")
    return out


def _add_codex_window(out, label, used, reset, minutes, pool=None, suffix=True):
    iso = _iso_timestamp(reset)
    reset = reset if iso is not None else None
    minutes = _number(minutes)
    if suffix and minutes is not None and minutes > 0:
        label += f" ({minutes / 1440:g}-day)" if minutes >= 1440 else f" ({minutes / 60:g}-hour)"
    if reset is not None and reset < EPOCH_SENTINEL_S:
        if _percent(used) == 0:
            # 1970 reset with nothing used: the window has not started yet.
            out["windows"].append({
                "name": label, "pool": pool, "used_percent": 0.0, "resets_at": None,
                "resets_in": None,
                "window_minutes": minutes if minutes is not None and minutes > 0 else None,
                "expired": False, "unused": True,
            })
            return
        out["warnings"].append(
            f"{label}: reset time is the 1970 placeholder but usage is not 0 -- unknown")
        _unknown_window(out, label, pool, "reset time unknown", used, minutes)
        return
    expired = reset is not None and reset <= _now()
    if expired:
        out["warnings"].append(f"{label} window expired -- current quota is unknown")
    out["windows"].append({
        "name": label, "pool": pool, "used_percent": _percent(used), "resets_at": iso,
        "resets_in": _fmt_delta(reset - _now()) if reset is not None and not expired else None,
        "window_minutes": minutes if minutes is not None and minutes > 0 else None,
        "expired": expired,
    })


# agy (Antigravity): Claude and GPT models share a pool separate from Gemini.
AGY_WINDOW_PREFIX = "antigravity-quota-summary-"
AGY_WINDOWS = (
    ("gemini-5h", "Gemini 5-hour", "gemini"),
    ("gemini-weekly", "Gemini weekly", "gemini"),
    ("3p-5h", "Claude/GPT 5-hour", "claude-gpt"),
    ("3p-weekly", "Claude/GPT weekly", "claude-gpt"),
)
# A reset time this close to the Unix epoch (1970) is a placeholder, not a time.
EPOCH_SENTINEL_S = 86400


def _unknown_window(out, name, pool, reason, used=None, minutes=None):
    minutes = _number(minutes)
    out["windows"].append({
        "name": name, "pool": pool, "used_percent": _percent(used), "resets_at": None,
        "resets_in": None, "window_minutes": minutes if minutes is not None and minutes > 0 else None,
        "expired": False, "unknown_reason": reason,
    })


def _agy_core_windows(entry: dict, usage: dict) -> dict:
    """Map usage.primary/secondary/tertiary onto the agy window slots.

    The pool comes from the window's label ("Gemini ...", "Claude and GPT"),
    else primary is Gemini and secondary Claude/GPT; the span from
    windowMinutes (under a day: 5-hour, else weekly)."""
    labels = entry.get("rateWindowLabels") if isinstance(entry.get("rateWindowLabels"), dict) else {}
    found: dict = {}
    for key in ("primary", "secondary", "tertiary"):
        window = usage.get(key)
        if not isinstance(window, dict):
            continue
        label = str(labels.get(key) or "")
        low = label.lower()
        pool = ("gemini" if "gemini" in low else
                "claude-gpt" if "claude" in low or "gpt" in low else
                {"primary": "gemini", "secondary": "claude-gpt"}.get(key))
        minutes = _number(window.get("windowMinutes"))
        if pool is None or minutes is None or minutes <= 0:
            continue
        span = "weekly" if minutes >= 1440 else "5h"
        found.setdefault(("gemini-" if pool == "gemini" else "3p-") + span, (label or key, window))
    return found


def read_agy() -> dict:
    """Read agy's two pools (Gemini, Claude/GPT) from codexbar's antigravity provider."""
    entry, reason = _codexbar_entry("antigravity")
    out: dict = {"source": "codexbar CLI (antigravity)", "plan": None, "windows": [], "warnings": []}
    if entry is None:
        out["warnings"].append(f"agy unreadable ({reason}) -- current quota is unknown")
        for _, title, pool in AGY_WINDOWS:
            _unknown_window(out, title, pool, "agy unreadable")
        return out
    out["source"] = f"codexbar CLI ({entry.get('source') or 'auto'})"
    usage = entry["usage"]
    out["plan"] = _codexbar_plan(usage)
    _warn_age(out, _parse_iso(usage.get("updatedAt")), "codexbar agy")
    by_id: dict = {}
    unnamed = []
    for item in usage.get("extraRateWindows") or []:
        if not isinstance(item, dict):
            continue
        wid = item.get("id")
        if isinstance(wid, str) and wid and wid not in by_id:
            by_id[wid] = item
        else:
            unnamed.append(item)
    core = _agy_core_windows(entry, usage)
    for suffix, title, pool in AGY_WINDOWS:
        item = by_id.pop(AGY_WINDOW_PREFIX + suffix, None)
        window = item.get("window") if isinstance(item, dict) else None
        if isinstance(window, dict):
            title = item.get("title") if isinstance(item.get("title"), str) and item["title"] else title
        elif suffix in core:
            label, window = core[suffix]
            out["warnings"].append(f"{title}: read from usage ({label}); no summary window")
        else:
            out["warnings"].append(f"{title}: not reported -- unknown")
            _unknown_window(out, title, pool, "not reported")
            continue
        _add_codex_window(out, title, window.get("usedPercent"), _parse_iso(window.get("resetsAt")),
                          window.get("windowMinutes"), pool=pool, suffix=False)
    # Any further window the source returns is shown; it binds for its model.
    for n, item in enumerate(list(by_id.values()) + unnamed, 1):
        window = item.get("window")
        if isinstance(window, dict):
            _add_codex_window(out, str(item.get("title") or item.get("id") or f"extra window {n}"),
                              window.get("usedPercent"), _parse_iso(window.get("resetsAt")),
                              window.get("windowMinutes"), suffix=False)
    _pace_warnings(out, entry, entry.get("rateWindowLabels") or {})
    return out


def _fill_codex(out: dict, limits: dict) -> None:
    out["plan"] = limits.get("plan_type")
    for key, label in (("primary", "primary"), ("secondary", "weekly")):
        window = limits.get(key)
        if isinstance(window, dict):
            _add_codex_window(out, label, window.get("used_percent"),
                              _number(window.get("resets_at")), window.get("window_minutes"))


def _bar(percent: float | None, width: int = 20) -> str:
    if percent is None:
        return "?" * width
    filled = int(round(min(max(percent, 0), 100) / 100 * width))
    return "#" * filled + "." * (width - filled)


RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"


def _usage_color(percent: float | None, invalid: bool = False) -> str:
    """Same usage-based color scheme for both providers."""
    if invalid or percent is None or percent >= 90:
        return RED
    if percent >= 70:
        return YELLOW
    return GREEN


def _paint(text: str, color: str, enabled: bool) -> str:
    return f"{color}{text}{RESET}" if enabled else text


SCHEMA_VERSION = 1
# Model families a window can be scoped to (a weekly Opus window, say). A
# window whose name holds one of these words binds only for that family.
MODEL_FAMILIES = ("opus", "sonnet", "haiku", "fable")


def _window_model(name) -> str | None:
    words = set(str(name or "").lower().replace("_", " ").replace("-", " ").split())
    found = [family for family in MODEL_FAMILIES if family in words]
    return found[0] if len(found) == 1 else None


PROVIDERS = (("claude", "CLAUDE"), ("codex", "CODEX / GPT"), ("agy", "AGY / ANTIGRAVITY"))


def finalize(block: dict) -> dict:
    """Give a provider block the stable --json shape and mark every window valid or unknown.

    Per SKILL.md, a window is unknown (not empty) when it has no percentage,
    its window expired, its source is stale, or it comes from a fallback that
    cannot be verified (the Claude cache after a failed live fetch). A fresh
    --claude-observation reading is valid. A valid window at 100% or more is
    marked full.
    """
    block.setdefault("source", None)
    block.setdefault("plan", None)
    block.setdefault("age_minutes", None)
    block.setdefault("stale", False)
    block.setdefault("warnings", [])
    block.setdefault("windows", [])
    live_failed = bool(block.pop("_live_failed", False))
    for window in block["windows"]:
        reason = window.get("unknown_reason")
        if reason is None:
            if window.get("used_percent") is None:
                reason = "no percentage"
            elif window.get("expired"):
                reason = "window expired"
            elif block["stale"]:
                reason = "stale"
            elif live_failed:
                reason = "live fetch failed"
        window.setdefault("pool", None)
        window.setdefault("model", _window_model(window.get("name")))
        window.setdefault("resets_at", None)
        window.setdefault("resets_in", None)
        window.setdefault("window_minutes", None)
        window.setdefault("expired", False)
        window["unused"] = bool(window.get("unused", False))
        window["valid"] = reason is None
        window["unknown_reason"] = reason
        window["full"] = window["valid"] and window["used_percent"] >= 100
    block["status"] = _status(block["windows"])
    # A model-specific window binds only for its model: it never fills the
    # whole block or pool; it fills its own `models` entry.
    block["full"] = any(w["full"] for w in block["windows"] if w["model"] is None)
    pools: dict = {}
    models: dict = {}
    for window in block["windows"]:
        if window["pool"] is not None:
            pools.setdefault(window["pool"], []).append(window)
        if window["model"] is not None:
            models.setdefault(window["model"], []).append(window)
    block["pools"] = {name: {"status": _status(ws),
                             "full": any(w["full"] for w in ws if w["model"] is None)}
                      for name, ws in pools.items()}
    block["models"] = {name: {"status": _status(ws), "full": any(w["full"] for w in ws)}
                       for name, ws in models.items()}
    return block


def _status(windows: list) -> str:
    valid = sum(1 for w in windows if w["valid"])
    return ("ok" if windows and valid == len(windows)
            else "partial" if valid else "unknown")


def _safe(reader, *args) -> dict:
    """Run a reader; any unexpected failure becomes an unknown block, not a crash."""
    try:
        return reader(*args)
    except Exception as exc:  # noqa: BLE001 - unknown, never a traceback
        return {"source": None, "windows": [],  # finalize() fills the rest
                "warnings": [f"reader failed ({type(exc).__name__}) -- current quota is unknown"]}


def collect(observation: str | None = None, codex_account: str | None = None) -> dict:
    prefetch_codexbar()
    return {
        "schema_version": SCHEMA_VERSION,
        "claude": finalize(_safe(read_claude, observation)),
        "codex": finalize(_safe(read_codex, 40, codex_account)),
        "agy": finalize(_safe(read_agy)),
    }


def render(report: dict, color: bool = False) -> str:
    lines = []
    for key, title in PROVIDERS:
        block = report[key]
        head = title
        if block.get("plan"):
            head += f"  (plan: {block['plan']})"
        if block.get("age_minutes") is not None:
            head += f"  [data {_fmt_delta(block['age_minutes'] * 60)} old]"
        lines.append(_paint(head, BOLD + CYAN, color))

        if not block["windows"]:
            lines.append(_paint("  no data -- unknown", RED, color))
        for window in block["windows"]:
            percent = window["used_percent"]
            shown = f"{percent:>3.0f}%" if percent is not None else "  ?"
            if window["expired"]:
                tail = "WINDOW EXPIRED -- this number is not current"
            elif not window["valid"]:
                tail = f"UNKNOWN ({window['unknown_reason']})"
            elif window["full"]:
                tail = "FULL" + (f" -- resets in: {window['resets_in']}" if window["resets_in"] else "")
            elif window["unused"]:
                tail = "unused (window not started)"
            else:
                tail = f"resets in: {window['resets_in']}" if window["resets_in"] else ""
            band = _usage_color(percent, not window["valid"])
            value = f"{shown}  [{_bar(percent)}]"
            lines.append(
                f"  {window['name']:<22} {_paint(value, band, color)} "
                f"{_paint(tail, DIM if window['valid'] else RED, color)}".rstrip()
            )

        for warning in block["warnings"]:
            lines.append(_paint(f"  ! {warning}", YELLOW, color))
        lines.append("")
    return "\n".join(lines).rstrip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="limit.py",
        description="Show Claude, Codex and agy subscription usage windows on one screen.",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--color", choices=("auto", "always", "never"), default="auto",
        help="ANSI colors (default: auto = only on a TTY, and never when NO_COLOR is set)",
    )
    parser.add_argument(
        "--claude-observation", metavar="PATH", default=None,
        help="optional JSON snapshot of Claude usage written by your own statusline/hook "
             "(see SKILL.md for the schema); used when the live endpoint is unavailable",
    )
    parser.add_argument("--codex-account", metavar="ID", help="select a CodexBar snapshot account ID when several exist")
    args = parser.parse_args(argv)

    report = collect(args.claude_observation, args.codex_account)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    use_color = args.color == "always" or (
        args.color == "auto" and sys.stdout.isatty() and "NO_COLOR" not in os.environ
    )
    print(render(report, color=use_color))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
