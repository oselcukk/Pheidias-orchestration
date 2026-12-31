#!/usr/bin/env python3
"""heighliner: the launcher for Pheidias mode B and mode C lanes.

One file, Python 3 standard library only, data in JSON. The contract it
follows is references/fleet.md (Commands, lane record, lane registry,
worktrees, cleanup, sleep inhibition, stall detection), references/herdr.md
(`hc` rules), references/machines.md and the provider command schema in
providers/*.json (schema version 1).

Commands:
  launch <lane-record>            validate, pre-check, register and start a lane
  check                           run the pre-check alone
  resume <lane> <message-file>    next turn of a discussion lane
  ls                              lane registry combined with `hc ls`
  wait [<lane>] [--job <job>]     wait for a lane or a job; the exit code says why
  clean <job>                     remove a job's worktrees and branches
  adopt <job>                     take a job over from another chef session

Exit codes of `wait` (and of `launch`/`resume` on refusal: 2):
  0 done, 1 failed, 2 usage or refusal, 3 lost (process ended without an exit
  code), 4 stalled, 5 awaiting permission, 6 awaiting answer, 7 quota,
  8 time limit passed (the lane keeps running), 9 check-in timeout (still running).

What is not yet tested against real providers, Herdr or a remote machine is
listed under `untested` in providers/*.json and in the references.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import fnmatch
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROVIDER_SCHEMA = 1          # providers/*.json schema this copy understands
LOCAL_LAYER_SCHEMA = 1       # PHEIDIAS.local.md schema this copy understands
REGISTRY_VERSION = 1
LOCAL_LAYER_NAME = "PHEIDIAS.local.md"

REQUIRED_FIELDS = (
    "name", "job", "project", "repo", "mode", "role", "class", "provider",
    "model", "effort", "machine", "worktree", "permission", "owns",
    "do_not_touch", "sub_agents", "brief", "report",
)
OPTIONAL_FIELDS = ("time_limit", "setup", "secrets")
ROLES = ("worker", "scout", "researcher", "verifier", "adversary", "peer")
PERMISSIONS = ("auto", "read-only", "bypass")
LANE_NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
JOB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

STATES = ("starting", "running", "done", "failed", "awaiting permission", "awaiting answer",
          "lost", "quota")
SETTLED = ("done", "failed", "lost", "quota")   # final states: wait reports them as recorded
EXIT = {
    "done": 0, "failed": 1, "usage": 2, "lost": 3, "stalled": 4,
    "awaiting permission": 5, "awaiting answer": 6, "quota": 7,
    "time limit": 8, "timeout": 9,
}
MAX_LIVE_LANES = 20
STAGGER_SECONDS = 2.0
DEFAULT_STALL_SECONDS = 600
QUOTA_CACHE_SECONDS = 30 * 60   # one quota reading per wave (quota.md)
QUOTA_CACHE_NAME = ".quota.json"
LANE_MARKER = "pheidias-lane"
INHIBITOR_MARKER = "pheidias-awake"
SHELL_AGENTS = ("bash", "zsh", "sh", "fish", "dash", "")

# A lane process waiting on its stdin (fleet.md, stall detection).
STDIN_WAIT_PATTERNS = (
    re.compile(r"reading (additional )?(input|prompt) from stdin", re.I),
    re.compile(r"waiting (for|on) (input|stdin)", re.I),
    re.compile(r"\[y/n\]|\(y/n\)", re.I),
    re.compile(r"press (enter|return) to", re.I),
)
# Used only to classify an already failed exit as a quota stop.
QUOTA_PATTERNS = (
    re.compile(r"(usage|rate) limit (reached|exceeded|hit)", re.I),
    re.compile(r"quota (exceeded|exhausted)", re.I),
)

# The lane process runs inside this POSIX sh wrapper. It records its own PID,
# closes stdin, sends stdout and stderr to the lane log, and writes the exit
# code to a file through a temporary name (the `.log`, `.pid` and `.exit`
# files of herdr.md, Without Herdr). With tee=1 the output also reaches a
# Herdr terminal (through a FIFO outside the vault, removed on every exit).
# The agent runs as a child; TERM, INT and HUP sent to the wrapper are passed
# on to it as TERM, so stopping the recorded PID stops the agent too.
WRAPPER_B = r'''
log=$1; exitf=$2; pidf=$3; tee_out=$4; shift 4
echo $$ > "$pidf.tmp" && mv "$pidf.tmp" "$pidf"
child= fifo=
trap 'if [ -n "$child" ]; then kill -TERM "$child" 2>/dev/null; fi' TERM INT HUP
trap 'if [ -n "$fifo" ]; then rm -f "$fifo"; fi' EXIT
if [ "$tee_out" = 1 ]; then
  fifo=$(mktemp -u "${TMPDIR:-/tmp}/pheidias-lane.XXXXXX") && mkfifo "$fifo" || exit 1
  tee -a "$log" < "$fifo" & teep=$!
  "$@" < /dev/null > "$fifo" 2>&1 & child=$!
else
  "$@" < /dev/null >> "$log" 2>&1 & child=$!
fi
while :; do
  wait "$child"; code=$?
  kill -0 "$child" 2>/dev/null || break
done
if [ "$tee_out" = 1 ]; then wait "$teep"; fi
echo "$code" > "$exitf.tmp"
mv "$exitf.tmp" "$exitf"
'''
# Mode C keeps the terminal as its stdin and screen (herdr.md): the Herdr
# terminal is the lane's log, and heighliner saves its last output with
# `hc read` when the lane ends without a report. `set -m` runs the agent as
# its own process group and gives it the terminal, so the agent CLI is the
# terminal's foreground process: Herdr recognizes it and `hc get` reports its
# status. The wrapper stays its parent and still records the exit code.
WRAPPER_C = r'''
exitf=$2; pidf=$3; shift 4
echo $$ > "$pidf.tmp" && mv "$pidf.tmp" "$pidf"
set -m
"$@"
echo $? > "$exitf.tmp"
mv "$exitf.tmp" "$exitf"
'''
# macOS: `caffeinate -i -w <pid>` bound to the lane process; it also ends
# when the final report file is in place (fleet.md, sleep inhibition).
INHIBIT_MAC = r'''
caffeinate -i -w "$1" & c=$!
trap 'kill "$c" 2>/dev/null; exit 0' TERM INT
while kill -0 "$c" 2>/dev/null; do
  if [ -e "$2" ]; then kill "$c" 2>/dev/null; break; fi
  sleep 5
done
'''
INHIBIT_LOOP = r'''
while kill -0 "$1" 2>/dev/null && [ ! -e "$2" ]; do sleep 5; done
'''


class HeighlinerError(Exception):
    """A refusal or failure with a message for the chef and an exit code."""

    def __init__(self, message: str, code: int = EXIT["usage"]):
        super().__init__(message)
        self.code = code


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_iso(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def say(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(f"heighliner: {message}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Installed copy, local layer and vault
# ---------------------------------------------------------------------------

def script_path() -> Path:
    return Path(__file__).resolve()


def skill_dir(script: Path | None = None) -> Path:
    """The pheidias skill folder: <skill>/scripts/heighliner.py."""
    return (script or script_path()).parents[1]


def installed_vault(script: Path) -> Path | None:
    """<vault>/.agents/skills/pheidias/scripts/heighliner.py -> <vault>."""
    parents = script.parents
    if len(parents) < 5:
        return None
    if (parents[0].name, parents[1].name, parents[2].name, parents[3].name) != (
            "scripts", "pheidias", "skills", ".agents"):
        return None
    return parents[4]


def read_version(script: Path | None = None) -> str:
    """The VERSION stamp of the installed copy (skill folder), else of the
    source checkout it runs from (repo root)."""
    skill = skill_dir(script)
    for stamp in (skill / "VERSION", skill.parents[1] / "VERSION"):
        try:
            text = stamp.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    return "unversioned"


@dataclass
class LocalLayer:
    path: Path
    schema_version: int | None
    settings: dict[str, Any]
    problems: list[str] = field(default_factory=list)

    @property
    def newer_schema(self) -> bool:
        return self.schema_version is not None and self.schema_version > LOCAL_LAYER_SCHEMA

    def machines(self) -> dict[str, Any]:
        value = self.settings.get("machines")
        return value if isinstance(value, dict) else {}


def parse_local_layer(path: Path) -> LocalLayer:
    """Schema version on line 2; heighliner reads only the json block under
    `## Machine settings` (template). Read only: heighliner never writes it."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    problems: list[str] = []
    schema = None
    if len(lines) >= 2:
        m = re.search(r"schema version:\s*(\d+)", lines[1], re.I)
        if m:
            schema = int(m.group(1))
    if schema is None:
        problems.append("no schema version on line 2")
    settings: dict[str, Any] = {}
    m = re.search(r"^##\s+Machine settings\s*$", text, re.M)
    if m:
        block = re.search(r"^```json\s*\n(.*?)^```", text[m.end():], re.M | re.S)
        if block:
            try:
                loaded = json.loads(block.group(1))
                if isinstance(loaded, dict):
                    settings = loaded
                else:
                    problems.append("machine settings block is not a JSON object")
            except json.JSONDecodeError as exc:
                problems.append(f"machine settings block is not valid JSON ({exc.msg})")
    return LocalLayer(path, schema, settings, problems)


@dataclass
class Context:
    """Where heighliner found its vault and local layer, and who is calling."""
    vault: Path | None
    vault_source: str | None
    layer: LocalLayer | None
    skill: Path
    chef_session: str | None
    interval: float = 2.0
    chef_provider: str | None = None

    @property
    def providers_dir(self) -> Path:
        return self.skill / "providers"

    @property
    def roles_dir(self) -> Path:
        return self.skill / "roles"

    @property
    def limit_script(self) -> Path:
        return self.skill.parent / "limit" / "scripts" / "limit.py"

    def settings(self) -> dict[str, Any]:
        return self.layer.settings if self.layer else {}

    def require_vault(self) -> Path:
        if self.vault is None:
            raise HeighlinerError(
                "no vault found: heighliner looks in the vault that holds the installed "
                "skill, then $PHEIDIAS_VAULT (or pass --vault); it never searches upward "
                "from the current directory")
        return self.vault


def find_local_layer(script: Path, env: dict[str, str] | os._Environ,
                     flag_vault: str | None = None) -> tuple[Path | None, str | None, LocalLayer | None]:
    """Search order (SKILL.md): the vault holding the installed skill, then
    $PHEIDIAS_VAULT. An explicit --vault replaces the search. Never the
    current directory or a repository."""
    candidates: list[tuple[str, Path]] = []
    if flag_vault:
        candidates.append(("--vault", Path(flag_vault).expanduser()))
    else:
        inst = installed_vault(script)
        if inst is not None:
            candidates.append(("installed skill", inst))
        if env.get("PHEIDIAS_VAULT"):
            candidates.append(("$PHEIDIAS_VAULT", Path(env["PHEIDIAS_VAULT"]).expanduser()))
    for source, vault in candidates:
        layer_path = vault / LOCAL_LAYER_NAME
        if layer_path.is_file():
            return vault.resolve(), source, parse_local_layer(layer_path)
    for source, vault in candidates:
        if vault.is_dir():
            return vault.resolve(), source, None
    return None, None, None


# Variables a chef CLI sets in the shells it runs commands in. One match names
# the chef's provider; none or several leave it unknown (mode C then asks the
# user for every lane in the vault).
CHEF_ENV = (("claude", "CLAUDECODE"), ("codex", "CODEX_THREAD_ID"))


def detect_chef_provider(flag: str | None, env: dict[str, str] | os._Environ) -> str | None:
    """The chef's provider: --chef-provider, then $PHEIDIAS_CHEF_PROVIDER, then
    exactly one CHEF_ENV variable; else None (unknown)."""
    explicit = (flag or env.get("PHEIDIAS_CHEF_PROVIDER") or "").strip().lower()
    if explicit:
        return explicit
    found = [name for name, var in CHEF_ENV if env.get(var)]
    return found[0] if len(found) == 1 else None


def build_context(args: argparse.Namespace) -> Context:
    script = script_path()
    vault, source, layer = find_local_layer(script, os.environ, getattr(args, "vault", None))
    session = getattr(args, "chef_session", None) or os.environ.get("PHEIDIAS_CHEF_SESSION")
    ctx = Context(vault, source, layer, skill_dir(script), session or None,
                  chef_provider=detect_chef_provider(getattr(args, "chef_provider", None),
                                                     os.environ))
    if layer and layer.newer_schema:
        warn(f"{layer.path} has schema {layer.schema_version}, newer than {LOCAL_LAYER_SCHEMA}: "
             "read only")
    return ctx


# ---------------------------------------------------------------------------
# JSON files
# ---------------------------------------------------------------------------

def read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


@contextlib.contextmanager
def dir_lock(folder: Path):
    """An exclusive flock on a folder: writers of the same lanes/ folder take
    turns (macOS and Linux)."""
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(folder), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def write_json_atomic(path: Path, data: dict[str, Any], *, locked: bool = False) -> None:
    """Write through a unique temporary file in the same folder, then rename.
    Takes the folder lock unless the caller already holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    with (contextlib.nullcontext() if locked else dir_lock(path.parent)):
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------

def load_provider(ctx: Context, name: str) -> dict[str, Any]:
    if not re.fullmatch(r"[a-z0-9_-]+", str(name)):
        raise HeighlinerError(f"unknown provider {name!r}")
    path = ctx.providers_dir / f"{name}.json"
    data = read_json(path)
    if data is None:
        raise HeighlinerError(f"unknown provider {name!r}: no readable {path.name} in providers/")
    version = data.get("schema_version")
    if not isinstance(version, int) or version > PROVIDER_SCHEMA:
        raise HeighlinerError(
            f"providers/{name}.json has schema {version!r}; this copy supports "
            f"{PROVIDER_SCHEMA}: update the skill")
    return data


def available_providers(ctx: Context) -> list[str]:
    return sorted(p.stem for p in ctx.providers_dir.glob("*.json"))


def fill(args: list[str], **values: str) -> list[str]:
    out = []
    for arg in args:
        for key, value in values.items():
            arg = arg.replace("{" + key + "}", value)
        out.append(arg)
    return out


def effort_args(provider: dict[str, Any], model: str, effort: str) -> list[str]:
    spec = provider.get("effort") or {}
    prefixes = spec.get("omit_for_model_prefixes") or []
    if any(model.startswith(p) for p in prefixes):
        return []
    return fill(spec.get("args") or [], effort=effort)


def permission_args(provider: dict[str, Any], permission: str) -> list[str]:
    spec = provider.get("permission") or {}
    if permission == "auto":
        return list(spec.get("default") or [])
    if permission == "read-only":
        lock = spec.get("read_only")
        if lock is None:
            # No lock: the lane runs with the default permission, the prompt
            # says READ-ONLY and `wait` compares the repo before and after.
            return list(spec.get("default") or [])
        return list(lock)
    if permission == "bypass":
        options = spec.get("ask_first") or []
        if not options:
            raise HeighlinerError(f"provider {provider.get('provider')} has no bypass flag")
        return list(options[0])
    raise HeighlinerError(f"unknown permission {permission!r}")


def read_only_report_problem(provider: dict[str, Any], mode: Any, permission: Any) -> str | None:
    """A read-only lock that writes no file (`permission.read_only_writes_report`
    false: Codex's read-only sandbox, Claude's plan mode) leaves the report to
    the provider's last message: a file (`output.last_message_args`) or a key
    of its JSON result (`output.last_message_json_key`). A one-shot (mode B)
    lane has one; an interactive (mode C) lane has neither, so it is refused."""
    spec = provider.get("permission") or {}
    if permission != "read-only" or spec.get("read_only") is None \
            or spec.get("read_only_writes_report") is not False:
        return None
    name = provider.get("provider")
    output = provider.get("output") or {}
    if mode == "C":
        return (f"a read-only mode C lane on {name} cannot deliver its report: its read-only "
                "lock writes no file and an interactive lane leaves no last message; run it "
                "as mode B (the report is saved from the last message) or with permission auto")
    if not (output.get("last_message_args") or output.get("last_message_json_key")):
        return (f"a read-only lane on {name} cannot deliver its report: its read-only lock "
                "writes no file and the provider gives no last message")
    return None


def check_argv_rules(provider: dict[str, Any], argv: list[str],
                     free_text: tuple[str, ...] = ()) -> None:
    """never_args and mutually_exclusive flags. The prompt and message
    tokens (`free_text`) are the user's text, not flags, and are not scanned."""
    flags = [tok for tok in argv if tok not in free_text]
    for banned in provider.get("never_args") or []:
        for tok in flags:
            if tok == banned or ("=" in banned and banned in tok) or tok.startswith(banned + "="):
                raise HeighlinerError(f"command contains {banned!r}, which providers/"
                                      f"{provider.get('provider')}.json never allows")
    for group in (provider.get("permission") or {}).get("mutually_exclusive") or []:
        present = [flag for flag in group if any(t == flag or t.startswith(flag + "=") for t in flags)]
        if len(present) > 1:
            raise HeighlinerError(f"flags {present} cannot be combined for {provider.get('provider')}")


