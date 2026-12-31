#!/usr/bin/env python3
"""
Test Suite for the Security Hooks (Claude Code and Codex)

Tests agent-hooks/security-read-blocker.py, the one hook script both agents run
to keep them from reading sensitive files, and its setup.py flags. The
installers' own unit tests are in test_setup.py.

Run with: python test_security_hooks.py
"""

import atexit
import os
import platform
import sys
import json
import shutil
import tempfile
import subprocess
from pathlib import Path

# Reconfigure Windows stdout/stderr to utf-8 so unicode glyphs in test
# output (check / cross marks) don't crash on cp1252 consoles.
if platform.system() == "Windows":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            pass

# Test result tracking
TESTS_RUN = 0
TESTS_PASSED = 0
TESTS_FAILED = 0
TESTS_SKIPPED = 0


# Colors for output
class Colors:
    GREEN = "\033[0;32m"
    RED = "\033[0;31m"
    YELLOW = "\033[1;33m"
    BLUE = "\033[0;34m"
    END = "\033[0m"


def print_pass(message):
    """Print a passing test message."""
    global TESTS_PASSED
    TESTS_PASSED += 1
    print(f"  {Colors.GREEN}✓{Colors.END} {message}")


def print_fail(message):
    """Print a failing test message."""
    global TESTS_FAILED
    TESTS_FAILED += 1
    print(f"  {Colors.RED}✗{Colors.END} {message}")


def print_skip(message):
    """Print a skipped test message."""
    global TESTS_SKIPPED
    TESTS_SKIPPED += 1
    print(f"  {Colors.YELLOW}⊘{Colors.END} {message}")


def print_section(title):
    """Print a test section header."""
    print(f"\n{Colors.BLUE}{'='*60}{Colors.END}")
    print(f"{Colors.BLUE}{title}{Colors.END}")
    print(f"{Colors.BLUE}{'='*60}{Colors.END}")


# Resolve the in-repo hook script. The hook is invoked by Claude Code
# directly from the repo (no deployed copy), so this is also where the
# "installed" command in ~/.claude/settings.json points.
HOOK_SCRIPT_SOURCE = (
    Path(__file__).resolve().parent / "agent-hooks" / "security-read-blocker.py"
)


def get_hook_script():
    """Return the path to the hook script, or None if missing."""
    if HOOK_SCRIPT_SOURCE.exists():
        return HOOK_SCRIPT_SOURCE
    return None


def registered_hook_command(config_file):
    """Return the security hook's command in a Claude Code config, or None."""
    try:
        with open(config_file, "r", encoding="utf-8") as f:
            config = json.load(f)
    except (OSError, ValueError):
        return None
    for entry in config.get("hooks", {}).get("PreToolUse", []):
        for hook in entry.get("hooks", []):
            if "security-read-blocker.py" in hook.get("command", ""):
                return hook["command"]
    return None


# Session-level temp dir for the hook's log file. The hook reads
# DOTFILES_CLAUDE_SECURITY_LOG_DIR; pointing it here keeps tests from
# writing into the user's real ~/.claude/security-blocks.log.
_TEST_LOG_DIR = tempfile.mkdtemp(prefix="claude_security_test_")
atexit.register(lambda: shutil.rmtree(_TEST_LOG_DIR, ignore_errors=True))


def hook_env(extra=None):
    """Build a subprocess env that points the hook at an isolated log dir.

    Always sets DOTFILES_CLAUDE_SECURITY_LOG_DIR to a session-level
    temp dir so the hook never writes to the user's real log file.
    Caller can pass ``extra`` to layer in additional vars (or override
    the log dir for per-test inspection).
    """
    env = os.environ.copy()
    env["DOTFILES_CLAUDE_SECURITY_LOG_DIR"] = _TEST_LOG_DIR
    if extra:
        env.update(extra)
    return env


# =============================================================================
# Test Suite 1: Hook Script Behavior
# =============================================================================


