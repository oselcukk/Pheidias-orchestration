#!/usr/bin/env python3
"""Pheidias guard hook for Claude Code (PreToolUse, Bash tool).

Refuses agent launches that bypass heighliner and shows the heighliner
command instead (references/chefs/claude.md, "The guard hook"):

- `hc run` with a known agent binary or with a template that starts one;
- a bare `codex exec`, `agy -p`, `agy -i`, `claude -p` or `opencode run`,
  also behind wrappers (`env`, `xargs`, `npx`, `bash -lc`, ...);
- resuming such a session by hand (`codex exec resume`, `claude -p --resume`,
  ...): the refusal points to `heighliner resume`.

heighliner itself and `--help` / `--version` calls pass. Heredoc bodies are
text, not commands, unless the heredoc feeds a shell. This is a brake
against forgetting, not a security boundary: it sees only Claude Code's own
Bash calls and parses shell text on a best-effort basis.

Hook contract (Claude Code PreToolUse command hook): the tool call arrives as
JSON on stdin. Exit 0 lets the call through. Exit 2 blocks it and shows
stderr to the model. Any other exit code shows stderr to the user only and
the call goes through; that is how a failure of this script is reported.
"""

import json
import os
import re
import shlex
import shutil
import sys

AGENTS = ("codex", "claude", "agy", "opencode")
HELP_FLAGS = {"--help", "-h"}
VERSION_FLAGS = {"--version", "-V", "-v"}
SEPARATOR_CHARS = set(";&|()\n`")
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
PYTHONS = re.compile(r"^python(\d+(\.\d+)?)?$")
# npm package names of the agent CLIs (`npx @openai/codex exec ...`).
PACKAGE_ALIASES = {"claude-code": "claude", "opencode-ai": "opencode"}
# Wrappers that run the command that follows them; value is the set of their
# options that take a separate value.
WRAPPERS = {
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "nohup": set(),
    "time": set(),
    "command": set(),
    "builtin": set(),
    "exec": {"-a"},
    "nice": {"-n"},
    "sudo": {"-u", "-g", "-h", "-p", "-C"},
    "caffeinate": {"-t", "-w"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "setsid": set(),
    "stdbuf": {"-i", "-o", "-e"},
    "npx": {"-p", "--package"},
    "bunx": set(),
    "xargs": {"-I", "-L", "-n", "-P", "-s", "-d", "-E", "-a", "--arg-file",
              "--delimiter", "--max-args", "--max-procs", "--max-lines",
              "--replace", "--eof", "--max-chars"},
}
# Options of `hc` and of `hc run` / `hc exec` that take a separate value.
HC_VALUE_OPTS = {"--name", "--cwd", "--on", "--label", "--parent", "--timeout", "--env"}
# Options before an agent's subcommand that take a separate value.
CODEX_VALUE_OPTS = {"-m", "--model", "-c", "--config", "-p", "--profile", "-s",
                    "--sandbox", "-a", "--ask-for-approval", "-C", "--cd", "-i",
                    "--image", "--add-dir", "--enable", "--disable", "--local-provider",
                    "--output-last-message", "-o", "--output-schema", "--color"}
OPENCODE_VALUE_OPTS = {"-m", "--model", "--log-level", "--port", "--hostname",
                       "--agent", "--dir", "--format", "--file", "-f", "--title"}
SHELL_VALUE_OPTS = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
HEREDOC_RE = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|\\?([\w.-]+))")
MAX_DEPTH = 4


def heredoc_ops(line):
    """(strip_tabs, delimiter) for each heredoc operator outside quotes."""
    ops = []
    quote = None
    i = 0
    while i < len(line):
        c = line[i]
        if quote:
            if c == quote:
                quote = None
            elif c == "\\" and quote == '"':
                i += 1
        elif c in "'\"":
            quote = c
        elif c == "\\":
            i += 1
        elif c == "#" and (i == 0 or line[i - 1] in " \t;&|("):
            break
        elif line.startswith("<<", i) and not line.startswith("<<<", i):
            match = HEREDOC_RE.match(line, i)
            if match:
                delim = next(g for g in match.group(2, 3, 4) if g is not None)
                ops.append((match.group(1) == "-", delim))
                i = match.end()
                continue
            i += 1
        i += 1
    return ops