@dataclass
class Command:
    argv: list[str]
    cwd: Path
    unset: list[str]


INTERACTIVE_PARTS = ("model", "effort", "workdir", "extra_dir", "permission")


def build_command(provider: dict[str, Any], *, model: str, effort: str, permission: str,
                  prompt: str, workdir: Path, extra_dirs: list[Path],
                  output_file: Path | None, interactive: bool = False) -> Command:
    """argv for a lane from providers/<name>.json (schema v1). The process is
    started in `workdir` when the provider has no working-folder flag. Mode C
    (`interactive`) uses the provider's `interactive` command: no one-shot
    flag and no output format, only the parts it lists."""
    name = provider.get("provider")
    if interactive:
        spec = provider.get("interactive")
        if not isinstance(spec, dict) or not spec.get("argv"):
            raise HeighlinerError(f"provider {name} has no interactive command "
                                  "(no `interactive` in its JSON): it cannot run a mode C lane")
        argv = list(spec["argv"])
        prompt_spec = spec.get("prompt") or {}
        parts = set(spec.get("parts") if spec.get("parts") is not None else INTERACTIVE_PARTS)
    else:
        argv = list(provider.get("base_argv") or [provider["binary"]])
        prompt_spec = provider.get("prompt") or {}
        parts = set(INTERACTIVE_PARTS)
    prompt_args = fill(prompt_spec.get("args") or ["{prompt}"], prompt=prompt)
    if prompt_spec.get("position") == "start":
        argv += prompt_args
    if "model" in parts:
        argv += fill((provider.get("model") or {}).get("args") or [], model=model)
    if "effort" in parts:
        argv += effort_args(provider, model, effort)
    if "workdir" in parts:
        argv += fill((provider.get("workdir") or {}).get("args") or [], dir=str(workdir))
    if extra_dirs:
        spec_dir = provider.get("extra_dir") if "extra_dir" in parts else None
        if not spec_dir:
            raise HeighlinerError(
                f"provider {name} cannot attach a second folder "
                "(no extra_dir in its JSON)")
        dirs = extra_dirs if spec_dir.get("repeatable") else extra_dirs[:1]
        for d in dirs:
            argv += fill(spec_dir.get("args") or [], dir=str(d))
    if "permission" in parts:
        argv += permission_args(provider, permission)
    if not interactive:
        output = provider.get("output") or {}
        argv += list(output.get("format_args") or [])
        if output.get("last_message_args") and output_file is not None:
            argv += fill(output["last_message_args"], output_file=str(output_file))
    if prompt_spec.get("position") != "start":
        argv += prompt_args
    check_argv_rules(provider, argv, (prompt,))
    return Command(argv, workdir, list((provider.get("env") or {}).get("unset") or []))


def build_resume_command(provider: dict[str, Any], *, session_id: str, model: str,
                         effort: str, permission: str, message: str, workdir: Path,
                         output_file: Path | None = None,
                         extra_dirs: list[Path] | None = None) -> Command:
    """The next turn of a session, with the lane's recorded model, effort,
    permission and extra folders (the report folder outside the working
    folder). A resume command that takes other permission or extra-folder
    flags than the first turn names them in `resume.permission` and
    `resume.extra_dir` (same shapes as `permission` and `extra_dir`)."""
    spec = provider.get("resume") or {}
    if not spec.get("argv"):
        raise HeighlinerError(f"provider {provider.get('provider')} has no resume command")
    argv = fill(spec["argv"], session_id=session_id, prompt=message)
    omit = set(spec.get("omit_on_resume") or [])
    if "model" not in omit:
        argv += fill((provider.get("model") or {}).get("args") or [], model=model)
    if "effort" not in omit:
        argv += effort_args(provider, model, effort)
    if extra_dirs and "extra_dir" not in omit:
        spec_dir = spec.get("extra_dir") or provider.get("extra_dir")
        if spec_dir:
            dirs = extra_dirs if spec_dir.get("repeatable") else extra_dirs[:1]
            for d in dirs:
                argv += fill(spec_dir.get("args") or [], dir=str(d))
    if "permission" not in omit:
        rules = dict(provider, permission=spec["permission"]) if spec.get("permission") \
            else provider
        argv += permission_args(rules, permission)
    output = provider.get("output") or {}
    argv += list(output.get("format_args") or [])
    if output.get("last_message_args") and output_file is not None:
        argv += fill(output["last_message_args"], output_file=str(output_file))
    if not spec.get("prompt_in_argv"):
        argv.append(message)
    check_argv_rules(provider, argv, (message,))
    return Command(argv, workdir, list((provider.get("env") or {}).get("unset") or []))


def redact(argv: list[str], *secrets: str) -> list[str]:
    return ["<prompt>" if a in secrets else a for a in argv]


# ---------------------------------------------------------------------------
# Lane record
# ---------------------------------------------------------------------------

def as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [p.strip() for p in re.split(r"[,\n]", value) if p.strip()]
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value)]


def setup_list(value: Any) -> list[str]:
    """setup: one command string or a list of command strings."""
    if not value:
        return []
    return [value] if isinstance(value, str) else [str(v) for v in value]


def parse_duration(value: Any) -> int | None:
    """time_limit: seconds as a number of minutes, or a string like 90s, 30m, 2h."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(value)
    if isinstance(value, (int, float)):
        return int(value * 60)
    if not isinstance(value, str):
        raise ValueError(value)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*", value)
    if not m:
        raise ValueError(value)
    number, unit = float(m.group(1)), m.group(2) or "m"
    return int(number * {"s": 1, "m": 60, "h": 3600}[unit])


def report_path_of(record: dict[str, Any]) -> str | None:
    report = record.get("report")
    if isinstance(report, dict):
        path = report.get("path")
        return path if isinstance(path, str) else None
    return report if isinstance(report, str) else None


def is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def plain_relative(rel: str) -> bool:
    """A relative path without `..`, `~` or an absolute start."""
    return (bool(rel) and not rel.startswith(("/", "~"))
            and ".." not in Path(rel).parts)


STRING_FIELDS = ("name", "job", "project", "repo", "mode", "role", "provider", "model",
                 "effort", "machine", "permission", "brief")


def type_problems(record: dict[str, Any]) -> list[str]:
    """Fields of the wrong JSON type, named, so nothing below trips on them."""
    problems = []
    for key in STRING_FIELDS:
        if key in record and record[key] is not None and not isinstance(record[key], str):
            problems.append(f"{key}: must be a string, not {type(record[key]).__name__}")
    if "class" in record and record["class"] is not None and (
            isinstance(record["class"], bool) or not isinstance(record["class"], (int, str))):
        problems.append(f"class: must be a number, not {type(record['class']).__name__}")
    for key in ("owns", "do_not_touch", "setup", "secrets"):
        value = record.get(key)
        if value is not None and not isinstance(value, str) and not is_str_list(value):
            problems.append(f"{key}: must be a string or a list of strings")
    report = record.get("report")
    if report is not None and not isinstance(report, (str, dict)):
        problems.append("report: must be a path string or an object with 'path'")
    elif isinstance(report, dict) and not isinstance(report.get("path"), str):
        problems.append("report.path: must be a string")
    elif isinstance(report, dict) and report.get("format") is not None and not isinstance(
            report.get("format"), str):
        problems.append("report.format: must be a string")
    limit = record.get("time_limit")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, (int, float, str))):
        problems.append("time_limit: must be minutes or a string like 30m")
    return problems


def validate_record(ctx: Context, record: dict[str, Any], *, confirm_effort: bool = False,
                    confirm_permission: bool = False) -> list[str]:
    """All problems with a lane record; empty means it may launch."""
    problems: list[str] = []
    # `owns` may be present but empty ([], null or ""): allowed on a read-only
    # lane, refused below on a lane that may write.
    missing = [f for f in REQUIRED_FIELDS
               if f not in record or (f != "owns" and (record[f] is None or record[f] == ""))]
    if missing:
        problems.append("missing required field(s): " + ", ".join(missing))
    unknown = sorted(set(record) - set(REQUIRED_FIELDS) - set(OPTIONAL_FIELDS))
    if unknown:
        problems.append("unknown field(s): " + ", ".join(unknown))
    wrong_type = type_problems(record)
    if wrong_type:
        return problems + wrong_type
    name = record.get("name")
    if name is not None:
        if not LANE_NAME_RE.fullmatch(name):
            problems.append(f"name {name!r}: 1 to 32 characters of a-z 0-9 - _")
        elif name == "main":
            problems.append("name 'main' is reserved for the merge branch pheidias/<job>/main")
    job = record.get("job")
    if job is not None and not JOB_NAME_RE.fullmatch(job):
        problems.append(f"job {job!r}: letters, digits, '.', '-', '_' only")
    project = record.get("project")
    if project and not plain_relative(project):
        problems.append(f"project {project!r}: a folder path relative to the vault, without '..'")
    if "mode" in record and record["mode"] not in ("B", "C"):
        problems.append(f"mode {record['mode']!r}: must be B or C")
    if "role" in record and record["role"] not in ROLES:
        problems.append(f"role {record['role']!r}: one of {', '.join(ROLES)}")
    for key in ("worktree", "sub_agents"):
        if key in record and not isinstance(record[key], bool):
            problems.append(f"{key}: must be true or false")
    if "permission" in record and record["permission"] not in PERMISSIONS:
        problems.append(f"permission {record['permission']!r}: one of {', '.join(PERMISSIONS)}")
    if record.get("permission") == "bypass" and not confirm_permission:
        problems.append("permission 'bypass' skips all permission checks: ask the user, "
                        "then pass --confirm-permission")
    if "class" in record and not re.fullmatch(r"\d+", str(record["class"])):
        problems.append(f"class {record['class']!r}: a class number from the class table")
    if not report_path_of(record) and "report" in record:
        problems.append("report: needs a path (a string, or an object with 'path')")
    if "owns" in record and not as_list(record["owns"]) and record.get("permission") != "read-only":
        problems.append("owns: empty; only a read-only lane may have no OWNS")
    if record.get("do_not_touch") not in (None, "") and not as_list(record["do_not_touch"]):
        problems.append("do_not_touch: empty")
    try:
        parse_duration(record.get("time_limit"))
    except ValueError:
        problems.append(f"time_limit {record.get('time_limit')!r}: minutes, or e.g. 90s, 30m, 2h")
    if record.get("setup") and record.get("worktree") is not True:
        problems.append("setup runs only in the lane's worktree; worktree is false")
    if record.get("secrets") and record.get("worktree") is not True:
        problems.append("secrets are copied only into the lane's worktree; worktree is false")
    for rel in as_list(record.get("secrets")):
        if not plain_relative(rel):
            problems.append(f"secret {rel!r}: a path inside the repo")
    setup = setup_list(record.get("setup"))
    if setup:
        allowed = ctx.settings().get("worktree_setup")
        if allowed is None:
            allowed = []
        if not is_str_list(allowed):
            problems.append("the local layer's worktree_setup must be a list of command "
                            "strings; no setup command runs until it is")
        else:
            extra = [c for c in setup if c not in allowed]
            if extra:
                problems.append("setup commands not in the local layer's worktree_setup: "
                                + "; ".join(map(str, extra)))
    provider_name = record.get("provider")
    if provider_name:
        try:
            provider = load_provider(ctx, provider_name)
        except HeighlinerError as exc:
            problems.append(str(exc))
        else:
            effort = record.get("effort")
            spec = provider.get("effort") or {}
            levels = spec.get("levels")
            if effort and levels is not None and effort not in levels:
                problems.append(f"effort {effort!r}: {provider_name} accepts {', '.join(levels)}")
            if effort in (spec.get("explicit_request_only") or []) and not confirm_effort:
                problems.append(f"effort {effort!r} on {provider_name} is used only on the "
                                "user's explicit request: pass --confirm-effort once they asked")
            if record.get("mode") == "C" and not isinstance(provider.get("interactive"), dict):
                problems.append(f"{provider_name} has no interactive command: it cannot run "
                                "a mode C lane")
            problem = read_only_report_problem(provider, record.get("mode"),
                                               record.get("permission"))
            if problem:
                problems.append(problem)
            if record.get("sub_agents") is True and \
                    (provider.get("capabilities") or {}).get("sub_agents") is False:
                problems.append(f"sub_agents: {provider_name} cannot open sub-agents")
    role = record.get("role")
    if role in ROLES and not (ctx.roles_dir / f"{role}.md").is_file():
        problems.append(f"roles/{role}.md is missing from the installed skill")
    return problems


def load_record(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise HeighlinerError(f"cannot read lane record {path}: {exc.strerror}")
    except json.JSONDecodeError as exc:
        raise HeighlinerError(f"lane record {path} is not valid JSON: {exc.msg} "
                              f"(line {exc.lineno})")
    if not isinstance(data, dict):
        raise HeighlinerError(f"lane record {path} must be a JSON object")
    return data


# A skill-relative path in a role's text, such as `references/briefs.md`.
SKILL_PATH_RE = re.compile(r"(?<![\w./-])(references|roles|providers|scripts)/")


def role_text(ctx: Context, role: str, skill_on_host: str | None = None) -> str:
    """The role's fixed text, read directly from roles/ (herdr.md, Roles).
    Its skill-relative paths become absolute paths of the skill on the
    lane's machine (`skill_on_host`): a lane does not start in the skill."""
    text = (ctx.roles_dir / f"{role}.md").read_text(encoding="utf-8")
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            text = text[end + 4:]
    text = re.sub(r"\s*<!--.*?-->", "", text)
    base = (skill_on_host or str(ctx.skill)).rstrip("/")
    text = SKILL_PATH_RE.sub(lambda m: f"{base}/{m.group(1)}/", text)
    return text.strip()


def compose_prompt(ctx: Context, record: dict[str, Any], brief: str,
                   skill_on_host: str | None = None, report: str | None = None,
                   read_only_by_brief: bool = False, questions: str | None = None) -> str:
    """Role text, then the lane marker, then the brief. The marker carries the
    record's OWNS, DO-NOT-TOUCH and sub-agent permission, and names the
    report's absolute path on the lane's machine (`report`): a lane that does
    not know it writes its report somewhere heighliner never looks. A
    read-only lane on a provider without a read-only lock
    (`read_only_by_brief`) gets an explicit READ-ONLY line, which leaves it
    its report and the job's questions file (`questions`)."""
    owns = ", ".join(as_list(record.get("owns"))) or "nothing (read-only)"
    dnt = ", ".join(as_list(record.get("do_not_touch"))) or "nothing"
    subs = "allowed" if record.get("sub_agents") is True else "not allowed"
    marker = (f"[Pheidias lane] You were launched by heighliner as lane `{record['name']}` "
              f"of job `{record['job']}` (mode {record['mode']}). You are a lane, not the "
              f"chef: follow your brief. OWNS: {owns}. DO-NOT-TOUCH: {dnt}. "
              f"Sub-agents: {subs}.")
    if report:
        marker += f" Write your report to {report}."
    if read_only_by_brief:
        allowed = "your report" + (f" and {questions}" if questions else
                                   " and the job's questions.md")
        marker += (" READ-ONLY: do not create, edit, move or delete any file except "
                   f"{allowed}.")
    return (f"{role_text(ctx, record['role'], skill_on_host)}\n\n{marker}\n\n"
            f"{brief.strip()}\n")


# ---------------------------------------------------------------------------
# Hosts: local or a remote machine through `hc exec --on`
# ---------------------------------------------------------------------------

