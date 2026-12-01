#!/usr/bin/env python3
"""Install Pheidias into a vault.

    python3 install.py --vault <path> [--uninstall] [--dry-run]
                       [--trust-worktrees] [--create-local]

What it does (references/chefs/claude.md, references/herdr.md, SKILL.md):

- copies skills/pheidias and skills/limit to <vault>/.agents/skills/<name>,
  the single real copy, with a manifest (files, version, sha256);
- links <vault>/.claude/skills/<name> to that copy with a relative symlink,
  or copies it when a symlink cannot be made;
- links ~/.local/bin/heighliner to the installed heighliner script;
- builds <vault>/.claude/agents/pheidias-<role>.md from roles/*.md;
- adds the guard hook to <vault>/.claude/settings.json, keeping other settings;
- keeps the installed copies out of git with a marked .gitignore block;
- with --trust-worktrees (the user's explicit consent), adds
  ~/.pheidias/worktrees to the folder trust of Codex and agy.

It never deletes a skill, agent or file it did not install; it warns instead.
It never modifies PHEIDIAS.local.md; it can create one from the example only
when none exists and the user agrees (prompt or --create-local).

Files it edits in place (settings, config.toml, .gitignore) are written to
the real file behind a symlink, keep their permissions and stay UTF-8.

Exit codes: 0 done (warnings, if any, are printed and need the user's
attention, but are not failures); 1 an error stopped part of the install;
2 invalid invocation (an unknown or missing option, or a --vault that is not
an existing folder: the vault must exist before the install).
"""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
from pathlib import Path

SKILLS = ("pheidias", "limit")
MANIFEST = ".pheidias-manifest.json"
MANIFEST_SCHEMA = 1
DEFAULT_VERSION = "0.1.0"
SKIP_DIRS = {"__pycache__", "_tmp", ".git"}
SKIP_FILES = {".DS_Store", MANIFEST}
READ_ONLY_TOOLS = {
    "scout": "Read, Grep, Glob",
    "verifier": "Read, Grep, Glob, Bash",
}
HOOK_SCRIPT = ".agents/skills/pheidias/scripts/guard_hook.py"
HOOK_COMMAND = (
    'if [ -f "$CLAUDE_PROJECT_DIR/%s" ]; then '
    'python3 "$CLAUDE_PROJECT_DIR/%s"; fi' % (HOOK_SCRIPT, HOOK_SCRIPT)
)
HOOK_TIMEOUT = 10
GITIGNORE_BEGIN = "# >>> pheidias (managed by install.py) >>>"
GITIGNORE_END = "# <<< pheidias <<<"
GITIGNORE_BODY = [
    "# Installed copies stay out of git; PHEIDIAS.local.md and jobs/ are tracked.",
    "/.agents/skills/pheidias/",
    "/.agents/skills/limit/",
    "/.claude/skills/pheidias",
    "/.claude/skills/limit",
    "/.claude/agents/pheidias-*.md",
    "!/PHEIDIAS.local.md",
]
CODEX_TRUST_MARK = "# pheidias: worktree trust (added by install.py)"
LOCAL_LAYER = "PHEIDIAS.local.md"
LOCAL_EXAMPLE = "templates/PHEIDIAS.local.example.md"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def read_version(source):
    for candidate in (source / "VERSION", source / "skills" / "pheidias" / "VERSION"):
        try:
            text = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text.splitlines()[0].strip()
    return DEFAULT_VERSION