def test_hook_script_blocks_ssh_keys():
    """Test that hook blocks SSH private keys."""
    print_section("Test Suite 1: Hook Script Behavior")
    global TESTS_RUN

    TESTS_RUN += 1
    hook_script = get_hook_script()

    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    # Simulate hook input for reading SSH key
    hook_input = {
        "tool_name": "Read",
        "tool_input": {"file_path": str(Path.home() / ".ssh" / "id_rsa")},
        "session_id": "test-session",
        "cwd": str(Path.cwd()),
    }

    try:
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, str(hook_script)],
                input=json.dumps(hook_input),
                capture_output=True,
                text=True,
                env=hook_env({"DOTFILES_CLAUDE_SECURITY_LOG_DIR": tmp}),
            )

        if result.returncode == 2:  # Exit code 2 = blocked
            print_pass("Hook blocks SSH private key (~/.ssh/id_rsa)")
        else:
            print_fail(
                f"Hook should block SSH key (exit code 2), got: {result.returncode}"
            )
    except Exception as e:
        print_fail(f"Hook execution failed: {e}")


def test_hook_script_blocks_arcrc():
    """Test that hook blocks Mozilla .arcrc (Phabricator tokens)."""
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()

    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    hook_input = {
        "tool_name": "Read",
        "tool_input": {"file_path": str(Path.home() / ".arcrc")},
        "session_id": "test-session",
        "cwd": str(Path.cwd()),
    }

    try:
        result = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(hook_input),
            capture_output=True,
            text=True,
            env=hook_env(),
        )

        if result.returncode == 2:
            print_pass("Hook blocks .arcrc (Phabricator API tokens)")
        else:
            print_fail(
                f"Hook should block .arcrc (exit code 2), got: {result.returncode}"
            )
    except Exception as e:
        print_fail(f"Hook execution failed: {e}")


def test_hook_script_allows_mozbuild():
    """Test that hook allows ~/.mozbuild files (explicitly safe)."""
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()

    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    hook_input = {
        "tool_name": "Read",
        "tool_input": {"file_path": str(Path.home() / ".mozbuild" / "machrc")},
        "session_id": "test-session",
        "cwd": str(Path.cwd()),
    }

    try:
        result = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(hook_input),
            capture_output=True,
            text=True,
            env=hook_env(),
        )

        if result.returncode == 0:
            print_pass("Hook allows ~/.mozbuild/machrc (safe build directory)")
        else:
            print_fail(
                f"Hook should allow ~/.mozbuild files (exit code 0), got: {result.returncode}"
            )
    except Exception as e:
        print_fail(f"Hook execution failed: {e}")


def test_hook_script_blocks_env_with_secrets():
    """Test that hook blocks .env files containing API keys."""
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()

    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    # Create temporary .env file with secrets
    with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
        f.write("DATABASE_URL=postgres://localhost/mydb\n")
        f.write("API_KEY=secret_key_12345\n")
        f.write("DEBUG=true\n")
        temp_env = f.name

    try:
        hook_input = {
            "tool_name": "Read",
            "tool_input": {"file_path": temp_env},
            "session_id": "test-session",
            "cwd": str(Path.cwd()),
        }

        result = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(hook_input),
            capture_output=True,
            text=True,
            env=hook_env(),
        )

        if result.returncode == 2:
            print_pass("Hook blocks .env with API_KEY")
        else:
            print_fail(
                f"Hook should block .env with secrets (exit code 2), got: {result.returncode}"
            )
    finally:
        os.unlink(temp_env)


def test_hook_script_allows_env_without_secrets():
    """Test that hook allows .env files without sensitive keywords."""
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()

    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    # Create temporary .env file without secrets
    with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
        f.write("DEBUG=true\n")
        f.write("LOG_LEVEL=info\n")
        f.write("PORT=3000\n")
        temp_env = f.name

    try:
        hook_input = {
            "tool_name": "Read",
            "tool_input": {"file_path": temp_env},
            "session_id": "test-session",
            "cwd": str(Path.cwd()),
        }

        result = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(hook_input),
            capture_output=True,
            text=True,
            env=hook_env(),
        )

        if result.returncode == 0:
            print_pass("Hook allows .env without sensitive keywords")
        else:
            print_fail(
                f"Hook should allow safe .env (exit code 0), got: {result.returncode}"
            )
    finally:
        os.unlink(temp_env)


def test_hook_script_blocks_bash_cat_ssh():
    """Test that hook blocks bash commands accessing SSH keys."""
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()

    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    hook_input = {
        "tool_name": "Bash",
        "tool_input": {"command": "cat ~/.ssh/id_rsa"},
        "session_id": "test-session",
        "cwd": str(Path.cwd()),
    }

    try:
        result = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(hook_input),
            capture_output=True,
            text=True,
            env=hook_env(),
        )

        if result.returncode == 2:
            print_pass("Hook blocks bash command accessing SSH key")
        else:
            print_fail(
                f"Hook should block bash accessing SSH (exit code 2), got: {result.returncode}"
            )
    except Exception as e:
        print_fail(f"Hook execution failed: {e}")


