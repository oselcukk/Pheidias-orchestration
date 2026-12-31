"""Tests for skills/pheidias/scripts/heighliner.py.

No real agent, Herdr, network or remote git: the providers (`claude`,
`codex`), `hc` and `caffeinate` are fake shell scripts on a temporary PATH,
HOME points at a temporary folder, and the end-to-end tests run a copy of the
skill installed into a temporary vault (`<vault>/.agents/skills/pheidias`)
without the `limit` skill, so quota is "could not read" and no network call
is made.
"""

import importlib.util
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "skills" / "pheidias"
SCRIPT = SKILL / "scripts" / "heighliner.py"
spec = importlib.util.spec_from_file_location("heighliner_under_test", SCRIPT)
hl = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = hl     # dataclasses look the module up while it loads (3.10-3.14)
spec.loader.exec_module(hl)

PROMPT = "PROMPT TEXT"

FAKE_PROVIDER = r'''#!/bin/sh
if [ "$1" = "--version" ]; then echo "9.9.9 (fake)"; exit 0; fi
if [ -n "$FAKE_ARGS" ]; then
  printf '%s\n' "$@" > "$FAKE_ARGS"
  echo "ENV key=${ANTHROPIC_API_KEY-unset} lane=${PHEIDIAS_LANE-unset} job=${PHEIDIAS_JOB-unset} bashenv=${BASH_ENV-unset} mode=${PHEIDIAS_MODE-unset}" >> "$FAKE_ARGS"
fi
write_report() {
  d=$(dirname "$FAKE_REPORT"); b=$(basename "$FAKE_REPORT")
  mkdir -p "$d"; echo "report" > "$d/.$b"; mv "$d/.$b" "$FAKE_REPORT"
}
case "${FAKE_MODE:-ok}" in
  ok) write_report; echo '{"type":"result","session_id":"sess-123"}'; exit 0 ;;
  noreport) echo '{"type":"result"}'; exit 0 ;;
  fail) echo "boom" >&2; exit 3 ;;
  quota) echo "Error: usage limit reached" >&2; exit 1 ;;
  hang) echo "started"; exec sleep 20 ;;
  stdin) echo "Reading prompt from stdin..."; exec sleep 20 ;;
  die) kill -9 $PPID; exec sleep 1 ;;
  touch) echo more >> README; write_report; exit 0 ;;
  commit) echo work > lane-file.txt; git add lane-file.txt; git commit -q -m "lane work"; write_report; exit 0 ;;
  lastmsg) out=; prev=; for a in "$@"; do [ "$prev" = "-o" ] && out=$a; prev=$a; done
    echo "session id: 01ab-cd"; echo "${FAKE_ANSWER:-the answer}" > "$out"; exit 0 ;;
  planjson) echo "plan mode: no file written" >&2
    printf '{"type":"result","result":"%s","session_id":"s-plan"}\n' "${FAKE_ANSWER:-plan answer}"; exit 0 ;;
esac
'''

FAKE_HC = r'''#!/bin/sh
echo "$*" >> "$FAKE_HC_LOG"
cmd=$1; shift
case "$cmd" in
  run)
    cwd=.
    while [ $# -gt 0 ]; do
      case "$1" in
        --) shift; break ;;
        --cwd) cwd=$2; shift 2 ;;
        --name|--on|--timeout|--label|--parent) shift 2 ;;
        *) shift ;;
      esac
    done
    (cd "$cwd" && exec "$@") < /dev/null > /dev/null 2>&1 &
    echo '{"address":"t99"}' ;;
  ls) echo '{"terminals":[{"address":"t5","agent":"codex","status":"working","state":"live"}]}' ;;
  get) if [ "$FAKE_HC_STATUS" = null ]; then st=null
       else st="{\"app\":\"x\",\"state\":\"${FAKE_HC_STATUS:-working}\"}"; fi
       echo "{\"address\":\"t99\",\"state\":\"live\",\"status\":$st}" ;;
  read) echo "LAST SCREEN OUTPUT" ;;
  exec) if [ -n "$FAKE_HC_EXEC_FAIL" ]; then exit 1; fi
    while [ $# -gt 0 ]; do case "$1" in --on) shift 2 ;; *) break ;; esac; done
    "$@" ;;
  file) [ "$1" = read ] || exit 2; shift
    [ -n "$FAKE_HC_FILE_FAIL" ] && exit 1
    while [ $# -gt 0 ]; do case "$1" in --on) shift 2 ;; *) break ;; esac; done
    cat "$1" ;;
  rm) if [ -n "$FAKE_HC_RM_PIDFILE" ]; then kill -TERM "$(cat "$FAKE_HC_RM_PIDFILE")"; fi
     exit 0 ;;
  *) exit 0 ;;
esac
'''

FAKE_CAFFEINATE = r'''#!/bin/sh
echo "$*" >> "$FAKE_CAFF_LOG"
exec sleep 20
'''