class Host:
    """File and process access on the machine a lane runs on."""

    name = "local"

    def run(self, argv: list[str], cwd: Path | str | None = None,
            timeout: float | None = 60) -> subprocess.CompletedProcess:
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=timeout)

    def exists(self, path: str) -> bool:
        return Path(path).exists()

    def read(self, path: str) -> str | None:
        try:
            return Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def mtime(self, path: str) -> float | None:
        try:
            return Path(path).stat().st_mtime
        except OSError:
            return None

    def tail(self, path: str, size: int = 4096) -> str:
        try:
            with open(path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - size))
                return fh.read().decode("utf-8", errors="replace")
        except OSError:
            return ""

    def head(self, path: str, size: int = 4096, offset: int = 0) -> str:
        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                return fh.read(size).decode("utf-8", errors="replace")
        except OSError:
            return ""

    def size(self, path: str) -> int:
        try:
            return os.path.getsize(path)
        except OSError:
            return 0

    def home(self) -> str:
        return str(Path.home())

    def remove(self, path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    def command_of(self, pid: int) -> str | None:
        """The process's command line, "" when it is gone, None when unknown."""
        try:
            proc = self.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def pid_alive(self, pid: int | None, marker: str | None = None) -> bool:
        """Whether `pid` runs; with `marker`, also that it is still our process
        (its command line carries the marker), so a reused PID does not count."""
        if not pid:
            return False
        try:
            os.waitpid(pid, os.WNOHANG)  # reap if it happens to be our child
        except (ChildProcessError, OSError):
            pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        if marker:
            command = self.command_of(pid)
            if command is not None and marker not in command:
                return False
        return True

    def symlink_free(self, root: str, rel: str) -> bool:
        """No component of root/rel below root is a symbolic link."""
        path = root
        for part in Path(rel).parts:
            path = os.path.join(path, part)
            if os.path.islink(path):
                return False
        return True


class RemoteHost(Host):
    """A machine from the local layer, reached only through Herdr. Not yet tested."""

    def __init__(self, name: str):
        self.name = name

    def run(self, argv, cwd=None, timeout=120):
        inner = shlex.join(argv)
        if cwd is not None:
            inner = f"cd {shlex.quote(str(cwd))} && {inner}"
        return subprocess.run(["hc", "exec", "--on", self.name, "sh", "-c", inner],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=timeout)

    def _sh(self, script: str, *args: str) -> subprocess.CompletedProcess:
        return self.run(["sh", "-c", script, "sh", *args])

    def exists(self, path):
        return self._sh('[ -e "$1" ]', path).returncode == 0

    def read(self, path):
        proc = self._sh('cat "$1"', path)
        return proc.stdout if proc.returncode == 0 else None

    def mtime(self, path):
        proc = self._sh('stat -c %Y "$1" 2>/dev/null || stat -f %m "$1"', path)
        try:
            return float(proc.stdout.strip())
        except ValueError:
            return None

    def tail(self, path, size=4096):
        proc = self._sh('tail -c "$2" "$1"', path, str(size))
        return proc.stdout if proc.returncode == 0 else ""

    def head(self, path, size=4096, offset=0):
        proc = self._sh('tail -c +"$3" "$1" | head -c "$2"', path, str(size), str(offset + 1))
        return proc.stdout if proc.returncode == 0 else ""

    def size(self, path):
        proc = self._sh('wc -c < "$1"', path)
        try:
            return int(proc.stdout.strip())
        except ValueError:
            return 0

    def remove(self, path):
        self._sh('rm -f "$1"', path)

    def pid_alive(self, pid, marker=None):
        if not pid or self._sh('kill -0 "$1"', str(pid)).returncode != 0:
            return False
        if marker:
            command = self.command_of(pid)
            if command is not None and marker not in command:
                return False
        return True

    def symlink_free(self, root, rel):
        script = ('set -f; p=$1; IFS=/; for c in $2; do [ -z "$c" ] && continue; '
                  'p="$p/$c"; [ -L "$p" ] && exit 1; done; exit 0')
        return self._sh(script, root, rel).returncode == 0

    def home(self) -> str:
        if self.name not in _REMOTE_HOMES:
            proc = self._sh('printf %s "$HOME"')
            if proc.returncode != 0 or not proc.stdout:
                raise HeighlinerError(f"cannot reach machine {self.name} through hc")
            _REMOTE_HOMES[self.name] = proc.stdout
        return _REMOTE_HOMES[self.name]


_REMOTE_HOMES: dict[str, str] = {}


def expand_home(path: str, host: Host) -> str:
    """`~` and `~/...` in a path from the local layer, on the lane's machine."""
    if path == "~" or path.startswith("~/"):
        return host.home() + path[1:]
    return path


def host_for(machine: str) -> Host:
    return Host() if machine == "local" else RemoteHost(machine)


# ---------------------------------------------------------------------------
# Herdr (`hc`)
# ---------------------------------------------------------------------------

def hc_path() -> str | None:
    return shutil.which("hc")


def chef_in_herdr() -> bool:
    """True when the chef itself runs in a Herdr terminal. Herdr sets
    HC_TERMINAL_ID in its terminals; an installed `hc` alone says nothing. The
    Claude desktop app is never in Herdr, even if it inherited the variable."""
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT") == "claude-desktop":
        return False
    return bool(os.environ.get("HC_TERMINAL_ID"))


def pick_runner(mode: str, machine: str, choice: str | None = None) -> str:
    """"herdr" or "background" (fleet.md, Where lanes run). Lanes follow the
    chef: Herdr inside Herdr, background processes elsewhere. `choice` is
    --runner; a remote lane always runs in the remote machine's Herdr."""
    if machine != "local":
        if choice == "background":
            raise HeighlinerError("a remote lane runs through hc --on: --runner background "
                                  "is for local lanes")
        if not hc_path():
            raise HeighlinerError("a remote lane runs through hc --on; hc is not on PATH")
        return "herdr"
    if choice == "herdr" and not hc_path():
        raise HeighlinerError("--runner herdr needs Herdr; hc is not on PATH")
    runner = choice or ("herdr" if hc_path() and chef_in_herdr() else "background")
    if mode == "C" and runner != "herdr":
        if not hc_path():
            raise HeighlinerError("mode C needs Herdr; hc is not on PATH")
        raise HeighlinerError("mode C needs Herdr and this chef does not run in it: use a mode B "
                              "lane, or pass --runner herdr if the user asked for a Herdr terminal")
    return runner


def hc_json(args: list[str]) -> Any:
    try:
        proc = subprocess.run(["hc", *args, "--json"], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def hc_terminals() -> list[dict[str, Any]]:
    if not hc_path():
        return []
    data = hc_json(["ls"])
    if isinstance(data, dict) and isinstance(data.get("terminals"), list):
        return [t for t in data["terminals"] if isinstance(t, dict)]
    return []


def agent_state(status: Any) -> str | None:
    """The agent's state from a Herdr `status`: `hc get` gives an object
    (`{"app": ..., "state": "blocked", "kind": "permission", ...}`), `hc ls` a
    word. None when Herdr does not recognize an agent in the terminal."""
    if isinstance(status, dict):
        status = status.get("state")
    return status if isinstance(status, str) and status else None


def hc_status(terminal: str) -> str | None:
    """The agent state of `hc get <terminal>`; never the terminal's own
    `state` (live, finished), which says nothing about the agent."""
    data = hc_json(["get", terminal])
    if isinstance(data, dict):
        inner = data.get("terminal") if isinstance(data.get("terminal"), dict) else data
        return agent_state(inner.get("status"))
    return None


def hc_read(terminal: str) -> str | None:
    """The terminal's screen and history (`hc read`), or None."""
    try:
        proc = subprocess.run(["hc", "read", terminal], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def hc_run(*, name: str, cwd: str, machine: str, outlive: bool,
           argv: list[str]) -> str:
    cmd = ["hc", "run", "--bg", "--json", "--name", name, "--cwd", cwd]
    if machine != "local":
        cmd += ["--on", machine]
    if outlive:
        cmd.append("--outlive-parent")
    cmd += ["--", *argv]
    proc = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          timeout=60)
    if proc.returncode != 0:
        raise HeighlinerError(f"hc run failed (exit {proc.returncode}): "
                              f"{(proc.stderr or proc.stdout).strip()}", EXIT["failed"])
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        inner = data.get("terminal") if isinstance(data.get("terminal"), dict) else data
        address = inner.get("address") or inner.get("name")
        if address:
            return str(address)
    return name


# ---------------------------------------------------------------------------
# Pre-check
# ---------------------------------------------------------------------------

OK, FAIL, UNKNOWN = "ok", "fail", "could not read"


@dataclass
class CheckResult:
    item: str
    result: str
    detail: str = ""

    def line(self) -> str:
        return f"{self.result:<15} {self.item}" + (f": {self.detail}" if self.detail else "")


def provider_version(provider: dict[str, Any], host: Host | None = None) -> tuple[str, str]:
    """The provider CLI's version on the lane's machine."""
    host = host or Host()
    binary = provider.get("binary") or provider.get("provider")
    version_args = provider.get("version_args") or ["--version"]
    try:
        if isinstance(host, RemoteHost):
            proc = host.run(["sh", "-c", 'command -v "$1" >/dev/null 2>&1 || exit 127; '
                             'exec "$@"', "sh", binary, *version_args], timeout=60)
            if proc.returncode == 127:
                return FAIL, f"{binary} not found on {host.name}"
        else:
            if not shutil.which(binary):
                return FAIL, f"{binary} not found on PATH"
            proc = host.run([binary, *version_args], timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return UNKNOWN, f"version command failed ({type(exc).__name__})"
    out = (proc.stdout or proc.stderr).strip().splitlines()
    if proc.returncode != 0 or not out:
        return UNKNOWN, f"version command exit {proc.returncode}"
    return OK, out[0].strip()


_QUOTA_CACHE: dict[str, Any] = {}
_QUOTA_READ_AT: dict[str, float] = {}     # when the reading in _QUOTA_CACHE was taken


def limit_script_on(ctx: Context, machine: str) -> str | None:
    """limit.py of the limit skill on the lane's machine: beside this copy
    locally, in the machine's vault remotely (install.py layout)."""
    if machine == "local":
        return str(ctx.limit_script) if ctx.limit_script.is_file() else None
    try:
        path = os.path.join(remote_root(ctx, machine, "vault"), ".agents", "skills", "limit",
                            "scripts", "limit.py")
        return path if RemoteHost(machine).exists(path) else None
    except (HeighlinerError, OSError, subprocess.TimeoutExpired):
        return None


def run_limit(ctx: Context, machine: str = "local") -> dict[str, Any] | None:
    """`limit.py --json` run on the lane's machine, so the quota read is that
    machine's login."""
    script = limit_script_on(ctx, machine)
    if script is None:
        return None
    try:
        if machine == "local":
            proc = subprocess.run([sys.executable, script, "--json", "--color", "never"],
                                  capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                  timeout=90)
        else:
            proc = RemoteHost(machine).run(["python3", script, "--json", "--color", "never"],
                                           timeout=150)
        if proc.returncode == 0:
            loaded = json.loads(proc.stdout)
            return loaded if isinstance(loaded, dict) else None
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        pass
    return None


def read_quota(ctx: Context, cache_dir: Path | None = None,
               machine: str = "local") -> dict[str, Any] | None:
    """Output of the limit skill (`limit.py --json`) on `machine`, or None.

    quota.md asks for one reading per wave: with `cache_dir` (the job folder)
    a reading younger than 30 minutes is reused from `<job>/.quota.json`
    (`.quota-<machine>.json` for a remote machine). Without it
    (`heighliner check`) the reading is always fresh."""
    if machine in _QUOTA_CACHE:
        return _QUOTA_CACHE[machine]
    name = QUOTA_CACHE_NAME if machine == "local" else f".quota-{machine}.json"
    cache = cache_dir / name if cache_dir is not None else None
    if cache is not None:
        cached = read_json(cache)
        read_at = cached.get("read_at") if cached else None
        if (isinstance(read_at, (int, float)) and 0 <= time.time() - read_at < QUOTA_CACHE_SECONDS
                and isinstance(cached.get("data"), dict)):
            _QUOTA_CACHE[machine] = cached["data"]
            _QUOTA_READ_AT[machine] = read_at
            return cached["data"]
    data = run_limit(ctx, machine)
    _QUOTA_CACHE[machine] = data
    _QUOTA_READ_AT[machine] = time.time()
    if cache is not None and data is not None:
        with contextlib.suppress(OSError):
            write_json_atomic(cache, {"read_at": time.time(), "data": data})
    return data


QUOTA_KEYS = {"antigravity": ("antigravity", "agy")}


def quota_pool(provider: dict[str, Any], model: str | None) -> str | None:
    """agy holds two pools (limit skill): Gemini models draw on `gemini`,
    Claude and GPT models on `claude-gpt`."""
    if provider.get("quota_provider") != "antigravity" or not model:
        return None
    return "gemini" if model.lower().startswith("gemini") else "claude-gpt"


def window_binds(window: dict[str, Any], model: str | None) -> bool:
    """A window binds a lane unless it belongs to one model (limit.py's
    `model`, such as a weekly opus window) that is not the lane's model.
    Without a model (`check` without --model) a model's window binds nothing."""
    family = window.get("model")
    if not isinstance(family, str) or not family:
        return True
    return bool(model) and family.lower() in re.split(r"[^a-z0-9]+", model.lower())


def quota_block(ctx: Context, provider: dict[str, Any], cache_dir: Path | None,
                machine: str) -> tuple[dict[str, Any] | None, CheckResult | None]:
    """The provider's block of the limit.py reading on `machine`, or the
    "could not read" result that explains why there is none."""
    key = provider.get("quota_provider")
    label = f"quota {provider.get('provider')}" + (f" on {machine}" if machine != "local" else "")
    if not key:
        return None, CheckResult(label, UNKNOWN, "no quota reader for this provider")
    if machine == "local" and not ctx.limit_script.is_file():
        return None, CheckResult(label, UNKNOWN, "limit skill not installed beside pheidias")
    if machine != "local" and limit_script_on(ctx, machine) is None:
        return None, CheckResult(label, UNKNOWN, f"limit skill not installed in {machine}'s vault")
    data = read_quota(ctx, cache_dir, machine)
    if data is None:
        return None, CheckResult(label, UNKNOWN, "limit.py gave no readable output")
    for k in QUOTA_KEYS.get(key, (key,)):
        if isinstance(data.get(k), dict):
            return data[k], None
    return None, CheckResult(label, UNKNOWN, f"no {key!r} block in limit.py output")


def reading_age(machine: str) -> str:
    """ ", read N min ago" for a reading reused from the job's quota cache."""
    read_at = _QUOTA_READ_AT.get(machine)
    if read_at is None:
        return ""
    minutes = int((time.time() - read_at) // 60)
    return f"; reading from {minutes} min ago" if minutes >= 1 else ""


def quota_check(ctx: Context, provider: dict[str, Any], cache_dir: Path | None = None,
                model: str | None = None, machine: str = "local",
                block: dict[str, Any] | None = None) -> CheckResult:
    """ok only when the windows that bind the lane (its pool on agy, without
    other models' windows) all read valid and none is full; a full binding
    window is a fail; anything unknown is "could not read" (quota.md: unknown
    is not empty). Reads limit.py --json schema 1: block `status`, `full`,
    `pools`, and per window `used_percent`, `valid`, `full`, `pool`, `model`."""
    label = f"quota {provider.get('provider')}" + (f" on {machine}" if machine != "local" else "")
    if block is None:
        block, problem = quota_block(ctx, provider, cache_dir, machine)
        if problem is not None:
            return problem
    age = reading_age(machine)
    pool = quota_pool(provider, model)
    in_pool = [w for w in block.get("windows") or [] if isinstance(w, dict)
               and (pool is None or w.get("pool") == pool)]
    windows = [w for w in in_pool if window_binds(w, model)]
    other = [w for w in in_pool if not window_binds(w, model)]
    full = []
    for w in windows:
        used = w.get("used_percent")
        if w.get("full") is True or (w.get("valid") is True and isinstance(used, (int, float))
                                     and not isinstance(used, bool) and used >= 100):
            full.append(f"{w.get('name') or 'window'} at {used if used is not None else 100}%")
    note = "".join(f"; {w.get('name') or 'window'} binds only {w.get('model')} lanes"
                   for w in other if w.get("full") is True)
    pools = block.get("pools") if isinstance(block.get("pools"), dict) else {}
    if pool is not None:
        label = f"{label} ({pool} pool)"
        entry = pools.get(pool) if isinstance(pools.get(pool), dict) else None
        if entry is None:
            return CheckResult(label, UNKNOWN, f"no {pool!r} pool in limit.py output")
        # The windows decide when there are any: an older limit.py also counted
        # other models' windows in the pool's `full`.
        if full or (not in_pool and entry.get("full") is True):
            return CheckResult(label, FAIL, "full: " + (", ".join(full) or pool) + age)
        if windows and all(w.get("valid") is True for w in windows):
            return CheckResult(label, OK, "ok" + note + age)
        if not in_pool and entry.get("status") == "ok":
            return CheckResult(label, OK, "ok" + age)
        return CheckResult(label, UNKNOWN, str(entry.get("status") or "unknown") + note + age)
    if full or (not in_pool and block.get("full") is True):
        return CheckResult(label, FAIL, "full: " + (", ".join(full) or "a window") + age)
    if windows and all(w.get("valid") is True for w in windows):
        return CheckResult(label, OK, "ok" + note + age)
    status = block.get("status")
    if not in_pool and status == "ok":
        return CheckResult(label, OK, "ok" + age)
    detail = str(status or block.get("_error") or "unknown")
    if windows and any(w.get("valid") is True for w in windows) or status == "partial":
        detail = "partial: some windows are unknown"
    return CheckResult(label, UNKNOWN, detail + note + age)


# Sources whose reading shows the provider's current login: the codexbar CLI
# and the provider's own usage endpoint. A cache, an observation file or
# session files show usage but not who is signed in now (limit SKILL.md).
LIVE_SOURCE_RE = re.compile(r"^(codexbar CLI|https?://)", re.I)


def login_check(name: str, where: str, block: dict[str, Any] | None) -> CheckResult:
    item = f"login {name}{where}"
    if block is None:
        return CheckResult(item, UNKNOWN, "not checked without a quota reading")
    source = str(block.get("source") or "unknown source")
    if LIVE_SOURCE_RE.match(source) and not block.get("stale") \
            and any(isinstance(w, dict) and w.get("valid") is True
                    for w in block.get("windows") or []):
        return CheckResult(item, OK, f"live quota reading ({source})")
    return CheckResult(item, UNKNOWN, f"quota came from {source}, which does not show the "
                                      "current login")


def machine_check(ctx: Context, machine: str) -> CheckResult:
    conf = ctx.layer.machines().get(machine) if ctx.layer else None
    label = f"machine {machine}"
    if not isinstance(conf, dict):
        return CheckResult(label, FAIL, "not in the local layer's machine settings")
    missing = [k for k in ("vault", "repos") if not isinstance(conf.get(k), str) or not conf.get(k)]
    if missing:
        return CheckResult(label, FAIL, "missing " + ", ".join(missing))
    if not hc_path():
        return CheckResult(label, FAIL, "remote lanes run through hc --on; hc not on PATH")
    try:
        RemoteHost(machine).home()
    except (HeighlinerError, OSError, subprocess.TimeoutExpired):
        return CheckResult(label, FAIL, "not reachable through hc exec --on")
    return CheckResult(label, OK, "reachable through hc")


def precheck(ctx: Context, *, provider: dict[str, Any] | None, machine: str = "local",
             mode: str = "B", cache_dir: Path | None = None,
             model: str | None = None) -> list[CheckResult]:
    results: list[CheckResult] = []
    providers = [provider] if provider else [load_provider(ctx, n) for n in available_providers(ctx)]
    # Provider version, login and quota are measured on the lane's machine.
    host = host_for(machine)
    where = "" if machine == "local" else f" on {machine}"
    reachable = machine == "local" or machine_check(ctx, machine).result == OK
    for prov in providers:
        name = prov.get("provider")
        if not reachable:
            results.append(CheckResult(f"provider {name}{where}", UNKNOWN,
                                       "machine not reachable"))
            continue
        state, detail = provider_version(prov, host)
        if provider is None and state == FAIL:
            results.append(CheckResult(f"provider {name}{where}", "-", "not installed"))
            continue
        results.append(CheckResult(f"provider {name}{where}", state, detail))
        if mode == "C" and not isinstance(prov.get("interactive"), dict):
            # The same capability check as launch (validate_record).
            results.append(CheckResult(f"mode C {name}", FAIL if provider else "-",
                                       "no interactive command: it cannot run a mode C lane"))
        block, problem = quota_block(ctx, prov, cache_dir, machine)
        quota = problem or quota_check(ctx, prov, cache_dir, model, machine, block=block)
        results.append(login_check(name, where, block))
        results.append(quota)
    if hc_path():
        where_run = ("" if machine != "local" or chef_in_herdr()
                     else "; the chef is not in Herdr: local lanes run as background processes")
        results.append(CheckResult("hc", OK, f"{hc_path()}{where_run}"))
    elif mode == "C":
        results.append(CheckResult("hc", FAIL, "mode C needs Herdr (hc not on PATH)"))
    else:
        results.append(CheckResult("hc", UNKNOWN,
                                   "not installed: mode B lanes run as background processes"))
    if machine == "local":
        results.append(CheckResult("machine local", OK))
    else:
        results.append(machine_check(ctx, machine))
    if provider is None and ctx.layer:
        for name in sorted(ctx.layer.machines()):
            if name not in (machine, "local"):      # "local" is this machine, not hc --on
                results.append(machine_check(ctx, name))
    return results


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

@dataclass
class Lane:
    """One lane registry file plus the paths beside it."""
    registry: Path
    data: dict[str, Any]

    @property
    def name(self) -> str:
        return self.data["name"]

    @property
    def job_dir(self) -> Path:
        return self.registry.parent.parent

    @property
    def state_file(self) -> Path:
        return self.registry.with_name(f"{self.name}.state.json")

    def save(self) -> None:
        write_json_atomic(self.registry, self.data)


def job_dir_of(ctx: Context, project: str, job: str) -> Path:
    """<vault>/<project>/jobs/<job>; it must stay inside the vault after
    symbolic links are resolved (memory.md: the job folder lives in the vault)."""
    vault = ctx.require_vault()
    if not plain_relative(project):
        raise HeighlinerError(f"project {project!r}: a folder path relative to the vault, "
                              "without '..'")
    job_dir = vault / project / "jobs" / job
    if not is_within(job_dir, vault):
        raise HeighlinerError(f"the job folder {job_dir} resolves outside the vault")
    return job_dir


def path_in(base: Path, value: str, what: str, limit: Path) -> Path:
    """A path from the lane record, relative to `base` (or absolute), that must
    resolve inside `limit`."""
    p = Path(value).expanduser()
    p = p if p.is_absolute() else base / p
    if ".." in Path(value).parts or not is_within(p, limit):
        raise HeighlinerError(f"{what} {value!r} must stay inside {limit} (a relative path "
                              f"is read from the job folder {base})")
    return p


def norm_project(project: str | None) -> str | None:
    return posixpath.normpath(project.strip().strip("/")) if project else None


def project_of(ctx: Context, job_dir: Path) -> str:
    """The project folder (relative to the vault) of <vault>/<project>/jobs/<job>."""
    try:
        return job_dir.parent.parent.relative_to(ctx.require_vault()).as_posix()
    except ValueError:
        return str(job_dir.parent.parent)


def iter_lanes(ctx: Context, job: str | None = None, project: str | None = None) -> list[Lane]:
    vault = ctx.require_vault()
    want = norm_project(project)
    lanes: list[Lane] = []
    for dirpath, dirnames, filenames in os.walk(vault):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".") and d not in ("_archive", "node_modules")]
        here = Path(dirpath)
        if here.name != "lanes" or here.parent.parent.name != "jobs":
            continue
        dirnames[:] = []
        if job is not None and here.parent.name != job:
            continue
        if want is not None and project_of(ctx, here.parent) != want:
            continue
        for fn in sorted(filenames):
            if not fn.endswith(".json") or fn.endswith(".state.json") or fn.startswith("."):
                continue
            data = read_json(here / fn)
            if data and data.get("name"):
                lanes.append(Lane(here / fn, data))
    return lanes


def job_lanes_of(ctx: Context, job: str, project: str | None = None) -> list[Lane]:
    """The lanes of one job. A job name used in two projects is refused:
    the chef names the project (fleet.md, --project)."""
    lanes = iter_lanes(ctx, job, project)
    dirs = sorted({lane.job_dir for lane in lanes})
    if len(dirs) > 1:
        projects = ", ".join(project_of(ctx, d) for d in dirs)
        raise HeighlinerError(f"job {job!r} exists in several projects ({projects}): pass "
                              "--project <project>")
    return lanes


def find_lane(ctx: Context, name: str, job: str | None = None,
              project: str | None = None) -> Lane:
    matches = [lane for lane in iter_lanes(ctx, job, project) if lane.name == name]
    if not matches:
        raise HeighlinerError(f"no registered lane {name!r}" + (f" in job {job!r}" if job else ""))
    if len(matches) > 1:
        where = ", ".join(sorted(f"{project_of(ctx, lane.job_dir)}/jobs/{lane.data.get('job', '?')}"
                                 for lane in matches))
        raise HeighlinerError(f"lane {name!r} exists in several jobs ({where}): pass --job, "
                              "and --project if the job name repeats")
    return matches[0]


def lane_pid(lane: Lane, host: Host) -> int | None:
    pid = lane.data.get("pid")
    if pid:
        return int(pid)
    text = host.read(lane.data.get("pid_file") or "")
    if text and text.strip().isdigit():
        lane.data["pid"] = int(text.strip())
        return lane.data["pid"]
    return None


def lane_alive(lane: Lane) -> bool:
    host = host_for(lane.data.get("machine", "local"))
    if lane.data.get("exit_file") and host.exists(lane.data["exit_file"]):
        return False
    return host.pid_alive(lane_pid(lane, host), LANE_MARKER)


_OWNERSHIP_WARNED: set[str] = set()


def check_ownership(lane: Lane, ctx: Context) -> None:
    owner = lane.data.get("last_touched_by")
    me = ctx.chef_session
    job = lane.data.get("job")
    if not me:
        if job not in _OWNERSHIP_WARNED:
            _OWNERSHIP_WARNED.add(job)
            warn(f"no chef session ID (--chef-session or $PHEIDIAS_CHEF_SESSION): ownership of "
                 f"job {job!r} is not checked" + (f"; it was last touched by {owner}" if owner
                                                    and owner != "unknown" else "")
                 + f". Set the ID, and take the job over with `heighliner adopt {job}` "
                 "if it is not yours")
        return
    if owner and owner not in ("unknown", me):
        raise HeighlinerError(
            f"job {job!r} was last touched by chef session {owner}; "
            f"take it over first with `heighliner adopt {job}`")


def norm_owns(path: str, prefix: str = "") -> str:
    """A repo-relative OWNS entry: `.` and `..` folded, `""` for the whole repo."""
    p = posixpath.normpath(posixpath.join(prefix or ".", path.strip() or "."))
    return "" if p in (".", "/") else p.strip("/")


def owns_overlap(a: list[str], b: list[str], prefix_a: str = "",
                 prefix_b: str = "") -> list[tuple[str, str]]:
    """Pairs of OWNS entries that touch the same files. A prefix is the
    entry's repo folder relative to the repository top (same repo, sub-folder)."""
    hits = []
    for x in a:
        for y in b:
            nx, ny = norm_owns(x, prefix_a), norm_owns(y, prefix_b)
            if (nx == "" or ny == "" or nx == ny or nx.startswith(ny + "/")
                    or ny.startswith(nx + "/") or fnmatch.fnmatch(nx, ny)
                    or fnmatch.fnmatch(ny, nx)):
                hits.append((x, y))
    return hits


# ---------------------------------------------------------------------------
# Git and worktrees
# ---------------------------------------------------------------------------

def git(host: Host, repo: str, *args: str, check: bool = True, raw: bool = False) -> str:
    """git output, stripped unless `raw` (porcelain lines keep their columns)."""
    proc = host.run(["git", "-C", repo, *args])
    if check and proc.returncode != 0:
        raise HeighlinerError(f"git {' '.join(args)} failed: {proc.stderr.strip()}",
                              EXIT["failed"])
    return proc.stdout if raw else proc.stdout.strip()


def ref_exists(host: Host, repo: str, ref: str) -> bool:
    return host.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet",
                     ref + "^{commit}"]).returncode == 0