def test_hook_script_emergency_override():
    """Test that DOTFILES_CLAUDE_SECURITY_DISABLED=true disables hook."""
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()

    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    hook_input = {
        "tool_name": "Read",
        "tool_input": {"file_path": str(Path.home() / ".ssh" / "id_rsa")},
        "session_id": "test-session",
        "cwd": str(Path.cwd()),
    }

    try:
        result = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(hook_input),
            capture_output=True,
            text=True,
            env=hook_env({"DOTFILES_CLAUDE_SECURITY_DISABLED": "true"}),
        )

        if result.returncode == 0:
            print_pass("Hook respects DOTFILES_CLAUDE_SECURITY_DISABLED=true")
        else:
            print_fail(
                f"Hook should allow with override (exit code 0), got: {result.returncode}"
            )
    except Exception as e:
        print_fail(f"Hook execution failed: {e}")


def test_hook_script_whitelist():
    """Test that whitelisted paths are allowed."""
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()

    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    # Create temp file that would normally be blocked
    with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
        f.write("API_KEY=secret123\n")
        temp_env = f.name

    try:
        hook_input = {
            "tool_name": "Read",
            "tool_input": {"file_path": temp_env},
            "session_id": "test-session",
            "cwd": str(Path.cwd()),
        }

        result = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(hook_input),
            capture_output=True,
            text=True,
            env=hook_env({"DOTFILES_CLAUDE_SECURITY_WHITELIST": temp_env}),
        )

        if result.returncode == 0:
            print_pass("Hook respects DOTFILES_CLAUDE_SECURITY_WHITELIST")
        else:
            print_fail(
                f"Hook should allow whitelisted file (exit code 0), got: {result.returncode}"
            )
    finally:
        os.unlink(temp_env)


# Files created in the throwaway home that check_hook() runs against.
FAKE_HOME_FILES = [
    ".arcrc",
    ".cargo/credentials.toml",
    ".claude/.credentials.json",
    ".claude/projects/p/session.jsonl",
    ".codex/auth.json",
    ".config/gcloud/application_default_credentials.json",
    ".config/gh/config.yml",
    ".config/gh/hosts.yml",
    ".config/git/credentials",
    ".config/nvim/init.lua",
    ".local/bin/pernosco-submit",
    ".local/share/keyrings/login.keyring",
    ".mozbuild/moz-phab/moz-phab.log",
    ".mozilla/firefox/abc.default/key4.db",
    ".ssh/config",
    ".ssh/server.pem",
    "project/src/main.py",
]