def write_exe(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def reap_processes(root: Path, pids=()) -> None:
    """Kill every process a test started under `root` and wait until it is gone.

    Seeds: the given PIDs, the PIDs in registry and `.pid` files under root,
    and processes whose command line names root (fake providers, `hc`,
    caffeinate and the lane wrappers). Their process groups (lanes start in a
    new session) and all their descendants are killed with SIGKILL, before the
    temporary folder is removed."""
    seeds = {int(p) for p in pids if p}
    if root.exists():
        for reg in root.rglob("lanes/*.json"):
            try:
                data = json.loads(reg.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                for key in ("pid", "inhibitor_pid"):
                    if isinstance(data.get(key), int):
                        seeds.add(data[key])
        for pidf in root.rglob("*.pid"):
            try:
                seeds.add(int(pidf.read_text().strip()))
            except (OSError, ValueError):
                pass
    roots = {str(root)}
    try:
        roots.add(str(root.resolve()))
    except OSError:
        pass
    own = {os.getpid()}
    parent = os.getppid()
    own_group = os.getpgrp()
    for _ in range(5):          # processes may fork while we look
        ps = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,pgid=,command="],
                            capture_output=True, text=True).stdout
        table = []
        for line in ps.splitlines():
            parts = line.split(None, 3)
            if len(parts) < 3:
                continue
            pid, ppid, pgid = (int(x) for x in parts[:3])
            table.append((pid, ppid, pgid, parts[3] if len(parts) > 3 else ""))
        doomed = {pid for pid, _, _, cmd in table
                  if pid in seeds or any(r in cmd for r in roots)}
        groups = {pgid for pid, _, pgid, _ in table if pid in doomed and pgid != own_group}
        doomed |= {pid for pid, _, pgid, _ in table if pgid in groups}
        grew = True
        while grew:
            more = {pid for pid, ppid, _, _ in table if ppid in doomed} - doomed
            doomed |= more
            grew = bool(more)
        doomed -= own | {parent, 0, 1}
        if not doomed:
            return
        for pid in doomed:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        deadline = time.time() + 5
        while time.time() < deadline:
            alive = []
            for pid in doomed:
                try:
                    os.kill(pid, 0)
                    alive.append(pid)
                except OSError:
                    pass
            if not alive:
                break
            time.sleep(0.05)
        seeds = set()


def context(vault=None, settings=None):
    layer = None
    if settings is not None:
        layer = hl.LocalLayer(Path("/nonexistent/PHEIDIAS.local.md"), 1, settings)
    return hl.Context(vault, "test", layer, SKILL, None)


def record(**over):
    base = {
        "name": "lane-a", "job": "job1", "project": "Projects/demo", "repo": "/tmp/repo",
        "mode": "B", "role": "worker", "class": 5, "provider": "claude",
        "model": "claude-opus-5-5", "effort": "medium", "machine": "local",
        "worktree": False, "permission": "auto", "owns": ["src/a.py"],
        "do_not_touch": ["src/b.py"], "sub_agents": False, "brief": "brief.md",
        "report": "reports/lane-a.md",
    }
    base.update(over)
    return base


# ---------------------------------------------------------------------------
# Unit tests (in process)
# ---------------------------------------------------------------------------

class LaneRecordTests(unittest.TestCase):
    def test_complete_record_passes(self):
        self.assertEqual(hl.validate_record(context(), record()), [])

    def test_missing_fields_are_named(self):
        rec = record()
        for key in ("job", "effort", "owns", "report"):
            del rec[key]
        problems = hl.validate_record(context(), rec)
        self.assertTrue(problems)
        self.assertIn("missing required field(s): job, effort, owns, report", problems[0])

    def test_name_rules(self):
        for bad in ("Lane", "a" * 33, "", "lane.x", "main"):
            with self.subTest(name=bad):
                problems = hl.validate_record(context(), record(name=bad))
                self.assertTrue(any("name" in p for p in problems), problems)
        for good in ("a", "a" * 32, "lane_1-x"):
            with self.subTest(name=good):
                self.assertEqual(hl.validate_record(context(), record(name=good)), [])

    def test_explicit_request_only_effort_needs_confirmation(self):
        for provider, model, effort in (("claude", "claude-opus-5-5", "xhigh"),
                                        ("codex", "gpt-6.2-sol", "ultra"),
                                        ("agy", "gemini-4-neon", "max")):
            rec = record(provider=provider, model=model, effort=effort)
            problems = hl.validate_record(context(), rec)
            self.assertTrue(any("explicit request" in p for p in problems), problems)
            self.assertEqual(hl.validate_record(context(), rec, confirm_effort=True), [])

    def test_unknown_effort_and_mode_and_role(self):
        problems = hl.validate_record(context(), record(effort="huge", mode="D", role="chef"))
        self.assertTrue(any("effort 'huge'" in p for p in problems))
        self.assertTrue(any("mode 'D'" in p for p in problems))
        self.assertTrue(any("role 'chef'" in p for p in problems))

    def test_bypass_needs_confirmation(self):
        problems = hl.validate_record(context(), record(permission="bypass"))
        self.assertTrue(any("bypass" in p for p in problems))
        self.assertEqual(hl.validate_record(context(), record(permission="bypass"),
                                            confirm_permission=True), [])

    def test_setup_must_come_from_local_layer(self):
        rec = record(worktree=True, setup=["make deps"])
        problems = hl.validate_record(context(settings={"worktree_setup": []}), rec)
        self.assertTrue(any("worktree_setup" in p for p in problems))
        ok = context(settings={"worktree_setup": ["make deps"]})
        self.assertEqual(hl.validate_record(ok, rec), [])
        self.assertTrue(any("only in the lane's worktree" in p
                            for p in hl.validate_record(ok, record(setup="make deps"))))


class CommandBuildingTests(unittest.TestCase):
    def build(self, name, **kw):
        provider = hl.load_provider(context(), name)
        args = dict(model="M", effort="medium", permission="auto", prompt=PROMPT,
                    workdir=Path("/work"), extra_dirs=[], output_file=Path("/out/last.md"))
        args.update(kw)
        return hl.build_command(provider, **args)

    def test_every_provider_json_builds(self):
        for name in hl.available_providers(context()):
            with self.subTest(provider=name):
                cmd = self.build(name)
                self.assertIn(PROMPT, cmd.argv)

    def test_claude(self):
        cmd = self.build("claude", extra_dirs=[Path("/repo")])
        self.assertEqual(cmd.argv, ["claude", "-p", "--model", "M", "--effort", "medium",
                                    "--add-dir", "/repo", "--permission-mode", "auto",
                                    "--output-format", "json", PROMPT])
        self.assertEqual(cmd.unset, ["ANTHROPIC_API_KEY"])
        self.assertEqual(cmd.cwd, Path("/work"))

    def test_codex(self):
        cmd = self.build("codex")
        self.assertEqual(cmd.argv, ["codex", "exec", "--skip-git-repo-check", "--color", "never",
                                    "-m", "M", "-c", "model_reasoning_effort=medium",
                                    "-C", "/work", "--approve-for-me",
                                    "-o", "/out/last.md", PROMPT])
        ro = self.build("codex", permission="read-only")
        self.assertIn("read-only", ro.argv)
        self.assertNotIn("--approve-for-me", ro.argv)

    def test_agy(self):
        cmd = self.build("agy", model="gemini-4-neon")
        self.assertEqual(cmd.argv, ["agy", "-p", PROMPT, "--model", "gemini-4-neon",
                                    "--effort", "medium", "--output-format", "json"])
        claude_via_agy = self.build("agy", model="claude-opus-5-5-medium")
        self.assertNotIn("--effort", claude_via_agy.argv)

    def test_opencode(self):
        cmd = self.build("opencode", model="p/m")
        self.assertEqual(cmd.argv, ["opencode", "run", "-m", "p/m", "--variant", "medium",
                                    "--dir", "/work", "--format", "json", PROMPT])
        with self.assertRaises(hl.HeighlinerError):
            self.build("opencode", extra_dirs=[Path("/repo")])
        # No read-only lock: the default permission; the brief and `wait` enforce it.
        self.assertEqual(self.build("opencode", model="p/m", permission="read-only").argv,
                         cmd.argv)

    def test_never_args_and_mutually_exclusive(self):
        provider = hl.load_provider(context(), "codex")
        bad = dict(provider, base_argv=provider["base_argv"] + ["--full-auto"])
        with self.assertRaises(hl.HeighlinerError):
            hl.build_command(bad, model="M", effort="low", permission="auto", prompt="p",
                             workdir=Path("/w"), extra_dirs=[], output_file=None)
        clash = dict(provider, base_argv=provider["base_argv"] + ["--sandbox", "x"])
        with self.assertRaises(hl.HeighlinerError):
            hl.build_command(clash, model="M", effort="low", permission="auto", prompt="p",
                             workdir=Path("/w"), extra_dirs=[], output_file=None)

    def test_newer_provider_schema_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = Path(tmp)
            (skill / "providers").mkdir()
            (skill / "providers" / "x.json").write_text('{"schema_version": 2}')
            ctx = hl.Context(None, None, None, skill, None)
            with self.assertRaises(hl.HeighlinerError):
                hl.load_provider(ctx, "x")

    def test_resume_commands(self):
        codex = hl.load_provider(context(), "codex")
        cmd = hl.build_resume_command(codex, session_id="S", model="M", effort="high",
                                      permission="auto", message="MSG", workdir=Path("/w"))
        # The lane's recorded model, effort and permission (resume's own flags).
        self.assertEqual(cmd.argv, ["codex", "exec", "--skip-git-repo-check", "resume", "S",
                                    "-m", "M", "-c", "model_reasoning_effort=high",
                                    "-c", 'sandbox_mode="workspace-write"', "MSG"])
        cmd = hl.build_resume_command(codex, session_id="S", model="M", effort="low",
                                      permission="read-only", message="MSG", workdir=Path("/w"),
                                      output_file=Path("/j/a.last-message.md"))
        self.assertEqual(cmd.argv[-5:], ["-c", 'sandbox_mode="read-only"', "-o",
                                         "/j/a.last-message.md", "MSG"])
        self.assertNotIn("--sandbox", cmd.argv)          # `exec resume` has no --sandbox
        claude = hl.load_provider(context(), "claude")
        cmd = hl.build_resume_command(claude, session_id="S", model="M", effort="high",
                                      permission="auto", message="MSG", workdir=Path("/w"))
        self.assertEqual(cmd.argv[:4], ["claude", "-p", "--resume", "S"])
        self.assertEqual(cmd.argv[-1], "MSG")
        self.assertIn("--model", cmd.argv)
        agy = hl.load_provider(context(), "agy")
        cmd = hl.build_resume_command(agy, session_id="S", model="gemini-4-neon", effort="high",
                                      permission="auto", message="MSG", workdir=Path("/w"))
        self.assertEqual(cmd.argv[:5], ["agy", "-p", "MSG", "--conversation", "S"])
        self.assertEqual(cmd.argv.count("MSG"), 1)

    def test_prompt_has_role_marker_and_brief(self):
        prompt = hl.compose_prompt(context(), record(), "Do the thing.")
        self.assertIn("You are a worker.", prompt)
        self.assertIn("lane `lane-a` of job `job1`", prompt)
        self.assertTrue(prompt.rstrip().endswith("Do the thing."))
        self.assertNotIn("<!--", prompt)
        self.assertNotIn("name: pheidias-worker", prompt)
        self.assertNotIn("Write your report", prompt)

    def test_prompt_marker_names_the_report_path(self):
        prompt = hl.compose_prompt(context(), record(), "Do the thing.",
                                   report="/srv/vault/jobs/job1/reports/lane-a.md")
        marker = next(line for line in prompt.splitlines() if line.startswith("[Pheidias lane]"))
        self.assertIn("Write your report to /srv/vault/jobs/job1/reports/lane-a.md.", marker)


class LocalLayerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make_vault(self, name, schema=1, settings=None):
        vault = self.root / name
        vault.mkdir(parents=True)
        block = json.dumps(settings or {"keep_awake": "ask"})
        (vault / "PHEIDIAS.local.md").write_text(
            f"Local layer\nSchema version: {schema}\n\n## Machine settings\n\n"
            f"```json\n{block}\n```\n", encoding="utf-8")
        return vault

    def test_search_order(self):
        installed = self.make_vault("installed")
        other = self.make_vault("other")
        script = installed / ".agents" / "skills" / "pheidias" / "scripts" / "heighliner.py"
        env = {"PHEIDIAS_VAULT": str(other)}
        vault, source, layer = hl.find_local_layer(script, env)
        self.assertEqual((vault, source), (installed.resolve(), "installed skill"))
        (installed / "PHEIDIAS.local.md").unlink()
        vault, source, layer = hl.find_local_layer(script, env)
        self.assertEqual((vault, source), (other.resolve(), "$PHEIDIAS_VAULT"))
        vault, source, _ = hl.find_local_layer(script, env, flag_vault=str(installed))
        self.assertEqual((vault, source), (installed.resolve(), "--vault"))

    def test_never_from_current_directory(self):
        cwd_vault = self.make_vault("cwd")
        loose = self.root / "elsewhere" / "heighliner.py"
        old = os.getcwd()
        os.chdir(cwd_vault)
        try:
            self.assertEqual(hl.find_local_layer(loose, {}), (None, None, None))
        finally:
            os.chdir(old)

    def test_parse_and_newer_schema(self):
        vault = self.make_vault("v", schema=3, settings={"keep_awake": "always",
                                                         "machines": {"srv": {"vault": "~/v"}}})
        layer = hl.parse_local_layer(vault / "PHEIDIAS.local.md")
        self.assertEqual(layer.schema_version, 3)
        self.assertTrue(layer.newer_schema)
        self.assertEqual(layer.settings["keep_awake"], "always")
        self.assertEqual(list(layer.machines()), ["srv"])

    def test_template_parses(self):
        layer = hl.parse_local_layer(SKILL / "templates" / "PHEIDIAS.local.example.md")
        self.assertEqual(layer.schema_version, 1)
        self.assertEqual(layer.problems, [])
        self.assertIsInstance(layer.settings.get("machines"), dict)


class SmallHelperTests(unittest.TestCase):
    def test_owns_overlap(self):
        self.assertTrue(hl.owns_overlap(["src/"], ["src/a.py"]))
        self.assertTrue(hl.owns_overlap(["src/*.py"], ["src/a.py"]))
        self.assertTrue(hl.owns_overlap(["./docs/x.md"], ["docs/x.md"]))
        self.assertFalse(hl.owns_overlap(["src/a.py"], ["src/ab.py", "tests/"]))

    def test_durations(self):
        self.assertEqual(hl.parse_duration(30), 1800)
        self.assertEqual(hl.parse_duration("90s"), 90)
        self.assertEqual(hl.parse_duration("2h"), 7200)
        self.assertIsNone(hl.parse_duration(None))
        with self.assertRaises(ValueError):
            hl.parse_duration("soon")

    def test_open_questions(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "questions.md").write_text(
                "- lane-a-1 · open · which file?\n- lane-a-2 · answered · ok\n", encoding="utf-8")
            self.assertEqual(hl.open_questions(Path(tmp)), ["- lane-a-1 · open · which file?"])

    def test_quota_check_without_network(self):
        ctx = context()
        prov = hl.load_provider(ctx, "agy")
        with mock.patch.object(hl, "read_quota", return_value={"agy": {"status": "ok"}}), \
                mock.patch.object(hl.Path, "is_file", return_value=True):
            self.assertEqual(hl.quota_check(ctx, prov).result, hl.OK)
        with mock.patch.object(hl, "read_quota", return_value={"agy": {"status": "unknown"}}), \
                mock.patch.object(hl.Path, "is_file", return_value=True):
            self.assertEqual(hl.quota_check(ctx, prov).result, hl.UNKNOWN)
        with mock.patch.object(hl, "read_quota", return_value=None), \
                mock.patch.object(hl.Path, "is_file", return_value=True):
            self.assertEqual(hl.quota_check(ctx, prov).result, hl.UNKNOWN)


# ---------------------------------------------------------------------------
# End-to-end tests: an installed copy in a temporary vault, fake binaries
# ---------------------------------------------------------------------------

class InstalledCopyTest(unittest.TestCase):
    hc = False

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.root = root
        self.vault = root / "vault"
        inst = self.vault / ".agents" / "skills" / "pheidias"
        (inst / "scripts").mkdir(parents=True)
        shutil.copy2(SCRIPT, inst / "scripts" / "heighliner.py")
        shutil.copytree(SKILL / "providers", inst / "providers")
        shutil.copytree(SKILL / "roles", inst / "roles")
        (inst / "VERSION").write_text("9.8.7\n")
        self.script = inst / "scripts" / "heighliner.py"
        self.home = root / "home"
        self.home.mkdir()
        self.bin = root / "bin"
        self.bin.mkdir()
        for name in ("claude", "codex", "agy"):
            write_exe(self.bin / name, FAKE_PROVIDER)
        if self.hc:
            write_exe(self.bin / "hc", FAKE_HC)
        self.repo = root / "code" / "app"
        self.repo.mkdir(parents=True)
        self.git_env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        self.sh(["git", "init", "-q", "-b", "trunk"], self.repo)
        (self.repo / "README").write_text("x\n")
        (self.repo / ".env").write_text("SECRET=1\n")
        (self.repo / ".gitignore").write_text(".env\nsetup-ran\n")
        self.sh(["git", "add", "README", ".gitignore"], self.repo)
        self.sh(["git", "commit", "-q", "-m", "base"], self.repo)
        self.job_dir = self.vault / "Projects" / "demo" / "jobs" / "job1"
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "brief.md").write_text("Goal: test lane.\n")
        self.args_file = root / "args.txt"
        self.hc_log = root / "hc.log"
        self.extra_env = {}

    def tearDown(self):
        reap_processes(self.root)
        self.tmp.cleanup()

    def env(self, **extra):
        # TMPDIR inside the test folder: a lane FIFO left by a SIGKILLed
        # wrapper (reap_processes) goes away with the folder.
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home), "LANG": "C",
               "TMPDIR": str(self.root), "PHEIDIAS_CHEF_PROVIDER": "claude",
               "FAKE_ARGS": str(self.args_file), "FAKE_HC_LOG": str(self.hc_log),
               "FAKE_REPORT": str(self.job_dir / "reports" / "lane-a.md"), **self.git_env}
        if self.hc:         # the chef runs in a Herdr terminal
            env["HC_TERMINAL_ID"] = "t1"
        env.update(self.extra_env)
        env.update(extra)
        return env

    def sh(self, argv, cwd):
        subprocess.run(argv, cwd=cwd, check=True, capture_output=True,
                       env={**os.environ, **self.git_env})

    def run_hl(self, *args, env=None, cwd=None):
        return subprocess.run([sys.executable, str(self.script), *args],
                              capture_output=True, text=True, env=env or self.env(),
                              cwd=cwd or self.root, stdin=subprocess.DEVNULL, timeout=60)

    def write_record(self, **over):
        rec = record(repo=str(self.repo), **over)
        path = self.root / f"{rec['name']}.json"
        path.write_text(json.dumps(rec))
        return path

    def registry(self, name="lane-a"):
        return json.loads((self.job_dir / "lanes" / f"{name}.json").read_text())

    def launch(self, *flags, env=None, **over):
        res = self.run_hl("launch", str(self.write_record(**over)), "--keep-awake", "no",
                          *flags, env=env)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return res

    def wait(self, *flags, env=None):
        return self.run_hl("wait", "lane-a", "--interval", "0.1", *flags, env=env)


