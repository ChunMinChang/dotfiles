import argparse
import fileinput
import glob
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

# On Windows the default stdout/stderr encoding is cp1252, which cannot
# encode the unicode glyphs we use in status output (->, check, cross).
# Reconfigure to utf-8 so prints work uniformly across cmd, PowerShell,
# Git Bash, and subprocess-captured runs.
if platform.system() == "Windows":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            pass


def load_jsonc(path):
    """Load a JSON file that may contain // line comments and trailing commas."""
    with open(path, "r", encoding="utf-8") as f:
        lines = f.readlines()
    stripped = []
    for line in lines:
        s = line.lstrip()
        if s.startswith("//"):
            continue
        stripped.append(line)
    text = "".join(stripped)
    # Remove trailing commas before } or ]
    text = re.sub(r",\s*([\]}])", r"\1", text)
    return json.loads(text)


# Platform helpers
# ------------------------------------------------------------------------------


def is_windows():
    return platform.system() == "Windows"


def is_macos():
    return platform.system() == "Darwin"


def is_linux():
    return platform.system() == "Linux"


def get_home_dir():
    """Return the current user's home directory across platforms.

    On macOS/Linux this is $HOME. On Windows os.path.expanduser falls
    back to %USERPROFILE% when HOME is unset (cmd / PowerShell). Under
    Git Bash / MSYS2, $HOME is set as a POSIX path; we normalize it to
    Windows native form so os.symlink etc. accept it.
    """
    return normalize_path(os.path.expanduser("~"))


def normalize_path(path):
    """Normalize an MSYS/Cygwin POSIX path to a Windows native path.

    On Windows, paths sourced from bash (config.sh, $HOME under MSYS,
    etc.) come back as ``/c/Users/foo`` — Python's ``os.symlink`` and
    friends interpret that as ``C:\\c\\Users\\foo``, which doesn't
    exist. Convert to ``C:\\Users\\foo``. No-ops on macOS/Linux and
    on already-native Windows paths.
    """
    if not is_windows() or not path:
        return path
    # /cygdrive/c/... -> C:\...
    m = re.match(r"^/cygdrive/([a-zA-Z])(/.*)?$", path)
    if m:
        drive = m.group(1).upper()
        rest = (m.group(2) or "").replace("/", "\\")
        return f"{drive}:{rest}" if rest else f"{drive}:\\"
    # /c/... -> C:\... (MSYS / Git Bash convention)
    m = re.match(r"^/([a-zA-Z])(/.*)?$", path)
    if m:
        drive = m.group(1).upper()
        rest = (m.group(2) or "").replace("/", "\\")
        return f"{drive}:{rest}" if rest else f"{drive}:\\"
    return path


# Global variables
# ------------------------------------------------------------------------------

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
HOME_DIR = get_home_dir()
VERBOSE = False  # Set to True with -v/--verbose flag
DRY_RUN = False  # Set to True with --dry-run flag

# Cached result of can_create_symlinks() so the Dev Mode prompt only
# fires once per setup.py run (e.g. --all).
_SYMLINK_CHECK_DONE = None

# Follow-up steps the user must do by hand after setup finishes. Steps that
# skip something non-fatal (e.g. a missing ~/.mozbuild) append here and
# show_setup_summary() prints them last, where they won't scroll away.
POST_SETUP_REMINDERS = []


def add_reminder(text):
    """Queue a follow-up for the end-of-run summary (duplicates collapse, so
    several steps skipped for one root cause, like a missing cargo, yield one
    reminder)."""
    if text not in POST_SETUP_REMINDERS:
        POST_SETUP_REMINDERS.append(text)

# Configuration paths loaded from config.sh
CONFIG = None  # Lazy-loaded config dictionary


# Note: Python print functions kept separate from shell utils.sh
# (Python can't source bash scripts - different language ecosystems)
# Shell scripts use Print* functions from utils.sh
class colors:
    HEADER = "\033[94m"  # Blue
    HINT = "\033[46m"  # Background Cyan
    OK = "\033[92m"  # Green
    WARNING = "\033[93m"  # Yellow
    FAIL = "\033[91m"  # Red
    BOLD = "\033[1m"
    UNDERLINE = "\033[4m"
    END = "\033[0m"


# Utils
# ------------------------------------------------------------------------------


def load_config():
    """Load configuration from config.sh.

    Returns a dictionary with all DOTFILES_* configuration variables.
    Falls back to default hardcoded values if config.sh cannot be loaded.
    """
    config_path = os.path.join(BASE_DIR, "config.sh")

    # Default fallback values (same as previous hardcoded values)
    defaults = {
        "DOTFILES_MOZBUILD_DIR": os.path.join(HOME_DIR, ".mozbuild"),
        "DOTFILES_LOCAL_BIN_DIR": os.path.join(HOME_DIR, ".local", "bin"),
        "DOTFILES_CARGO_DIR": os.path.join(HOME_DIR, ".cargo"),
        "DOTFILES_TRASH_DIR_LINUX": os.path.join(
            HOME_DIR, ".local", "share", "Trash", "files"
        ),
        "DOTFILES_TRASH_DIR_DARWIN": os.path.join(HOME_DIR, ".Trash"),
        "DOTFILES_TRASH_DIR_WINDOWS": os.path.join(HOME_DIR, ".Trash"),
        "DOTFILES_MACHRC_PATH": os.path.join(HOME_DIR, ".mozbuild", "machrc"),
        "DOTFILES_CARGO_ENV_PATH": os.path.join(HOME_DIR, ".cargo", "env"),
    }

    # Try to load from config.sh
    if not os.path.exists(config_path):
        print_verbose("config.sh not found, using default values")
        return defaults

    try:
        # Source config.sh and export all DOTFILES_* variables
        cmd = f'source "{config_path}" && env | grep "^DOTFILES_"'
        result = subprocess.run(
            ["bash", "-c", cmd], capture_output=True, text=True, timeout=5
        )

        if result.returncode != 0:
            print_verbose("Failed to source config.sh, using defaults")
            return defaults

        # Parse the output to extract config values. config.sh is
        # sourced via bash, so under MSYS/Git Bash on Windows the paths
        # come back POSIX-style (/c/Users/...). Normalize so the rest
        # of setup.py can hand them to os.symlink / open / etc.
        config = defaults.copy()
        for line in result.stdout.strip().split("\n"):
            if "=" in line:
                key, value = line.split("=", 1)
                config[key] = normalize_path(value)

        print_verbose("Config loaded from config.sh")
        return config

    except (subprocess.TimeoutExpired, Exception) as e:
        print_verbose("Error loading config.sh: {}".format(e))
        return defaults


def get_config():
    """Get the configuration dictionary (lazy load)."""
    global CONFIG
    if CONFIG is None:
        CONFIG = load_config()
    return CONFIG


# Change Tracking & Rollback
# ------------------------------------------------------------------------------


class ChangeTracker:
    """Tracks all changes made during setup for potential rollback."""

    def __init__(self):
        self.changes = []  # List of change records in chronological order

    def record_symlink_created(self, target, source, old_target=None):
        """Record that a symlink was created.

        Args:
            target: Path where symlink was created
            source: What the symlink points to
            old_target: If replacing existing symlink, what it pointed to before
        """
        self.changes.append(
            {
                "type": "symlink",
                "target": target,
                "source": source,
                "old_target": old_target,
            }
        )
        print_verbose("ChangeTracker: Recorded symlink {} -> {}".format(target, source))

    def record_lines_appended(self, file_path, lines):
        """Record that lines were appended to a file.

        Args:
            file_path: Path to file that was modified
            lines: List of lines that were appended
        """
        self.changes.append({"type": "append", "file": file_path, "lines": lines})
        print_verbose(
            "ChangeTracker: Recorded {} line(s) appended to {}".format(
                len(lines), file_path
            )
        )

    def record_git_config(self, key, value):
        """Record that a git config was set.

        Args:
            key: Git config key that was set
            value: Value that was set
        """
        self.changes.append({"type": "git_config", "key": key, "value": value})
        print_verbose("ChangeTracker: Recorded git config {} = {}".format(key, value))

    def has_changes(self):
        """Return True if any changes have been recorded."""
        return len(self.changes) > 0

    def get_change_count(self):
        """Return the number of changes recorded."""
        return len(self.changes)


def rollback_changes(tracker):
    """Rollback all changes tracked by the ChangeTracker.

    Changes are undone in reverse order (LIFO).

    Args:
        tracker: ChangeTracker instance with recorded changes

    Returns:
        True if rollback succeeded, False if any errors occurred
    """
    if not tracker.has_changes():
        print("No changes to rollback.")
        return True

    print_title("Rolling Back Changes")
    print("Undoing {} change(s)...".format(tracker.get_change_count()))

    errors = []
    # Process changes in reverse order (undo most recent first)
    for change in reversed(tracker.changes):
        try:
            if change["type"] == "symlink":
                target = change["target"]
                old_target = change.get("old_target")

                if os.path.islink(target):
                    print("Removing symlink: {}".format(target))
                    os.unlink(target)

                    # If we replaced an existing symlink, restore it
                    if old_target:
                        print(
                            "Restoring previous symlink: {} -> {}".format(
                                target, old_target
                            )
                        )
                        os.symlink(old_target, target)
                elif os.path.exists(target):
                    print_warning("Not removing {} (not a symlink)".format(target))
                else:
                    print_verbose("Symlink {} already removed".format(target))

            elif change["type"] == "append":
                file_path = change["file"]
                lines = change["lines"]

                if not os.path.exists(file_path):
                    print_verbose("File {} does not exist, skipping".format(file_path))
                    continue

                print("Removing {} line(s) from {}".format(len(lines), file_path))

                # Read all lines
                with open(file_path, "r") as f:
                    all_lines = f.readlines()

                # Remove the appended lines
                lines_to_remove = set(line.rstrip("\n") for line in lines)
                filtered_lines = [
                    line
                    for line in all_lines
                    if line.rstrip("\n") not in lines_to_remove
                ]

                # Write back filtered content. newline="\n" prevents
                # Windows text-mode from rewriting \n -> \r\n, which
                # would silently flip the whole file to CRLF on every
                # rollback.
                with open(file_path, "w", encoding="utf-8", newline="\n") as f:
                    f.writelines(filtered_lines)

            elif change["type"] == "git_config":
                key = change["key"]
                print("Removing git config: {}".format(key))

                # Remove the git config setting
                result = subprocess.run(
                    ["git", "config", "--global", "--unset", key],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )

                if result.returncode != 0:
                    # Non-zero could mean already unset, which is fine
                    print_verbose(
                        "git config unset returned {}".format(result.returncode)
                    )

        except Exception as e:
            error_msg = "Error rolling back {}: {}".format(change["type"], e)
            print_error(error_msg)
            errors.append(error_msg)

    if errors:
        print_error("Rollback completed with {} error(s)".format(len(errors)))
        return False
    else:
        print("Rollback completed successfully")
        return True


def can_create_symlinks(probe_dir=None):
    """Probe whether the current process can create symlinks.

    Returns True on macOS/Linux. On Windows, attempts os.symlink in a
    temp directory and returns False on OSError (WinError 1314 when
    Developer Mode is off and the process is unelevated).

    ``probe_dir`` lets callers run the probe on a specific volume
    (e.g. the target firefox repo) instead of the system temp drive,
    since symlink privilege can differ by volume/ACL. When provided
    and writable, the temp probe files are created inside it.
    """
    if not is_windows():
        return True
    parent = probe_dir if probe_dir and os.path.isdir(probe_dir) else None
    try:
        tmpdir = tempfile.mkdtemp(dir=parent)
    except OSError:
        # Fall back to the system temp drive if probe_dir is unwritable.
        tmpdir = tempfile.mkdtemp()
    try:
        target = os.path.join(tmpdir, "t")
        link_path = os.path.join(tmpdir, "l")
        with open(target, "w") as f:
            f.write("")
        try:
            os.symlink(target, link_path)
            return True
        except OSError:
            return False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def is_windows_elevated():
    """Return True iff this process holds the Windows admin token.

    Used to recognize the case where ``os.symlink`` only succeeds
    because setup.py is running elevated, not because Developer Mode
    is enabled — i.e. the committed branch will fail to re-materialize
    symlinks in any non-elevated shell.
    """
    if not is_windows():
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_windows_dev_mode_enabled():
    """Return True iff Windows Developer Mode is enabled for this user.

    Reads ``HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion
    \\AppModelUnlock\\AllowDevelopmentWithoutDevLicense``. Any
    registry error (missing key, denied access, non-Windows) returns
    False — callers must treat this as a hint, not an authoritative
    capability check (use ``can_create_symlinks()`` for that).
    """
    if not is_windows():
        return False
    try:
        import winreg
    except ImportError:
        return False
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "AllowDevelopmentWithoutDevLicense")
            return int(value) == 1
    except (OSError, ValueError):
        return False


def ensure_symlink_capability():
    """Block symlink-creating operations on Windows when Dev Mode is off.

    Returns True if symlinks work (now or after the user enabled them),
    False if the user declined. Result is cached so the prompt only
    fires once per setup.py run.
    """
    global _SYMLINK_CHECK_DONE
    if _SYMLINK_CHECK_DONE is not None:
        return _SYMLINK_CHECK_DONE

    if can_create_symlinks():
        _SYMLINK_CHECK_DONE = True
        return True

    print_warning("Symlinks are not available on this Windows install.")
    print_hint(
        "To enable: Settings -> System -> For developers -> "
        "turn on 'Developer Mode'. Alternatively run this script as "
        "Administrator. Symlinks let dotfile changes propagate "
        "without re-running setup."
    )
    while True:
        try:
            response = (
                input("Have you enabled Developer Mode? [y/N/abort]: ").strip().lower()
            )
        except (EOFError, KeyboardInterrupt):
            print()
            _SYMLINK_CHECK_DONE = False
            return False

        if response in ("", "n", "no", "abort"):
            _SYMLINK_CHECK_DONE = False
            return False
        if response in ("y", "yes"):
            if can_create_symlinks():
                _SYMLINK_CHECK_DONE = True
                return True
            print_warning(
                "Still cannot create symlinks. You may need to "
                "restart your terminal after enabling Developer Mode."
            )


# Symbolically link source to target
def link(source, target, tracker=None, missing_parent_hint=None):
    """Symlink ``target`` -> ``source``.

    Returns True on success, False on failure, and None when skipped because
    the target's parent directory doesn't exist (typically a directory some
    other tool creates, like ~/.mozbuild). That case warns, records a
    reminder for the end-of-run summary and lets setup continue; we don't
    create the directory ourselves. ``missing_parent_hint`` says what the
    user should do about it; callers that own the directory should create
    it before calling.
    """
    print_verbose("link() called: source={}, target={}".format(source, target))

    # Validate source exists before creating symlink
    print_verbose("Checking if source exists: {}".format(source))
    if not os.path.exists(source):
        print_error("Cannot create symlink: source does not exist")
        print_error("Source: {}".format(source))
        print_verbose("link() returning: False (source does not exist)")
        return False

    print_verbose("Source exists: True")

    parent = os.path.dirname(target)
    if not os.path.isdir(parent):
        print_warning(
            "{} does not exist; skipping link {}".format(parent, target)
        )
        add_reminder(
            "{} was not linked because {} does not exist. {}".format(
                target,
                parent,
                missing_parent_hint
                or "Create it, then re-run setup.py for this step.",
            )
        )
        print_verbose("link() returning: None (target parent missing)")
        return None

    print_verbose("Checking if target is a symlink: {}".format(target))

    old_target = None
    if os.path.islink(target):
        print_verbose("Target is a symlink, unlinking")
        # Record what the old symlink pointed to
        old_target = os.readlink(target)

        if DRY_RUN:
            print_dry_run("Would unlink {}".format(target))
        else:
            print("unlink {}".format(target))
            os.unlink(target)
    else:
        print_verbose("Target is not a symlink or does not exist")

    if DRY_RUN:
        print_dry_run("Would link {} to {}".format(source, target))
    else:
        print("link {} to {}".format(source, target))
        os.symlink(source, target)
        print_verbose("Symlink created successfully")

    # Record the change if tracker provided (even in dry-run for preview)
    if tracker and not DRY_RUN:
        tracker.record_symlink_created(target, source, old_target)

    print_verbose("link() returning: True")
    return True


# Check if `name` exists
def is_tool(name):
    cmd = "where" if is_windows() else "which"
    try:
        r = subprocess.check_output([cmd, name], stderr=subprocess.DEVNULL)
        print("{} is found in {}".format(name, r.decode("utf-8")))
        return True
    except subprocess.CalledProcessError:
        # Command not found (expected when tool is not installed)
        return False
    except FileNotFoundError:
        # which/where command itself not found
        print_warning('Command finder "{}" is not available on this system'.format(cmd))
        return False
    except Exception as e:
        # Unexpected error - log it for debugging
        print_warning("Error checking for {}: {}".format(name, str(e)))
        return False


def _node_major_version():
    """Return Node.js major version as int, or None if node is unavailable."""
    try:
        out = subprocess.check_output(
            ["node", "--version"], stderr=subprocess.DEVNULL, text=True
        ).strip()
        # Output like "v18.19.1"
        return int(out.lstrip("v").split(".")[0])
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError):
        return None


def _augment_path_for_windows_tools():
    """Prepend pip3 --user and npm -g bin dirs to this process's PATH.

    Mirrors what dot.settings_windows adds at shell startup, so that
    `where`/`which` from inside setup.py finds freshly-installed
    tools even when the parent shell hasn't sourced the updated
    dotfiles config yet (typical on re-runs from the same terminal
    session). Keep the directory list in sync with the PATH block in
    dot.settings_windows.

    Idempotent and a no-op on macOS/Linux.
    """
    if not is_windows():
        return
    home = get_home_dir()
    dirs_to_add = []
    # pip3 --user: ~/AppData/Roaming/Python/PythonXX/Scripts
    for scripts_dir in glob.glob(
        os.path.join(home, "AppData", "Roaming", "Python", "Python*", "Scripts")
    ):
        if os.path.isdir(scripts_dir):
            dirs_to_add.append(scripts_dir)
    # npm -g: ~/AppData/Roaming/npm (prefix of a *system* Node install)
    npm_dir = os.path.join(home, "AppData", "Roaming", "npm")
    if os.path.isdir(npm_dir):
        dirs_to_add.append(npm_dir)
    # npm -g with our explicit --prefix (see _npm_global_prefix): on Windows
    # npm drops the shims directly in the prefix dir, not prefix/bin.
    own_npm_dir = _npm_global_bin_dir()
    if os.path.isdir(own_npm_dir):
        dirs_to_add.append(own_npm_dir)

    existing = os.environ.get("PATH", "")
    existing_parts = existing.split(os.pathsep) if existing else []
    new_parts = [d for d in dirs_to_add if d not in existing_parts]
    if new_parts:
        os.environ["PATH"] = os.pathsep.join(new_parts + existing_parts)


def _mozbuild_state_dir():
    """Return mach's state dir: $MOZBUILD_STATE_PATH if set, else ~/.mozbuild.

    Mirrors how mach/mozboot resolve it. Honoring the env var matters for
    the same reason it did for $CARGO_HOME: a machine that relocates the
    state dir would otherwise look empty to us.
    """
    return os.environ.get("MOZBUILD_STATE_PATH") or os.path.join(
        get_home_dir(), ".mozbuild"
    )


def _mozbuild_node_dir():
    """Return the Node install ``./mach bootstrap`` provides, or None.

    Bootstrap unpacks a Node toolchain into <state dir>/node on every
    platform. We *read* node/npm from there and never write into it --
    see _npm_global_prefix() for where our own installs go instead.
    """
    node_dir = os.path.join(_mozbuild_state_dir(), "node")
    return node_dir if os.path.isdir(node_dir) else None


def _augment_path_with_mozbuild_node():
    """Append bootstrap's Node dir to this process's PATH if it exists.

    Appended, never prepended: a real Node install on PATH must always
    outrank the one mach bootstrap happens to pin. Cross-platform, unlike
    _augment_path_for_windows_tools(). Mirrors the PATH block in
    dot.bashrc; keep the two in sync.

    Idempotent.
    """
    node_dir = _mozbuild_node_dir()
    if node_dir is None:
        return
    # macOS/Linux tarballs keep node and npm in node/bin; Windows puts them
    # in node/ itself. Add whichever exist.
    _append_to_path(os.path.join(node_dir, "bin"), must_exist=True)
    _append_to_path(node_dir)


def _append_to_path(directory, must_exist=False):
    """Append ``directory`` to this process's PATH unless already there."""
    if must_exist and not os.path.isdir(directory):
        return
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if directory not in parts:
        os.environ["PATH"] = os.pathsep.join(parts + [directory])


def _augment_path_with_cargo_bin():
    """Append cargo's bin dir to this process's PATH if it exists.

    ``~/.cargo/bin`` only reaches PATH once ~/.cargo/env is sourced, which
    the shell running setup.py may not have done -- so an installed cargo
    looked missing and every cargo step was skipped. Appended, so a cargo
    already on PATH wins. Idempotent.
    """
    _append_to_path(_cargo_bin_dir(), must_exist=True)


def _npm_executable():
    """Resolve npm's launcher for subprocess use.

    Passing a bare "npm" to subprocess.run() raises FileNotFoundError on
    Windows: npm ships as npm.cmd plus an extensionless shell script, and
    CreateProcess can only run the former. `where npm` finds the script, so
    is_tool("npm") succeeds while the actual call fails -- which stayed
    hidden only while npm was never on PATH here. shutil.which honors
    PATHEXT and returns the .cmd.

    Falls back to "npm" so callers still get a sensible argv (and the
    existing FileNotFoundError handling) when npm is absent.
    """
    return shutil.which("npm") or "npm"


def _npm_global_prefix():
    """Return the --prefix to hand every ``npm install -g`` we run.

    Never the default prefix: when npm comes from ``./mach bootstrap``
    that resolves to <state dir>/node, so a global install would scatter
    our shims and node_modules through Mozilla's managed toolchain. An
    explicit prefix keeps our writes entirely inside $HOME/.local, and
    means a bootstrap Node update can't take our packages with it.
    """
    local = os.path.join(get_home_dir(), ".local")
    # Windows npm puts shims directly in <prefix>; POSIX uses <prefix>/bin,
    # and ~/.local/bin is already on PATH via dot.bashrc.
    return os.path.join(local, "npm") if is_windows() else local


def _npm_global_bin_dir():
    """Return the directory _npm_global_prefix() actually drops binaries in."""
    prefix = _npm_global_prefix()
    return prefix if is_windows() else os.path.join(prefix, "bin")


_augment_path_for_windows_tools()
_augment_path_with_mozbuild_node()


def append_to_next_line_after(name, pattern, value=""):
    file = fileinput.input(name, inplace=True)
    for line in file:
        replacement = line + ("\n" if "\n" not in line else "") + value
        line = re.sub(pattern, replacement, line)
        sys.stdout.write(line)
    file.close()


def _bashify_path(path):
    """Convert a Windows-native path to a form bash can parse safely.

    Bash on Windows (Git Bash / MSYS) accepts forward-slash paths and
    treats backslashes as escape characters even inside ``[ -r ... ]``
    tests when the argument is unquoted. So C:\\Users\\foo\\bar gets
    chewed to C:Usersfoobar and the test fails. Convert to forward
    slashes (and we'll wrap the result in double quotes at the call
    site for good measure).
    """
    if is_windows():
        return path.replace("\\", "/")
    return path


def bash_export_command(path):
    return f'export PATH="{_bashify_path(path)}:$PATH"'


def bash_load_command(path):
    p = _bashify_path(path)
    return f'[ -r "{p}" ] && . "{p}"'


def append_nonexistent_lines_to_file(file, lines, tracker=None):
    """
    Append lines to a file if they don't already exist.

    Uses line-by-line comparison (not substring matching) to avoid false positives.
    Ensures file ends with newline before appending.
    Validates file is writable before attempting operations.

    Args:
        file: Path to the file to modify
        lines: List of lines to append (without trailing newlines)
        tracker: Optional ChangeTracker to record changes

    Returns:
        True if all operations successful, False otherwise
    """
    # Validate file exists
    if not os.path.exists(file):
        print_error("File does not exist: {}".format(file))
        return False

    # Validate file is writable
    if not os.access(file, os.W_OK):
        print_error("File is not writable: {}".format(file))
        return False

    try:
        # Read existing lines
        with open(file, "r") as f:
            existing_lines = [line.rstrip("\n") for line in f]

        # Check if file ends with newline
        needs_newline = False
        if existing_lines and len(existing_lines) > 0:
            with open(file, "rb") as f:
                f.seek(-1, os.SEEK_END)
                last_char = f.read(1)
                needs_newline = last_char != b"\n"

        # Determine which lines to append
        lines_to_append = []
        for line in lines:
            if line in existing_lines:
                print_warning("{} is already in {}".format(line, file))
            else:
                lines_to_append.append(line)

        # Append new lines
        if lines_to_append:
            if DRY_RUN:
                if needs_newline:
                    print_dry_run("Would add newline at end of {}".format(file))
                for line in lines_to_append:
                    print_dry_run("Would append into {}: {}".format(file, line))
            else:
                with open(file, "a") as f:
                    # Add newline to last line if needed
                    if needs_newline:
                        f.write("\n")

                    for line in lines_to_append:
                        f.write(line + "\n")
                        print("{} is appended into {}".format(line, file))

                # Record the change if tracker provided
                if tracker:
                    tracker.record_lines_appended(file, lines_to_append)

        return True

    except IOError as e:
        print_error("Failed to modify {}: {}".format(file, str(e)))
        return False
    except Exception as e:
        print_error("Unexpected error modifying {}: {}".format(file, str(e)))
        return False


DOTFILES_GITIGNORE_HEADER = "# Added by dotfiles setup (agent project settings)"
LEGACY_DOTFILES_GITIGNORE_HEADERS = {
    "# Added by dotfiles setup (Claude Code settings)",
}


def _split_gitignore_sections(lines):
    """
    Partition .gitignore lines into (before_header, header_line, our_entries, after).

    ``our_entries`` is the contiguous block of non-empty lines that follow the
    dotfiles header (stops at the first blank line or next ``#`` comment).
    If the header is absent, everything goes in ``before_header`` and the
    remaining slots are empty.
    """
    before = []
    header = None
    ours = []
    after = []

    i = 0
    # Phase 1: before the header
    while i < len(lines):
        line = lines[i].rstrip("\n")
        if (
            line == DOTFILES_GITIGNORE_HEADER
            or line in LEGACY_DOTFILES_GITIGNORE_HEADERS
        ):
            header = lines[i]
            i += 1
            break
        before.append(lines[i])
        i += 1
    else:
        return before, header, ours, after

    # Phase 2: our entries — contiguous non-blank, non-comment lines
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            break
        ours.append(lines[i])
        i += 1

    # Phase 3: everything else
    after = lines[i:]
    return before, header, ours, after