def check_hook(description, cases, extra_env=None):
    """Run the hook on (blocked, tool, argument[, cwd]) cases as one test.

    The hook runs with a throwaway home, so results never depend on which
    credentials this machine has. `~` in argument and cwd means that home;
    cwd defaults to ~/project.
    """
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()
    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    key = {"Bash": "command", "Read": "file_path", "Grep": "path", "Glob": "path"}
    wrong = []
    with tempfile.TemporaryDirectory() as home:
        for name in FAKE_HOME_FILES:
            path = Path(home, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n")
        env = hook_env({"HOME": home, "USERPROFILE": home})
        for name, value in (extra_env or {}).items():
            env[name] = value.replace("~", home)

        for blocked, tool, argument, *rest in cases:
            cwd = rest[0] if rest else "~/project"
            hook_input = {
                "tool_name": tool,
                "tool_input": {} if argument is None else {key[tool]: argument},
                "session_id": "test-session",
                "cwd": cwd.replace("~", home),
            }
            result = subprocess.run(
                [sys.executable, str(hook_script)],
                input=json.dumps(hook_input),
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
            )
            if result.returncode != (2 if blocked else 0):
                wanted = "block" if blocked else "allow"
                wrong.append(
                    f"should {wanted} {tool} {argument!r} in {cwd}, "
                    f"got exit {result.returncode} {result.stderr[-300:]}"
                )

    if wrong:
        print_fail(f"{description}: " + "; ".join(wrong))
    else:
        print_pass(description)


def test_blocks_added_credential_files():
    """Credential files under ~/.config, ~/.local/share and the agents' own."""
    paths = [
        "~/.config/git/credentials",
        "~/.local/share/keyrings/login.keyring",
        "~/.cargo/credentials.toml",
        "~/.claude/.credentials.json",
        "~/.codex/auth.json",
        "~/AppData/Roaming/.arcrc",
    ]
    check_hook(
        "Hook blocks git, keyring, cargo and agent credentials",
        [(True, "Read", p) for p in paths]
        + [(True, "Bash", f"cat {p}") for p in paths]
        + [
            (False, "Read", "~/.config/nvim/init.lua"),
            (False, "Read", "~/.config/gh/config.yml"),
            (False, "Read", "~/.claude/projects/p/session.jsonl"),
            (False, "Bash", "cat ~/.config/nvim/init.lua"),
        ],
    )


def test_bash_honors_pattern_wildcards():
    """A `*` in a sensitive pattern matches text in a Bash command."""
    check_hook(
        "Bash check honors wildcards in the sensitive patterns",
        [
            (True, "Bash", "cat ~/.config/gcloud/application_default_credentials.json"),
            (True, "Bash", "cat ~/.ssh/server.pem"),
            (True, "Bash", "cat $HOME/.ssh/work_ed25519"),
            (True, "Bash", "jq . ~/.gcp/service.json"),
            (True, "Bash", "cp ~/.mozilla/firefox/abc.default/key4.db /tmp"),
            # The wildcard must not run on into the next word.
            (False, "Bash", "cat ~/.ssh/config other.pem"),
            (False, "Bash", "ls ~/.gcp/ && cat package.json"),
        ],
    )


def test_bash_resolves_command_paths():
    """Words in a command are resolved as the shell would, then compared."""
    check_hook(
        "Bash check resolves wildcards and relative paths in the command",
        [
            (True, "Bash", "cat ~/.config/gh/*"),
            (True, "Bash", "cat ~/.config/*/*.yml"),
            (True, "Bash", "cat ~/.arc*"),
            (True, "Bash", "cat *.pem", "~/.ssh"),
            (True, "Bash", "echo it's; cat ~/.arc*"),  # unbalanced quote
            (True, "Bash", "cd ~/.config/gh && cat hosts.yml"),
            (True, "Bash", "cat hosts.yml", "~/.config/gh"),
            (False, "Bash", "cat ~/.config/nvim/*"),
            (False, "Bash", "ls ~/*"),  # a shell `*` skips dotfiles
            (False, "Bash", "cat src/*.py"),
        ],
    )


def test_grep_blocks_directories_with_secrets():
    """Grep reads what is below its path; Glob only lists names."""
    check_hook(
        "Grep is blocked above a protected file, Glob is not",
        [
            (True, "Grep", "~/.config/gh"),
            (True, "Grep", "~/.config/"),
            (True, "Grep", "~"),
            (True, "Grep", "~/.local/bin"),
            (True, "Grep", "~/project/../.config"),
            (True, "Grep", "gh", "~/.config"),
            (True, "Grep", None, "~/.config"),
            (False, "Grep", None),
            (False, "Grep", "~/.config/nvim"),
            (False, "Grep", "~/.claude/projects"),
            (False, "Grep", "~/.mozbuild"),
            (False, "Glob", "~/.config"),
        ],
    )


def test_bash_recursive_search():
    """Recursive searches in Bash get the same directory check as Grep."""
    check_hook(
        "Recursive grep and rg are blocked above a protected file",
        [
            (True, "Bash", "grep -r token ~/.config"),
            (True, "Bash", "grep -rnE 'token|secret' 2>/dev/null $HOME/.config"),
            (True, "Bash", "cd /tmp && sudo grep --recursive x ~/.config | head"),
            (True, "Bash", "rg token ~/.conf*"),
            (True, "Bash", "rg token", "~/.config"),
            (True, "Bash", "find . | xargs rg token ~/.config"),
            (True, "Bash", "cd ~/.config && rg token"),
            (False, "Bash", "cd ~/project && rg main", "~"),
            (False, "Bash", "cd $UNSET_DIR/x && rg main", "~"),
            (False, "Bash", "grep -r token ~/.config/nvim"),
            (False, "Bash", "grep token ~/.config"),
            (False, "Bash", "grep -r main src"),
            (False, "Bash", "rg main"),
            (False, "Bash", "ps aux | rg firefox", "~"),
            (False, "Bash", "which rg; ls ~/.config", "~"),
        ],
    )


def test_moz_phab_token():
    """moz-phab keeps its Phabricator API token in ~/.arcrc."""
    check_hook(
        "Hook blocks reading moz-phab's token from ~/.arcrc",
        [
            (True, "Read", "~/.arcrc"),
            (True, "Grep", "~/.arcrc"),
            (True, "Grep", "~"),
            (True, "Bash", "jq -r '.hosts[].token' ~/.arcrc"),
            (True, "Bash", "cat .arcrc", "~"),
            (True, "Bash", "head ~/.a*"),
            (True, "Bash", "grep -rh token ~"),
            (False, "Bash", "moz-phab patch D1 --raw"),
            (False, "Bash", "tail ~/.mozbuild/moz-phab/moz-phab.log"),
        ],
    )


def test_whitelist_applies_to_directory_search():
    """A whitelisted secret no longer blocks a search above it."""
    check_hook(
        "Whitelisted files do not block a search above them",
        [(False, "Grep", "~/.config/gh"), (True, "Grep", "~/.config/git")],
        {"DOTFILES_CLAUDE_SECURITY_WHITELIST": "~/.config/gh/hosts.yml"},
    )


# =============================================================================
# Test Suite 2: Logging Functionality
# =============================================================================


def test_logging_creates_log_file():
    """Test that blocked access creates log entries."""
    print_section("Test Suite 2: Logging Functionality")
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()

    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    # Use a fresh per-test temp dir so the log file is isolated and the
    # user's real install state is never touched.
    with tempfile.TemporaryDirectory() as tmp_hooks_dir:
        log_file = Path(tmp_hooks_dir) / "security-blocks.log"

        hook_input = {
            "tool_name": "Read",
            "tool_input": {"file_path": str(Path.home() / ".ssh" / "id_rsa")},
            "session_id": "test-session-log",
            "cwd": str(Path.cwd()),
        }

        try:
            subprocess.run(
                [sys.executable, str(hook_script)],
                input=json.dumps(hook_input),
                capture_output=True,
                text=True,
                env=hook_env({"DOTFILES_CLAUDE_SECURITY_LOG_DIR": tmp_hooks_dir}),
            )

            if log_file.exists():
                with open(log_file, "r") as f:
                    content = f.read()
                    if "test-session-log" in content and "id_rsa" in content:
                        print_pass("Hook creates log file with correct entries")
                    else:
                        print_fail("Log file missing expected content")
            else:
                print_fail("Hook should create log file on blocked access")
        except Exception as e:
            print_fail(f"Logging test failed: {e}")


def test_logging_prints_to_stderr():
    """Test that blocked access prints visible message to stderr."""
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()

    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    hook_input = {
        "tool_name": "Read",
        "tool_input": {"file_path": str(Path.home() / ".ssh" / "id_rsa")},
        "session_id": "test-session",
        "cwd": str(Path.cwd()),
    }

    try:
        # Force utf-8 decoding because the hook's stderr message contains
        # the lock emoji; default text=True would use cp1252 on Windows
        # and corrupt the multi-byte char.
        result = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(hook_input),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=hook_env(),
        )

        if "🔒 SECURITY HOOK" in result.stderr and "id_rsa" in result.stderr:
            print_pass("Hook prints security message to stderr")
        else:
            print_fail("Hook should print security warning to stderr")
    except Exception as e:
        print_fail(f"Stderr test failed: {e}")