def split_heredocs(command):
    """Return (command text without heredoc bodies, [(line, body), ...]).

    A heredoc whose closing delimiter never comes is left in place, so text
    the parser misreads is still checked rather than dropped."""
    lines = command.split("\n")
    kept, bodies = [], []
    i = 0
    while i < len(lines):
        line = lines[i]
        kept.append(line)
        i += 1
        for strip_tabs, delim in heredoc_ops(line):
            j = i
            while j < len(lines):
                candidate = lines[j].lstrip("\t") if strip_tabs else lines[j]
                if candidate == delim:
                    break
                j += 1
            if j >= len(lines):
                return "\n".join(kept + lines[i:]), bodies
            bodies.append((line, "\n".join(lines[i:j])))
            i = j + 1
    return "\n".join(kept), bodies


def tokenize(command):
    """Split shell text into tokens; separator runs become their own tokens."""
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n`")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:
        # Unbalanced quotes: fall back to a plain split so the hook still looks.
        return command.replace("\n", " ; ").split()


def segments(tokens):
    """Group tokens into simple commands, cut at ; & | ( ) newlines and backticks."""
    current = []
    for tok in tokens:
        if tok and set(tok) <= SEPARATOR_CHARS:
            if current:
                yield current
            current = []
        else:
            current.append(tok)
    if current:
        yield current


def base(word):
    return os.path.basename(word.lstrip("$").rstrip("/"))


def program_name(word):
    """Command name, with npm package names mapped (`@openai/codex@1` -> codex)."""
    name = base(word)
    if "@" in name[1:]:
        name = name[:name.index("@", 1)]
    return PACKAGE_ALIASES.get(name, name)


def is_assignment(tok):
    return re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok) is not None


def split_string(value):
    try:
        return shlex.split(value)
    except ValueError:
        return value.split()


def strip_wrappers(argv, depth=0):
    """Drop leading assignments and wrapper commands; return the real argv."""
    i = 0
    while i < len(argv):
        tok = argv[i]
        if is_assignment(tok):
            i += 1
            continue
        name = base(tok)
        if name not in WRAPPERS:
            break
        value_opts = WRAPPERS[name]
        i += 1
        while i < len(argv):
            opt = argv[i]
            if name == "env" and depth < MAX_DEPTH and (
                    opt in ("-S", "--split-string") or opt.startswith(("-S", "--split-string="))):
                # env -S 'cmd args' splits its value into the command line.
                if opt in ("-S", "--split-string"):
                    value, rest = (argv[i + 1] if i + 1 < len(argv) else ""), argv[i + 2:]
                else:
                    value = opt.split("=", 1)[1] if opt.startswith("--") else opt[2:]
                    rest = argv[i + 1:]
                return strip_wrappers(split_string(value) + rest, depth + 1)
            if opt == "--":
                i += 1
                break
            if opt in value_opts:
                i += 2
            elif opt.startswith("-") or (name == "env" and is_assignment(opt)):
                i += 1
            else:
                break
        if name == "timeout" and i < len(argv):
            i += 1  # the duration
    return argv[i:]


def subcommand(args, value_opts=frozenset()):
    """(index, word) of the first positional argument, skipping options and
    their values; (None, None) if there is none."""
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            return (i + 1, args[i + 1]) if i + 1 < len(args) else (None, None)
        if tok in value_opts:
            i += 2
        elif tok.startswith("-") and tok != "-":
            i += 1
        else:
            return i, tok
    return None, None


def wants_help(args):
    """True for a help or version call: a help flag before any `--`, or a
    version flag as the only argument."""
    for tok in args:
        if tok == "--":
            break
        if tok in HELP_FLAGS or tok == "--version":
            return True
    return len(args) == 1 and args[0] in VERSION_FLAGS


def has_flag(args, names, prefixes=()):
    return any(t in names or (prefixes and t.startswith(prefixes)) for t in args)


def bare_launch(program, args):
    """Return (description, kind) if program+args starts or resumes an agent
    outside heighliner; kind is "launch" or "resume"."""
    if wants_help(args):
        return None
    if program == "codex":
        idx, sub = subcommand(args, CODEX_VALUE_OPTS)
        if sub in ("exec", "e"):
            _, inner = subcommand(args[idx + 1:], CODEX_VALUE_OPTS)
            if inner == "resume":
                return ("codex exec resume", "resume")
            return ("codex exec", "launch")
        if sub == "resume":
            return ("codex resume", "resume")
    elif program == "claude":
        if has_flag(args, ("-p", "--print"), ("--print=",)):
            if has_flag(args, ("-r", "--resume", "-c", "--continue"), ("--resume=",)):
                return ("claude -p --resume", "resume")
            return ("claude -p", "launch")
    elif program == "agy":
        if has_flag(args, ("-p", "--print", "--prompt"), ("-p=", "--print=", "--prompt=")):
            if has_flag(args, ("--conversation",), ("--conversation=",)):
                return ("agy -p --conversation", "resume")
            return ("agy -p", "launch")
        if has_flag(args, ("-i", "--prompt-interactive"), ("-i=", "--prompt-interactive=")):
            return ("agy -i", "launch")
    elif program == "opencode":
        if subcommand(args, OPENCODE_VALUE_OPTS)[1] == "run":
            if has_flag(args, ("-s", "--session", "-c", "--continue"), ("--session=",)):
                return ("opencode run --session", "resume")
            return ("opencode run", "launch")
    return None


def shell_command_string(args):
    """The command string of `sh -c ...`, `bash -lc ...` and the like, or None."""
    has_c = False
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            i += 1
            break
        if tok in SHELL_VALUE_OPTS:
            i += 2
        elif re.match(r"^[-+][A-Za-z]+$", tok):
            if tok[0] == "-" and "c" in tok[1:]:
                has_c = True
            i += 1
        elif tok.startswith("--"):
            i += 1
        else:
            break
    if has_c and i < len(args):
        return args[i]
    return None


def template_agent(name, home):
    """Return the agent a Herdr template starts, if its file names one."""
    if not name or "/" in name:
        return None
    folder = os.path.join(home, ".config", "herdr-core", "templates")
    try:
        entries = os.listdir(folder)
    except OSError:
        return None
    for entry in entries:
        if entry == name or os.path.splitext(entry)[0] == name:
            try:
                with open(os.path.join(folder, entry), encoding="utf-8") as fh:
                    text = fh.read()
            except (OSError, UnicodeDecodeError):
                continue
            match = re.search(r"\b(%s)\b" % "|".join(AGENTS), text)
            if match:
                return match.group(1)
    return None


def split_hc(args):
    """Parse `hc` arguments into (subcommand, program argv)."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in HC_VALUE_OPTS else 1
    if i >= len(args):
        return None, []
    sub = args[i]
    i += 1
    while i < len(args):
        tok = args[i]
        if tok == "--":
            i += 1
            break
        if tok in HC_VALUE_OPTS:
            i += 2
        elif tok.startswith("-"):
            if tok in ("--help", "-h"):
                return sub, []
            i += 1
        else:
            break
    return sub, args[i:]


def check_argv(argv, home, in_hc=False, depth=0):
    """Return a refusal (what, provider, kind) for one simple command, or None."""
    argv = strip_wrappers(argv)
    if not argv or depth > MAX_DEPTH:
        return None
    program = program_name(argv[0])
    args = argv[1:]
    if program in ("heighliner", "heighliner.py"):
        return None
    if PYTHONS.match(program):
        _, script = subcommand(args)
        if script and base(script) == "heighliner.py":
            return None
    if program in SHELLS:
        script = shell_command_string(args)
        if script is not None:
            return check_command(script, home, in_hc, depth + 1)
        return None
    if program == "eval":
        return check_command(" ".join(args), home, in_hc, depth + 1)
    if program == "hc":
        sub, inner = split_hc(args)
        if sub == "run" and inner:
            inner = strip_wrappers(inner)
            if not inner:
                return None
            prog = program_name(inner[0])
            if prog in AGENTS:
                if wants_help(inner[1:]):
                    return None
                return ("hc run %s" % prog, prog, "launch")
            agent = template_agent(inner[0], home)
            if agent:
                return ("hc run %s (template starting %s)" % (inner[0], agent), agent, "launch")
            return check_argv(inner, home, True, depth + 1)
        if sub == "exec" and inner:
            return check_argv(inner, home, in_hc, depth + 1)
        return None
    if in_hc and program in AGENTS and not wants_help(args):
        return ("hc run %s" % program, program, "launch")
    found = bare_launch(program, args)
    if found:
        return (found[0], program, found[1])
    return None


def feeds_shell(line):
    """True if a heredoc on this line is read by a shell as its script."""
    for seg in segments(tokenize(line)):
        argv = strip_wrappers(seg)
        if argv and program_name(argv[0]) in SHELLS and shell_command_string(argv[1:]) is None:
            return True
    return False


def check_command(command, home, in_hc=False, depth=0):
    if depth > MAX_DEPTH:
        return None
    text, bodies = split_heredocs(command)
    for seg in segments(tokenize(text)):
        found = check_argv(seg, home, in_hc, depth)
        if found:
            return found
    for line, body in bodies:
        if feeds_shell(line):
            found = check_command(body, home, in_hc, depth + 1)
            if found:
                return found
    return None


def heighliner_command():
    """`heighliner` when that name on PATH is the heighliner next to this
    hook, otherwise `python3 <its full path>` (references/fleet.md)."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "heighliner.py")
    found = shutil.which("heighliner")
    if found and os.path.realpath(found) == os.path.realpath(script):
        return "heighliner"
    return "python3 %s" % shlex.quote(script)


def refusal_message(what, provider, kind="launch"):
    command = heighliner_command()
    if kind == "resume":
        return (
            "Pheidias guard: refused `%s`. A lane's session is continued "
            "through heighliner, which uses the session ID in the lane "
            "registry: write the next turn to a file and run `%s "
            "resume <lane> <message-file>` (discussion lanes only; "
            "references/fleet.md, section Commands). Provider: %s. This hook "
            "is a brake against forgetting, not a guarantee.\n" % (what, command, provider)
        )
    return (
        "Pheidias guard: refused `%s`. Agent lanes start through heighliner, "
        "which records the lane and checks ownership: write a lane record "
        "(provider: %s; required fields in references/fleet.md, section Lane "
        "record) and run `%s launch <lane-record>`. For a sub-agent of "
        "your own provider, use the Agent tool. This hook is a brake against "
        "forgetting, not a guarantee.\n" % (what, provider, command)
    )


def main():
    raw = sys.stdin.read()
    event = json.loads(raw) if raw.strip() else {}
    if event.get("tool_name") != "Bash":
        return 0
    command = (event.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not command.strip():
        return 0
    home = os.environ.get("HOME") or os.path.expanduser("~")
    found = check_command(command, home)
    if not found:
        return 0
    sys.stderr.write(refusal_message(*found))
    return 2


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:  # fail open: the call goes through with a warning
        sys.stderr.write(
            "Pheidias guard hook failed (%s: %s); the call goes through "
            "unchecked.\n" % (type(exc).__name__, exc)
        )
        code = 1
    sys.exit(code)