def unmerged_count(host: Host, repo: str, target: str, ref: str) -> int:
    """Commits on `ref` missing from `target`; a git error stops the caller."""
    out = git(host, repo, "rev-list", "--count", f"{target}..{ref}")
    try:
        return int(out)
    except ValueError:
        raise HeighlinerError(f"git rev-list gave {out!r} for {target}..{ref}", EXIT["failed"])


def is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def worktree_root(host: Host) -> str:
    return os.path.join(host.home(), ".pheidias", "worktrees")


def remote_root(ctx: Context, machine: str, kind: str) -> str:
    """The machine's `vault` or `repos` folder from the local layer, with `~`
    expanded on that machine (machines.md)."""
    conf = ctx.layer.machines().get(machine) if ctx.layer else None
    if not isinstance(conf, dict) or not isinstance(conf.get(kind), str) or not conf[kind]:
        raise HeighlinerError(f"machine {machine!r} has no {kind!r} in the local layer")
    return expand_home(conf[kind], RemoteHost(machine))


def remote_path(ctx: Context, machine: str, local: Path, kind: str) -> str:
    """Map a local vault or repo path to the same place on `machine` (machines.md)."""
    if kind == "vault":
        root = remote_root(ctx, machine, "vault")
        rel = local.resolve().relative_to(ctx.require_vault())
        return os.path.join(root, str(rel)) if str(rel) != "." else root
    return os.path.join(remote_root(ctx, machine, "repos"), local.name)


def skill_on_machine(ctx: Context, machine: str) -> str:
    """The pheidias skill folder on the lane's machine: this copy locally, the
    installed copy in the machine's vault remotely (install.py layout)."""
    if machine == "local":
        return str(ctx.skill)
    return os.path.join(remote_root(ctx, machine, "vault"), ".agents", "skills", "pheidias")


def git_common_dir(host: Host, repo: str) -> str | None:
    """The repository's shared git folder (`git rev-parse --git-common-dir`),
    absolute: a linked worktree keeps its index and refs there."""
    out = git(host, repo, "rev-parse", "--git-common-dir", check=False)
    if not out:
        return None
    return os.path.normpath(out if os.path.isabs(out) else os.path.join(repo, out))


def commit_folders(host: Host, common: str, worktree_git_dir: str | None) -> list[str]:
    """The parts of the shared git folder a commit writes: objects, refs and
    their logs, and the linked worktree's own folder (index, HEAD). Never
    the whole folder: its config and hooks would let a lane change what git
    runs for everyone."""
    folders = [os.path.join(common, sub) for sub in ("objects", "refs", "logs")
               if host.exists(os.path.join(common, sub))]
    if worktree_git_dir:
        folders.append(worktree_git_dir)
    return folders


def path_under(child: str, parent: str) -> bool:
    """A path on the lane's machine is `parent` or below it (no resolving)."""
    child, parent = os.path.normpath(child), os.path.normpath(parent)
    return child == parent or child.startswith(parent.rstrip("/") + "/")


# ---------------------------------------------------------------------------
# Starting processes
# ---------------------------------------------------------------------------

def wrapped_argv(cmd: Command, *, mode: str, lane: Lane, tee: bool) -> list[str]:
    """`env -u ... /bin/sh -c WRAPPER ...`: a clean non-interactive shell that
    loads no rc files (ENV and BASH_ENV removed), without the provider's
    unset variables, and carrying the lane marker and PHEIDIAS_LANE,
    PHEIDIAS_JOB and PHEIDIAS_MODE (B one-shot, C long-running)."""
    env = ["env", "-u", "ENV", "-u", "BASH_ENV"]
    for var in cmd.unset:
        env += ["-u", var]
    env += [f"PHEIDIAS_LANE={lane.name}", f"PHEIDIAS_JOB={lane.data['job']}",
            f"PHEIDIAS_MODE={mode}"]
    script = WRAPPER_C if mode == "C" else WRAPPER_B
    return [*env, "/bin/sh", "-c", script, LANE_MARKER, lane.data["log"],
            lane.data["exit_file"], lane.data["pid_file"], "1" if tee else "0", *cmd.argv]


