"""Tests for skills/pheidias/scripts/guard_hook.py (no real agents are run)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "skills" / "pheidias" / "scripts" / "guard_hook.py"


def run_hook(payload, home):
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    env = dict(os.environ, HOME=home)
    return subprocess.run([sys.executable, str(HOOK)], input=raw, text=True,
                          capture_output=True, env=env, timeout=30)


def bash(command):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash",
            "tool_input": {"command": command}}


class GuardHookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def assertRefused(self, command):
        result = run_hook(bash(command), self.home)
        self.assertEqual(result.returncode, 2, "%r should be refused" % command)
        self.assertIn(" launch <lane-record>", result.stderr)
        self.assertIn("not a guarantee", result.stderr)

    def assertPassed(self, command):
        result = run_hook(bash(command), self.home)
        self.assertEqual(result.returncode, 0,
                         "%r should pass: %s" % (command, result.stderr))
        self.assertEqual(result.stderr, "")

    def test_refuses_bare_agent_launches(self):
        for command in [
            'codex exec "fix the bug"',
            'codex exec --skip-git-repo-check -m x "task" < /dev/null',
            'codex e "task"',
            'claude -p "task"',
            'claude --print "task"',
            'agy -p "task"',
            'agy --prompt "task"',
            'opencode run "task"',
            '/opt/homebrew/bin/codex exec "task"',
        ]:
            with self.subTest(command=command):
                self.assertRefused(command)

    def test_refuses_hidden_in_compound_commands(self):
        for command in [
            'cd repo && codex exec "task"',
            'echo start; claude -p "x" | tee out.log',
            'FOO=1 nohup agy -p "x" > log 2>&1 &',
            'out=$(opencode run "x")',
            'bash -c "codex exec task"',
            'env -u ANTHROPIC_API_KEY claude -p "x"',
            'timeout 60 codex exec "x"',
            'ls\ncodex exec "x"',
        ]:
            with self.subTest(command=command):
                self.assertRefused(command)

    def test_refuses_hc_run_with_agent(self):
        for command in [
            'hc run --bg --name w1 codex',
            'hc run --bg --name w1 -- claude --model opus',
            'hc run --bg --on box --cwd /x agy',
            'hc run --bg sh -c "opencode"',
            'hc exec codex exec "x"',
        ]:
            with self.subTest(command=command):
                self.assertRefused(command)

    def test_refuses_hc_run_with_agent_template(self):
        folder = Path(self.home) / ".config" / "herdr-core" / "templates"
        folder.mkdir(parents=True)
        (folder / "reviewer.toml").write_text('argv = ["codex", "--model", "m"]\n')
        (folder / "server.toml").write_text('argv = ["python3", "-m", "http.server"]\n')
        self.assertRefused('hc run --bg reviewer "review src/x.rs"')
        self.assertPassed('hc run --bg server')

    def test_passes_heighliner_help_and_others(self):
        for command in [
            'heighliner launch jobs/x/lanes/a.record.json',
            'heighliner wait --job x',
            'python3 ~/.local/bin/heighliner.py ls',
            'codex --help',
            'codex exec --help',
            'claude --version',
            'claude -p --help',
            'agy --version',
            'opencode run --help',
            'hc run --help',
            'hc run --bg --name srv python3 -m http.server',
            'hc ls',
            'codex login status',
            'claude',
            'git commit -m "codex exec and claude -p"',
            'grep -n "opencode run" notes.md',
            'echo codex exec',
        ]:
            with self.subTest(command=command):
                self.assertPassed(command)

    def test_refuses_wrapped_and_flag_variants(self):
        for command in [
            'bash -lc "codex exec task"',
            "zsh -ec 'claude -p hi'",
            'sh -xc "agy -p x"',
            'npx @openai/codex exec "task"',
            'npx -y @openai/codex@latest exec "task"',
            'npx @anthropic-ai/claude-code -p "x"',
            'cat tasks.txt | xargs claude -p',
            'xargs -I {} codex exec {} < list',
            "hc run --bg --name w -- zsh -lc 'claude'",
            'hc --on box run claude',
            'agy -p="do work"',
            'agy -i "task"',
            'agy --prompt-interactive "task"',
            'codex -m gpt-x e "task"',
            'codex --model gpt-x -c k=v exec "task"',
            'opencode --dir src run "task"',
            "env -S 'claude -p hi'",
            'claude -p -v "x"',
            'cat <<EOF | bash\ncodex exec x\nEOF',
        ]:
            with self.subTest(command=command):
                self.assertRefused(command)

    def test_resume_points_to_heighliner_resume(self):
        for command in [
            'codex exec --skip-git-repo-check resume abc "go on"',
            'codex -m gpt-x exec resume abc',
            'codex resume abc',
            'claude -p --resume abc "next"',
            'agy -p "next" --conversation abc',
        ]:
            with self.subTest(command=command):
                result = run_hook(bash(command), self.home)
                self.assertEqual(result.returncode, 2, command)
                self.assertIn(" resume <lane> <message-file>", result.stderr)
                self.assertNotIn(" launch <lane-record>", result.stderr)

    def test_heredoc_bodies_are_text(self):
        for command in [
            "cat <<'EOF' > note.md\nRun claude -p \"example\" or agy -p x\nEOF",
            'cat > brief.md <<EOF\ncodex exec "task"\nhc run --bg claude\nEOF\nls',
            "python3 - <<'PY'\nprint('codex exec x')\nPY",
            "cat <<-EOF > a.md\n\tclaude -p x\n\tEOF",
            "git commit -F - <<'MSG'\nStop bare codex exec calls\nMSG",
        ]:
            with self.subTest(command=command):
                self.assertPassed(command)
        # A command after the heredoc is still checked.
        self.assertRefused("cat <<'EOF' > a.md\nclaude -p x\nEOF\ncodex exec y")

    def test_ordinary_commands_pass(self):
        for command in [
            "bash -lc 'make test'",
            'bash script.sh -c codex',
            'zsh -c "echo claude -p"',
            'npx prettier --write .',
            'npx -y @openai/codex --version',
            'xargs grep -l "claude -p" < files',
            'ls -lc',
            'codex -m gpt-x "explain this"',
            'codex mcp list',
            'agy --version',
            'claude -v',
            'opencode --dir src serve',
            'echo "a << b"\nls',
            'git log --grep "codex exec resume"',
            'hc --on box ls',
            'env FOO=1 python3 -m pytest',
            'heighliner resume a1 jobs/x/msg.md',
            'echo $((1<<2))',
        ]:
            with self.subTest(command=command):
                self.assertPassed(command)

    def test_ignores_other_tools(self):
        result = run_hook({"tool_name": "Write",
                           "tool_input": {"content": 'codex exec "x"'}}, self.home)
        self.assertEqual(result.returncode, 0)

    def test_failure_lets_call_through_with_warning(self):
        result = run_hook("{not json", self.home)
        self.assertEqual(result.returncode, 1)
        self.assertIn("the call goes through", result.stderr)

    def test_unbalanced_quotes_still_checked(self):
        self.assertRefused('codex exec "unterminated')


class HeighlinerCommandTest(unittest.TestCase):
    def test_refusal_gives_a_runnable_heighliner(self):
        script = str(HOOK.parent / "heighliner.py")
        with tempfile.TemporaryDirectory() as tmp:
            payload = json.dumps(bash('codex exec "x"'))
            env = dict(os.environ, HOME=tmp, PATH="/usr/bin:/bin")
            result = subprocess.run([sys.executable, str(HOOK)], input=payload, text=True,
                                    capture_output=True, env=env, timeout=30)
            self.assertIn("`python3 %s launch <lane-record>`" % script, result.stderr)
            os.symlink(script, os.path.join(tmp, "heighliner"))
            env["PATH"] = tmp + ":/usr/bin:/bin"
            result = subprocess.run([sys.executable, str(HOOK)], input=payload, text=True,
                                    capture_output=True, env=env, timeout=30)
            self.assertIn("`heighliner launch <lane-record>`", result.stderr)


if __name__ == "__main__":
    unittest.main()