def test_unwritable_log_still_blocks():
    """Test that a log that cannot be written does not turn a block into a pass."""
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()
    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    with tempfile.TemporaryDirectory() as tmp:
        secret = Path(tmp, "app.env")
        secret.write_text("API_KEY=x\n")
        # No directory can be created below a regular file.
        log_dir = secret / "logs"
        result = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(
                {"tool_name": "Read", "tool_input": {"file_path": str(secret)}}
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=hook_env({"DOTFILES_CLAUDE_SECURITY_LOG_DIR": str(log_dir)}),
        )

    if result.returncode == 2:
        print_pass("Hook still blocks when its log cannot be written")
    else:
        print_fail(
            f"Hook should block without a log, got exit {result.returncode}: "
            f"{result.stderr[-300:]}"
        )


def codex_pre_tool_use(command):
    """A PreToolUse payload as Codex sends it for a shell command: every
    field its pre-tool-use.command.input schema requires."""
    return {
        "session_id": "codex-session",
        "transcript_path": None,
        "cwd": str(Path.cwd()),
        "hook_event_name": "PreToolUse",
        "model": "gpt-5",
        "permission_mode": "default",
        "turn_id": "turn-1",
        "tool_name": "Bash",
        "tool_use_id": "call-1",
        "tool_input": {"command": command},
    }