def spawn_detached(argv: list[str], cwd: str | Path) -> int:
    """Start argv in a new session, detached from heighliner; return its PID."""
    outer = '"$@" < /dev/null > /dev/null 2>&1 & echo $!'
    proc = subprocess.run(["/bin/sh", "-c", outer, "sh", *argv], cwd=cwd, capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, start_new_session=True,
                          timeout=30)
    try:
        return int(proc.stdout.strip())
    except ValueError:
        raise HeighlinerError(f"could not start the lane process: {proc.stderr.strip()}",
                              EXIT["failed"])


INHIBITOR_SETTLE_SECONDS = 1.0


def start_inhibitor(pid: int, report: str, lane: str) -> int | None:
    """Start the sleep inhibitor and return its PID, or None when it is not
    running a moment later (warned: a dead PID is never recorded). On Linux
    only `idle` is blocked: blocking `sleep` needs polkit authentication,
    which an SSH session does not have."""
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        argv = ["/bin/sh", "-c", INHIBIT_MAC, INHIBITOR_MARKER, str(pid), report]
    elif sys.platform.startswith("linux") and shutil.which("systemd-inhibit"):
        argv = ["systemd-inhibit", "--what=idle", "--who=pheidias",
                f"--why=lane {lane}", "--mode=block",
                "/bin/sh", "-c", INHIBIT_LOOP, INHIBITOR_MARKER, str(pid), report]
    else:
        return None
    tool = "caffeinate" if sys.platform == "darwin" else "systemd-inhibit"
    inhibitor = spawn_detached(argv, "/")
    time.sleep(INHIBITOR_SETTLE_SECONDS)
    if not Host().pid_alive(inhibitor, INHIBITOR_MARKER):
        if Host().pid_alive(pid) and not os.path.exists(report):
            warn(f"{lane}: the sleep inhibitor ({tool}) ended at once; the machine may sleep "
                 "during this lane")
        return None
    return inhibitor


def inhibitor_available() -> bool:
    return (sys.platform == "darwin" and bool(shutil.which("caffeinate"))) or (
        sys.platform.startswith("linux") and bool(shutil.which("systemd-inhibit")))


def stop_inhibitor(lane: Lane) -> bool:
    """Stop the lane's sleep inhibitor, only if the PID is still that inhibitor."""
    pid = lane.data.get("inhibitor_pid")
    if pid and Host().pid_alive(int(pid), INHIBITOR_MARKER):
        try:
            os.kill(int(pid), 15)
            return True
        except OSError:
            return False
    return False


def wait_for_pid_file(host: Host, path: str, seconds: float = 10.0) -> int | None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        text = host.read(path)
        if text and text.strip().isdigit():
            return int(text.strip())
        time.sleep(0.1)
    return None


def start_lane_process(ctx: Context, lane: Lane, cmd: Command, cwd: str,
                       runner: str) -> None:
    """Start in a Herdr terminal or as a background process (pick_runner)."""
    mode = lane.data["mode"]
    machine = lane.data["machine"]
    host = host_for(machine)
    # A turn's files start empty: a stale last message is never taken for a report.
    for key in ("exit_file", "pid_file", "last_message_file"):
        if lane.data.get(key):
            host.remove(lane.data[key])
    lane.data["pid"] = None
    if runner == "herdr":
        argv = wrapped_argv(cmd, mode=mode, lane=lane, tee=True)
        outlive = mode == "C" or machine != "local"
        lane.data["terminal"] = hc_run(name=lane.name, cwd=cwd, machine=machine,
                                       outlive=outlive, argv=argv)
        lane.data["runner"] = "herdr"
        lane.data["pid"] = wait_for_pid_file(host, lane.data["pid_file"])
    else:
        argv = wrapped_argv(cmd, mode=mode, lane=lane, tee=False)
        lane.data["terminal"] = None
        lane.data["runner"] = "background"
        lane.data["pid"] = spawn_detached(argv, cwd)


# ---------------------------------------------------------------------------
# launch
# ---------------------------------------------------------------------------

def keep_awake_decision(ctx: Context, job_lanes: list[Lane], flag: str | None) -> bool | None:
    """fleet.md: the local layer's keep_awake decides when it says always or
    never; otherwise the user's answer for this job (--keep-awake, then the
    job's earlier lanes)."""
    setting = ctx.settings().get("keep_awake")
    if setting in ("always", "never"):
        if flag in ("yes", "no") and (flag == "yes") != (setting == "always"):
            warn(f"the local layer sets keep_awake to {setting!r}; --keep-awake {flag} is ignored")
        return setting == "always"
    if flag in ("yes", "no"):
        return flag == "yes"
    for lane in job_lanes:
        if lane.data.get("keep_awake") in (True, False):
            return lane.data["keep_awake"]
    return None


def question_ids(job_dir: Path, lane: str) -> list[str]:
    try:
        text = (job_dir / "questions.md").read_text(encoding="utf-8")
    except OSError:
        return []
    ids = re.findall(rf"(?<![a-z0-9_-]){re.escape(lane)}-\d+\b", text)
    return list(dict.fromkeys(ids))


def write_state(lane: Lane, status: str) -> None:
    """lanes/<lane>.state.json. heighliner is its only writer: the state comes
    from the process exit, the Herdr status and the report file; a lane writes
    only its report and questions.md."""
    d = lane.data
    report = d.get("report")
    host = host_for(d.get("machine", "local"))
    local = d.get("report_local")
    if local and local != report and Path(local).exists():
        found = local                      # a remote lane's report, copied back
    else:
        found = report if report and host.exists(report) else None
    write_json_atomic(lane.state_file, {
        "status": status,
        "updated_at": now_iso(),
        "exit_code": d.get("exit_code"),
        "report": found,
        "question_ids": question_ids(lane.job_dir, lane.name),
        "warning": d.get("warning"),
    })


def repo_top(host: Host, repo: str) -> str:
    return git(host, repo, "rev-parse", "--show-toplevel", check=False) or repo


def cmd_launch(ctx: Context, args: argparse.Namespace) -> int:
    record_path = Path(args.record).expanduser()
    record = load_record(record_path)
    problems = validate_record(ctx, record, confirm_effort=args.confirm_effort,
                               confirm_permission=args.confirm_permission)
    if problems:
        raise HeighlinerError("lane record refused:\n  - " + "\n  - ".join(problems))
    name, job, mode, machine = record["name"], record["job"], record["mode"], record["machine"]
    provider = load_provider(ctx, record["provider"])
    vault = ctx.require_vault()
    if ctx.layer and ctx.layer.newer_schema:
        warn("the local layer has a newer schema; reading it only")
    job_dir = job_dir_of(ctx, record["project"], job)
    repo = Path(record["repo"]).expanduser()
    if machine == "local":
        if not repo.is_dir():
            raise HeighlinerError(f"repo {repo} does not exist")
        repo = repo.resolve()

    # Where the lane starts (herdr.md, Where it starts): refusals that need the
    # user come before the pre-check, so no quota is read for a refused lane.
    use_worktree = record["worktree"]
    if use_worktree and machine == "local" and is_within(repo, vault):
        raise HeighlinerError("never open a worktree in the vault (SKILL.md, rule 9)")
    if mode == "C" and not args.confirm_vault:
        # A mode C lane on another provider than the chef's opens the vault to
        # it. The chef's provider comes from --chef-provider,
        # $PHEIDIAS_CHEF_PROVIDER or the chef CLI's environment (CHEF_ENV);
        # when it is unknown, every mode C lane asks.
        chef = ctx.chef_provider
        if chef is None:
            raise HeighlinerError("a mode C lane starts in the vault and the chef's provider "
                                  "is unknown (set --chef-provider or $PHEIDIAS_CHEF_PROVIDER): "
                                  "ask the user, then pass --confirm-vault")
        if record["provider"] != chef:
            raise HeighlinerError(f"a mode C lane on another provider ({record['provider']}; the "
                                  f"chef runs on {chef}) starts in the vault and opens all of it "
                                  "to that provider: ask the user, then pass --confirm-vault")
    elif mode != "C" and machine == "local" and is_within(repo, vault) and not args.confirm_vault:
        raise HeighlinerError("this mode B lane would start inside the vault: ask the user, "
                              "then pass --confirm-vault")

    # Sleep inhibition decision (fleet.md): local layer, else ask once per job.
    # Also a refusal that needs the user: before the pre-check and the job folder.
    awake = None
    if machine == "local" and inhibitor_available():
        earlier = iter_lanes(ctx, job, record["project"]) if job_dir.is_dir() else []
        awake = keep_awake_decision(ctx, earlier, args.keep_awake)
        if awake is None:
            raise HeighlinerError("keep_awake is not set for this job: ask the user once, then "
                                  "pass --keep-awake yes or --keep-awake no")

    runner = pick_runner(mode, machine, args.runner)

    # Pre-check (quota read once per wave: cached in the job folder).
    job_dir.mkdir(parents=True, exist_ok=True)
    results = precheck(ctx, provider=provider, machine=machine, mode=mode, cache_dir=job_dir,
                       model=record["model"])
    for r in results:
        say(r.line())
    failed = [r for r in results if r.result == FAIL]
    if failed:
        raise HeighlinerError("pre-check failed: " + "; ".join(r.item for r in failed))
    version = next((r.detail for r in results if r.item.startswith("provider ")), None)

    # Name, ownership and capacity against the registry and live terminals.
    lanes_dir = job_dir / "lanes"
    registry = lanes_dir / f"{name}.json"
    if registry.exists():
        raise HeighlinerError(f"lane {name!r} is already registered in job {job!r}; a fresh "
                              "lane or a retry gets a new name")
    all_lanes = iter_lanes(ctx)
    live = [lane for lane in all_lanes if lane.data.get("state") in ("starting", "running")
            and lane_alive(lane)]
    live_names = {lane.name for lane in live}
    live_names |= {str(t.get("name")) for t in hc_terminals()
                   if t.get("name") and t.get("state", "live") == "live"}
    if name in live_names:
        raise HeighlinerError(f"lane name {name!r} is already used by a live lane or terminal")
    if len(live) >= MAX_LIVE_LANES:
        raise HeighlinerError(f"{len(live)} lanes are running; keep to about {MAX_LIVE_LANES} "
                              "and queue this one")
    job_lanes = [lane for lane in all_lanes if lane.job_dir == job_dir]
    for lane in job_lanes:
        check_ownership(lane, ctx)
    host = host_for(machine)
    repo_on_host = str(repo) if machine == "local" else remote_path(ctx, machine, repo, "repo")
    top = repo_top(host, repo_on_host)
    prefix = os.path.relpath(repo_on_host, top) if repo_on_host != top else ""
    owns = as_list(record["owns"])
    for lane in live:
        other = lane.data
        other_top = other.get("repo_top") or other.get("repo_on_host") or other.get("repo", "")
        if other.get("machine", "local") != machine or other_top != top:
            continue
        hits = owns_overlap(owns, as_list(other.get("owns")), norm_owns(prefix),
                            norm_owns(other.get("repo_prefix") or ""))
        if hits and not args.accept_overlap:
            pairs = ", ".join(f"{a} ~ {b}" for a, b in hits)
            raise HeighlinerError(
                f"OWNS overlaps live lane {lane.name!r} in the same repo ({pairs}): "
                "the chef decides; pass --accept-overlap only after resolving it")

    # Brief (inside the vault), report (inside the job folder) and prompt.
    brief_path = path_in(job_dir, record["brief"], "brief", vault)
    report = path_in(job_dir, report_path_of(record), "report", job_dir)
    try:
        brief = brief_path.read_text(encoding="utf-8")
    except OSError:
        raise HeighlinerError(f"brief {brief_path} cannot be read (a relative brief path "
                              f"is read from the job folder {job_dir})")

    # Paths on the lane's machine.
    files_dir = str(lanes_dir) if machine == "local" else remote_path(ctx, machine, lanes_dir, "vault")
    report_on_host = str(report) if machine == "local" else remote_path(ctx, machine, report, "vault")
    by_brief = (record["permission"] == "read-only"
                and (provider.get("permission") or {}).get("read_only") is None)
    job_on_host = os.path.dirname(files_dir)
    prompt = compose_prompt(ctx, record, brief, skill_on_machine(ctx, machine), report_on_host,
                            read_only_by_brief=by_brief,
                            questions=os.path.join(job_on_host, "questions.md"))
    secrets = as_list(record.get("secrets"))
    wt = branch = base = None
    workdir = repo_on_host
    if use_worktree:
        base = git(host, top, "rev-parse", "HEAD")
        wt = os.path.join(worktree_root(host), Path(top).name, f"{job}-{name}")
        branch = f"pheidias/{job}/{name}"
        if host.exists(wt):
            raise HeighlinerError(f"worktree {wt} already exists")
        if ref_exists(host, top, f"refs/heads/{branch}"):
            raise HeighlinerError(f"branch {branch} already exists")
        for rel in secrets:
            if not host.symlink_free(top, rel):
                raise HeighlinerError(f"secret {rel!r} passes through a symbolic link: refused")
            if not host.exists(os.path.join(top, rel)):
                raise HeighlinerError(f"secret {rel!r} does not exist in {top}")
        workdir = wt

    # The command is built and checked before anything is created. Folders
    # the lane writes outside its working folder are attached as extra
    # folders (a sandboxed CLI such as Codex can write only there): the parts
    # of the shared git folder a linked worktree commits into, and the report
    # folder.
    if mode == "C":
        cwd = str(vault) if machine == "local" else remote_path(ctx, machine, vault, "vault")
        base_extra = [Path(workdir)]
    else:
        cwd, base_extra = workdir, []
    common = git_common_dir(host, top) if record["permission"] != "read-only" else None
    report_dir = os.path.dirname(report_on_host)

    def command_for(worktree_git_dir: str | None) -> tuple[Command, list[Path]]:
        # A lane in the repo itself (no worktree) commits through its own
        # git folder, usually inside its working folder already.
        git_parts = (commit_folders(host, common, worktree_git_dir) if use_worktree
                     else [common]) if common else []
        writable = git_parts + [report_dir]
        extra = list(base_extra)
        if provider.get("extra_dir"):
            inside = [cwd, *map(str, extra)]
            for folder in writable:
                if not any(path_under(folder, d) for d in inside):
                    extra.append(Path(folder))
                    inside.append(folder)
        built = build_command(provider, model=record["model"], effort=record["effort"],
                              permission=record["permission"], prompt=prompt, workdir=Path(cwd),
                              extra_dirs=extra,
                              output_file=Path(files_dir) / f"{name}.last-message.md",
                              interactive=mode == "C")
        return built, extra

    # git names a linked worktree's folder after the worktree's last path part.
    predicted = os.path.join(common, "worktrees", os.path.basename(wt)) if common and wt else None
    cmd, extra = command_for(predicted)

    # Stagger launches within a job (fleet.md, Running a fleet).
    starts = [parse_iso(lane.data.get("started_at")) for lane in job_lanes]
    latest = max([s for s in starts if s], default=None)
    if latest is not None:
        gap = time.time() - latest
        if gap < STAGGER_SECONDS:
            time.sleep(STAGGER_SECONDS - gap)

    (job_dir / "reports").mkdir(exist_ok=True)
    Path(report).parent.mkdir(parents=True, exist_ok=True)
    output = provider.get("output") or {}
    lane = Lane(registry, {
        "registry_version": REGISTRY_VERSION,
        "name": name, "job": job, "project": record["project"], "repo": str(repo),
        "repo_on_host": repo_on_host, "repo_top": top, "repo_prefix": prefix,
        "mode": mode, "role": record["role"], "class": record["class"],
        "provider": record["provider"], "model": record["model"], "effort": record["effort"],
        "machine": machine, "permission": record["permission"],
        "owns": owns, "do_not_touch": as_list(record["do_not_touch"]),
        "sub_agents": record["sub_agents"], "brief": str(brief_path), "report": report_on_host,
        "report_local": str(report),
        "report_format": record["report"].get("format") if isinstance(record["report"], dict) else None,
        "time_limit_seconds": parse_duration(record.get("time_limit")),
        "setup": setup_list(record.get("setup")), "secrets": secrets,
        "provider_cli_version": version,
        "terminal": None, "runner": None,
        "worktree": None, "branch": None, "base_commit": None,
        "cwd": cwd,
        "log": os.path.join(files_dir, f"{name}.log"),
        "pid_file": os.path.join(files_dir, f"{name}.pid"),
        "exit_file": os.path.join(files_dir, f"{name}.exit"),
        "last_message_file": os.path.join(files_dir, f"{name}.last-message.md"),
        "state": "starting", "started_at": now_iso(), "updated_at": now_iso(),
        "session_id": None, "last_touched_by": ctx.chef_session or "unknown",
        "pid": None, "inhibitor_pid": None, "keep_awake": awake,
        "turns": 1, "exit_code": None, "time_limit_alerted": False,
        "output_buffered": mode == "B" and bool(output.get("buffered")),
        # What a resumed turn and the session and report readers need.
        "extra_dirs": [str(d) for d in extra if str(d) not in map(str, base_extra)],
        "session_source": (provider.get("session") or {}).get("source"),
        "last_message_json_key": output.get("last_message_json_key"),
        "log_offset": 0,
        "command": redact(cmd.argv, prompt),
        "record": str(record_path.resolve()),
    })
    with dir_lock(lanes_dir):
        if registry.exists():
            raise HeighlinerError(f"lane {name!r} is already registered in job {job!r}")
        write_json_atomic(registry, lane.data, locked=True)
    write_state(lane, "starting")

    # From here on, a failure marks the lane failed and removes copied secrets.
    try:
        if machine != "local":
            # The wrapper writes its .pid, .log and .exit files there.
            proc = host.run(["mkdir", "-p", files_dir, os.path.dirname(report_on_host)])
            if proc.returncode != 0:
                raise HeighlinerError(f"cannot make the job folders on {machine}: "
                                      f"{(proc.stderr or proc.stdout).strip()}", EXIT["failed"])
        if use_worktree:
            git(host, top, "worktree", "add", "-b", branch, wt, base)
            lane.data.update(worktree=wt, branch=branch, base_commit=base)
            actual = git(host, wt, "rev-parse", "--absolute-git-dir", check=False)
            if common and actual and os.path.normpath(actual) != os.path.normpath(predicted):
                cmd, extra = command_for(actual)
                lane.data.update(command=redact(cmd.argv, prompt), extra_dirs=[
                    str(d) for d in extra if str(d) not in map(str, base_extra)])
            lane.save()
            for rel in secrets:
                if not host.symlink_free(wt, rel):
                    raise HeighlinerError(f"secret {rel!r} passes through a symbolic link in "
                                          "the worktree: refused", EXIT["failed"])
                src, dst = os.path.join(top, rel), os.path.join(wt, rel)
                proc = host.run(["sh", "-c", 'mkdir -p "$(dirname "$2")" && cp -p "$1" "$2"',
                                 "sh", src, dst])
                if proc.returncode != 0:
                    raise HeighlinerError(f"secret {rel} could not be copied: "
                                          f"{proc.stderr.strip()}", EXIT["failed"])
            for step in lane.data["setup"]:
                proc = host.run(["env", "-u", "ENV", "-u", "BASH_ENV", "/bin/sh", "-c", str(step)],
                                cwd=wt, timeout=1800)
                if proc.returncode != 0:
                    raise HeighlinerError(f"setup `{step}` failed (exit {proc.returncode}): "
                                          f"{(proc.stderr or proc.stdout).strip()[-400:]}",
                                          EXIT["failed"])
        elif machine == "local":
            lane.data["base_commit"] = git(host, repo_on_host, "rev-parse", "HEAD",
                                           check=False) or None
        if by_brief:
            # The whole job folder is left out: the lane's report, its
            # questions and heighliner's own files live there.
            lane.data["read_only_check"] = tree_snapshot(host, wt or top, [job_on_host])
            lane.save()
        start_lane_process(ctx, lane, cmd, cwd, runner)
    except (HeighlinerError, subprocess.TimeoutExpired, OSError) as exc:
        remove_secrets(lane)
        lane.data.update(state="failed", updated_at=now_iso())
        lane.save()
        write_state(lane, "failed")
        if isinstance(exc, HeighlinerError):
            raise
        raise HeighlinerError(f"launch of {name} failed: {exc}", EXIT["failed"])
    if awake and lane.data.get("pid") and machine == "local":
        lane.data["inhibitor_pid"] = start_inhibitor(lane.data["pid"], str(report), name)
    lane.data.update(state="running", updated_at=now_iso())
    lane.save()
    write_state(lane, "running")
    if by_brief:
        say(f"{name}: read-only by brief ({record['provider']} has no lock); "
            + ("checked after the lane" if lane.data.get("read_only_check")
               else f"not checked: {wt or top} is not a git repository"))
    where = lane.data["terminal"] or f"pid {lane.data['pid']}"
    say(f"launched {name} ({record['provider']} {record['model']} · {record['effort']}, "
        f"mode {mode}) in {cwd} [{where}]; registry {registry}")
    return 0