def list_files(root):
    """Relative paths of the files to install from a skill folder."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            if name in SKIP_FILES or name.endswith(".pyc"):
                continue
            found.append(os.path.relpath(os.path.join(dirpath, name), root))
    return found


def load_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def load_manifest(folder):
    data = load_json(Path(folder) / MANIFEST)
    if isinstance(data, dict) and data.get("schema") == MANIFEST_SCHEMA:
        return data
    return None


def modified_files(folder, manifest):
    """Files listed in a manifest whose content no longer matches it."""
    changed = []
    for rel, digest in sorted(manifest.get("files", {}).items()):
        path = Path(folder) / rel
        if path.is_file() and sha256(path) != digest:
            changed.append(rel)
    return changed


def unowned_files(folder, files, owned):
    """Paths in files that already exist in folder but are not in owned (the
    old manifest): files the user made, which a copy would overwrite."""
    found = []
    for rel in files:
        path = Path(folder) / rel
        if rel not in owned and (path.exists() or path.is_symlink()):
            found.append(rel)
    return found


def dump_json(data, sort_keys=False):
    return json.dumps(data, indent=2, sort_keys=sort_keys, ensure_ascii=False) + "\n"


def current_umask():
    mask = os.umask(0)
    os.umask(mask)
    return mask


def toml_string(value):
    return '"%s"' % value.replace("\\", "\\\\").replace('"', '\\"')


class Installer:
    def __init__(self, vault, source, home, dry_run=False, trust=False,
                 create_local=False, ask=None, out=None):
        self.vault = Path(vault).resolve()
        self.source = Path(source).resolve()
        self.home = Path(home)
        self.dry_run = dry_run
        self.trust = trust
        self.create_local = create_local
        self.ask = ask
        self.out = out or sys.stdout
        self.version = read_version(self.source)
        self.warnings = []
        self.errors = []
        self.skills_dir = self.vault / ".agents" / "skills"
        self.pheidias = self.skills_dir / "pheidias"
        self.old_state = (load_manifest(self.pheidias) or {}).get("install", {})
        # Files this script created from nothing; removed again on uninstall
        # once nothing but our own content would be left in them.
        self.created = set(self.old_state.get("created", []))

    # ----- output and file operations (no writes in dry-run) -----

    def log(self, msg):
        prefix = "[dry-run] would " if self.dry_run else ""
        self.out.write(prefix + msg + "\n")

    def note(self, msg):
        self.out.write(msg + "\n")

    def warn(self, msg):
        self.warnings.append(msg)
        self.out.write("warning: " + msg + "\n")

    def error(self, msg):
        self.errors.append(msg)
        self.out.write("error: " + msg + "\n")

    def write_text(self, path, text, what=None):
        """Replace a file's text atomically. A symlink stays a symlink (the
        real file behind it is written) and an existing file keeps its mode."""
        self.log("write %s" % (what or path))
        if self.dry_run:
            return
        target = Path(os.path.realpath(path))
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            mode = stat.S_IMODE(os.stat(target).st_mode)
        except FileNotFoundError:
            mode = 0o666 & ~current_umask()
        fd, tmp = tempfile.mkstemp(prefix="." + target.name + ".", suffix=".pheidias-tmp",
                                   dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(tmp, mode)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def copy_file(self, src, dst):
        if not self.dry_run:
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    def remove_file(self, path):
        if not self.dry_run:
            os.unlink(path)

    def prune_dirs(self, root):
        """Remove empty folders under root, root included, bottom-up."""
        if self.dry_run or not Path(root).is_dir():
            return
        for dirpath, _dirs, _files in os.walk(root, topdown=False):
            try:
                os.rmdir(dirpath)
            except OSError:
                pass

    def prune_emptied(self, root, removed):
        """Remove the folders that held the removed manifest files once they
        are empty, walking up to (not including) root. Other empty folders,
        such as ones the user made, stay."""
        if self.dry_run:
            return
        root = Path(root)
        folders = set()
        for rel in removed:
            parent = (root / rel).parent
            while parent != root and root in parent.parents:
                folders.add(parent)
                parent = parent.parent
        for folder in sorted(folders, key=lambda f: len(f.parts), reverse=True):
            if folder.is_symlink():
                continue
            try:
                folder.rmdir()
            except OSError:
                pass

    # ----- skills -----

    def install_skill(self, name):
        src = self.source / "skills" / name
        dst = self.skills_dir / name
        if not src.is_dir():
            self.error("source skill %s not found; skipped" % src)
            return False
        old_files = {}
        if dst.exists() or dst.is_symlink():
            manifest = load_manifest(dst)
            if dst.is_symlink() or manifest is None or manifest.get("kind") != "installed":
                self.warn("%s exists and was not installed by this script; left "
                          "untouched (remove or rename it, then run again)" % dst)
                return False
            changed = modified_files(dst, manifest)
            if changed:
                self.warn("%s has local changes (%s); not updated. Move the "
                          "changes elsewhere, then run again" % (dst, ", ".join(changed)))
                return False
            old_files = manifest.get("files", {})
        files = list_files(src)
        written = files + (["VERSION"] if name == "pheidias" and "VERSION" not in files else [])
        theirs = unowned_files(dst, written, old_files)
        if theirs:
            self.warn("%s holds files this script did not install that this release "
                      "ships (%s); not updated. Move them elsewhere, then run again"
                      % (dst, ", ".join(theirs)))
            return False
        self.log("install %s %s -> %s (%d files)" % (name, self.version, dst, len(files)))
        digests = {}
        for rel in files:
            self.copy_file(src / rel, dst / rel)
            digests[rel] = sha256(src / rel)
            if rel.startswith("scripts/") and rel.endswith(".py") and not self.dry_run:
                mode = os.stat(dst / rel).st_mode
                os.chmod(dst / rel, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        if name == "pheidias" and "VERSION" not in digests:
            text = self.version + "\n"
            if not self.dry_run:
                (dst / "VERSION").write_text(text, encoding="utf-8")
            digests["VERSION"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        stale = sorted(set(old_files) - set(digests))
        for rel in stale:
            path = dst / rel
            if path.is_file():
                self.log("remove stale %s" % path)
                self.remove_file(path)
        self.prune_emptied(dst, stale)
        manifest = {"schema": MANIFEST_SCHEMA, "kind": "installed", "skill": name,
                    "version": self.version, "files": digests}
        if not self.dry_run:
            self.write_manifest(dst, manifest)
        return True

    def write_manifest(self, folder, manifest):
        path = Path(folder) / MANIFEST
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dump_json(manifest, sort_keys=True), encoding="utf-8")

    def link_claude_skill(self, name):
        target_dir = self.skills_dir / name
        link = self.vault / ".claude" / "skills" / name
        rel_target = os.path.relpath(target_dir, link.parent)
        if link.is_symlink():
            if os.path.realpath(link) == os.path.realpath(target_dir):
                self.note("%s already links to the installed copy" % link)
                return "symlink"
            self.warn("%s is a symlink to somewhere else; left untouched" % link)
            return None
        if link.exists():
            manifest = load_manifest(link)
            if manifest is None or manifest.get("kind") != "mirror":
                self.warn("%s exists and was not installed by this script; left "
                          "untouched" % link)
                return None
            changed = modified_files(link, manifest)
            if changed:
                self.warn("%s has local changes (%s); not updated" % (link, ", ".join(changed)))
                return None
            theirs = unowned_files(link, list_files(self.skills_dir / name),
                                   manifest.get("files", {}))
            if theirs:
                self.warn("%s holds files this script did not install (%s); not "
                          "updated" % (link, ", ".join(theirs)))
                return None
            self.log("refresh copy %s" % link)
            return self.copy_mirror(name, link, manifest.get("files", {}))
        self.log("link %s -> %s" % (link, rel_target))
        if self.dry_run:
            return "symlink"
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(rel_target, link)
            return "symlink"
        except OSError as exc:
            self.note("symlink failed (%s); copying instead" % exc)
            return self.copy_mirror(name, link)

    def copy_mirror(self, name, link, old_files=None):
        """Copy the installed skill into link. On a refresh only the files of
        the old manifest are replaced or removed; other files stay."""
        src = self.skills_dir / name
        self.log("copy %s -> %s" % (src, link))
        if self.dry_run:
            return "copy"
        digests = {}
        for rel in list_files(src):
            self.copy_file(src / rel, link / rel)
            digests[rel] = sha256(src / rel)
        stale = sorted(set(old_files or {}) - set(digests))
        for rel in stale:
            path = link / rel
            if path.is_file() and not path.is_symlink():
                self.remove_file(path)
        self.prune_emptied(link, stale)
        self.write_manifest(link, {"schema": MANIFEST_SCHEMA, "kind": "mirror",
                                   "skill": name, "version": self.version,
                                   "files": digests})
        return "copy"

    # ----- roles -> Claude agents -----

    def agent_text(self, role, text):
        """Translate a role file into a Claude Code agent file (no model)."""
        lines = text.splitlines()
        front, body = {}, text
        if lines and lines[0].strip() == "---":
            for i in range(1, len(lines)):
                if lines[i].strip() == "---":
                    for line in lines[1:i]:
                        key, sep, value = line.partition(":")
                        if sep:
                            front[key.strip()] = value.strip()
                    body = "\n".join(lines[i + 1:])
                    break
        name = front.get("name") or "pheidias-%s" % role
        out = ["---", "name: %s" % name]
        if "description" in front:
            out.append("description: %s" % front["description"])
        if role in READ_ONLY_TOOLS:
            out.append("tools: %s" % READ_ONLY_TOOLS[role])
        out.append("---")
        refs = (self.pheidias / "references").as_posix()
        body = re.sub(r"(?<![\w./-])references/(?=[\w-])", refs + "/", body)
        return "\n".join(out) + "\n" + body.rstrip("\n") + "\n"

    def install_agents(self):
        roles_dir = self.pheidias / "roles"
        if self.dry_run:
            roles_dir = self.source / "skills" / "pheidias" / "roles"
        agents_dir = self.vault / ".claude" / "agents"
        old = self.old_state.get("agents", {})
        new = {}
        for role_file in sorted(roles_dir.glob("*.md")):
            role = role_file.stem
            fname = "pheidias-%s.md" % role
            target = agents_dir / fname
            text = self.agent_text(role, role_file.read_text(encoding="utf-8"))
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if target.exists() or target.is_symlink():
                current = sha256(target) if target.is_file() else None
                if current != digest and (fname not in old or old[fname] != current):
                    self.warn("%s exists and is not the copy this script installed; "
                              "left untouched" % target)
                    if fname in old:
                        new[fname] = old[fname]
                    continue
            self.write_text(target, text)
            new[fname] = digest
        for fname, digest in sorted(old.items()):
            if fname in new:
                continue
            target = agents_dir / fname
            if target.is_file() and sha256(target) == digest:
                self.log("remove agent %s (role no longer shipped)" % target)
                self.remove_file(target)
        return new

    def remove_agents(self):
        agents_dir = self.vault / ".claude" / "agents"
        for fname, digest in sorted(self.old_state.get("agents", {}).items()):
            target = agents_dir / fname
            if not target.exists():
                continue
            if target.is_file() and sha256(target) == digest:
                self.log("remove %s" % target)
                self.remove_file(target)
            else:
                self.warn("%s has local changes; left in place" % target)

    # ----- heighliner on PATH -----

    def link_heighliner(self):
        src = self.pheidias / "scripts" / "heighliner.py"
        if not src.is_file() and not (
                self.dry_run and (self.source / "skills/pheidias/scripts/heighliner.py").is_file()):
            self.warn("scripts/heighliner.py is not in this copy; heighliner not linked")
            return None
        link = self.home / ".local" / "bin" / "heighliner"
        if link.is_symlink() and os.path.realpath(link) == os.path.realpath(src):
            self.note("%s already links to the installed heighliner" % link)
            return str(link)
        if link.exists() or link.is_symlink():
            self.warn("%s exists and does not point to this vault's heighliner; "
                      "left untouched" % link)
            return None
        self.log("link %s -> %s" % (link, src))
        if not self.dry_run:
            link.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.symlink(src, link)
            except OSError as exc:
                self.warn("could not link heighliner (%s)" % exc)
                return None
        path_dirs = [os.path.realpath(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
        if os.path.realpath(link.parent) not in path_dirs:
            self.note("note: %s is not on PATH; add it so `heighliner` runs by name, "
                      "or call it as `python3 %s`" % (link.parent, shlex.quote(str(src))))
        return str(link)

    def unlink_heighliner(self):
        link = self.home / ".local" / "bin" / "heighliner"
        src = self.pheidias / "scripts" / "heighliner.py"
        if link.is_symlink() and os.path.realpath(link) == os.path.realpath(src):
            self.log("remove %s" % link)
            self.remove_file(link)
        elif link.exists() or link.is_symlink():
            self.note("%s does not point to this vault's heighliner; left untouched" % link)

    # ----- guard hook in .claude/settings.json -----

    def settings_path(self):
        return self.vault / ".claude" / "settings.json"

    def load_settings(self):
        path = self.settings_path()
        if not path.exists():
            return {}
        data = load_json(path)
        if not isinstance(data, dict):
            self.warn("%s is not a JSON object; hook not changed" % path)
            return None
        return data

    @staticmethod
    def is_our_hook(entry):
        return isinstance(entry, dict) and HOOK_SCRIPT in str(entry.get("command", ""))

    def install_hook(self):
        data = self.load_settings()
        if data is None:
            return False
        hooks = data.setdefault("hooks", {})
        if not isinstance(hooks, dict) or not isinstance(hooks.setdefault("PreToolUse", []), list):
            self.warn("%s has an unexpected hooks layout; hook not added" % self.settings_path())
            return False
        pre = hooks["PreToolUse"]
        wanted = {"type": "command", "command": HOOK_COMMAND, "timeout": HOOK_TIMEOUT}
        # Every copy of our hook (an older install may have left several):
        # one stays, as the only entry we own, in a Bash group; the others go.
        # Groups the user wrote keep their other hooks; a group that only
        # emptied because ours left it is dropped.
        keep = None
        changed = False
        groups = []
        for group in pre:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                groups.append(group)
                continue
            entries = []
            for entry in group["hooks"]:
                if not self.is_our_hook(entry):
                    entries.append(entry)
                elif keep is None and group.get("matcher") == "Bash":
                    keep = wanted
                    changed = changed or entry != wanted
                    entries.append(wanted)
                else:
                    changed = True
            had_ours = any(self.is_our_hook(e) for e in group["hooks"])
            group["hooks"] = entries
            if entries or not had_ours:
                groups.append(group)
        pre[:] = groups
        if keep is None:
            changed = True
            pre.append({"matcher": "Bash", "hooks": [wanted]})
            what = "add guard hook"
        else:
            what = "update guard hook"
        if not changed:
            self.note("guard hook already in %s" % self.settings_path())
            return True
        if not self.settings_path().exists():
            self.created.add(".claude/settings.json")
        self.write_text(self.settings_path(), dump_json(data),
                        "%s (%s)" % (self.settings_path(), what))
        return True

    def remove_hook(self):
        path = self.settings_path()
        if not path.exists():
            return
        data = self.load_settings()
        if data is None:
            return
        hooks = data.get("hooks")
        if not isinstance(hooks, dict) or not isinstance(hooks.get("PreToolUse"), list):
            return
        changed = False
        kept_groups = []
        for group in hooks["PreToolUse"]:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                kept = [e for e in group["hooks"] if not self.is_our_hook(e)]
                if len(kept) != len(group["hooks"]):
                    changed = True
                    if not kept:
                        continue
                    group["hooks"] = kept
            kept_groups.append(group)
        if not changed:
            return
        if kept_groups:
            hooks["PreToolUse"] = kept_groups
        else:
            del hooks["PreToolUse"]
        if not hooks:
            del data["hooks"]
        if not data and ".claude/settings.json" in self.created:
            self.log("remove %s (created by install, now empty)" % path)
            self.remove_file(path)
            return
        self.write_text(path, dump_json(data), "%s (remove guard hook)" % path)

    # ----- .gitignore block -----

    def gitignore_without_block(self, text):
        pattern = re.compile(r"\n?%s\n.*?%s\n?" % (re.escape(GITIGNORE_BEGIN),
                                                  re.escape(GITIGNORE_END)), re.S)
        return pattern.sub("\n", text).strip("\n")

    def install_gitignore(self):
        path = self.vault / ".gitignore"
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        block = "\n".join([GITIGNORE_BEGIN] + GITIGNORE_BODY + [GITIGNORE_END])
        rest = self.gitignore_without_block(text)
        new = (rest + "\n\n" if rest else "") + block + "\n"
        if new == text:
            self.note(".gitignore block already current")
            return
        if not path.exists():
            self.created.add(".gitignore")
        self.write_text(path, new, "%s (pheidias block)" % path)

    def remove_gitignore(self):
        path = self.vault / ".gitignore"
        if not path.exists():
            return
        text = path.read_text(encoding="utf-8")
        if GITIGNORE_BEGIN not in text:
            return
        rest = self.gitignore_without_block(text)
        if not rest and ".gitignore" in self.created:
            self.log("remove %s (created by install, now empty)" % path)
            self.remove_file(path)
            return
        self.write_text(path, rest + "\n" if rest else "", "%s (remove pheidias block)" % path)

    # ----- folder trust (only with --trust-worktrees) -----

    def worktree_root(self):
        return str(self.home / ".pheidias" / "worktrees")

    def codex_config(self):
        return self.home / ".codex" / "config.toml"

    def agy_settings(self):
        return self.home / ".gemini" / "antigravity-cli" / "settings.json"

    def codex_block(self):
        return "%s\n[projects.%s]\ntrust_level = \"trusted\"\n" % (
            CODEX_TRUST_MARK, toml_string(self.worktree_root()))

    def install_trust(self):
        added = dict(self.old_state.get("trust", {}))
        root = self.worktree_root()
        config = self.codex_config()
        if not config.parent.is_dir():
            self.note("Codex config folder %s not found; Codex trust skipped" % config.parent)
        else:
            text = config.read_text(encoding="utf-8") if config.exists() else ""
            header = "[projects.%s]" % toml_string(root)
            if header in text:
                self.note("Codex already trusts %s" % root)
            else:
                sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
                self.write_text(config, text + sep + self.codex_block(),
                                "%s (trust %s)" % (config, root))
                added["codex"] = True
        settings = self.agy_settings()
        if not settings.is_file():
            self.note("agy settings %s not found; agy trust skipped" % settings)
        else:
            data = load_json(settings)
            trusted = data.get("trustedWorkspaces") if isinstance(data, dict) else None
            if not isinstance(data, dict) or not isinstance(trusted, (list, type(None))):
                self.warn("%s has an unexpected layout; agy trust not set" % settings)
            elif trusted and root in trusted:
                self.note("agy already trusts %s" % root)
            else:
                data["trustedWorkspaces"] = (trusted or []) + [root]
                self.write_text(settings, dump_json(data), "%s (trust %s)" % (settings, root))
                added["agy"] = True
        return added

    def remove_trust(self):
        trust = self.old_state.get("trust", {})
        root = self.worktree_root()
        config = self.codex_config()
        if trust.get("codex") and config.is_file():
            text = config.read_text(encoding="utf-8")
            new = self.without_codex_block(text)
            if new is None:
                self.warn("%s: keys were added under the Pheidias trust table; "
                          "left in place, remove it by hand" % config)
            elif new != text:
                self.write_text(config, new, "%s (remove trust %s)" % (config, root))
        settings = self.agy_settings()
        if trust.get("agy") and settings.is_file():
            data = load_json(settings)
            trusted = data.get("trustedWorkspaces") if isinstance(data, dict) else None
            if isinstance(trusted, list) and root in trusted:
                trusted.remove(root)
                self.write_text(settings, dump_json(data), "%s (remove trust %s)" % (settings, root))

    def without_codex_block(self, text):
        """config.toml text without our trust block, line by line; the text
        unchanged when the block is absent; None when the user added keys to
        the block's table (removing the header would move them elsewhere)."""
        lines = text.splitlines(keepends=True)
        want = self.codex_block().splitlines()
        for i in range(len(lines) - len(want) + 1):
            if [ln.rstrip("\r\n") for ln in lines[i:i + len(want)]] != want:
                continue
            end = i + len(want)
            j = end
            while j < len(lines) and not lines[j].lstrip().startswith("["):
                stripped = lines[j].strip()
                if stripped and not stripped.startswith("#"):
                    return None
                j += 1
            start = i - 1 if i > 0 and not lines[i - 1].strip() else i
            return "".join(lines[:start] + lines[end:])
        return text

    # ----- local layer (never modified) -----

    def local_layer(self):
        local = self.vault / LOCAL_LAYER
        if local.exists():
            self.note("%s found; left untouched" % local)
            return
        example = self.pheidias / LOCAL_EXAMPLE
        if not example.is_file():
            example = self.source / "skills" / "pheidias" / LOCAL_EXAMPLE
        create = self.create_local
        if not create and not self.dry_run and self.ask is not None:
            create = self.ask("No %s in the vault. Create it from the example? [y/N] "
                              % LOCAL_LAYER)
        if create:
            self.log("create %s from %s" % (local, example))
            if not self.dry_run:
                shutil.copyfile(example, local)
        else:
            self.note("No %s yet. To create one: cp %s %s (or run again with "
                      "--create-local)" % (LOCAL_LAYER, shlex.quote(str(example)),
                                           shlex.quote(str(local))))

    # ----- top level -----

    def install(self):
        self.note("Installing Pheidias %s into %s" % (self.version, self.vault))
        installed = {name: self.install_skill(name) for name in SKILLS}
        state = {"claude_skills": {}, "agents": {}, "heighliner": None, "hook": False,
                 "gitignore": False, "trust": dict(self.old_state.get("trust", {}))}
        for name in SKILLS:
            if installed[name]:
                state["claude_skills"][name] = self.link_claude_skill(name)
        if installed["pheidias"]:
            state["agents"] = self.install_agents()
            state["heighliner"] = self.link_heighliner()
            state["hook"] = self.install_hook()
        else:
            self.warn("pheidias was not installed; agents, heighliner and the hook "
                      "were skipped")
        self.install_gitignore()
        state["gitignore"] = True
        if self.trust:
            state["trust"] = self.install_trust()
        elif state["trust"]:
            self.note("Folder trust for %s kept from the earlier install"
                      % self.worktree_root())
        else:
            self.note("Folder trust for %s not set; with the user's consent, run "
                      "again with --trust-worktrees" % self.worktree_root())
        state["created"] = sorted(self.created)
        if installed["pheidias"] and not self.dry_run:
            manifest = load_manifest(self.pheidias)
            manifest["install"] = state
            self.write_manifest(self.pheidias, manifest)
        self.local_layer()
        return self.finish()

    def uninstall(self):
        self.note("Uninstalling Pheidias from %s" % self.vault)
        self.remove_agents()
        for name in SKILLS:
            link = self.vault / ".claude" / "skills" / name
            if link.is_symlink():
                if os.path.realpath(link) == os.path.realpath(self.skills_dir / name):
                    self.log("remove %s" % link)
                    self.remove_file(link)
                else:
                    self.note("%s points elsewhere; left untouched" % link)
            elif link.exists():
                self.remove_installed(link, "mirror")
        self.unlink_heighliner()
        self.remove_trust()
        self.remove_hook()
        self.remove_gitignore()
        for name in SKILLS:
            self.remove_installed(self.skills_dir / name, "installed")
        self.note("%s is never removed by this script" % LOCAL_LAYER)
        return self.finish()

    def remove_installed(self, folder, kind):
        manifest = load_manifest(folder)
        if manifest is None or manifest.get("kind") != kind:
            if folder.exists():
                self.warn("%s was not installed by this script; left untouched" % folder)
            return
        changed = set(modified_files(folder, manifest))
        self.log("remove %s" % folder)
        for rel in sorted(manifest.get("files", {})):
            path = folder / rel
            if rel in changed:
                continue
            if path.is_file():
                self.remove_file(path)
        if changed:
            self.warn("%s: kept files with local changes: %s" % (folder, ", ".join(sorted(changed))))
        else:
            self.remove_file(folder / MANIFEST)
        self.prune_dirs(folder)
        if not self.dry_run and folder.exists() and not changed:
            self.warn("%s still holds files this script did not install; left in place" % folder)

    def finish(self):
        if self.errors:
            self.note("Failed with %d error(s) and %d warning(s)."
                      % (len(self.errors), len(self.warnings)))
            return 1
        if self.warnings:
            self.note("Done with %d warning(s); see above." % len(self.warnings))
            return 0
        self.note("Done.")
        return 0


def ask_tty(question):
    if not sys.stdin.isatty():
        return False
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install Pheidias into a vault.")
    parser.add_argument("--vault", required=True, help="the vault folder")
    parser.add_argument("--uninstall", action="store_true",
                        help="remove what this script installed")
    parser.add_argument("--dry-run", action="store_true",
                        help="show what would change; write nothing")
    parser.add_argument("--trust-worktrees", action="store_true",
                        help="with the user's consent: add ~/.pheidias/worktrees "
                             "to the folder trust of Codex and agy")
    parser.add_argument("--create-local", action="store_true",
                        help="create PHEIDIAS.local.md from the example if none exists")
    args = parser.parse_args(argv)
    vault = Path(args.vault).expanduser()
    if not vault.is_dir():
        parser.error("vault folder not found: %s" % vault)
    installer = Installer(vault, Path(__file__).resolve().parent, Path.home(),
                          dry_run=args.dry_run, trust=args.trust_worktrees,
                          create_local=args.create_local, ask=ask_tty)
    try:
        if args.uninstall:
            return installer.uninstall()
        return installer.install()
    except OSError as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