def test_codex_mode_logs_under_codex_home():
    """With --codex, blocks Codex's payload and logs under $CODEX_HOME."""
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()
    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    with tempfile.TemporaryDirectory() as codex_home:
        env = hook_env({"CODEX_HOME": codex_home})
        del env["DOTFILES_CLAUDE_SECURITY_LOG_DIR"]
        try:
            result = subprocess.run(
                [sys.executable, str(hook_script), "--codex"],
                input=json.dumps(codex_pre_tool_use("cat ~/.ssh/id_ed25519")),
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
            )
            log_file = Path(codex_home) / "security-blocks.log"
            if (
                result.returncode == 2
                and "Codex" in result.stderr
                and log_file.exists()
                and "codex-session" in log_file.read_text()
            ):
                print_pass("--codex blocks Codex's payload and logs to $CODEX_HOME")
            else:
                print_fail(
                    f"--codex should block (exit 2) and log to {log_file}, "
                    f"got exit {result.returncode}"
                )
        except Exception as e:
            print_fail(f"Codex mode test failed: {e}")


def test_codex_mode_allows_ordinary_commands():
    """With --codex, an ordinary shell command passes."""
    global TESTS_RUN
    TESTS_RUN += 1

    hook_script = get_hook_script()
    if hook_script is None:
        print_skip("Hook script not found (neither installed nor in-repo)")
        return

    try:
        result = subprocess.run(
            [sys.executable, str(hook_script), "--codex"],
            input=json.dumps(codex_pre_tool_use("git status")),
            capture_output=True,
            text=True,
            env=hook_env(),
        )
        if result.returncode == 0:
            print_pass("--codex allows an ordinary command")
        else:
            print_fail(
                f"--codex should allow `git status`, got exit {result.returncode}"
            )
    except Exception as e:
        print_fail(f"Codex allow test failed: {e}")


# =============================================================================
# Test Suite 3: setup.py Integration
# =============================================================================


