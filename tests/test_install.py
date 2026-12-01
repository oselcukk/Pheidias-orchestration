"""Tests for install.py. Everything happens in temporary folders; HOME is a
temporary folder too, so the real home directory is never written."""

import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("pheidias_install", REPO / "install.py")
install = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(install)


class InstallTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.vault = root / "vault"
        self.home = root / "home"
        self.source = root / "source"
        self.vault.mkdir()
        self.home.mkdir()
        shutil.copytree(REPO / "skills", self.source / "skills",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
        (self.source / "VERSION").write_text("9.8.7\n")
        heighliner = self.source / "skills" / "pheidias" / "scripts" / "heighliner.py"
        if not heighliner.exists():
            heighliner.parent.mkdir(parents=True, exist_ok=True)
            heighliner.write_text("#!/usr/bin/env python3\nprint('stub')\n")
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_installer(self, uninstall=False, **kwargs):
        out = io.StringIO()
        inst = install.Installer(self.vault, self.source, self.home, out=out, **kwargs)
        code = inst.uninstall() if uninstall else inst.install()
        return code, out.getvalue(), inst

    def snapshot(self, *roots):
        files = {}
        for root in roots:
            for dirpath, dirnames, filenames in os.walk(root):
                for name in dirnames + filenames:
                    path = os.path.join(dirpath, name)
                    if os.path.islink(path):
                        files[path] = "link:" + os.readlink(path)
                    elif os.path.isfile(path):
                        files[path] = Path(path).read_bytes()
                    else:
                        files[path] = "dir"
        return files


class InstallTest(InstallTestBase):
    def test_install_layout_and_manifest(self):
        code, out, _ = self.run_installer()
        self.assertEqual(code, 0, out)
        for name in ("pheidias", "limit"):
            dst = self.vault / ".agents" / "skills" / name
            self.assertTrue((dst / "SKILL.md").is_file())
            manifest = json.loads((dst / install.MANIFEST).read_text())
            self.assertEqual(manifest["version"], "9.8.7")
            self.assertEqual(manifest["kind"], "installed")
            for rel, digest in manifest["files"].items():
                self.assertEqual(install.sha256(dst / rel), digest, rel)
            link = self.vault / ".claude" / "skills" / name
            self.assertTrue(link.is_symlink())
            self.assertFalse(os.path.isabs(os.readlink(link)))
            self.assertEqual(os.path.realpath(link), os.path.realpath(dst))
        pheidias = self.vault / ".agents" / "skills" / "pheidias"
        self.assertEqual((pheidias / "VERSION").read_text().strip(), "9.8.7")
        self.assertTrue(os.access(pheidias / "scripts" / "guard_hook.py", os.X_OK))
        heighliner = self.home / ".local" / "bin" / "heighliner"
        self.assertTrue(heighliner.is_symlink())
        self.assertEqual(os.path.realpath(heighliner),
                         os.path.realpath(pheidias / "scripts" / "heighliner.py"))

    def test_version_default(self):
        (self.source / "VERSION").unlink()
        self.assertEqual(install.read_version(self.source), "0.1.0")

    def test_reinstall_is_idempotent(self):
        self.run_installer()
        before = self.snapshot(self.vault, self.home)
        code, out, _ = self.run_installer()
        self.assertEqual(code, 0, out)
        self.assertEqual(before, self.snapshot(self.vault, self.home))

    def test_dry_run_writes_nothing(self):
        (self.vault / ".gitignore").write_text("node_modules/\n")
        before = self.snapshot(self.vault, self.home)
        code, out, _ = self.run_installer(dry_run=True, trust=True)
        self.assertIn("[dry-run] would", out)
        self.assertEqual(before, self.snapshot(self.vault, self.home))
        self.run_installer()
        before = self.snapshot(self.vault, self.home)
        self.run_installer(uninstall=True, dry_run=True)
        self.assertEqual(before, self.snapshot(self.vault, self.home))

    def test_symlink_failure_falls_back_to_copy(self):
        with mock.patch.object(install.os, "symlink", side_effect=OSError("no symlinks")):
            code, out, _ = self.run_installer()
        link = self.vault / ".claude" / "skills" / "pheidias"
        self.assertFalse(link.is_symlink())
        self.assertTrue((link / "SKILL.md").is_file())
        self.assertEqual(json.loads((link / install.MANIFEST).read_text())["kind"], "mirror")
        self.assertIn("copying instead", out)
        # Uninstall removes the copy as well.
        self.run_installer(uninstall=True)
        self.assertFalse(link.exists())

    def test_settings_merge_keeps_existing_hooks(self):
        settings = self.vault / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        existing = {
            "permissions": {"allow": ["Bash(ls:*)"]},
            "hooks": {
                "PreToolUse": [{"matcher": "Bash", "hooks": [
                    {"type": "command", "command": "echo mine"}]}],
                "SessionStart": [{"hooks": [{"type": "command", "command": "echo hi"}]}],
            },
        }
        settings.write_text(json.dumps(existing))
        self.run_installer()
        self.run_installer()
        data = json.loads(settings.read_text())
        self.assertEqual(data["permissions"], existing["permissions"])
        self.assertEqual(data["hooks"]["SessionStart"], existing["hooks"]["SessionStart"])
        pre = data["hooks"]["PreToolUse"]
        self.assertEqual(pre[0], existing["hooks"]["PreToolUse"][0])
        ours = [e for g in pre for e in g["hooks"] if install.HOOK_SCRIPT in e["command"]]
        self.assertEqual(len(ours), 1)
        self.assertIn("$CLAUDE_PROJECT_DIR", ours[0]["command"])
        self.assertTrue(ours[0]["command"].startswith("if [ -f "))
        self.run_installer(uninstall=True)
        self.assertEqual(json.loads(settings.read_text()), existing)

    def test_hook_command_is_silent_without_script(self):
        import subprocess
        env = dict(os.environ, CLAUDE_PROJECT_DIR=str(self.vault))
        result = subprocess.run(["sh", "-c", install.HOOK_COMMAND], input="{}",
                                text=True, capture_output=True, env=env)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.run_installer()
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "codex exec x"}})
        result = subprocess.run(["sh", "-c", install.HOOK_COMMAND], input=payload,
                                text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 2)
        self.assertIn(" launch <lane-record>", result.stderr)

    def test_gitignore_block_idempotent(self):
        gitignore = self.vault / ".gitignore"
        gitignore.write_text("node_modules/\n.env\n")
        self.run_installer()
        first = gitignore.read_text()
        self.run_installer()
        self.assertEqual(first, gitignore.read_text())
        self.assertEqual(first.count(install.GITIGNORE_BEGIN), 1)
        self.assertTrue(first.startswith("node_modules/\n.env\n"))
        self.assertIn("/.agents/skills/pheidias/", first)
        self.assertNotIn("jobs/", [l.strip() for l in first.splitlines()])
        self.run_installer(uninstall=True)
        self.assertEqual(gitignore.read_text(), "node_modules/\n.env\n")

    def test_role_translation(self):
        self.run_installer()
        agents = self.vault / ".claude" / "agents"
        roles = sorted(p.stem for p in (self.source / "skills/pheidias/roles").glob("*.md"))
        self.assertEqual(sorted(p.name for p in agents.iterdir()),
                         ["pheidias-%s.md" % r for r in roles])
        refs = (self.vault.resolve() / ".agents/skills/pheidias/references").as_posix()
        for role in roles:
            text = (agents / ("pheidias-%s.md" % role)).read_text()
            front = text.split("---")[1]
            self.assertNotIn("model:", front)
            self.assertIn("name: pheidias-%s" % role, front)
            self.assertIn("description:", front)
            if role in ("scout", "verifier"):
                tools = [t.strip() for t in front.split("tools:")[1].splitlines()[0].split(",")]
                self.assertNotIn("Write", tools)
                self.assertNotIn("Edit", tools)
                self.assertIn("Read", tools)
            else:
                self.assertNotIn("tools:", front)
            body = text.split("---", 2)[2]
            self.assertNotRegex(body, r"(?<![\w./-])references/")
            if "references/" in (self.source / "skills/pheidias/roles" / (role + ".md")).read_text():
                self.assertIn(refs + "/briefs.md", body)

    def test_local_layer_never_touched(self):
        local = self.vault / "PHEIDIAS.local.md"
        local.write_text("my settings\n")
        stamp = os.stat(local).st_mtime_ns
        self.run_installer(create_local=True, ask=lambda q: True)
        self.run_installer(uninstall=True)
        self.assertEqual(local.read_text(), "my settings\n")
        self.assertEqual(os.stat(local).st_mtime_ns, stamp)

    def test_local_layer_created_only_on_request(self):
        local = self.vault / "PHEIDIAS.local.md"
        _, out, _ = self.run_installer()
        self.assertFalse(local.exists())
        self.assertIn("--create-local", out)
        self.run_installer(ask=lambda q: False)
        self.assertFalse(local.exists())
        self.run_installer(ask=lambda q: True)
        example = self.source / "skills/pheidias/templates/PHEIDIAS.local.example.md"
        self.assertEqual(local.read_text(), example.read_text())
        self.run_installer(uninstall=True)
        self.assertTrue(local.exists())

    def test_conflicting_skill_and_agent_not_deleted(self):
        foreign = self.vault / ".agents" / "skills" / "limit"
        foreign.mkdir(parents=True)
        (foreign / "SKILL.md").write_text("someone else's limit\n")
        agents = self.vault / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "pheidias-worker.md").write_text("hand written\n")
        code, out, _ = self.run_installer()
        # Warnings need the user's attention but are not failures.
        self.assertEqual(code, 0)
        self.assertIn("warning:", out)
        self.assertEqual((foreign / "SKILL.md").read_text(), "someone else's limit\n")
        self.assertEqual((agents / "pheidias-worker.md").read_text(), "hand written\n")
        self.assertTrue((self.vault / ".agents/skills/pheidias/SKILL.md").exists())
        self.run_installer(uninstall=True)
        self.assertEqual((foreign / "SKILL.md").read_text(), "someone else's limit\n")
        self.assertEqual((agents / "pheidias-worker.md").read_text(), "hand written\n")

    def test_foreign_heighliner_not_replaced(self):
        bin_dir = self.home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "heighliner").write_text("other\n")
        code, out, _ = self.run_installer()
        self.assertEqual(code, 0)
        self.assertIn("warning:", out)
        self.assertEqual((bin_dir / "heighliner").read_text(), "other\n")
        self.run_installer(uninstall=True)
        self.assertEqual((bin_dir / "heighliner").read_text(), "other\n")

    def test_local_changes_block_update_and_survive_uninstall(self):
        self.run_installer()
        skill = self.vault / ".agents/skills/pheidias/SKILL.md"
        skill.write_text("edited\n")
        code, out, _ = self.run_installer()
        self.assertEqual(code, 0)
        self.assertIn("local changes", out)
        self.assertEqual(skill.read_text(), "edited\n")
        self.run_installer(uninstall=True)
        self.assertEqual(skill.read_text(), "edited\n")

    def test_upgrade_keeps_user_file_a_new_release_ships(self):
        self.run_installer()
        dst = self.vault / ".agents/skills/pheidias"
        (dst / "notes.md").write_text("mine\n")
        (self.source / "skills/pheidias/notes.md").write_text("shipped\n")
        (self.source / "VERSION").write_text("9.8.8\n")
        code, out, _ = self.run_installer()
        self.assertEqual(code, 0, out)
        self.assertIn("did not install", out)
        self.assertIn("notes.md", out)
        self.assertEqual((dst / "notes.md").read_text(), "mine\n")
        manifest = json.loads((dst / install.MANIFEST).read_text())
        self.assertNotIn("notes.md", manifest["files"])
        self.assertEqual(manifest["version"], "9.8.7")
        self.run_installer(uninstall=True)
        self.assertEqual((dst / "notes.md").read_text(), "mine\n")

    def test_mirror_refresh_keeps_user_file_a_new_release_ships(self):
        with mock.patch.object(install.os, "symlink", side_effect=OSError("no symlinks")):
            self.run_installer()
            link = self.vault / ".claude" / "skills" / "limit"
            (link / "notes.md").write_text("mine\n")
            # The installed copy gains notes.md (a new release); the mirror
            # holds the user's own file at that path.
            (self.source / "skills/limit/notes.md").write_text("shipped\n")
            code, out, _ = self.run_installer()
        self.assertEqual(code, 0, out)
        self.assertEqual((link / "notes.md").read_text(), "mine\n")
        self.assertNotIn("notes.md", json.loads((link / install.MANIFEST).read_text())["files"])

    def test_path_hints_are_shell_quoted(self):
        self.vault = Path(self.tmp.name) / "my vault"
        self.vault.mkdir()
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}):
            code, out, _ = self.run_installer()
        self.assertEqual(code, 0, out)
        vault = self.vault.resolve()
        self.assertIn("python3 '%s'" % (vault / ".agents/skills/pheidias/scripts/heighliner.py"), out)
        self.assertIn("cp '%s" % vault, out)

    def test_uninstall_removes_everything_it_installed(self):
        (self.vault / "notes.md").write_text("keep\n")
        before = self.snapshot(self.vault, self.home)
        self.run_installer()
        code, out, _ = self.run_installer(uninstall=True)
        self.assertEqual(code, 0, out)
        after = self.snapshot(self.vault, self.home)
        # Only empty parent folders made by the installer may remain.
        extra = {p for p in set(after) - set(before) if after[p] != "dir"}
        self.assertEqual(extra, set())
        self.assertFalse((self.vault / ".agents/skills/pheidias").exists())
        self.assertFalse((self.home / ".local/bin/heighliner").exists())

    def test_trust_only_with_flag(self):
        codex = self.home / ".codex"
        codex.mkdir()
        (codex / "config.toml").write_text('model = "x"\n')
        agy = self.home / ".gemini" / "antigravity-cli"
        agy.mkdir(parents=True)
        (agy / "settings.json").write_text(json.dumps({"model": "m", "trustedWorkspaces": ["/a"]}))
        root = str(self.home / ".pheidias" / "worktrees")

        self.run_installer()
        self.assertNotIn("worktrees", (codex / "config.toml").read_text())
        self.assertEqual(json.loads((agy / "settings.json").read_text())["trustedWorkspaces"], ["/a"])

        self.run_installer(trust=True)
        self.run_installer(trust=True)
        toml = (codex / "config.toml").read_text()
        self.assertTrue(toml.startswith('model = "x"\n'))
        self.assertEqual(toml.count('[projects."%s"]' % root), 1)
        self.assertIn('trust_level = "trusted"', toml)
        data = json.loads((agy / "settings.json").read_text())
        self.assertEqual(data["trustedWorkspaces"], ["/a", root])
        self.assertEqual(data["model"], "m")

        self.run_installer(uninstall=True)
        self.assertEqual((codex / "config.toml").read_text(), 'model = "x"\n')
        self.assertEqual(json.loads((agy / "settings.json").read_text())["trustedWorkspaces"], ["/a"])

    def test_missing_source_skill_is_an_error(self):
        shutil.rmtree(self.source / "skills" / "limit")
        code, out, _ = self.run_installer()
        self.assertEqual(code, 1)
        self.assertIn("error:", out)

    def test_symlinked_config_keeps_link_mode_and_utf8(self):
        real_dir = Path(self.tmp.name) / "dotfiles"
        real_dir.mkdir()
        real = real_dir / "settings.json"
        real.write_text(json.dumps({"note": "Grüße, café, naïve"}, ensure_ascii=False), encoding="utf-8")
        os.chmod(real, 0o600)
        settings = self.vault / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        os.symlink(real, settings)
        codex = self.home / ".codex"
        codex.mkdir()
        real_toml = real_dir / "config.toml"
        real_toml.write_text('model = "x"\n')
        os.chmod(real_toml, 0o600)
        os.symlink(real_toml, codex / "config.toml")
        code, out, _ = self.run_installer(trust=True)
        self.assertEqual(code, 0, out)
        for link, target in ((settings, real), (codex / "config.toml", real_toml)):
            self.assertTrue(link.is_symlink())
            self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)
        text = real.read_text(encoding="utf-8")
        self.assertIn("Grüße, café, naïve", text)
        self.assertNotIn("\\u", text)
        self.assertIn("worktrees", real_toml.read_text())
        self.run_installer(uninstall=True)
        self.assertTrue(settings.is_symlink())
        self.assertEqual(json.loads(real.read_text(encoding="utf-8")), {"note": "Grüße, café, naïve"})
        self.assertEqual(real_toml.read_text(), 'model = "x"\n')
        self.assertEqual(os.stat(real_toml).st_mode & 0o777, 0o600)

    def test_mirror_refresh_keeps_user_files(self):
        with mock.patch.object(install.os, "symlink", side_effect=OSError("no symlinks")):
            self.run_installer()
            link = self.vault / ".claude" / "skills" / "pheidias"
            (link / "my-notes.md").write_text("mine\n")
            (self.source / "VERSION").write_text("9.8.8\n")
            code, out, _ = self.run_installer()
        self.assertEqual(code, 0, out)
        self.assertIn("refresh copy", out)
        self.assertEqual((link / "my-notes.md").read_text(), "mine\n")
        self.assertEqual(json.loads((link / install.MANIFEST).read_text())["version"], "9.8.8")

    def test_mirror_refresh_removes_only_emptied_folders(self):
        with mock.patch.object(install.os, "symlink", side_effect=OSError("no symlinks")):
            self.run_installer()
            link = self.vault / ".claude" / "skills" / "pheidias"
            # An older version shipped old/sub/x.md; the user made an empty folder.
            stale = link / "old" / "sub" / "x.md"
            stale.parent.mkdir(parents=True)
            stale.write_text("old\n")
            manifest = json.loads((link / install.MANIFEST).read_text())
            manifest["files"]["old/sub/x.md"] = install.sha256(stale)
            (link / install.MANIFEST).write_text(json.dumps(manifest))
            (link / "mine" / "empty").mkdir(parents=True)
            (self.source / "VERSION").write_text("9.8.8\n")
            code, out, _ = self.run_installer()
        self.assertEqual(code, 0, out)
        self.assertFalse((link / "old").exists())
        self.assertTrue((link / "mine" / "empty").is_dir())

    def test_duplicate_guard_hooks_collapse_to_one(self):
        settings = self.vault / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        mine = {"type": "command", "command": "echo mine"}
        ours = {"type": "command", "command": "python3 old/%s" % install.HOOK_SCRIPT}
        settings.write_text(json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [ours]},
            {"matcher": "*", "hooks": [mine, ours]},
            {"matcher": "Bash", "hooks": [ours, mine]},
            {"matcher": "Edit", "hooks": []},
        ]}}))
        code, out, _ = self.run_installer()
        self.assertEqual(code, 0, out)
        pre = json.loads(settings.read_text())["hooks"]["PreToolUse"]
        wanted = {"type": "command", "command": install.HOOK_COMMAND,
                  "timeout": install.HOOK_TIMEOUT}
        self.assertEqual(pre, [{"matcher": "Bash", "hooks": [wanted]},
                               {"matcher": "*", "hooks": [mine]},
                               {"matcher": "Bash", "hooks": [mine]},
                               {"matcher": "Edit", "hooks": []}])
        before = settings.read_text()
        code, out, _ = self.run_installer()
        self.assertIn("guard hook already", out)
        self.assertEqual(settings.read_text(), before)

    def test_hook_in_shared_group_is_moved_out(self):
        settings = self.vault / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        mine = {"type": "command", "command": "echo mine"}
        ours = {"type": "command", "command": "python3 old/%s" % install.HOOK_SCRIPT}
        settings.write_text(json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "*", "hooks": [mine, ours]}]}}))
        code, out, _ = self.run_installer()
        self.assertEqual(code, 0, out)
        pre = json.loads(settings.read_text())["hooks"]["PreToolUse"]
        self.assertEqual(pre[0], {"matcher": "*", "hooks": [mine]})
        self.assertEqual(pre[1]["matcher"], "Bash")
        self.assertEqual(pre[1]["hooks"][0]["command"], install.HOOK_COMMAND)

    def test_uninstall_trust_block_without_blank_line_and_null_list(self):
        self.run_installer()
        codex = self.home / ".codex"
        codex.mkdir()
        agy = self.home / ".gemini" / "antigravity-cli"
        agy.mkdir(parents=True)
        (agy / "settings.json").write_text(json.dumps({"trustedWorkspaces": None}))
        (codex / "config.toml").write_text("[a]\nk = 1\n")
        code, out, _ = self.run_installer(trust=True)
        self.assertEqual(code, 0, out)
        root = str(self.home / ".pheidias" / "worktrees")
        self.assertEqual(json.loads((agy / "settings.json").read_text())["trustedWorkspaces"], [root])
        inst = install.Installer(self.vault, self.source, self.home, out=io.StringIO())
        (codex / "config.toml").write_text("[a]\nk = 1\n" + inst.codex_block() + "[b]\nx = 2\n")
        code, out, _ = self.run_installer(uninstall=True)
        self.assertEqual(code, 0, out)
        self.assertEqual((codex / "config.toml").read_text(), "[a]\nk = 1\n[b]\nx = 2\n")
        self.assertEqual(json.loads((agy / "settings.json").read_text())["trustedWorkspaces"], [])

    def test_uninstall_keeps_trust_table_with_user_keys(self):
        codex = self.home / ".codex"
        codex.mkdir()
        (codex / "config.toml").write_text('model = "x"\n')
        self.run_installer(trust=True)
        with open(codex / "config.toml", "a") as fh:
            fh.write('approval = "never"\n')
        before = (codex / "config.toml").read_text()
        code, out, _ = self.run_installer(uninstall=True)
        self.assertEqual(code, 0, out)
        self.assertIn("left in place", out)
        self.assertEqual((codex / "config.toml").read_text(), before)

    def test_trust_skips_missing_tools(self):
        code, out, _ = self.run_installer(trust=True)
        self.assertEqual(code, 0, out)
        self.assertFalse((self.home / ".codex").exists())
        self.assertFalse((self.home / ".gemini").exists())

    def test_cli_rejects_missing_vault(self):
        with self.assertRaises(SystemExit) as caught:
            with mock.patch("sys.stderr", io.StringIO()):
                install.main(["--vault", str(self.vault / "missing")])
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