# ---------------------------------------------------------------------------
# Status, wait
# ---------------------------------------------------------------------------

def remove_secrets(lane: Lane) -> list[str]:
    """Remove the copied secrets from the lane's worktree. A path that passes
    through a symbolic link is left alone: it could point outside the worktree."""
    wt = lane.data.get("worktree")
    if not wt:
        return []
    host = host_for(lane.data.get("machine", "local"))
    removed = []
    for rel in lane.data.get("secrets") or []:
        if not plain_relative(rel) or not host.symlink_free(wt, rel):
            warn(f"{lane.name}: secret {rel!r} passes through a symbolic link; not removed")
            continue
        path = os.path.join(wt, rel)
        if host.exists(path):
            host.remove(path)
            removed.append(rel)
    return removed


SESSION_KEYS = ("session_id", "sessionId", "sessionID", "conversation_id", "conversationId",
                "thread_id", "threadId")


def find_session_key(obj: Any, depth: int = 0) -> str | None:
    if depth > 4:
        return None
    if isinstance(obj, dict):
        for key in SESSION_KEYS:
            if isinstance(obj.get(key), str) and obj[key]:
                return obj[key]
        for value in obj.values():
            found = find_session_key(value, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = find_session_key(value, depth + 1)
            if found:
                return found
    return None


# Bounds for capture_session_id. Each failed decode at a "{" can read on to
# the end of the text, so an unbounded scan is quadratic on a large log full
# of braces. Providers print the session ID in their final result object,
# which sits at the end of the log: the last 256 KB and the last 2,000 "{"
# positions in it are enough, and they cap the work whatever the log size.
SESSION_SCAN_BYTES = 256 * 1024
SESSION_SCAN_STARTS = 2000


# A plain-text header line, as `codex exec` prints at the top of its log.
SESSION_LINE_RE = re.compile(r"^session id:\s*([0-9A-Za-z][0-9A-Za-z_-]*)\s*$", re.I | re.M)


def turn_tail(lane: Lane, host: Host, size: int) -> str:
    """At most the last `size` bytes of the lane's log written in its current
    turn (from `log_offset`, the log's length when the turn started)."""
    log = lane.data.get("log") or ""
    offset = int(lane.data.get("log_offset") or 0)
    end = host.size(log)
    if end <= offset:
        return ""
    start = max(offset, end - size)
    return host.head(log, end - start, start) or ""


def capture_session_id(lane: Lane) -> str | None:
    """The provider session ID of the lane's current turn, from where the
    provider prints it (`session.source` in providers/*.json, recorded as
    `session_source`): `header`, the first `session id: <id>` line of the
    turn, which comes before the echoed prompt and the agent's output
    (Codex); `json`, the last JSON object that starts a line in the turn's
    output, the provider's result (Claude, agy). Text the agent prints
    elsewhere is never taken. Without a recorded source (an older registry):
    a JSON key in the log's tail, else a header line. Reads are bounded
    (SESSION_SCAN_*)."""
    d = lane.data
    host = host_for(d.get("machine", "local"))
    log = d.get("log") or ""
    source = d.get("session_source")
    if source == "header":
        offset = int(d.get("log_offset") or 0)
        lines = SESSION_LINE_RE.findall(host.head(log, SESSION_SCAN_BYTES, offset) or "")
        return lines[0] if lines else None
    if source == "json":
        return json_session_id(turn_tail(lane, host, SESSION_SCAN_BYTES), line_start=True)
    text = host.tail(log, SESSION_SCAN_BYTES) or ""
    found = json_session_id(text)
    if found:
        return found
    lines = SESSION_LINE_RE.findall(text) or SESSION_LINE_RE.findall(
        host.head(log, SESSION_SCAN_BYTES) or "")
    return lines[-1] if lines else None


def json_objects(text: str, *, line_start: bool = False) -> list[Any]:
    """The JSON values in `text`, decoded where they start (the last
    SESSION_SCAN_STARTS "{" positions); with `line_start`, only those that
    start a line, as a provider's own output does."""
    decoder = json.JSONDecoder()
    found = []
    starts = [m.start() for m in re.finditer(r"\{", text)
              if not line_start or m.start() == 0 or text[m.start() - 1] == "\n"]
    end = 0
    for pos in starts[-SESSION_SCAN_STARTS:]:
        if pos < end:           # inside a value already decoded
            continue
        try:
            obj, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            continue
        found.append(obj)
    return found


def json_session_id(text: str, *, line_start: bool = False) -> str | None:
    found = None
    for obj in json_objects(text, line_start=line_start):
        value = find_session_key(obj)
        if value:
            found = value
    return found


@dataclass
class Status:
    state: str          # one of EXIT's keys or "running"
    detail: str = ""
    warning: str | None = None   # shown beside a `done` (read-only check)


def lane_open_questions(lane: Lane) -> list[str]:
    prefix = re.compile(rf"(?<![a-z0-9_-]){re.escape(lane.name)}-\d+\b")
    return [q for q in open_questions(lane.job_dir) if prefix.search(q)]


def lane_status(lane: Lane, *, stall_after: float, now: float | None = None) -> Status:
    """The lane's state; a read-only lane without a provider lock that is
    done carries a warning when its repo changed (read_only_status)."""
    status = observe_lane(lane, stall_after=stall_after, now=now)
    if status.state == "done" and lane.data.get("read_only_check"):
        return read_only_status(lane, status)
    return status


def exit_status(lane: Lane, host: Host) -> Status | None:
    """The outcome once the wrapper has written the exit code, else None."""
    d = lane.data
    exit_text = host.read(d.get("exit_file") or "")
    if exit_text is None or not exit_text.strip().lstrip("-").isdigit():
        return None
    code = int(exit_text.strip())
    d["exit_code"] = code
    report_done = bool(d.get("report")) and host.exists(d["report"])
    if code == 0 and report_done:
        return Status("done", "exit 0 and report in place")
    tail = host.tail(d.get("log") or "")
    if code != 0 and any(p.search(tail) for p in QUOTA_PATTERNS):
        return Status("quota", f"exit {code}; the log shows a quota stop")
    if code == 0 and report_from_last_message(lane, host):
        return Status("done", "exit 0; report saved from the provider's last message "
                              "(read-only lock)")
    if code == 0:
        return Status("failed", "exit 0 but no report file")
    return Status("failed", f"exit {code}")


def observe_lane(lane: Lane, *, stall_after: float, now: float | None = None) -> Status:
    now = time.time() if now is None else now
    d = lane.data
    host = host_for(d.get("machine", "local"))
    exited = exit_status(lane, host)
    if exited is not None:
        return exited
    report_done = bool(d.get("report")) and host.exists(d["report"])
    if d.get("mode") == "C" and report_done:
        return Status("done", "report in place")
    started = parse_iso(d.get("started_at"))
    pid = lane_pid(lane, host)
    if pid is None and now - (started or 0) < 15:
        return Status("running", "starting")
    if not host.pid_alive(pid, LANE_MARKER):
        # The wrapper writes the exit code just before it ends: a lane that
        # ended between the first read and this check has it now.
        exited = exit_status(lane, host)
        if exited is not None:
            return exited
        return Status("lost", "the process ended without an exit code")
    stalled: Status | None = None
    if d.get("terminal") and hc_path():
        status = hc_status(d["terminal"])
        if status == "blocked":
            return Status("awaiting permission", "the Herdr terminal is blocked")
        if status == "error":
            return Status("failed", "the Herdr terminal reports an error")
        if d.get("mode") == "C":
            if status in ("idle", "done"):
                stalled = Status("stalled", "the agent stopped working without a report")
            elif status is None:
                seen = max(parse_iso(d.get("observed_at")) or 0, started or 0)
                if now - seen > stall_after:
                    stalled = Status("stalled", f"no Herdr status for {int(now - seen)} s")
            else:
                d["observed_at"] = datetime.fromtimestamp(now, timezone.utc).astimezone(
                    ).isoformat(timespec="seconds")
    elif d.get("mode") == "C":
        seen = max(parse_iso(d.get("observed_at")) or 0, started or 0)
        if now - seen > stall_after:
            stalled = Status("stalled", f"no Herdr status for {int(now - seen)} s")
    if d.get("mode") != "C":
        tail = host.tail(d.get("log") or "", 2048)
        last = [ln for ln in tail.splitlines() if ln.strip()][-3:]
        provider_buffered = bool(d.get("output_buffered"))
        if any(p.search(ln) for ln in last for p in STDIN_WAIT_PATTERNS):
            stalled = Status("stalled", "the last log line shows the process waiting on stdin")
        elif not provider_buffered:
            mtime = host.mtime(d.get("log") or "")
            since = max(mtime or 0, started or 0) or None
            if since is not None and now - since > stall_after:
                stalled = Status("stalled", f"the log has not grown for {int(now - since)} s")
    if stalled is not None:
        questions = lane_open_questions(lane)
        if questions:
            return Status("awaiting answer", f"open question {questions[0]}")
        return stalled
    limit = d.get("time_limit_seconds")
    if limit and started and now - started > limit and not d.get("time_limit_alerted"):
        return Status("time limit", f"time limit of {limit} s passed; the lane keeps running")
    return Status("running", "report written, process still running" if report_done else "")


HASH_BATCH = 200     # paths per `git hash-object` call


def tree_snapshot(host: Host, root: str, exclude: list[str]) -> dict[str, Any] | None:
    """HEAD and `git status --porcelain` of `root` (tracked and untracked
    files; branches, git config, hooks and ignored files are not looked at),
    with a content hash of each listed file, so a further edit to an already
    dirty file shows. Paths under `exclude` (the job folder) are left out.
    The hashes come from one `git hash-object` call per HASH_BATCH paths.
    None when `root` is not a git repository."""
    proc = host.run(["git", "-C", root, "status", "--porcelain=v1", "-z",
                     "--untracked-files=all"])
    if proc.returncode != 0:
        return None
    head = git(host, root, "rev-parse", "HEAD", check=False)
    fields = proc.stdout.split("\0")
    entries: dict[str, str] = {}
    i = 0
    while i < len(fields):
        item = fields[i]
        i += 1
        if len(item) < 4:
            continue
        xy, path = item[:2], item[3:]
        if "R" in xy or "C" in xy:
            i += 1                          # the rename's source path
        full = os.path.join(root, path)
        if any(ex and path_under(full, ex) for ex in exclude):
            continue
        entries[path] = xy
    paths = [p for p, xy in entries.items() if "D" not in xy]
    for n in range(0, len(paths), HASH_BATCH):
        batch = paths[n:n + HASH_BATCH]
        out = host.run(["git", "-C", root, "hash-object", "--", *batch])
        hashes = out.stdout.split() if out.returncode == 0 else []
        if len(hashes) != len(batch):
            # One path git cannot hash (a folder, a submodule): one by one.
            hashes = []
            for path in batch:
                one = host.run(["git", "-C", root, "hash-object", "--", path])
                hashes.append(one.stdout.strip() if one.returncode == 0 else "?")
        for path, digest in zip(batch, hashes):
            entries[path] = f"{entries[path]} {digest}"
    return {"root": root, "head": head, "entries": entries, "exclude": exclude}


def read_only_status(lane: Lane, status: Status) -> Status:
    """A read-only lane whose provider has no lock stays `done`; when HEAD or
    the working tree differ from the snapshot taken at the turn's start, the
    status carries a warning for the chef. The change may be the lane's, a
    sibling lane's or the user's: the check cannot tell, so it never fails
    the lane."""
    before = lane.data["read_only_check"]
    host = host_for(lane.data.get("machine", "local"))
    after = tree_snapshot(host, before["root"], before.get("exclude") or [])
    if after is None:
        return Status(status.state, status.detail,
                      f"read-only check: {before['root']} is no longer a git repository; "
                      "check it")
    old, new = before.get("entries") or {}, after["entries"]
    changed = sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))
    moved = after["head"] != before.get("head")
    if not changed and not moved:
        return status
    what = ([f"HEAD moved to {after['head'][:12]}"] if moved else []) + changed[:10]
    more = f" and {len(changed) - 10} more" if len(changed) > 10 else ""
    return Status(status.state, status.detail,
                  f"repo changed during the lane: {', '.join(what)}{more}; check it")


