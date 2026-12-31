#!/usr/bin/env python3
"""
Security Hook - Read Access Blocker for Claude Code and Codex
Prevents the agent from reading sensitive files across all projects.

Both agents run it as a PreToolUse hook and send the same payload shape
for shell commands (tool_name "Bash", tool_input.command), and both block
on exit code 2 with the reason on stderr. Pass --codex when Codex runs it,
so blocks are logged under $CODEX_HOME rather than ~/.claude.

Version: 1.2.0
Part of: dotfiles (github.com/chunminchang/dotfiles)
"""

import glob
import json
import platform
import re
import shlex
import sys
import os
from pathlib import Path
from datetime import datetime
from fnmatch import fnmatch

# Reconfigure stdout/stderr to utf-8 on Windows so unicode glyphs (the
# lock emoji in the block message, etc.) don't crash on cp1252 consoles
# when this hook runs under Claude Code's subprocess on Windows.
if platform.system() == "Windows":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            pass

# Configuration
CODEX = "--codex" in sys.argv[1:]
AGENT = "Codex" if CODEX else "Claude Code"
if CODEX:
    DEFAULT_LOG_DIR = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
else:
    DEFAULT_LOG_DIR = Path.home() / ".claude"
# The overrides below apply to both agents.
LOG_DIR_ENV = "DOTFILES_CLAUDE_SECURITY_LOG_DIR"
LOG_DIR = Path(os.getenv(LOG_DIR_ENV) or DEFAULT_LOG_DIR)
LOG_FILE = LOG_DIR / "security-blocks.log"
DISABLE_ENV = "DOTFILES_CLAUDE_SECURITY_DISABLED"
WHITELIST_ENV = "DOTFILES_CLAUDE_SECURITY_WHITELIST"

# Sensitive file patterns (glob-style, ~ will be expanded)
SENSITIVE_PATTERNS = [
    # SSH keys
    "~/.ssh/id_*",
    "~/.ssh/*.pem",
    "~/.ssh/*_rsa",
    "~/.ssh/*_ed25519",
    "~/.ssh/*_ecdsa",
    "~/.ssh/*_dsa",
    "~/.gnupg/*",
    # Mozilla credentials
    "~/.arcrc",
    "~/AppData/Roaming/.arcrc",
    "~/.hgrc",
    "~/.moz-phab-config",
    "*/pernosco-submit",
    # Cloud credentials
    "~/.aws/credentials",
    "~/.aws/config",
    "~/.gcp/*.json",
    "~/.azure/credentials",
    "~/.config/gcloud/*credential*",
    # Git credentials
    "~/.git-credentials",
    "~/.config/git/credentials",
    "~/.config/gh/hosts.yml",
    "*/.git-credentials",
    "~/AppData/Local/GitCredentialManager/*",
    # API tokens
    "~/.netrc",
    "~/.npmrc",
    "~/.pypirc",
    "~/.cargo/credentials*",
    # The agents' own logins
    "~/.claude/.credentials.json",
    "~/.codex/auth.json",
    # Password managers
    "~/.password-store/*",
    "~/.local/share/keyrings/*",
    "~/Library/Keychains/*",
    "~/.mozilla/firefox/*/key*.db",
    "~/.mozilla/firefox/*/logins.json",
    "~/AppData/Roaming/Mozilla/Firefox/Profiles/*/key*.db",
    "~/AppData/Roaming/Mozilla/Firefox/Profiles/*/logins.json",
    "~/.config/1Password/*",
    "~/AppData/Local/Microsoft/Credentials/*",
    "~/AppData/Roaming/Microsoft/Credentials/*",
    # Containers & clusters
    "~/.docker/config.json",
    "~/.kube/config",
    # Browser data
    "*/Cookies",
    "*/Login Data",
    "*/Web Data",
    # System
    "/etc/shadow",
]

# Explicitly safe patterns (always allow)
SAFE_PATTERNS = [
    "~/.mozbuild/*",
]

# Sensitive keywords for .env files
SENSITIVE_KEYWORDS = [
    "API_KEY",
    "APIKEY",
    "API_SECRET",
    "SECRET_KEY",
    "SECRET",
    "PRIVATE_KEY",
    "PASSWORD",
    "PASSWD",
    "PWD",
    "TOKEN",
    "AUTH_TOKEN",
    "ACCESS_TOKEN",
    "CREDENTIAL",
    "CLIENT_SECRET",
    "AWS_SECRET",
    "GCP_KEY",
    "PERNOSCO_USER_SECRET_KEY",
    "TASKCLUSTER_ACCESS_TOKEN",
    "BUGZILLA_API_KEY",
]


def resolve_path(path, cwd=""):
    """Expand ~, make path absolute against cwd and collapse `..`."""
    return os.path.normpath(os.path.join(cwd, os.path.expanduser(path)))


def matches_pattern(file_path, pattern):
    """Check if file_path matches glob pattern."""
    expanded_path = os.path.expanduser(file_path)
    expanded_pattern = os.path.expanduser(pattern)
    return fnmatch(expanded_path, expanded_pattern)