def _rewrite_our_section(gitignore_path, new_entries):
    """Write ``new_entries`` (sorted, deduped) under the dotfiles header."""
    lines = []
    if os.path.exists(gitignore_path):
        with open(gitignore_path, "r") as f:
            lines = f.readlines()

    before, header, _ours, after = _split_gitignore_sections(lines)

    sorted_entries = sorted(set(new_entries))

    out = []
    out.extend(before)
    if sorted_entries:
        if out and not out[-1].endswith("\n"):
            out[-1] = out[-1] + "\n"
        # Blank line before our section for readability, unless file is empty.
        if out and out[-1].strip():
            out.append("\n")
        out.append(DOTFILES_GITIGNORE_HEADER + "\n")
        for entry in sorted_entries:
            out.append(entry + "\n")
    elif header is not None:
        # Section became empty — drop a trailing blank line we may have left.
        while out and out[-1].strip() == "":
            out.pop()
        if out:
            out.append("\n")

    # Preserve anything that followed our section.
    if after:
        if out and sorted_entries and not out[-1].endswith("\n"):
            out.append("\n")
        out.extend(after)

    # newline="\n" prevents Windows text-mode from rewriting \n ->
    # \r\n, which would flip the whole .gitignore to CRLF on every
    # rewrite — visible as a giant diff in repos like firefox that
    # declare .gitignore as -text in .gitattributes.
    with open(gitignore_path, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(out)


def _read_our_entries(gitignore_path):
    """Return the set of entries currently in our gitignore section."""
    if not os.path.exists(gitignore_path):
        return set()
    with open(gitignore_path, "r") as f:
        _, _, ours, _ = _split_gitignore_sections(f.readlines())
    return {line.strip() for line in ours if line.strip()}


def add_to_gitignore(repo_dir, entries, dry_run=False):
    """
    Add entries to our managed section of .gitignore, keeping it sorted.

    Args:
        repo_dir: Path to the git repository root
        entries: List of gitignore patterns to add
        dry_run: If True, only print what would be done

    Returns:
        List of entries that were added (or would be added in dry-run)
    """
    gitignore_path = os.path.join(repo_dir, ".gitignore")
    added = []

    our_entries_ordered = []
    if os.path.exists(gitignore_path):
        with open(gitignore_path, "r") as f:
            _, _, ours, _ = _split_gitignore_sections(f.readlines())
        our_entries_ordered = [line.strip() for line in ours if line.strip()]
    our_entries = set(our_entries_ordered)

    # Also treat entries that appear outside our section as "already ignored"
    # so we don't duplicate them.
    all_existing = set()
    if os.path.exists(gitignore_path):
        with open(gitignore_path, "r") as f:
            for line in f:
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    all_existing.add(stripped)

    entries_to_add = []
    already_ignored = []
    for entry in entries:
        if entry in our_entries or entry in all_existing:
            already_ignored.append(entry)
        else:
            entries_to_add.append(entry)

    if already_ignored:
        print("Already in .gitignore (no action needed):")
        for entry in already_ignored:
            print(f"  {entry}")

    # Always re-sort our section so entries stay alphabetical even on
    # idempotent re-runs or after branch switches that left the section stale.
    needs_resort = our_entries_ordered != sorted(our_entries_ordered)

    if not entries_to_add and not needs_resort:
        return added

    if dry_run:
        for entry in entries_to_add:
            print(f"  Would add to .gitignore: {entry}")
            added.append(entry)
        if needs_resort and not entries_to_add:
            print("  Would re-sort existing .gitignore section")
        return added

    merged = sorted(our_entries | set(entries_to_add))
    try:
        _rewrite_our_section(gitignore_path, merged)
        for entry in entries_to_add:
            print(f"Added to .gitignore: {entry}")
            added.append(entry)
        if needs_resort and not entries_to_add:
            print("Re-sorted existing .gitignore section")
    except IOError as e:
        print_error(f"Failed to update .gitignore: {e}")

    return added


def remove_from_gitignore(repo_dir, entries, dry_run=False):
    """Remove entries from our managed section of .gitignore (if present)."""
    gitignore_path = os.path.join(repo_dir, ".gitignore")
    if not os.path.exists(gitignore_path):
        return []

    our_entries = _read_our_entries(gitignore_path)
    entries_set = set(entries)
    to_remove = our_entries & entries_set
    if not to_remove:
        return []

    if dry_run:
        for entry in sorted(to_remove):
            print(f"  Would remove from .gitignore: {entry}")
        return sorted(to_remove)

    remaining = sorted(our_entries - to_remove)
    _rewrite_our_section(gitignore_path, remaining)
    for entry in sorted(to_remove):
        print(f"Removed from .gitignore: {entry}")
    return sorted(to_remove)


def print_installing_title(name, bold=False):
    print(
        colors.HEADER
        + "".join(
            [
                "\n",
                name,
                (
                    "\n=============================="
                    if bold
                    else "\n--------------------"
                ),
            ]
        )
        + colors.END
    )


# Python print functions (see note at line 15 for why separate from shell)
def print_hint(message):
    print(colors.HINT + message + colors.END + "\n")


def print_warning(message, remind=None):
    """Print a warning; ``remind`` also queues it for the final summary."""
    print(colors.WARNING + "WARNING: " + message + colors.END + "\n")
    if remind:
        add_reminder(remind)


def print_fail(message):
    print(colors.FAIL + "ERROR: " + message + colors.END + "\n")


# Alias for consistency
def print_error(message):
    print_fail(message)


def print_verbose(message):
    """Print verbose debugging information (only when VERBOSE=True)"""
    if VERBOSE:
        print(colors.HEADER + "[VERBOSE] " + colors.END + message)


def print_dry_run(message):
    """Print dry-run action (only when DRY_RUN=True)"""
    if DRY_RUN:
        print(colors.HINT + "[DRY-RUN]" + colors.END + " " + message)


def print_title(message):
    """Print a section title"""
    print("\n" + colors.HEADER + "=" * 50 + colors.END)
    print(colors.HEADER + message + colors.END)
    print(colors.HEADER + "=" * 50 + colors.END)


# Setup functions
# ------------------------------------------------------------------------------


# Link this dotfiles path to $HOME/.dotfiles
def dotfiles_link(tracker=None):
    print_installing_title("dotfile path")
    print_verbose("dotfiles_link() starting")
    if not ensure_symlink_capability():
        print_error("Symlink creation unavailable; skipping dotfile path link")
        return False
    result = link(BASE_DIR, os.path.join(HOME_DIR, ".dotfiles"), tracker)
    print_verbose("dotfiles_link() returning: {}".format(result))
    return result


# Link dot.* to ~/.*
def _migrate_legacy_bashrc_loaders(bashrc_path):
    """Rewrite old Windows-backslash loader lines to forward-slash form.

    Earlier versions of setup.py wrote loader lines like
        [ -r C:\\Users\\cchang\\dotfiles\\dot.bashrc ] && . C:\\Users\\...
    into ~/.bashrc. Bash on Windows treats backslashes as escape
    characters inside an unquoted [ -r ... ] test, so the path got
    chewed to ``C:Userscchangdotfilesdot.bashrc``, the test was
    always false, and dot.bashrc / aliases / etc. never loaded.

    Detect these legacy lines and rewrite them in place to the new
    quoted forward-slash form. No-op on macOS/Linux.
    """
    if not is_windows() or not os.path.exists(bashrc_path):
        return
    try:
        with open(bashrc_path, "r", encoding="utf-8") as f:
            content = f.read()
    except (IOError, UnicodeDecodeError):
        return

    pattern = re.compile(
        r"\[\s+-r\s+(?P<p1>[A-Za-z]:[^\s\]\"]+)\s+\]\s*&&\s*\.\s+(?P<p2>[A-Za-z]:[^\s\"]+)"
    )

    def fix(match):
        p1 = match.group("p1").replace("\\", "/")
        p2 = match.group("p2").replace("\\", "/")
        if p1 != p2:
            return match.group(0)
        return f'[ -r "{p1}" ] && . "{p1}"'

    new_content, count = pattern.subn(fix, content)
    if count == 0 or new_content == content:
        return
    if DRY_RUN:
        print_dry_run(
            "Would migrate {} legacy loader line(s) in {}".format(count, bashrc_path)
        )
        return
    with open(bashrc_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(new_content)
    print(
        "Migrated {} legacy loader line(s) in {} to forward-slash form".format(
            count, bashrc_path
        )
    )


def bash_link(tracker=None):
    print_installing_title("bash startup scripts")
    print_verbose("bash_link() starting")
    print_verbose("Platform: {}".format(platform.system()))

    if not ensure_symlink_capability():
        print_error("Symlink creation unavailable; skipping bash startup links")
        return False

    # Heal up any legacy backslash-formatted loader lines from older
    # setup.py runs before re-checking what to append, so we don't
    # leave broken duplicates around.
    _migrate_legacy_bashrc_loaders(os.path.join(HOME_DIR, ".bashrc"))

    platform_files = {
        "Darwin": ["dot.bashrc", "dot.zshrc", "dot.settings_darwin"],
        "Linux": ["dot.bashrc", "dot.settings_linux"],
        "Windows": ["dot.bashrc", "dot.settings_windows"],
    }

    if is_macos():
        v, _, _ = platform.mac_ver()
        version_parts = v.split(".")[:2]
        try:
            major = int(version_parts[0]) if version_parts else 0
            minor = int(version_parts[1]) if len(version_parts) > 1 else 0
        except (ValueError, IndexError):
            # If version parsing fails, assume modern macOS (use zshrc)
            major, minor = 11, 0

        platform_files["Darwin"].append(
            "dot.zshrc" if (major, minor) >= (10, 15) else "dot.bash_profile"
        )

    current_platform = platform.system()
    if current_platform not in platform_files:
        print_error("Unsupported platform: {}".format(current_platform))
        return False
    files = platform_files[current_platform]
    print_verbose("Files to process: {}".format(files))
    errors = []
    skipped = []

    for f in files:
        print_verbose("Processing file: {}".format(f))
        target = os.path.join(HOME_DIR, f[3:])  # Get name after dot
        src = os.path.join(BASE_DIR, f)
        if os.path.isfile(target):
            # Check if source exists before comparing
            if not os.path.exists(src):
                print_error("Source file does not exist: {}".format(src))
                print_error("Repository may be incomplete or corrupted")
                errors.append("Source file missing: {}".format(f))
                continue

            if os.path.samefile(src, target):
                print_warning("{} is already linked!".format(target))
                continue
            print_warning("{} already exists!".format(target))
            if f == "dot.bashrc" or f == "dot.zshrc":
                print("Append a command to load {} in {}".format(src, target))
                result = append_nonexistent_lines_to_file(
                    target, [bash_load_command(src)], tracker
                )
                if not result:
                    errors.append("Failed to append to {}".format(target))
            else:
                # File exists but isn't bashrc/zshrc - provide guidance
                print("Options:")
                print("  1. Remove {} and re-run setup".format(target))
                print(
                    "  2. Manually replace with symlink: ln -sf {} {}".format(
                        src, target
                    )
                )
                print("  3. Keep existing file (skip)")
                skipped.append(f)
        else:
            # Special case: bashrc/zshrc should be real files that source templates
            # This allows machine-specific customization (e.g., by mozilla_init)
            if f == "dot.bashrc" or f == "dot.zshrc":
                print("Creating {} with source command to load {}".format(target, src))
                try:
                    if DRY_RUN:
                        print_dry_run(
                            "Would create {} with source command".format(target)
                        )
                    else:
                        with open(target, "w", encoding="utf-8", newline="\n") as tf:
                            tf.write(bash_load_command(src) + "\n")
                        print("{} created".format(target))
                except IOError as e:
                    print_error("Failed to create {}: {}".format(target, str(e)))
                    errors.append("Failed to create {}".format(f))
            else:
                # For all other files (settings_*), create symlinks as usual
                result = link(src, target, tracker)
                if result is False:
                    errors.append("Failed to link {}".format(f))

    # Return True only if no errors (skipped files are user choice, not errors)
    success = len(errors) == 0
    print_verbose(
        "bash_link() completed: errors={}, skipped={}".format(len(errors), len(skipped))
    )
    print_verbose("bash_link() returning: {}".format(success))
    return success


# Include git/config from ~/.giconfig
def git_init(tracker=None):
    print_installing_title("git settings")
    if not is_tool("git"):
        print_fail("Please install git first!")
        return False

    git_config = os.path.join(HOME_DIR, ".gitconfig")
    if not os.path.isfile(git_config):
        print_warning(
            "{} does not exist! Create a new one with default settings!".format(
                git_config
            )
        )
        # Set global user name and email
        subprocess.call(["git", "config", "--global", "user.name", "Chun-Min Chang"])
        subprocess.call(
            ["git", "config", "--global", "user.email", "chun.m.chang@gmail.com"]
        )

    # Include git config here in global gitconfig file
    path = os.path.join(BASE_DIR, "git", "config")
    if not os.path.exists(path):
        print_error("Git config file not found: {}".format(path))
        print_error("Cannot configure git include.path")
        return False

    if DRY_RUN:
        print_dry_run("Would run: git config --global include.path {}".format(path))
    else:
        subprocess.call(["git", "config", "--global", "include.path", path])

        # Record the git config change
        if tracker:
            tracker.record_git_config("include.path", path)

    # Show the current file if it exists:
    if os.path.exists(git_config):
        with open(git_config, "r") as f:
            content = f.read()
            print_hint("{}:".format(git_config))
            print(content)
            f.close()
    else:
        print_warning("Git config file not found: {}".format(git_config))
        print_warning("Git configuration may not be complete")

    git_restack_link(tracker)
    return True


def git_restack_link(tracker=None):
    """Expose git/restack.py as `git restack` via ~/.local/bin/git-restack.

    git runs any `git-<name>` on PATH as `git <name>`. A missing symlink
    capability only costs this convenience, so it never fails git_init().
    """
    source = os.path.join(BASE_DIR, "git", "restack.py")
    target = os.path.join(get_config()["DOTFILES_LOCAL_BIN_DIR"], "git-restack")
    if DRY_RUN:
        print_dry_run("Would link {} to {}".format(source, target))
        return True
    if not ensure_symlink_capability():
        print_warning(
            "Symlinks unavailable; skipping git-restack (run {} directly)".format(
                source
            )
        )
        return None
    os.makedirs(os.path.dirname(target), exist_ok=True)
    os.chmod(source, 0o755)
    return link(source, target, tracker)


# mozilla stuff
# ---------------------------------------


def _refresh_path_after_bootstrap():
    """Make what ``./mach bootstrap`` just installed visible to this process.

    setup.py extends PATH once at import, before bootstrap has run, so the
    Node it unpacks and the ~/.cargo/bin it fills would otherwise stay
    invisible to every later step. Appended, never prepended, like
    _augment_path_with_mozbuild_node().
    """
    _augment_path_with_mozbuild_node()
    _augment_path_with_cargo_bin()


def mach_bootstrap_init(firefox_dir, tracker=None):
    """Run ``./mach bootstrap`` in a Firefox checkout (opt-in, --mach-bootstrap).

    Bootstrap is what creates ~/.mozbuild, unpacks Node and installs the
    agentic CLI tools, so it must run before the steps that need them. It is
    interactive and slow, which is why it only runs when asked for.

    ``firefox_dir`` is the checkout path, or "" to prompt for it. Returns
    True on success, False if bootstrap failed, None if skipped (bad path,
    declined, dry run); skips queue a reminder instead of aborting setup.
    """
    print_installing_title("mach bootstrap")
    rerun = "re-run `python3 setup.py --mozilla --mach-bootstrap <path>`"

    if not firefox_dir:
        firefox_dir = get_user_input("Enter Firefox checkout path: ")
    firefox_dir = os.path.expanduser(firefox_dir) if firefox_dir else ""
    mach = os.path.join(firefox_dir, "mach") if firefox_dir else ""
    if not firefox_dir or not os.path.isfile(mach):
        print_warning(
            "Skipping mach bootstrap: no `mach` found in {!r}. Is that the "
            "right path to your Firefox checkout?".format(firefox_dir),
            remind="Check the Firefox checkout path ({!r} has no `mach`; clone "
            "Firefox first if needed), then {}.".format(firefox_dir, rerun),
        )
        return None

    cmd = [sys.executable, mach, "bootstrap"]
    if DRY_RUN:
        print_dry_run("Would run {} in {}".format(" ".join(cmd), firefox_dir))
        return None

    print_hint(
        "`./mach bootstrap` is interactive and can take a long time. Answer\n"
        'yes to "Will you be using agentic coding tools to work on Firefox?"\n'
        "so it installs searchfox-cli, socorro-cli, stmo-cli, treeherder-cli\n"
        "and webspec-index."
    )
    if not get_user_confirmation(
        "Run `mach bootstrap` in {} now? [y/N]: ".format(firefox_dir)
    ):
        print("Skipping mach bootstrap")
        add_reminder(
            "Run `./mach bootstrap` in {}, then {}.".format(firefox_dir, rerun)
        )
        return None

    try:
        returncode = subprocess.run(cmd, cwd=firefox_dir).returncode
    except OSError as e:
        print_fail("Could not run mach bootstrap: {}".format(e))
        returncode = 1
    if returncode != 0:
        print_fail("mach bootstrap exited with status {}".format(returncode))
        add_reminder(
            "`mach bootstrap` failed in {}; fix it and {}.".format(firefox_dir, rerun)
        )
        return False

    # Steps that follow depend on what bootstrap just provided.
    _refresh_path_after_bootstrap()
    return True


def mozilla_init(mozilla_arg, tracker=None, mach_bootstrap=None):
    """
    Initialize Mozilla development tools.

    Args:
        mozilla_arg: Value from --mozilla argument (None, [], or list of tools)
        tracker: Optional ChangeTracker to record changes
        mach_bootstrap: None to skip, else a Firefox checkout path ("" to
            prompt) in which to run ``./mach bootstrap`` before every other
            step, since they depend on what it creates.

    Returns:
        None if skipped, True if all succeeded, False if any failed
    """
    print_installing_title("mozilla settings", True)

    if mozilla_arg is None:
        print_warning("Skip installing mozilla toolkit")
        print_verbose("mozilla_arg is None, skipping Mozilla tools")
        return None  # None = skipped, not failure

    print_verbose("mozilla_arg: {}".format(mozilla_arg))

    funcs = {
        "firefox": firefox_init,
        "tools": tools_init,
        "rust": rust_init,
        "cli-tools": mozilla_cli_tools_init,
        "pernosco": pernosco_init,
    }

    # Only some steps create symlinks. The others just append a loader line
    # to .bashrc (tools, rust), shell out to cargo/npm (cli-tools), or write
    # a plain script (pernosco) — all fine without symlink capability. Gate
    # per step rather than up front, otherwise a Windows box with Developer
    # Mode off loses the whole Mozilla toolkit over a dependency four of the
    # five steps never touch.
    symlink_steps = {"firefox"}

    # Select which Mozilla tools to install
    if mozilla_arg:
        # User specified tools: filter to valid options only
        # Run in dependency order whatever order the user typed them in.
        options = [k for k in funcs if k in mozilla_arg]
        print_verbose("Selected Mozilla tools: {}".format(options))
    else:
        # No tools specified: install all
        options = list(funcs.keys())
        print_verbose("No tools specified, installing all: {}".format(options))

    all_succeeded = True
    if mach_bootstrap is not None:
        if mach_bootstrap_init(mach_bootstrap, tracker) is False:
            all_succeeded = False

    for k in options:
        # ensure_symlink_capability() caches, so this prompts at most once
        # per run no matter how many symlink steps are selected.
        if k in symlink_steps and not ensure_symlink_capability():
            print_error(
                "Symlink creation unavailable; skipping mozilla {} "
                "(other mozilla steps still run)".format(k)
            )
            all_succeeded = False
            continue
        result = funcs[k](tracker)
        # None = skipped (user choice), False = failed
        if result is False:
            all_succeeded = False

    return all_succeeded


def firefox_init(tracker=None):
    print_installing_title("firefox alias and machrc")
    config = get_config()
    machrc = config["DOTFILES_MACHRC_PATH"]
    if os.path.islink(machrc) or not os.path.exists(machrc):
        path = os.path.join(BASE_DIR, "mozilla", "firefox", "machrc")
        # ~/.mozbuild is created by `./mach bootstrap`, so on a fresh
        # machine it is absent; link() then warns and skips (None).
        if link(
            path,
            machrc,
            tracker,
            missing_parent_hint=(
                "Run `python3 setup.py --mozilla --mach-bootstrap <firefox dir>` "
                "(or `./mach bootstrap` yourself, then re-run `--mozilla firefox`)."
            ),
        ) is False:
            return False
    else:
        # Existing regular file (e.g. created by `./mach bootstrap`).
        # Don't overwrite — it likely has machine-specific settings the
        # user wants to keep (mach_telemetry opt-in, etc.).
        print_warning(
            "{} already exists; keeping it. ".format(machrc)
            + "Remove it manually and re-run --mozilla firefox if you "
            + "want the dotfiles version instead."
        )

    bashrc = os.path.join(HOME_DIR, ".bashrc")
    if not os.path.isfile(bashrc):
        print_fail("{} does not exist! Abort!".format(bashrc))
        return False

    path = os.path.join(BASE_DIR, "mozilla", "firefox", "alias.sh")
    result = append_nonexistent_lines_to_file(
        bashrc, [bash_load_command(path)], tracker
    )
    return result


def tools_init(tracker=None):
    print_installing_title("tools settings")

    bashrc = os.path.join(HOME_DIR, ".bashrc")
    if not os.path.isfile(bashrc):
        print_fail("{} does not exist! Abort!".format(bashrc))
        return False

    path = os.path.join(BASE_DIR, "mozilla", "firefox", "tools.sh")
    result = append_nonexistent_lines_to_file(
        bashrc, [bash_load_command(path)], tracker
    )
    return result


def rust_init(tracker=None):
    print_installing_title("rust settings")

    bashrc = os.path.join(HOME_DIR, ".bashrc")
    if not os.path.isfile(bashrc):
        print_fail("{} does not exist! Abort!".format(bashrc))
        return False

    config = get_config()
    cargo_env = config["DOTFILES_CARGO_ENV_PATH"]
    if not os.path.isfile(cargo_env):
        print_warning(
            "Skipping rust settings: {} does not exist. ".format(cargo_env)
            + "This is normal if cargo was installed without rustup "
            + "(e.g., via mozilla-build bootstrap). Run "
            + "`./mach bootstrap.py` under firefox if you need rustup.",
            remind="Run `./mach bootstrap` in your Firefox checkout if you "
            "need rustup/cargo, then re-run `python3 setup.py --mozilla rust`.",
        )
        return None  # Skipped, not failure

    result = append_nonexistent_lines_to_file(
        bashrc, [bash_load_command(cargo_env)], tracker
    )
    return result


def pernosco_init(tracker=None):
    """
    Initialize pernosco-submit script (optional).

    Asks user if they want to install pernosco-submit, and if so:
    - Asks for Mozilla email and secret key
    - Asks where to put the script
    - Creates the script with credentials filled in
    """
    print_installing_title("pernosco-submit (optional)")

    # Check platform - pernosco is Linux only
    if not is_linux():
        print_warning("pernosco-submit is Linux only, skipping")
        return None  # Skipped, not failure

    # Ask user if they want to install
    print("\nPernosco is a time-travel debugging service for Firefox.")
    print("If you don't use Pernosco, you can skip this.")

    if not get_user_confirmation(
        "Install pernosco-submit script? [y/N]: ", default_non_interactive=False
    ):
        print("Skipping pernosco-submit installation")
        return None  # Skipped, not failure

    # Ask for credentials
    print("\nPlease provide your Pernosco credentials:")

    mozilla_email = get_user_input("Mozilla email (e.g., user@mozilla.com): ", "")
    if not mozilla_email or not mozilla_email.endswith("@mozilla.com"):
        print_fail(
            "Email must end with @mozilla.com. Aborting pernosco-submit installation."
        )
        return False

    secret_key = get_user_input(
        "PERNOSCO_USER_SECRET_KEY (from Pernosco dashboard): ", ""
    )
    if not secret_key:
        print_fail("Empty secret key. Aborting pernosco-submit installation.")
        return False

    # Get configuration
    config = get_config()
    local_bin = config["DOTFILES_LOCAL_BIN_DIR"]

    # Ask where to install
    print("\nWhere would you like to install pernosco-submit?")
    print(f"  1. Local bin: {local_bin}")
    print("  2. Custom path")

    choice = get_user_input("Choose [1/2]: ", "1")

    if choice == "1":
        target_dir = local_bin
    elif choice == "2":
        target_dir = get_user_input("Enter custom directory path: ", local_bin)
        target_dir = os.path.expanduser(target_dir)
    else:
        target_dir = local_bin

    # Create directory if needed
    if not os.path.isdir(target_dir):
        if DRY_RUN:
            print_dry_run(f"Would create directory: {target_dir}")
        else:
            try:
                os.makedirs(target_dir, exist_ok=True)
                print(f"Created directory: {target_dir}")
                if tracker:
                    tracker.record_create(target_dir, "directory")
            except OSError as e:
                print_fail(f"Failed to create directory {target_dir}: {e}")
                return False

    # Read template
    template_path = os.path.join(
        BASE_DIR, "mozilla", "firefox", "pernosco-submit_template"
    )
    target_path = os.path.join(target_dir, "pernosco-submit")

    if not os.path.isfile(template_path):
        print_fail(f"Template not found: {template_path}")
        return False

    if os.path.exists(target_path):
        print_warning(f"{target_path} already exists!")
        if not get_user_confirmation(
            "Overwrite? [y/N]: ", default_non_interactive=False
        ):
            print("Skipping - keeping existing file")
            return None

    # Read template and fill in credentials
    try:
        with open(template_path, "r") as f:
            script_content = f.read()
    except IOError as e:
        print_fail(f"Failed to read template: {e}")
        return False

    # Replace placeholders with actual values
    script_content = script_content.replace("<user>@mozilla.com", mozilla_email)
    script_content = script_content.replace(
        "export PERNOSCO_USER_SECRET_KEY=",
        f"export PERNOSCO_USER_SECRET_KEY={secret_key}",
    )

    # Write the script
    if DRY_RUN:
        print_dry_run(f"Would create {target_path} with credentials")
        print_dry_run("Would make script executable")
    else:
        try:
            with open(target_path, "w", encoding="utf-8", newline="\n") as f:
                f.write(script_content)
            os.chmod(target_path, 0o755)
            print(f"Installed: {target_path}")
            if tracker:
                tracker.record_create(target_path, "file")
        except (IOError, OSError) as e:
            print_fail(f"Failed to install pernosco-submit: {e}")
            return False

    # Remind user to set PERNOSCO_BIN path
    print("")
    print_hint(
        "NOTE: Edit the script to set PERNOSCO_BIN to your pernosco-submit binary path:"
    )
    print(f"  {target_path}")

    return True


# Mozilla Rust CLI tools (cargo install)
# ---------------------------------------


def _resolve_msvc_env():
    """Return an env dict with MSVC build tools first on PATH, or None.

    The MSYS coreutils package ships ``/usr/bin/link.exe`` (a POSIX
    hardlink utility), which appears earlier on most Git Bash / mozilla-
    build PATHs than MSVC's ``link.exe`` (or MSVC isn't on PATH at all).
    rustc's *-pc-windows-msvc toolchain invokes ``link.exe`` for the
    final link step and silently picks up the wrong one, producing the
    cryptic ``link: extra operand '...rcgu.o'`` failure mid-cargo-install.

    Two ways to locate MSVC, tried in order:

      1. ``vswhere.exe`` from the Visual Studio Installer — the
         standard route for users who installed VS Build Tools
         themselves. We run ``vcvars64.bat`` in a child cmd and
         capture its environment.

      2. Mozilla-build's bundled overlay at ``~/.mozbuild/vs/``
         (populated by ``./mach bootstrap``). It ships a real
         ``link.exe``/``cl.exe`` under ``VC/Tools/MSVC/<ver>/bin/
         Hostx64/x64/`` plus the Windows SDK under ``Windows
         Kits/10/``, but its ``vcvars64.bat`` can't be used because
         the overlay omits ``vcvarsall.bat``. We construct the
         equivalent PATH/INCLUDE/LIB manually.

    Returns:
        dict suitable for ``subprocess.run(env=...)`` if MSVC was
        located, else None (caller should fall back to inherited env
        and warn the user).
    """
    if not is_windows():
        return None
    return _msvc_env_from_vswhere() or _msvc_env_from_mozbuild()


def _msvc_env_from_vswhere():
    """Locate VS via ``vswhere.exe`` and capture vcvars64.bat env.

    Returns env dict or None if VS isn't installed at the system level.
    """
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = os.path.join(
        program_files_x86, "Microsoft Visual Studio", "Installer", "vswhere.exe"
    )
    if not os.path.exists(vswhere):
        return None

    try:
        result = subprocess.run(
            [
                vswhere,
                "-latest",
                "-products",
                "*",
                "-requires",
                "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                "-property",
                "installationPath",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError):
        return None

    install_path = result.stdout.strip()
    if not install_path or not os.path.isdir(install_path):
        return None

    vcvars = os.path.join(install_path, "VC", "Auxiliary", "Build", "vcvars64.bat")
    if not os.path.exists(vcvars):
        return None

    # Source vcvars64.bat in a child cmd, then `set` to dump the env.
    # Redirect vcvars's own stdout to nul so only `set` output reaches us.
    try:
        result = subprocess.run(
            ["cmd", "/c", f'"{vcvars}" >nul && set'],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError):
        return None

    env = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            env[k] = v

    # Sanity check: the captured PATH should now have a path containing
    # "VC\Tools\MSVC". If not, vcvars didn't actually configure anything.
    path_lc = env.get("PATH", "").lower().replace("/", "\\")
    if "\\vc\\tools\\msvc\\" not in path_lc:
        return None
    return env


def _msvc_env_from_mozbuild():
    """Construct an MSVC build env from mozilla-build's bundled VS overlay.

    Manually replicates what ``vcvars64.bat`` would set: prepends MSVC's
    Hostx64/x64 bin (so its ``link.exe``/``cl.exe`` win over
    /usr/bin/link.exe) and sets INCLUDE/LIB to the MSVC + Windows SDK
    sub-dirs.

    Returns env dict or None if ``~/.mozbuild/vs/`` isn't present or is
    incomplete (no MSVC binaries / no Windows SDK).
    """
    vs_root = os.path.join(HOME_DIR, ".mozbuild", "vs")
    if not os.path.isdir(vs_root):
        return None

    # Pick the highest-versioned MSVC toolchain present.
    msvc_versions_root = os.path.join(vs_root, "VC", "Tools", "MSVC")
    if not os.path.isdir(msvc_versions_root):
        return None
    msvc_versions = sorted(os.listdir(msvc_versions_root))
    if not msvc_versions:
        return None
    msvc_dir = os.path.join(msvc_versions_root, msvc_versions[-1])
    msvc_bin = os.path.join(msvc_dir, "bin", "Hostx64", "x64")
    if not os.path.exists(os.path.join(msvc_bin, "link.exe")):
        return None

    # Pick the highest-versioned Windows SDK present (ucrt + um libs).
    sdk_root = os.path.join(vs_root, "Windows Kits", "10")
    sdk_lib_root = os.path.join(sdk_root, "Lib")
    if not os.path.isdir(sdk_lib_root):
        return None
    sdk_versions = sorted(os.listdir(sdk_lib_root))
    if not sdk_versions:
        return None
    sdk_ver = sdk_versions[-1]
    sdk_lib_x64_root = os.path.join(sdk_lib_root, sdk_ver)
    sdk_inc_root = os.path.join(sdk_root, "Include", sdk_ver)
    sdk_bin_x64 = os.path.join(sdk_root, "bin", sdk_ver, "x64")

    # Sanity-check the lib subtrees we'll point LIB at.
    if not all(
        os.path.isdir(p)
        for p in (
            os.path.join(sdk_lib_x64_root, "ucrt", "x64"),
            os.path.join(sdk_lib_x64_root, "um", "x64"),
        )
    ):
        return None

    env = os.environ.copy()
    path_extras = [msvc_bin]
    if os.path.isdir(sdk_bin_x64):
        path_extras.append(sdk_bin_x64)
    env["PATH"] = os.pathsep.join(path_extras + [env.get("PATH", "")])
    env["INCLUDE"] = os.pathsep.join(
        [
            os.path.join(msvc_dir, "include"),
            os.path.join(sdk_inc_root, "ucrt"),
            os.path.join(sdk_inc_root, "um"),
            os.path.join(sdk_inc_root, "shared"),
        ]
    )
    env["LIB"] = os.pathsep.join(
        [
            os.path.join(msvc_dir, "lib", "x64"),
            os.path.join(sdk_lib_x64_root, "ucrt", "x64"),
            os.path.join(sdk_lib_x64_root, "um", "x64"),
        ]
    )
    return env


# Mapping from transitive Rust sys-crate name to the OS packages required to
# compile it. Membership in this dict is what _probe_cargo_system_deps uses
# to translate a crate's dependency tree into a list of apt/brew packages to
# prompt for. Extend when a new cargo tool surfaces a new sys-crate.
RUST_SYS_DEP_MAP = {
    "openssl-sys": {
        "apt": ["libssl-dev", "pkg-config"],
        "brew": ["openssl@3", "pkg-config"],
    },
    "libdbus-sys": {
        "apt": ["libdbus-1-dev", "pkg-config"],
        "brew": ["dbus", "pkg-config"],
    },
    "aws-lc-sys": {
        "apt": ["cmake", "build-essential"],
        "brew": ["cmake"],
    },
    "ring": {
        "apt": ["clang", "build-essential"],
        "brew": [],
    },
    "libsecret-sys": {
        "apt": ["libsecret-1-dev", "pkg-config"],
        "brew": [],
    },
}


def _apt_pkg_installed(pkg):
    """Return True if apt package is installed, False if not, None if dpkg missing."""
    try:
        result = subprocess.run(["dpkg", "-s", pkg], capture_output=True, timeout=10)
        return result.returncode == 0
    except FileNotFoundError:
        return None
    except (subprocess.TimeoutExpired, Exception):
        return False


def _brew_pkg_installed(pkg):
    """Return True if brew formula is installed, False if not, None if brew missing."""
    try:
        result = subprocess.run(
            ["brew", "list", "--versions", pkg], capture_output=True, timeout=10
        )
        return result.returncode == 0
    except FileNotFoundError:
        return None
    except (subprocess.TimeoutExpired, Exception):
        return False


def _probe_cargo_system_deps(crate_name):
    """Return {'apt': [...], 'brew': [...]} of OS packages required to build crate.

    Runs ``cargo metadata`` against a throwaway Cargo.toml that depends on
    ``crate_name``, walks the transitive dependency tree, and intersects
    with RUST_SYS_DEP_MAP. Returns empty lists on probe failure so the
    caller can still attempt the install rather than block on probe errors.
    """
    empty = {"apt": [], "brew": []}
    if not is_tool("cargo"):
        return empty
    tmpdir = tempfile.mkdtemp(prefix="dotfiles-depprobe-")
    try:
        manifest = (
            "[package]\n"
            'name = "depprobe"\n'
            'version = "0.0.0"\n'
            'edition = "2021"\n'
            "\n"
            "[dependencies]\n"
            f'{crate_name} = "*"\n'
        )
        with open(os.path.join(tmpdir, "Cargo.toml"), "w", encoding="utf-8") as f:
            f.write(manifest)
        os.mkdir(os.path.join(tmpdir, "src"))
        with open(os.path.join(tmpdir, "src", "main.rs"), "w", encoding="utf-8") as f:
            f.write("fn main(){}\n")
        try:
            result = subprocess.run(
                ["cargo", "metadata", "--format-version=1", "--quiet"],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            print_warning(
                f"Could not probe system deps for {crate_name} "
                "(cargo metadata failed); proceeding without dep prompt."
            )
            return empty
        if result.returncode != 0:
            print_warning(
                f"Could not probe system deps for {crate_name} "
                "(cargo metadata returned non-zero); proceeding without dep prompt."
            )
            return empty
        try:
            meta = json.loads(result.stdout)
        except (ValueError, json.JSONDecodeError):
            return empty
        crate_names = {p.get("name", "") for p in meta.get("packages", [])}
        apt_pkgs, brew_pkgs = [], []
        for sys_crate, pkgs in RUST_SYS_DEP_MAP.items():
            if sys_crate not in crate_names:
                continue
            for p in pkgs.get("apt", []):
                if p not in apt_pkgs:
                    apt_pkgs.append(p)
            for p in pkgs.get("brew", []):
                if p not in brew_pkgs:
                    brew_pkgs.append(p)
        return {"apt": apt_pkgs, "brew": brew_pkgs}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _probe_npm_node_requirement(npm_pkg):
    """Return the minimum Node major version required by an npm package, or None."""
    if not is_tool("npm"):
        return None
    try:
        result = subprocess.run(
            [_npm_executable(), "view", npm_pkg, "engines.node"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    if result.returncode != 0:
        return None
    spec = result.stdout.strip()
    if not spec:
        return None
    nums = [int(n) for n in re.findall(r"\d+", spec)]
    if not nums:
        return None
    return min(nums)


def _ensure_system_packages(display_name, apt_pkgs, brew_pkgs):
    """Prompt for and install missing OS packages via apt (Linux) or brew (macOS).

    Returns True if every requested package is installed (or was nothing to
    install), False on install command failure, None if skipped (unsupported
    platform, missing sudo/brew, or user declined).
    """
    if is_linux():
        pkgs = list(apt_pkgs or [])
        platform_name = "apt"
    elif is_macos():
        pkgs = list(brew_pkgs or [])
        platform_name = "brew"
    elif is_windows():
        if apt_pkgs or brew_pkgs:
            print_warning(
                f"Skipping system-package check for {display_name}: "
                "automatic install not supported on Windows."
            )
            return None
        return True
    else:
        return True

    if not pkgs:
        return True

    missing = []
    for pkg in pkgs:
        if platform_name == "apt":
            installed = _apt_pkg_installed(pkg)
        else:
            installed = _brew_pkg_installed(pkg)
        if installed is None:
            print_warning(
                f"Skipping system-package check for {display_name}: "
                f"{'dpkg' if platform_name == 'apt' else 'brew'} not available."
            )
            return None
        if not installed:
            missing.append(pkg)

    if not missing:
        return True

    manual_cmd = (
        f"sudo apt-get install -y {' '.join(missing)}"
        if platform_name == "apt"
        else f"brew install {' '.join(missing)}"
    )

    if platform_name == "brew" and not is_tool("brew"):
        print_warning(
            f"Cannot install system packages for {display_name}: "
            "Homebrew not found. Install from https://brew.sh, then run:\n"
            f"    {manual_cmd}"
        )
        return None

    if not is_interactive():
        print_warning(
            f"Cannot install system packages for {display_name} in non-"
            f"interactive mode. Manual install:\n    {manual_cmd}"
        )
        return None

    print_tool_prompt(
        f"{display_name}: missing system packages",
        [
            f"Required to build {display_name}: {', '.join(missing)}",
        ],
        [
            f"{display_name} install will be skipped",
            f"Manual install: {manual_cmd}",
        ],
    )
    if not get_user_confirmation("Install system packages now? [y/N]: "):
        return None

    if platform_name == "apt":
        print(f"Installing system packages via apt-get: {' '.join(missing)}...")
        print_hint("  (sudo may prompt for your password)")
        cmd = ["sudo", "apt-get", "install", "-y", *missing]
    else:
        print(f"Installing system packages via brew: {' '.join(missing)}...")
        cmd = ["brew", "install", *missing]
    try:
        # Stream output so sudo's password prompt and apt's progress are visible.
        result = subprocess.run(cmd, timeout=600)
    except subprocess.TimeoutExpired:
        print_error(f"System-package install for {display_name} timed out")
        return False
    except FileNotFoundError as e:
        print_error(f"System-package install for {display_name} failed: {e}")
        return False

    if result.returncode == 0:
        print(
            colors.OK + f"✓ System packages installed: {' '.join(missing)}" + colors.END
        )
        return True
    print_error(
        f"Failed to install system packages for {display_name} "
        f"(exit {result.returncode}). See output above for the actual error."
    )
    return False


def _confirm_older_node(display_name, min_major, current):
    """Warn that Node is below the package's declared floor, then ask.

    npm treats `engines` as advisory -- it prints EBADENGINE and installs
    anyway -- and packages are often fine on the previous major. So offer
    the choice rather than deciding for the user: refusing outright skips
    tools that would have worked (profiler-cli 0.7.0, for one, runs on the
    Node 22 that `./mach bootstrap` ships despite declaring >= 24).

    Defaults to No: proceeding is the unverified path, so it should be a
    deliberate opt-in and must never happen unattended.

    Returns True to install anyway, None to skip.
    """
    print_warning(
        f"{display_name} declares Node >= {min_major}, but the Node on PATH "
        f"is v{current}.x.\n"
        "  npm treats this as a warning (EBADENGINE) and would install "
        "anyway, and\n"
        "  the tool may well work -- but that combination is untested here."
    )
    print_tool_prompt(
        f"{display_name} on Node v{current}.x (below the declared minimum)",
        [
            "Installs now, with no Node upgrade and no new dependencies",
            "Often works: the declared floor is usually conservative",
        ],
        [
            f"{display_name} is skipped until Node {min_major}+ is installed",
            f"Safer route: install Node {min_major}+ from https://nodejs.org/ "
            "and re-run setup",
        ],
    )
    if not get_user_confirmation(
        f"Install {display_name} anyway on Node v{current}.x? [y/N]: "
    ):
        print(f"Skipping {display_name} (Node {min_major}+ not present)")
        return None
    print_hint(
        f"  Proceeding on Node v{current}.x at your request. If "
        f"{display_name} misbehaves,\n"
        f"  install Node {min_major}+ and re-run setup."
    )
    return True


def _ensure_node_major(display_name, min_major):
    """Prompt to upgrade Node.js to at least min_major if current is older.

    Returns True if Node already meets requirement (or upgrade succeeded,
    or the user opted to proceed on an older Node), False if the install
    ran but Node is still too old, None if skipped (unsupported platform,
    no sudo/brew, or user declined).
    """
    current = _node_major_version()
    if current is not None and current >= min_major:
        return True
    if current is None:
        print_warning(
            f"Cannot check Node version for {display_name}: node not found. "
            f"Install Node {min_major}+ manually from https://nodejs.org/."
        )
        return None

    if is_macos() and not is_tool("brew"):
        print_warning(
            f"Cannot upgrade Node for {display_name}: Homebrew not found. "
            f"Install from https://brew.sh, then run "
            f"`brew install node@{min_major}`."
        )
        return _confirm_older_node(display_name, min_major, current)
    if is_windows():
        # No supported auto-upgrade path here, so the only choice left is
        # whether to use the Node that is present.
        print_warning(
            f"Auto-upgrade of Node not supported on Windows. "
            f"Install Node {min_major}+ from https://nodejs.org/ "
            "and re-run setup for the supported configuration."
        )
        return _confirm_older_node(display_name, min_major, current)
    if not (is_linux() or is_macos()):
        return _confirm_older_node(display_name, min_major, current)
    if not is_interactive():
        print_warning(
            f"Cannot upgrade Node for {display_name} in non-interactive mode. "
            f"Install Node {min_major}+ manually and re-run setup."
        )
        return None

    print_tool_prompt(
        f"{display_name}: Node.js >= {min_major} required",
        [
            f"{display_name} requires Node {min_major}+; "
            f"current node is v{current}.x",
        ],
        [
            f"You are offered the option to install on Node v{current}.x anyway",
            "Manual install: see https://nodejs.org/ "
            "or https://github.com/nodesource/distributions",
        ],
    )
    if not get_user_confirmation(f"Upgrade Node to {min_major}.x now? [y/N]: "):
        # Declining the upgrade is not the same as declining the tool.
        return _confirm_older_node(display_name, min_major, current)

    try:
        if is_linux():
            print(f"Adding NodeSource repository for Node {min_major}.x...")
            print_hint("  (sudo may prompt for your password)")
            setup_cmd = (
                f"curl -fsSL https://deb.nodesource.com/setup_{min_major}.x "
                "| sudo -E bash -"
            )
            # Stream output so curl progress and sudo password prompt show.
            setup_result = subprocess.run(["bash", "-c", setup_cmd], timeout=180)
            if setup_result.returncode != 0:
                print_error(
                    f"NodeSource setup script failed (exit "
                    f"{setup_result.returncode})."
                )
                return False
            print("Installing nodejs via apt-get...")
            install_result = subprocess.run(
                ["sudo", "apt-get", "install", "-y", "nodejs"], timeout=300
            )
            if install_result.returncode != 0:
                print_error(
                    f"Failed to install nodejs (exit {install_result.returncode}). "
                    "See output above for the actual error."
                )
                return False
        elif is_macos():
            formula = f"node@{min_major}"
            print(f"Installing {formula} via Homebrew...")
            install_result = subprocess.run(
                ["brew", "install", formula],
                capture_output=True,
                text=True,
                timeout=600,
            )
            if install_result.returncode != 0:
                print_error(
                    f"brew install {formula} failed: "
                    f"{install_result.stderr.strip() or install_result.stdout.strip()}"
                )
                return False
            # Best-effort: link the keg so `node` resolves to the new major.
            subprocess.run(
                ["brew", "link", "--overwrite", "--force", formula],
                capture_output=True,
                text=True,
                timeout=60,
            )
    except subprocess.TimeoutExpired:
        print_error(f"Node {min_major} install for {display_name} timed out")
        return False
    except FileNotFoundError as e:
        print_error(f"Node {min_major} install for {display_name} failed: {e}")
        return False

    post = _node_major_version()
    if post is None or post < min_major:
        print_error(
            f"Node upgrade reported success but current node is "
            f"v{post}.x (need {min_major}+)."
        )
        return False
    print(colors.OK + f"✓ Node {post} installed (>= {min_major} required)" + colors.END)
    return True


# CLI tools that `./mach bootstrap` installs on its own, from prebuilt
# toolchain artifacts, when you answer yes to "Will you be using agentic
# coding tools to work on Firefox?".
#
# Upstream source of truth: BaseBootstrapper.CARGO_TOOLS in
# python/mozboot/mozboot/base.py; installed by ensure_cargo_tools(), which
# unpacks a per-tool toolchain artifact and copies the binary into
# $CARGO_HOME/bin (see _cargo_bin_dir()). Called from
# Bootstrapper.check_agentic_tools(), which is skipped entirely under
# `./mach bootstrap --no-interactive`.
#
# Prefer bootstrap over our cargo fallback: the artifacts are prebuilt for
# linux64/aarch64, macOS x86_64/aarch64 and win32/win64, so there is no
# 5-15 minute compile and no MSVC link.exe hunt on Windows. We keep a
# `cargo install` path only for people without a Firefox checkout.
MACH_BOOTSTRAP_CARGO_TOOLS = (
    "searchfox-cli",
    "socorro-cli",
    "stmo-cli",
    "treeherder-cli",
    "webspec-index",
)


def _cargo_bin_dir():
    """Return the bin/ dir where both cargo and ``./mach bootstrap`` drop binaries.

    Mirrors mozboot's ``BaseBootstrapper.cargo_home()``: ``$CARGO_HOME`` when
    set, else ~/.cargo. Honoring the env var matters — bootstrap writes
    there, so hardcoding ~/.cargo would miss tools it already installed and
    offer a pointless rebuild.
    """
    cargo_home = os.environ.get("CARGO_HOME") or os.path.join(get_home_dir(), ".cargo")
    return os.path.join(cargo_home, "bin")


# Like the Node call above: make an installed cargo visible to this process.
_augment_path_with_cargo_bin()


def _cli_tool_present(binary_name):
    """Check whether a CLI tool is installed: on PATH, in cargo's bin dir, or
    in bootstrap's toolchain dir (<state dir>/<tool>/).

    This is how we detect that ``./mach bootstrap`` already ran without
    knowing where the Firefox checkout is: bootstrap's ensure_cargo_tools()
    copies the binaries into $CARGO_HOME/bin, a location that depends only
    on the environment, never on the repo path.

    ``is_tool()`` alone is not enough — it only consults PATH, and cargo's
    bin dir is only on PATH once ~/.cargo/env is sourced, which the shell
    running setup.py may not have done.
    """
    if is_tool(binary_name):
        return True

    exe = binary_name + (".exe" if is_windows() else "")
    # Bootstrap copies the binary into cargo's bin dir, but its toolchain
    # artifact is unpacked at <state dir>/<tool>/<exe>, and that is the only
    # place some bootstraps leave it (seen on macOS). Accept either.
    candidates = [
        os.path.join(_cargo_bin_dir(), exe),
        os.path.join(_mozbuild_state_dir(), binary_name, exe),
    ]
    for path in candidates:
        if os.path.isfile(path):
            print("{} is found in {}".format(binary_name, path))
            return True
    return False


def _install_cargo_tool(
    display_name,
    binary_name,
    install_args,
    benefits,
    consequences,
    probe_crate=None,
):
    """Install a Rust CLI tool via ``cargo install`` with the standard prompt flow.

    ``install_args`` is the list of arguments after ``cargo install`` — e.g.
    ``["searchfox-cli"]`` for crates.io or ``["--git", "<url>"]`` for a git
    source. ``binary_name`` is the executable that ends up on PATH after
    install (used for the "already installed" early-out).

    Cargo output streams directly to the terminal rather than being captured.
    First-time installs can take 5-15 minutes and produce a lot of compile
    progress; capturing leaves the user staring at a frozen prompt and
    eats the actual error message on failure. No timeout for the same
    reason — the user can Ctrl-C an interactive cargo invocation.

    Returns True on install (or already installed), False on failure, None
    if skipped (cargo missing or user declined). Mirrors the style of
    install_ruff / install_black / install_markdownlint, except for the
    streaming-output departure.
    """
    print_installing_title(display_name)

    if _cli_tool_present(binary_name):
        print(f"{binary_name} is already installed")
        return True

    if not is_tool("cargo"):
        print_warning(
            f"Skipping {display_name}: cargo not found on PATH. "
            "Install Rust (re-run --mozilla rust, or via mozilla-build "
            "bootstrap) and re-run this step. Manual install command:\n"
            f"    cargo install {' '.join(install_args)}",
            remind="Install Rust (cargo), then re-run `python3 setup.py --mozilla cli-tools` to install the skipped cargo tools.",
        )
        return None

    if probe_crate:
        deps = _probe_cargo_system_deps(probe_crate)
        deps_ok = _ensure_system_packages(
            display_name, deps.get("apt"), deps.get("brew")
        )
        if deps_ok is False:
            print_warning(f"Skipping {display_name}: system dependency install failed")
            return False
        if deps_ok is None:
            return None

    print_tool_prompt(display_name, benefits, consequences)
    if not get_user_confirmation():
        print(f"Skipping {display_name} installation")
        return None

    # On Windows, load MSVC build env so cargo's link step finds MSVC's
    # link.exe instead of /usr/bin/link.exe (MSYS coreutils' hardlink
    # utility, which silently shadows it on most Git Bash / mozilla-build
    # PATHs).
    env = _resolve_msvc_env()
    if is_windows() and env is None:
        print_warning(
            "Could not auto-locate MSVC build tools (tried vswhere.exe and\n"
            "  ~/.mozbuild/vs/). cargo's link step will likely pick up\n"
            "  /usr/bin/link.exe (MSYS coreutils) instead of MSVC's link.exe\n"
            "  and fail. Either install Visual Studio Build Tools 2022 with\n"
            "  the 'Desktop development with C++' workload, or run\n"
            "  `./mach bootstrap` in a Firefox checkout to populate\n"
            "  ~/.mozbuild/vs/, then re-run this step."
        )

    print(
        f"Installing {display_name} via cargo (downloads + compiles, "
        "may take several minutes; cargo output streams below)..."
    )
    if env is not None:
        print_hint("  Using MSVC build environment loaded via vcvars64.bat.")
    try:
        # Don't capture output — let cargo's progress / error messages stream
        # straight to the user's terminal.
        result = subprocess.run(["cargo", "install"] + install_args, env=env)
    except FileNotFoundError as e:
        print_error(f"Failed to invoke cargo for {display_name}: {e}")
        return False

    if result.returncode == 0:
        print(colors.OK + f"✓ {display_name} installed successfully" + colors.END)
        print_hint(
            "Binary is in ~/.cargo/bin (added to PATH by ~/.cargo/env, "
            "which --mozilla rust sources from .bashrc)."
        )
        return True
    print_error(
        f"Failed to install {display_name} (cargo exit {result.returncode}). "
        "See cargo output above for the actual error."
    )
    return False


def _bootstrap_fallback_consequences(tool, extra, manual_cmd):
    """Build the "if you skip" lines for a tool ``./mach bootstrap`` also provides.

    Leads with the bootstrap route so declining the slow cargo build points
    at the fast prebuilt one rather than at a dead end.
    """
    return [
        extra,
        f"Preferred alternative: run `./mach bootstrap` in your Firefox "
        f"checkout and answer yes to the agentic-tools prompt — it installs "
        f"{tool} prebuilt (no compile)",
        f"Manual install: {manual_cmd}",
    ]


def install_searchfox_cli(tracker=None):
    """Install searchfox-cli (Mozilla source code search CLI).

    Fallback only — ``./mach bootstrap`` installs this prebuilt. See
    MACH_BOOTSTRAP_CARGO_TOOLS.
    """
    return _install_cargo_tool(
        "searchfox-cli (Mozilla source code search)",
        "searchfox-cli",
        ["searchfox-cli"],
        [
            "Search Firefox source code from the terminal (searchfox.org backend)",
            "Used by skills like /firefox-implementation and /source-links",
        ],
        _bootstrap_fallback_consequences(
            "searchfox-cli",
            "Skills relying on searchfox queries fall back to manual web lookups",
            "cargo install searchfox-cli",
        ),
    )


def install_treeherder_cli(tracker=None):
    """Install treeherder-cli (Mozilla CI build/test status CLI).

    Fallback only — ``./mach bootstrap`` installs this prebuilt. See
    MACH_BOOTSTRAP_CARGO_TOOLS.
    """
    return _install_cargo_tool(
        "treeherder-cli (Mozilla CI status)",
        "treeherder-cli",
        ["--git", "https://github.com/padenot/treeherder-cli"],
        [
            "Query Mozilla Treeherder for try/autoland push results",
            "Used by skills like /try-push and /ci-failure-analysis",
        ],
        _bootstrap_fallback_consequences(
            "treeherder-cli",
            "CI/try-push skills fall back to manual treeherder.mozilla.org lookups",
            "cargo install --git https://github.com/padenot/treeherder-cli",
        ),
    )


def install_stmo_cli(tracker=None):
    """Install stmo-cli (sql.telemetry.mozilla.org / Redash CLI).

    Fallback only — ``./mach bootstrap`` installs this prebuilt. See
    MACH_BOOTSTRAP_CARGO_TOOLS.
    """
    return _install_cargo_tool(
        "stmo-cli (sql.telemetry.mozilla.org CLI)",
        "stmo-cli",
        ["stmo-cli"],
        [
            "Run and fetch STMO/Redash telemetry queries from the terminal",
            "Used by telemetry-backed triage and /mozdata workflows",
        ],
        _bootstrap_fallback_consequences(
            "stmo-cli",
            "Telemetry lookups fall back to the STMO web UI",
            "cargo install stmo-cli",
        ),
    )


def install_webspec_index(tracker=None):
    """Install webspec-index (web specification search index).

    Fallback only — ``./mach bootstrap`` installs this prebuilt. See
    MACH_BOOTSTRAP_CARGO_TOOLS.
    """
    return _install_cargo_tool(
        "webspec-index (web spec search)",
        "webspec-index",
        ["webspec-index"],
        [
            "Search W3C/WHATWG specification text locally",
            "Used by /spec-check and spec-conformance review workflows",
        ],
        _bootstrap_fallback_consequences(
            "webspec-index",
            "Spec lookups fall back to manual browsing of spec HTML",
            "cargo install webspec-index",
        ),
    )


def install_bmo_to_md(tracker=None):
    """Install bmo-to-md (Bugzilla bug -> Markdown converter for LLMs)."""
    return _install_cargo_tool(
        "bmo-to-md (Bugzilla -> Markdown for LLMs)",
        "bmo-to-md",
        ["--git", "https://github.com/ChunMinChang/bmo-to-md"],
        [
            "Render a BMO ticket as Markdown for easy paste into Claude/LLM context",
            "Used by triage / bug-start workflows that consume bug data",
        ],
        [
            "Manual bug-context curation — slower triage and bug-start sessions",
            "Manual install: cargo install --git "
            "https://github.com/ChunMinChang/bmo-to-md",
        ],
    )


def install_socorro_cli(tracker=None):
    """Install socorro-cli (Mozilla Socorro crash-reporting CLI).

    Fallback only — ``./mach bootstrap`` installs this prebuilt. See
    MACH_BOOTSTRAP_CARGO_TOOLS.
    """
    return _install_cargo_tool(
        "socorro-cli (Mozilla Socorro crash stats CLI)",
        "socorro-cli",
        ["socorro-cli"],
        [
            "Query crash-stats.mozilla.org from the terminal "
            "(signature search, crash details, facets)",
            "Used by triage / bugzilla-wrangler skills to quantify crash impact",
        ],
        _bootstrap_fallback_consequences(
            "socorro-cli",
            "Crash-volume enrichment falls back to manual crash-stats web lookups",
            "cargo install socorro-cli",
        ),
        probe_crate="socorro-cli",
    )


def install_profiler_cli(tracker=None):
    """Install @firefox-devtools/profiler-cli (Firefox Profiler CLI) via npm."""
    display_name = "profiler-cli (Firefox Profiler CLI)"
    binary_name = "profiler-cli"
    npm_pkg = "@firefox-devtools/profiler-cli@latest"
    manual_cmd = f"npm install -g {npm_pkg}"

    print_installing_title(display_name)

    if not is_tool("npm"):
        if is_tool(binary_name):
            print(f"{binary_name} is already installed")
            return True
        print_warning(
            f"Skipping {display_name}: requires npm (Node.js). "
            "Install from https://nodejs.org/ and re-run setup, or run "
            f"`{manual_cmd}` manually later.",
            remind="Install Node.js/npm (https://nodejs.org/, or use the Node that `./mach bootstrap` unpacks), then re-run `python3 setup.py --mozilla cli-tools --dev-tools` for the skipped npm tools.",
        )
        return None

    # Always verify the Node requirement, even if profiler-cli appears
    # installed: an old binary built against an unsupported Node major
    # may not run. Track whether an upgrade happened so we force a fresh
    # npm install afterward.
    min_major = _probe_npm_node_requirement(npm_pkg)
    node_was_upgraded = False
    if min_major is not None:
        current_before = _node_major_version()
        node_ok = _ensure_node_major(display_name, min_major)
        if node_ok is False:
            print_warning(f"Skipping {display_name}: Node {min_major}+ install failed")
            return False
        if node_ok is None:
            return None
        # Compare the version before and after rather than inferring from
        # min_major: node_ok is also True when the user opted to proceed on
        # an older Node, and that is not an upgrade.
        current_after = _node_major_version()
        if (
            current_before is not None
            and current_after is not None
            and current_after > current_before
        ):
            node_was_upgraded = True

    if is_tool(binary_name) and not node_was_upgraded:
        print(f"{binary_name} is already installed")
        return True

    if node_was_upgraded and is_tool(binary_name):
        print_hint(
            f"Reinstalling {binary_name} after Node upgrade to refresh "
            "native dependencies."
        )

    print_tool_prompt(
        display_name,
        [
            "Extract call trees, flamegraphs, and metrics from "
            "profiler.firefox.com share URLs or local .json.gz profiles",
            "Used by /analyze-profile and media bug-triage skills",
        ],
        [
            "Profile-analysis skills fall back to manual profiler.firefox.com inspection",
            f"Manual install: {manual_cmd}",
        ],
    )
    if not get_user_confirmation():
        print(f"Skipping {display_name} installation")
        return None

    # Always pass --prefix, on every platform. On Linux/macOS npm's default
    # prefix is /usr/local (needs root); on Windows, when npm came from
    # `./mach bootstrap`, the default prefix is Mozilla's own Node install
    # dir, so a global install would litter its tree. _npm_global_prefix()
    # keeps every write under $HOME/.local.
    npm_cmd = [
        _npm_executable(),
        "install",
        "-g",
        "--prefix",
        _npm_global_prefix(),
        npm_pkg,
    ]

    print(f"Installing {display_name} via npm (may take a while)...")
    try:
        result = subprocess.run(npm_cmd, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        print_error(f"Failed to install {display_name}: timed out")
        return False
    except FileNotFoundError as e:
        print_error(f"Failed to invoke npm for {display_name}: {e}")
        return False

    if result.returncode == 0:
        print(colors.OK + f"✓ {display_name} installed successfully" + colors.END)
        return True
    print_error(
        f"Failed to install {display_name}: {result.stderr.strip() or result.stdout.strip()}"
    )
    return False


def mach_bootstrap_cli_tools_init(tracker=None):
    """Handle the CLI tools ``./mach bootstrap`` installs for us.

    These are *not* installed here by default. If bootstrap already put them
    in ~/.cargo/bin we just report that. Otherwise we recommend running
    ``./mach bootstrap`` — it fetches prebuilt binaries for every supported
    platform, which is far cheaper than our ``cargo install`` path — and then
    offer that cargo build as an opt-in fallback (each per-tool prompt
    defaults to No) for people with no Firefox checkout.

    Returns True if everything is present or was skipped cleanly, False if a
    fallback install hard-failed.
    """
    print_installing_title("Agentic CLI tools provided by ./mach bootstrap")

    missing = [t for t in MACH_BOOTSTRAP_CARGO_TOOLS if not _cli_tool_present(t)]
    if not missing:
        print(
            colors.OK
            + "✓ All {} bootstrap-provided CLI tools are already installed".format(
                len(MACH_BOOTSTRAP_CARGO_TOOLS)
            )
            + colors.END
        )
        return True

    print_warning(
        "Not installed yet: {}".format(", ".join(missing)),
        remind="Run `python3 setup.py --mozilla --mach-bootstrap <firefox dir>` "
        "(or `./mach bootstrap`, answering yes to the agentic coding tools "
        "question) to install: {}.".format(
            ", ".join(missing)
        ),
    )
    print_hint(
        "Recommended: run `./mach bootstrap` in your Firefox checkout and\n"
        '  answer yes to "Will you be using agentic coding tools to work on\n'
        '  Firefox?". It installs all of these as prebuilt binaries into\n'
        "  ~/.cargo/bin — no 5-15 minute compile, and no MSVC toolchain\n"
        "  hunting on Windows. Note that `./mach bootstrap --no-interactive`\n"
        "  skips them entirely."
    )

    # Fallback for people without a Firefox checkout. Same crates bootstrap
    # builds from, just compiled locally instead of downloaded prebuilt.
    fallbacks = {
        "searchfox-cli": install_searchfox_cli,
        "socorro-cli": install_socorro_cli,
        "stmo-cli": install_stmo_cli,
        "treeherder-cli": install_treeherder_cli,
        "webspec-index": install_webspec_index,
    }
    print(
        "No Firefox checkout? Each tool below can be built with cargo "
        "instead (prompts default to No)."
    )

    all_ok = True
    for tool in missing:
        installer = fallbacks.get(tool)
        if installer is None:
            continue
        if installer(tracker) is False:
            all_ok = False
    return all_ok


def mozilla_cli_tools_init(tracker=None):
    """Install Mozilla-adjacent CLI tools used by Firefox/Claude workflows.

    Only installs what ``./mach bootstrap`` does *not* provide:
    bmo-to-md (cargo) and profiler-cli (npm). The searchfox-cli /
    socorro-cli / stmo-cli / treeherder-cli / webspec-index set is delegated
    to bootstrap via mach_bootstrap_cli_tools_init(), which only offers a
    cargo build as an opt-in fallback.

    Note bootstrap's ``profiler-node-tools`` toolchain artifact is *not* the
    same thing as profiler-cli — it ships the Firefox Profiler's bundled
    node-tools .js files, not a ``profiler-cli`` executable on PATH.

    Selectable as ``--mozilla cli-tools``; included by default when
    ``--mozilla`` runs without explicit args.

    Returns True if every selected install succeeded or was skipped cleanly,
    False if any returned False (hard failure). Skipped/already-installed
    tools count as success.
    """
    print_installing_title("Mozilla CLI tools (cargo / npm)", True)
    # Tools with no bootstrap equivalent — ours to install.
    installers = [
        install_bmo_to_md,
        install_profiler_cli,
    ]
    all_ok = True
    for fn in installers:
        if fn(tracker) is False:
            all_ok = False

    if mach_bootstrap_cli_tools_init(tracker) is False:
        all_ok = False
    return all_ok


# Development Tools (Pre-commit Hooks)
# ---------------------------------------


def print_tool_prompt(tool_name, benefits, consequences):
    """Display information about a dev tool and prompt user for installation."""
    print("\n" + colors.BOLD + tool_name + colors.END)
    print(colors.OK + "Benefits:" + colors.END)
    for benefit in benefits:
        print("  • {}".format(benefit))
    print(colors.WARNING + "If you skip:" + colors.END)
    for consequence in consequences:
        print("  • {}".format(consequence))


def is_interactive():
    """Check if running in interactive mode (has TTY)."""
    return sys.stdin.isatty()


def get_user_confirmation(
    prompt="Install this tool? [y/N]: ", default_non_interactive=False
):
    """Get yes/no confirmation from user.

    Args:
        prompt: The prompt message to display
        default_non_interactive: Default value to return in non-interactive mode

    Returns:
        True if user confirms, False otherwise
    """
    # In dry-run mode, don't prompt
    if DRY_RUN:
        return False

    # In non-interactive mode, use default
    if not is_interactive():
        action = "Installing" if default_non_interactive else "Skipping"
        print(
            colors.WARNING
            + f"Non-interactive mode detected: {action} (use default)"
            + colors.END
        )
        return default_non_interactive

    # Interactive mode: prompt user
    try:
        response = input(prompt).strip().lower()
        return response in ["y", "yes"]
    except (EOFError, KeyboardInterrupt):
        print()  # New line after Ctrl+C
        return False


def install_shellcheck(tracker=None):
    """Install shellcheck for bash script validation."""
    print_installing_title("shellcheck (bash script linter)")

    # Check if already installed
    if is_tool("shellcheck"):
        print("shellcheck is already installed")
        return True

    # Pre-check the platform-appropriate prerequisite before prompting
    has_sudo = False
    if is_linux():
        try:
            result = subprocess.run(
                ["sudo", "-n", "true"], capture_output=True, timeout=5
            )
            has_sudo = result.returncode == 0
        except Exception:
            has_sudo = False
        if not has_sudo:
            print_warning(
                "Skipping shellcheck: passwordless sudo not available. "
                "Install manually: sudo apt-get install shellcheck.",
                remind="Install shellcheck: `sudo apt-get install shellcheck`.",
            )
            return None  # Skipped
    elif is_macos():
        if not is_tool("brew"):
            print_warning(
                "Skipping shellcheck: Homebrew not found. Install from "
                "https://brew.sh, then run `brew install shellcheck`.",
                remind="Install Homebrew (https://brew.sh), then run "
                "`brew install shellcheck`.",
            )
            return None  # Skipped
    elif is_windows():
        print_warning(
            "Skipping shellcheck: auto-install not supported on Windows. "
            "Install via `scoop install shellcheck` or `choco install shellcheck`.",
            remind="Install shellcheck via `scoop install shellcheck` or "
            "`choco install shellcheck`.",
        )
        return None  # Skipped
    else:
        print_warning(
            "Skipping shellcheck: unsupported platform for automatic install. "
            "See https://github.com/koalaman/shellcheck#installing",
            remind="Install shellcheck: "
            "https://github.com/koalaman/shellcheck#installing",
        )
        return None  # Skipped

    # Display info and prompt user
    print_tool_prompt(
        "ShellCheck",
        [
            "Catches common bash scripting errors before they cause issues",
            "Enforces best practices for portability and safety",
            "Detects syntax errors, unquoted variables, and unsafe patterns",
        ],
        [
            "Pre-commit hook will skip bash script validation",
            "Bash errors may only be caught at runtime",
            "You can manually install later with: sudo apt-get install shellcheck (Linux) or brew install shellcheck (macOS)",
        ],
    )

    if not get_user_confirmation():
        print("Skipping shellcheck installation")
        return None  # Skipped

    # Install based on platform
    try:
        if is_linux():
            print("Installing shellcheck via apt-get...")
            result = subprocess.run(
                ["sudo", "apt-get", "install", "-y", "shellcheck"],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if result.returncode == 0:
                print(colors.OK + "✓ shellcheck installed successfully" + colors.END)
                return True
            else:
                print_error("Failed to install shellcheck: {}".format(result.stderr))
                return False

        elif is_macos():
            print("Installing shellcheck via homebrew...")
            result = subprocess.run(
                ["brew", "install", "shellcheck"],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if result.returncode == 0:
                print(colors.OK + "✓ shellcheck installed successfully" + colors.END)
                return True
            else:
                print_error("Failed to install shellcheck: {}".format(result.stderr))
                return False

    except subprocess.TimeoutExpired:
        print_error("Installation timed out")
        return False
    except Exception as e:
        print_error("Installation failed: {}".format(str(e)))
        return False


def install_ruff(tracker=None):
    """Install ruff for Python linting and formatting."""
    print_installing_title("ruff (Python linter/formatter)")

    # Check if already installed
    if is_tool("ruff"):
        print("ruff is already installed")
        return True

    # Pre-check the prerequisite before bothering the user with a prompt
    if not is_tool("pip3"):
        print_warning(
            "Skipping ruff: pip3 not found. Install Python 3 + pip and "
            "re-run setup, or run `pip3 install --user ruff` manually.",
            remind="Install Python 3 + pip, then re-run `python3 setup.py "
            "--dev-tools` (or `pip3 install --user ruff`).",
        )
        return None  # Skipped

    # Display info and prompt user
    print_tool_prompt(
        "Ruff",
        [
            "Fast Python linter (10-100x faster than pylint/flake8)",
            "Catches Python errors, style issues, and code smells",
            "Enforces PEP 8 and other Python best practices",
        ],
        [
            "Pre-commit hook will skip Python validation",
            "Python code issues may only be caught during execution or review",
            "You can manually install later with: pip3 install --user ruff",
        ],
    )

    if not get_user_confirmation():
        print("Skipping ruff installation")
        return None  # Skipped

    # Install via pip
    try:
        print("Installing ruff via pip...")
        result = subprocess.run(
            ["pip3", "install", "--user", "ruff"],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode == 0:
            print(colors.OK + "✓ ruff installed successfully" + colors.END)
            return True
        else:
            print_error("Failed to install ruff: {}".format(result.stderr))
            return False

    except subprocess.TimeoutExpired:
        print_error("Installation timed out")
        return False
    except Exception as e:
        print_error("Installation failed: {}".format(str(e)))
        return False


def install_black(tracker=None):
    """Install black for Python code formatting."""
    print_installing_title("black (Python code formatter)")

    # Check if already installed
    if is_tool("black"):
        print("black is already installed")
        return True

    # Pre-check the prerequisite before bothering the user with a prompt
    if not is_tool("pip3"):
        print_warning(
            "Skipping black: pip3 not found. Install Python 3 + pip and "
            "re-run setup, or run `pip3 install --user black` manually.",
            remind="Install Python 3 + pip, then re-run `python3 setup.py "
            "--dev-tools` (or `pip3 install --user black`).",
        )
        return None  # Skipped

    # Display info and prompt user
    print_tool_prompt(
        "Black",
        [
            "Automatically formats Python code to a consistent style",
            "Saves time on code style discussions and manual formatting",
            "Widely adopted by the Python community (e.g., Django, pytest)",
        ],
        [
            "Pre-commit hook will skip Python auto-formatting checks",
            "Code style may be inconsistent across commits",
            "You can manually install later with: pip3 install --user black",
        ],
    )

    if not get_user_confirmation():
        print("Skipping black installation")
        return None  # Skipped

    # Install via pip
    try:
        print("Installing black via pip...")
        result = subprocess.run(
            ["pip3", "install", "--user", "black"],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode == 0:
            print(colors.OK + "✓ black installed successfully" + colors.END)
            return True
        else:
            print_error("Failed to install black: {}".format(result.stderr))
            return False

    except subprocess.TimeoutExpired:
        print_error("Installation timed out")
        return False
    except Exception as e:
        print_error("Installation failed: {}".format(str(e)))
        return False


def install_markdownlint(tracker=None):
    """Install markdownlint-cli for markdown validation."""
    print_installing_title("markdownlint (markdown linter)")

    # Check if already installed
    if is_tool("markdownlint"):
        print("markdownlint is already installed")
        return True

    # Pre-check the prerequisite before bothering the user with a prompt
    if not is_tool("npm"):
        print_warning(
            "Skipping markdownlint: requires npm (Node.js). "
            "Install from https://nodejs.org/ and re-run setup, or run "
            "`npm install -g markdownlint-cli` manually later.",
            remind="Install Node.js/npm (https://nodejs.org/, or use the Node that `./mach bootstrap` unpacks), then re-run `python3 setup.py --mozilla cli-tools --dev-tools` for the skipped npm tools.",
        )
        return None  # Skipped

    # Display info and prompt user
    print_tool_prompt(
        "Markdownlint",
        [
            "Validates markdown files for syntax and style consistency",
            "Catches broken links, malformed tables, and formatting issues",
            "Ensures documentation is properly formatted",
        ],
        [
            "Pre-commit hook will skip markdown validation",
            "Documentation formatting issues may go unnoticed",
            "You can manually install later with: npm install -g markdownlint-cli",
        ],
    )

    if not get_user_confirmation():
        print("Skipping markdownlint installation")
        return None  # Skipped

    # Install via npm. On Linux/macOS, npm's default global prefix is
    # /usr/local which requires root. Use --prefix=$HOME/.local so the
    # binary lands in ~/.local/bin (which dot.bashrc auto-adds to PATH
    # when the dir exists). On Windows, npm -g defaults to a
    # user-writable AppData path, so leave it alone.
    #
    # markdownlint-cli@0.45+ pulls in deps that hard-fail on Node <20
    # (string-width@8 uses the regex `v` flag). Pin to the last
    # Node-18-compatible release on older runtimes.
    pkg = "markdownlint-cli"
    if _node_major_version() and _node_major_version() < 20:
        pkg = "markdownlint-cli@0.44.0"
    # Always pass --prefix, on every platform: npm's default prefix is the
    # Node install dir, which is Mozilla's when npm came from bootstrap.
    npm_cmd = [
        _npm_executable(),
        "install",
        "-g",
        "--prefix",
        _npm_global_prefix(),
        pkg,
    ]
    try:
        print("Installing {} via npm (may take a while)...".format(pkg))
        result = subprocess.run(
            npm_cmd,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode == 0:
            print(colors.OK + "✓ markdownlint installed successfully" + colors.END)
            return True
        else:
            print_error("Failed to install markdownlint: {}".format(result.stderr))
            return False

    except subprocess.TimeoutExpired:
        print_error("Installation timed out")
        return False
    except Exception as e:
        print_error("Installation failed: {}".format(str(e)))
        return False


def setup_precommit_hooks(tracker=None):
    """Create project-local pre-commit hook with validation checks."""
    print_installing_title("pre-commit hooks")

    # Check if we're in a git repository
    git_dir = os.path.join(BASE_DIR, ".git")
    if not os.path.isdir(git_dir):
        print_error("Not in a git repository. Cannot install hooks.")
        return False

    hooks_dir = os.path.join(git_dir, "hooks")
    precommit_hook = os.path.join(hooks_dir, "pre-commit")

    # Create hooks directory if it doesn't exist
    if not os.path.exists(hooks_dir):
        print("Creating hooks directory: {}".format(hooks_dir))
        os.makedirs(hooks_dir, exist_ok=True)

    # Create pre-commit hook script
    hook_content = """#!/bin/bash
# Pre-commit hook for dotfiles repository
# This hook runs validation checks on staged files before allowing commit.
# It warns about issues but allows commits to proceed (non-blocking).

# NOTE: This hook is project-local (only for this dotfiles repo)
# and will not affect hooks in other git repositories.

echo "Running pre-commit validation checks..."

# Track if any checks found issues
has_warnings=false

# Get list of staged files
staged_files=$(git diff --cached --name-only --diff-filter=ACM)

# Check if we have any staged files
if [ -z "$staged_files" ]; then
    echo "No files staged for commit."
    exit 0
fi

# === ShellCheck: Bash script validation ===
if command -v shellcheck >/dev/null 2>&1; then
    echo "→ Running shellcheck on bash scripts..."
    bash_files=$(echo "$staged_files" | grep -E '\\.(sh|bash)$|^dot\\.')
    if [ -n "$bash_files" ]; then
        for file in $bash_files; do
            if [ -f "$file" ]; then
                if ! shellcheck -x "$file"; then
                    echo "  ⚠ Warning: shellcheck found issues in $file"
                    has_warnings=true
                fi
            fi
        done
    else
        echo "  ✓ No bash files to check"
    fi
else
    echo "  ⊘ Skipping shellcheck (not installed)"
fi

# === Ruff: Python linting ===
if command -v ruff >/dev/null 2>&1; then
    echo "→ Running ruff on Python files..."
    python_files=$(echo "$staged_files" | grep '\\.py$')
    if [ -n "$python_files" ]; then
        if ! ruff check $python_files; then
            echo "  ⚠ Warning: ruff found issues in Python files"
            has_warnings=true
        fi
    else
        echo "  ✓ No Python files to check"
    fi
else
    echo "  ⊘ Skipping ruff (not installed)"
fi

# === Black: Python formatting ===
if command -v black >/dev/null 2>&1; then
    echo "→ Checking Python code formatting with black..."
    python_files=$(echo "$staged_files" | grep '\\.py$')
    if [ -n "$python_files" ]; then
        if ! black --check $python_files 2>/dev/null; then
            echo "  ⚠ Warning: black found formatting issues"
            echo "    Run 'black <file>' to auto-format"
            has_warnings=true
        fi
    else
        echo "  ✓ No Python files to check"
    fi
else
    echo "  ⊘ Skipping black (not installed)"
fi

# === Markdownlint: Markdown validation ===
if command -v markdownlint >/dev/null 2>&1; then
    echo "→ Running markdownlint on markdown files..."
    md_files=$(echo "$staged_files" | grep '\\.md$')
    if [ -n "$md_files" ]; then
        if ! markdownlint $md_files 2>/dev/null; then
            echo "  ⚠ Warning: markdownlint found issues in markdown files"
            has_warnings=true
        fi
    else
        echo "  ✓ No markdown files to check"
    fi
else
    echo "  ⊘ Skipping markdownlint (not installed)"
fi

# === Final verdict ===
echo ""
if [ "$has_warnings" = true ]; then
    echo "⚠ Pre-commit validation found issues (see above)"
    echo "  Allowing commit anyway (hooks are non-blocking)"
    echo "  Please review and fix issues in a follow-up commit"
else
    echo "✓ All validation checks passed"
fi

# Always allow commit (non-blocking)
exit 0
"""

    try:
        # Check if hook already exists
        if os.path.exists(precommit_hook):
            if DRY_RUN:
                print_dry_run(
                    "Pre-commit hook already exists: {}".format(precommit_hook)
                )
                print_dry_run("Would prompt to replace existing hook")
                return True
            else:
                print_warning(
                    "Pre-commit hook already exists: {}".format(precommit_hook)
                )
                if not get_user_confirmation(
                    "Replace existing hook? [y/N]: ", default_non_interactive=False
                ):
                    print("Keeping existing hook")
                    return True  # Not an error

        # Write hook script
        if DRY_RUN:
            print_dry_run("Would create pre-commit hook: {}".format(precommit_hook))
            print_dry_run("Would make hook executable (chmod 755)")
            print_hint("Hook would be project-local (only for this dotfiles repo)")
            print_hint("Hook would warn about issues but allow commits to proceed")
        else:
            print("Creating pre-commit hook: {}".format(precommit_hook))
            # Atomic write: write to .tmp then rename, so an interrupted
            # run can never leave a 0-byte hook that git refuses to spawn.
            # encoding=utf-8 because the hook content has unicode glyphs
            # (->, check, cross, skip) that cp1252 can't encode on Windows.
            tmp_hook = precommit_hook + ".tmp"
            with open(tmp_hook, "w", encoding="utf-8", newline="\n") as f:
                f.write(hook_content)
            os.chmod(tmp_hook, 0o755)
            os.replace(tmp_hook, precommit_hook)

            print(colors.OK + "✓ Pre-commit hook installed successfully" + colors.END)
            print_hint("Hook is project-local (only for this dotfiles repo)")
            print_hint("It will warn about issues but allow commits to proceed")

        return True

    except IOError as e:
        print_error("Failed to create pre-commit hook: {}".format(str(e)))
        return False
    except Exception as e:
        print_error("Unexpected error: {}".format(str(e)))
        return False


def dev_tools_init(dev_tools_arg, tracker=None):
    """
    Initialize development tools (linters, formatters, pre-commit hooks).

    Args:
        dev_tools_arg: Value from --dev-tools argument (None, [], or list of tools)
        tracker: Optional ChangeTracker to record changes

    Returns:
        None if skipped, True if all succeeded, False if any failed
    """
    print_installing_title("development tools", True)

    # If dev_tools_arg is None and not explicitly invoked, ask user (skip in dry-run)
    if dev_tools_arg is None:
        if DRY_RUN:
            print_dry_run("Would prompt user to set up development tools")
            print_dry_run("Skipping dev-tools in dry-run mode")
            return None

        print(
            "\nDevelopment tools include linters and formatters for bash, Python, and markdown."
        )
        print("These tools help catch errors early via pre-commit hooks.")
        print("")
        print(colors.OK + "Benefits:" + colors.END)
        print("  • Catch syntax errors before they reach the repository")
        print("  • Enforce consistent code style across all files")
        print("  • Reduce code review time by automating basic checks")
        print("  • Find bugs early (e.g., unquoted variables, unused imports)")
        print("")

        if not get_user_confirmation(
            "Would you like to set up development tools? [y/N]: ",
            default_non_interactive=False,
        ):
            print_warning("Skipping development tools setup")
            return None  # None = skipped, not failure

        # User said yes, proceed with all tools
        dev_tools_arg = []  # Empty list means install all

    # In dry-run mode, just show what would be done
    if DRY_RUN and dev_tools_arg is not None:
        print_dry_run("Would install development tools")
        if dev_tools_arg:
            print_dry_run("Specified tools: {}".format(", ".join(dev_tools_arg)))
        else:
            print_dry_run(
                "Would install all tools: shellcheck, ruff, black, markdownlint"
            )
        print_dry_run("Would set up pre-commit hooks")
        return True

    print_verbose("dev_tools_arg: {}".format(dev_tools_arg))

    # Define available tools
    tools = {
        "shellcheck": install_shellcheck,
        "ruff": install_ruff,
        "black": install_black,
        "markdownlint": install_markdownlint,
    }

    # Select which tools to install
    if dev_tools_arg:
        # User specified specific tools
        options = [k for k in dev_tools_arg if k in tools]
        print_verbose("Selected tools: {}".format(options))
    else:
        # No tools specified: ask about all
        options = list(tools.keys())
        print_verbose("No tools specified, asking about all: {}".format(options))

    # Install each tool
    results = {}
    for tool_name in options:
        result = tools[tool_name](tracker)
        results[tool_name] = result

    # Pre-commit hook is only meaningful when at least one validation
    # tool is available (shellcheck/ruff/black/markdownlint already
    # present, or one we just installed). Otherwise it's a no-op that
    # only echoes "skipping" lines on every commit.
    #
    # `is_tool` alone isn't sufficient on Windows: pip3 --user installs
    # land in %APPDATA%\Python\PythonXX\Scripts\, which isn't on the
    # default Git Bash PATH, so a freshly-installed ruff/black would
    # appear missing. Trust the install_* return values (True == we
    # just put it in place) in addition to the on-PATH check.
    just_installed = any(v is True for v in results.values())
    any_on_path = any(is_tool(t) for t in tools)
    if just_installed or any_on_path:
        # On Windows, warn if the just-installed tools aren't yet on
        # PATH so the user knows the hook will skip them at commit
        # time until they fix it.
        if is_windows() and just_installed and not any_on_path:
            scripts_hint = (
                "%APPDATA%\\Python\\PythonXX\\Scripts (pip3 --user) and/or "
                "%APPDATA%\\npm (npm -g)"
            )
            print_warning(
                "Tools were installed but none are on PATH. "
                f"Add {scripts_hint} to PATH so the pre-commit "
                "hook can find them."
            )
        print("")
        print(
            "Pre-commit hooks will run the installed tools automatically before each commit."
        )
        hook_result = setup_precommit_hooks(tracker)
        # Treat a hook-install hiccup as a warning, not a failure: the
        # hook is project-local to the dotfiles repo and not having it
        # doesn't break anything else, so don't trigger a full rollback
        # over it.
        if hook_result is False:
            print_warning(
                "Pre-commit hook setup failed; continuing without it. "
                "Re-run setup.py --dev-tools later to retry."
            )
            results["pre-commit-hook"] = None
        else:
            results["pre-commit-hook"] = hook_result
    else:
        print_hint("No validation tools installed; skipping pre-commit hook setup.")
        results["pre-commit-hook"] = None

    # Determine overall success
    # None = skipped (ok), False = failed, True = succeeded
    failures = [name for name, result in results.items() if result is False]

    if failures:
        print("")
        print(
            colors.WARNING
            + "Some tools failed to install: {}".format(", ".join(failures))
            + colors.END
        )
        return False
    else:
        print("")
        print(colors.OK + "✓ Development tools setup complete" + colors.END)
        return True


# Installation Verification
# ------------------------------------------------------------------------------


def verify_symlinks():
    """Verify all symlinks created during setup are valid."""
    symlinks_to_check = [
        (os.path.join(HOME_DIR, ".dotfiles"), BASE_DIR, True),  # Must exist
        (
            os.path.join(get_config()["DOTFILES_LOCAL_BIN_DIR"], "git-restack"),
            os.path.join(BASE_DIR, "git", "restack.py"),
            False,
        ),  # Optional
    ]

    # Add platform-specific symlinks
    if is_linux():
        symlinks_to_check.append(
            (
                os.path.join(HOME_DIR, ".settings_linux"),
                os.path.join(BASE_DIR, "dot.settings_linux"),
                False,
            )  # Optional
        )
    elif is_macos():
        symlinks_to_check.append(
            (
                os.path.join(HOME_DIR, ".settings_darwin"),
                os.path.join(BASE_DIR, "dot.settings_darwin"),
                False,
            )  # Optional
        )
    elif is_windows():
        symlinks_to_check.append(
            (
                os.path.join(HOME_DIR, ".settings_windows"),
                os.path.join(BASE_DIR, "dot.settings_windows"),
                False,
            )  # Optional
        )

    issues = []
    for target_path, expected_source, required in symlinks_to_check:
        # Check if exists
        if not os.path.lexists(target_path):
            if required:
                issues.append("{} does not exist".format(target_path))
            continue

        # Check if it's a symlink
        if os.path.islink(target_path):
            # Check if broken (symlink exists but target doesn't)
            if not os.path.exists(target_path):
                actual_source = os.readlink(target_path)
                issues.append(
                    "{} is a broken symlink (points to {})".format(
                        target_path, actual_source
                    )
                )
            # Check if readable
            elif not os.access(target_path, os.R_OK):
                issues.append("{} exists but is not readable".format(target_path))

    return issues


def verify_file_readability():
    """Verify critical files are readable."""
    files_to_check = [
        (os.path.join(BASE_DIR, "dot.bashrc"), True),  # Required
        (os.path.join(BASE_DIR, "utils.sh"), True),  # Required
        (os.path.join(BASE_DIR, "git", "utils.sh"), True),  # Required
        (os.path.join(BASE_DIR, "git", "config"), True),  # Required
    ]

    # Add platform-specific files
    if is_linux():
        files_to_check.append(
            (os.path.join(BASE_DIR, "dot.settings_linux"), False)  # Optional
        )
    elif is_macos():
        files_to_check.append(
            (os.path.join(BASE_DIR, "dot.settings_darwin"), False)  # Optional
        )
    elif is_windows():
        files_to_check.append(
            (os.path.join(BASE_DIR, "dot.settings_windows"), False)  # Optional
        )

    issues = []
    for filepath, required in files_to_check:
        if not os.path.exists(filepath):
            if required:
                issues.append("{} is missing".format(filepath))
        elif not os.access(filepath, os.R_OK):
            issues.append("{} is not readable".format(filepath))

    return issues


def verify_bash_syntax():
    """Verify bash files have valid syntax using bash -n."""
    if not is_tool("bash"):
        return []  # Can't check without bash

    bash_files = [
        os.path.join(BASE_DIR, "dot.bashrc"),
        os.path.join(BASE_DIR, "utils.sh"),
        os.path.join(BASE_DIR, "git", "utils.sh"),
    ]

    # Add platform-specific files
    if is_linux():
        bash_files.append(os.path.join(BASE_DIR, "dot.settings_linux"))
    elif is_macos():
        bash_files.append(os.path.join(BASE_DIR, "dot.settings_darwin"))
    elif is_windows():
        bash_files.append(os.path.join(BASE_DIR, "dot.settings_windows"))

    issues = []
    for filepath in bash_files:
        if not os.path.exists(filepath):
            continue  # Already reported in readability check

        try:
            # Use bash -n to check syntax without executing
            result = subprocess.run(
                ["bash", "-n", filepath], capture_output=True, text=True, timeout=5
            )

            if result.returncode != 0:
                # Clean up error message (remove "bash: " prefix if present)
                error_msg = result.stderr.strip()
                if error_msg.startswith("bash: "):
                    error_msg = error_msg[6:]
                issues.append(
                    "{} has syntax errors: {}".format(
                        os.path.basename(filepath), error_msg
                    )
                )
        except subprocess.TimeoutExpired:
            issues.append("{} syntax check timed out".format(filepath))
        except Exception as e:
            issues.append("{} syntax check failed: {}".format(filepath, str(e)))

    return issues


def verify_git_config():
    """Verify git configuration is valid."""
    if not is_tool("git"):
        return []  # Can't check without git

    issues = []

    # Check git config file exists
    git_config_path = os.path.join(BASE_DIR, "git", "config")
    if not os.path.exists(git_config_path):
        issues.append("git/config file missing")
        return issues

    # Check if included in global config
    try:
        result = subprocess.run(
            ["git", "config", "--global", "--get", "include.path"],
            capture_output=True,
            text=True,
            timeout=5,
        )

        if result.returncode != 0:
            issues.append("git include.path not configured")
        elif git_config_path not in result.stdout:
            issues.append("git include.path not pointing to {}".format(git_config_path))
    except subprocess.TimeoutExpired:
        issues.append("git config check timed out")
    except Exception as e:
        issues.append("git config check failed: {}".format(str(e)))

    return issues


def verify_installation():
    """
    Verify installation completed successfully.

    Returns:
        (bool, list): (success, list of issues)
    """
    print_installing_title("Verifying Installation")

    all_issues = []

    # Phase 1: Symlinks
    print("Checking symlinks...")
    issues = verify_symlinks()
    if issues:
        all_issues.extend(issues)
        for issue in issues:
            print_warning(issue)
    else:
        print(colors.OK + "✓ All symlinks valid" + colors.END)

    # Phase 2: File readability
    print("Checking file readability...")
    issues = verify_file_readability()
    if issues:
        all_issues.extend(issues)
        for issue in issues:
            print_error(issue)
    else:
        print(colors.OK + "✓ All files readable" + colors.END)

    # Phase 3: Bash syntax
    print("Checking bash syntax...")
    issues = verify_bash_syntax()
    if issues:
        all_issues.extend(issues)
        for issue in issues:
            print_error(issue)
    else:
        print(colors.OK + "✓ Bash files syntax valid" + colors.END)

    # Phase 4: Git config
    print("Checking git configuration...")
    issues = verify_git_config()
    if issues:
        all_issues.extend(issues)
        for issue in issues:
            print_warning(issue)
    else:
        print(colors.OK + "✓ Git configuration valid" + colors.END)

    # Summary
    if all_issues:
        print(
            "\n"
            + colors.FAIL
            + "Verification found {} issue(s):".format(len(all_issues))
            + colors.END
        )
        for issue in all_issues:
            print("  - " + issue)
        return False, all_issues
    else:
        print("\n" + colors.OK + "✓ Installation verification passed!" + colors.END)
        return True, []


def show_setup_summary(results):
    """Display a summary of setup results and provide guidance."""
    print("\n" + "=" * 50)
    print("Setup Summary")
    print("=" * 50)

    status_symbols = {True: "✓", False: "✗", None: "⊘"}
    status_labels = {True: "SUCCESS", False: "FAILED", None: "SKIPPED"}

    for name, result in results.items():
        symbol = status_symbols.get(result, "?")
        label = status_labels.get(result, "UNKNOWN")
        print("{} {}: {}".format(symbol, name.capitalize(), label))

    failures = [name for name, result in results.items() if result is False]
    if failures:
        print("\n" + colors.FAIL + "Action Required:" + colors.END)
        for name in failures:
            if name == "git":
                print("  - Install git and re-run setup.py")
            elif name == "mozilla":
                print(
                    "  - Check mozilla tools (cargo, etc.) and re-run setup.py --mozilla"
                )
            elif name == "dev-tools":
                print(
                    "  - Check tool installation errors above and re-run setup.py --dev-tools"
                )
                print(
                    "    Or install tools manually and run setup.py --dev-tools again"
                )
            else:
                print("  - Fix {} issues above and re-run setup.py".format(name))
        print(
            "\n"
            + colors.FAIL
            + "Setup completed with errors. Fix the issues above and re-run."
            + colors.END
        )
    else:
        if POST_SETUP_REMINDERS:
            print(
                "\n"
                + colors.OK
                + "All requested steps ran, but some parts were skipped; "
                "see Next steps below."
                + colors.END
            )
        else:
            print("\n" + colors.OK + "All steps completed successfully!" + colors.END)

    if POST_SETUP_REMINDERS:
        print("\n" + colors.WARNING + "Next steps:" + colors.END)
        for reminder in POST_SETUP_REMINDERS:
            print("  - " + reminder)


# ============================================================================
# Claude Code Security Hooks
# ============================================================================

# One script serves both Claude Code and Codex (``--codex`` on the latter).
SECURITY_HOOK_SCRIPT = os.path.join(BASE_DIR, "agent-hooks", "security-read-blocker.py")


def _is_security_hook_entry(entry):
    """True if a PreToolUse matcher group runs our security-read-blocker.py."""
    return any(
        "security-read-blocker.py" in str(h.get("command", ""))
        for h in entry.get("hooks", [])
    )


def _read_hook_config(path):
    """Parse a JSON config file: {} if it is missing, None if it is unusable."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            config = json.load(f)
        if not isinstance(config, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print_error(f"Cannot read {path}: {e}")
        return None
    return config


def _write_hook_config(path, config, backup_suffix):
    """Back up path, then replace it atomically.

    Writes through a symlink and keeps the file's mode: ~/.claude.json and
    settings.json can hold secrets, so a new file is private to the user.
    """
    target = os.path.realpath(path)
    temp_file = target + ".tmp"
    with open(
        temp_file,
        "w",
        encoding="utf-8",
        errors="backslashreplace",  # a lone surrogate becomes its JSON escape
        newline="\n",
        opener=lambda name, flags: os.open(name, flags, 0o600),
    ) as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
        f.write("\n")
    if os.path.exists(target):
        shutil.copymode(target, temp_file)
        shutil.copy(target, path + backup_suffix)
        print_hint(f"Backed up {path} to: {path}{backup_suffix}")
    os.replace(temp_file, target)


def _put_security_hook(config, group):
    """Add our PreToolUse group to config and return its index.

    An earlier copy is replaced where it stands: Codex keys its approval by
    the group's position, so moving it would cost the user a re-approval.
    """
    groups = config.setdefault("hooks", {}).setdefault("PreToolUse", [])
    ours = [i for i, g in enumerate(groups) if _is_security_hook_entry(g)]
    if not ours:
        groups.append(group)
        return len(groups) - 1
    groups[ours[0]] = group
    for i in reversed(ours[1:]):
        del groups[i]
    return ours[0]


def _drop_security_hook(config):
    """Remove our PreToolUse groups from config and return how many there were."""
    hooks = config.get("hooks") or {}
    groups = hooks.get("PreToolUse") or []
    kept = [g for g in groups if not _is_security_hook_entry(g)]
    if len(kept) == len(groups):
        return 0
    if kept:
        hooks["PreToolUse"] = kept
    else:
        del hooks["PreToolUse"]
        if not hooks:
            del config["hooks"]
    return len(groups) - len(kept)


def get_claude_settings_file():
    """Claude Code's user settings, the only user-level file it reads hooks from."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(
        get_home_dir(), ".claude"
    )
    return os.path.join(normalize_path(config_dir), "settings.json")


def get_claude_state_file():
    """~/.claude.json, where we used to put the hook. Claude Code ignores hooks there."""
    return os.path.join(get_home_dir(), ".claude.json")


def _claude_security_hook_entry(hook_path):
    """The PreToolUse matcher group we put in Claude Code's settings.

    Claude Code runs the command with sh, or on Windows with Git Bash or
    PowerShell. Neither of those runs a .py file reliably, and Git Bash eats
    unquoted backslashes.
    """
    if is_windows():
        command = 'python "{}"'.format(hook_path.replace("\\", "/"))
    else:
        command = shlex.quote(hook_path)
    return {
        "matcher": "Read|Bash|Grep|Glob",
        "hooks": [{"type": "command", "command": command, "timeout": 5}],
    }


def claude_security_init(tracker, dry_run=False):
    """
    Install Claude Code security hooks (system-wide).
    Merges a PreToolUse group into ``~/.claude/settings.json`` without
    touching other hooks or settings.

    The hook command points directly at the in-repo script
    ``<repo>/agent-hooks/security-read-blocker.py``. No deployed copy or
    extra ``$HOME`` directory is created. Block events are appended
    to ``~/.claude/security-blocks.log``.

    Earlier versions registered the hook in ``~/.claude.json``, where Claude
    Code never looks for hooks, so it never ran. That entry is removed.
    """
    print_title("Claude Code Security Hooks")

    hook_path = SECURITY_HOOK_SCRIPT
    settings_file = get_claude_settings_file()
    state_file = get_claude_state_file()
    group = _claude_security_hook_entry(hook_path)
    legacy_dir = os.path.join(get_home_dir(), ".dotfiles-claude-hooks")
    log_file = os.path.join(get_home_dir(), ".claude", "security-blocks.log")

    if dry_run:
        print(f"\n{colors.HINT}DRY RUN MODE - Would perform these actions:{colors.END}")
        print(f"  - Use hook script in-place: {hook_path}")
        if os.path.exists(settings_file):
            print(
                f"  - Backup: {settings_file} -> {settings_file}.backup-claude-security"
            )
            print(f"  - Merge security hook into: {settings_file}")
        else:
            print(f"  - Create: {settings_file} with security hook")
        if _drop_security_hook(_read_hook_config(state_file) or {}):
            print(f"  - Remove the old entry, which never ran, from: {state_file}")
        if os.path.isdir(legacy_dir):
            print(f"  - Clean up legacy dir: {legacy_dir}")

        print(f"\n{colors.HINT}Would add to {settings_file}:{colors.END}")
        print(json.dumps({"hooks": {"PreToolUse": [group]}}, indent=2))
        print(f"\n{colors.HINT}Run without --dry-run to apply changes{colors.END}")
        return True

    # 1. Verify the in-repo hook is present.
    if not os.path.exists(hook_path):
        print_error(f"Hook script not found: {hook_path}")
        return False

    # 2. Merge the hook into the settings.
    settings = _read_hook_config(settings_file)
    if settings is None:
        return False
    _put_security_hook(settings, group)
    os.makedirs(os.path.dirname(settings_file), exist_ok=True)
    _write_hook_config(settings_file, settings, ".backup-claude-security")

    # 3. Drop the entry earlier versions left in ~/.claude.json. Running
    # Claude Code sessions write that file too, so touch it only if needed.
    state = _read_hook_config(state_file)
    if state and _drop_security_hook(state):
        _write_hook_config(state_file, state, ".backup-claude-security")
        print_hint(f"Removed the old entry, which never ran, from {state_file}")

    # 4. Migrate away from the legacy ~/.dotfiles-claude-hooks/ directory
    # if a previous install left it behind. Move any existing log file
    # into ~/.claude/ so audit history is preserved.
    if os.path.isdir(legacy_dir):
        legacy_script = os.path.join(legacy_dir, "security-read-blocker.py")
        legacy_log = os.path.join(legacy_dir, "security-blocks.log")
        if os.path.lexists(legacy_script):
            os.unlink(legacy_script)
        if os.path.exists(legacy_log) and not os.path.exists(log_file):
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            shutil.move(legacy_log, log_file)
            print_hint(f"Moved legacy log to {log_file}")
        try:
            os.rmdir(legacy_dir)
            print_hint(f"Removed legacy directory: {legacy_dir}")
        except OSError:
            print_warning(f"Legacy dir {legacy_dir} is non-empty; left in place")

    print("✓ Claude Code security hooks installed")
    print_hint(f"  Hook script:   {hook_path}")
    print_hint(f"  Settings file: {settings_file}")
    print_hint(f"  Log file:      {log_file} (created on first block)")
    print_hint("  Run /hooks in Claude Code to check it; restart if it is not listed")

    return True


def claude_security_remove(dry_run=False):
    """Remove Claude Code security hooks from its settings and ~/.claude.json."""
    print_title("Remove Claude Security Hooks")

    ok = True
    removed_count = 0
    for path in (get_claude_settings_file(), get_claude_state_file()):
        config = _read_hook_config(path)
        if config is None:
            ok = False
            continue
        count = _drop_security_hook(config)
        if not count:
            continue
        removed_count += count
        if dry_run:
            print(f"  Would back up: {path} -> {path}.backup-before-removal")
            print(f"  Would remove {count} security hook(s) from: {path}")
        else:
            _write_hook_config(path, config, ".backup-before-removal")

    if removed_count == 0:
        print_hint("No security hooks found to remove")
    elif dry_run:
        print(f"\n{colors.HINT}Run without --dry-run to apply changes{colors.END}")
    else:
        print(f"✓ Removed {removed_count} security hook(s)")

    return ok


def show_claude_hooks():
    """Show the user-level Claude Code hooks with source identification."""
    print_title("Current Claude Hooks")

    settings_file = get_claude_settings_file()
    config = _read_hook_config(settings_file)
    if config is None:
        return False

    if not config.get("hooks"):
        print_hint(f"No hooks configured in {settings_file}")
    else:
        print(f"Hooks in {settings_file}:")
        print("=" * 60)

        for event_name, hook_entries in config["hooks"].items():
            print(f"\n{colors.HEADER}{event_name}:{colors.END}")

            for i, entry in enumerate(hook_entries):
                matcher = entry.get("matcher", "N/A")
                print(f"  [{i+1}] Matcher: {colors.OK}{matcher}{colors.END}")

                for j, hook in enumerate(entry.get("hooks", [])):
                    command = hook.get("command", "")
                    timeout = hook.get("timeout", 60)
                    hook_type = hook.get("type", "command")

                    # Identify source
                    source = "Unknown"
                    if "security-read-blocker.py" in command:
                        source = f"{colors.WARNING}DOTFILES (security){colors.END}"
                    elif ".dotfiles-claude-hooks" in command:
                        source = f"{colors.WARNING}DOTFILES{colors.END}"

                    print(f"      Hook {j+1}:")
                    print(f"        Type:    {hook_type}")
                    print(f"        Command: {command}")
                    print(f"        Timeout: {timeout}s")
                    print(f"        Source:  {source}")

        print("\n" + "=" * 60)

    state_file = get_claude_state_file()
    if _drop_security_hook(_read_hook_config(state_file) or {}):
        print_warning(
            f"{state_file} still has the security hook, but Claude Code ignores "
            "hooks there. Re-run `python setup.py --claude-security`."
        )

    return True


# ============================================================================
# Codex Security Hooks
# ============================================================================

# Codex has no Read/Grep/Glob tools: file access goes through shell
# commands, which all reach PreToolUse hooks as tool_name "Bash" with
# tool_input.command (codex-rs core/src/tools/handlers/unified_exec/).
# A matcher of only [A-Za-z0-9_|] is an exact, not regex, match.
CODEX_SECURITY_MATCHER = "Bash"
CODEX_SECURITY_TIMEOUT = 5
CODEX_SECURITY_LOG = "security-blocks.log"


def _codex_security_hook_entry(hook_path):
    """The PreToolUse matcher group we put in ``$CODEX_HOME/hooks.json``.

    Codex hands a hook command to a login shell on Unix (where the script's
    shebang works) and to cmd.exe on Windows (where it doesn't).
    """
    if is_windows():
        command = f'python "{hook_path}" --codex'
    else:
        command = f"{shlex.quote(hook_path)} --codex"
    return {
        "matcher": CODEX_SECURITY_MATCHER,
        "hooks": [
            {"type": "command", "command": command, "timeout": CODEX_SECURITY_TIMEOUT}
        ],
    }


def codex_hook_trust_hash(event_key, group):
    """The ``trusted_hash`` Codex records when /hooks approves ``group``.

    Mirrors ``hook_hash()`` in codex-rs hooks/src/engine/discovery.rs:
    sha256 over key-sorted compact JSON of the event's snake_case label plus
    the matcher group, with unset optional fields omitted and ``async``
    always present. Handles one command handler per group, which is all we
    install.
    """
    identity = {
        "event_name": event_key,
        "matcher": group["matcher"],
        "hooks": [{"async": False, **handler} for handler in group["hooks"]],
    }
    blob = json.dumps(
        identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def codex_security_hook_trusted(hooks_file, group_index, group):
    """Whether Codex will run our hook: True, False, or None if unknown.

    Codex skips a user hook until /hooks approves it, and treats it as
    modified (skipped again) once its command, matcher or timeout changes.
    Approval lives in ``$CODEX_HOME/config.toml`` under
    ``[hooks.state."<hooks.json path>:pre_tool_use:<group>:<handler>"]``.
    """
    try:
        import tomllib
    except ModuleNotFoundError:
        return None

    config_file = os.path.join(get_codex_home(), "config.toml")
    try:
        with open(config_file, "rb") as f:
            config = tomllib.load(f)
    except FileNotFoundError:
        return False
    except (OSError, tomllib.TOMLDecodeError):
        return None

    key = f"{os.path.abspath(hooks_file)}:pre_tool_use:{group_index}:0"
    state = config.get("hooks", {}).get("state", {}).get(key, {})
    return state.get("enabled") is not False and state.get(
        "trusted_hash"
    ) == codex_hook_trust_hash("pre_tool_use", group)


def codex_security_init(tracker, dry_run=False):
    """
    Install the security hook for Codex (all projects).
    Merges a PreToolUse group into ``$CODEX_HOME/hooks.json`` without
    touching other hooks.

    Like the Claude hook, the command runs the in-repo script directly.
    Codex then skips it until the user approves it in /hooks, so this
    reports whether that approval is on record and reminds the user if not.
    """
    print_title("Codex Security Hooks")

    hook_path = SECURITY_HOOK_SCRIPT
    codex_home = get_codex_home()
    hooks_file = os.path.join(codex_home, "hooks.json")
    group = _codex_security_hook_entry(hook_path)

    # ~/.codex belongs to Codex, which creates it on first run.
    if not os.path.isdir(codex_home):
        print_hint(
            f"Skipping: {codex_home} not found (Codex not set up). "
            "Re-run with --codex-security after running Codex once."
        )
        return None

    if dry_run:
        print(f"\n{colors.HINT}DRY RUN MODE - Would perform these actions:{colors.END}")
        print(f"  1. Use hook script in-place: {hook_path}")
        if os.path.exists(hooks_file):
            print(f"  2. Backup: {hooks_file} -> {hooks_file}.backup-codex-security")
            print(f"  3. Merge security hook into: {hooks_file}")
        else:
            print(f"  2. Create: {hooks_file} with security hook")
        print(f"\n{colors.HINT}Would add to {hooks_file}:{colors.END}")
        print(json.dumps({"hooks": {"PreToolUse": [group]}}, indent=2))
        print(f"\n{colors.HINT}Run without --dry-run to apply changes{colors.END}")
        return True

    if not os.path.exists(hook_path):
        print_error(f"Hook script not found: {hook_path}")
        return False

    config = _read_hook_config(hooks_file)
    if config is None:
        return False
    index = _put_security_hook(config, group)
    _write_hook_config(hooks_file, config, ".backup-codex-security")

    log_file = os.path.join(codex_home, CODEX_SECURITY_LOG)
    print("✓ Codex security hook installed")
    print_hint(f"  Hook script: {hook_path}")
    print_hint(f"  Hooks file:  {hooks_file}")
    print_hint(f"  Log file:    {log_file} (created on first block)")

    trusted = codex_security_hook_trusted(hooks_file, index, group)
    if trusted:
        print_hint("  Approved in Codex /hooks; restart Codex if it is running")
    else:
        if trusted is None:
            state = "Could not confirm the hook is approved in Codex"
        else:
            state = "Codex will not run the security hook until you approve it"
        print_warning(
            f"{state}: start `codex`, run /hooks, and trust the PreToolUse "
            f"entry from {hooks_file}",
            remind=f"{state}: run /hooks in `codex` and trust the PreToolUse "
            f"entry from {hooks_file}.",
        )

    return True


def codex_security_remove(dry_run=False):
    """Remove the Codex security hook from ``$CODEX_HOME/hooks.json``."""
    print_title("Remove Codex Security Hooks")

    hooks_file = os.path.join(get_codex_home(), "hooks.json")

    if not os.path.exists(hooks_file):
        print_hint(f"No Codex hooks file at {hooks_file}")
        return True

    if dry_run:
        print(f"\n{colors.HINT}DRY RUN MODE - Would perform these actions:{colors.END}")
        print(f"  1. Backup: {hooks_file} → {hooks_file}.backup-before-removal")
        print(f"  2. Remove security hook from: {hooks_file}")
        print(f"\n{colors.HINT}Run without --dry-run to apply changes{colors.END}")
        return True

    config = _read_hook_config(hooks_file)
    if config is None:
        return False
    removed_count = _drop_security_hook(config)
    if removed_count == 0:
        print_hint("No security hooks found to remove")
        return True

    _write_hook_config(hooks_file, config, ".backup-before-removal")
    if not config:
        os.remove(hooks_file)

    print(f"✓ Removed {removed_count} security hook(s)")
    print_hint("Restart Codex for changes to take effect")
    return True


# ============================================================================
# Firefox Claude Settings (Project-local)
# ============================================================================

FIREFOX_CLAUDE_OVERLAY = os.path.join(BASE_DIR, "mozilla", "firefox", "dot.claude")
FIREFOX_CODEX_OVERLAY = os.path.join(BASE_DIR, "mozilla", "firefox", "dot.codex")
MEDIA_SKILLS_DIR = os.path.join(BASE_DIR, "mozilla", "firefox", "media-skills")
MEDIA_SKILLS_EXCLUDE = {"Template", "shared", ".git", ".github", "LICENSE", "README.md"}
ALWU_CLAUDE_SKILLS_DIR = os.path.join(
    BASE_DIR, "mozilla", "firefox", "alwu-claude-skills"
)
ALWU_CLAUDE_SKILLS_EXCLUDE = {
    ".git",
    ".github",
    ".githooks",
    "CLAUDE.md",
    "README.md",
    # Upstream's own machine bootstrap: hardcodes macOS/Apple Silicon and
    # /opt/homebrew, and installs someone else's account keys. Its triggers
    # ("set up my machine", "new machine setup") are generic enough to fire
    # on this repo's own setup.py work, so keep it out of the install set.
    "personal-first-setup",
}
# Rename skills during install: {"original-name": "installed-name"}.
# The fx-bug-toolkit plugin (installed separately, outside setup.py) now owns
# /triage, /analyze-profile, /bug-start, /source-links, /spec-check,
# /update-investigation (+ /review, /check-log). Upstream dropped those skills
# from alwu-claude-skills so the unqualified /<name> resolves to the plugin.
# The personal skills installed here keep distinct names, so none collide with
# the plugin and personal skills always resolve by their own name.
ALWU_CLAUDE_SKILLS_RENAME = {
    # sec-approval also ships in media-skills; rename the alwu copy so the
    # media-skills /sec-approval keeps the canonical name. Not a plugin clash.
    "sec-approval": "sec-approval-draft",
}
# Same shape as the alwu map. media-skills sit at lower priority than personal
# skills, so when a media-skill's SKILL.md `name:` collides with a personal
# skill's `name:` field the media-skill silently loses. The rename
# materializes a copy with the SKILL.md `name:` rewritten so both coexist.
# Self-mapping (key == value) is the common case here: only the SKILL.md
# `name:` needs rewriting; the install directory keeps its source name.
MEDIA_SKILLS_RENAME = {
    # SKILL.md `name: triage` collides with the personal triage skill.
    "media-bug-triage-v2": "media-bug-triage-v2",
}
CODEX_RUMINATION_PROFILE_NAME = "rumination"
CODEX_RUMINATION_PROFILE_FILE = f"{CODEX_RUMINATION_PROFILE_NAME}.config.toml"


def get_user_input(prompt, default=""):
    """Get text input from user with optional default."""
    if DRY_RUN:
        return default
    if not is_interactive():
        return default
    try:
        result = input(prompt).strip()
        return result if result else default
    except (EOFError, KeyboardInterrupt):
        print()
        return default


def _is_our_source(link_target):
    """Does this symlink target belong to something setup.py installs?"""
    markers = (
        FIREFOX_CLAUDE_OVERLAY,
        FIREFOX_CODEX_OVERLAY,
        ALWU_CLAUDE_SKILLS_DIR,
        MEDIA_SKILLS_DIR,
        ".dotfiles",
    )
    return any(m in link_target for m in markers)


def _symlink_target_is_empty(path):
    """True when the resolved target of ``path`` exists but has no content."""
    if not os.path.exists(path):
        return False
    try:
        if os.path.isdir(path):
            return not os.listdir(path)
        return os.path.getsize(path) == 0
    except OSError:
        return False


def _rewrite_skill_name(content, new_name):
    """Rewrite the YAML frontmatter ``name:`` field in SKILL.md content.

    Claude Code identifies a skill by the ``name:`` field, not the directory
    name — so renaming the install directory alone is not enough to avoid a
    collision with another skill that declares the same name. This rewrites
    the frontmatter so the rename actually takes effect.

    Returns the original content unchanged if there is no frontmatter to edit.
    """
    if not content.startswith("---\n"):
        return content
    end = content.find("\n---\n", 4)
    if end == -1:
        return content
    frontmatter = content[4:end]
    body = content[end + 5 :]
    lines = frontmatter.splitlines()
    rewritten = False
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("name:"):
            indent = line[: len(line) - len(stripped)]
            lines[i] = f"{indent}name: {new_name}"
            rewritten = True
            break
    if not rewritten:
        lines.insert(0, f"name: {new_name}")
    return "---\n" + "\n".join(lines) + "\n---\n" + body


def _materialize_renamed_skill(src_dir, dst_dir, install_name):
    """Create ``dst_dir`` for a renamed skill.

    ``SKILL.md`` is materialized as a real file with its ``name:`` field
    rewritten to ``install_name``; all other entries are symlinked from
    ``src_dir``. A pure symlink won't work because Claude reads the skill
    name from the file's frontmatter, not the directory it lives in.
    """
    os.makedirs(dst_dir)
    for entry in sorted(os.listdir(src_dir)):
        src_entry = os.path.join(src_dir, entry)
        dst_entry = os.path.join(dst_dir, entry)
        if (
            entry == "SKILL.md"
            and os.path.isfile(src_entry)
            and not os.path.islink(src_entry)
        ):
            with open(src_entry, encoding="utf-8") as f:
                content = f.read()
            with open(dst_entry, "w", encoding="utf-8") as f:
                f.write(_rewrite_skill_name(content, install_name))
        else:
            os.symlink(src_entry, dst_entry)


def _has_materialized_skill_md(dst_dir):
    """True if ``dst_dir`` has the structure setup.py materializes.

    Signature: a real directory (not a symlink) holding a ``SKILL.md``
    regular file. This is the shape produced by
    ``_materialize_renamed_skill`` — the ``name:`` field is rewritten into a
    real file while sibling entries are symlinked. It does not, on its own,
    prove ownership; pair it with a managed ``.gitignore`` entry for that.
    """
    if not os.path.isdir(dst_dir) or os.path.islink(dst_dir):
        return False
    skill_md = os.path.join(dst_dir, "SKILL.md")
    return os.path.isfile(skill_md) and not os.path.islink(skill_md)


def _is_materialized_skill(dst_dir, install_name):
    """True if ``dst_dir`` looks like a *current* setup.py-installed rename.

    Signature: directory name is one of the rename targets (alwu or
    media-skills) AND it has the materialized structure (real directory with
    a SKILL.md regular file). A materialized directory whose name is no
    longer a rename target is a ghost (see ``cleanup_stale_skills``), not a
    live skill.
    """
    rename_targets = set(ALWU_CLAUDE_SKILLS_RENAME.values()) | set(
        MEDIA_SKILLS_RENAME.values()
    )
    if install_name not in rename_targets:
        return False
    return _has_materialized_skill_md(dst_dir)


def ensure_target_core_symlinks(target_dir, dry_run=False):
    """Ensure ``core.symlinks=true`` in the target git repo.

    Git for Windows ships with system-level ``core.symlinks=false``. When a
    branch tracks symlink-typed entries (mode 120000) — e.g. a private
    ``claude-settings`` branch with the installed ``.claude/skills/*`` symlinks
    committed — a fresh worktree of that branch checks them out as plain text
    files containing the link target string, not as actual symlinks. Claude
    Code then can't follow them and the skills silently disappear in every
    worktree except the one ``setup.py`` ran in.

    Setting ``core.symlinks=true`` in the repo's local config (shared across
    every worktree of the repo, both primary and linked) prevents that. The
    flag changes how *future* checkouts materialize symlink blobs; existing
    pseudo-symlink files in already-checked-out worktrees still need a
    manual ``git checkout -- .claude/`` to re-materialize. No-op if the
    target isn't a git checkout or the value is already true. Local-only —
    never touches global/system git config.
    """
    # ``.git`` is a directory in the primary checkout and a file pointing
    # back to the main repo in linked worktrees (`git worktree add`). Either
    # is fine — both share the same local config we want to update.
    git_marker = os.path.join(target_dir, ".git")
    if not os.path.exists(git_marker):
        return  # Not a git checkout; nothing to configure.

    try:
        result = subprocess.run(
            ["git", "-C", target_dir, "config", "--local", "--get", "core.symlinks"],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        print_warning(
            "git not found on PATH; skipping core.symlinks check for " f"{target_dir}"
        )
        return

    current = result.stdout.strip().lower() if result.returncode == 0 else ""
    if current == "true":
        return

    label = (
        current or "unset (falls back to system default, typically false on Windows)"
    )
    if dry_run:
        print(
            f"  Would run: git -C {target_dir} config core.symlinks true "
            f"(currently: {label})"
        )
        return

    try:
        subprocess.run(
            ["git", "-C", target_dir, "config", "core.symlinks", "true"],
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        print_warning(
            f"Failed to set core.symlinks=true in {target_dir}: {e}\n"
            f"  Run manually: git -C {target_dir} config core.symlinks true"
        )
        return

    print(f"Set core.symlinks=true in {target_dir} (was {label})")
    print_hint(
        "  Without this, worktrees of this repo would check out tracked\n"
        "  symlinks (e.g. .claude/skills/* or .codex/skills/*) as plain text files containing\n"
        "  the link target — agent tools can't follow those, so skills\n"
        "  disappear in every other worktree.\n"
        "  Existing worktrees with broken pseudo-symlinks can be repaired\n"
        "  by deleting the offending files and running:\n"
        "    git -C <worktree> checkout -- .claude/ .codex/"
    )


def verify_overlay_commitable(target_dir):
    """Pre-commit checks for ``_commit_overlay``.

    Returns True if the commit may proceed; False on hard blockers.

    On Windows, the commit stores mode-120000 (symlink) entries — same
    as POSIX — so the committed branch must be checkout-able from
    *every* shell on the machine, not just the (possibly elevated)
    install session. The only Windows configuration that guarantees
    this is Developer Mode enabled in the registry; we refuse the
    commit otherwise with a clear message. POSIX has no equivalent
    concept; the function is effectively a no-op there beyond the
    defensive core.symlinks re-check.
    """
    # Defensive: make sure core.symlinks is still true. The install
    # set it earlier; this catches the case where it got unset between
    # install and commit.
    ensure_target_core_symlinks(target_dir)

    if not can_create_symlinks(probe_dir=target_dir):
        print_error(
            f"Cannot create symlinks in {target_dir} right now — the\n"
            "  installed overlay symlinks are likely broken. Re-run\n"
            "  setup.py from a shell with symlink privilege (Developer\n"
            "  Mode on, or elevated)."
        )
        return False

    if is_windows() and not is_windows_dev_mode_enabled():
        if is_windows_elevated():
            print_error(
                "Refusing to commit: setup.py is running elevated, so\n"
                "  this process can create symlinks, but Windows Developer\n"
                "  Mode is OFF system-wide. The committed overlay\n"
                "  would store symlink entries (mode 120000) that fail to\n"
                "  check out from non-elevated shells. Enable Developer\n"
                "  Mode (Settings -> System -> For developers -> Developer\n"
                "  Mode), restart the shell, and re-run."
            )
        else:
            print_error(
                "Refusing to commit: Windows Developer Mode is OFF\n"
                "  system-wide. The committed overlay would store\n"
                "  symlink entries (mode 120000) that cannot be checked\n"
                "  out without symlink privilege. Enable Developer Mode\n"
                "  (Settings -> System -> For developers -> Developer\n"
                "  Mode) and re-run."
            )
        return False

    return True


POST_CHECKOUT_HOOK_MARKER_BEGIN = (
    "# === dotfiles setup.py managed post-checkout (firefox-claude) BEGIN ==="
)
POST_CHECKOUT_HOOK_MARKER_END = (
    "# === dotfiles setup.py managed post-checkout (firefox-claude) END ==="
)
POST_CHECKOUT_HOOK_BODY = """\
# Re-materialize mode-120000 entries under .claude/ or .codex/ that git failed to
# create as symlinks. On Windows, Git for Windows' CreateSymbolicLinkW
# intermittently returns ERROR_ACCESS_DENIED for absolute-path symlink
# blobs even when Developer Mode is on, while MSYS's `ln -s` (which
# this hook uses) succeeds in the same shell. The hook is idempotent
# and a no-op when there's nothing to repair.
[ "$3" = "1" ] || exit 0    # branch checkouts only
_count=0
while IFS= read -r line; do
    case "$line" in "120000 "*) ;; *) continue ;; esac
    blob=$(printf '%s' "$line" | awk '{print $3}')
    path=$(printf '%s' "$line" | cut -f2)
    [ -L "$path" ] && continue
    target=$(git cat-file -p "$blob" 2>/dev/null) || continue
    mkdir -p "$(dirname "$path")"
    [ -e "$path" ] && rm -rf "$path"
    if ln -s "$target" "$path" 2>/dev/null; then
        _count=$((_count + 1))
    fi
done <<EOF
$(git ls-tree -r HEAD -- .claude/ .codex/ 2>/dev/null)
EOF
if [ "$_count" -gt 0 ]; then
    echo "post-checkout: re-materialized $_count agent overlay symlinks via ln -s" \\
         "(git's own symlink creation failed; this is expected on Windows" \\
         "and the working tree is now correct)."
fi
"""


def _build_post_checkout_managed_block():
    return (
        f"{POST_CHECKOUT_HOOK_MARKER_BEGIN}\n"
        f"{POST_CHECKOUT_HOOK_BODY}"
        f"{POST_CHECKOUT_HOOK_MARKER_END}\n"
    )


def install_post_checkout_hook(target_dir, dry_run=False):
    """Install a Windows-only post-checkout hook that re-materializes
    mode-120000 entries under .claude/ or .codex/ via ``ln -s`` after every branch
    checkout. Works around Git for Windows' CreateSymbolicLinkW
    intermittently failing with Permission denied on absolute-path
    symlink blobs (see the hook body docstring for details).

    No-op on POSIX (git checkout works correctly there) and on
    non-git directories. Idempotent: if a managed block is already
    present (matching the BEGIN/END markers), it's replaced; otherwise
    the block is appended (preserving any pre-existing hook content).
    """
    if not is_windows():
        return
    git_marker = os.path.join(target_dir, ".git")
    if not os.path.exists(git_marker):
        return

    hooks_dir = os.path.join(target_dir, ".git", "hooks")
    hook_path = os.path.join(hooks_dir, "post-checkout")
    managed_block = _build_post_checkout_managed_block()

    existing = ""
    if os.path.isfile(hook_path):
        with open(hook_path, "r", encoding="utf-8", newline="") as f:
            existing = f.read()

    begin = POST_CHECKOUT_HOOK_MARKER_BEGIN
    end = POST_CHECKOUT_HOOK_MARKER_END
    if begin in existing and end in existing:
        # Replace the existing managed block in place.
        before, _, rest = existing.partition(begin)
        _, _, after = rest.partition(end)
        # Drop the trailing newline after the END marker if any, to
        # avoid stacking newlines on repeated installs.
        after = after.lstrip("\n")
        new_content = before + managed_block + (("\n" + after) if after else "")
        action = "Updated managed post-checkout block"
    elif existing.strip():
        # Preserve user content; append our managed block at the end.
        sep = "" if existing.endswith("\n") else "\n"
        new_content = existing + sep + "\n" + managed_block
        action = "Appended managed post-checkout block"
    else:
        new_content = "#!/bin/sh\n\n" + managed_block
        action = "Installed post-checkout hook"

    if dry_run:
        print(f"  Would {action.lower()}: {hook_path}")
        return

    os.makedirs(hooks_dir, exist_ok=True)
    with open(hook_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(new_content)
    try:
        st = os.stat(hook_path)
        os.chmod(hook_path, st.st_mode | 0o755)
    except OSError:
        pass
    print(f"{action}: {hook_path}")


def ensure_submodule_populated(submodule_path, label, dry_run=False):
    """Return True if ``submodule_path`` exists and has content.

    An uninitialized git submodule looks like an empty directory: ``isdir`` is
    True but ``listdir`` is empty. In that case, attempt
    ``git submodule update --init`` so the install can proceed without the
    user noticing skills were silently skipped. On failure, warn with the
    manual command and return False so the caller treats the source as empty.
    """
    if not os.path.isdir(submodule_path):
        return False
    try:
        if os.listdir(submodule_path):
            return True
    except OSError:
        return False

    if dry_run:
        print(
            f"  Note: submodule '{label}' is uninitialized; would run "
            f"'git submodule update --init {submodule_path}' before linking."
        )
        return False

    print_warning(
        f"Submodule '{label}' is uninitialized; running "
        f"'git submodule update --init'..."
    )
    try:
        subprocess.run(
            ["git", "submodule", "update", "--init", submodule_path],
            cwd=BASE_DIR,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        print_warning(
            f"Failed to initialize submodule '{label}': {e}\n"
            f"  Run manually: git submodule update --init {submodule_path}"
        )
        return False

    try:
        return bool(os.listdir(submodule_path))
    except OSError:
        return False


def cleanup_stale_skills(target_skills_dir, target_dir, dry_run=False):
    """
    Remove stale skill entries that ``setup.py`` itself installed previously.

    Only these are removed:
      * broken symlinks whose target path is under one of our managed
        sources (dotfiles overlay, alwu-claude-skills, media-skills). Broken
        symlinks that point elsewhere are reported but preserved.
      * empty directories whose ``.claude/skills/<name>/`` entry is tracked
        in our managed section of the target's .gitignore (i.e. we created
        the placeholder).

    Everything else — self-contained skill directories the user populated,
    symlinks to external sources, broken symlinks to paths outside our
    managed tree — is left alone and reported so the user knows what's
    there and where it came from.

    The matching ``.claude/skills/<name>/`` entry in .gitignore is removed
    for anything we do clean up.
    """
    if not os.path.isdir(target_skills_dir):
        return []

    managed_entries = _read_our_entries(os.path.join(target_dir, ".gitignore"))

    stale_names = []
    external = []  # (label, path) tuples — informational only
    for name in sorted(os.listdir(target_skills_dir)):
        path = os.path.join(target_skills_dir, name)
        entry = f".claude/skills/{name}/"

        if os.path.islink(path):
            link_target = os.readlink(path)
            broken = not os.path.exists(path)
            ours = _is_our_source(link_target)
            if broken and ours:
                if dry_run:
                    print(f"  Would remove broken symlink: {path}")
                else:
                    os.unlink(path)
                    print(f"Removed broken symlink: {path}")
                stale_names.append(name)
            elif broken:
                external.append((f"broken symlink -> {link_target}", path))
            elif not ours:
                empty_note = (
                    " (target is empty)" if _symlink_target_is_empty(path) else ""
                )
                external.append(
                    (f"external symlink -> {link_target}{empty_note}", path)
                )
            elif _symlink_target_is_empty(path):
                # Managed symlink with an empty source — flag but don't touch;
                # the source may be a submodule that isn't initialised yet.
                external.append((f"managed symlink -> {link_target} (empty)", path))
            # Live, populated symlinks into our managed sources: nothing to do.
        elif os.path.isdir(path):
            if not os.listdir(path) and entry in managed_entries:
                if dry_run:
                    print(f"  Would remove empty directory: {path}")
                else:
                    os.rmdir(path)
                    print(f"Removed empty directory: {path}")
                stale_names.append(name)
            elif _is_materialized_skill(path, name):
                # Managed: a renamed skill (alwu or media) materialized at
                # install time, still a current rename target.
                pass
            elif entry in managed_entries and _has_materialized_skill_md(path):
                # Ghost: we materialized this skill on a previous run (its
                # ``.claude/skills/<name>/`` entry sits in our managed
                # .gitignore block), but it is no longer a current rename
                # target — its rename entry was dropped or its upstream source
                # was deleted — so the install pass won't recreate it. Remove
                # the orphaned copy (e.g. ``av-weekly-triage`` after the alwu
                # ``triage`` skill moved to the fx-bug-toolkit plugin).
                if dry_run:
                    print(f"  Would remove ghosted skill: {path}")
                else:
                    shutil.rmtree(path)
                    print(f"Removed ghosted skill: {path}")
                stale_names.append(name)
            else:
                # Self-contained skill (populated, or empty but not ours).
                external.append(("self-contained skill", path))

    if external:
        print_hint(
            "Skills not managed by setup.py (left as-is — install them elsewhere):"
        )
        for label, path in external:
            print_hint(f"  {path}  [{label}]")

    if stale_names:
        entries = [f".claude/skills/{n}/" for n in stale_names]
        remove_from_gitignore(target_dir, entries, dry_run=dry_run)

    return stale_names


def _commit_overlay(target_dir, include_claude_local, new_branch=None):
    """Stage and commit installed overlay in ``target_dir``.

    Uses ``git add -f`` to bypass our managed .gitignore entries (the
    symlinks are gitignored on purpose, but to share them via worktrees
    they need to be tracked on whatever branch the worktrees are based on).

    If ``new_branch`` is a non-empty string, ``git checkout -b <new_branch>``
    is run first so the commit lands on a fresh branch off the current
    HEAD; otherwise the commit lands on the current branch.

    Stages ``.claude/`` + ``.gitignore`` unconditionally and
    ``CLAUDE.local.md`` only when ``include_claude_local`` is True (the
    caller checks for its existence). Honors pre-commit hooks — on hook
    failure, prints stderr and returns False so the user can resolve.

    Returns True on a successful commit (or no-op when nothing changed),
    False on any error.
    """
    git_marker = os.path.join(target_dir, ".git")
    if not os.path.exists(git_marker):
        print_hint(f"  {target_dir} is not a git checkout; skipping commit")
        return False

    def _git(*args):
        return subprocess.run(["git", "-C", target_dir, *args], capture_output=True)

    for key in ("user.email", "user.name"):
        result = _git("config", "--get", key)
        if result.returncode != 0 or not result.stdout.strip():
            print_warning(
                f"git {key} not configured in {target_dir}; skipping commit. "
                f"Set it and re-run --install-firefox-claude."
            )
            return False

    if not verify_overlay_commitable(target_dir):
        return False

    if new_branch:
        exists = (
            _git("rev-parse", "--verify", f"refs/heads/{new_branch}").returncode == 0
        )
        if exists:
            if not get_user_confirmation(
                f"Branch '{new_branch}' already exists. "
                "Replace it with the new commit? [y/N]: ",
                default_non_interactive=False,
            ):
                print_hint("  Cancelled — commit not created.")
                return False
            # -B re-creates / resets the branch ref; safe here because
            # we're about to switch the primary worktree to it.
            checkout = _git("checkout", "-B", new_branch)
            action = "Reset to new commit on"
        else:
            checkout = _git("checkout", "-b", new_branch)
            action = "Switched to new branch"
        if checkout.returncode != 0:
            print_warning(
                f"git checkout {'-B' if exists else '-b'} '{new_branch}' failed: "
                f"{checkout.stderr.decode().strip()}"
            )
            return False
        print(f"{action} '{new_branch}'")

    paths = [".claude/", ".gitignore"]
    if include_claude_local:
        paths.append("CLAUDE.local.md")

    add = _git("add", "-f", *paths)
    if add.returncode != 0:
        print_warning(f"git add failed: {add.stderr.decode().strip()}")
        return False

    diff = _git("diff", "--cached", "--quiet")
    if diff.returncode == 0:
        print_hint("  Nothing to commit; overlay already tracked on this branch")
        return True

    commit = _git("commit", "-m", "Install Claude overlay")
    if commit.returncode != 0:
        stderr = commit.stderr.decode().strip()
        stdout = commit.stdout.decode().strip()
        msg = stderr or stdout or "(no output)"
        print_warning(f"git commit failed (pre-commit hook?): {msg}")
        return False

    rev = _git("rev-parse", "HEAD")
    sha = rev.stdout.decode().strip()[:12] if rev.returncode == 0 else "?"
    branch_result = _git("rev-parse", "--abbrev-ref", "HEAD")
    branch_name = (
        branch_result.stdout.decode().strip()
        if branch_result.returncode == 0
        else "HEAD"
    )
    print(f"Committed overlay on '{branch_name}' ({sha})")
    return True


def _commit_codex_overlay(target_dir, new_branch=None):
    """Stage and commit installed Codex overlay in ``target_dir``.

    Uses ``git add -f`` because the installer intentionally gitignores the
    symlinked project-local overlay entries. Returns True on success (or no-op
    when nothing changed), False on errors.
    """
    git_marker = os.path.join(target_dir, ".git")
    if not os.path.exists(git_marker):
        print_hint(f"  {target_dir} is not a git checkout; skipping commit")
        return False

    def _git(*args):
        return subprocess.run(["git", "-C", target_dir, *args], capture_output=True)

    for key in ("user.email", "user.name"):
        result = _git("config", "--get", key)
        if result.returncode != 0 or not result.stdout.strip():
            print_warning(
                f"git {key} not configured in {target_dir}; skipping commit. "
                f"Set it and re-run --install-firefox-codex."
            )
            return False

    if not verify_overlay_commitable(target_dir):
        return False

    if new_branch:
        exists = (
            _git("rev-parse", "--verify", f"refs/heads/{new_branch}").returncode == 0
        )
        if exists:
            if not get_user_confirmation(
                f"Branch '{new_branch}' already exists. "
                "Replace it with the new commit? [y/N]: ",
                default_non_interactive=False,
            ):
                print_hint("  Cancelled — commit not created.")
                return False
            checkout = _git("checkout", "-B", new_branch)
            action = "Reset to new commit on"
        else:
            checkout = _git("checkout", "-b", new_branch)
            action = "Switched to new branch"
        if checkout.returncode != 0:
            print_warning(
                f"git checkout {'-B' if exists else '-b'} '{new_branch}' failed: "
                f"{checkout.stderr.decode().strip()}"
            )
            return False
        print(f"{action} '{new_branch}'")

    add = _git("add", "-f", ".codex/", ".gitignore")
    if add.returncode != 0:
        print_warning(f"git add failed: {add.stderr.decode().strip()}")
        return False

    diff = _git("diff", "--cached", "--quiet")
    if diff.returncode == 0:
        print_hint("  Nothing to commit; overlay already tracked on this branch")
        return True

    commit = _git("commit", "-m", "Install Codex overlay")
    if commit.returncode != 0:
        stderr = commit.stderr.decode().strip()
        stdout = commit.stdout.decode().strip()
        msg = stderr or stdout or "(no output)"
        print_warning(f"git commit failed (pre-commit hook?): {msg}")
        return False

    rev = _git("rev-parse", "HEAD")
    sha = rev.stdout.decode().strip()[:12] if rev.returncode == 0 else "?"
    branch_result = _git("rev-parse", "--abbrev-ref", "HEAD")
    branch_name = (
        branch_result.stdout.decode().strip()
        if branch_result.returncode == 0
        else "HEAD"
    )
    print(f"Committed overlay on '{branch_name}' ({sha})")
    return True


def cleanup_stale_codex_overlay(target_codex_dir, target_dir, dry_run=False):
    """Remove stale symlinks previously installed from ``FIREFOX_CODEX_OVERLAY``."""
    if not os.path.isdir(target_codex_dir):
        return []

    stale_entries = []
    external = []
    managed_entries = _read_our_entries(os.path.join(target_dir, ".gitignore"))
    managed_dirs = {
        "hooks": False,
        "agents": False,
        "skills": True,
    }

    for dirname, is_dir_entry in managed_dirs.items():
        directory = os.path.join(target_codex_dir, dirname)
        if not os.path.isdir(directory):
            continue
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            entry = f".codex/{dirname}/{name}" + ("/" if is_dir_entry else "")
            if os.path.islink(path):
                link_target = os.readlink(path)
                broken = not os.path.exists(path)
                ours = (
                    FIREFOX_CODEX_OVERLAY in link_target or ".dotfiles" in link_target
                )
                if broken and ours:
                    if dry_run:
                        print(f"  Would remove broken symlink: {path}")
                    else:
                        os.unlink(path)
                        print(f"Removed broken symlink: {path}")
                    stale_entries.append(entry)
                elif broken:
                    external.append((f"broken symlink -> {link_target}", path))
                elif not ours:
                    external.append((f"external symlink -> {link_target}", path))
            elif (
                os.path.isdir(path)
                and not os.listdir(path)
                and entry in managed_entries
            ):
                if dry_run:
                    print(f"  Would remove empty directory: {path}")
                else:
                    os.rmdir(path)
                    print(f"Removed empty directory: {path}")
                stale_entries.append(entry)
            elif os.path.exists(path):
                external.append(("self-contained entry", path))

    if external:
        print_hint("Codex entries not managed by setup.py (left as-is):")
        for label, path in external:
            print_hint(f"  {path}  [{label}]")

    if stale_entries:
        remove_from_gitignore(target_dir, stale_entries, dry_run=dry_run)

    return stale_entries


def _link_codex_overlay_dir(
    source_dir, target_dir, gitignore_prefix, dir_entries=False
):
    """Symlink all entries from ``source_dir`` into ``target_dir``."""
    gitignore_entries = []
    if not os.path.isdir(source_dir):
        return gitignore_entries

    os.makedirs(target_dir, exist_ok=True)
    for name in sorted(os.listdir(source_dir)):
        src = os.path.join(source_dir, name)
        dst = os.path.join(target_dir, name)

        if os.path.islink(dst):
            os.unlink(dst)
        elif os.path.exists(dst):
            print_warning(f"Skipping existing entry: {dst}")
            continue

        os.symlink(src, dst)
        print(f"Linked: {name}")
        suffix = "/" if dir_entries else ""
        gitignore_entries.append(f"{gitignore_prefix}/{name}{suffix}")

    return gitignore_entries


_TOML_HEADER_RE = re.compile(r"^\s*(\[\[?)([^\]]+)(\]\]?)\s*(?:#.*)?$")
_TOML_KEY_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*=")


def _toml_header(line):
    match = _TOML_HEADER_RE.match(line)
    if not match:
        return None
    return match.group(2).strip(), match.group(1) == "[["


def _toml_key(line):
    match = _TOML_KEY_RE.match(line)
    return match.group(1) if match else None


def _find_toml_table(lines, table_name):
    """Return ``(header, start, end)`` for a non-array TOML table."""
    for index, line in enumerate(lines):
        header = _toml_header(line)
        if header and header == (table_name, False):
            end = len(lines)
            for next_index in range(index + 1, len(lines)):
                if _toml_header(lines[next_index]):
                    end = next_index
                    break
            return index, index + 1, end
    return None


def _toml_table_names(lines):
    result = []
    for line in lines:
        header = _toml_header(line)
        if header and not header[1]:
            result.append(header[0])
    return result


def _remove_toml_tables(lines, table_predicate):
    result = []
    index = 0
    while index < len(lines):
        header = _toml_header(lines[index])
        if header and table_predicate(header[0]):
            index += 1
            while index < len(lines) and not _toml_header(lines[index]):
                index += 1
            continue
        result.append(lines[index])
        index += 1
    return result


def _remove_top_level_toml_keys(lines, keys):
    result = []
    in_top_level = True
    for line in lines:
        if _toml_header(line):
            in_top_level = False
        key = _toml_key(line) if in_top_level else None
        if key in keys:
            continue
        result.append(line)
    return result


def _strip_codex_project_unsupported_config(lines):
    """Remove Codex keys that are unsupported in project-local config."""
    lines = _remove_toml_tables(
        lines, lambda name: name == "profiles" or name.startswith("profiles.")
    )
    return _remove_top_level_toml_keys(lines, {"profile"})


def _toml_table_key_lines(lines, table_name, keys=None):
    found = _find_toml_table(lines, table_name)
    if not found:
        return []
    _, start, end = found
    wanted = set(keys) if keys is not None else None
    result = []
    for line in lines[start:end]:
        key = _toml_key(line)
        if key and (wanted is None or key in wanted):
            result.append(line.rstrip("\n"))
    return result


def _append_toml_section(lines, section_lines):
    if not section_lines:
        return
    if lines and lines[-1].strip():
        lines.append("")
    lines.extend(section_lines)
    if lines[-1].strip():
        lines.append("")


def _merge_toml_table_keys(existing_lines, overlay_lines, table_name, keys=None):
    source_lines = _toml_table_key_lines(overlay_lines, table_name, keys)
    if not source_lines:
        return

    found = _find_toml_table(existing_lines, table_name)
    if not found:
        _append_toml_section(existing_lines, [f"[{table_name}]", *source_lines])
        return

    _, start, end = found
    existing_keys = {
        key
        for key in (_toml_key(line) for line in existing_lines[start:end])
        if key is not None
    }
    missing = [line for line in source_lines if _toml_key(line) not in existing_keys]
    if not missing:
        return

    insert_at = end
    while insert_at > start and not existing_lines[insert_at - 1].strip():
        insert_at -= 1
    existing_lines[insert_at:insert_at] = missing


def _toml_array_block(lines, table_name):
    for index, line in enumerate(lines):
        header = _toml_header(line)
        if header and header == (table_name, True):
            return [item.rstrip("\n") for item in lines[index:]]
    return []


def _validate_toml_text(text, label):
    """Validate TOML when stdlib tomllib is available."""
    try:
        import tomllib
    except ModuleNotFoundError:
        return True

    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        print_error(f"Invalid TOML in {label}: {exc}")
        return False
    return True


def _merge_codex_config_text(existing_text, overlay_text):
    """Merge the Firefox Codex overlay config into existing TOML text.

    The merge keeps existing keys authoritative and adds only missing overlay
    keys, tables, and the post-apply hook block.
    """
    existing_lines = _strip_codex_project_unsupported_config(existing_text.splitlines())
    overlay_lines = _strip_codex_project_unsupported_config(overlay_text.splitlines())

    for table_name in _toml_table_names(overlay_lines):
        _merge_toml_table_keys(existing_lines, overlay_lines, table_name)

    if "post-apply-fixups.sh" not in existing_text:
        _append_toml_section(
            existing_lines, _toml_array_block(overlay_lines, "hooks.PostToolUse")
        )

    merged = "\n".join(existing_lines).rstrip() + "\n"
    return merged


def merge_codex_config(target_config, source_config):
    """Merge the Codex overlay config into an existing project config."""
    with open(target_config, "r", encoding="utf-8") as f:
        existing_text = f.read()
    with open(source_config, "r", encoding="utf-8") as f:
        overlay_text = f.read()

    if not _validate_toml_text(existing_text, target_config):
        return False
    if not _validate_toml_text(overlay_text, source_config):
        return False

    merged = _merge_codex_config_text(existing_text, overlay_text)
    if not _validate_toml_text(merged, f"merged {target_config}"):
        return False

    if os.path.islink(target_config):
        os.unlink(target_config)
    with open(target_config, "w", encoding="utf-8", newline="\n") as f:
        f.write(merged)
    print(f"Merged config: {target_config}")
    return True


CODEX_TECH_DOC_START = "<!-- BEGIN dotfiles setup: Codex tech-doc index -->"
CODEX_TECH_DOC_END = "<!-- END dotfiles setup: Codex tech-doc index -->"
CODEX_AGENTS_SNAPSHOT_START = "<!-- BEGIN dotfiles setup: Codex AGENTS.md snapshot -->"
CODEX_AGENTS_SNAPSHOT_END = "<!-- END dotfiles setup: Codex AGENTS.md snapshot -->"


def _codex_agents_snapshot_block(agents_content):
    return "\n".join(
        [
            CODEX_AGENTS_SNAPSHOT_START,
            agents_content.rstrip(),
            CODEX_AGENTS_SNAPSHOT_END,
        ]
    )


def _codex_tech_doc_block(index_path):
    return "\n".join(
        [
            CODEX_TECH_DOC_START,
            (
                "For technical reference documents, read the index at "
                f"`{index_path}` and then read the relevant document as needed."
            ),
            CODEX_TECH_DOC_END,
        ]
    )


def _replace_marked_block(content, start_marker, end_marker, replacement):
    start = content.find(start_marker)
    end = content.find(end_marker)
    if start != -1 and end != -1 and end >= start:
        end += len(end_marker)
        return content[:start].rstrip() + "\n\n" + replacement + content[end:]
    return content.rstrip() + "\n\n" + replacement + "\n"


def _git_info_exclude_path(repo_dir):
    result = subprocess.run(
        ["git", "-C", repo_dir, "rev-parse", "--git-path", "info/exclude"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    path = result.stdout.strip()
    if not path:
        return None
    if not os.path.isabs(path):
        path = os.path.join(repo_dir, path)
    return path


def add_to_git_info_exclude(repo_dir, entries, dry_run=False):
    """Add local-only entries to .git/info/exclude, not tracked .gitignore."""
    exclude_path = _git_info_exclude_path(repo_dir)
    if not exclude_path:
        print_warning(
            f"Could not resolve .git/info/exclude for {repo_dir}; "
            "local-only files may appear as untracked."
        )
        return []

    existing = set()
    if os.path.exists(exclude_path):
        with open(exclude_path, "r", encoding="utf-8") as f:
            existing = {
                line.strip()
                for line in f
                if line.strip() and not line.lstrip().startswith("#")
            }

    to_add = [entry for entry in entries if entry not in existing]
    if not to_add:
        return []

    if dry_run:
        for entry in to_add:
            print(f"  Would add to .git/info/exclude: {entry}")
        return to_add

    os.makedirs(os.path.dirname(exclude_path), exist_ok=True)
    needs_leading_newline = False
    if os.path.exists(exclude_path):
        with open(exclude_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() > 0:
                f.seek(-1, os.SEEK_END)
                needs_leading_newline = f.read(1) != b"\n"
    with open(exclude_path, "a", encoding="utf-8", newline="\n") as f:
        if needs_leading_newline:
            f.write("\n")
        f.write("# Added by dotfiles setup (local Codex files)\n")
        for entry in to_add:
            f.write(entry + "\n")
            print(f"Added to .git/info/exclude: {entry}")
    return to_add


def get_codex_home():
    """Return the Codex home directory used for user-level profile files."""
    return os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")


def install_firefox_codex_user_profile(dry_run=False):
    """Install the Firefox rumination profile as a user-level Codex profile."""
    source_profile = os.path.join(FIREFOX_CODEX_OVERLAY, CODEX_RUMINATION_PROFILE_FILE)
    if not os.path.isfile(source_profile):
        print_error(f"Firefox Codex profile not found: {source_profile}")
        return False

    codex_home = get_codex_home()
    target_profile = os.path.join(codex_home, CODEX_RUMINATION_PROFILE_FILE)

    if dry_run:
        print(f"  Would create directory: {codex_home}")
        print(f"  Would symlink Codex profile: {target_profile} -> {source_profile}")
        return True

    os.makedirs(codex_home, exist_ok=True)
    if os.path.islink(target_profile):
        os.unlink(target_profile)
    elif os.path.exists(target_profile):
        backup = target_profile + ".backup"
        shutil.move(target_profile, backup)
        print_hint(f"Backed up existing Codex profile to: {backup}")

    os.symlink(source_profile, target_profile)
    print(f"Linked Codex profile: {target_profile}")
    print_hint(f"  Use with: codex --profile {CODEX_RUMINATION_PROFILE_NAME}")
    return True


def setup_codex_tech_docs_index(target_dir, index_path, dry_run=False):
    """Create/update local Codex instructions for an untracked tech-doc index."""
    index_path = os.path.expanduser(index_path.strip())
    if not index_path:
        return False
    if not os.path.isabs(index_path):
        target_relative_path = os.path.join(target_dir, index_path)
        if os.path.isfile(target_relative_path):
            index_path = target_relative_path
    if not os.path.isfile(index_path):
        print_warning(f"File not found: {index_path}")
        print_hint("You can set this up manually later.")
        return False

    index_path = os.path.abspath(index_path)
    target_override = os.path.join(target_dir, "AGENTS.override.md")
    target_agents = os.path.join(target_dir, "AGENTS.md")

    if dry_run:
        print(f"  Would update local Codex instructions: {target_override}")
        print(f"  Would reference tech-docs index: {index_path}")
        add_to_git_info_exclude(target_dir, ["AGENTS.override.md"], dry_run=True)
        return True

    agents_content = ""
    if os.path.isfile(target_agents):
        with open(target_agents, "r", encoding="utf-8") as f:
            agents_content = f.read().rstrip()

    if os.path.isfile(target_override):
        with open(target_override, "r", encoding="utf-8") as f:
            content = f.read()
        if agents_content and CODEX_AGENTS_SNAPSHOT_START in content:
            content = _replace_marked_block(
                content,
                CODEX_AGENTS_SNAPSHOT_START,
                CODEX_AGENTS_SNAPSHOT_END,
                _codex_agents_snapshot_block(agents_content),
            )
        elif agents_content and agents_content not in content:
            print_warning(
                "Existing AGENTS.override.md shadows AGENTS.md. "
                "Setup will append the tech-doc reference, but you should "
                "ensure AGENTS.md content is also present in the override."
            )
    elif agents_content:
        content = (
            "<!-- Local Codex override generated by dotfiles setup. "
            "Codex loads AGENTS.override.md instead of AGENTS.md in the same "
            "directory, so this file includes a snapshot of AGENTS.md. "
            "Re-run setup after AGENTS.md changes. -->\n\n"
            f"{_codex_agents_snapshot_block(agents_content)}\n"
        )
    else:
        content = (
            "# Local Codex Instructions\n\n"
            "<!-- Local Codex override generated by dotfiles setup. -->\n"
        )

    block = _codex_tech_doc_block(index_path)
    updated = _replace_marked_block(
        content, CODEX_TECH_DOC_START, CODEX_TECH_DOC_END, block
    )
    with open(target_override, "w", encoding="utf-8", newline="\n") as f:
        f.write(updated)
    print(f"Updated: {target_override}")
    add_to_git_info_exclude(target_dir, ["AGENTS.override.md"])
    return True


def install_firefox_codex(target_dir=None, dry_run=False):
    """
    Install Firefox-specific Codex settings (hooks, agents, skills) to a target
    project. Uses symlinks for easy management across multiple repos.
    """
    print_title("Install Firefox Codex Settings")

    if not dry_run and not ensure_symlink_capability():
        print_error(
            "Symlink creation unavailable; cannot install Firefox Codex settings"
        )
        return False

    if not os.path.isdir(FIREFOX_CODEX_OVERLAY):
        print_error(f"Firefox Codex overlay not found: {FIREFOX_CODEX_OVERLAY}")
        return False

    if not target_dir:
        target_dir = get_user_input("Enter Firefox project path: ")
        if not target_dir:
            print_error("No target directory provided.")
            return False

    target_dir = os.path.expanduser(target_dir)
    if not os.path.isdir(target_dir):
        print_error(f"Target directory does not exist: {target_dir}")
        return False

    mach_path = os.path.join(target_dir, "mach")
    if not os.path.exists(mach_path):
        print_warning(f'No "mach" found in {target_dir}')
        if not get_user_confirmation("Continue anyway? [y/N]: "):
            print("Aborted.")
            return False

    ensure_target_core_symlinks(target_dir, dry_run=dry_run)
    install_post_checkout_hook(target_dir, dry_run=dry_run)

    target_codex_dir = os.path.join(target_dir, ".codex")
    target_hooks_dir = os.path.join(target_codex_dir, "hooks")
    target_skills_dir = os.path.join(target_codex_dir, "skills")
    target_agents_dir = os.path.join(target_codex_dir, "agents")
    target_config = os.path.join(target_codex_dir, "config.toml")

    existing_config = os.path.exists(target_config)
    merge_config = False
    override_config = True

    if existing_config and not dry_run:
        print_warning(f"Existing Codex config found: {target_config}")
        print("Options:")
        print("  [m] Merge - Keep existing config and add Codex overlay settings")
        print("  [o] Override - Replace with dotfiles config.toml (creates symlink)")
        print("  [c] Cancel - Abort installation")
        choice = get_user_input("Choose [m/o/c]: ", "c").lower()
        if choice == "c":
            print("Aborted.")
            return False
        if choice not in ("m", "o"):
            print_warning(f"Unknown choice: {choice}")
            print("Aborted.")
            return False
        merge_config = choice == "m"
        override_config = choice == "o"
        if merge_config:
            print_warning("Merge creates a local file, not a symlink.")
            print_warning(
                "Future updates to dotfiles config.toml will NOT auto-propagate."
            )
            print_warning("To get updates, re-run with override mode or manually edit.")

    if dry_run:
        print(f"\n{colors.HINT}DRY RUN MODE - Would perform these actions:{colors.END}")
        print(f"  Target: {target_dir}")
        print(f"  1. Create directory: {target_hooks_dir}")
        print(f"  2. Create directory: {target_skills_dir}")
        print(f"  3. Create directory: {target_agents_dir}")
        gitignore_entries = []
        step = 4
        for label, subdir, target_subdir, dir_entries in [
            ("hook", "hooks", target_hooks_dir, False),
            ("agent", "agents", target_agents_dir, False),
            ("skill", "skills", target_skills_dir, True),
        ]:
            source_subdir = os.path.join(FIREFOX_CODEX_OVERLAY, subdir)
            if not os.path.isdir(source_subdir):
                continue
            for name in sorted(os.listdir(source_subdir)):
                src = os.path.join(source_subdir, name)
                dst = os.path.join(target_subdir, name)
                print(f"  {step}. Symlink {label}: {dst} -> {src}")
                suffix = "/" if dir_entries else ""
                gitignore_entries.append(f".codex/{subdir}/{name}{suffix}")
                step += 1

        src_config = os.path.join(FIREFOX_CODEX_OVERLAY, "config.toml")
        if existing_config:
            print(f"  {step}. Existing config found: {target_config}")
            print(
                "       (You will be prompted to merge or override when running without --dry-run)"
            )
        else:
            print(f"  {step}. Symlink: {target_config} -> {src_config}")
            gitignore_entries.append(".codex/config.toml")
        step += 1

        if os.path.isdir(target_codex_dir):
            print(f"  {step}. Check for stale Codex overlay entries:")
            cleanup_stale_codex_overlay(target_codex_dir, target_dir, dry_run=True)
            step += 1

        if gitignore_entries:
            print(f"  {step}. Check/update .gitignore:")
            add_to_gitignore(target_dir, gitignore_entries, dry_run=True)
            step += 1

        print(f"  {step}. Install user-level Codex rumination profile:")
        install_firefox_codex_user_profile(dry_run=True)

        print(f"\n{colors.HINT}Run without --dry-run to apply changes{colors.END}")
        return True

    os.makedirs(target_hooks_dir, exist_ok=True)
    os.makedirs(target_skills_dir, exist_ok=True)
    os.makedirs(target_agents_dir, exist_ok=True)
    print(f"Created: {target_hooks_dir}")
    print(f"Created: {target_skills_dir}")
    print(f"Created: {target_agents_dir}")

    gitignore_entries = []
    gitignore_entries.extend(
        _link_codex_overlay_dir(
            os.path.join(FIREFOX_CODEX_OVERLAY, "hooks"),
            target_hooks_dir,
            ".codex/hooks",
        )
    )
    gitignore_entries.extend(
        _link_codex_overlay_dir(
            os.path.join(FIREFOX_CODEX_OVERLAY, "agents"),
            target_agents_dir,
            ".codex/agents",
        )
    )
    gitignore_entries.extend(
        _link_codex_overlay_dir(
            os.path.join(FIREFOX_CODEX_OVERLAY, "skills"),
            target_skills_dir,
            ".codex/skills",
            dir_entries=True,
        )
    )

    cleanup_stale_codex_overlay(target_codex_dir, target_dir)

    src_config = os.path.join(FIREFOX_CODEX_OVERLAY, "config.toml")
    if merge_config and existing_config:
        if not merge_codex_config(target_config, src_config):
            return False
    elif override_config:
        if os.path.islink(target_config):
            os.unlink(target_config)
        elif os.path.exists(target_config):
            backup = target_config + ".backup"
            shutil.move(target_config, backup)
            print_hint(f"Backed up existing config to: {backup}")
        os.symlink(src_config, target_config)
        print("Linked: config.toml")
        gitignore_entries.append(".codex/config.toml")

    if gitignore_entries:
        add_to_gitignore(target_dir, gitignore_entries)

    if not install_firefox_codex_user_profile():
        return False

    print("")
    print("Tech-docs index file for Codex to consult on demand (e.g. INDEX.md).")
    print(
        "Codex has no direct additive CLAUDE.local.md equivalent; "
        "AGENTS.override.md shadows AGENTS.md."
    )
    print(
        "Setup preserves the current AGENTS.md content in a local "
        "AGENTS.override.md and appends the tech-doc reference there."
    )
    print("The local override is excluded through .git/info/exclude, not .gitignore.")
    print("Press Enter to skip.")
    index_path = get_user_input("Path to index file: ", "").strip()
    if index_path:
        setup_codex_tech_docs_index(target_dir, index_path)

    print("")
    committed = False
    commit_prompt = (
        "Commit the installed Codex overlay now?\n"
        "  - Stages with: git add -f .codex/ .gitignore\n"
        "  - Commits as:  git commit -m 'Install Codex overlay'\n"
        "  - Worktrees created from this commit will inherit the overlay.\n"
        "Commit now? [y/N]: "
    )
    if get_user_confirmation(commit_prompt, default_non_interactive=False):
        new_branch = None
        if get_user_confirmation(
            "Commit on a new branch (so the current branch stays clean)? [y/N]: ",
            default_non_interactive=False,
        ):
            default_name = "codex-overlay"
            entered = get_user_input(
                f"New branch name [{default_name}]: ", default_name
            ).strip()
            new_branch = entered or default_name
        committed = _commit_codex_overlay(target_dir, new_branch)

    print("")
    print(colors.OK + "✓ Firefox Codex settings installed" + colors.END)
    print_hint(f"  Target: {target_dir}")
    print_hint(
        f"  Hooks, agents, config, and skills are symlinked from: {FIREFOX_CODEX_OVERLAY}"
    )
    if gitignore_entries:
        print_hint(f"  Added {len(gitignore_entries)} entries to .gitignore")
    if committed:
        print_hint(
            "  Overlay committed. Worktrees created from this commit (or\n"
            "  branches off it) will inherit the Codex hooks/skills."
        )
    else:
        print_hint(
            "  Changes left uncommitted. To share the overlay with worktrees:\n"
            "    1. Switch to (or create) a side branch for personal config.\n"
            "    2. git add -f .codex/ .gitignore\n"
            "    3. git commit -m 'Install Codex overlay'\n"
            "    4. git worktree add ../<name> <that-side-branch>"
        )
    print("")
    print_warning("IMPORTANT: Restart Codex for changes to take effect")

    return True


def install_firefox_claude(target_dir=None, dry_run=False):
    """
    Install Firefox-specific Claude settings (hooks, skills) to a target project.
    Uses symlinks for easy management across multiple repos.

    Leaves the install (symlinks + .gitignore update) as uncommitted
    changes in the target. To make worktrees inherit the overlay, you
    can commit the symlinks to a side branch yourself and base worktrees
    on it — git materializes the tracked ``120000`` entries as real
    symlinks because ``core.symlinks=true`` is set by this install.
    """
    print_title("Install Firefox Claude Settings")

    if not dry_run and not ensure_symlink_capability():
        print_error(
            "Symlink creation unavailable; cannot install Firefox Claude settings"
        )
        return False

    # Verify overlay exists
    if not os.path.isdir(FIREFOX_CLAUDE_OVERLAY):
        print_error(f"Firefox Claude overlay not found: {FIREFOX_CLAUDE_OVERLAY}")
        return False

    # Ask for target directory if not provided
    if not target_dir:
        target_dir = get_user_input("Enter Firefox project path: ")
        if not target_dir:
            print_error("No target directory provided.")
            return False

    # Expand and validate target
    target_dir = os.path.expanduser(target_dir)
    if not os.path.isdir(target_dir):
        print_error(f"Target directory does not exist: {target_dir}")
        return False

    # Check for mach to confirm it's a Firefox repo
    mach_path = os.path.join(target_dir, "mach")
    if not os.path.exists(mach_path):
        print_warning(f'No "mach" found in {target_dir}')
        if not get_user_confirmation("Continue anyway? [y/N]: "):
            print("Aborted.")
            return False

    # Make sure git checks out tracked symlinks as real symlinks in this repo
    # (and in any worktrees of it). Skipped silently if already true.
    ensure_target_core_symlinks(target_dir, dry_run=dry_run)

    # Windows-only: install the post-checkout hook that re-materializes
    # mode-120000 entries under .claude/ via `ln -s` after every branch
    # checkout. Compensates for Git for Windows' CreateSymbolicLinkW
    # intermittently failing on absolute-path symlink blobs.
    install_post_checkout_hook(target_dir, dry_run=dry_run)

    # Windows-only: detect the "stuck" state where the user is currently
    # on `claude-overlay` but `.claude/` entries are deleted in the
    # working tree (the original symptom of `git checkout claude-overlay`
    # failing to materialize symlinks). Auto-switch to master/main so
    # the install lands on a clean base.
    if is_windows() and not dry_run:
        head_check = subprocess.run(
            ["git", "-C", target_dir, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
        )
        if head_check.stdout.strip() == "claude-overlay":
            status = subprocess.run(
                [
                    "git",
                    "-C",
                    target_dir,
                    "status",
                    "--porcelain",
                    "--",
                    ".claude/",
                ],
                capture_output=True,
                text=True,
            )
            stuck = any(
                line.startswith(" D ") or line.startswith("D  ")
                for line in status.stdout.splitlines()
            )
            if stuck:
                print("")
                print_warning(
                    "Detected stuck claude-overlay state (tracked .claude/\n"
                    "  entries deleted in working tree). Switching to a base\n"
                    "  branch before installing."
                )
                for candidate in ("master", "main"):
                    verify = subprocess.run(
                        [
                            "git",
                            "-C",
                            target_dir,
                            "rev-parse",
                            "--verify",
                            candidate,
                        ],
                        capture_output=True,
                    )
                    if verify.returncode == 0:
                        co = subprocess.run(
                            ["git", "-C", target_dir, "checkout", candidate],
                            capture_output=True,
                            text=True,
                        )
                        if co.returncode == 0:
                            print(
                                f"Switched to '{candidate}' "
                                "(reproduce claude-overlay via the commit prompt)"
                            )
                            break
                else:
                    print_warning(
                        "Cannot find master or main to switch to. Switch\n"
                        "  manually and re-run setup.py."
                    )
                    return False

    target_claude_dir = os.path.join(target_dir, ".claude")
    target_hooks_dir = os.path.join(target_claude_dir, "hooks")
    target_skills_dir = os.path.join(target_claude_dir, "skills")
    target_agents_dir = os.path.join(target_claude_dir, "agents")
    target_settings = os.path.join(target_claude_dir, "settings.local.json")

    # Check for existing settings
    existing_settings = os.path.exists(target_settings)
    merge_mode = None

    if existing_settings and not dry_run:
        print_warning(f"Existing settings found: {target_settings}")
        print("Options:")
        print("  [m] Merge - Keep existing settings and add new hooks/skills")
        print("  [o] Override - Replace with dotfiles settings (creates symlink)")
        print("  [c] Cancel - Abort installation")
        choice = get_user_input("Choose [m/o/c]: ", "c").lower()
        if choice == "c":
            print("Aborted.")
            return False
        merge_mode = choice == "m"
        if merge_mode:
            print_warning("Merge creates a local file, not a symlink.")
            print_warning(
                "Future updates to dotfiles settings will NOT auto-propagate."
            )
            print_warning("To get updates, re-run with override mode or manually edit.")

    if dry_run:
        print(f"\n{colors.HINT}DRY RUN MODE - Would perform these actions:{colors.END}")
        print(f"  Target: {target_dir}")
        print(f"  1. Create directory: {target_hooks_dir}")
        print(f"  2. Create directory: {target_skills_dir}")
        print(f"  3. Create directory: {target_agents_dir}")

        # Track items to add to .gitignore (only our additions, not entire .claude/)
        gitignore_entries = []

        # List hooks to symlink
        step = 4
        source_hooks = os.path.join(FIREFOX_CLAUDE_OVERLAY, "hooks")
        if os.path.isdir(source_hooks):
            for hook in os.listdir(source_hooks):
                src = os.path.join(source_hooks, hook)
                dst = os.path.join(target_hooks_dir, hook)
                print(f"  {step}. Symlink: {dst} -> {src}")
                gitignore_entries.append(f".claude/hooks/{hook}")
                step += 1

        # List agents to symlink
        source_agents = os.path.join(FIREFOX_CLAUDE_OVERLAY, "agents")
        if os.path.isdir(source_agents):
            for agent in os.listdir(source_agents):
                src = os.path.join(source_agents, agent)
                dst = os.path.join(target_agents_dir, agent)
                print(f"  {step}. Symlink: {dst} -> {src}")
                gitignore_entries.append(f".claude/agents/{agent}")
                step += 1

        # List skills to symlink (personal)
        source_skills = os.path.join(FIREFOX_CLAUDE_OVERLAY, "skills")
        personal_skill_names = set()
        if os.path.isdir(source_skills):
            for skill in os.listdir(source_skills):
                src = os.path.join(source_skills, skill)
                dst = os.path.join(target_skills_dir, skill)
                print(f"  {step}. Symlink: {dst} -> {src}")
                gitignore_entries.append(f".claude/skills/{skill}/")
                personal_skill_names.add(skill)
                step += 1

        # Show renamed alwu-claude-skills cleanup — only flag symlinks that
        # actually point at a alwu-claude-skills source, to avoid false positives
        # for names that are re-used by personal or media skills.
        for old_name, new_name in ALWU_CLAUDE_SKILLS_RENAME.items():
            old_path = os.path.join(target_skills_dir, old_name)
            if os.path.islink(old_path) and ALWU_CLAUDE_SKILLS_DIR in os.readlink(
                old_path
            ):
                print(
                    f"  {step}. Remove stale (alwu-claude-skills): {old_name} (renamed to {new_name})"
                )
                remove_from_gitignore(
                    target_dir, [f".claude/skills/{old_name}/"], dry_run=True
                )
                step += 1

        # List alwu-claude-skills to symlink (personal, higher priority than media-skills)
        alwu_claude_skill_names = set()
        if ensure_submodule_populated(
            ALWU_CLAUDE_SKILLS_DIR, "alwu-claude-skills", dry_run=True
        ):
            for skill in sorted(os.listdir(ALWU_CLAUDE_SKILLS_DIR)):
                if skill in ALWU_CLAUDE_SKILLS_EXCLUDE:
                    continue
                if not os.path.isdir(os.path.join(ALWU_CLAUDE_SKILLS_DIR, skill)):
                    continue
                install_name = ALWU_CLAUDE_SKILLS_RENAME.get(skill, skill)
                if install_name in personal_skill_names:
                    print(f"  {step}. SKIP (conflict with personal): {install_name}")
                    step += 1
                    continue
                src = os.path.join(ALWU_CLAUDE_SKILLS_DIR, skill)
                dst = os.path.join(target_skills_dir, install_name)
                if skill != install_name:
                    print(
                        f"  {step}. Materialize (alwu-claude-skills): {dst} from "
                        f"{src} [{skill} -> {install_name}, SKILL.md `name:` rewritten]"
                    )
                else:
                    print(f"  {step}. Symlink (alwu-claude-skills): {dst} -> {src}")
                gitignore_entries.append(f".claude/skills/{install_name}/")
                alwu_claude_skill_names.add(install_name)
                step += 1

        # List media-skills to symlink (team-wide)
        if ensure_submodule_populated(MEDIA_SKILLS_DIR, "media-skills", dry_run=True):
            for skill in sorted(os.listdir(MEDIA_SKILLS_DIR)):
                if skill in MEDIA_SKILLS_EXCLUDE:
                    continue
                if not os.path.isdir(os.path.join(MEDIA_SKILLS_DIR, skill)):
                    continue
                install_name = MEDIA_SKILLS_RENAME.get(skill, skill)
                if (
                    install_name in personal_skill_names
                    or install_name in alwu_claude_skill_names
                ):
                    print(
                        f"  {step}. SKIP (conflict with personal/alwu-claude-skills): {install_name}"
                    )
                    step += 1
                    continue
                src = os.path.join(MEDIA_SKILLS_DIR, skill)
                dst = os.path.join(target_skills_dir, install_name)
                if skill in MEDIA_SKILLS_RENAME:
                    print(
                        f"  {step}. Materialize (media-skills): {dst} from "
                        f"{src} [{skill} -> {install_name}, SKILL.md `name:` rewritten]"
                    )
                else:
                    print(f"  {step}. Symlink (media-skills): {dst} -> {src}")
                gitignore_entries.append(f".claude/skills/{install_name}/")
                step += 1

        # Auto-clean stale skill symlinks / empty dirs
        if os.path.isdir(target_skills_dir):
            print(f"  {step}. Check for stale skills to clean up:")
            cleanup_stale_skills(target_skills_dir, target_dir, dry_run=True)
            step += 1

        # Settings
        src_settings = os.path.join(FIREFOX_CLAUDE_OVERLAY, "settings.local.json")
        if existing_settings:
            print(f"  {step}. Existing settings found: {target_settings}")
            print(
                "       (You will be prompted to merge or override when running without --dry-run)"
            )
        else:
            print(f"  {step}. Symlink: {target_settings} -> {src_settings}")
            gitignore_entries.append(".claude/settings.local.json")
        step += 1

        # .gitignore update for added items only
        if gitignore_entries:
            stale_hook_entries = [
                entry + "/"
                for entry in gitignore_entries
                if entry.startswith(".claude/hooks/")
            ]
            if stale_hook_entries:
                print(
                    f"  {step}. Drop stale trailing-slash hook entries from .gitignore:"
                )
                remove_from_gitignore(target_dir, stale_hook_entries, dry_run=True)
                step += 1
            print(f"  {step}. Check/update .gitignore:")
            add_to_gitignore(target_dir, gitignore_entries, dry_run=True)
            step += 1

        print(f"\n{colors.HINT}Run without --dry-run to apply changes{colors.END}")
        return True

    # Create directories
    os.makedirs(target_hooks_dir, exist_ok=True)
    os.makedirs(target_skills_dir, exist_ok=True)
    os.makedirs(target_agents_dir, exist_ok=True)
    print(f"Created: {target_hooks_dir}")
    print(f"Created: {target_skills_dir}")
    print(f"Created: {target_agents_dir}")

    # Track items to add to .gitignore (only our additions, not entire .claude/)
    gitignore_entries = []

    # Symlink hooks
    source_hooks = os.path.join(FIREFOX_CLAUDE_OVERLAY, "hooks")
    if os.path.isdir(source_hooks):
        for hook in os.listdir(source_hooks):
            src = os.path.join(source_hooks, hook)
            dst = os.path.join(target_hooks_dir, hook)

            if os.path.islink(dst):
                os.unlink(dst)
            elif os.path.exists(dst):
                print_warning(f"Skipping existing file: {dst}")
                continue

            os.symlink(src, dst)
            print(f"Linked: {hook}")
            gitignore_entries.append(f".claude/hooks/{hook}")

    # Symlink agents
    source_agents = os.path.join(FIREFOX_CLAUDE_OVERLAY, "agents")
    if os.path.isdir(source_agents):
        for agent in os.listdir(source_agents):
            src = os.path.join(source_agents, agent)
            dst = os.path.join(target_agents_dir, agent)

            if os.path.islink(dst):
                os.unlink(dst)
            elif os.path.exists(dst):
                print_warning(f"Skipping existing file: {dst}")
                continue

            os.symlink(src, dst)
            print(f"Linked: {agent}")
            gitignore_entries.append(f".claude/agents/{agent}")

    # Symlink skills (personal)
    source_skills = os.path.join(FIREFOX_CLAUDE_OVERLAY, "skills")
    personal_skill_names = set()
    if os.path.isdir(source_skills):
        for skill in os.listdir(source_skills):
            src = os.path.join(source_skills, skill)
            dst = os.path.join(target_skills_dir, skill)

            if os.path.islink(dst):
                os.unlink(dst)
            elif os.path.exists(dst):
                print_warning(f"Skipping existing directory: {dst}")
                continue

            os.symlink(src, dst)
            print(f"Linked: {skill}")
            gitignore_entries.append(f".claude/skills/{skill}/")
            personal_skill_names.add(skill)

    # Clean up stale symlinks and gitignore entries from renamed alwu-claude-skills
    stale_gitignore = []
    for old_name in ALWU_CLAUDE_SKILLS_RENAME:
        old_path = os.path.join(target_skills_dir, old_name)
        if os.path.islink(old_path):
            link_target = os.readlink(old_path)
            if ALWU_CLAUDE_SKILLS_DIR in link_target:
                os.unlink(old_path)
                stale_gitignore.append(f".claude/skills/{old_name}/")
                print(f"Removed stale (alwu-claude-skills): {old_name}")
    if stale_gitignore:
        remove_from_gitignore(target_dir, stale_gitignore)

    # Symlink alwu-claude-skills (personal, higher priority than media-skills)
    alwu_claude_skill_names = set()
    if ensure_submodule_populated(ALWU_CLAUDE_SKILLS_DIR, "alwu-claude-skills"):
        for skill in sorted(os.listdir(ALWU_CLAUDE_SKILLS_DIR)):
            if skill in ALWU_CLAUDE_SKILLS_EXCLUDE:
                continue
            src = os.path.join(ALWU_CLAUDE_SKILLS_DIR, skill)
            if not os.path.isdir(src):
                continue
            install_name = ALWU_CLAUDE_SKILLS_RENAME.get(skill, skill)
            if install_name in personal_skill_names:
                print_warning(
                    f"Skipping alwu-claude-skill '{install_name}' (conflicts with personal skill)"
                )
                continue
            dst = os.path.join(target_skills_dir, install_name)
            needs_materialize = skill != install_name

            if os.path.islink(dst):
                os.unlink(dst)
            elif os.path.isdir(dst):
                if needs_materialize and _is_materialized_skill(dst, install_name):
                    shutil.rmtree(dst)
                else:
                    print_warning(f"Skipping existing directory: {dst}")
                    continue
            elif os.path.exists(dst):
                print_warning(f"Skipping existing file: {dst}")
                continue

            if needs_materialize:
                _materialize_renamed_skill(src, dst, install_name)
                print(
                    f"Installed (alwu-claude-skills): {skill} as {install_name} "
                    f"(SKILL.md `name:` rewritten)"
                )
            else:
                os.symlink(src, dst)
                print(f"Linked (alwu-claude-skills): {skill}")
            gitignore_entries.append(f".claude/skills/{install_name}/")
            alwu_claude_skill_names.add(install_name)

    # Symlink media-skills (team-wide)
    if ensure_submodule_populated(MEDIA_SKILLS_DIR, "media-skills"):
        for skill in sorted(os.listdir(MEDIA_SKILLS_DIR)):
            if skill in MEDIA_SKILLS_EXCLUDE:
                continue
            src = os.path.join(MEDIA_SKILLS_DIR, skill)
            if not os.path.isdir(src):
                continue
            install_name = MEDIA_SKILLS_RENAME.get(skill, skill)
            if (
                install_name in personal_skill_names
                or install_name in alwu_claude_skill_names
            ):
                print_warning(
                    f"Skipping media-skill '{install_name}' (conflicts with personal/alwu-claude-skill)"
                )
                continue
            dst = os.path.join(target_skills_dir, install_name)
            # MEDIA_SKILLS_RENAME entries always need materialization: even when
            # the install dir name is unchanged, the SKILL.md `name:` field is
            # rewritten so it stops colliding with the personal skill.
            needs_materialize = skill in MEDIA_SKILLS_RENAME

            if os.path.islink(dst):
                os.unlink(dst)
            elif os.path.isdir(dst):
                if needs_materialize and _is_materialized_skill(dst, install_name):
                    shutil.rmtree(dst)
                else:
                    print_warning(f"Skipping existing directory: {dst}")
                    continue
            elif os.path.exists(dst):
                print_warning(f"Skipping existing file: {dst}")
                continue

            if needs_materialize:
                _materialize_renamed_skill(src, dst, install_name)
                print(
                    f"Installed (media-skills): {skill} as {install_name} "
                    f"(SKILL.md `name:` rewritten)"
                )
            else:
                os.symlink(src, dst)
                print(f"Linked (media-skills): {skill}")
            gitignore_entries.append(f".claude/skills/{install_name}/")

    # Auto-clean stale skills (broken symlinks, empty dirs) left over from
    # previous installs — e.g. skills that were renamed, deleted, or moved
    # between source buckets.
    cleanup_stale_skills(target_skills_dir, target_dir)

    # Handle settings.local.json
    src_settings = os.path.join(FIREFOX_CLAUDE_OVERLAY, "settings.local.json")

    if merge_mode and existing_settings:
        # Merge settings
        print("Merging settings...")
        existing = load_jsonc(target_settings)
        new_settings = load_jsonc(src_settings)

        # Merge permissions
        if "permissions" in new_settings:
            if "permissions" not in existing:
                existing["permissions"] = {}
            if "allow" in new_settings["permissions"]:
                existing_allow = set(existing.get("permissions", {}).get("allow", []))
                new_allow = set(new_settings["permissions"]["allow"])
                existing["permissions"]["allow"] = sorted(existing_allow | new_allow)

        # Merge hooks
        if "hooks" in new_settings:
            if "hooks" not in existing:
                existing["hooks"] = {}
            for event, hooks in new_settings["hooks"].items():
                if event not in existing["hooks"]:
                    existing["hooks"][event] = []
                for new_entry in hooks:
                    new_matcher = new_entry.get("matcher", "")
                    # Find existing entry with the same matcher
                    matched_entry = None
                    for existing_entry in existing["hooks"][event]:
                        if existing_entry.get("matcher", "") == new_matcher:
                            matched_entry = existing_entry
                            break
                    if matched_entry is not None:
                        # Merge individual hooks into the existing entry
                        existing_cmds = {
                            h.get("command", "") for h in matched_entry.get("hooks", [])
                        }
                        for hook in new_entry.get("hooks", []):
                            if hook.get("command", "") not in existing_cmds:
                                matched_entry["hooks"].append(hook)
                    else:
                        existing["hooks"][event].append(new_entry)

        # Merge MCP servers
        for key in ["enableAllProjectMcpServers", "enabledMcpjsonServers"]:
            if key in new_settings:
                existing[key] = new_settings[key]

        # Write merged settings
        with open(target_settings, "w", encoding="utf-8", newline="\n") as f:
            json.dump(existing, f, indent=2)
        print(f"Merged settings: {target_settings}")

    else:
        # Symlink settings
        if os.path.islink(target_settings):
            os.unlink(target_settings)
        elif os.path.exists(target_settings):
            backup = target_settings + ".backup"
            shutil.move(target_settings, backup)
            print_hint(f"Backed up existing settings to: {backup}")

        os.symlink(src_settings, target_settings)
        print("Linked: settings.local.json")
        gitignore_entries.append(".claude/settings.local.json")

    # Migrate older managed entries: hooks were briefly added with a
    # trailing slash (directory-only pattern that doesn't match symlinks)
    # — that left the hook symlinks unignored on Mozilla branches. We're
    # back to the conventional no-slash shape, which correctly gitignores
    # the symlinks. Drop any leftover trailing-slash variants so the new
    # no-slash entries take effect.
    stale_hook_entries = [
        entry + "/" for entry in gitignore_entries if entry.startswith(".claude/hooks/")
    ]
    if stale_hook_entries:
        remove_from_gitignore(target_dir, stale_hook_entries)

    # Add our items to .gitignore (only what we added, not entire .claude/)
    if gitignore_entries:
        add_to_gitignore(target_dir, gitignore_entries)

    # Offer to set up tech-docs index reference in CLAUDE.local.md
    print("")
    target_claude_local = os.path.join(target_dir, "CLAUDE.local.md")
    print("Tech-docs index file for Claude to consult on demand (e.g. INDEX.md).")
    print("Press Enter to skip.")
    index_path = get_user_input("Path to index file: ", "")
    index_path = index_path.strip()

    if index_path:
        index_path = os.path.expanduser(index_path)
        if not os.path.isfile(index_path):
            print_warning(f"File not found: {index_path}")
            print_hint("You can set this up manually later.")
        else:
            # Check if CLAUDE.local.md already references this file
            existing_content = ""
            if os.path.isfile(target_claude_local):
                with open(target_claude_local, "r") as f:
                    existing_content = f.read()

            if index_path in existing_content:
                print_hint("CLAUDE.local.md already references this index file.")
            else:
                ref_line = (
                    "For technical reference documents, read the index at "
                    f"{index_path} and then read the relevant document as needed."
                )
                with open(target_claude_local, "a") as f:
                    f.write(ref_line + "\n")
                print(f"Updated: {target_claude_local}")

    # Offer to commit the install outputs so worktrees created from
    # this commit (or branches off it) inherit the overlay automatically.
    # The symlinks and (when present) CLAUDE.local.md are gitignored, so
    # `git add -f` is required — this prompt is the one place where
    # setup.py asks for it.
    print("")
    has_claude_local = os.path.isfile(target_claude_local)
    committed = False
    commit_prompt = (
        "Commit the installed overlay now?\n"
        "  - Stages with: git add -f .claude/ .gitignore"
        + (" CLAUDE.local.md" if has_claude_local else "")
        + "\n"
        "  - Commits as:  git commit -m 'Install Claude overlay'\n"
        "  - Worktrees created from this commit will inherit the overlay.\n"
        "Commit now? [y/N]: "
    )
    if get_user_confirmation(commit_prompt, default_non_interactive=False):
        new_branch = None
        if get_user_confirmation(
            "Commit on a new branch (so the current branch stays clean)? " "[y/N]: ",
            default_non_interactive=False,
        ):
            default_name = "claude-overlay"
            entered = get_user_input(
                f"New branch name [{default_name}]: ", default_name
            ).strip()
            new_branch = entered or default_name
        committed = _commit_overlay(target_dir, has_claude_local, new_branch)

    print("")
    print(colors.OK + "✓ Firefox Claude settings installed" + colors.END)
    print_hint(f"  Target: {target_dir}")
    print_hint(f"  Hooks and skills are symlinked from: {FIREFOX_CLAUDE_OVERLAY}")
    if gitignore_entries:
        print_hint(f"  Added {len(gitignore_entries)} entries to .gitignore")
    if committed:
        if is_windows():
            print_hint(
                "  Overlay committed as mode-120000 symlink blobs (same\n"
                "  as POSIX). The .git/hooks/post-checkout hook installed\n"
                "  earlier will re-materialize any symlinks that Git for\n"
                "  Windows fails to create on `git checkout` (you may see\n"
                "  'Permission denied' lines from git followed by a\n"
                "  'post-checkout: re-materialized N .claude/ symlinks'\n"
                "  summary — that's expected; the working tree ends up\n"
                "  correct and git status is clean).\n"
                "  Keep Windows Developer Mode enabled so symlinks remain\n"
                "  createable by `ln -s` (which the hook uses)."
            )
        else:
            print_hint(
                "  Overlay committed on current branch. Worktrees created\n"
                "  from this commit (or branches off it) will inherit the\n"
                "  hooks/skills automatically (core.symlinks=true is set)."
            )
    else:
        manual_files = ".claude/ .gitignore" + (
            " CLAUDE.local.md" if has_claude_local else ""
        )
        print_hint(
            "  Changes left uncommitted. To share the overlay with worktrees:\n"
            "    1. Switch to (or create) a side branch for personal config.\n"
            f"    2. git add -f {manual_files}\n"
            "    3. git commit -m 'Install Claude overlay'\n"
            "    4. git worktree add ../<name> <that-side-branch>"
        )
    print("")
    print_warning("IMPORTANT: Restart Claude Code for changes to take effect")

    return True


def uninstall_firefox_claude(target_dir=None, dry_run=False):
    """
    Remove Firefox-specific Claude settings from a target project.
    Only removes symlinks that point to our overlay.
    """
    print_title("Uninstall Firefox Claude Settings")

    # Ask for target directory if not provided
    if not target_dir:
        target_dir = get_user_input("Enter Firefox project path: ")
        if not target_dir:
            print_error("No target directory provided.")
            return False

    target_dir = os.path.expanduser(target_dir)
    target_claude_dir = os.path.join(target_dir, ".claude")

    if not os.path.isdir(target_claude_dir):
        print_warning(f"No .claude directory found: {target_claude_dir}")
        return True

    target_hooks_dir = os.path.join(target_claude_dir, "hooks")
    target_skills_dir = os.path.join(target_claude_dir, "skills")
    target_agents_dir = os.path.join(target_claude_dir, "agents")
    target_settings = os.path.join(target_claude_dir, "settings.local.json")

    removed = []

    if dry_run:
        print(f"\n{colors.HINT}DRY RUN MODE - Would perform these actions:{colors.END}")
        print(f"  Target: {target_dir}")

    # Remove hook symlinks
    if os.path.isdir(target_hooks_dir):
        for hook in os.listdir(target_hooks_dir):
            hook_path = os.path.join(target_hooks_dir, hook)
            if os.path.islink(hook_path):
                link_target = os.readlink(hook_path)
                if FIREFOX_CLAUDE_OVERLAY in link_target or ".dotfiles" in link_target:
                    if dry_run:
                        print(f"  Would remove symlink: {hook_path}")
                    else:
                        os.unlink(hook_path)
                        print(f"Removed: {hook_path}")
                    removed.append(hook_path)

    # Remove agent symlinks
    if os.path.isdir(target_agents_dir):
        for agent in os.listdir(target_agents_dir):
            agent_path = os.path.join(target_agents_dir, agent)
            if os.path.islink(agent_path):
                link_target = os.readlink(agent_path)
                if FIREFOX_CLAUDE_OVERLAY in link_target or ".dotfiles" in link_target:
                    if dry_run:
                        print(f"  Would remove symlink: {agent_path}")
                    else:
                        os.unlink(agent_path)
                        print(f"Removed: {agent_path}")
                    removed.append(agent_path)

    # Remove skill symlinks (personal and media-skills) and materialized
    # renamed alwu-skill directories.
    if os.path.isdir(target_skills_dir):
        for skill in os.listdir(target_skills_dir):
            skill_path = os.path.join(target_skills_dir, skill)
            if os.path.islink(skill_path):
                link_target = os.readlink(skill_path)
                if (
                    FIREFOX_CLAUDE_OVERLAY in link_target
                    or ALWU_CLAUDE_SKILLS_DIR in link_target
                    or MEDIA_SKILLS_DIR in link_target
                    or ".dotfiles" in link_target
                ):
                    if dry_run:
                        print(f"  Would remove symlink: {skill_path}")
                    else:
                        os.unlink(skill_path)
                        print(f"Removed: {skill_path}")
                    removed.append(skill_path)
            elif _is_materialized_skill(skill_path, skill):
                if dry_run:
                    print(f"  Would remove materialized dir: {skill_path}")
                else:
                    shutil.rmtree(skill_path)
                    print(f"Removed: {skill_path}")
                removed.append(skill_path)

    # Remove settings symlink
    if os.path.islink(target_settings):
        link_target = os.readlink(target_settings)
        if FIREFOX_CLAUDE_OVERLAY in link_target or ".dotfiles" in link_target:
            if dry_run:
                print(f"  Would remove symlink: {target_settings}")
            else:
                os.unlink(target_settings)
                print(f"Removed: {target_settings}")
            removed.append(target_settings)

            # Restore backup if exists
            backup = target_settings + ".backup"
            if os.path.exists(backup):
                if dry_run:
                    print(f"  Would restore backup: {backup}")
                else:
                    shutil.move(backup, target_settings)
                    print(f"Restored: {target_settings}")

    # Clean up empty directories
    for dir_path in [target_hooks_dir, target_skills_dir, target_agents_dir]:
        if os.path.isdir(dir_path) and not os.listdir(dir_path):
            if dry_run:
                print(f"  Would remove empty directory: {dir_path}")
            else:
                os.rmdir(dir_path)
                print(f"Removed empty directory: {dir_path}")

    if dry_run:
        print(f"\n{colors.HINT}Run without --dry-run to apply changes{colors.END}")
        return True

    if removed:
        print("")
        print(colors.OK + f"✓ Removed {len(removed)} item(s)" + colors.END)
    else:
        print_hint("No dotfiles symlinks found to remove")

    return True


def show_claude_security_log():
    """Show blocked access log from the Claude Code security hook."""
    print_title("Claude Security Blocks Log")

    log_file = os.path.join(get_home_dir(), ".claude", "security-blocks.log")
    legacy_log = os.path.join(
        get_home_dir(), ".dotfiles-claude-hooks", "security-blocks.log"
    )

    # Fall back to the legacy location if the new file doesn't exist yet
    # but a pre-migration log is still around.
    if not os.path.exists(log_file) and os.path.exists(legacy_log):
        log_file = legacy_log

    return _show_security_log(log_file)


def show_codex_security_log():
    """Show blocked access log from the Codex security hook."""
    print_title("Codex Security Blocks Log")
    return _show_security_log(os.path.join(get_codex_home(), CODEX_SECURITY_LOG))


def _show_security_log(log_file):
    if not os.path.exists(log_file):
        print_hint(f"No log file found at: {log_file}")
        print_hint("This means no access has been blocked yet")
        return True

    try:
        with open(log_file, "r") as f:
            lines = f.readlines()

        if not lines:
            print_hint("Log file is empty - no blocks recorded")
            return True

        print(f"Blocked access attempts: {len(lines)}")
        print("=" * 60)

        # Show last 20 entries
        for line in lines[-20:]:
            try:
                entry = json.loads(line)
                timestamp = entry.get("timestamp", "Unknown")
                tool = entry.get("tool_name", "Unknown")
                file_path = entry.get("file_path", "Unknown")
                reason = entry.get("reason", "Unknown")

                print(f"\n{colors.WARNING}Blocked:{colors.END} {timestamp}")
                print(f"  Tool:   {tool}")
                print(f"  File:   {file_path}")
                print(f"  Reason: {reason}")
            except json.JSONDecodeError:
                continue

        if len(lines) > 20:
            print(
                f"\n{colors.HINT}... showing last 20 of {len(lines)} entries{colors.END}"
            )

        print("\n" + "=" * 60)
        print(f"Full log: {log_file}")

    except Exception as e:
        print_error(f"Error reading log file: {e}")
        return False

    return True


def claude_session_sync_init(tracker, dry_run=False):
    """Install claude-session-sync tool."""
    print_title("Claude Session Sync")

    if not dry_run and not ensure_symlink_capability():
        print_error("Symlink creation unavailable; skipping claude-session-sync")
        return False

    source_script = os.path.join(BASE_DIR, "claude", "session_sync.py")
    dest_bin = os.path.join(
        get_config()["DOTFILES_LOCAL_BIN_DIR"], "claude-session-sync"
    )
    template_file = os.path.join(BASE_DIR, "claude", "CLAUDE.md.template")
    claude_md = os.path.join(get_home_dir(), ".claude", "CLAUDE.md")

    if dry_run:
        print(f"\n{colors.HINT}DRY RUN MODE - Would perform these actions:{colors.END}")
        print(f"  1. Make executable: {source_script}")
        print(f"  2. Symlink: {dest_bin} -> {source_script}")
        print(f"  3. Append template to: {claude_md}")
        return True

    # 1. chmod +x
    os.chmod(source_script, 0o755)

    # 2. Symlink (~/.local/bin is ours to create, as git_init does)
    os.makedirs(os.path.dirname(dest_bin), exist_ok=True)
    link(source_script, dest_bin, tracker)

    # 3. Append CLAUDE.md.template to ~/.claude/CLAUDE.md
    marker = "## Session Transcript Sync"
    if os.path.exists(claude_md):
        with open(claude_md) as f:
            if marker in f.read():
                print_hint("Session sync instructions already in CLAUDE.md")
                return True

    with open(template_file) as f:
        template_content = f.read()

    os.makedirs(os.path.dirname(claude_md), exist_ok=True)
    with open(claude_md, "a") as f:
        f.write("\n" + template_content)

    tracker.record_lines_appended(claude_md, template_content.splitlines())
    print("✓ Claude session sync installed")
    return True


def main(argv):
    global VERBOSE

    # Parse command-line arguments
    parser = argparse.ArgumentParser(
        description="Setup dotfiles configuration for bash, git, and optional Mozilla tools",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python3 setup.py                    # Install dotfiles and git config
  python3 setup.py --dry-run          # Show what would be done (no changes made)
  python3 setup.py -v                 # Verbose mode (show detailed operations)
  python3 setup.py --mozilla          # Install all Mozilla tools
  python3 setup.py --mozilla firefox tools # Install specific Mozilla tools
  python3 setup.py --dev-tools        # Install all dev tools (shellcheck, ruff, black, markdownlint)
  python3 setup.py --dev-tools ruff black # Install specific dev tools
  python3 setup.py --dry-run --mozilla --dev-tools # Preview full setup
  python3 setup.py --claude-security  # Install Claude Code security hooks
  python3 setup.py --codex-security   # Install Codex security hook
  python3 setup.py --claude-session-sync  # Install claude-session-sync transcript export tool
  python3 setup.py --all              # Install everything (dotfiles + git + mozilla + dev-tools + claude-security + codex-security + claude-session-sync)
  python3 setup.py --show-claude-hooks # Show installed hooks
  python3 setup.py --remove-claude-security # Remove security hooks
  python3 setup.py --remove-codex-security # Remove Codex security hook
  python3 setup.py --install-firefox-claude # Install Firefox Claude settings (prompts for path)
  python3 setup.py --install-firefox-claude /path/to/firefox # Install to specific path
  python3 setup.py --install-firefox-codex # Install Firefox Codex settings (prompts for path)
  python3 setup.py --install-firefox-codex /path/to/firefox # Install to specific path
  python3 setup.py --uninstall-firefox-claude # Remove Firefox Claude settings
        """,
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show detailed operations for debugging",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be done without making any changes",
    )
    parser.add_argument(
        "--mozilla",
        nargs="*",
        help="Install Mozilla toolkit for firefox development (firefox, tools, rust, pernosco)",
    )
    parser.add_argument(
        "--mach-bootstrap",
        nargs="?",
        const="",
        metavar="FIREFOX_DIR",
        help="Run `./mach bootstrap` in a Firefox checkout before the "
        "--mozilla steps that depend on it (implies --mozilla). "
        "Prompts for the path if not provided.",
    )
    parser.add_argument(
        "--dev-tools",
        nargs="*",
        help="Install development tools (shellcheck, ruff, black, markdownlint) and pre-commit hooks",
    )
    parser.add_argument(
        "--claude-security",
        action="store_true",
        help="Install Claude Code security hooks (system-wide, blocks access to credentials)",
    )
    parser.add_argument(
        "--codex-security",
        action="store_true",
        help="Install the same security hook for Codex (all projects, blocks access to credentials)",
    )
    parser.add_argument(
        "--claude-session-sync",
        action="store_true",
        help="Install claude-session-sync transcript export tool",
    )
    parser.add_argument(
        "--remove-claude-security",
        action="store_true",
        help="Remove Claude Code security hooks",
    )
    parser.add_argument(
        "--remove-codex-security",
        action="store_true",
        help="Remove the Codex security hook",
    )
    parser.add_argument(
        "--show-claude-hooks",
        action="store_true",
        help="Show all installed Claude Code hooks",
    )
    parser.add_argument(
        "--show-claude-security-log",
        action="store_true",
        help="Show log of blocked access attempts",
    )
    parser.add_argument(
        "--show-codex-security-log",
        action="store_true",
        help="Show log of access attempts blocked in Codex",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Install all components (dotfiles + git + mozilla + dev-tools + claude-security + codex-security + claude-session-sync)",
    )
    parser.add_argument(
        "--install-firefox-claude",
        nargs="?",
        const="",
        metavar="PATH",
        help="Install Firefox Claude settings (hooks, skills) to a project. Prompts for path if not provided.",
    )
    parser.add_argument(
        "--install-firefox-codex",
        nargs="?",
        const="",
        metavar="PATH",
        help="Install Firefox Codex settings (hooks, agents, config, skills) to a project. Prompts for path if not provided.",
    )
    parser.add_argument(
        "--uninstall-firefox-claude",
        nargs="?",
        const="",
        metavar="PATH",
        help="Remove Firefox Claude settings from a project. Prompts for path if not provided.",
    )
    args = parser.parse_args(argv[1:])

    # Set global flags
    global VERBOSE, DRY_RUN
    VERBOSE = args.verbose
    DRY_RUN = args.dry_run

    # Show dry-run banner
    if DRY_RUN:
        print_title("DRY-RUN MODE - No changes will be made")
        print(
            colors.HINT
            + "This will show what would be done without making any actual changes."
            + colors.END
        )
        print("")

    print_verbose(
        "Arguments parsed: verbose={}, dry_run={}, mozilla={}, dev_tools={}".format(
            args.verbose, args.dry_run, args.mozilla, args.dev_tools
        )
    )
    print_verbose("BASE_DIR: {}".format(BASE_DIR))
    print_verbose("HOME_DIR: {}".format(HOME_DIR))

    # Handle show commands (don't need tracker)
    if args.show_claude_hooks:
        return 0 if show_claude_hooks() else 1

    if args.show_claude_security_log:
        return 0 if show_claude_security_log() else 1

    if args.show_codex_security_log:
        return 0 if show_codex_security_log() else 1

    # Handle removal command (don't need tracker)
    if args.remove_claude_security:
        return 0 if claude_security_remove(DRY_RUN) else 1

    if args.remove_codex_security:
        return 0 if codex_security_remove(DRY_RUN) else 1

    # Handle Firefox project overlay installs/uninstalls (standalone commands)
    if args.install_firefox_claude is not None:
        target = args.install_firefox_claude if args.install_firefox_claude else None
        return 0 if install_firefox_claude(target, DRY_RUN) else 1

    if args.install_firefox_codex is not None:
        target = args.install_firefox_codex if args.install_firefox_codex else None
        return 0 if install_firefox_codex(target, DRY_RUN) else 1

    if args.uninstall_firefox_claude is not None:
        target = (
            args.uninstall_firefox_claude if args.uninstall_firefox_claude else None
        )
        return 0 if uninstall_firefox_claude(target, DRY_RUN) else 1

    # Handle --all flag
    if args.all:
        args.mozilla = args.mozilla or []
        args.dev_tools = args.dev_tools or []
        args.claude_security = True
        args.codex_security = True
        args.claude_session_sync = True

    # Bootstrap only makes sense as the head of the mozilla steps.
    if args.mach_bootstrap is not None and args.mozilla is None:
        args.mozilla = []

    # Create change tracker for rollback capability
    tracker = ChangeTracker()
    print_verbose("ChangeTracker created")

    results = {
        "dotfiles": dotfiles_link(tracker),
        "bash": bash_link(tracker),
        "git": git_init(tracker),
        "mozilla": mozilla_init(args.mozilla, tracker, args.mach_bootstrap),
        "dev-tools": dev_tools_init(args.dev_tools, tracker),
        "claude-security": (
            claude_security_init(tracker, DRY_RUN) if args.claude_security else None
        ),
        "codex-security": (
            codex_security_init(tracker, DRY_RUN) if args.codex_security else None
        ),
        "claude-session-sync": (
            claude_session_sync_init(tracker, DRY_RUN)
            if args.claude_session_sync
            else None
        ),
    }

    show_setup_summary(results)

    # In dry-run mode, skip verification and show final message
    if DRY_RUN:
        print("")
        print_title("DRY-RUN COMPLETE")
        print(colors.HINT + "No changes were made to your system." + colors.END)
        print(
            colors.OK
            + "To actually apply these changes, run without --dry-run flag."
            + colors.END
        )
        return 0

    # Only verify if setup succeeded
    if all(r is not False for r in results.values()):
        # Setup succeeded, run verification
        verification_passed, issues = verify_installation()

        if verification_passed:
            # Both setup and verification successful
            print_hint(
                "Please run `$ source ~/.bashrc` to turn on the environment settings"
            )
            return 0
        else:
            # Setup succeeded but verification failed
            print_error("Installation verification failed!")
            print_error("Fix the issues above and re-run setup.py")

            # Offer rollback for verification failures
            if tracker.has_changes():
                print_warning(
                    "Setup made {} change(s) before verification failed".format(
                        tracker.get_change_count()
                    )
                )
                if get_user_confirmation(
                    "Rollback all changes? [y/N]: ", default_non_interactive=False
                ):
                    rollback_changes(tracker)

            return 1
    else:
        # Setup failed
        # Offer rollback
        if tracker.has_changes():
            print_warning(
                "Setup made {} change(s) before failing".format(
                    tracker.get_change_count()
                )
            )
            if get_user_confirmation(
                "Rollback all changes? [y/N]: ", default_non_interactive=False
            ):
                rollback_changes(tracker)
            else:
                print("Changes kept. You can re-run setup.py after fixing issues.")

        return 1


if __name__ == "__main__":
    try:
        exit_code = main(sys.argv)
        sys.exit(exit_code)
    except KeyboardInterrupt:
        print("abort")
        sys.exit(130)  # Standard exit code for SIGINT