def test_setup_claude_security_flag():
    """Test that setup.py accepts --claude-security flag."""
    print_section("Test Suite 3: setup.py Integration")
    global TESTS_RUN
    TESTS_RUN += 1

    try:
        result = subprocess.run(
            [sys.executable, "setup.py", "--claude-security", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )

        if result.returncode == 0 and "claude" in result.stdout.lower():
            print_pass("setup.py accepts --claude-security flag")
        else:
            print_fail(
                f"setup.py should accept --claude-security flag: {result.stderr}"
            )
    except Exception as e:
        print_fail(f"Flag test failed: {e}")


def test_setup_dry_run_claude_security():
    """Test that --dry-run shows what would be done."""
    global TESTS_RUN
    TESTS_RUN += 1

    try:
        result = subprocess.run(
            [sys.executable, "setup.py", "--claude-security", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )

        output = result.stdout + result.stderr
        if "DRY RUN" in output and "security" in output.lower():
            print_pass("--dry-run shows Claude security installation plan")
        else:
            print_fail("--dry-run should show installation plan")
    except Exception as e:
        print_fail(f"Dry-run test failed: {e}")


def test_setup_all_includes_claude_security():
    """Test that --all flag includes Claude security."""
    global TESTS_RUN
    TESTS_RUN += 1

    try:
        result = subprocess.run(
            [sys.executable, "setup.py", "--all", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )

        output = result.stdout + result.stderr
        if "security" in output.lower() or "claude" in output.lower():
            print_pass("--all flag includes Claude security")
        else:
            print_fail("--all should include Claude security installation")
    except Exception as e:
        print_fail(f"--all flag test failed: {e}")


def test_setup_codex_security_flag():
    """Test that setup.py accepts --codex-security and --remove-codex-security."""
    global TESTS_RUN
    TESTS_RUN += 1

    try:
        with tempfile.TemporaryDirectory() as codex_home:
            env = dict(os.environ, CODEX_HOME=codex_home)
            results = [
                subprocess.run(
                    [sys.executable, "setup.py", flag, "--dry-run"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    env=env,
                )
                for flag in ("--codex-security", "--remove-codex-security")
            ]
        if all(r.returncode == 0 for r in results) and "Codex" in results[0].stdout:
            print_pass("setup.py accepts --codex-security and --remove-codex-security")
        else:
            print_fail(
                "setup.py should accept the Codex flags: "
                + " ".join(r.stderr for r in results)
            )
    except Exception as e:
        print_fail(f"Codex flag test failed: {e}")


def test_setup_remove_claude_security():
    """Test that --remove-claude-security flag exists."""
    global TESTS_RUN
    TESTS_RUN += 1

    try:
        result = subprocess.run(
            [sys.executable, "setup.py", "--remove-claude-security", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )

        # Should either succeed or show it's not installed
        if result.returncode == 0:
            print_pass("setup.py accepts --remove-claude-security flag")
        else:
            print_fail(
                f"setup.py should accept --remove-claude-security: {result.stderr}"
            )
    except Exception as e:
        print_fail(f"Remove flag test failed: {e}")


def test_setup_show_claude_hooks():
    """Test that --show-claude-hooks displays current hooks."""
    global TESTS_RUN
    TESTS_RUN += 1

    try:
        result = subprocess.run(
            [sys.executable, "setup.py", "--show-claude-hooks"],
            capture_output=True,
            text=True,
            timeout=10,
        )

        if result.returncode == 0:
            print_pass("setup.py accepts --show-claude-hooks flag")
        else:
            print_fail(f"setup.py should accept --show-claude-hooks: {result.stderr}")
    except Exception as e:
        print_fail(f"Show hooks test failed: {e}")


def test_setup_show_security_log():
    """Test that --show-claude-security-log displays log."""
    global TESTS_RUN
    TESTS_RUN += 1

    try:
        result = subprocess.run(
            [sys.executable, "setup.py", "--show-claude-security-log"],
            capture_output=True,
            text=True,
            timeout=10,
        )

        if result.returncode == 0:
            print_pass("setup.py accepts --show-claude-security-log flag")
        else:
            print_fail(
                f"setup.py should accept --show-claude-security-log: {result.stderr}"
            )
    except Exception as e:
        print_fail(f"Show log test failed: {e}")


# =============================================================================
# Test Suite 4: Hook Installation and Merging
# =============================================================================


def test_hook_registered_on_this_machine():
    """Test that this machine's hook is where Claude Code looks for it."""
    print_section("Test Suite 4: Hook Installation")
    global TESTS_RUN
    TESTS_RUN += 1

    config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    if registered_hook_command(Path(config_dir) / "settings.json"):
        print_pass("Security hook is registered in Claude Code's settings.json")
    elif registered_hook_command(Path.home() / ".claude.json"):
        print_fail(
            "Hook is only in ~/.claude.json, which Claude Code ignores; "
            "re-run `setup.py --claude-security`"
        )
    else:
        print_skip("Hook not installed (run `setup.py --claude-security` first)")


def test_registered_command_blocks():
    """Install into a throwaway home and run the registered command.

    test_setup.py's TestClaudeSecurity covers what the installer writes;
    this checks that a shell can run it.
    """
    global TESTS_RUN
    TESTS_RUN += 1

    with tempfile.TemporaryDirectory() as home:
        env = hook_env({"HOME": home, "USERPROFILE": home})
        env.pop("CLAUDE_CONFIG_DIR", None)
        install = subprocess.run(
            [
                sys.executable,
                "-c",
                "import setup; setup.claude_security_init(setup.ChangeTracker())",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        command = registered_hook_command(Path(home, ".claude", "settings.json"))
        if not command:
            print_fail(f"Installer registered no hook: {install.stderr}")
            return
        result = subprocess.run(
            command,
            shell=True,
            input=json.dumps(
                {"tool_name": "Read", "tool_input": {"file_path": "~/.arcrc"}}
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        if result.returncode == 2:
            print_pass("The command the installer registers blocks ~/.arcrc")
        else:
            print_fail(
                f"Registered command should block, got exit {result.returncode}: "
                f"{result.stderr}"
            )


# =============================================================================
# Test Suite 5: Cross-Platform Compatibility
# =============================================================================


def test_hook_script_runs_on_current_platform():
    """Test that hook script runs on current platform."""
    print_section("Test Suite 5: Cross-Platform Compatibility")
    global TESTS_RUN
    TESTS_RUN += 1

    import platform

    system = platform.system()

    hook_script = get_hook_script()

    if hook_script is None:
        print_skip(f"Hook script not found on {system}")
        return

    # Just test that it runs
    hook_input = {"tool_name": "Read", "tool_input": {"file_path": "/tmp/test"}}

    try:
        result = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(hook_input),
            capture_output=True,
            text=True,
            timeout=5,
            env=hook_env(),
        )

        # Any exit code is fine, just shouldn't crash
        if result.returncode in [0, 2]:
            print_pass(f"Hook script runs successfully on {system}")
        else:
            print_fail(f"Hook script failed on {system}: {result.stderr}")
    except Exception as e:
        print_fail(f"Hook script crashed on {system}: {e}")


# =============================================================================
# Test Suite 6: Documentation
# =============================================================================


def test_security_hooks_documentation_exists():
    """Test that SECURITY_HOOKS.md documentation exists."""
    print_section("Test Suite 6: Documentation")
    global TESTS_RUN
    TESTS_RUN += 1

    doc_file = Path("SECURITY_HOOKS.md")

    if doc_file.exists():
        print_pass("SECURITY_HOOKS.md documentation exists")
    else:
        print_fail("SECURITY_HOOKS.md not found (not yet created)")


def test_readme_mentions_claude_security():
    """Test that README.md mentions Claude security hooks."""
    global TESTS_RUN
    TESTS_RUN += 1

    readme = Path("README.md")

    if readme.exists():
        content = readme.read_text()
        if "claude" in content.lower() and "security" in content.lower():
            print_pass("README.md mentions Claude security hooks")
        else:
            print_fail("README.md should mention Claude security (not yet updated)")
    else:
        print_fail("README.md not found")


# =============================================================================
# Main Test Runner
# =============================================================================


def main():
    """Run all tests and display summary."""
    print(f"\n{Colors.BLUE}{'='*60}{Colors.END}")
    print(f"{Colors.BLUE}Security Hooks (Claude Code + Codex) - Test Suite{Colors.END}")
    print(f"{Colors.BLUE}{'='*60}{Colors.END}")

    # Test Suite 1: Hook Script Behavior
    test_hook_script_blocks_ssh_keys()
    test_hook_script_blocks_arcrc()
    test_hook_script_allows_mozbuild()
    test_hook_script_blocks_env_with_secrets()
    test_hook_script_allows_env_without_secrets()
    test_hook_script_blocks_bash_cat_ssh()
    test_hook_script_emergency_override()
    test_hook_script_whitelist()
    test_blocks_added_credential_files()
    test_bash_honors_pattern_wildcards()
    test_bash_resolves_command_paths()
    test_grep_blocks_directories_with_secrets()
    test_bash_recursive_search()
    test_moz_phab_token()
    test_whitelist_applies_to_directory_search()

    # Test Suite 2: Logging
    test_logging_creates_log_file()
    test_logging_prints_to_stderr()
    test_unwritable_log_still_blocks()
    test_codex_mode_logs_under_codex_home()
    test_codex_mode_allows_ordinary_commands()

    # Test Suite 3: setup.py Integration
    test_setup_claude_security_flag()
    test_setup_dry_run_claude_security()
    test_setup_all_includes_claude_security()
    test_setup_codex_security_flag()
    test_setup_remove_claude_security()
    test_setup_show_claude_hooks()
    test_setup_show_security_log()

    # Test Suite 4: Installation
    test_hook_registered_on_this_machine()
    test_registered_command_blocks()

    # Test Suite 5: Cross-Platform
    test_hook_script_runs_on_current_platform()

    # Test Suite 6: Documentation
    test_security_hooks_documentation_exists()
    test_readme_mentions_claude_security()

    # Summary
    print(f"\n{Colors.BLUE}{'='*60}{Colors.END}")
    print(f"{Colors.BLUE}Test Summary{Colors.END}")
    print(f"{Colors.BLUE}{'='*60}{Colors.END}")
    print(f"Tests run:     {TESTS_RUN}")
    print(f"Tests passed:  {Colors.GREEN}{TESTS_PASSED}{Colors.END}")
    print(f"Tests failed:  {Colors.RED}{TESTS_FAILED}{Colors.END}")
    print(f"Tests skipped: {Colors.YELLOW}{TESTS_SKIPPED}{Colors.END}")

    if TESTS_FAILED == 0:
        print(f"\n{Colors.GREEN}✓ All tests passed!{Colors.END}\n")
        if TESTS_SKIPPED:
            print(
                f"{Colors.YELLOW}Note: {TESTS_SKIPPED} test(s) skipped "
                f"(run setup.py --claude-security to exercise install-state checks).{Colors.END}\n"
            )
        return 0
    else:
        print(f"\n{Colors.RED}✗ Some tests failed{Colors.END}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