def is_safe_path(file_path):
    """Check if path is explicitly safe."""
    for pattern in SAFE_PATTERNS:
        if matches_pattern(file_path, pattern):
            return True
    return False


def is_sensitive_path(file_path):
    """Check if path matches sensitive patterns."""
    for pattern in SENSITIVE_PATTERNS:
        if matches_pattern(file_path, pattern):
            return True
    return False


def is_sensitive_env_file(file_path):
    """Check if .env file contains sensitive data."""
    if not (file_path.endswith(".env") or ".env." in file_path):
        return False

    try:
        expanded = os.path.expanduser(file_path)
        if not os.path.exists(expanded):
            return False

        with open(expanded, "r") as f:
            content = f.read().upper()
            return any(keyword in content for keyword in SENSITIVE_KEYWORDS)
    except (OSError, ValueError):  # ValueError: not valid text
        return False


def is_whitelisted(file_path):
    """Check if path is in whitelist.

    Whitelist entries are separated by os.pathsep (`:` on Unix, `;` on
    Windows) so that absolute Windows paths like ``C:\\Users\\...`` are
    not mis-split on the drive-letter colon.
    """
    whitelist = os.getenv(WHITELIST_ENV, "")
    if not whitelist:
        return False

    expanded_path = resolve_path(file_path)
    return expanded_path in [
        resolve_path(p.strip()) for p in whitelist.split(os.pathsep) if p.strip()
    ]


def log_block(hook_input, file_path, reason):
    """Log blocked access."""
    entry = {
        "timestamp": datetime.now().isoformat(),
        "tool_name": hook_input.get("tool_name", "Unknown"),
        "file_path": str(file_path),
        "reason": reason,
        "session_id": hook_input.get("session_id", "Unknown"),
        "cwd": hook_input.get("cwd", "Unknown"),
    }

    # An error here must not escape: any exit code but 2 allows the read.
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass

    sys.stderr.write(f"\n{'='*60}\n")
    sys.stderr.write(f"🔒 SECURITY HOOK: Blocked {AGENT} access to sensitive file\n")
    sys.stderr.write(f"{'='*60}\n")
    sys.stderr.write(f"Time:     {entry['timestamp']}\n")
    sys.stderr.write(f"Tool:     {entry['tool_name']}\n")
    sys.stderr.write(f"File:     {file_path}\n")
    sys.stderr.write(f"Reason:   {reason}\n")
    sys.stderr.write(f"Session:  {entry['session_id']}\n")
    sys.stderr.write(f"Directory: {entry['cwd']}\n")
    sys.stderr.write("\nThis access was blocked to protect sensitive credentials.\n")
    sys.stderr.write(f"Log file: {LOG_FILE}\n")
    sys.stderr.write("\nTo override (use with extreme caution):\n")
    sys.stderr.write(f"  export {DISABLE_ENV}=true\n")
    sys.stderr.write(f"{'='*60}\n\n")


def is_readable_secret(path):
    """True if path exists, can be read, and is not explicitly allowed."""
    return (
        os.access(path, os.R_OK) and not is_safe_path(path) and not is_whitelisted(path)
    )


def existing_secrets():
    """Protected files present on this machine.

    Patterns starting with `*/` match a name anywhere, so listing those files
    would mean walking the disk; searched_secret() looks for them instead.
    """
    return [
        path
        for pattern in SENSITIVE_PATTERNS
        if not pattern.startswith("*/")
        for path in map(os.path.normpath, glob.iglob(os.path.expanduser(pattern)))
        if is_readable_secret(path)
    ]


def glob_covers(pattern, path, below=False):
    """True if the shell would expand pattern to path.

    Unlike fnmatch, `*` stops at a slash and skips dotfiles. With below, also
    true when pattern expands to a directory above path.
    """
    globs = pattern.rstrip(os.sep).split(os.sep)
    parts = path.split(os.sep)
    if len(globs) > len(parts) or (len(globs) < len(parts) and not below):
        return False
    return all(
        fnmatch(part, g) and (g.startswith(".") or not part.startswith("."))
        for g, part in zip(globs, parts)
    )


def searched_secret(directory, secrets):
    """Return a protected file that searching directory would read, or None."""
    for path in secrets:
        if glob_covers(directory, path, below=True):
            return path
    for pattern in SENSITIVE_PATTERNS:
        if pattern.startswith("*/"):
            path = os.path.join(directory, pattern[2:])
            if is_readable_secret(path):
                return path
    return None


# What a `*` in a sensitive pattern can stand for in command text: anything
# that does not end a shell word.
SHELL_WORD = r"[^\s'\";|&<>()]*"