class BackgroundModeTests(InstalledCopyTest):
    """Herdr is not installed: mode B runs as a background process."""

    def test_version_and_check_without_local_layer(self):
        self.assertEqual(self.run_hl("--version").stdout.strip(), "heighliner 9.8.7")
        res = self.run_hl("check")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("local layer: none found", res.stdout)
        self.assertIn("provider claude: 9.9.9 (fake)", res.stdout)
        self.assertIn("not installed", res.stdout)          # opencode
        self.assertIn("could not read  quota claude", res.stdout)
        self.assertIn("mode B lanes run as background processes", res.stdout)
        res = self.run_hl("check", "--mode", "C", "--provider", "claude")
        self.assertEqual(res.returncode, 1)
        self.assertIn("mode C needs Herdr", res.stdout)

    def test_launch_wait_done_and_registry(self):
        res = self.launch(env=self.env(ANTHROPIC_API_KEY="sk-secret", BASH_ENV="/x/rc"))
        self.assertIn("launched lane-a", res.stdout)
        res = self.wait()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("lane-a: done", res.stdout)
        reg = self.registry()
        for key in ("terminal", "machine", "provider", "model", "provider_cli_version",
                    "worktree", "branch", "base_commit", "state", "started_at", "session_id",
                    "last_touched_by", "pid", "inhibitor_pid", "owns", "role", "effort"):
            self.assertIn(key, reg)
        self.assertEqual(reg["state"], "done")
        self.assertEqual(reg["runner"], "background")
        self.assertEqual(reg["provider_cli_version"], "9.9.9 (fake)")
        self.assertEqual(reg["session_id"], "sess-123")
        self.assertNotIn(PROMPT, json.dumps(reg))
        self.assertIn("<prompt>", reg["command"])
        lanes = self.job_dir / "lanes"
        self.assertEqual((lanes / "lane-a.exit").read_text().strip(), "0")
        self.assertTrue((lanes / "lane-a.pid").read_text().strip().isdigit())
        self.assertIn("sess-123", (lanes / "lane-a.log").read_text())
        args = self.args_file.read_text()
        self.assertIn("key=unset", args)           # ANTHROPIC_API_KEY removed
        self.assertIn("bashenv=unset", args)       # clean shell: no BASH_ENV
        self.assertIn("lane=lane-a job=job1", args)
        self.assertIn("You are a worker.", args)
        self.assertIn("Goal: test lane.", args)

    def test_name_taken_and_missing_field(self):
        self.launch()
        self.wait()
        res = self.run_hl("launch", str(self.write_record()), "--keep-awake", "no")
        self.assertEqual(res.returncode, 2)
        self.assertIn("already registered", res.stderr)
        rec = record(repo=str(self.repo), name="lane-b")
        del rec["permission"]
        path = self.root / "bad.json"
        path.write_text(json.dumps(rec))
        res = self.run_hl("launch", str(path))
        self.assertEqual(res.returncode, 2)
        self.assertIn("missing required field(s): permission", res.stderr)
        self.assertFalse((self.job_dir / "lanes" / "lane-b.json").exists())

    def test_explicit_effort_refused_on_launch(self):
        res = self.run_hl("launch", str(self.write_record(effort="max")), "--keep-awake", "no")
        self.assertEqual(res.returncode, 2)
        self.assertIn("--confirm-effort", res.stderr)

    def test_wait_reports_failure(self):
        self.launch(env=self.env(FAKE_MODE="fail"))
        res = self.wait()
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("failed (exit 3)", res.stdout)
        self.assertEqual(self.registry()["state"], "failed")
        self.assertIn("boom", (self.job_dir / "lanes" / "lane-a.log").read_text())

    def test_exit_zero_without_report_is_not_done(self):
        self.launch(env=self.env(FAKE_MODE="noreport"))
        res = self.wait()
        self.assertEqual(res.returncode, 1)
        self.assertIn("no report file", res.stdout)

    def test_wait_reports_quota_stop(self):
        self.launch(env=self.env(FAKE_MODE="quota"))
        self.assertEqual(self.wait().returncode, 7)

    def test_wait_detects_stdin_stall(self):
        self.launch(env=self.env(FAKE_MODE="stdin"))
        time.sleep(0.5)
        res = self.wait()
        self.assertEqual(res.returncode, 4, res.stdout)
        self.assertIn("waiting on stdin", res.stdout)

    def test_wait_detects_log_that_stopped_growing(self):
        self.launch(env=self.env(FAKE_MODE="hang"), provider="codex", model="gpt-6.2-sol")
        res = self.wait("--stall-after", "1")
        self.assertEqual(res.returncode, 4, res.stdout)
        self.assertIn("has not grown", res.stdout)

    def test_buffered_json_output_is_not_a_stall(self):
        # claude and agy print their JSON only at exit: a quiet log is normal.
        self.launch(env=self.env(FAKE_MODE="hang"))
        self.assertTrue(self.registry()["output_buffered"])
        res = self.wait("--stall-after", "1", "--timeout", "2")
        self.assertEqual(res.returncode, 9, res.stdout)

    def test_wait_detects_process_death(self):
        self.launch(env=self.env(FAKE_MODE="die"))
        time.sleep(0.5)
        res = self.wait()
        self.assertEqual(res.returncode, 3, res.stdout)
        self.assertEqual(self.registry()["state"], "lost")

    def test_time_limit_alerts_once_and_check_in(self):
        self.launch(env=self.env(FAKE_MODE="hang"), time_limit="1s")
        time.sleep(1.2)
        res = self.wait()
        self.assertEqual(res.returncode, 8, res.stdout)
        res = self.wait("--timeout", "0.3")
        self.assertEqual(res.returncode, 9, res.stdout)

    def test_owns_overlap_refused(self):
        self.launch(env=self.env(FAKE_MODE="hang"))
        res = self.run_hl("launch", str(self.write_record(name="lane-b", owns=["src/"])),
                          "--keep-awake", "no")
        self.assertEqual(res.returncode, 2)
        self.assertIn("OWNS overlaps live lane 'lane-a'", res.stderr)

    def test_adopt_and_ownership(self):
        self.launch(env=self.env(PHEIDIAS_CHEF_SESSION="chef-1"))
        self.wait()
        self.assertEqual(self.registry()["last_touched_by"], "chef-1")
        res = self.run_hl("launch", str(self.write_record(name="lane-b", owns=["x"])),
                          "--keep-awake", "no", env=self.env(PHEIDIAS_CHEF_SESSION="chef-2"))
        self.assertEqual(res.returncode, 2)
        self.assertIn("heighliner adopt job1", res.stderr)
        res = self.run_hl("adopt", "job1", "--chef-session", "chef-2")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.registry()["last_touched_by"], "chef-2")
        self.assertNotEqual(self.run_hl("adopt", "job1").returncode, 0)  # no session ID

    def test_resume_only_discussion_lane(self):
        self.launch()
        self.wait()
        msg = self.root / "msg.md"
        msg.write_text("Follow-up question.")
        res = self.run_hl("resume", "lane-a", str(msg))
        self.assertEqual(res.returncode, 2)
        self.assertIn("not a discussion lane", res.stderr)

        self.launch(name="peer-a", role="peer", owns=["notes"],
                    env=self.env(FAKE_REPORT=str(self.job_dir / "reports" / "peer-a.md")))
        self.assertEqual(self.run_hl("wait", "peer-a", "--interval", "0.1").returncode, 0)
        res = self.run_hl("resume", "peer-a", str(msg))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.run_hl("wait", "peer-a", "--interval", "0.1").returncode, 0)
        args = self.args_file.read_text().splitlines()
        self.assertEqual(args[:4], ["-p", "--resume", "sess-123", "--model"])
        self.assertIn("Follow-up question.", args)
        self.assertEqual(self.registry("peer-a")["turns"], 2)

    def test_ls_shows_lanes_questions_and_report_running(self):
        self.launch(env=self.env(FAKE_MODE="hang"))
        (self.job_dir / "questions.md").write_text("- lane-a-1 · open · which API?\n")
        (self.job_dir / "reports").mkdir(exist_ok=True)
        (self.job_dir / "reports" / "lane-a.md").write_text("done early\n")
        res = self.run_hl("ls")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("lane-a", res.stdout)
        self.assertIn("open question: - lane-a-1", res.stdout)
        self.assertIn("report written but process still running", res.stdout)
        self.assertIn("hc not installed", res.stdout)

    def test_worktree_clean_stops_on_unmerged_commit(self):
        settings = {"worktree_setup": ["touch setup-ran"], "keep_awake": "ask"}
        (self.vault / "PHEIDIAS.local.md").write_text(
            "Local layer\nSchema version: 1\n\n## Machine settings\n\n```json\n"
            + json.dumps(settings) + "\n```\n")
        self.launch(worktree=True, setup=["touch setup-ran"], secrets=[".env"],
                    env=self.env(FAKE_MODE="commit"))
        self.assertEqual(self.wait().returncode, 0)
        reg = self.registry()
        wt = Path(reg["worktree"])
        self.assertEqual(wt, self.home / ".pheidias" / "worktrees" / "app" / "job1-lane-a")
        self.assertEqual(reg["branch"], "pheidias/job1/lane-a")
        base = subprocess.run(["git", "rev-parse", "trunk"], cwd=self.repo, capture_output=True,
                              text=True).stdout.strip()
        self.assertEqual(reg["base_commit"], base)
        self.assertTrue((wt / "setup-ran").exists())
        self.assertTrue((wt / ".env").exists())
        self.assertFalse((self.repo / "setup-ran").exists())

        res = self.run_hl("clean", "job1")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("not merged", res.stdout)
        self.assertTrue(wt.exists())

        self.sh(["git", "merge", "-q", "pheidias/job1/lane-a"], self.repo)
        res = self.run_hl("clean", "job1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(wt.exists())
        branches = subprocess.run(["git", "branch", "--list", "pheidias/*"], cwd=self.repo,
                                  capture_output=True, text=True).stdout
        self.assertEqual(branches.strip(), "")

    def test_failed_lane_keeps_worktree_without_secrets(self):
        (self.vault / "PHEIDIAS.local.md").write_text(
            "Local layer\nSchema version: 1\n\n## Machine settings\n\n```json\n{}\n```\n")
        self.launch(worktree=True, secrets=[".env"], env=self.env(FAKE_MODE="fail"))
        self.assertEqual(self.wait().returncode, 1)
        wt = Path(self.registry()["worktree"])
        self.assertTrue(wt.exists())
        self.assertFalse((wt / ".env").exists())
        res = self.run_hl("clean", "job1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("kept failed lane", res.stdout)
        self.assertTrue(wt.exists())

    def test_no_worktree_in_vault(self):
        inner = self.vault / "code"
        inner.mkdir()
        self.sh(["git", "init", "-q"], inner)
        rec = record(repo=str(inner), worktree=True)
        path = self.root / "r.json"
        path.write_text(json.dumps(rec))
        res = self.run_hl("launch", str(path), "--keep-awake", "no")
        self.assertEqual(res.returncode, 2)
        self.assertIn("never open a worktree in the vault", res.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "caffeinate is macOS only")
    def test_keep_awake_binds_caffeinate_to_lane(self):
        write_exe(self.bin / "caffeinate", FAKE_CAFFEINATE)
        caff_log = self.root / "caff.log"
        self.extra_env = {"FAKE_CAFF_LOG": str(caff_log)}
        res = self.run_hl("launch", str(self.write_record()), env=self.env(FAKE_MODE="hang"))
        self.assertEqual(res.returncode, 2)
        self.assertIn("keep_awake is not set", res.stderr)
        res = self.run_hl("launch", str(self.write_record()), "--keep-awake", "yes",
                          env=self.env(FAKE_MODE="hang"))
        self.assertEqual(res.returncode, 0, res.stderr)
        reg = self.registry()
        self.assertTrue(reg["inhibitor_pid"])
        self.assertTrue(reg["keep_awake"])
        deadline = time.time() + 5
        while time.time() < deadline and not caff_log.exists():
            time.sleep(0.1)
        self.assertEqual(caff_log.read_text().split(), ["-i", "-w", str(reg["pid"])])


class HerdrModeTests(InstalledCopyTest):
    """A fake `hc` is on PATH: lanes start through `hc run --bg`."""
    hc = True

    def test_launch_and_wait_through_hc(self):
        self.launch()
        log = self.hc_log.read_text()
        self.assertIn("run --bg --json --name lane-a --cwd " + str(self.repo), log)
        self.assertNotIn("--outlive-parent", log)
        reg = self.registry()
        self.assertEqual((reg["terminal"], reg["runner"]), ("t99", "herdr"))
        res = self.wait()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self.registry()["state"], "done")

    def test_mode_c_starts_in_vault_with_repo_attached(self):
        self.launch(mode="C")
        log = self.hc_log.read_text()
        self.assertIn(f"--cwd {self.vault} --outlive-parent", log)
        args = self.args_file.read_text().splitlines()
        self.assertIn("--add-dir", args)
        self.assertEqual(args[args.index("--add-dir") + 1], str(self.repo))
        # Interactive: no one-shot flag and no output format.
        self.assertNotIn("-p", args)
        self.assertNotIn("--output-format", args)
        self.assertEqual(self.wait().returncode, 0)

    def test_mode_c_other_provider_needs_vault_confirmation(self):
        res = self.run_hl("launch", str(self.write_record(mode="C", provider="codex",
                                                          model="gpt-6.2-sol")),
                          "--keep-awake", "no")
        self.assertEqual(res.returncode, 2)
        self.assertIn("--confirm-vault", res.stderr)

    def hc_runs(self):
        log = self.hc_log.read_text() if self.hc_log.exists() else ""
        return [line for line in log.splitlines() if line.startswith("run ")]

    def test_chef_outside_herdr_runs_in_background(self):
        self.launch(env=self.env(HC_TERMINAL_ID=""))
        reg = self.registry()
        self.assertEqual((reg["terminal"], reg["runner"]), (None, "background"))
        self.assertEqual(self.wait(env=self.env(HC_TERMINAL_ID="")).returncode, 0)
        self.assertEqual(self.hc_runs(), [])

    def test_desktop_app_wins_over_an_inherited_terminal_id(self):
        self.launch(env=self.env(CLAUDE_CODE_ENTRYPOINT="claude-desktop"))
        self.assertEqual(self.registry()["runner"], "background")
        self.assertEqual(self.hc_runs(), [])

    def test_runner_flag_overrides_where_the_chef_runs(self):
        self.launch("--runner", "herdr", env=self.env(HC_TERMINAL_ID=""))
        self.assertEqual(self.registry()["runner"], "herdr")

    def test_runner_flag_background_inside_herdr(self):
        self.launch("--runner", "background")
        self.assertEqual(self.registry()["runner"], "background")

    def test_mode_c_outside_herdr_needs_the_runner_flag(self):
        env = self.env(HC_TERMINAL_ID="")
        res = self.run_hl("launch", str(self.write_record(mode="C")), "--keep-awake", "no", env=env)
        self.assertEqual(res.returncode, 2)
        self.assertIn("--runner herdr", res.stderr)
        self.assertFalse((self.job_dir / "lanes" / "lane-a.json").exists())
        self.launch("--runner", "herdr", env=env, mode="C")
        self.assertEqual(self.registry()["runner"], "herdr")

    def test_remote_lanes_use_herdr_from_anywhere(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}), \
                mock.patch.object(hl, "hc_path", return_value="/x/hc"):
            self.assertEqual(hl.pick_runner("B", "box"), "herdr")
            self.assertEqual(hl.pick_runner("C", "box"), "herdr")
            with self.assertRaises(hl.HeighlinerError):
                hl.pick_runner("B", "box", "background")

    def test_ls_lists_unregistered_agents(self):
        res = self.run_hl("ls")
        self.assertIn("unregistered agent: t5 codex", res.stdout)

# ---------------------------------------------------------------------------
# Fix-round tests: gate findings (12-01)
# ---------------------------------------------------------------------------

def limit_block(windows, pools=None, status="ok"):
    block = {"status": status, "windows": windows, "full": any(w.get("full") for w in windows)}
    if pools is not None:
        block["pools"] = pools
    return block