def json_last_message(lane: Lane, host: Host) -> str | None:
    """The final message from the provider's JSON result in this turn's
    output (`output.last_message_json_key`, recorded as
    `last_message_json_key`; Claude's `result`)."""
    key = lane.data.get("last_message_json_key")
    if not key:
        return None
    found = None
    for obj in json_objects(turn_tail(lane, host, LAST_MESSAGE_SCAN_BYTES), line_start=True):
        if isinstance(obj, dict) and isinstance(obj.get(key), str):
            found = obj[key]
    return found


LAST_MESSAGE_SCAN_BYTES = 4 * 1024 * 1024


def report_from_last_message(lane: Lane, host: Host) -> bool:
    """A read-only lane whose lock writes no file (Codex `--sandbox
    read-only`, Claude plan mode) leaves its answer in the provider's last
    message: the last-message file (Codex `-o`), else the JSON result
    (Claude). heighliner writes it to the report path."""
    d = lane.data
    last, report = d.get("last_message_file"), d.get("report")
    if d.get("permission") != "read-only" or not report:
        return False
    if last and (host.read(last) or "").strip():
        proc = host.run(["sh", "-c", 'mkdir -p "$(dirname "$2")" && cp "$1" "$2"',
                         "sh", last, report])
        return proc.returncode == 0
    text = json_last_message(lane, host)
    if not text or not text.strip():
        return False
    if isinstance(host, RemoteHost):
        proc = host.run(["sh", "-c", 'mkdir -p "$(dirname "$1")" && printf %s "$2" > "$1"',
                         "sh", report, text])
        return proc.returncode == 0
    try:
        Path(report).parent.mkdir(parents=True, exist_ok=True)
        Path(report).write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    except OSError:
        return False
    return True