# Search tools that descend into directories without being asked to, those
# that need a flag for it, and commands that run the command after them.
RECURSIVE_SEARCH = {"rg", "ag", "ack"}
FLAGGED_SEARCH = {"grep", "egrep", "fgrep", "zgrep", "ugrep"}
RECURSIVE_FLAG = re.compile(
    r"-[A-Za-z]*[rR]|--(dereference-)?recursive$|--directories=recurse$"
)
COMMAND_PREFIX = re.compile(r"(sudo|command|env|time|nice|nohup|xargs|\w+=.*)$")


def mentions_pattern(command, pattern):
    """True if command's text contains a path that matches pattern."""
    text = pattern[2:] if pattern.startswith("~/") else pattern
    literals = map(re.escape, text.strip("*").split("*"))
    return re.search(SHELL_WORD.join(literals), command) is not None


def split_command(command):
    """Yield (words, piped) for each simple command in a shell command line.

    Redirections are dropped; piped is true if a pipe feeds the command.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";|&()<>`\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        # Unbalanced quote, such as an apostrophe in a heredoc.
        tokens = re.findall(r"[;|&()<>`\n]+|[^\s;|&()<>`'\"]+", command)

    words, piped, redirected = [], False, False
    for token in tokens:
        if token.strip(";|&()<>`\n"):
            if not redirected:
                words.append(token)
            redirected = False
        elif "<" in token or ">" in token:
            redirected = True
        elif token:
            yield words, piped
            words, redirected = [], False
            piped = token.strip("\n") in ("|", "|&")
    yield words, piped


def recursive_search_paths(words, piped, cwd):
    """Paths that a recursive search command reads; [] for other commands."""
    while words and COMMAND_PREFIX.match(words[0]):
        words = words[1:]
    if not words:
        return []

    name = os.path.basename(words[0])
    flags = [w for w in words[1:] if w.startswith("-")]
    if name not in RECURSIVE_SEARCH and not (
        name in FLAGGED_SEARCH and any(map(RECURSIVE_FLAG.match, flags))
    ):
        return []

    # The search pattern is an operand too, but it rarely names a path.
    operands = [
        resolve_path(os.path.expandvars(w), cwd)
        for w in words[1:]
        if not w.startswith("-")
    ]
    paths = [p for p in operands if glob.has_magic(p) or os.path.exists(p)]
    return paths or ([] if piped else [cwd])


def check_bash_command(command, cwd):
    """Return why command must be blocked, or None to allow it."""
    if any(mentions_pattern(command, p) for p in SENSITIVE_PATTERNS):
        return "Bash command accessing sensitive file"

    secrets = existing_secrets()
    for words, piped in split_command(command):
        if words and words[0] in ("cd", "pushd"):
            target = words[1] if len(words) > 1 else "~"
            cwd = resolve_path(os.path.expandvars(target), cwd)
            continue
        for word in set(words):
            pattern = resolve_path(os.path.expandvars(word), cwd)
            for path in secrets:
                if glob_covers(pattern, path):
                    return f"{word} refers to sensitive file {path}"
        for directory in recursive_search_paths(words, piped, cwd):
            path = searched_secret(directory, secrets)
            if path:
                return search_reason(path)
    return None


def search_reason(path):
    return f"Search would read sensitive file {path}; search a narrower path"


def main():
    # Emergency override
    if os.getenv(DISABLE_ENV) == "true":
        sys.exit(0)

    # Parse input
    try:
        hook_input = json.loads(sys.stdin.read())
    except ValueError:
        sys.exit(0)

    tool_name = hook_input.get("tool_name", "")
    tool_input = hook_input.get("tool_input", {})
    cwd = hook_input.get("cwd") or os.getcwd()
    file_path = None

    # Extract file path
    if tool_name == "Read":
        file_path = tool_input.get("file_path")
    elif tool_name == "Bash":
        command = tool_input.get("command", "")
        reason = check_bash_command(command, cwd)
        if reason:
            log_block(hook_input, command, reason)
            sys.exit(2)
    elif tool_name == "Grep":
        file_path = tool_input.get("path") or cwd
    elif tool_name == "Glob":
        file_path = tool_input.get("path", "")

    # Check file path
    if file_path:
        file_path = resolve_path(file_path, cwd)

        # Check safe patterns first
        if is_safe_path(file_path):
            sys.exit(0)

        # Check whitelist
        if is_whitelisted(file_path):
            sys.exit(0)

        # Check .env files
        if file_path.endswith(".env") or ".env." in file_path:
            if is_sensitive_env_file(file_path):
                log_block(
                    hook_input, file_path, "Contains sensitive environment variables"
                )
                sys.exit(2)
            else:
                sys.exit(0)

        # Check sensitive patterns
        if is_sensitive_path(file_path):
            log_block(hook_input, file_path, "Contains sensitive credentials or keys")
            sys.exit(2)

        # Grep reads everything below a directory. Glob only lists names.
        if tool_name == "Grep":
            secret = searched_secret(file_path, existing_secrets())
            if secret:
                log_block(hook_input, file_path, search_reason(secret))
                sys.exit(2)

    sys.exit(0)


if __name__ == "__main__":
    main()