class FixRoundUnitTests(unittest.TestCase):
    def test_parser_keeps_options_before_the_command(self):
        parser = hl.make_parser()
        self.assertEqual(parser.parse_args(["--vault", "/v", "ls"]).vault, "/v")
        self.assertEqual(parser.parse_args(["--chef-session", "c1", "wait", "a"]).chef_session, "c1")
        self.assertEqual(parser.parse_args(["ls", "--vault", "/w"]).vault, "/w")
        self.assertIsNone(parser.parse_args(["ls"]).vault)

    def test_never_args_do_not_scan_the_prompt(self):
        codex = hl.load_provider(context(), "codex")
        kw = dict(model="M", effort="low", permission="auto", workdir=Path("/w"),
                  extra_dirs=[], output_file=None)
        cmd = hl.build_command(codex, prompt="Never set service_tier=fast here.", **kw)
        self.assertIn("Never set service_tier=fast here.", cmd.argv)
        bad = dict(codex, base_argv=codex["base_argv"] + ["-c", "service_tier=fast"])
        with self.assertRaises(hl.HeighlinerError):
            hl.build_command(bad, prompt="p", **kw)
        cmd = hl.build_resume_command(codex, session_id="S", model="M", effort="low",
                                      permission="auto", message="service_tier=fast?",
                                      workdir=Path("/w"))
        self.assertEqual(cmd.argv[-1], "service_tier=fast?")

    def test_interactive_commands(self):
        kw = dict(model="M", effort="medium", permission="auto", prompt=PROMPT,
                  workdir=Path("/vault"), extra_dirs=[Path("/repo")], output_file=None,
                  interactive=True)
        claude = hl.build_command(hl.load_provider(context(), "claude"), **kw)
        self.assertEqual(claude.argv[0], "claude")
        self.assertNotIn("-p", claude.argv)
        self.assertNotIn("--output-format", claude.argv)
        self.assertEqual(claude.argv[-1], PROMPT)
        agy = hl.build_command(hl.load_provider(context(), "agy"), **dict(kw, model="gemini-4-neon"))
        self.assertEqual(agy.argv[:3], ["agy", "-i", PROMPT])
        self.assertNotIn("-p", agy.argv)
        codex = hl.build_command(hl.load_provider(context(), "codex"), **kw)
        self.assertEqual(codex.argv[0], "codex")
        self.assertNotIn("exec", codex.argv)
        with self.assertRaises(hl.HeighlinerError):
            hl.build_command(hl.load_provider(context(), "opencode"), **kw)
        problems = hl.validate_record(context(), record(mode="C", provider="opencode",
                                                        model="p/m", effort="x"))
        self.assertTrue(any("cannot run a mode C lane" in p for p in problems), problems)

    def test_wrong_types_are_named_not_a_traceback(self):
        rec = record(model=["m"], owns={"a": 1}, report=5, time_limit=[1], setup=[1],
                     secrets={"x": 1}, project=3, **{"class": True})
        problems = hl.validate_record(context(), rec)
        text = "\n".join(problems)
        for key in ("model", "owns", "report", "time_limit", "setup", "secrets", "project",
                    "class"):
            self.assertIn(key, text)
        for key in hl.REQUIRED_FIELDS + hl.OPTIONAL_FIELDS:
            for bad in ([], {}, 1, True, [1], {"path": 1}):
                with self.subTest(field=key, value=bad):
                    hl.validate_record(context(), record(**{key: bad}))  # must not raise

    def test_paths_and_setup_rules(self):
        for project in ("/abs/proj", "../up", "a/../../b", "~/p"):
            problems = hl.validate_record(context(), record(project=project))
            self.assertTrue(any("project" in p for p in problems), (project, problems))
        for secret in ("/etc/passwd", "../x", "~/.ssh/id"):
            problems = hl.validate_record(context(), record(worktree=True, secrets=[secret]))
            self.assertTrue(any("secret" in p for p in problems), secret)
        # worktree_setup as a string must not match by substring.
        ctx = context(settings={"worktree_setup": "rm -rf build && npm ci"})
        problems = hl.validate_record(ctx, record(worktree=True, setup=["rm -rf build"]))
        self.assertTrue(any("must be a list" in p for p in problems), problems)

    def test_job_folder_stays_in_vault(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault, outside = root / "vault", root / "outside"
            vault.mkdir()
            outside.mkdir()
            (vault / "proj").symlink_to(outside)
            ctx = hl.Context(vault, "test", None, SKILL, None)
            with self.assertRaises(hl.HeighlinerError):
                hl.job_dir_of(ctx, "proj", "j")
            with self.assertRaises(hl.HeighlinerError):
                hl.job_dir_of(ctx, str(outside), "j")
            self.assertEqual(hl.job_dir_of(ctx, "p2", "j"), vault / "p2" / "jobs" / "j")
            with self.assertRaises(hl.HeighlinerError):
                hl.path_in(vault, "../outside/r.md", "report", vault)

    def test_owns_overlap_normalizes(self):
        self.assertTrue(hl.owns_overlap(["."], ["src/app.py"]))
        self.assertTrue(hl.owns_overlap(["src/a/../app.py"], ["src/app.py"]))
        self.assertTrue(hl.owns_overlap(["app.py"], ["src/app.py"], prefix_a="src"))
        self.assertFalse(hl.owns_overlap(["app.py"], ["src/app.py"], prefix_a="lib"))

    def test_capture_session_id_skips_stderr_and_reads_nested_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            log.write_text('warning: something {not json}\n{\n  "result": {\n'
                           '    "conversation_id": "conv-123"\n  }\n}\ntrailing\n')
            lane = hl.Lane(Path(tmp) / "x.json", {"name": "x", "log": str(log)})
            self.assertEqual(hl.capture_session_id(lane), "conv-123")

    def test_capture_session_id_bounded_on_a_large_brace_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            log.write_text('{"session_id": "s-old"}\n' + "{" * 400_000
                           + '\n{"session_id": "s-end"}\n')
            lane = hl.Lane(Path(tmp) / "x.json", {"name": "x", "log": str(log)})
            start = time.monotonic()
            self.assertEqual(hl.capture_session_id(lane), "s-end")
            self.assertLess(time.monotonic() - start, 5)
            # Beyond the last 256 KB: not read.
            log.write_text('{"session_id": "s-old"}\n' + "x" * hl.SESSION_SCAN_BYTES)
            self.assertIsNone(hl.capture_session_id(lane))

    def test_atomic_writes_under_concurrency(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lanes" / "a.json"
            errors = []

            def writer(n):
                try:
                    for i in range(30):
                        hl.write_json_atomic(path, {"n": n, "i": i})
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertIn("n", json.loads(path.read_text()))
            self.assertEqual([p.name for p in path.parent.iterdir()], ["a.json"])

    def test_quota_cache_and_fresh_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            calls = []

            def fake_limit(ctx, machine="local"):
                calls.append(1)
                return {"claude": limit_block([{"name": "5h", "used_percent": 10, "valid": True}])}

            with mock.patch.object(hl, "run_limit", side_effect=fake_limit):
                hl._QUOTA_CACHE.clear()
                hl.read_quota(context(), job)
                hl._QUOTA_CACHE.clear()
                hl.read_quota(context(), job)
                self.assertEqual(len(calls), 1)                # second launch: cached
                hl._QUOTA_CACHE.clear()
                hl.read_quota(context(), None)
                self.assertEqual(len(calls), 2)                # check: always fresh
                cache = job / hl.QUOTA_CACHE_NAME
                data = json.loads(cache.read_text())
                data["read_at"] -= hl.QUOTA_CACHE_SECONDS + 1
                cache.write_text(json.dumps(data))
                hl._QUOTA_CACHE.clear()
                hl.read_quota(context(), job)
                self.assertEqual(len(calls), 3)                # older than 30 minutes
            hl._QUOTA_CACHE.clear()

    def quota(self, provider, data, model=None):
        ctx = context()
        prov = hl.load_provider(ctx, provider)
        with mock.patch.object(hl, "read_quota", return_value=data), \
                mock.patch.object(hl.Path, "is_file", return_value=True):
            return hl.quota_check(ctx, prov, None, model)

    def test_quota_full_partial_and_agy_pools(self):
        ok = {"name": "5h", "used_percent": 40, "valid": True, "full": False, "pool": None}
        full = {"name": "weekly", "used_percent": 100, "valid": True, "full": True, "pool": None}
        unknown = {"name": "weekly", "used_percent": None, "valid": False, "full": False}
        self.assertEqual(self.quota("claude", {"claude": limit_block([ok])}).result, hl.OK)
        res = self.quota("claude", {"claude": limit_block([ok, full])})
        self.assertEqual(res.result, hl.FAIL)
        self.assertIn("weekly at 100", res.detail)
        self.assertEqual(self.quota("claude", {"claude": limit_block([ok, unknown],
                                                                     status="partial")}).result,
                         hl.UNKNOWN)
        gem = dict(ok, pool="gemini")
        third = dict(unknown, pool="claude-gpt")
        agy = {"agy": limit_block([gem, third], status="partial",
                                  pools={"gemini": {"status": "ok", "full": False},
                                         "claude-gpt": {"status": "unknown", "full": False}})}
        self.assertEqual(self.quota("agy", agy, "gemini-4-neon").result, hl.OK)
        self.assertEqual(self.quota("agy", agy, "claude-opus-5-5").result, hl.UNKNOWN)
        self.assertEqual(self.quota("agy", agy).result, hl.UNKNOWN)   # no model: whole block
        agy_full = {"agy": limit_block([dict(full, pool="claude-gpt"), gem],
                                       pools={"gemini": {"status": "ok", "full": False},
                                              "claude-gpt": {"status": "ok", "full": True}})}
        self.assertEqual(self.quota("agy", agy_full, "gpt-6").result, hl.FAIL)
        self.assertEqual(self.quota("agy", agy_full, "gemini-4-neon").result, hl.OK)

    def test_keep_awake_local_layer_decides(self):
        with mock.patch.object(hl, "warn") as warned:
            self.assertFalse(hl.keep_awake_decision(context(settings={"keep_awake": "never"}),
                                                    [], "yes"))
            self.assertTrue(warned.called)
        self.assertTrue(hl.keep_awake_decision(context(settings={"keep_awake": "always"}), [], None))
        self.assertTrue(hl.keep_awake_decision(context(settings={"keep_awake": "ask"}), [], "yes"))
        self.assertIsNone(hl.keep_awake_decision(context(settings={}), [], None))

    def test_stop_inhibitor_checks_process_identity(self):
        lane = hl.Lane(Path("/nonexistent/x.json"), {"name": "x", "inhibitor_pid": os.getpid()})
        self.assertFalse(hl.stop_inhibitor(lane))        # our own PID is not an inhibitor

    def test_starting_state_and_porcelain(self):
        self.assertIn("starting", hl.STATES)
        self.assertEqual(hl.porcelain_paths(" M aenv\n?? new file\nR  a -> b\n"),
                         ["aenv", "new file", "b"])

    def test_unmerged_count_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            with self.assertRaises(hl.HeighlinerError):  # unborn HEAD: an error, not "0"
                hl.unmerged_count(hl.Host(), tmp, "HEAD", "refs/heads/nothing")

    def test_main_repo_on_the_lanes_machine(self):
        self.assertEqual(hl.main_repo_of({"repo": "/local/app", "repo_on_host": "/srv/app"}),
                         "/srv/app")
        self.assertEqual(hl.main_repo_of({"repo": "/local/app"}), "/local/app")


class LaneStatusTests(unittest.TestCase):
    """lane_status branches with the process, Herdr and files mocked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "jobs" / "j" / "lanes").mkdir(parents=True)
        self.lane = hl.Lane(root / "jobs" / "j" / "lanes" / "a.json", {
            "name": "a", "job": "j", "mode": "C", "machine": "local", "terminal": "t1",
            "report": str(root / "r.md"), "exit_file": str(root / "a.exit"),
            "log": str(root / "a.log"), "pid": 123, "started_at": hl.now_iso()})

    def tearDown(self):
        self.tmp.cleanup()

    def status(self, hc_state, hc=True, now=None, **data):
        self.lane.data.update(data)
        with mock.patch.object(hl.Host, "pid_alive", return_value=True), \
                mock.patch.object(hl, "hc_path", return_value="/x/hc" if hc else None), \
                mock.patch.object(hl, "hc_status", return_value=hc_state):
            return hl.lane_status(self.lane, stall_after=60, now=now)

    def test_herdr_states(self):
        self.assertEqual(self.status("blocked").state, "awaiting permission")
        self.assertEqual(self.status("error").state, "failed")
        self.assertEqual(self.status("idle").state, "stalled")
        self.assertEqual(self.status("working").state, "running")

    def test_idle_with_open_question_is_awaiting_answer(self):
        (self.lane.job_dir / "questions.md").write_text("- a-1 · open · which?\n")
        self.assertEqual(self.status("idle").state, "awaiting answer")

    def test_mode_c_without_herdr_status_has_an_upper_bound(self):
        later = time.time() + 61
        self.assertEqual(self.status(None, now=time.time()).state, "running")
        self.assertEqual(self.status(None, now=later).state, "stalled")
        self.assertEqual(self.status(None, hc=False, now=later).state, "stalled")

    def test_resumed_lane_counts_from_its_new_start(self):
        Path(self.lane.data["log"]).write_text("old turn\n")
        old = time.time() - 3600
        os.utime(self.lane.data["log"], (old, old))
        st = self.status(None, hc=False, mode="B", terminal=None)
        self.assertEqual(st.state, "running", st.detail)


class WrapperTests(unittest.TestCase):
    def run_wrapper(self, tee):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.addCleanup(reap_processes, tmp)
        lane = hl.Lane(tmp / "a.json", {"name": "a", "job": "j", "log": str(tmp / "a.log"),
                                         "exit_file": str(tmp / "a.exit"),
                                         "pid_file": str(tmp / "a.pid")})
        marker = f"{30 + (os.getpid() % 1000) / 1000:.3f}"
        cmd = hl.Command(["sh", "-c", f"echo started; exec sleep {marker}"], tmp, [])
        argv = hl.wrapped_argv(cmd, mode="B", lane=lane, tee=tee)
        hl.spawn_detached(argv, tmp)
        pid = hl.wait_for_pid_file(hl.Host(), lane.data["pid_file"])
        self.assertTrue(pid)
        deadline = time.time() + 5
        while time.time() < deadline and "started" not in (tmp / "a.log").read_text(
                errors="replace") if (tmp / "a.log").exists() else time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(hl.Host().pid_alive(pid, hl.LANE_MARKER))
        os.kill(pid, signal.SIGTERM)
        deadline = time.time() + 5
        while time.time() < deadline and not (tmp / "a.exit").exists():
            time.sleep(0.05)
        self.assertTrue((tmp / "a.exit").exists(), "the wrapper did not record an exit code")
        self.assertNotEqual((tmp / "a.exit").read_text().strip(), "0")
        left = subprocess.run(["pgrep", "-f", f"sleep {marker}"], capture_output=True, text=True)
        self.assertEqual(left.stdout.strip(), "", "the agent child outlived the wrapper")
        self.assertIn("started", (tmp / "a.log").read_text())

    def test_term_reaches_the_agent(self):
        self.run_wrapper(tee=False)

    def test_term_reaches_the_agent_through_tee(self):
        self.run_wrapper(tee=True)


class FixRoundBackgroundTests(InstalledCopyTest):
    def layer(self, settings):
        (self.vault / "PHEIDIAS.local.md").write_text(
            "Local layer\nSchema version: 1\n\n## Machine settings\n\n```json\n"
            + json.dumps(settings) + "\n```\n")

    def test_secret_through_symlink_is_refused_and_outside_file_kept(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "victim.env").write_text("KEEP\n")
        (self.repo / "cfg").symlink_to(outside)
        self.sh(["git", "add", "cfg"], self.repo)
        self.sh(["git", "commit", "-q", "-m", "link"], self.repo)
        self.layer({})
        res = self.run_hl("launch", str(self.write_record(worktree=True,
                                                          secrets=["cfg/victim.env"])),
                          "--keep-awake", "no")
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("symbolic link", res.stderr)
        self.assertEqual((outside / "victim.env").read_text(), "KEEP\n")
        self.assertFalse((self.job_dir / "lanes" / "lane-a.json").exists())

    def test_remove_secrets_leaves_symlinked_paths(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "v.env").write_text("KEEP\n")
        wt = self.root / "wt"
        wt.mkdir()
        (wt / "cfg").symlink_to(outside)
        lane = hl.Lane(self.root / "x.json", {"name": "x", "worktree": str(wt),
                                               "secrets": ["cfg/v.env"]})
        with mock.patch.object(hl, "warn"):
            self.assertEqual(hl.remove_secrets(lane), [])
        self.assertTrue((outside / "v.env").exists())

    def test_report_and_project_outside_are_refused(self):
        res = self.run_hl("launch", str(self.write_record(report=str(self.root / "r.md"))),
                          "--keep-awake", "no")
        self.assertEqual(res.returncode, 2)
        self.assertIn("must stay inside", res.stderr)
        res = self.run_hl("launch", str(self.write_record(project=str(self.repo))),
                          "--keep-awake", "no")
        self.assertEqual(res.returncode, 2)
        self.assertIn("project", res.stderr)
        self.assertFalse((self.repo / "jobs").exists())

    def test_refused_command_creates_nothing(self):
        # build_command runs before the worktree, secrets and registry.
        prov = json.loads((SKILL / "providers" / "claude.json").read_text())
        prov.update(provider="badprov", base_argv=["claude", "--bare", "-p"])
        inst = self.script.parents[1]
        (inst / "providers" / "badprov.json").write_text(json.dumps(prov))
        self.layer({})
        res = self.run_hl("launch", str(self.write_record(provider="badprov", worktree=True,
                                                          secrets=[".env"])),
                          "--keep-awake", "no")
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("never allows", res.stderr)
        self.assertFalse((self.home / ".pheidias" / "worktrees").exists())
        self.assertFalse((self.job_dir / "lanes" / "lane-a.json").exists())

    def test_setup_timeout_marks_failed_and_removes_secrets(self):
        settings = {"worktree_setup": ["make deps"]}
        ctx = hl.Context(self.vault.resolve(), "test",
                         hl.LocalLayer(self.vault / "PHEIDIAS.local.md", 1, settings),
                         SKILL, None)
        rec = self.write_record(worktree=True, setup=["make deps"], secrets=[".env"])
        args = hl.make_parser().parse_args(["launch", str(rec), "--keep-awake", "no"])
        real_run = hl.Host.run

        def run(self_host, argv, cwd=None, timeout=60):
            if argv[0] == "env":
                raise subprocess.TimeoutExpired(argv, timeout)
            return real_run(self_host, argv, cwd=cwd, timeout=timeout)

        with mock.patch.dict(os.environ, {"HOME": str(self.home), **self.git_env}), \
                mock.patch.object(hl, "precheck", return_value=[]), \
                mock.patch.object(hl, "inhibitor_available", return_value=False), \
                mock.patch.object(hl, "hc_path", return_value=None), \
                mock.patch.object(hl.Host, "run", run), \
                mock.patch.object(hl, "say"):
            with self.assertRaises(hl.HeighlinerError):
                hl.cmd_launch(ctx, args)
        reg = self.registry()
        self.assertEqual(reg["state"], "failed")
        self.assertFalse((Path(reg["worktree"]) / ".env").exists())
        state = json.loads((self.job_dir / "lanes" / "lane-a.state.json").read_text())
        self.assertEqual(state["status"], "failed")

    def test_state_file_written_by_heighliner(self):
        self.launch(env=self.env(FAKE_MODE="hang"))
        state = json.loads((self.job_dir / "lanes" / "lane-a.state.json").read_text())
        self.assertEqual(state["status"], "running")
        self.assertEqual(set(state), {"status", "updated_at", "exit_code", "report",
                                      "question_ids", "warning"})

    def test_state_file_after_done(self):
        (self.job_dir / "questions.md").write_text("- lane-a-1 · answered · ok\n")
        self.launch()
        self.assertEqual(self.wait().returncode, 0)
        state = json.loads((self.job_dir / "lanes" / "lane-a.state.json").read_text())
        self.assertEqual((state["status"], state["exit_code"]), ("done", 0))
        self.assertTrue(state["report"].endswith("reports/lane-a.md"))
        self.assertEqual(state["question_ids"], ["lane-a-1"])

    def test_wait_lane_with_job_and_settled_lanes_skipped(self):
        # Same lane name in two jobs: `wait <lane> --job <job>` picks one.
        self.launch(env=self.env(FAKE_MODE="fail"))
        other = self.vault / "Projects" / "demo" / "jobs" / "job2"
        other.mkdir(parents=True)
        (other / "brief.md").write_text("Goal.\n")
        self.launch(job="job2", owns=["y"], env=self.env(FAKE_MODE="hang"))
        res = self.run_hl("wait", "lane-a", "--interval", "0.1")
        self.assertEqual(res.returncode, 2)
        self.assertIn("pass --job", res.stderr)
        res = self.run_hl("wait", "lane-a", "--job", "job1", "--interval", "0.1")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        # job1 now holds a settled failed lane and a running retry.
        self.launch(name="lane-r", owns=["z"], env=self.env(FAKE_MODE="hang"))
        res = self.run_hl("wait", "--job", "job1", "--interval", "0.1", "--timeout", "0.5")
        self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
        self.assertIn("lane-r: still running", res.stdout)

    def test_wait_lane_reports_a_settled_lane_as_recorded(self):
        self.launch(env=self.env(FAKE_MODE="fail"))
        self.assertEqual(self.wait().returncode, 1)
        # Evidence gone: a fresh look would judge the lane differently.
        for p in (self.job_dir / "lanes").glob("lane-a.exit"):
            p.unlink()
        res = self.wait()
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("lane-a: failed (settled earlier)", res.stdout)
        self.assertEqual(self.registry()["state"], "failed")

    def test_timeout_zero_checks_once(self):
        self.launch(env=self.env(FAKE_MODE="hang"))
        start = time.monotonic()
        res = self.wait("--timeout", "0")
        self.assertEqual(res.returncode, 9, res.stdout)
        self.assertLess(time.monotonic() - start, 10)

    def test_no_session_id_warns_and_points_to_adopt(self):
        self.launch(env=self.env(PHEIDIAS_CHEF_SESSION="chef-1"))
        self.wait()
        res = self.run_hl("launch", str(self.write_record(name="lane-b", owns=["x"])),
                          "--keep-awake", "no")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("ownership of job 'job1' is not checked", res.stderr)
        self.assertIn("heighliner adopt job1", res.stderr)
        res = self.run_hl("--chef-session", "chef-2", "launch",
                          str(self.write_record(name="lane-c", owns=["q"])), "--keep-awake", "no")
        self.assertEqual(res.returncode, 2)                 # option before the command counts
        self.assertIn("heighliner adopt job1", res.stderr)

    def test_overlap_in_a_subfolder_of_the_same_repo(self):
        (self.repo / "src").mkdir()
        self.launch(owns=["src/a.py"], env=self.env(FAKE_MODE="hang"))
        rec = record(name="lane-b", repo=str(self.repo / "src"), owns=["a.py"])
        path = self.root / "lane-b.json"
        path.write_text(json.dumps(rec))
        res = self.run_hl("launch", str(path), "--keep-awake", "no")
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("OWNS overlaps live lane 'lane-a'", res.stderr)

    def test_wrong_type_through_the_cli(self):
        res = self.run_hl("launch", str(self.write_record(owns={"x": 1}, model=7)),
                          "--keep-awake", "no")
        self.assertEqual(res.returncode, 2)
        self.assertIn("owns: must be a string or a list", res.stderr)
        self.assertIn("model: must be a string", res.stderr)
        self.assertNotIn("Traceback", res.stderr)

    def test_clean_keeps_a_crashed_lane_not_yet_waited(self):
        self.layer({})
        self.launch(worktree=True, env=self.env(FAKE_MODE="fail"))
        exit_file = self.job_dir / "lanes" / "lane-a.exit"
        deadline = time.time() + 10
        while time.time() < deadline and not exit_file.exists():
            time.sleep(0.1)
        self.assertEqual(self.registry()["state"], "running")
        res = self.run_hl("clean", "job1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("kept failed lane lane-a", res.stdout)
        self.assertTrue(Path(self.registry()["worktree"]).exists())
        self.assertEqual(self.registry()["state"], "failed")

    def git_out(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, capture_output=True,
                              text=True, env={**os.environ, **self.git_env}).stdout

    def test_clean_remote_refs_exact_and_merged(self):
        self.layer({})
        origin = self.root / "origin.git"
        self.sh(["git", "init", "-q", "--bare", str(origin)], self.root)
        self.sh(["git", "remote", "add", "origin", str(origin)], self.repo)
        self.launch(worktree=True, env=self.env(FAKE_MODE="commit"))
        self.assertEqual(self.wait().returncode, 0)
        branch = "pheidias/job1/lane-a"
        self.sh(["git", "push", "-q", "origin", f"{branch}:team/{branch}"], self.repo)
        self.sh(["git", "push", "-q", "origin", branch], self.repo)
        # Someone pushes a further commit to the lane branch on the remote.
        clone = self.root / "clone"
        self.sh(["git", "clone", "-q", "-b", branch, str(origin), str(clone)], self.root)
        (clone / "more.txt").write_text("more\n")
        self.sh(["git", "add", "more.txt"], clone)
        self.sh(["git", "commit", "-q", "-m", "more"], clone)
        self.sh(["git", "push", "-q", "origin", branch], clone)
        self.sh(["git", "fetch", "-q", "origin"], self.repo)
        self.sh(["git", "merge", "-q", branch], self.repo)
        self.assertEqual(hl.remote_refs(hl.Host(), str(self.repo), branch),
                         [("origin", f"refs/remotes/origin/{branch}")])
        res = self.run_hl("clean", "job1", "--delete-remote")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn(f"origin/{branch} not merged", res.stdout)
        self.assertIn(branch, self.git_out("branch", "--list", branch))
        self.sh(["git", "merge", "-q", f"origin/{branch}"], self.repo)
        res = self.run_hl("clean", "job1", "--delete-remote")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        remote_heads = self.git_out("ls-remote", "--heads", str(origin))
        self.assertNotIn(f"refs/heads/{branch}\n", remote_heads + "\n")
        self.assertIn(f"refs/heads/team/{branch}", remote_heads)   # another branch: untouched

    def test_clean_remote_delete_stops_when_the_remote_moved(self):
        self.layer({})
        origin = self.root / "origin.git"
        self.sh(["git", "init", "-q", "--bare", str(origin)], self.root)
        self.sh(["git", "remote", "add", "origin", str(origin)], self.repo)
        self.launch(worktree=True, env=self.env(FAKE_MODE="commit"))
        self.assertEqual(self.wait().returncode, 0)
        branch = "pheidias/job1/lane-a"
        self.sh(["git", "push", "-q", "origin", branch], self.repo)
        self.sh(["git", "merge", "-q", branch], self.repo)
        # Someone pushes to the lane branch; this repository has not fetched it.
        clone = self.root / "clone"
        self.sh(["git", "clone", "-q", "-b", branch, str(origin), str(clone)], self.root)
        (clone / "more.txt").write_text("more\n")
        self.sh(["git", "add", "more.txt"], clone)
        self.sh(["git", "commit", "-q", "-m", "more"], clone)
        self.sh(["git", "push", "-q", "origin", branch], clone)
        moved = self.git_out("rev-parse", "HEAD", cwd=clone).strip()
        res = self.run_hl("clean", "job1", "--delete-remote")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn(f"remote branch origin/{branch} moved", res.stderr)
        self.assertIn(f"{moved}\trefs/heads/{branch}",
                      self.git_out("ls-remote", "--heads", str(origin)))
        # After a fetch and merge the tracking ref matches: the lease deletes it.
        self.sh(["git", "fetch", "-q", "origin"], self.repo)
        self.sh(["git", "merge", "-q", f"origin/{branch}"], self.repo)
        res = self.run_hl("clean", "job1", "--delete-remote")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(f"deleted remote branch origin/{branch}", res.stdout)
        self.assertNotIn(f"refs/heads/{branch}", self.git_out("ls-remote", "--heads", str(origin)))

    def test_clean_deletes_merged_merge_branch_and_keeps_unmerged(self):
        self.layer({})
        self.launch(worktree=True, env=self.env(FAKE_MODE="commit"))
        self.assertEqual(self.wait().returncode, 0)
        self.sh(["git", "branch", "pheidias/job1/main", "pheidias/job1/lane-a"], self.repo)
        res = self.run_hl("clean", "job1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("kept merge branch pheidias/job1/main", res.stdout)
        self.sh(["git", "merge", "-q", "pheidias/job1/main"], self.repo)
        res = self.run_hl("clean", "job1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("deleted merge branch pheidias/job1/main", res.stdout)
        self.assertEqual(self.git_out("branch", "--list", "pheidias/*").strip(), "")

    def test_clean_sees_a_dirty_file_next_to_a_secret(self):
        self.layer({})
        (self.repo / "aenv").write_text("a\n")
        (self.repo / "env").write_text("SECRET\n")
        self.sh(["git", "add", "aenv"], self.repo)
        self.sh(["git", "commit", "-q", "-m", "aenv"], self.repo)
        self.launch(worktree=True, secrets=["env"], env=self.env(FAKE_MODE="ok"))
        self.assertEqual(self.wait().returncode, 0)
        wt = Path(self.registry()["worktree"])
        (wt / "aenv").write_text("changed\n")
        res = self.run_hl("clean", "job1")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("uncommitted changes", res.stdout)


class FixRoundHerdrTests(InstalledCopyTest):
    hc = True

    def test_wait_reads_hc_status(self):
        for hc_state, code in (("blocked", 5), ("error", 1)):
            with self.subTest(hc=hc_state):
                name = f"l-{hc_state}"
                self.launch(name=name, owns=[name], env=self.env(FAKE_MODE="hang"))
                res = self.run_hl("wait", name, "--interval", "0.1",
                                  env=self.env(FAKE_HC_STATUS=hc_state))
                self.assertEqual(res.returncode, code, res.stdout + res.stderr)

    def test_mode_c_idle_without_report_saves_terminal_output(self):
        self.launch(mode="C", env=self.env(FAKE_MODE="hang"))
        res = self.wait(env=self.env(FAKE_HC_STATUS="idle"))
        self.assertEqual(res.returncode, 4, res.stdout + res.stderr)
        log = self.job_dir / "lanes" / "lane-a.log"
        self.assertEqual(log.read_text().strip(), "LAST SCREEN OUTPUT")

    def test_clean_closes_mode_b_tab_without_worktree(self):
        self.launch()
        self.assertEqual(self.wait().returncode, 0)
        res = self.run_hl("clean", "job1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("rm t99", self.hc_log.read_text())
        self.assertTrue(self.registry().get("cleaned_at"))

    def test_remote_machine_reachability(self):
        settings = {"machines": {"srv": {"vault": "/srv/v", "repos": "/srv/code"}}}
        (self.vault / "PHEIDIAS.local.md").write_text(
            "Local layer\nSchema version: 1\n\n## Machine settings\n\n```json\n"
            + json.dumps(settings) + "\n```\n")
        res = self.run_hl("check", "--provider", "claude", "--machine", "srv")
        self.assertIn("machine srv: reachable through hc", res.stdout)
        res = self.run_hl("check", "--provider", "claude", "--machine", "srv",
                          env=self.env(FAKE_HC_EXEC_FAIL="1"))
        self.assertEqual(res.returncode, 1)
        self.assertIn("not reachable", res.stdout)



# ---------------------------------------------------------------------------
# Third fix round: findings of the real-tool trials (12-01)
# ---------------------------------------------------------------------------

class TrialFixUnitTests(unittest.TestCase):
    def test_session_id_from_plain_header_line(self):
        # codex exec prints `session id: <id>` at the top of a plain-text log.
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            log.write_text("OpenAI Codex v0.172.0\n--------\nworkdir: /w\n"
                           "session id: 01a2309f-ed80-7441-b215-2d23a31c7872\n--------\n"
                           + "x" * (hl.SESSION_SCAN_BYTES + 10) + "\nanswer\n")
            lane = hl.Lane(Path(tmp) / "x.json", {"name": "x", "log": str(log)})
            self.assertEqual(hl.capture_session_id(lane), "01a2309f-ed80-7441-b215-2d23a31c7872")
            # A JSON session key in the tail still wins.
            with open(log, "a") as fh:
                fh.write('{"session_id": "from-json"}\n')
            self.assertEqual(hl.capture_session_id(lane), "from-json")

    def test_hc_get_status_object_and_hc_ls_word(self):
        self.assertEqual(hl.agent_state({"app": "antigravity", "kind": "permission",
                                         "state": "blocked"}), "blocked")
        self.assertEqual(hl.agent_state("done"), "done")
        self.assertIsNone(hl.agent_state(None))
        get = {"address": "t1", "state": "live", "status": None}
        with mock.patch.object(hl, "hc_json", return_value=get):
            self.assertIsNone(hl.hc_status("t1"))          # never the terminal's "live"
        get["status"] = {"app": "claude-code", "state": "done"}
        with mock.patch.object(hl, "hc_json", return_value=get):
            self.assertEqual(hl.hc_status("t1"), "done")

    def test_remote_home_is_expanded_on_the_machine(self):
        settings = {"machines": {"srv": {"vault": "~/notes", "repos": "~"}}}
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp).resolve()
            ctx = hl.Context(vault, "test", hl.LocalLayer(vault / "L.md", 1, settings),
                             SKILL, None)
            with mock.patch.object(hl.RemoteHost, "home", return_value="/home/u"):
                self.assertEqual(hl.remote_path(ctx, "srv", vault / "p" / "jobs", "vault"),
                                 "/home/u/notes/p/jobs")
                self.assertEqual(hl.remote_path(ctx, "srv", Path("/x/app"), "repo"),
                                 "/home/u/app")
                self.assertEqual(hl.skill_on_machine(ctx, "srv"),
                                 "/home/u/notes/.agents/skills/pheidias")
        self.assertEqual(hl.expand_home("/abs/~x", hl.Host()), "/abs/~x")

    def test_role_text_paths_point_into_the_skill(self):
        text = hl.role_text(context(), "verifier", "/opt/skill")
        self.assertIn("/opt/skill/references/briefs.md", text)
        self.assertIn("/opt/skill/references/verify.md", text)
        self.assertNotRegex(text, r"(?<![/\w])references/")
        self.assertIn(f"{SKILL}/references/briefs.md", hl.role_text(context(), "peer"))

    def test_linux_inhibitor_blocks_idle_and_drops_a_dead_pid(self):
        spawned = []

        def spawn(argv, cwd):
            spawned.append(argv)
            return 4242

        alive = {4242: False, 77: True}
        with mock.patch.object(hl.sys, "platform", "linux"), \
                mock.patch.object(hl.shutil, "which", return_value="/usr/bin/systemd-inhibit"), \
                mock.patch.object(hl, "spawn_detached", side_effect=spawn), \
                mock.patch.object(hl, "INHIBITOR_SETTLE_SECONDS", 0), \
                mock.patch.object(hl.Host, "pid_alive",
                                  side_effect=lambda pid, marker=None: alive[pid]), \
                mock.patch.object(hl, "warn") as warned:
            self.assertIsNone(hl.start_inhibitor(77, "/nonexistent/r.md", "a"))
            self.assertTrue(warned.called)
            self.assertIn("--what=idle", spawned[0])
            alive[4242] = True
            self.assertEqual(hl.start_inhibitor(77, "/nonexistent/r.md", "a"), 4242)

    def test_mode_c_wrapper_gives_the_agent_the_terminal_and_keeps_the_exit_code(self):
        self.assertIn("set -m", hl.WRAPPER_C)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            lane = hl.Lane(tmp / "a.json", {"name": "a", "job": "j", "log": str(tmp / "a.log"),
                                             "exit_file": str(tmp / "a.exit"),
                                             "pid_file": str(tmp / "a.pid")})
            argv = hl.wrapped_argv(hl.Command(["sh", "-c", "exit 3"], tmp, []), mode="C",
                                   lane=lane, tee=True)
            self.assertIn("PHEIDIAS_MODE=C", argv)
            subprocess.run(argv, cwd=tmp, capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=30)
            self.assertEqual((tmp / "a.exit").read_text().strip(), "3")


class TrialFixBackgroundTests(InstalledCopyTest):
    def args(self):
        return self.args_file.read_text().splitlines()

    def test_worktree_lane_gets_the_git_and_report_folders(self):
        (self.vault / "PHEIDIAS.local.md").write_text(
            "Local layer\nSchema version: 1\n\n## Machine settings\n\n```json\n{}\n```\n")
        self.launch(worktree=True, provider="codex", model="gpt-6.2-sol")
        self.assertEqual(self.wait().returncode, 0)
        args = self.args()
        dirs = [args[i + 1] for i, a in enumerate(args) if a == "--add-dir"]
        git_dir = self.repo / ".git"
        # Only what a commit writes, never the whole shared git folder.
        self.assertEqual(dirs, [str(git_dir / "objects"), str(git_dir / "refs"),
                                str(git_dir / "logs"), str(git_dir / "worktrees" / "job1-lane-a"),
                                str(self.job_dir / "reports")])
        self.assertNotIn(str(git_dir), dirs)
        self.assertEqual(self.registry()["extra_dirs"], dirs)
        self.assertIn("mode=B", self.args_file.read_text())
        report = self.job_dir / "reports" / "lane-a.md"
        self.assertTrue(any(f"Write your report to {report}." in line for line in args))

    def test_read_only_lane_report_from_the_last_message(self):
        self.launch(provider="codex", model="gpt-6.2-sol", permission="read-only", role="peer",
                    env=self.env(FAKE_MODE="lastmsg"))
        res = self.wait()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        args = self.args()
        dirs = [args[i + 1] for i, a in enumerate(args) if a == "--add-dir"]
        self.assertEqual(dirs, [str(self.job_dir / "reports")])   # no git folder
        self.assertIn("last message", res.stdout)
        self.assertEqual((self.job_dir / "reports" / "lane-a.md").read_text().strip(),
                         "the answer")
        self.assertEqual(self.registry()["session_id"], "01ab-cd")

    def test_vault_refusal_comes_before_the_quota_reading(self):
        args = hl.make_parser().parse_args(
            ["launch", str(self.write_record(mode="C", provider="codex", model="gpt-6.2-sol")),
             "--keep-awake", "no"])
        ctx = hl.Context(self.vault.resolve(), "test", None, self.script.parents[1], None)
        with mock.patch.object(hl, "precheck", side_effect=AssertionError("quota read")):
            with self.assertRaises(hl.HeighlinerError) as caught:
                hl.cmd_launch(ctx, args)
        self.assertIn("--confirm-vault", str(caught.exception))


class TrialFixHerdrTests(InstalledCopyTest):
    hc = True

    def remote_layer(self):
        rvault = self.home / "rvault"
        settings = {"machines": {"srv": {"vault": "~/rvault", "repos": str(self.root / "code")}}}
        (self.vault / "PHEIDIAS.local.md").write_text(
            "Local layer\nSchema version: 1\n\n## Machine settings\n\n```json\n"
            + json.dumps(settings) + "\n```\n")
        return rvault

    def test_mode_c_unrecognized_agent_stalls_and_blocked_awaits_permission(self):
        self.launch(mode="C", env=self.env(FAKE_MODE="hang"))
        res = self.wait("--stall-after", "1", "--timeout", "10",
                        env=self.env(FAKE_HC_STATUS="null"))
        self.assertEqual(res.returncode, 4, res.stdout + res.stderr)
        self.launch(mode="C", name="lane-b", owns=["b"], env=self.env(FAKE_MODE="hang"))
        res = self.run_hl("wait", "lane-b", "--interval", "0.1",
                          env=self.env(FAKE_HC_STATUS="blocked"))
        self.assertEqual(res.returncode, 5, res.stdout + res.stderr)

    def test_remote_lane_folders_and_report_copied_back(self):
        rvault = self.remote_layer()
        rjob = rvault / "Projects" / "demo" / "jobs" / "job1"
        res = self.run_hl("launch", str(self.write_record(machine="srv")), "--keep-awake", "no",
                          env=self.env(FAKE_REPORT=str(rjob / "reports" / "lane-a.md")))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("provider claude on srv: 9.9.9 (fake)", res.stdout)
        self.assertTrue((rjob / "lanes").is_dir())             # made before the start
        reg = self.registry()
        self.assertEqual(reg["log"], str(rjob / "lanes" / "lane-a.log"))
        self.assertIn(f"Write your report to {rjob / 'reports' / 'lane-a.md'}.",
                      self.args_file.read_text())
        res = self.wait()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("copied the report from srv", res.stdout)
        self.assertEqual((self.job_dir / "reports" / "lane-a.md").read_text().strip(), "report")
        state = json.loads((self.job_dir / "lanes" / "lane-a.state.json").read_text())
        self.assertEqual(state["report"], str(self.job_dir / "reports" / "lane-a.md"))

    def test_check_measures_the_remote_machine(self):
        self.remote_layer()
        res = self.run_hl("check", "--provider", "claude", "--machine", "srv")
        self.assertIn("provider claude on srv: 9.9.9 (fake)", res.stdout)
        self.assertIn("limit skill not installed in srv's vault", res.stdout)
        res = self.run_hl("check", "--provider", "claude", "--machine", "srv",
                          env=self.env(FAKE_HC_EXEC_FAIL="1"))
        self.assertEqual(res.returncode, 1)
        self.assertIn("machine not reachable", res.stdout)


class BlindTrialFixTests(unittest.TestCase):
    """Fixes from the blind chef trial."""

    def test_empty_owns_only_on_a_read_only_lane(self):
        for empty in ([], None, ""):
            with self.subTest(owns=empty):
                self.assertEqual(hl.validate_record(
                    context(), record(owns=empty, permission="read-only", role="peer")), [])
                problems = hl.validate_record(context(), record(owns=empty))
                self.assertEqual(problems, ["owns: empty; only a read-only lane may have no OWNS"])
        rec = record(permission="read-only")
        del rec["owns"]
        self.assertIn("missing required field(s): owns", hl.validate_record(context(), rec)[0])
        self.assertIn("do_not_touch: empty",
                      hl.validate_record(context(), record(do_not_touch=[])))

    def test_path_refusal_names_the_job_folder(self):
        with self.assertRaises(hl.HeighlinerError) as caught:
            hl.path_in(Path("/v/p/jobs/j"), "../x.md", "report", Path("/v/p/jobs/j"))
        self.assertIn("read from the job folder /v/p/jobs/j", str(caught.exception))

    def test_marker_carries_owns_and_do_not_touch(self):
        marker = next(line for line in hl.compose_prompt(context(), record(), "B.").splitlines()
                      if line.startswith("[Pheidias lane]"))
        self.assertIn("OWNS: src/a.py. DO-NOT-TOUCH: src/b.py.", marker)
        prompt = hl.compose_prompt(context(), record(owns=[], permission="read-only"), "B.")
        self.assertIn("OWNS: nothing (read-only).", prompt)

    def run_b_wrapper(self, command, *, term=False):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.addCleanup(reap_processes, tmp)
        fifo_dir = tmp / "t"
        fifo_dir.mkdir()
        lane = hl.Lane(tmp / "a.json", {"name": "a", "job": "j", "log": str(tmp / "a.log"),
                                         "exit_file": str(tmp / "a.exit"),
                                         "pid_file": str(tmp / "a.pid")})
        argv = hl.wrapped_argv(hl.Command(["sh", "-c", command], tmp, []), mode="B",
                               lane=lane, tee=True)
        argv.insert(argv.index("PHEIDIAS_LANE=a"), f"TMPDIR={fifo_dir}")
        hl.spawn_detached(argv, tmp)
        pid = hl.wait_for_pid_file(hl.Host(), lane.data["pid_file"])
        self.assertTrue(pid)
        if term:
            deadline = time.time() + 5
            while time.time() < deadline and not list(fifo_dir.iterdir()):
                time.sleep(0.05)
            self.assertTrue(list(fifo_dir.iterdir()), "no FIFO was made")
            os.kill(pid, signal.SIGTERM)
        deadline = time.time() + 10
        while time.time() < deadline and (not (tmp / "a.exit").exists()
                                          or hl.Host().pid_alive(pid)):
            time.sleep(0.05)
        self.assertTrue((tmp / "a.exit").exists())
        self.assertEqual(list(fifo_dir.iterdir()), [], "the FIFO was left behind")

    def test_fifo_removed_on_normal_exit(self):
        self.run_b_wrapper("echo hi")

    def test_fifo_removed_when_the_wrapper_is_stopped(self):
        self.run_b_wrapper("exec sleep 30", term=True)


class BlindTrialWaitTests(InstalledCopyTest):
    def test_wait_on_a_job_name_suggests_job_flag(self):
        self.launch()
        self.assertEqual(self.wait().returncode, 0)
        res = self.run_hl("wait", "job1", "--interval", "0.1")
        self.assertEqual(res.returncode, 2)
        self.assertIn("did you mean --job job1?", res.stderr)
        res = self.run_hl("wait", "nope", "--interval", "0.1")
        self.assertNotIn("did you mean", res.stderr)

    def test_unreadable_brief_names_the_job_folder(self):
        res = self.run_hl("launch", str(self.write_record(brief="missing.md")),
                          "--keep-awake", "no")
        self.assertEqual(res.returncode, 2)
        self.assertIn(f"read from the job folder {self.job_dir}", res.stderr)


class ReadOnlyByBriefTests(InstalledCopyTest):
    """A read-only lane on a provider without a read-only lock (agy): auto
    permission, a READ-ONLY prompt line, and the repo compared after the lane."""

    def launch_agy(self, **env):
        return self.launch(provider="agy", model="gemini-4-neon", permission="read-only",
                           role="peer", owns=[], env=self.env(**env))

    def test_record_is_accepted_and_runs_with_auto(self):
        self.assertEqual(hl.validate_record(context(), record(
            provider="agy", model="gemini-4-neon", permission="read-only", owns=[],
            role="peer")), [])
        res = self.launch_agy()
        self.assertIn("lane-a: read-only by brief (agy has no lock); checked after the lane",
                      res.stdout)
        snap = self.registry()["read_only_check"]
        self.assertEqual(snap["root"], str(self.repo))
        res = self.wait()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("lane-a: done", res.stdout)
        args = self.args_file.read_text()
        self.assertNotIn("--dangerously-skip-permissions", args)
        self.assertIn("READ-ONLY: do not create, edit, move or delete any file except "
                      f"your report and {self.job_dir / 'questions.md'}.", args)

    def test_already_dirty_repo_is_not_blamed_on_the_lane(self):
        (self.repo / "README").write_text("dirty before\n")
        (self.repo / "notes.txt").write_text("untracked\n")
        self.launch_agy()
        self.assertEqual(self.wait().returncode, 0)

    def test_a_change_is_done_with_a_warning(self):
        # Chef decision: a change is not `failed` (it may be a sibling lane's or
        # the user's); the lane is done and the chef is told to check it.
        (self.repo / "README").write_text("dirty before\n")   # a further edit still shows
        self.launch_agy(FAKE_MODE="touch")
        res = self.wait()
        self.assertEqual(res.returncode, hl.EXIT["done"], res.stdout + res.stderr)
        self.assertIn("lane-a: ! repo changed during the lane: README; check it", res.stdout)
        reg = self.registry()
        self.assertEqual(reg["state"], "done")
        self.assertIn("README", reg["warning"])
        state = json.loads((self.job_dir / "lanes" / "lane-a.state.json").read_text())
        self.assertIn("README", state["warning"])
        res = self.wait()                                  # settled: the warning is repeated
        self.assertEqual(res.returncode, 0)
        self.assertIn("repo changed during the lane", res.stdout)
        self.assertIn("repo changed during the lane", self.run_hl("ls").stdout)

    def test_a_commit_is_reported(self):
        self.launch_agy(FAKE_MODE="commit")
        res = self.wait()
        self.assertEqual(res.returncode, hl.EXIT["done"], res.stdout + res.stderr)
        self.assertIn("HEAD moved to", res.stdout)

    def test_report_and_job_folder_inside_the_repo_are_not_a_change(self):
        job = self.repo / "jobs" / "j"
        before = hl.tree_snapshot(hl.Host(), str(self.repo), [str(job)])
        (job / "reports").mkdir(parents=True)
        (job / "reports" / "r.md").write_text("report\n")
        (job / "questions.md").write_text("- a-1 · open · which?\n")
        (job / "lanes").mkdir()
        (job / "lanes" / "a.log").write_text("log\n")
        lane = hl.Lane(self.root / "a.json", {"name": "a", "machine": "local",
                                              "read_only_check": before})
        done = hl.Status("done", "exit 0 and report in place")
        self.assertIs(hl.read_only_status(lane, done), done)
        (self.repo / "new.txt").write_text("x\n")
        after = hl.read_only_status(lane, done)
        self.assertEqual((after.state, after.detail), ("done", done.detail))
        self.assertEqual(after.warning, "repo changed during the lane: new.txt; check it")

    def test_launch_excludes_the_whole_job_folder(self):
        self.launch_agy()
        self.assertEqual(self.registry()["read_only_check"]["exclude"], [str(self.job_dir)])

    def test_snapshot_hashes_in_one_call_and_still_sees_edits(self):
        for n in range(5):
            (self.repo / f"u{n}.txt").write_text(f"{n}\n")
        calls = []
        real = hl.Host.run

        def counting(host, argv, *a, **k):
            if "hash-object" in argv:
                calls.append(argv)
            return real(host, argv, *a, **k)

        with mock.patch.object(hl.Host, "run", counting):
            snap = hl.tree_snapshot(hl.Host(), str(self.repo), [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(snap["entries"]), 5)
        (self.repo / "u3.txt").write_text("changed\n")
        again = hl.tree_snapshot(hl.Host(), str(self.repo), [])
        self.assertNotEqual(snap["entries"]["u3.txt"], again["entries"]["u3.txt"])
        self.assertEqual(snap["entries"]["u2.txt"], again["entries"]["u2.txt"])
        # A path git cannot hash (a nested repository) falls back to one call each.
        inner = self.repo / "inner"
        inner.mkdir()
        self.sh(["git", "init", "-q"], inner)
        (inner / "f").write_text("f\n")
        self.sh(["git", "add", "f"], inner)
        self.sh(["git", "commit", "-q", "-m", "i"], inner)
        snap = hl.tree_snapshot(hl.Host(), str(self.repo), [])
        self.assertTrue(snap["entries"]["u2.txt"].startswith("?? "))
        self.assertNotIn("?", snap["entries"]["u2.txt"][3:])

    def test_resume_takes_a_fresh_snapshot(self):
        self.launch(provider="agy", model="gemini-4-neon", permission="read-only", role="peer",
                    owns=[], name="peer-a", report="reports/peer-a.md",
                    env=self.env(FAKE_REPORT=str(self.job_dir / "reports" / "peer-a.md")))
        self.assertEqual(self.run_hl("wait", "peer-a", "--interval", "0.1").returncode, 0)
        (self.repo / "README").write_text("the chef edited this between turns\n")
        msg = self.root / "msg.md"
        msg.write_text("Next question.")
        res = self.run_hl("resume", "peer-a", str(msg),
                          env=self.env(FAKE_REPORT=str(self.job_dir / "reports" / "peer-a.md")))
        self.assertEqual(res.returncode, 0, res.stderr)
        res = self.run_hl("wait", "peer-a", "--interval", "0.1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("repo changed", res.stdout)

    def test_locked_providers_are_unchanged(self):
        self.launch(provider="codex", model="gpt-6.2-sol", permission="read-only", role="peer",
                    owns=[])
        self.assertNotIn("read_only_check", self.registry())
        self.assertEqual(self.wait().returncode, 0)
        self.assertNotIn("READ-ONLY:", self.args_file.read_text())


# ---------------------------------------------------------------------------
# Pre-release fix round: adversary, diff-reading and verifier findings
# ---------------------------------------------------------------------------

class PreReleaseUnitTests(unittest.TestCase):
    def tmp_lane(self, **data):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "jobs" / "j" / "lanes").mkdir(parents=True)
        base = {"name": "a", "job": "j", "mode": "B", "machine": "local", "pid": 4242,
                "report": str(tmp / "r.md"), "exit_file": str(tmp / "a.exit"),
                "log": str(tmp / "a.log"), "started_at": hl.now_iso()}
        base.update(data)
        return tmp, hl.Lane(tmp / "jobs" / "j" / "lanes" / "a.json", base)

    def test_exit_code_written_after_the_first_read_is_not_lost(self):
        # diff 1 (CI cause): the wrapper writes .exit and ends between the
        # exit-file read and the PID check.
        tmp, lane = self.tmp_lane()
        Path(lane.data["report"]).write_text("r\n")

        def ended(_host, _pid, _marker=None):
            Path(lane.data["exit_file"]).write_text("0\n")
            return False

        with mock.patch.object(hl.Host, "pid_alive", ended):
            st = hl.observe_lane(lane, stall_after=60)
        self.assertEqual(st.state, "done", st.detail)
        with mock.patch.object(hl.Host, "pid_alive", return_value=False):
            Path(lane.data["exit_file"]).unlink()
            self.assertEqual(hl.observe_lane(lane, stall_after=60).state, "lost")

    def test_session_id_from_the_provider_not_the_agent(self):
        # diff 3: Codex, the first header line of the turn; JSON providers,
        # the last object that starts a line. Echoed prompts and agent text
        # with a session key are never taken.
        tmp, lane = self.tmp_lane(session_source="header")
        log = Path(lane.data["log"])
        log.write_text("OpenAI Codex\n--------\nsession id: real-1\n--------\nuser\n"
                       "Brief text\nsession id: evil\n")
        self.assertEqual(hl.capture_session_id(lane), "real-1")
        offset = log.stat().st_size
        with open(log, "a") as fh:
            fh.write("--------\nsession id: real-2\n--------\nsession id: evil-2\n")
        lane.data["log_offset"] = offset
        self.assertEqual(hl.capture_session_id(lane), "real-2")    # the resumed turn's header
        tmp, lane = self.tmp_lane(session_source="json")
        Path(lane.data["log"]).write_text(
            'stderr: {"session_id": "evil-early"}\n'
            '{"type":"result","result":"text {\\"session_id\\": \\"evil\\"}","session_id":"real"}\n'
            'trailing stderr {"session_id": "evil-late"}\n')
        self.assertEqual(hl.capture_session_id(lane), "real")

    def test_last_message_from_the_json_result(self):
        tmp, lane = self.tmp_lane(permission="read-only", last_message_json_key="result",
                                  last_message_file=str(Path("/nonexistent/x.md")))
        lane.data["report"] = str(tmp / "nested" / "dir" / "r.md")
        Path(lane.data["log"]).write_text('noise\n{"type":"result","result":"final answer"}\n')
        self.assertTrue(hl.report_from_last_message(lane, hl.Host()))
        self.assertEqual(Path(lane.data["report"]).read_text(), "final answer\n")
        # A last-message file is copied into a folder that did not exist yet
        # (Gemini 14).
        last = tmp / "last.md"
        last.write_text("from file\n")
        lane.data.update(last_message_file=str(last), report=str(tmp / "other" / "r.md"))
        self.assertTrue(hl.report_from_last_message(lane, hl.Host()))
        self.assertEqual(Path(lane.data["report"]).read_text(), "from file\n")

    def test_read_only_lock_without_a_written_report(self):
        # Claude plan mode and Codex's read-only sandbox write no file (tested
        # with real runs): mode B saves the last message, mode C is refused.
        for provider, model in (("claude", "claude-opus-5-5"), ("codex", "gpt-6.2-sol")):
            with self.subTest(provider=provider):
                rec = record(provider=provider, model=model, permission="read-only", owns=[],
                             role="peer")
                self.assertEqual(hl.validate_record(context(), rec), [])
                problems = hl.validate_record(context(), dict(rec, mode="C"))
                self.assertEqual(len(problems), 1)
                self.assertIn("read-only mode C lane", problems[0])
                self.assertIn("run it as mode B", problems[0])
        rec = record(provider="agy", model="gemini-4-neon", permission="read-only", owns=[],
                     mode="C")
        self.assertEqual(hl.validate_record(context(), rec), [])   # read-only by brief
        prov = hl.load_provider(context(), "codex")
        prov["output"] = dict(prov["output"], last_message_args=[])
        self.assertIn("gives no last message",
                      hl.read_only_report_problem(prov, "B", "read-only"))

    def test_sub_agents_in_the_marker_and_refused_where_impossible(self):
        prompt = hl.compose_prompt(context(), record(sub_agents=True), "B.")
        self.assertIn("Sub-agents: allowed.", prompt)
        prompt = hl.compose_prompt(context(), record(), "B.")
        self.assertIn("Sub-agents: not allowed.", prompt)
        with tempfile.TemporaryDirectory() as tmp:
            skill = Path(tmp) / "pheidias"
            shutil.copytree(SKILL / "providers", skill / "providers")
            shutil.copytree(SKILL / "roles", skill / "roles")
            prov = json.loads((skill / "providers" / "claude.json").read_text())
            prov["capabilities"]["sub_agents"] = False
            (skill / "providers" / "claude.json").write_text(json.dumps(prov))
            ctx = hl.Context(None, "test", None, skill, None)
            self.assertIn("sub_agents: claude cannot open sub-agents",
                          hl.validate_record(ctx, record(sub_agents=True)))

    def test_chef_provider_detection(self):
        self.assertEqual(hl.detect_chef_provider(None, {"CLAUDECODE": "1"}), "claude")
        self.assertEqual(hl.detect_chef_provider(None, {"CODEX_THREAD_ID": "t"}), "codex")
        self.assertIsNone(hl.detect_chef_provider(None, {}))
        both = {"CLAUDECODE": "1", "CODEX_THREAD_ID": "t"}       # nested CLIs: unknown
        self.assertIsNone(hl.detect_chef_provider(None, both))
        self.assertEqual(hl.detect_chef_provider(None, dict(both, PHEIDIAS_CHEF_PROVIDER="agy")),
                         "agy")
        self.assertEqual(hl.detect_chef_provider("Codex", {"CLAUDECODE": "1"}), "codex")

    def quota(self, provider, block, model=None):
        ctx = context()
        prov = hl.load_provider(ctx, provider)
        return hl.quota_check(ctx, prov, None, model, block=block)

    def test_model_window_binds_only_its_model(self):
        # Codex 5: a full opus window must not stop a lane on another model.
        ok = {"name": "5-hour", "used_percent": 20, "valid": True, "full": False, "model": None}
        opus = {"name": "seven day opus", "used_percent": 100, "valid": True, "full": True,
                "model": "opus"}
        new = limit_block([ok, opus])
        new["full"] = False                    # limit.py: model windows never fill the block
        res = self.quota("claude", new, "claude-sonnet-5")
        self.assertEqual(res.result, hl.OK, res.detail)
        self.assertIn("binds only opus lanes", res.detail)
        res = self.quota("claude", new, "claude-opus-5-5")
        self.assertEqual(res.result, hl.FAIL)
        self.assertIn("seven day opus at 100", res.detail)
        self.assertEqual(self.quota("claude", new).result, hl.OK)    # check, no model
        old = limit_block([ok, {k: v for k, v in opus.items() if k != "model"}])
        # An older limit.py without `model`: every window binds (unchanged).
        self.assertEqual(self.quota("claude", old, "claude-sonnet-5").result, hl.FAIL)
        # agy: a model window inside a pool binds only its model too.
        gem = dict(ok, pool="claude-gpt")
        agy = limit_block([gem, dict(opus, pool="claude-gpt")],
                          pools={"claude-gpt": {"status": "ok", "full": False}})
        self.assertEqual(self.quota("agy", agy, "gpt-6").result, hl.OK)
        self.assertEqual(self.quota("agy", agy, "claude-opus-5-5-medium").result, hl.FAIL)

    def test_login_only_from_a_live_reading(self):
        # Codex 9: a cache, an observation file or session files do not show
        # who is signed in now.
        window = {"name": "5-hour", "used_percent": 1, "valid": True, "full": False}
        for source, expected in (("codexbar CLI (cli)", hl.OK),
                                 ("https://api.example.invalid/usage", hl.OK),
                                 ("/home/u/.claude.json", hl.UNKNOWN),
                                 ("/home/u/.codex/sessions", hl.UNKNOWN)):
            with self.subTest(source=source):
                block = {"source": source, "windows": [window], "stale": False}
                self.assertEqual(hl.login_check("claude", "", block).result, expected)
        block = {"source": "codexbar CLI (cli)", "windows": [window], "stale": True}
        self.assertEqual(hl.login_check("claude", "", block).result, hl.UNKNOWN)
        self.assertEqual(hl.login_check("claude", "", None).result, hl.UNKNOWN)

    def test_quota_reading_age_is_shown(self):
        hl._QUOTA_READ_AT["local"] = time.time() - 600
        self.addCleanup(hl._QUOTA_READ_AT.clear)
        res = self.quota("claude", limit_block([{"name": "5-hour", "used_percent": 1,
                                                  "valid": True, "full": False}]))
        self.assertIn("reading from 10 min ago", res.detail)

    def test_check_mode_c_tests_the_interactive_command(self):
        # Codex 10: the same capability check as launch.
        ctx = context()
        with mock.patch.object(hl, "provider_version", return_value=(hl.OK, "1.0")), \
                mock.patch.object(hl, "hc_path", return_value="/x/hc"), \
                mock.patch.object(hl, "quota_block",
                                  return_value=(None, hl.CheckResult("quota", hl.UNKNOWN))):
            results = hl.precheck(ctx, provider=hl.load_provider(ctx, "opencode"), mode="C")
            self.assertIn(("mode C opencode", hl.FAIL), [(r.item, r.result) for r in results])
            results = hl.precheck(ctx, provider=hl.load_provider(ctx, "claude"), mode="C")
            self.assertFalse(any(r.result == hl.FAIL for r in results))
            results = hl.precheck(ctx, provider=None, mode="C")        # all: not a failure
            self.assertIn(("mode C opencode", "-"), [(r.item, r.result) for r in results])

    def test_local_entry_in_machines_is_not_a_remote(self):
        ctx = context(settings={"machines": {"local": {"vault": "~/v", "repos": "~/c"}}})
        with mock.patch.object(hl, "provider_version", return_value=(hl.OK, "1.0")), \
                mock.patch.object(hl, "machine_check",
                                  side_effect=AssertionError("local checked through hc")):
            hl.precheck(ctx, provider=hl.load_provider(ctx, "claude"))

    def test_resume_passes_the_report_folder(self):
        # Gemini 1: a resumed turn gets the extra folders of the first.
        ctx = context()
        claude = hl.load_provider(ctx, "claude")
        cmd = hl.build_resume_command(claude, session_id="s", model="m", effort="low",
                                      permission="auto", message="M", workdir=Path("/w"),
                                      extra_dirs=[Path("/v/reports"), Path("/r/.git/objects")])
        self.assertEqual([cmd.argv[i + 1] for i, a in enumerate(cmd.argv) if a == "--add-dir"],
                         ["/v/reports", "/r/.git/objects"])
        codex = hl.load_provider(ctx, "codex")
        cmd = hl.build_resume_command(codex, session_id="s", model="m", effort="low",
                                      permission="auto", message="M", workdir=Path("/w"),
                                      extra_dirs=hl.resume_dirs({
                                          "report": "/v/reports/r.md",
                                          "extra_dirs": ["/r/.git/objects", "/v/reports"]}))
        self.assertNotIn("--add-dir", cmd.argv)                # exec resume has none
        self.assertIn('sandbox_workspace_write.writable_roots=["/v/reports"]', cmd.argv)

    def test_resume_archives_the_previous_report(self):
        tmp, lane = self.tmp_lane()
        report = Path(lane.data["report"])
        report.write_text("turn 1\n")
        local = tmp / "local-copy.md"
        local.write_text("turn 1\n")
        lane.data["report_local"] = str(local)
        hl.archive_report(lane, hl.Host(), 1)
        self.assertFalse(report.exists())
        self.assertFalse(local.exists())
        self.assertEqual(Path(f"{report}.turn1").read_text(), "turn 1\n")

    def test_no_max_ssh_in_heighliner(self):
        # Chef decision: heighliner reaches a remote machine only through hc,
        # so it has no per-machine SSH cap to enforce.
        self.assertNotIn("max_ssh", SCRIPT.read_text())
        self.assertNotIn("ssh ", SCRIPT.read_text().replace("SSH session", ""))


class PreReleaseBackgroundTests(InstalledCopyTest):
    def other_project_job(self):
        """A second project with a job of the same name (Codex 7)."""
        other = self.vault / "Projects" / "other" / "jobs" / "job1"
        (other / "lanes").mkdir(parents=True)
        reg = dict(self.registry(), state="failed")
        (other / "lanes" / "lane-z.json").write_text(json.dumps(dict(reg, name="lane-z")))
        return other

    def test_same_job_name_in_two_projects_needs_project(self):
        self.launch()
        self.assertEqual(self.wait().returncode, 0)
        self.other_project_job()
        res = self.run_hl("wait", "--job", "job1", "--interval", "0.1")
        self.assertEqual(res.returncode, 2)
        self.assertIn("exists in several projects (Projects/demo, Projects/other)", res.stderr)
        self.assertIn("--project", res.stderr)
        res = self.run_hl("wait", "--job", "job1", "--project", "Projects/demo")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        res = self.run_hl("wait", "--job", "job1", "--project", "Projects/other/")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        for cmd in (["clean", "job1"], ["adopt", "job1", "--chef-session", "c"]):
            res = self.run_hl(*cmd)
            self.assertEqual(res.returncode, 2, cmd)
            self.assertIn("several projects", res.stderr)
        res = self.run_hl("ls", "--project", "Projects/other")
        self.assertIn("lane-z", res.stdout)
        self.assertNotIn("lane-a ", res.stdout)

    def test_job_result_counts_a_lane_that_failed_earlier(self):
        # Codex 1: a failure settled by an earlier wait stays in the job result.
        self.launch(env=self.env(FAKE_MODE="fail"))
        self.assertEqual(self.wait().returncode, 1)
        self.launch(name="lane-b", owns=["b"], report="reports/lane-b.md",
                    env=self.env(FAKE_REPORT=str(self.job_dir / "reports" / "lane-b.md")))
        res = self.run_hl("wait", "--job", "job1", "--interval", "0.1")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("lane-b: done", res.stdout)
        self.assertIn("lane-a: failed (settled earlier)", res.stdout)
        self.assertEqual(self.run_hl("wait", "--job", "job1").returncode, 1)

    def test_resumed_read_only_peer_delivers_the_new_answer(self):
        # diff 2, Codex 2, Gemini 1: turn 1's report is never turn 2's result.
        self.launch(provider="codex", model="gpt-6.2-sol", permission="read-only", role="peer",
                    owns=[], env=self.env(FAKE_MODE="lastmsg", FAKE_ANSWER="answer one"))
        self.assertEqual(self.wait().returncode, 0)
        report = self.job_dir / "reports" / "lane-a.md"
        self.assertEqual(report.read_text().strip(), "answer one")
        msg = self.root / "msg.md"
        msg.write_text("Second question.")
        res = self.run_hl("resume", "lane-a", str(msg),
                          env=self.env(FAKE_MODE="lastmsg", FAKE_ANSWER="answer two"))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("turn 1's report kept as", res.stdout)
        res = self.wait()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(report.read_text().strip(), "answer two")
        self.assertEqual(Path(f"{report}.turn1").read_text().strip(), "answer one")
        self.assertEqual(self.registry()["log_offset"] > 0, True)

    def test_claude_read_only_report_from_the_json_result(self):
        self.launch(permission="read-only", role="peer", owns=[],
                    env=self.env(FAKE_MODE="planjson"))
        res = self.wait()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("last message", res.stdout)
        self.assertEqual((self.job_dir / "reports" / "lane-a.md").read_text().strip(),
                         "plan answer")
        self.assertEqual(self.registry()["session_id"], "s-plan")
        self.assertIn("--permission-mode\nplan", self.args_file.read_text())

    def test_nested_report_folder_is_created_at_launch(self):
        self.launch(report="out/wave1/lane-a.md",
                    env=self.env(FAKE_REPORT=str(self.job_dir / "out" / "wave1" / "lane-a.md")))
        self.assertTrue((self.job_dir / "out" / "wave1").is_dir())
        self.assertEqual(self.wait().returncode, 0)

    @unittest.skipUnless(sys.platform == "darwin", "caffeinate is macOS only")
    def test_keep_awake_refusal_reads_no_quota_and_creates_no_job_folder(self):
        # Gemini 8: a refusal that needs the user comes before the pre-check.
        write_exe(self.bin / "caffeinate", FAKE_CAFFEINATE)
        rec = record(repo=str(self.repo), job="job2")
        path = self.root / "r2.json"
        path.write_text(json.dumps(rec))
        args = hl.make_parser().parse_args(["launch", str(path)])
        ctx = hl.Context(self.vault.resolve(), "test", None, self.script.parents[1], None)
        with mock.patch.object(hl, "precheck", side_effect=AssertionError("quota read")), \
                mock.patch.object(hl, "inhibitor_available", return_value=True):
            with self.assertRaises(hl.HeighlinerError) as caught:
                hl.cmd_launch(ctx, args)
        self.assertIn("keep_awake is not set", str(caught.exception))
        self.assertFalse((self.vault / "Projects" / "demo" / "jobs" / "job2").exists())


class PreReleaseHerdrTests(InstalledCopyTest):
    hc = True

    def remote_layer(self):
        rvault = self.home / "rvault"
        settings = {"machines": {"srv": {"vault": "~/rvault", "repos": str(self.root / "code")}}}
        (self.vault / "PHEIDIAS.local.md").write_text(
            "Local layer\nSchema version: 1\n\n## Machine settings\n\n```json\n"
            + json.dumps(settings) + "\n```\n")
        return rvault

    def test_remote_report_copy_is_retried_on_wait(self):
        # Codex 8.
        rjob = self.remote_layer() / "Projects" / "demo" / "jobs" / "job1"
        local = self.job_dir / "reports" / "lane-a.md"
        self.launch(machine="srv", env=self.env(FAKE_REPORT=str(rjob / "reports" / "lane-a.md")))
        res = self.wait(env=self.env(FAKE_HC_FILE_FAIL="1"))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("not copied from srv yet", res.stdout)
        self.assertFalse(local.exists())
        res = self.wait()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("copied the report from srv", res.stdout)
        self.assertEqual(local.read_text().strip(), "report")
        state = json.loads((self.job_dir / "lanes" / "lane-a.state.json").read_text())
        self.assertEqual(state["report"], str(local))

    def test_mode_c_vault_confirmation_follows_the_chef(self):
        # Codex 4, Gemini 7: compared with the chef's provider, not "claude".
        def launch_c(name, provider, model, **env):
            path = self.write_record(name=name, owns=[name], mode="C", provider=provider,
                                     model=model)
            return self.run_hl("launch", str(path), "--keep-awake", "no",
                               env=self.env(FAKE_MODE="hang", **env))
        res = launch_c("c1", "codex", "gpt-6.2-sol", PHEIDIAS_CHEF_PROVIDER="",
                       CODEX_THREAD_ID="th-1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)   # same provider
        res = launch_c("c2", "claude", "claude-opus-5-5", PHEIDIAS_CHEF_PROVIDER="",
                       CODEX_THREAD_ID="th-1")
        self.assertEqual(res.returncode, 2)
        self.assertIn("another provider (claude; the chef runs on codex)", res.stderr)
        res = launch_c("c3", "claude", "claude-opus-5-5", PHEIDIAS_CHEF_PROVIDER="")
        self.assertEqual(res.returncode, 2)
        self.assertIn("chef's provider is unknown", res.stderr)
        res = self.run_hl("launch", str(self.write_record(name="c4", owns=["c4"], mode="C")),
                          "--keep-awake", "no", "--chef-provider", "codex",
                          env=self.env(FAKE_MODE="hang"))
        self.assertEqual(res.returncode, 2)
        self.assertIn("the chef runs on codex", res.stderr)

    def test_clean_closes_a_finished_mode_c_terminal(self):
        # Gemini 5: a done mode C lane keeps its terminal open until clean.
        self.launch(mode="C", env=self.env(FAKE_MODE="hang"))
        report = self.job_dir / "reports" / "lane-a.md"
        report.write_text("report\n")
        self.assertEqual(self.wait().returncode, 0)
        pidfile = self.job_dir / "lanes" / "lane-a.pid"
        res = self.run_hl("clean", "job1", env=self.env(FAKE_HC_RM_PIDFILE=str(pidfile)))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("closed the finished mode C terminal t99", res.stdout)
        self.assertIn("rm t99", self.hc_log.read_text())

    def test_clean_refuses_a_running_mode_c_lane_and_closes_a_killed_one(self):
        # fleet.md Cleanup: the chef runs `hc kill <terminal>`, then clean.
        self.launch(mode="C", env=self.env(FAKE_MODE="hang"))
        res = self.run_hl("clean", "job1")
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("lanes still running: lane-a", res.stderr)
        self.assertNotIn("rm t99", self.hc_log.read_text())
        # `hc kill`: the agent ends, the finished terminal stays listed.
        pid = int((self.job_dir / "lanes" / "lane-a.pid").read_text().strip())
        os.kill(pid, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        res = self.run_hl("clean", "job1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("closed the ended mode C terminal t99", res.stdout)
        self.assertIn("rm t99", self.hc_log.read_text())
        log = self.job_dir / "lanes" / "lane-a.log"
        self.assertEqual(log.read_text().strip(), "LAST SCREEN OUTPUT")
        lane = self.registry()
        self.assertEqual(lane.get("state"), "lost")
        self.assertTrue(lane.get("cleaned_at"))


if __name__ == "__main__":
    unittest.main()