def fetch_report(lane: Lane) -> None:
    """A remote lane writes its report on its machine: copy it to the local
    job folder with `hc file read --on` (machines.md)."""
    d = lane.data
    machine = d.get("machine", "local")
    remote, local = d.get("report"), d.get("report_local")
    if machine == "local" or not remote or not local or not hc_path():
        return
    try:
        proc = subprocess.run(["hc", "file", "read", "--on", machine, remote],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        proc = None
    if proc is None or proc.returncode != 0:
        if host_for(machine).exists(remote):
            warn(f"{lane.name}: could not copy the report from {machine}; it stays at {remote}")
        return
    Path(local).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(local).with_name(f".{Path(local).name}.tmp")
    tmp.write_text(proc.stdout, encoding="utf-8")
    os.replace(tmp, local)
    say(f"{lane.name}: copied the report from {machine}:{remote} to {local}")


def report_missing_locally(lane: Lane) -> bool:
    d = lane.data
    local = d.get("report_local")
    return d.get("machine", "local") != "local" and bool(local) and not Path(local).exists()


def ensure_local_report(lane: Lane) -> None:
    """A done remote lane whose report copy failed is retried on every
    `wait` until the local copy exists (machines.md)."""
    if lane.data.get("state") != "done" or not report_missing_locally(lane):
        return
    fetch_report(lane)
    if report_missing_locally(lane):
        say(f"{lane.name}: the report is not copied from {lane.data.get('machine')} yet; it "
            f"stays at {lane.data.get('report')}: run wait again")
    else:
        write_state(lane, "done")


def save_terminal_output(lane: Lane) -> None:
    """Mode C has no log of its own: keep the terminal's last output when the
    lane ends without a report (herdr.md, `hc read`)."""
    d = lane.data
    if d.get("mode") != "C" or not d.get("terminal") or not hc_path():
        return
    host = host_for(d.get("machine", "local"))
    if d.get("report") and host.exists(d["report"]):
        return
    text = hc_read(d["terminal"])
    if text and d.get("machine", "local") == "local" and d.get("log"):
        Path(d["log"]).write_text(text, encoding="utf-8")
        say(f"{lane.name}: saved the terminal's last output to {d['log']}")


def settle(lane: Lane, status: Status) -> None:
    """Record a final or alerting outcome in the registry and the lane state
    file (heighliner writes both)."""
    d = lane.data
    if status.state in STATES:
        d["state"] = status.state
    if status.state == "time limit":
        d["time_limit_alerted"] = True
    if status.state == "done":
        d["warning"] = status.warning
        if not d.get("session_id"):
            d["session_id"] = capture_session_id(lane)
    if status.state in SETTLED:
        fetch_report(lane)
    if status.state in ("failed", "lost", "quota", "stalled", "awaiting answer"):
        save_terminal_output(lane)
    if status.state in ("failed", "lost", "quota"):
        removed = remove_secrets(lane)
        if removed:
            say(f"{lane.name}: removed secrets from the kept worktree: {', '.join(removed)}")
    d["updated_at"] = now_iso()
    lane.save()
    write_state(lane, status.state if status.state in STATES else d.get("state", "running"))
    if status.state == "done" and report_missing_locally(lane):
        say(f"{lane.name}: the report is not copied from {d.get('machine')} yet; it stays at "
            f"{d.get('report')}: run wait again")


def say_settled(lane: Lane) -> None:
    d = lane.data
    say(f"{lane.name}: {d['state']} (settled earlier)")
    if d.get("state") == "done" and d.get("warning"):
        say(f"{lane.name}: ! {d['warning']}")
    ensure_local_report(lane)


def cmd_wait(ctx: Context, args: argparse.Namespace) -> int:
    if not args.lane and not args.job:
        raise HeighlinerError("wait takes a lane, --job <job>, or both")
    if args.timeout is not None and args.timeout < 0:
        raise HeighlinerError("--timeout: seconds, 0 or more")
    project = getattr(args, "project", None)
    earlier: list[Lane] = []      # lanes of the job settled before this call
    if args.lane:
        try:
            lanes = [find_lane(ctx, args.lane, args.job, project)]
        except HeighlinerError as exc:
            if not args.job and iter_lanes(ctx, args.lane, project):
                raise HeighlinerError(f"{exc}; {args.lane!r} is a job: did you mean "
                                      f"--job {args.lane}?")
            raise
        state = lanes[0].data.get("state")
        if state in SETTLED:
            # Already settled: report the recorded outcome, never re-judge it.
            say_settled(lanes[0])
            return EXIT[state]
    else:
        lanes = job_lanes_of(ctx, args.job, project)
        if not lanes:
            raise HeighlinerError(f"no registered lanes in job {args.job!r}")
        earlier = [lane for lane in lanes if lane.data.get("state") in SETTLED]
        lanes = [lane for lane in lanes if lane.data.get("state") not in SETTLED]
        if not lanes:
            for lane in earlier:
                say_settled(lane)
            codes = [EXIT[lane.data["state"]] for lane in earlier if lane.data["state"] != "done"]
            return codes[0] if codes else EXIT["done"]
    deadline = time.monotonic() + args.timeout if args.timeout is not None else None
    saved_at: dict[str, float] = {}
    while True:
        pending, problems = [], []
        for lane in lanes:
            status = lane_status(lane, stall_after=args.stall_after)
            if status.state == "running":
                pending.append(lane)
                if lane.data.get("state") == "starting" or (
                        lane.data.get("observed_at")
                        and time.monotonic() - saved_at.get(lane.name, 0) > 60):
                    if lane.data.get("state") == "starting" and lane.data.get("pid"):
                        lane.data["state"] = "running"
                    saved_at[lane.name] = time.monotonic()
                    lane.save()
            elif status.state == "done":
                settle(lane, status)
                say(f"{lane.name}: done ({status.detail})")
                if status.warning:
                    say(f"{lane.name}: ! {status.warning}")
            else:
                problems.append((lane, status))
        if problems:
            for lane, status in problems:
                settle(lane, status)
                say(f"{lane.name}: {status.state} ({status.detail})")
            return EXIT[problems[0][1].state]
        if not pending:
            # The job's result also counts the lanes that failed before this call.
            failed = [lane for lane in earlier if lane.data.get("state") != "done"]
            for lane in failed:
                say_settled(lane)
            return EXIT[failed[0].data["state"]] if failed else EXIT["done"]
        lanes = pending
        if deadline is not None and time.monotonic() >= deadline:
            for lane in pending:
                say(f"{lane.name}: still running (check-in)")
            return EXIT["timeout"]
        time.sleep(ctx.interval)


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------

def archive_report(lane: Lane, host: Host, turn: int) -> None:
    """Before the next turn the previous report moves aside to
    `<report>.turn<N>` and the local copy of a remote report is removed, so
    an old report is never taken for the new turn's result."""
    d = lane.data
    report = d.get("report")
    if report and host.exists(report):
        proc = host.run(["mv", "-f", report, f"{report}.turn{turn}"])
        if proc.returncode != 0:
            raise HeighlinerError(f"cannot move the previous report {report} aside: "
                                  f"{(proc.stderr or proc.stdout).strip()}", EXIT["failed"])
    local = d.get("report_local")
    if local and local != report:
        with contextlib.suppress(OSError):
            os.remove(local)


def resume_dirs(d: dict[str, Any]) -> list[Path]:
    """The lane's extra folders, the report folder first: a resume command
    that takes only one folder gets the one the report needs."""
    report_dir = os.path.dirname(d.get("report") or "")
    dirs = [str(x) for x in d.get("extra_dirs") or []]
    return [Path(x) for x in sorted(dirs, key=lambda x: x != report_dir)]


def cmd_resume(ctx: Context, args: argparse.Namespace) -> int:
    lane = find_lane(ctx, args.lane, args.job, getattr(args, "project", None))
    d = lane.data
    check_ownership(lane, ctx)
    if d.get("mode") != "B" or d.get("role") != "peer":
        raise HeighlinerError(f"{lane.name} is not a discussion lane (mode B, role peer); "
                              "a mechanical one-shot lane is never resumed: open a fresh lane")
    if lane_alive(lane):
        raise HeighlinerError(f"{lane.name} is still running; wait for it first")
    if not d.get("session_id"):
        d["session_id"] = capture_session_id(lane)
    if not d.get("session_id"):
        raise HeighlinerError(f"no session ID recorded for {lane.name}: the provider output "
                              "did not show one, so it cannot be resumed")
    try:
        message = Path(args.message_file).expanduser().read_text(encoding="utf-8")
    except OSError:
        raise HeighlinerError(f"message file {args.message_file} cannot be read")
    provider = load_provider(ctx, d["provider"])
    last = d.get("last_message_file")
    cmd = build_resume_command(provider, session_id=d["session_id"], model=d["model"],
                               effort=d["effort"], permission=d["permission"],
                               message=message, workdir=Path(d["cwd"]),
                               output_file=Path(last) if last else None,
                               extra_dirs=resume_dirs(d))
    runner = pick_runner(d["mode"], d.get("machine", "local"))
    host = host_for(d.get("machine", "local"))
    turn = int(d.get("turns") or 1)
    archive_report(lane, host, turn)
    tail = host.tail(d["log"], 1)
    if tail and not tail.endswith("\n") and d.get("machine", "local") == "local":
        with open(d["log"], "a", encoding="utf-8") as fh:
            fh.write("\n")
    if d.get("read_only_check"):
        # A fresh snapshot per turn: changes between turns are not this turn's.
        before = d["read_only_check"]
        d["read_only_check"] = tree_snapshot(host, before["root"], before.get("exclude") or [])
    d.update(turns=turn + 1, state="running", exit_code=None, warning=None,
             started_at=now_iso(), updated_at=now_iso(), last_touched_by=ctx.chef_session
             or d.get("last_touched_by"), time_limit_alerted=False,
             log_offset=host.size(d["log"]), command=redact(cmd.argv, message))
    try:
        start_lane_process(ctx, lane, cmd, d["cwd"], runner)
    except (HeighlinerError, subprocess.TimeoutExpired, OSError) as exc:
        d.update(state="failed", updated_at=now_iso())
        lane.save()
        write_state(lane, "failed")
        if isinstance(exc, HeighlinerError):
            raise
        raise HeighlinerError(f"resume of {lane.name} failed: {exc}", EXIT["failed"])
    lane.save()
    write_state(lane, "running")
    say(f"resumed {lane.name} (turn {d['turns']}, session {d['session_id']})"
        + (f"; turn {turn}'s report kept as {d['report']}.turn{turn}"
           if host.exists(f"{d['report']}.turn{turn}") else ""))
    return 0


# ---------------------------------------------------------------------------
# ls
# ---------------------------------------------------------------------------

def open_questions(job_dir: Path) -> list[str]:
    """Open entries in questions.md: lines with an ID `<lane>-<n>` and the word
    `open` (fleet.md, Questions; the line format is not fixed there)."""
    try:
        text = (job_dir / "questions.md").read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        if re.search(r"\b[a-z0-9_-]+-\d+\b", line) and re.search(r"\bopen\b", line, re.I) \
                and not re.search(r"\banswered\b", line, re.I):
            out.append(line.strip())
    return out


def cmd_ls(ctx: Context, args: argparse.Namespace) -> int:
    lanes = iter_lanes(ctx, args.job, getattr(args, "project", None))
    terminals = hc_terminals()
    known = set()
    jobs: dict[Path, list[Lane]] = {}
    for lane in lanes:
        jobs.setdefault(lane.job_dir, []).append(lane)
        for key in ("terminal", "name"):
            if lane.data.get(key):
                known.add(str(lane.data[key]))
    if not lanes:
        say("no registered lanes")
    for job_dir, job_lanes in sorted(jobs.items()):
        say(f"job {job_dir.name} ({job_dir})")
        for lane in job_lanes:
            d = lane.data
            host = host_for(d.get("machine", "local"))
            alive = lane_alive(lane)
            report = bool(d.get("report")) and host.exists(d["report"])
            agent = read_json(lane.state_file) or {}
            notes = []
            if report and alive and d.get("mode") != "C":
                notes.append("report written but process still running")
            inh = d.get("inhibitor_pid")
            if inh and Host().pid_alive(int(inh), INHIBITOR_MARKER) and (not alive or report):
                notes.append(f"orphaned sleep inhibitor (pid {inh})")
            if d.get("state") == "running" and not alive:
                notes.append("process ended: run heighliner wait")
            if d.get("state") == "done" and d.get("warning"):
                notes.append(d["warning"])
            say(f"  {d['name']:<20} {d.get('mode')} {d.get('provider')}/{d.get('model')} "
                f"state={d.get('state')} agent={agent.get('status', '-')} "
                f"{'alive' if alive else 'ended'} report={'yes' if report else 'no'} "
                f"where={d.get('terminal') or d.get('machine')}"
                + ("".join(f"\n      ! {n}" for n in notes)))
        for q in open_questions(job_dir):
            say(f"  open question: {q}")
    unregistered = [t for t in terminals
                    if str(t.get("agent") or "") not in SHELL_AGENTS
                    and str(t.get("address")) not in known and str(t.get("name")) not in known]
    for t in unregistered:
        say(f"unregistered agent: {t.get('address')} {t.get('agent')} "
            f"status={agent_state(t.get('status')) or '-'} cwd={t.get('cwd', '-')}")
    if not hc_path():
        say("hc not installed: Herdr terminals not listed")
    return 0


# ---------------------------------------------------------------------------
# clean
# ---------------------------------------------------------------------------

def ask(question: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def remote_refs(host: Host, repo: str, branch: str) -> list[tuple[str, str]]:
    """(remote, full ref) for every remote-tracking copy of exactly `branch`."""
    out = []
    for remote in git(host, repo, "remote", check=False).splitlines():
        remote = remote.strip()
        ref = f"refs/remotes/{remote}/{branch}"
        if remote and ref_exists(host, repo, ref):
            out.append((remote, ref))
    return out


def porcelain_paths(status: str) -> list[str]:
    paths = []
    for ln in status.splitlines():
        if len(ln) < 4:
            continue
        path = ln[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if path.startswith('"') and path.endswith('"'):
            path = path[1:-1]
        paths.append(path)
    return paths


def main_repo_of(d: dict[str, Any]) -> str:
    """The repository on the lane's machine (machines.md paths)."""
    return d.get("repo_top") or d.get("repo_on_host") or d["repo"]


def delete_remote_branch(host: Host, repo: str, remote: str, branch: str, tracking_ref: str,
                         args: argparse.Namespace, allow_remote: bool) -> None:
    """Delete `remote`'s `branch` only while it still points at the commit
    the (merged) remote-tracking ref shows: the tracking ref may be stale, so
    the remote is asked right before the push and the push carries a lease."""
    name = f"{remote}/{branch}"
    if not (args.delete_remote or allow_remote or ask(f"delete remote branch {name}?")):
        say(f"kept remote branch {name} (needs confirmation: --delete-remote)")
        return
    local_sha = git(host, repo, "rev-parse", "--verify", tracking_ref + "^{commit}")
    head = f"refs/heads/{branch}"
    listed = git(host, repo, "ls-remote", remote, head).splitlines()
    remote_sha = next((ln.split()[0] for ln in listed
                       if len(ln.split()) == 2 and ln.split()[1] == head), "")
    if not remote_sha:
        say(f"remote branch {name} is already gone")
        return
    if remote_sha != local_sha:
        raise HeighlinerError(
            f"remote branch {name} moved: {remote_sha[:12]} on {remote}, {local_sha[:12]} in "
            f"{tracking_ref}; kept it. Run `git fetch {remote}`, merge, then clean again",
            EXIT["failed"])
    git(host, repo, "push", remote, "--delete", f"--force-with-lease={head}:{remote_sha}",
        branch)
    say(f"deleted remote branch {name}")


def close_done_mode_c(lanes: list[Lane]) -> set[str]:
    """A mode C lane is done once its report is in place, while its terminal
    stays open until the chef closes it (fleet.md). clean is that moment:
    it closes the terminal (`hc rm`) and waits a little for the agent to end.
    Returns the names of the lanes whose terminal it closed."""
    closing, closed = [], set()
    for lane in lanes:
        d = lane.data
        if d.get("mode") != "C" or not d.get("terminal") or not hc_path() or not lane_alive(lane):
            continue
        if observe_lane(lane, stall_after=float("inf")).state != "done":
            continue
        subprocess.run(["hc", "rm", d["terminal"]], capture_output=True,
                       stdin=subprocess.DEVNULL, timeout=30)
        say(f"{lane.name}: closed the finished mode C terminal {d['terminal']}")
        closing.append(lane)
        closed.add(lane.name)
    deadline = time.monotonic() + 10
    while closing and time.monotonic() < deadline:
        closing = [lane for lane in closing if lane_alive(lane)]
        if closing:
            time.sleep(0.2)
    return closed


def cmd_clean(ctx: Context, args: argparse.Namespace) -> int:
    lanes = job_lanes_of(ctx, args.job, getattr(args, "project", None))
    if not lanes:
        raise HeighlinerError(f"no registered lanes in job {args.job!r}")
    for lane in lanes:
        check_ownership(lane, ctx)
    closed = close_done_mode_c(lanes)
    running = [lane.name for lane in lanes if lane_alive(lane)]
    if running:
        raise HeighlinerError("lanes still running: " + ", ".join(running))
    targets, kept = [], []
    for lane in lanes:
        d = lane.data
        if not (d.get("branch") or d.get("worktree")):
            continue
        state = d.get("state")
        if state != "done":
            # Not settled by `wait` (a crash, a lost process): look before deleting.
            status = lane_status(lane, stall_after=float("inf"))
            if status.state in SETTLED and status.state != state:
                settle(lane, status)
            state = status.state
        if state != "done" and not args.include_failed:
            kept.append(lane)
        else:
            targets.append(lane)

    # Stop before touching anything if a branch is not merged or a worktree is dirty.
    blockers = []
    plans: dict[str, tuple[str, list[tuple[str, str]]]] = {}
    for lane in targets:
        d = lane.data
        host = host_for(d.get("machine", "local"))
        main_repo = main_repo_of(d)
        merge = f"refs/heads/pheidias/{d['job']}/main"
        target = merge if ref_exists(host, main_repo, merge) else "HEAD"
        remotes: list[tuple[str, str]] = []
        branch = d.get("branch")
        if branch:
            local_ref = f"refs/heads/{branch}"
            if ref_exists(host, main_repo, local_ref):
                count = unmerged_count(host, main_repo, target, local_ref)
                if count:
                    blockers.append(f"{lane.name}: {count} commit(s) on {branch} not merged "
                                    f"into {target}")
            for remote, ref in remote_refs(host, main_repo, branch):
                count = unmerged_count(host, main_repo, target, ref)
                if count:
                    blockers.append(f"{lane.name}: {count} commit(s) on {remote}/{branch} not "
                                    f"merged into {target}")
                remotes.append((remote, ref))
        if d.get("worktree") and host.exists(d["worktree"]):
            status = git(host, d["worktree"], "status", "--porcelain", "--untracked-files=all",
                         raw=True)
            secrets = set(d.get("secrets") or [])
            dirty = [p for p in porcelain_paths(status) if p not in secrets]
            if dirty:
                blockers.append(f"{lane.name}: uncommitted changes in {d['worktree']}")
        plans[lane.name] = (main_repo, remotes)
    if blockers:
        for b in blockers:
            say(b)
        raise HeighlinerError("clean stopped: merge or discard these first, then run it again",
                              EXIT["failed"])

    allow_remote = ctx.settings().get("delete_merged_remote_branches") is True
    repos: dict[tuple[str, str], Host] = {}
    for lane in targets:
        d = lane.data
        host = host_for(d.get("machine", "local"))
        main_repo, remotes = plans[lane.name]
        repos[(d.get("machine", "local"), main_repo)] = host
        remove_secrets(lane)
        if d.get("worktree") and host.exists(d["worktree"]):
            git(host, main_repo, "worktree", "remove", d["worktree"])
            say(f"removed worktree {d['worktree']}")
        if d.get("branch") and ref_exists(host, main_repo, f"refs/heads/{d['branch']}"):
            git(host, main_repo, "branch", "-D", d["branch"])  # merged: checked above
            say(f"deleted branch {d['branch']}")
        for remote, ref in remotes:
            delete_remote_branch(host, main_repo, remote, d["branch"], ref, args, allow_remote)

    # The job's merge branch, once it is merged into the repository's HEAD.
    merge_branch = f"pheidias/{args.job}/main"
    for (_machine, main_repo), host in sorted(repos.items(), key=lambda kv: kv[0]):
        merge = f"refs/heads/{merge_branch}"
        if not ref_exists(host, main_repo, merge):
            continue
        current = git(host, main_repo, "symbolic-ref", "-q", "HEAD", check=False)
        if current == merge:
            say(f"kept merge branch {merge_branch}: it is checked out in {main_repo}")
            continue
        count = unmerged_count(host, main_repo, "HEAD", merge)
        if count:
            say(f"kept merge branch {merge_branch}: {count} commit(s) not merged into HEAD")
            continue
        remotes = [(r, ref) for r, ref in remote_refs(host, main_repo, merge_branch)
                   if unmerged_count(host, main_repo, "HEAD", ref) == 0]
        git(host, main_repo, "branch", "-D", merge_branch)
        say(f"deleted merge branch {merge_branch}")
        for remote, ref in remotes:
            delete_remote_branch(host, main_repo, remote, merge_branch, ref, args, allow_remote)

    # Every lane of the job: sleep inhibitor and the Herdr terminal heighliner
    # recorded for it (fleet.md, Cleanup). No lane runs any more here, so a
    # mode C terminal still listed is one whose agent ended (`hc kill`, a
    # crash): its last output is kept in the lane log before it is removed.
    for lane in lanes:
        d = lane.data
        if stop_inhibitor(lane):
            say(f"{lane.name}: stopped the sleep inhibitor")
        if d.get("terminal") and hc_path() and lane.name not in closed:
            if d.get("mode") == "C":
                if d.get("state") not in SETTLED:
                    status = lane_status(lane, stall_after=float("inf"))
                    if status.state in SETTLED:
                        settle(lane, status)
                subprocess.run(["hc", "rm", d["terminal"]], capture_output=True,
                               stdin=subprocess.DEVNULL, timeout=30)
                say(f"{lane.name}: closed the ended mode C terminal {d['terminal']}")
            elif d.get("mode") == "B":
                subprocess.run(["hc", "rm", d["terminal"]], capture_output=True,
                               stdin=subprocess.DEVNULL, timeout=30)
        if not any(lane is k for k in kept):
            d.update(cleaned_at=now_iso(), updated_at=now_iso())
            lane.save()
    for lane in kept:
        say(f"kept {lane.data.get('state')} lane {lane.name}'s worktree "
            f"{lane.data.get('worktree')} for inspection (--include-failed removes it)")
    say(f"clean {args.job}: {len(targets)} lane(s) cleaned, {len(kept)} kept")
    return 0


# ---------------------------------------------------------------------------
# adopt, check
# ---------------------------------------------------------------------------

def cmd_adopt(ctx: Context, args: argparse.Namespace) -> int:
    if not ctx.chef_session:
        raise HeighlinerError("adopt needs this chef's session ID: --chef-session <id> or "
                              "$PHEIDIAS_CHEF_SESSION")
    lanes = job_lanes_of(ctx, args.job, getattr(args, "project", None))
    if not lanes:
        raise HeighlinerError(f"no registered lanes in job {args.job!r}")
    for lane in lanes:
        before = lane.data.get("last_touched_by")
        lane.data.update(last_touched_by=ctx.chef_session, updated_at=now_iso())
        lane.save()
        say(f"{lane.name}: last_touched_by {before} -> {ctx.chef_session}")
    return 0


def cmd_check(ctx: Context, args: argparse.Namespace) -> int:
    say(f"heighliner {read_version()}")
    if ctx.layer:
        layer = ctx.layer
        say(f"local layer: {layer.path} (found via {ctx.vault_source}, schema "
            f"{layer.schema_version})")
        if layer.newer_schema:
            say(f"  schema {layer.schema_version} is newer than {LOCAL_LAYER_SCHEMA}: read only")
        for p in layer.problems:
            say(f"  ! {p}")
    else:
        say("local layer: none found" + (f" (vault {ctx.vault})" if ctx.vault else "")
            + "; checking installed providers")
    provider = load_provider(ctx, args.provider) if args.provider else None
    results = precheck(ctx, provider=provider, machine=args.machine, mode=args.mode,
                       model=args.model)
    for r in results:
        say(r.line())
    return 1 if any(r.result == FAIL for r in results) else 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def make_parser() -> argparse.ArgumentParser:
    def common_parser(default: Any) -> argparse.ArgumentParser:
        common = argparse.ArgumentParser(add_help=False)
        common.add_argument("--vault", default=default,
                            help="vault root (replaces the installed-skill and "
                                 "$PHEIDIAS_VAULT search)")
        common.add_argument("--chef-session", default=default,
                            help="this chef's session ID (default $PHEIDIAS_CHEF_SESSION)")
        common.add_argument("--chef-provider", default=default,
                            help="the chef's provider (default $PHEIDIAS_CHEF_PROVIDER, else "
                                 "read from the chef CLI's environment)")
        return common

    # Before or after the command name: a sub-command default must not erase
    # a value given before it, so sub-commands leave unset options out.
    root_common, common = common_parser(None), common_parser(argparse.SUPPRESS)
    parser = argparse.ArgumentParser(
        prog="heighliner", parents=[root_common],
        description="Launch and track Pheidias mode B and mode C lanes.",
        epilog="wait exit codes: 0 done, 1 failed, 2 usage/refusal, 3 lost, 4 stalled, "
               "5 awaiting permission, 6 awaiting answer, 7 quota, 8 time limit, "
               "9 check-in timeout")
    parser.add_argument("--version", action="store_true", help="print the version stamp")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("launch", parents=[common], help="launch a lane from a lane record")
    p.add_argument("record", help="lane record (JSON)")
    p.add_argument("--confirm-effort", action="store_true",
                   help="the user explicitly asked for an explicit-request-only effort level")
    p.add_argument("--confirm-permission", action="store_true",
                   help="the user approved the bypass permission mode")
    p.add_argument("--confirm-vault", action="store_true",
                   help="the user approved starting this lane inside the vault")
    p.add_argument("--accept-overlap", action="store_true",
                   help="the chef resolved an OWNS overlap with a live lane")
    p.add_argument("--runner", choices=("herdr", "background"),
                   help="where a local lane runs (default: Herdr when the chef runs in "
                        "Herdr, else a background process)")
    p.add_argument("--keep-awake", choices=("yes", "no"),
                   help="the user's answer for this job when the local layer does not decide")

    p = sub.add_parser("check", parents=[common], help="run the pre-check without launching")
    p.add_argument("--provider")
    p.add_argument("--machine", default="local")
    p.add_argument("--mode", choices=("B", "C"), default="B")
    p.add_argument("--model", help="the lane's model: picks the quota pool on agy")

    project_help = "the job's project folder, when the job name repeats across projects"
    p = sub.add_parser("resume", parents=[common], help="next turn of a discussion lane")
    p.add_argument("lane")
    p.add_argument("message_file")
    p.add_argument("--job")
    p.add_argument("--project", help=project_help)

    p = sub.add_parser("ls", parents=[common], help="lane registry combined with hc ls")
    p.add_argument("--job")
    p.add_argument("--project", help=project_help)

    p = sub.add_parser("wait", parents=[common], help="wait for a lane, a job, or a lane "
                                                       "of a job")
    p.add_argument("lane", nargs="?")
    p.add_argument("--job")
    p.add_argument("--project", help=project_help)
    p.add_argument("--stall-after", type=float, default=DEFAULT_STALL_SECONDS,
                   help=f"seconds without log growth that count as a stall "
                        f"(default {DEFAULT_STALL_SECONDS})")
    p.add_argument("--timeout", type=float, default=None,
                   help="seconds before a check-in (exit 9; 0 checks once); the lane keeps "
                        "running")
    p.add_argument("--interval", type=float, default=None, help=argparse.SUPPRESS)

    p = sub.add_parser("clean", parents=[common], help="remove a job's worktrees and branches")
    p.add_argument("job")
    p.add_argument("--delete-remote", action="store_true",
                   help="the user confirmed deleting the lanes' remote branches")
    p.add_argument("--include-failed", action="store_true",
                   help="also remove failed lanes' kept worktrees")
    p.add_argument("--project", help=project_help)

    p = sub.add_parser("adopt", parents=[common], help="take a job over from another chef session")
    p.add_argument("job")
    p.add_argument("--project", help=project_help)
    return parser


COMMANDS = {
    "launch": cmd_launch, "check": cmd_check, "resume": cmd_resume, "ls": cmd_ls,
    "wait": cmd_wait, "clean": cmd_clean, "adopt": cmd_adopt,
}


def main(argv: list[str] | None = None) -> int:
    parser = make_parser()
    args = parser.parse_args(argv)
    if args.version:
        say(f"heighliner {read_version()}")
        return 0
    if not args.command:
        parser.print_help()
        return EXIT["usage"]
    _QUOTA_CACHE.clear()
    _QUOTA_READ_AT.clear()
    try:
        ctx = build_context(args)
        ctx.interval = getattr(args, "interval", None) or ctx.interval
        return COMMANDS[args.command](ctx, args)
    except HeighlinerError as exc:
        warn(str(exc))
        return exc.code
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
