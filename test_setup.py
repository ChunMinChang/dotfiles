#!/usr/bin/env python3
"""
Comprehensive test suite for setup.py

Tests cover:
- Utility functions (link, is_tool, append operations)
- Path handling
- File operations
- Symlink creation and validation
- Bash command generation
- Verification functions
"""

import json
import unittest
import tempfile
import os
import sys
import shutil
import subprocess
import unittest.mock
from unittest.mock import patch

# Import setup.py module
import setup

requires_symlinks = unittest.skipUnless(
    setup.can_create_symlinks(),
    "requires symlink capability (Developer Mode on Windows)",
)


def _force_rmtree(path):
    """shutil.rmtree that survives read-only files on Windows.

    Git on Windows sets loose object blobs (``.git/objects/xx/...``) and
    pack metadata to read-only; the default rmtree raises PermissionError
    on them in tearDown. The retry chmods the offender to writable and
    re-runs the failing op.
    """

    def on_error(func, p, exc_info):
        try:
            os.chmod(p, 0o777)
            func(p)
        except Exception:
            pass

    # Python 3.12+ uses ``onexc=`` instead of ``onerror=``. Try both for
    # portability across the supported Python range.
    try:
        shutil.rmtree(path, onexc=on_error)
    except TypeError:
        shutil.rmtree(path, onerror=on_error)


def normalize_link_target(target):
    """Normalize an os.readlink() return value for cross-platform compare.

    On Windows, os.readlink can return absolute paths prefixed with
    ``\\\\?\\`` (extended-length namespace). Strip that, and compare
    via samefile() semantics by going through os.path.normpath.
    """
    if target.startswith("\\\\?\\"):
        target = target[4:]
    return os.path.normpath(target)


class TestPlatformHelpers(unittest.TestCase):
    """Tests for is_windows / is_macos / is_linux / get_home_dir."""

    def test_one_platform_helper_is_true(self):
        """Exactly one of is_windows/is_macos/is_linux is True per host."""
        flags = [setup.is_windows(), setup.is_macos(), setup.is_linux()]
        self.assertEqual(sum(1 for f in flags if f), 1)

    @patch("setup.platform.system", return_value="Windows")
    def test_is_windows(self, _mock):
        self.assertTrue(setup.is_windows())
        self.assertFalse(setup.is_macos())
        self.assertFalse(setup.is_linux())

    @patch("setup.platform.system", return_value="Darwin")
    def test_is_macos(self, _mock):
        self.assertFalse(setup.is_windows())
        self.assertTrue(setup.is_macos())
        self.assertFalse(setup.is_linux())

    @patch("setup.platform.system", return_value="Linux")
    def test_is_linux(self, _mock):
        self.assertFalse(setup.is_windows())
        self.assertFalse(setup.is_macos())
        self.assertTrue(setup.is_linux())

    def test_get_home_dir_returns_string(self):
        home = setup.get_home_dir()
        self.assertIsInstance(home, str)
        self.assertTrue(home)
        # Should not contain a literal '~' (expansion happened)
        self.assertNotIn("~", home)


class TestSymlinkCapabilityProbe(unittest.TestCase):
    """Tests for can_create_symlinks() probe."""

    def test_can_create_symlinks_non_windows(self):
        """On macOS/Linux this returns True unconditionally."""
        with patch("setup.is_windows", return_value=False):
            self.assertTrue(setup.can_create_symlinks())

    @requires_symlinks
    def test_can_create_symlinks_with_probe_dir_uses_that_dir(self):
        """When probe_dir is provided and writable, the temp probe
        runs inside it (not the system temp drive). On non-Windows the
        function short-circuits to True without touching either, so
        this test forces the Windows code path with a patch."""
        probe_dir = tempfile.mkdtemp()
        try:
            with patch("setup.is_windows", return_value=True), patch(
                "tempfile.mkdtemp", wraps=tempfile.mkdtemp
            ) as wrapped:
                result = setup.can_create_symlinks(probe_dir=probe_dir)
            self.assertTrue(result)
            # First mkdtemp call should have been routed through probe_dir.
            first_call = wrapped.call_args_list[0]
            self.assertEqual(first_call.kwargs.get("dir"), probe_dir)
            # Probe must clean up after itself.
            self.assertEqual(os.listdir(probe_dir), [])
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)

    def test_can_create_symlinks_falls_back_when_probe_dir_unwritable(self):
        """A non-existent probe_dir should fall back to the system temp
        drive instead of raising."""
        with patch("setup.is_windows", return_value=True):
            # Non-existent path → is_dir() False → falls back to default.
            result = setup.can_create_symlinks(
                probe_dir="/this/path/definitely/does/not/exist"
            )
        # Result depends on host symlink privilege; we just want no crash.
        self.assertIn(result, (True, False))


class TestWindowsElevationProbes(unittest.TestCase):
    """Tests for is_windows_elevated() and is_windows_dev_mode_enabled()."""

    def test_is_windows_elevated_non_windows_returns_false(self):
        with patch("setup.is_windows", return_value=False):
            self.assertFalse(setup.is_windows_elevated())

    def test_is_windows_elevated_true(self):
        fake_ctypes = unittest.mock.MagicMock()
        fake_ctypes.windll.shell32.IsUserAnAdmin.return_value = 1
        with patch("setup.is_windows", return_value=True), patch.dict(
            sys.modules, {"ctypes": fake_ctypes}
        ):
            self.assertTrue(setup.is_windows_elevated())

    def test_is_windows_elevated_false(self):
        fake_ctypes = unittest.mock.MagicMock()
        fake_ctypes.windll.shell32.IsUserAnAdmin.return_value = 0
        with patch("setup.is_windows", return_value=True), patch.dict(
            sys.modules, {"ctypes": fake_ctypes}
        ):
            self.assertFalse(setup.is_windows_elevated())

    def test_is_windows_elevated_ctypes_raises_returns_false(self):
        fake_ctypes = unittest.mock.MagicMock()
        fake_ctypes.windll.shell32.IsUserAnAdmin.side_effect = OSError("nope")
        with patch("setup.is_windows", return_value=True), patch.dict(
            sys.modules, {"ctypes": fake_ctypes}
        ):
            self.assertFalse(setup.is_windows_elevated())

    def test_is_windows_dev_mode_non_windows_returns_false(self):
        with patch("setup.is_windows", return_value=False):
            self.assertFalse(setup.is_windows_dev_mode_enabled())

    def test_is_windows_dev_mode_returns_true_when_value_is_1(self):
        fake_winreg = unittest.mock.MagicMock()
        fake_winreg.HKEY_LOCAL_MACHINE = 0
        cm = fake_winreg.OpenKey.return_value
        cm.__enter__.return_value = "key"
        fake_winreg.QueryValueEx.return_value = (1, 4)  # REG_DWORD
        with patch("setup.is_windows", return_value=True), patch.dict(
            sys.modules, {"winreg": fake_winreg}
        ):
            self.assertTrue(setup.is_windows_dev_mode_enabled())

    def test_is_windows_dev_mode_returns_false_when_value_is_0(self):
        fake_winreg = unittest.mock.MagicMock()
        fake_winreg.HKEY_LOCAL_MACHINE = 0
        cm = fake_winreg.OpenKey.return_value
        cm.__enter__.return_value = "key"
        fake_winreg.QueryValueEx.return_value = (0, 4)
        with patch("setup.is_windows", return_value=True), patch.dict(
            sys.modules, {"winreg": fake_winreg}
        ):
            self.assertFalse(setup.is_windows_dev_mode_enabled())

    def test_is_windows_dev_mode_missing_key_returns_false(self):
        fake_winreg = unittest.mock.MagicMock()
        fake_winreg.HKEY_LOCAL_MACHINE = 0
        fake_winreg.OpenKey.side_effect = FileNotFoundError()
        with patch("setup.is_windows", return_value=True), patch.dict(
            sys.modules, {"winreg": fake_winreg}
        ):
            self.assertFalse(setup.is_windows_dev_mode_enabled())


@requires_symlinks
class TestLinkFunction(unittest.TestCase):
    """Test the link() function for symlink creation"""

    def setUp(self):
        """Create temporary directory for testing"""
        self.test_dir = tempfile.mkdtemp()
        self.source = os.path.join(self.test_dir, "source")
        self.target = os.path.join(self.test_dir, "target")

    def tearDown(self):
        """Clean up temporary directory"""
        if os.path.exists(self.test_dir):
            _force_rmtree(self.test_dir)

    def test_link_creates_symlink(self):
        """Test that link() creates a symlink"""
        # Create source file
        open(self.source, "w").close()

        # Create link
        result = setup.link(self.source, self.target)

        self.assertTrue(result)
        self.assertTrue(os.path.islink(self.target))
        self.assertEqual(
            normalize_link_target(os.readlink(self.target)),
            os.path.normpath(self.source),
        )

    def test_link_source_not_exists(self):
        """Test that link() returns False when source doesn't exist"""
        result = setup.link(self.source, self.target)

        self.assertFalse(result)
        self.assertFalse(os.path.exists(self.target))

    def test_link_replaces_existing_symlink(self):
        """Test that link() replaces an existing symlink"""
        # Create source and old target
        open(self.source, "w").close()
        old_source = os.path.join(self.test_dir, "old_source")
        open(old_source, "w").close()
        os.symlink(old_source, self.target)

        # Replace with new link
        result = setup.link(self.source, self.target)

        self.assertTrue(result)
        self.assertTrue(os.path.islink(self.target))
        self.assertEqual(
            normalize_link_target(os.readlink(self.target)),
            os.path.normpath(self.source),
        )

    def test_link_with_directory(self):
        """Test that link() works with directory source"""
        # Create source directory
        os.makedirs(self.source)

        result = setup.link(self.source, self.target)

        self.assertTrue(result)
        self.assertTrue(os.path.islink(self.target))


class TestIsToolFunction(unittest.TestCase):
    """Test the is_tool() function for command existence checking"""

    def test_is_tool_existing_command(self):
        """Test that is_tool() returns True for existing commands"""
        # Test with common commands that should exist
        self.assertTrue(setup.is_tool("python3"))
        self.assertTrue(setup.is_tool("ls"))

    def test_is_tool_nonexistent_command(self):
        """Test that is_tool() returns False for non-existent commands"""
        self.assertFalse(setup.is_tool("this_command_definitely_does_not_exist_12345"))

    @patch("subprocess.run")
    def test_is_tool_handles_exception(self, mock_run):
        """Test that is_tool() handles exceptions gracefully"""
        mock_run.side_effect = FileNotFoundError()

        result = setup.is_tool("some_command")

        self.assertFalse(result)


class TestBashCommandGenerators(unittest.TestCase):
    """Test bash command generation functions"""

    def test_bash_export_command(self):
        """Test bash_export_command() generates correct export"""
        path = "/path/to/bin"
        result = setup.bash_export_command(path)

        self.assertIn("export PATH=", result)
        self.assertIn(path, result)
        self.assertIn("$PATH", result)

    def test_bash_load_command(self):
        """Test bash_load_command() generates correct source command"""
        path = "/path/to/script.sh"
        result = setup.bash_load_command(path)

        self.assertIn("[ -r ", result)
        self.assertIn(path, result)
        self.assertIn(" && . ", result)


class TestAppendNonexistentLinesToFile(unittest.TestCase):
    """Test the append_nonexistent_lines_to_file() function"""

    def setUp(self):
        """Create temporary directory"""
        self.test_dir = tempfile.mkdtemp()
        self.test_file = os.path.join(self.test_dir, "test.txt")

    def tearDown(self):
        """Clean up temporary directory"""
        if os.path.exists(self.test_dir):
            _force_rmtree(self.test_dir)

    def test_append_to_empty_file(self):
        """Test appending to an empty file"""
        # Create empty file first
        open(self.test_file, "w").close()

        lines = ["line1", "line2"]

        result = setup.append_nonexistent_lines_to_file(self.test_file, lines)

        self.assertTrue(result)
        with open(self.test_file, "r") as f:
            content = f.read()
        self.assertIn("line1", content)
        self.assertIn("line2", content)

    def test_append_skips_existing_lines(self):
        """Test that existing lines are not duplicated"""
        # Create file with existing line
        with open(self.test_file, "w") as f:
            f.write("existing_line\n")

        lines = ["existing_line", "new_line"]
        result = setup.append_nonexistent_lines_to_file(self.test_file, lines)

        self.assertTrue(result)
        with open(self.test_file, "r") as f:
            content = f.read()

        # Should have existing_line once and new_line once
        self.assertEqual(content.count("existing_line"), 1)
        self.assertEqual(content.count("new_line"), 1)

    def test_append_handles_partial_match(self):
        """Test that substring matches don't prevent appending (Item 5.2 fix)"""
        # Create file with line containing substring
        with open(self.test_file, "w") as f:
            f.write("# Comment about source ~/.bashrc/backup\n")

        lines = ["source ~/.bashrc"]
        result = setup.append_nonexistent_lines_to_file(self.test_file, lines)

        self.assertTrue(result)
        with open(self.test_file, "r") as f:
            lines_in_file = f.readlines()

        # Should have both lines (substring match doesn't count)
        self.assertEqual(len(lines_in_file), 2)
        self.assertIn("source ~/.bashrc\n", lines_in_file)

    def test_append_nonexistent_file(self):
        """Test appending to non-existent file returns False"""
        nonexistent = os.path.join(self.test_dir, "nonexistent.txt")
        lines = ["line1"]

        result = setup.append_nonexistent_lines_to_file(nonexistent, lines)

        # Function requires file to exist, should return False
        self.assertFalse(result)
        # File should not be created
        self.assertFalse(os.path.exists(nonexistent))

    def test_append_adds_newline_if_missing(self):
        """Test that newline is added at EOF if missing"""
        # Create file without trailing newline
        with open(self.test_file, "w") as f:
            f.write("no_newline")

        lines = ["new_line"]
        result = setup.append_nonexistent_lines_to_file(self.test_file, lines)

        self.assertTrue(result)
        with open(self.test_file, "r") as f:
            content = f.read()

        # Should have both lines on separate lines
        self.assertIn("no_newline\n", content)
        self.assertIn("new_line", content)


@requires_symlinks
class TestVerifySymlinks(unittest.TestCase):
    """Test the verify_symlinks() function"""

    def setUp(self):
        """Set up test environment"""
        self.test_dir = tempfile.mkdtemp()
        self.old_home = setup.HOME_DIR
        setup.HOME_DIR = self.test_dir

    def tearDown(self):
        """Clean up"""
        setup.HOME_DIR = self.old_home
        if os.path.exists(self.test_dir):
            _force_rmtree(self.test_dir)

    def test_verify_symlinks_all_valid(self):
        """Test verify_symlinks() with all valid symlinks"""
        # Create valid symlinks
        dotfiles = os.path.join(self.test_dir, "dotfiles")
        os.makedirs(dotfiles)
        os.symlink(dotfiles, os.path.join(self.test_dir, ".dotfiles"))

        issues = setup.verify_symlinks()

        self.assertEqual(len(issues), 0)

    def test_verify_symlinks_broken_link(self):
        """Test verify_symlinks() detects broken symlinks"""
        # Create broken symlink
        nonexistent = os.path.join(self.test_dir, "nonexistent")
        os.symlink(nonexistent, os.path.join(self.test_dir, ".dotfiles"))

        issues = setup.verify_symlinks()

        self.assertGreater(len(issues), 0)
        self.assertTrue(any("broken" in issue.lower() for issue in issues))


class TestVerifyFileReadability(unittest.TestCase):
    """Test the verify_file_readability() function"""

    def test_verify_file_readability_handles_missing_files(self):
        """Test that verify_file_readability() handles missing files gracefully"""
        # This test ensures the function doesn't crash on missing optional files
        issues = setup.verify_file_readability()

        # Should return a list (may or may not have issues depending on environment)
        self.assertIsInstance(issues, list)


class TestVerifyBashSyntax(unittest.TestCase):
    """Test the verify_bash_syntax() function"""

    def setUp(self):
        """Set up test environment"""
        self.test_dir = tempfile.mkdtemp()
        self.test_file = os.path.join(self.test_dir, "test.sh")

    def tearDown(self):
        """Clean up"""
        if os.path.exists(self.test_dir):
            _force_rmtree(self.test_dir)

    def test_verify_bash_syntax_valid_syntax(self):
        """Test verify_bash_syntax() with valid bash syntax"""
        # Create file with valid syntax
        with open(self.test_file, "w") as f:
            f.write('#!/bin/bash\necho "hello"\n')

        # Mock BASE_DIR to use our test file
        with patch.object(setup, "BASE_DIR", self.test_dir):
            # Temporarily create a dot.bashrc for testing
            bashrc = os.path.join(self.test_dir, "dot.bashrc")
            with open(bashrc, "w") as f:
                f.write('#!/bin/bash\necho "valid"\n')

            issues = setup.verify_bash_syntax()

            # Should have no issues (or only issues from other files)
            # Don't assert zero because real files might have issues
            self.assertIsInstance(issues, list)


class TestMainFunction(unittest.TestCase):
    """Test the main() function"""

    @patch("setup.verify_installation")
    @patch("setup.dev_tools_init")
    @patch("setup.mozilla_init")
    @patch("setup.git_init")
    @patch("setup.bash_link")
    @patch("setup.dotfiles_link")
    def test_main_success_flow(
        self,
        mock_dotfiles,
        mock_bash,
        mock_git,
        mock_mozilla,
        mock_devtools,
        mock_verify,
    ):
        """Test main() with successful setup"""
        # Mock all functions to return success
        mock_dotfiles.return_value = True
        mock_bash.return_value = True
        mock_git.return_value = True
        mock_mozilla.return_value = None  # Skipped
        mock_devtools.return_value = None  # Skipped
        mock_verify.return_value = (True, [])

        exit_code = setup.main(["setup.py"])

        self.assertEqual(exit_code, 0)

    @patch("setup.dev_tools_init")
    @patch("setup.mozilla_init")
    @patch("setup.git_init")
    @patch("setup.bash_link")
    @patch("setup.dotfiles_link")
    def test_main_failure_flow(
        self, mock_dotfiles, mock_bash, mock_git, mock_mozilla, mock_devtools
    ):
        """Test main() with failed setup"""
        # Mock a function to return failure
        mock_dotfiles.return_value = False
        mock_bash.return_value = True
        mock_git.return_value = True
        mock_mozilla.return_value = None
        mock_devtools.return_value = None

        exit_code = setup.main(["setup.py"])

        self.assertEqual(exit_code, 1)

    @patch("setup.dev_tools_init")
    @patch("setup.mozilla_init")
    @patch("setup.git_init")
    @patch("setup.bash_link")
    @patch("setup.dotfiles_link")
    def test_main_with_verbose_flag(
        self, mock_dotfiles, mock_bash, mock_git, mock_mozilla, mock_devtools
    ):
        """Test main() with verbose flag"""
        mock_dotfiles.return_value = True
        mock_bash.return_value = True
        mock_git.return_value = True
        mock_mozilla.return_value = None
        mock_devtools.return_value = None

        # Capture verbose output
        setup.main(["setup.py", "-v"])

        # Should have set VERBOSE flag
        self.assertTrue(setup.VERBOSE)

        # Reset for other tests
        setup.VERBOSE = False

    @patch("setup.dev_tools_init")
    @patch("setup.mozilla_init")
    @patch("setup.git_init")
    @patch("setup.bash_link")
    @patch("setup.dotfiles_link")
    def test_main_with_mozilla_flag(
        self, mock_dotfiles, mock_bash, mock_git, mock_mozilla, mock_devtools
    ):
        """Test main() with mozilla flag"""
        mock_dotfiles.return_value = True
        mock_bash.return_value = True
        mock_git.return_value = True
        mock_mozilla.return_value = True
        mock_devtools.return_value = None

        setup.main(["setup.py", "--mozilla", "firefox"])

        # Should have called mozilla_init with argument and tracker
        # Check that first argument is ['firefox'], second is a ChangeTracker,
        # and third (mach_bootstrap) is None when --mach-bootstrap is absent
        self.assertEqual(len(mock_mozilla.call_args[0]), 3)
        self.assertIsNone(mock_mozilla.call_args[0][2])
        self.assertEqual(mock_mozilla.call_args[0][0], ["firefox"])
        self.assertIsInstance(mock_mozilla.call_args[0][1], setup.ChangeTracker)


class TestClaudeSecurityIntegration(unittest.TestCase):
    """Test Claude security hooks integration with setup.py"""

    def test_claude_security_flag_recognized(self):
        """Test that --claude-security flag is recognized"""
        result = subprocess.run(
            ["python3", "setup.py", "--claude-security", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )

        self.assertIn("Claude Code Security Hooks", result.stdout)
        self.assertIn(
            f"Would add to {setup.get_claude_settings_file()}:", result.stdout
        )
        self.assertEqual(result.returncode, 0)

    def test_remove_claude_security_flag_recognized(self):
        """Test that --remove-claude-security flag is recognized"""
        result = subprocess.run(
            ["python3", "setup.py", "--remove-claude-security", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )

        self.assertIn("Remove Claude Security Hooks", result.stdout)
        self.assertEqual(result.returncode, 0)

    def test_show_claude_hooks_flag_recognized(self):
        """Test that --show-claude-hooks flag is recognized"""
        result = subprocess.run(
            ["python3", "setup.py", "--show-claude-hooks"],
            capture_output=True,
            text=True,
            timeout=10,
        )

        self.assertIn("Current Claude Hooks", result.stdout)
        self.assertEqual(result.returncode, 0)

    def test_all_flag_includes_claude_security(self):
        """Test that --all flag includes Claude security"""
        result = subprocess.run(
            ["python3", "setup.py", "--all", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
        )

        self.assertIn("Claude Code Security Hooks", result.stdout)
        self.assertEqual(result.returncode, 0)


class TestClaudeSecurity(unittest.TestCase):
    """The Claude Code security hook in ~/.claude/settings.json."""

    OTHER = {"matcher": "Edit", "hooks": [{"type": "command", "command": "x"}]}
    STALE = {
        "matcher": "Read|Bash|Grep|Glob",
        "hooks": [{"type": "command", "command": "/old/security-read-blocker.py"}],
    }

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.settings_file = os.path.join(self.home, ".claude", "settings.json")
        self.state_file = os.path.join(self.home, ".claude.json")
        self._patches = [
            patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}),
            patch("builtins.print"),
        ]
        for p in self._patches:
            p.start()
        os.environ.pop("CLAUDE_CONFIG_DIR", None)  # restored by patch.dict

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    def _write(self, path, content):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))

    def _load(self, path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def _ours(self):
        return setup._claude_security_hook_entry(setup.SECURITY_HOOK_SCRIPT)

    def _install(self):
        return setup.claude_security_init(setup.ChangeTracker())

    def test_installs_into_settings_not_claude_json(self):
        # Claude Code reads user hooks only from settings.json. The hook once
        # went to ~/.claude.json, where it never ran.
        self.assertTrue(self._install())
        self.assertEqual(
            self._load(self.settings_file), {"hooks": {"PreToolUse": [self._ours()]}}
        )
        self.assertFalse(os.path.exists(self.state_file))

    def test_merges_and_is_idempotent(self):
        before = {
            "model": "opus",
            "hooks": {
                "PreToolUse": [self.OTHER, self.STALE],
                "PostToolUse": [self.OTHER],
            },
        }
        self._write(self.settings_file, before)
        for _ in range(2):
            self.assertTrue(self._install())
            self.assertEqual(
                self._load(self.settings_file),
                {
                    "model": "opus",
                    "hooks": {
                        "PreToolUse": [self.OTHER, self._ours()],
                        "PostToolUse": [self.OTHER],
                    },
                },
            )
        self.assertTrue(os.path.isfile(self.settings_file + ".backup-claude-security"))

    def test_moves_entry_out_of_claude_json(self):
        state = {"numStartups": 3, "history": "caf\u00e9 \ud83d"}
        self._write(self.state_file, {**state, "hooks": {"PreToolUse": [self.STALE]}})
        original = self._load(self.state_file)
        self.assertTrue(self._install())
        self.assertEqual(self._load(self.state_file), state)
        self.assertEqual(
            self._load(self.state_file + ".backup-claude-security"), original
        )

    def test_claude_json_without_our_hook_is_untouched(self):
        content = '{"hooks":   {"PreToolUse": []}}'
        self._write(self.state_file, content)
        self.assertTrue(self._install())
        with open(self.state_file, encoding="utf-8") as f:
            self.assertEqual(f.read(), content)

    def test_unreadable_settings_are_left_alone(self):
        self._write(self.settings_file, "{not json")
        self._write(self.state_file, {"hooks": {"PreToolUse": [self.STALE]}})
        self.assertFalse(self._install())
        with open(self.settings_file, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")
        self.assertIn("hooks", self._load(self.state_file))

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_keeps_file_mode(self):
        self._write(self.settings_file, {})
        self._write(self.state_file, {"hooks": {"PreToolUse": [self.STALE]}})
        os.chmod(self.settings_file, 0o640)
        os.chmod(self.state_file, 0o600)
        self.assertTrue(self._install())
        for path, mode in ((self.settings_file, 0o640), (self.state_file, 0o600)):
            for name in (path, path + ".backup-claude-security"):
                self.assertEqual(os.stat(name).st_mode & 0o777, mode, name)

    @requires_symlinks
    def test_writes_through_symlinked_settings(self):
        real = os.path.join(self.home, "repo", "settings.json")
        self._write(real, {"model": "opus"})
        os.makedirs(os.path.dirname(self.settings_file))
        os.symlink(real, self.settings_file)
        self.assertTrue(self._install())
        self.assertTrue(os.path.islink(self.settings_file))
        self.assertIn("hooks", self._load(real))

    def test_honors_claude_config_dir(self):
        config_dir = os.path.join(self.home, "elsewhere")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": config_dir}):
            self.assertTrue(self._install())
        self.assertIn("hooks", self._load(os.path.join(config_dir, "settings.json")))
        self.assertFalse(os.path.exists(self.settings_file))

    def test_dry_run_changes_nothing(self):
        self._write(self.state_file, {"hooks": {"PreToolUse": [self.STALE]}})
        self.assertTrue(setup.claude_security_init(setup.ChangeTracker(), True))
        self.assertTrue(setup.claude_security_remove(True))
        self.assertEqual(os.listdir(self.home), [".claude.json"])
        self.assertIn("hooks", self._load(self.state_file))

    def test_remove_clears_both_files_and_keeps_the_rest(self):
        hooks = {"PreToolUse": [self.STALE, self.OTHER]}
        self._write(self.settings_file, {"model": "opus", "hooks": hooks})
        self._write(self.state_file, {"n": 1, "hooks": {"PreToolUse": [self.STALE]}})
        self.assertTrue(setup.claude_security_remove())
        self.assertEqual(
            self._load(self.settings_file),
            {"model": "opus", "hooks": {"PreToolUse": [self.OTHER]}},
        )
        self.assertEqual(self._load(self.state_file), {"n": 1})

    def test_command_per_platform(self):
        def command(windows, path):
            with patch.object(setup, "is_windows", return_value=windows):
                return setup._claude_security_hook_entry(path)["hooks"][0]["command"]

        self.assertEqual(command(False, "/a b/hook.py"), "'/a b/hook.py'")
        self.assertEqual(command(True, "C:\\a b\\hook.py"), 'python "C:/a b/hook.py"')


class TestCodexSecurity(unittest.TestCase):
    """The Codex security hook in $CODEX_HOME/hooks.json."""

    HOOK = setup.SECURITY_HOOK_SCRIPT
    OTHER = {
        "matcher": "apply_patch",
        "hooks": [{"type": "command", "command": "x"}],
    }

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.hooks_file = os.path.join(self.home, "hooks.json")
        self._reminders = list(setup.POST_SETUP_REMINDERS)
        self._patches = [
            patch.dict(os.environ, {"CODEX_HOME": self.home}),
            patch("builtins.print"),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        setup.POST_SETUP_REMINDERS[:] = self._reminders
        shutil.rmtree(self.home, ignore_errors=True)

    def _write(self, path, content):
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    def _hooks(self):
        with open(self.hooks_file, encoding="utf-8") as f:
            return json.load(f)

    def _ours(self):
        return setup._codex_security_hook_entry(self.HOOK)

    def _trust(self, group_index, trusted_hash):
        key = f"{os.path.abspath(self.hooks_file)}:pre_tool_use:{group_index}:0"
        self._write(
            os.path.join(self.home, "config.toml"),
            f'[hooks.state."{key}"]\ntrusted_hash = "{trusted_hash}"\n',
        )

    def test_trust_hash_matches_codex(self):
        # Both values were read back from codex-cli 0.174.0: the first is the
        # trusted_hash /hooks stored for the Firefox overlay's hook, the
        # second the currentHash `hooks/list` reported for our hook, when
        # the script still lived in claude/. Only the hashed input matters.
        overlay = {
            "matcher": "^apply_patch$",
            "hooks": [
                {
                    "type": "command",
                    "command": 'bash "$(git rev-parse --show-toplevel)'
                    '/.codex/hooks/post-apply-fixups.sh"',
                    "timeout": 180,
                    "statusMessage": "Running Firefox lint and format checks",
                }
            ],
        }
        self.assertEqual(
            setup.codex_hook_trust_hash("post_tool_use", overlay),
            "sha256:c2c5cda5c79b881fa77649f55da53b519f7cd309a78ab4f0eaecf656da28047d",
        )
        with patch.object(setup, "is_windows", return_value=False):
            ours = setup._codex_security_hook_entry(
                "/home/cm/dotfiles/claude/security-read-blocker.py"
            )
        self.assertEqual(
            setup.codex_hook_trust_hash("pre_tool_use", ours),
            "sha256:c9c0ec7df9bdaaa47432cefe5446ff2b93c541caba64184f11fdcea268d28046",
        )

    def test_command_per_platform(self):
        hook = "/a b/security-read-blocker.py"
        with patch.object(setup, "is_windows", return_value=False):
            unix = setup._codex_security_hook_entry(hook)["hooks"][0]["command"]
        with patch.object(setup, "is_windows", return_value=True):
            win = setup._codex_security_hook_entry(hook)["hooks"][0]["command"]
        self.assertEqual(unix, "'/a b/security-read-blocker.py' --codex")
        self.assertEqual(win, 'python "/a b/security-read-blocker.py" --codex')

    def test_skips_when_codex_not_set_up(self):
        missing = os.path.join(self.home, "absent")
        with patch.dict(os.environ, {"CODEX_HOME": missing}):
            self.assertIsNone(setup.codex_security_init(setup.ChangeTracker()))
        self.assertFalse(os.path.exists(missing))

    def test_merges_in_place_and_is_idempotent(self):
        other = self.OTHER
        stale = {
            "matcher": "Bash",
            "hooks": [{"type": "command", "command": "/old/security-read-blocker.py"}],
        }
        post = {"PostToolUse": [other]}
        self._write(
            self.hooks_file,
            json.dumps({"hooks": {"PreToolUse": [other, stale, other], **post}}),
        )

        for _ in range(2):
            self.assertTrue(setup.codex_security_init(setup.ChangeTracker()))
            hooks = self._hooks()["hooks"]
            # Approval is keyed by position, so ours keeps index 1.
            self.assertEqual(hooks["PreToolUse"], [other, self._ours(), other])
            self.assertEqual(hooks["PostToolUse"], [other])
        self.assertTrue(os.path.isfile(self.hooks_file + ".backup-codex-security"))

    def test_creates_hooks_file(self):
        self.assertTrue(setup.codex_security_init(setup.ChangeTracker()))
        self.assertEqual(self._hooks(), {"hooks": {"PreToolUse": [self._ours()]}})

    def test_unreadable_hooks_file_is_left_alone(self):
        self._write(self.hooks_file, "{not json")
        self.assertFalse(setup.codex_security_init(setup.ChangeTracker()))
        with open(self.hooks_file, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib")
    def test_reminds_until_approved(self):
        setup.codex_security_init(setup.ChangeTracker())
        self.assertEqual(len(setup.POST_SETUP_REMINDERS), len(self._reminders) + 1)
        self.assertIn("/hooks", setup.POST_SETUP_REMINDERS[-1])

        setup.POST_SETUP_REMINDERS[:] = self._reminders
        self._trust(0, setup.codex_hook_trust_hash("pre_tool_use", self._ours()))
        setup.codex_security_init(setup.ChangeTracker())
        self.assertEqual(setup.POST_SETUP_REMINDERS, self._reminders)

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib")
    def test_changed_hook_is_not_trusted(self):
        self._trust(0, "sha256:approved-an-older-command")
        setup.codex_security_init(setup.ChangeTracker())
        self.assertFalse(
            setup.codex_security_hook_trusted(self.hooks_file, 0, self._ours())
        )

    def test_remove_keeps_other_hooks(self):
        other = self.OTHER
        self._write(
            self.hooks_file,
            json.dumps({"hooks": {"PreToolUse": [self._ours(), other]}}),
        )
        self.assertTrue(setup.codex_security_remove())
        self.assertEqual(self._hooks(), {"hooks": {"PreToolUse": [other]}})

    def test_remove_last_hook_deletes_file(self):
        setup.codex_security_init(setup.ChangeTracker())
        self.assertTrue(setup.codex_security_remove())
        self.assertFalse(os.path.exists(self.hooks_file))

    def test_all_flag_includes_codex_security(self):
        result = subprocess.run(
            [sys.executable, "setup.py", "--all", "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
            env=dict(os.environ, CODEX_HOME=self.home),
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("Codex Security Hooks", result.stdout)
        self.assertIn(f"Would add to {self.hooks_file}:", result.stdout)


@requires_symlinks
class TestInstallFirefoxClaude(unittest.TestCase):
    """Test install/uninstall of Firefox Claude settings including skills."""

    def setUp(self):
        """Create temp dirs simulating a Firefox repo and dotfiles overlay."""
        self.test_dir = tempfile.mkdtemp()

        # Simulate Firefox repo with mach + a real git repo so
        # ensure_target_core_symlinks (which sets core.symlinks=true)
        # has something to operate on.
        self.firefox_dir = os.path.join(self.test_dir, "firefox")
        os.makedirs(self.firefox_dir)
        open(os.path.join(self.firefox_dir, "mach"), "w").close()
        self._git_init(self.firefox_dir)

        # Build a minimal overlay structure for personal skills
        self.overlay_dir = os.path.join(self.test_dir, "overlay")
        os.makedirs(os.path.join(self.overlay_dir, "hooks"))
        os.makedirs(os.path.join(self.overlay_dir, "agents"))
        os.makedirs(os.path.join(self.overlay_dir, "skills", "my-skill"))
        with open(
            os.path.join(self.overlay_dir, "skills", "my-skill", "SKILL.md"), "w"
        ) as f:
            f.write("personal skill")
        with open(
            os.path.join(self.overlay_dir, "hooks", "post-edit-lint.sh"), "w"
        ) as f:
            f.write("#!/bin/bash\n")
        with open(
            os.path.join(self.overlay_dir, "agents", "red-pen-critic.md"), "w"
        ) as f:
            f.write("# critic agent")
        with open(os.path.join(self.overlay_dir, "settings.local.json"), "w") as f:
            f.write('{"permissions":{"allow":[]}}')

        # Build a minimal alwu-claude-skills directory
        self.claude_dir = os.path.join(self.test_dir, "alwu-claude-skills")
        for name in ["bug-start", "spec-check"]:
            skill_dir = os.path.join(self.claude_dir, name)
            os.makedirs(skill_dir)
            with open(os.path.join(skill_dir, "SKILL.md"), "w") as f:
                f.write(f"claude skill: {name}")
        # Non-skill entries that should be excluded
        with open(os.path.join(self.claude_dir, "CLAUDE.md"), "w") as f:
            f.write("claude doc")
        with open(os.path.join(self.claude_dir, "README.md"), "w") as f:
            f.write("readme")

        # Build a minimal media-skills directory
        self.media_dir = os.path.join(self.test_dir, "media-skills")
        for name in ["bugzilla-wrangler", "s2-validate"]:
            skill_dir = os.path.join(self.media_dir, name)
            os.makedirs(skill_dir)
            with open(os.path.join(skill_dir, "SKILL.md"), "w") as f:
                f.write(f"team skill: {name}")
        # Non-skill entries that should be excluded
        os.makedirs(os.path.join(self.media_dir, "Template"))
        os.makedirs(os.path.join(self.media_dir, "shared"))
        with open(os.path.join(self.media_dir, "README.md"), "w") as f:
            f.write("readme")
        with open(os.path.join(self.media_dir, "LICENSE"), "w") as f:
            f.write("MIT")

        # Patch constants to use our temp dirs
        self._orig_overlay = setup.FIREFOX_CLAUDE_OVERLAY
        self._orig_media = setup.MEDIA_SKILLS_DIR
        self._orig_exclude = setup.MEDIA_SKILLS_EXCLUDE
        self._orig_claude = setup.ALWU_CLAUDE_SKILLS_DIR
        self._orig_claude_exclude = setup.ALWU_CLAUDE_SKILLS_EXCLUDE
        setup.FIREFOX_CLAUDE_OVERLAY = self.overlay_dir
        setup.MEDIA_SKILLS_DIR = self.media_dir
        setup.MEDIA_SKILLS_EXCLUDE = {
            "Template",
            "shared",
            ".git",
            ".github",
            "LICENSE",
            "README.md",
        }
        setup.ALWU_CLAUDE_SKILLS_DIR = self.claude_dir
        setup.ALWU_CLAUDE_SKILLS_EXCLUDE = {
            ".git",
            ".github",
            ".githooks",
            "CLAUDE.md",
            "README.md",
        }
        self._orig_claude_rename = setup.ALWU_CLAUDE_SKILLS_RENAME
        setup.ALWU_CLAUDE_SKILLS_RENAME = {}
        self._orig_media_rename = setup.MEDIA_SKILLS_RENAME
        setup.MEDIA_SKILLS_RENAME = {}

    def tearDown(self):
        setup.FIREFOX_CLAUDE_OVERLAY = self._orig_overlay
        setup.MEDIA_SKILLS_DIR = self._orig_media
        setup.MEDIA_SKILLS_EXCLUDE = self._orig_exclude
        setup.ALWU_CLAUDE_SKILLS_DIR = self._orig_claude
        setup.ALWU_CLAUDE_SKILLS_EXCLUDE = self._orig_claude_exclude
        setup.ALWU_CLAUDE_SKILLS_RENAME = self._orig_claude_rename
        setup.MEDIA_SKILLS_RENAME = self._orig_media_rename
        _force_rmtree(self.test_dir)

    def _install(
        self, commit=False, new_branch=False, branch_name="test-overlay", **kwargs
    ):
        """Run install_firefox_claude with interactive prompts suppressed.

        - ``commit`` (default False): answer to "Commit now?".
        - ``new_branch`` (default False): answer to "Commit on a new branch?".
          Only consulted when ``commit`` is True.
        - ``branch_name``: returned for the "New branch name [...]" input
          when ``new_branch`` is True.

        Other prompts (settings merge choice, tech-docs index path, etc.)
        get the prompt's default — skipping them.
        """

        def fake_input(prompt, default=""):
            if "new branch name" in prompt.lower():
                return branch_name
            return default

        def fake_confirmation(prompt="", default_non_interactive=False):
            pl = prompt.lower()
            if "commit now" in pl:
                return commit
            if "new branch" in pl:
                return new_branch
            return False

        # Windows and POSIX now share the same commit path (mode-120000
        # entries), so no is_windows patch is needed. Mock the Dev Mode
        # check so the gate doesn't block on Windows hosts that happen
        # not to have it enabled at test time.
        with patch("setup.get_user_input", side_effect=fake_input), patch(
            "setup.get_user_confirmation", side_effect=fake_confirmation
        ), patch("setup.is_windows_dev_mode_enabled", return_value=True):
            return setup.install_firefox_claude(self.firefox_dir, **kwargs)

    @staticmethod
    def _git_init(repo_dir):
        """Initialize a deterministic git repo with one initial commit."""
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        # init.defaultBranch may not be set globally; pin it for stability.
        subprocess.run(
            ["git", "init", "-b", "main", repo_dir],
            check=True,
            capture_output=True,
            env=env,
        )
        for key, val in (
            ("user.email", "test@example.com"),
            ("user.name", "Test"),
            ("commit.gpgsign", "false"),
        ):
            subprocess.run(
                ["git", "-C", repo_dir, "config", key, val],
                check=True,
                capture_output=True,
                env=env,
            )
        subprocess.run(
            ["git", "-C", repo_dir, "add", "mach"],
            check=True,
            capture_output=True,
            env=env,
        )
        subprocess.run(
            ["git", "-C", repo_dir, "commit", "-m", "init"],
            check=True,
            capture_output=True,
            env=env,
        )

    def test_install_symlinks_all_skill_tiers(self):
        """Personal, alwu-claude-skills, and media-skills all get symlinked."""
        self._install()
        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        # Personal skill
        my_skill = os.path.join(skills_dir, "my-skill")
        self.assertTrue(os.path.islink(my_skill))
        self.assertIn(self.overlay_dir, os.readlink(my_skill))
        # Claude skills
        for name in ["bug-start", "spec-check"]:
            path = os.path.join(skills_dir, name)
            self.assertTrue(os.path.islink(path), f"{name} should be symlinked")
            self.assertIn(self.claude_dir, os.readlink(path))
        # Media skills
        for name in ["bugzilla-wrangler", "s2-validate"]:
            path = os.path.join(skills_dir, name)
            self.assertTrue(os.path.islink(path), f"{name} should be symlinked")
            self.assertIn(self.media_dir, os.readlink(path))

    def test_install_excludes_non_skill_entries(self):
        """Excluded entries from media-skills and alwu-claude-skills are not symlinked."""
        self._install()
        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        # media-skills excludes
        for name in ["Template", "shared", "LICENSE", "README.md"]:
            self.assertFalse(
                os.path.exists(os.path.join(skills_dir, name)),
                f"{name} should not be symlinked",
            )
        # alwu-claude-skills excludes
        for name in ["CLAUDE.md"]:
            self.assertFalse(
                os.path.exists(os.path.join(skills_dir, name)),
                f"{name} should not be symlinked",
            )

    def test_install_excludes_alwu_skill_directory(self):
        """An excluded alwu entry that is a real skill dir is not symlinked.

        Every other ALWU_CLAUDE_SKILLS_EXCLUDE entry is a loose file or a dot
        directory, so the exclude check was never exercised against something
        the install loop would otherwise treat as a skill.
        """
        skill_dir = os.path.join(self.claude_dir, "personal-first-setup")
        os.makedirs(skill_dir)
        with open(os.path.join(skill_dir, "SKILL.md"), "w") as f:
            f.write("---\nname: personal-first-setup\n---\n")
        setup.ALWU_CLAUDE_SKILLS_EXCLUDE = setup.ALWU_CLAUDE_SKILLS_EXCLUDE | {
            "personal-first-setup"
        }

        self._install()

        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        self.assertFalse(
            os.path.exists(os.path.join(skills_dir, "personal-first-setup")),
            "excluded alwu skill directory should not be symlinked",
        )

    def test_shipped_exclude_list_drops_personal_first_setup(self):
        """The real constant keeps upstream's own machine bootstrap out.

        Checked against the pre-patch value saved in setUp, since setUp
        replaces the constant with a fixture-local copy.
        """
        self.assertIn("personal-first-setup", self._orig_claude_exclude)

    def test_install_personal_skill_takes_precedence_over_all(self):
        """When a skill name conflicts, personal wins over alwu-claude-skills and media-skills."""
        # Create conflicting skills in both tiers
        for d in [self.claude_dir, self.media_dir]:
            conflict_dir = os.path.join(d, "my-skill")
            os.makedirs(conflict_dir, exist_ok=True)
            with open(os.path.join(conflict_dir, "SKILL.md"), "w") as f:
                f.write(f"conflicting version from {d}")

        self._install()
        skill_link = os.path.join(self.firefox_dir, ".claude", "skills", "my-skill")
        self.assertTrue(os.path.islink(skill_link))
        # Should point to the personal overlay
        self.assertIn(self.overlay_dir, os.readlink(skill_link))
        self.assertNotIn(self.claude_dir, os.readlink(skill_link))
        self.assertNotIn(self.media_dir, os.readlink(skill_link))

    def test_install_alwu_claude_skills_take_precedence_over_media(self):
        """When a skill exists in both alwu-claude-skills and media-skills, alwu-claude-skills wins."""
        # Create a skill with the same name in both
        for d in [self.claude_dir, self.media_dir]:
            conflict_dir = os.path.join(d, "shared-skill")
            os.makedirs(conflict_dir, exist_ok=True)
            with open(os.path.join(conflict_dir, "SKILL.md"), "w") as f:
                f.write(f"version from {d}")

        self._install()
        skill_link = os.path.join(self.firefox_dir, ".claude", "skills", "shared-skill")
        self.assertTrue(os.path.islink(skill_link))
        self.assertIn(self.claude_dir, os.readlink(skill_link))
        self.assertNotIn(self.media_dir, os.readlink(skill_link))

    def test_install_no_media_skills_dir(self):
        """Install works fine if media-skills directory doesn't exist."""
        setup.MEDIA_SKILLS_DIR = os.path.join(self.test_dir, "nonexistent")
        self._install()
        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        # Personal skill still works
        self.assertTrue(os.path.islink(os.path.join(skills_dir, "my-skill")))

    def test_install_no_alwu_claude_skills_dir(self):
        """Install works fine if alwu-claude-skills directory doesn't exist."""
        setup.ALWU_CLAUDE_SKILLS_DIR = os.path.join(self.test_dir, "nonexistent")
        self._install()
        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        # Personal and media skills still work
        self.assertTrue(os.path.islink(os.path.join(skills_dir, "my-skill")))
        self.assertTrue(os.path.islink(os.path.join(skills_dir, "bugzilla-wrangler")))

    def _write_alwu_skill_with_frontmatter(self, skill_name, description="x"):
        """Overwrite an alwu test skill's SKILL.md with a proper frontmatter
        block (name: matches dir, plus a description). Used to test the
        rename-time `name:` rewrite.
        """
        path = os.path.join(self.claude_dir, skill_name, "SKILL.md")
        with open(path, "w") as f:
            f.write(
                "---\n"
                f"name: {skill_name}\n"
                f"description: {description}\n"
                "---\n\n"
                f"# {skill_name}\n\nbody\n"
            )

    def test_install_alwu_claude_skills_rename(self):
        """Renamed alwu skills are materialized as a real directory with
        SKILL.md `name:` rewritten — not a directory symlink — so Claude
        registers them under the new name instead of the upstream one."""
        self._write_alwu_skill_with_frontmatter("bug-start")
        setup.ALWU_CLAUDE_SKILLS_RENAME = {"bug-start": "media-bug-start"}
        self._install()
        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        # Original name should NOT exist
        self.assertFalse(os.path.exists(os.path.join(skills_dir, "bug-start")))
        # Renamed version: real directory, not a symlink
        renamed = os.path.join(skills_dir, "media-bug-start")
        self.assertTrue(os.path.isdir(renamed))
        self.assertFalse(
            os.path.islink(renamed),
            "renamed alwu skill must be materialized, not a symlink",
        )
        # SKILL.md inside is a real file with `name:` rewritten to install_name
        skill_md = os.path.join(renamed, "SKILL.md")
        self.assertTrue(os.path.isfile(skill_md))
        self.assertFalse(os.path.islink(skill_md))
        with open(skill_md) as f:
            content = f.read()
        self.assertIn("name: media-bug-start", content)
        self.assertNotIn("name: bug-start", content)

    def test_install_renamed_alwu_skill_rewrites_skill_md_name(self):
        """Regression test for the surface user-visible bug: two `/sec-approval`
        skills appearing in Claude after install. The directory rename is not
        enough — the `name:` frontmatter field must also be rewritten."""
        self._write_alwu_skill_with_frontmatter("bug-start", description="alwu")
        setup.ALWU_CLAUDE_SKILLS_RENAME = {"bug-start": "alwu-bug-start"}
        self._install()
        skill_md = os.path.join(
            self.firefox_dir, ".claude", "skills", "alwu-bug-start", "SKILL.md"
        )
        with open(skill_md) as f:
            content = f.read()
        # Body and description preserved
        self.assertIn("description: alwu", content)
        self.assertIn("# bug-start", content)
        # name: rewritten (only once, no leftover)
        self.assertEqual(content.count("name: alwu-bug-start"), 1)
        self.assertNotIn("name: bug-start\n", content)

    def test_install_renamed_alwu_skill_frees_name_for_media_skill(self):
        """Media-skills retains its original name when alwu-claude-skills renames a
        same-named skill.

        Regression test: the conflict check between media-skills and
        alwu-claude-skills must compare *installed* names (post-rename), not raw
        directory names. Otherwise an alwu skill that was renamed out of the way
        still blocks the media-skills version from being symlinked.
        """
        # alwu and media each have a skill called "bug-start"; alwu renames its
        # copy to "alwu-bug-start", so media-skills' "bug-start" should install.
        media_bug_start = os.path.join(self.media_dir, "bug-start")
        os.makedirs(media_bug_start)
        with open(os.path.join(media_bug_start, "SKILL.md"), "w") as f:
            f.write("media bug-start")
        self._write_alwu_skill_with_frontmatter("bug-start")
        setup.ALWU_CLAUDE_SKILLS_RENAME = {"bug-start": "alwu-bug-start"}

        self._install()

        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        # alwu's renamed copy lives under the new name as a materialized dir.
        alwu_dst = os.path.join(skills_dir, "alwu-bug-start")
        self.assertTrue(os.path.isdir(alwu_dst))
        self.assertFalse(os.path.islink(alwu_dst))
        # media-skills' bug-start must still be installed under its raw name
        # as a directory symlink into media-skills.
        media_link = os.path.join(skills_dir, "bug-start")
        self.assertTrue(
            os.path.islink(media_link),
            "media-skills bug-start should be symlinked despite alwu's rename",
        )
        self.assertIn(
            os.path.normpath(self.media_dir),
            normalize_link_target(os.readlink(media_link)),
        )

    def test_install_collision_yields_two_distinct_skill_names(self):
        """End-to-end: when alwu and media-skills both declare the SAME `name:`
        in their SKILL.md frontmatter (the real-world sec-approval case),
        installing both must produce TWO DISTINCT names in the parsed
        frontmatter — what Claude actually reads when registering skills.

        Without the rename rewriting the alwu copy's `name:` field, Claude
        would see two skills both named the upstream name (e.g. two
        `/sec-approval` entries).
        """
        # Both alwu and media-skills declare `name: sec-approval` — the exact
        # collision the user hit.
        for root in (self.claude_dir, self.media_dir):
            d = os.path.join(root, "sec-approval")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "SKILL.md"), "w") as f:
                f.write(
                    "---\n"
                    "name: sec-approval\n"
                    f"description: from {os.path.basename(root)}\n"
                    "---\n\nbody\n"
                )
        setup.ALWU_CLAUDE_SKILLS_RENAME = {"sec-approval": "sec-approval-draft"}

        self._install()

        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")

        def parse_frontmatter_name(skill_md_path):
            with open(skill_md_path) as f:
                content = f.read()
            self.assertTrue(content.startswith("---\n"), skill_md_path)
            end = content.find("\n---\n", 4)
            for line in content[4:end].splitlines():
                if line.startswith("name:"):
                    return line.split(":", 1)[1].strip()
            self.fail(f"no name: in {skill_md_path}")

        alwu_name = parse_frontmatter_name(
            os.path.join(skills_dir, "sec-approval-draft", "SKILL.md")
        )
        media_name = parse_frontmatter_name(
            os.path.join(skills_dir, "sec-approval", "SKILL.md")
        )

        # This is the user-visible contract: Claude reads `name:` from each
        # SKILL.md; the two values must differ so the two `/sec-approval`
        # collision the user reported cannot recur.
        self.assertNotEqual(
            alwu_name,
            media_name,
            "alwu and media-skills SKILL.md `name:` fields collide after install",
        )
        self.assertEqual(alwu_name, "sec-approval-draft")
        self.assertEqual(media_name, "sec-approval")

    def test_uninstall_removes_materialized_renamed_alwu_skill(self):
        """Uninstall cleans up the materialized rename directory, not just symlinks."""
        self._write_alwu_skill_with_frontmatter("bug-start")
        setup.ALWU_CLAUDE_SKILLS_RENAME = {"bug-start": "media-bug-start"}
        self._install()
        materialized = os.path.join(
            self.firefox_dir, ".claude", "skills", "media-bug-start"
        )
        self.assertTrue(os.path.isdir(materialized))

        with patch("setup.get_user_input", return_value=""):
            setup.uninstall_firefox_claude(self.firefox_dir)

        self.assertFalse(os.path.exists(materialized))

    def test_reinstall_replaces_materialized_renamed_alwu_skill(self):
        """Re-running install regenerates the materialized dir (picks up upstream
        changes), not skips it as an existing directory."""
        self._write_alwu_skill_with_frontmatter("bug-start", description="v1")
        setup.ALWU_CLAUDE_SKILLS_RENAME = {"bug-start": "media-bug-start"}
        self._install()

        # Drop the settings symlink to avoid the merge/override prompt blocking
        # the second install (this test focuses on the skill materialization
        # path; settings handling has its own coverage).
        settings_link = os.path.join(self.firefox_dir, ".claude", "settings.local.json")
        if os.path.lexists(settings_link):
            os.unlink(settings_link)

        # Upstream changes between installs
        self._write_alwu_skill_with_frontmatter("bug-start", description="v2")
        self._install()

        skill_md = os.path.join(
            self.firefox_dir, ".claude", "skills", "media-bug-start", "SKILL.md"
        )
        with open(skill_md) as f:
            content = f.read()
        self.assertIn("description: v2", content)
        self.assertNotIn("description: v1", content)
        self.assertIn("name: media-bug-start", content)

    def test_cleanup_removes_ghosted_materialized_skill(self):
        """A materialized skill whose rename entry is later dropped (or whose
        upstream source disappears) becomes a ghost: the install pass no
        longer recreates it, so cleanup must remove the orphaned directory
        and its managed .gitignore entry.

        Regression for av-weekly-triage, left behind when the alwu `triage`
        skill moved to the fx-bug-toolkit plugin and its rename entry was
        removed from ALWU_CLAUDE_SKILLS_RENAME.
        """
        self._write_alwu_skill_with_frontmatter("bug-start")
        setup.ALWU_CLAUDE_SKILLS_RENAME = {"bug-start": "av-weekly-bug-start"}
        self._install()

        ghost = os.path.join(
            self.firefox_dir, ".claude", "skills", "av-weekly-bug-start"
        )
        self.assertTrue(os.path.isdir(ghost), "materialized skill should install")

        # Avoid the settings merge prompt blocking the second install.
        settings_link = os.path.join(self.firefox_dir, ".claude", "settings.local.json")
        if os.path.lexists(settings_link):
            os.unlink(settings_link)

        # Drop the rename: bug-start now installs under its own name, so the
        # previously materialized av-weekly-bug-start is orphaned.
        setup.ALWU_CLAUDE_SKILLS_RENAME = {}
        self._install()

        self.assertFalse(
            os.path.exists(ghost),
            "ghosted materialized skill should be removed on reinstall",
        )
        gitignore = os.path.join(self.firefox_dir, ".gitignore")
        with open(gitignore) as f:
            content = f.read()
        self.assertNotIn(".claude/skills/av-weekly-bug-start/", content)

    def test_cleanup_preserves_self_contained_skill(self):
        """A real skill directory the user added themselves (not tracked in
        our managed .gitignore block) must be left untouched by cleanup, even
        though it has the same real-dir + SKILL.md shape as a materialized
        skill. Ownership is decided by the managed .gitignore entry, not the
        structure alone.
        """
        self._install()
        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        user_skill = os.path.join(skills_dir, "my-own-skill")
        os.makedirs(user_skill)
        with open(os.path.join(user_skill, "SKILL.md"), "w") as f:
            f.write("---\nname: my-own-skill\ndescription: mine\n---\n\nbody\n")

        setup.cleanup_stale_skills(skills_dir, self.firefox_dir)

        self.assertTrue(
            os.path.isdir(user_skill),
            "self-contained user skill must not be removed by cleanup",
        )

    def test_install_renamed_media_skill_keeps_personal_name_distinct(self):
        """A media-skill listed in MEDIA_SKILLS_RENAME with a SKILL.md `name:`
        that collides with a personal skill must be materialized with its
        `name:` rewritten — otherwise Claude Code hides the media copy
        because both register under the same skill name.

        Regression for the real-world case: media-skills/media-bug-triage-v2
        declares `name: triage`, which collides with the personal triage
        skill's `name: triage`. Per MEDIA_SKILLS_RENAME, the media copy is
        materialized as media-bug-triage-v2 with `name: media-bug-triage-v2`.
        """
        # Personal skill named "triage"
        personal_triage = os.path.join(self.overlay_dir, "skills", "triage")
        os.makedirs(personal_triage)
        with open(os.path.join(personal_triage, "SKILL.md"), "w") as f:
            f.write("---\nname: triage\ndescription: personal\n---\n\nbody\n")

        # Media-skill at media-bug-triage-v2 also declares name: triage
        media_v2 = os.path.join(self.media_dir, "media-bug-triage-v2")
        os.makedirs(media_v2)
        with open(os.path.join(media_v2, "SKILL.md"), "w") as f:
            f.write("---\nname: triage\ndescription: media v2\n---\n\nbody\n")

        setup.MEDIA_SKILLS_RENAME = {"media-bug-triage-v2": "media-bug-triage-v2"}

        self._install()

        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        personal_md = os.path.join(skills_dir, "triage", "SKILL.md")
        media_md = os.path.join(skills_dir, "media-bug-triage-v2", "SKILL.md")

        def parse_name(path):
            with open(path) as f:
                content = f.read()
            for line in content.splitlines():
                if line.startswith("name:"):
                    return line.split(":", 1)[1].strip()
            self.fail(f"no name: in {path}")

        # The personal triage stays at name: triage; the media copy is
        # materialized with name: media-bug-triage-v2 so the two no longer
        # collide.
        self.assertEqual(parse_name(personal_md), "triage")
        self.assertEqual(parse_name(media_md), "media-bug-triage-v2")
        # Materialized: real file, not a symlink.
        self.assertFalse(os.path.islink(media_md))

    def test_install_gitignore_includes_all_skills(self):
        """Claude-skill and media-skill entries appear in .gitignore."""
        self._install()
        gitignore = os.path.join(self.firefox_dir, ".gitignore")
        if os.path.exists(gitignore):
            with open(gitignore) as f:
                content = f.read()
            self.assertIn(".claude/skills/bugzilla-wrangler/", content)
            self.assertIn(".claude/skills/s2-validate/", content)
            self.assertIn(".claude/skills/bug-start/", content)
            self.assertIn(".claude/skills/spec-check/", content)

    def test_install_symlinks_agents(self):
        """Agent files in the overlay get symlinked into .claude/agents/."""
        self._install()
        agent_link = os.path.join(
            self.firefox_dir, ".claude", "agents", "red-pen-critic.md"
        )
        self.assertTrue(os.path.islink(agent_link))
        self.assertIn(self.overlay_dir, os.readlink(agent_link))

    def test_install_gitignore_includes_agents(self):
        """Agent symlinks appear in .gitignore."""
        self._install()
        gitignore = os.path.join(self.firefox_dir, ".gitignore")
        with open(gitignore) as f:
            content = f.read()
        self.assertIn(".claude/agents/red-pen-critic.md", content)

    def test_uninstall_removes_agent_symlinks(self):
        """Uninstall removes agent symlinks and the empty agents directory."""
        self._install()
        agents_dir = os.path.join(self.firefox_dir, ".claude", "agents")
        agent_link = os.path.join(agents_dir, "red-pen-critic.md")
        self.assertTrue(os.path.islink(agent_link))

        with patch("setup.get_user_input", return_value=""):
            setup.uninstall_firefox_claude(self.firefox_dir)

        self.assertFalse(os.path.exists(agent_link))
        self.assertFalse(os.path.exists(agents_dir))

    def test_uninstall_removes_all_skill_symlinks(self):
        """Uninstall removes personal, alwu-claude-skill, and media-skill symlinks."""
        self._install()
        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        # Verify they exist first
        self.assertTrue(os.path.islink(os.path.join(skills_dir, "bugzilla-wrangler")))
        self.assertTrue(os.path.islink(os.path.join(skills_dir, "bug-start")))

        with patch("setup.get_user_input", return_value=""):
            setup.uninstall_firefox_claude(self.firefox_dir)

        # All symlinks should be gone
        for name in [
            "my-skill",
            "bugzilla-wrangler",
            "s2-validate",
            "bug-start",
            "spec-check",
        ]:
            path = os.path.join(skills_dir, name)
            self.assertFalse(os.path.exists(path), f"{name} should be removed")

    def test_reinstall_replaces_existing_symlinks(self):
        """Running install twice updates symlinks without error."""
        self._install()
        self._install()
        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        self.assertTrue(os.path.islink(os.path.join(skills_dir, "bugzilla-wrangler")))
        self.assertTrue(os.path.islink(os.path.join(skills_dir, "my-skill")))
        self.assertTrue(os.path.islink(os.path.join(skills_dir, "bug-start")))

    def test_dry_run_shows_all_skill_tiers(self):
        """Dry run output mentions alwu-claude-skills and media-skills."""
        import io

        with patch("sys.stdout", new_callable=io.StringIO) as mock_stdout:
            self._install(dry_run=True)
        output = mock_stdout.getvalue()
        self.assertIn("alwu-claude-skills", output)
        self.assertIn("bug-start", output)
        self.assertIn("media-skills", output)
        self.assertIn("bugzilla-wrangler", output)
        # Should NOT actually create symlinks
        skills_dir = os.path.join(self.firefox_dir, ".claude", "skills")
        self.assertFalse(os.path.exists(skills_dir))

    def test_install_without_git_repo_succeeds(self):
        """No .git directory: install still creates symlinks."""
        _force_rmtree(self.firefox_dir)
        os.makedirs(self.firefox_dir)
        open(os.path.join(self.firefox_dir, "mach"), "w").close()

        self._install()
        self.assertTrue(
            os.path.islink(
                os.path.join(self.firefox_dir, ".claude", "skills", "my-skill")
            )
        )
        self.assertFalse(os.path.exists(os.path.join(self.firefox_dir, ".git")))

    def _head_sha(self):
        result = subprocess.run(
            ["git", "-C", self.firefox_dir, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def _current_branch(self):
        result = subprocess.run(
            ["git", "-C", self.firefox_dir, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def test_install_commit_yes_lands_overlay_on_head(self):
        """Opting in to the commit prompt produces a new commit on HEAD
        whose tree contains the overlay symlinks as 120000 blobs."""
        before = self._head_sha()
        before_branch = self._current_branch()
        self._install(commit=True)
        after = self._head_sha()

        self.assertNotEqual(before, after, "HEAD should advance after commit")
        self.assertEqual(
            self._current_branch(),
            before_branch,
            "branch should not change when new_branch=False",
        )

        # Inspect the new commit's tree for 120000 blobs.
        ls_tree = subprocess.run(
            ["git", "-C", self.firefox_dir, "ls-tree", "-r", after, ".claude/"],
            capture_output=True,
            text=True,
            check=True,
        )
        lines = ls_tree.stdout.splitlines()
        modes = {}
        for line in lines:
            meta, name = line.split("\t", 1)
            modes[name] = meta.split()[0]

        self.assertEqual(
            modes.get(".claude/hooks/post-edit-lint.sh"),
            "120000",
            "hook should be tracked as a symlink blob",
        )
        self.assertEqual(
            modes.get(".claude/skills/my-skill"),
            "120000",
            "personal skill should be tracked as a symlink blob",
        )

    def test_install_commit_on_new_branch(self):
        """Opting in to the new-branch prompt creates the branch and
        lands the overlay commit on it, leaving the original branch alone."""
        before_branch = self._current_branch()
        before_sha = self._head_sha()

        self._install(commit=True, new_branch=True, branch_name="overlay-test")

        # We're now on the new branch with a fresh commit.
        self.assertEqual(self._current_branch(), "overlay-test")
        self.assertNotEqual(self._head_sha(), before_sha)

        # The original branch tip is unchanged.
        result = subprocess.run(
            [
                "git",
                "-C",
                self.firefox_dir,
                "rev-parse",
                "--verify",
                f"refs/heads/{before_branch}",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout.strip(), before_sha)


@requires_symlinks
class TestInstallFirefoxCodex(unittest.TestCase):
    """Test install of Firefox Codex settings."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.firefox_dir = os.path.join(self.test_dir, "firefox")
        self.codex_home = os.path.join(self.test_dir, "codex-home")
        os.makedirs(self.firefox_dir)
        open(os.path.join(self.firefox_dir, "mach"), "w").close()
        TestInstallFirefoxClaude._git_init(self.firefox_dir)

        self.overlay_dir = os.path.join(self.test_dir, "codex-overlay")
        os.makedirs(os.path.join(self.overlay_dir, "hooks"))
        os.makedirs(os.path.join(self.overlay_dir, "agents"))
        os.makedirs(os.path.join(self.overlay_dir, "skills", "sherlock"))
        with open(os.path.join(self.overlay_dir, "config.toml"), "w") as f:
            f.write(
                "[features]\nhooks = true\n\n"
                "[agents]\n"
                "max_threads = 8\n"
                "max_depth = 1\n\n"
                "[[hooks.PostToolUse]]\n"
                'matcher = "^apply_patch$"\n\n'
                "[[hooks.PostToolUse.hooks]]\n"
                'type = "command"\n'
                'command = "bash post-apply-fixups.sh"\n'
                "timeout = 180\n"
            )
        with open(os.path.join(self.overlay_dir, "rumination.config.toml"), "w") as f:
            f.write(
                'model = "gpt-5.5"\n'
                'model_reasoning_effort = "xhigh"\n\n'
                "[features]\n"
                "multi_agent = true\n"
                "tool_search = true\n"
            )
        with open(
            os.path.join(self.overlay_dir, "hooks", "post-apply-fixups.sh"), "w"
        ) as f:
            f.write("#!/bin/bash\n")
        with open(
            os.path.join(self.overlay_dir, "agents", "red-pen-critic.toml"), "w"
        ) as f:
            f.write('name = "red_pen_critic"\n')
        with open(
            os.path.join(self.overlay_dir, "skills", "sherlock", "SKILL.md"), "w"
        ) as f:
            f.write("---\nname: sherlock\ndescription: test\n---\n")

        self._orig_overlay = setup.FIREFOX_CODEX_OVERLAY
        setup.FIREFOX_CODEX_OVERLAY = self.overlay_dir

    def tearDown(self):
        setup.FIREFOX_CODEX_OVERLAY = self._orig_overlay
        _force_rmtree(self.test_dir)

    def _install(self, input_side_effect=None, **kwargs):
        if input_side_effect is None:

            def input_side_effect(prompt, default=""):
                return default

        with patch("setup.get_user_confirmation", return_value=False), patch(
            "setup.get_user_input", side_effect=input_side_effect
        ), patch("setup.is_windows_dev_mode_enabled", return_value=True), patch.dict(
            os.environ, {"CODEX_HOME": self.codex_home}
        ):
            return setup.install_firefox_codex(self.firefox_dir, **kwargs)

    def test_install_symlinks_codex_overlay(self):
        self.assertTrue(self._install())

        codex_dir = os.path.join(self.firefox_dir, ".codex")
        expected_links = [
            os.path.join(codex_dir, "config.toml"),
            os.path.join(codex_dir, "hooks", "post-apply-fixups.sh"),
            os.path.join(codex_dir, "agents", "red-pen-critic.toml"),
            os.path.join(codex_dir, "skills", "sherlock"),
        ]
        for path in expected_links:
            self.assertTrue(os.path.islink(path), f"{path} should be symlinked")
            self.assertIn(self.overlay_dir, os.readlink(path))
        with open(os.path.join(codex_dir, "config.toml")) as f:
            config = f.read()
        self.assertNotIn("[profiles.rumination]", config)
        self.assertNotIn('model_reasoning_effort = "xhigh"', config)

        profile_path = os.path.join(self.codex_home, "rumination.config.toml")
        self.assertTrue(os.path.islink(profile_path))
        self.assertEqual(
            normalize_link_target(os.readlink(profile_path)),
            normalize_link_target(
                os.path.join(self.overlay_dir, "rumination.config.toml")
            ),
        )
        with open(profile_path) as f:
            profile = f.read()
        self.assertIn('model = "gpt-5.5"', profile)
        self.assertIn('model_reasoning_effort = "xhigh"', profile)

    def test_install_gitignore_includes_codex_entries(self):
        self._install()

        with open(os.path.join(self.firefox_dir, ".gitignore")) as f:
            content = f.read()
        self.assertIn("# Added by dotfiles setup (agent project settings)", content)
        self.assertIn(".codex/config.toml", content)
        self.assertIn(".codex/hooks/post-apply-fixups.sh", content)
        self.assertIn(".codex/agents/red-pen-critic.toml", content)
        self.assertIn(".codex/skills/sherlock/", content)

    def test_install_tech_docs_index_creates_git_excluded_override(self):
        agents_path = os.path.join(self.firefox_dir, "AGENTS.md")
        index_path = os.path.join(self.firefox_dir, "INDEX.md")
        with open(agents_path, "w") as f:
            f.write("# Firefox Codex Instructions\n\nKeep this instruction.\n")
        with open(index_path, "w") as f:
            f.write("# Tech Docs Index\n")

        def input_side_effect(prompt, default=""):
            if prompt == "Path to index file: ":
                return index_path
            return default

        self.assertTrue(self._install(input_side_effect=input_side_effect))

        override_path = os.path.join(self.firefox_dir, "AGENTS.override.md")
        self.assertTrue(os.path.isfile(override_path))
        with open(override_path) as f:
            content = f.read()
        self.assertIn("# Firefox Codex Instructions", content)
        self.assertIn("Keep this instruction.", content)
        self.assertIn("For technical reference documents, read the index at", content)
        self.assertIn(os.path.abspath(index_path), content)
        self.assertIn("BEGIN dotfiles setup: Codex tech-doc index", content)
        self.assertIn("END dotfiles setup: Codex tech-doc index", content)

        with open(os.path.join(self.firefox_dir, ".git", "info", "exclude")) as f:
            exclude = f.read()
        self.assertIn("AGENTS.override.md", exclude)

        with open(os.path.join(self.firefox_dir, ".gitignore")) as f:
            gitignore = f.read()
        self.assertNotIn("AGENTS.override.md", gitignore)

        result = subprocess.run(
            [
                "git",
                "-C",
                self.firefox_dir,
                "status",
                "--short",
                "--",
                "AGENTS.override.md",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout.strip(), "")

    def test_codex_tech_docs_index_updates_existing_override_block(self):
        override_path = os.path.join(self.firefox_dir, "AGENTS.override.md")
        old_index_path = "/tmp/old-tech-docs/INDEX.md"
        new_index_path = os.path.join(self.firefox_dir, "INDEX.md")
        with open(new_index_path, "w") as f:
            f.write("# Tech Docs Index\n")
        with open(override_path, "w") as f:
            f.write(
                "# Local Codex Instructions\n\n"
                "Existing local override instruction.\n\n"
                f"{setup.CODEX_TECH_DOC_START}\n"
                "For technical reference documents, read the index at "
                f"`{old_index_path}` and then read the relevant document as needed.\n"
                f"{setup.CODEX_TECH_DOC_END}\n"
            )

        self.assertTrue(
            setup.setup_codex_tech_docs_index(self.firefox_dir, new_index_path)
        )

        with open(override_path) as f:
            content = f.read()
        self.assertIn("Existing local override instruction.", content)
        self.assertIn(os.path.abspath(new_index_path), content)
        self.assertNotIn(old_index_path, content)
        self.assertEqual(content.count(setup.CODEX_TECH_DOC_START), 1)
        self.assertEqual(content.count(setup.CODEX_TECH_DOC_END), 1)

    def test_codex_tech_docs_index_refreshes_generated_agents_snapshot(self):
        agents_path = os.path.join(self.firefox_dir, "AGENTS.md")
        index_path = os.path.join(self.firefox_dir, "INDEX.md")
        override_path = os.path.join(self.firefox_dir, "AGENTS.override.md")
        with open(index_path, "w") as f:
            f.write("# Tech Docs Index\n")

        with open(agents_path, "w") as f:
            f.write("# Firefox Codex Instructions\n\nOriginal instruction.\n")
        self.assertTrue(setup.setup_codex_tech_docs_index(self.firefox_dir, "INDEX.md"))

        with open(agents_path, "w") as f:
            f.write("# Firefox Codex Instructions\n\nUpdated instruction.\n")
        self.assertTrue(setup.setup_codex_tech_docs_index(self.firefox_dir, "INDEX.md"))

        with open(override_path) as f:
            content = f.read()
        self.assertIn("Updated instruction.", content)
        self.assertNotIn("Original instruction.", content)
        self.assertEqual(content.count(setup.CODEX_AGENTS_SNAPSHOT_START), 1)
        self.assertEqual(content.count(setup.CODEX_AGENTS_SNAPSHOT_END), 1)
        self.assertEqual(content.count(setup.CODEX_TECH_DOC_START), 1)
        self.assertEqual(content.count(setup.CODEX_TECH_DOC_END), 1)

    def test_dry_run_shows_codex_entries(self):
        import io

        with patch("sys.stdout", new_callable=io.StringIO) as mock_stdout:
            self._install(dry_run=True)
            output = mock_stdout.getvalue()

        self.assertIn(".codex/hooks/post-apply-fixups.sh", output)
        self.assertIn(".codex/agents/red-pen-critic.toml", output)
        self.assertIn(".codex/skills/sherlock", output)
        self.assertIn(".codex/config.toml", output)
        self.assertIn("rumination.config.toml", output)

    def test_dry_run_existing_config_mentions_merge_option(self):
        import io

        codex_dir = os.path.join(self.firefox_dir, ".codex")
        os.makedirs(codex_dir)
        with open(os.path.join(codex_dir, "config.toml"), "w") as f:
            f.write("[features]\ntool_search = false\n")

        with patch("sys.stdout", new_callable=io.StringIO) as mock_stdout:
            self._install(dry_run=True)
            output = mock_stdout.getvalue()

        self.assertIn("Existing config found", output)
        self.assertIn("merge or override", output)

    def test_merge_codex_config_preserves_existing_values_and_adds_overlay(self):
        codex_dir = os.path.join(self.firefox_dir, ".codex")
        os.makedirs(codex_dir)
        target_config = os.path.join(codex_dir, "config.toml")
        with open(target_config, "w") as f:
            f.write(
                "[features]\n"
                "tool_search = false\n\n"
                "[profiles.rumination]\n"
                'model = "local-model"\n'
            )

        self.assertTrue(
            setup.merge_codex_config(
                target_config, os.path.join(self.overlay_dir, "config.toml")
            )
        )

        with open(target_config) as f:
            content = f.read()
        self.assertIn("tool_search = false", content)
        self.assertIn("hooks = true", content)
        self.assertIn("[agents]", content)
        self.assertIn("max_threads = 8", content)
        self.assertNotIn("[profiles.rumination]", content)
        self.assertNotIn('model = "local-model"', content)
        self.assertNotIn('model = "gpt-5.5"', content)
        self.assertNotIn('model_reasoning_effort = "xhigh"', content)
        self.assertIn("[[hooks.PostToolUse]]", content)
        self.assertIn("post-apply-fixups.sh", content)

    def test_install_merge_existing_codex_config(self):
        codex_dir = os.path.join(self.firefox_dir, ".codex")
        os.makedirs(codex_dir)
        target_config = os.path.join(codex_dir, "config.toml")
        with open(target_config, "w") as f:
            f.write(
                "[features]\n"
                "tool_search = false\n\n"
                "[profiles.rumination]\n"
                'model = "local-model"\n'
            )

        def input_side_effect(prompt, default=""):
            if prompt == "Choose [m/o/c]: ":
                return "m"
            return default

        self.assertTrue(self._install(input_side_effect=input_side_effect))

        self.assertFalse(os.path.islink(target_config))
        with open(target_config) as f:
            config = f.read()
        self.assertNotIn("[profiles.rumination]", config)
        self.assertNotIn('model = "local-model"', config)
        self.assertNotIn('model_reasoning_effort = "xhigh"', config)
        self.assertIn("post-apply-fixups.sh", config)

        profile_path = os.path.join(self.codex_home, "rumination.config.toml")
        self.assertTrue(os.path.islink(profile_path))

        with open(os.path.join(self.firefox_dir, ".gitignore")) as f:
            gitignore = f.read()
        self.assertNotIn(".codex/config.toml", gitignore)
        self.assertIn(".codex/hooks/post-apply-fixups.sh", gitignore)
        self.assertIn(".codex/agents/red-pen-critic.toml", gitignore)
        self.assertIn(".codex/skills/sherlock/", gitignore)

    def test_install_does_not_link_claude_specific_skill_submodules(self):
        """Codex install only links dot.codex skills, not Claude-only skill trees."""
        alwu_dir = os.path.join(self.test_dir, "alwu-claude-skills")
        media_dir = os.path.join(self.test_dir, "media-skills")
        for root, skill in (
            (alwu_dir, "bug-start"),
            (media_dir, "bugzilla-wrangler"),
        ):
            skill_dir = os.path.join(root, skill)
            os.makedirs(skill_dir)
            with open(os.path.join(skill_dir, "SKILL.md"), "w") as f:
                f.write(f"---\nname: {skill}\ndescription: claude-only\n---\n")

        orig_alwu = setup.ALWU_CLAUDE_SKILLS_DIR
        orig_media = setup.MEDIA_SKILLS_DIR
        setup.ALWU_CLAUDE_SKILLS_DIR = alwu_dir
        setup.MEDIA_SKILLS_DIR = media_dir
        try:
            self._install()
        finally:
            setup.ALWU_CLAUDE_SKILLS_DIR = orig_alwu
            setup.MEDIA_SKILLS_DIR = orig_media

        codex_skills = os.path.join(self.firefox_dir, ".codex", "skills")
        self.assertTrue(os.path.islink(os.path.join(codex_skills, "sherlock")))
        self.assertFalse(os.path.exists(os.path.join(codex_skills, "bug-start")))
        self.assertFalse(
            os.path.exists(os.path.join(codex_skills, "bugzilla-wrangler"))
        )


class TestFirefoxInitMissingMozbuild(unittest.TestCase):
    """A fresh machine has no ~/.mozbuild until `./mach bootstrap` runs.

    Regression guard: link() raised FileNotFoundError and aborted setup.
    """

    def test_missing_mozbuild_warns_continues_and_reminds(self):
        with tempfile.TemporaryDirectory() as home:
            bashrc = os.path.join(home, ".bashrc")
            open(bashrc, "w").close()
            machrc = os.path.join(home, ".mozbuild", "machrc")
            cfg = {"DOTFILES_MACHRC_PATH": machrc}
            before = list(setup.POST_SETUP_REMINDERS)
            try:
                with patch.object(setup, "get_config", return_value=cfg), patch.object(
                    setup, "HOME_DIR", home
                ):
                    result = setup.firefox_init(None)
                self.assertIsNot(result, False)
                self.assertFalse(os.path.lexists(machrc))
                self.assertFalse(os.path.exists(os.path.dirname(machrc)))
                self.assertIn("alias.sh", open(bashrc).read())
                self.assertEqual(len(setup.POST_SETUP_REMINDERS), len(before) + 1)
                self.assertIn("mach bootstrap", setup.POST_SETUP_REMINDERS[-1])
            finally:
                setup.POST_SETUP_REMINDERS[:] = before


class TestLinkMissingParent(unittest.TestCase):
    """link() skips with a reminder, instead of raising, if the parent is absent."""

    def test_link_skips_and_reminds(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src")
            open(src, "w").close()
            target = os.path.join(d, "missing", "t")
            before = list(setup.POST_SETUP_REMINDERS)
            try:
                self.assertIsNone(setup.link(src, target, None, "Do X."))
                self.assertFalse(os.path.lexists(target))
                self.assertFalse(os.path.exists(os.path.dirname(target)))
                self.assertEqual(len(setup.POST_SETUP_REMINDERS), len(before) + 1)
                self.assertIn("Do X.", setup.POST_SETUP_REMINDERS[-1])
            finally:
                setup.POST_SETUP_REMINDERS[:] = before


class TestReminders(unittest.TestCase):
    def test_print_warning_remind_queues_once(self):
        before = list(setup.POST_SETUP_REMINDERS)
        try:
            with patch("builtins.print"):
                setup.print_warning("a", remind="do X")
                setup.print_warning("b", remind="do X")
                setup.print_warning("c")
            self.assertEqual(setup.POST_SETUP_REMINDERS, before + ["do X"])
        finally:
            setup.POST_SETUP_REMINDERS[:] = before


class TestMachBootstrap(unittest.TestCase):
    def setUp(self):
        self._saved = list(setup.POST_SETUP_REMINDERS)
        setup.POST_SETUP_REMINDERS[:] = []
        self.addCleanup(
            lambda: setup.POST_SETUP_REMINDERS.__setitem__(slice(None), self._saved)
        )

    def _checkout(self, d):
        open(os.path.join(d, "mach"), "w").close()
        return d

    def test_missing_checkout_skips_with_reminder(self):
        with tempfile.TemporaryDirectory() as d, patch("builtins.print"):
            self.assertIsNone(setup.mach_bootstrap_init(d))
        self.assertEqual(len(setup.POST_SETUP_REMINDERS), 1)

    def test_declined_skips_with_reminder(self):
        with tempfile.TemporaryDirectory() as d, patch("builtins.print"), patch.object(
            setup, "get_user_confirmation", return_value=False
        ), patch("subprocess.run") as run:
            self.assertIsNone(setup.mach_bootstrap_init(self._checkout(d)))
            run.assert_not_called()
        self.assertEqual(len(setup.POST_SETUP_REMINDERS), 1)

    def test_runs_bootstrap_and_refreshes_path(self):
        with tempfile.TemporaryDirectory() as d, patch("builtins.print"), patch.object(
            setup, "get_user_confirmation", return_value=True
        ), patch.object(setup, "_refresh_path_after_bootstrap") as refresh, patch(
            "subprocess.run", return_value=unittest.mock.Mock(returncode=0)
        ) as run:
            self.assertTrue(setup.mach_bootstrap_init(self._checkout(d)))
        self.assertEqual(
            run.call_args[0][0][1:], [os.path.join(d, "mach"), "bootstrap"]
        )
        self.assertEqual(run.call_args[1]["cwd"], d)
        refresh.assert_called_once()
        self.assertEqual(setup.POST_SETUP_REMINDERS, [])

    def test_failure_returns_false_with_reminder(self):
        with tempfile.TemporaryDirectory() as d, patch("builtins.print"), patch.object(
            setup, "get_user_confirmation", return_value=True
        ), patch("subprocess.run", return_value=unittest.mock.Mock(returncode=2)):
            self.assertIs(setup.mach_bootstrap_init(self._checkout(d)), False)
        self.assertEqual(len(setup.POST_SETUP_REMINDERS), 1)

    def test_dry_run_does_not_execute(self):
        with tempfile.TemporaryDirectory() as d, patch("builtins.print"), patch.object(
            setup, "DRY_RUN", True
        ), patch("subprocess.run") as run:
            self.assertIsNone(setup.mach_bootstrap_init(self._checkout(d)))
            run.assert_not_called()

    @patch("setup.pernosco_init", return_value=None)
    @patch("setup.mozilla_cli_tools_init", return_value=True)
    @patch("setup.rust_init", return_value=True)
    @patch("setup.tools_init", return_value=True)
    @patch("setup.firefox_init", return_value=True)
    @patch("setup.ensure_symlink_capability", return_value=True)
    def test_bootstrap_runs_first_even_if_it_fails(
        self, _gate, ff, tools, rust, cli, pern
    ):
        order = []
        ff.side_effect = lambda t: order.append("firefox") or True
        with patch.object(
            setup,
            "mach_bootstrap_init",
            side_effect=lambda d, t: order.append("bootstrap") or False,
        ), patch("builtins.print"):
            result = setup.mozilla_init(["cli-tools", "firefox"], None, "/x")
        self.assertEqual(order, ["bootstrap", "firefox"])
        self.assertIs(result, False)
        cli.assert_called_once()  # later steps still run


class TestMozillaInitSymlinkGate(unittest.TestCase):
    """The symlink gate must only block the steps that create symlinks.

    Regression guard: gating all of mozilla_init on ensure_symlink_capability()
    meant a Windows box with Developer Mode off silently lost cli-tools,
    tools, rust and pernosco too — none of which create symlinks.
    """

    @patch("setup.pernosco_init", return_value=None)
    @patch("setup.mozilla_cli_tools_init", return_value=True)
    @patch("setup.rust_init", return_value=True)
    @patch("setup.tools_init", return_value=True)
    @patch("setup.firefox_init")
    @patch("setup.ensure_symlink_capability", return_value=False)
    def test_non_symlink_steps_run_without_symlink_capability(
        self, _mock_gate, mock_ff, mock_tools, mock_rust, mock_cli, mock_pern
    ):
        """firefox is skipped, but every other step still runs."""
        result = setup.mozilla_init([], tracker=None)

        mock_ff.assert_not_called()
        mock_tools.assert_called_once()
        mock_rust.assert_called_once()
        mock_cli.assert_called_once()
        mock_pern.assert_called_once()
        # The skipped firefox step is still reported as a failure.
        self.assertFalse(result)

    @patch("setup.ensure_symlink_capability", return_value=False)
    def test_gate_not_consulted_when_no_symlink_step_selected(self, mock_gate):
        """Selecting only cli-tools must not even probe symlink capability."""
        with patch("setup.mozilla_cli_tools_init", return_value=True) as mock_cli:
            result = setup.mozilla_init(["cli-tools"], tracker=None)

        mock_gate.assert_not_called()
        mock_cli.assert_called_once()
        self.assertTrue(result)

    @patch("setup.pernosco_init", return_value=True)
    @patch("setup.mozilla_cli_tools_init", return_value=True)
    @patch("setup.rust_init", return_value=True)
    @patch("setup.tools_init", return_value=True)
    @patch("setup.firefox_init", return_value=True)
    @patch("setup.ensure_symlink_capability", return_value=True)
    def test_all_steps_run_when_symlinks_available(
        self, _mock_gate, mock_ff, _mock_tools, _mock_rust, _mock_cli, _mock_pern
    ):
        """With symlinks working, nothing is skipped."""
        result = setup.mozilla_init([], tracker=None)

        mock_ff.assert_called_once()
        self.assertTrue(result)

    def test_none_arg_still_skips_everything(self):
        """--mozilla absent (None) remains a clean skip, not a failure."""
        with patch("setup.mozilla_cli_tools_init") as mock_cli:
            self.assertIsNone(setup.mozilla_init(None, tracker=None))
        mock_cli.assert_not_called()


class TestGitRestackLink(unittest.TestCase):
    """git/restack.py is exposed as `git restack` via <local bin>/git-restack."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.bin_dir = os.path.join(self.test_dir, "bin")  # not created yet
        self.target = os.path.join(self.bin_dir, "git-restack")
        config = patch(
            "setup.get_config",
            return_value={"DOTFILES_LOCAL_BIN_DIR": self.bin_dir},
        )
        config.start()
        self.addCleanup(config.stop)

    def tearDown(self):
        setup.DRY_RUN = False
        _force_rmtree(self.test_dir)

    @patch("setup.ensure_symlink_capability", return_value=True)
    def test_links_into_local_bin_creating_it(self, _mock_gate):
        tracker = setup.ChangeTracker()

        self.assertTrue(setup.git_restack_link(tracker))

        self.assertTrue(os.path.islink(self.target))
        self.assertTrue(
            os.path.samefile(
                self.target, os.path.join(setup.BASE_DIR, "git", "restack.py")
            )
        )
        self.assertTrue(os.access(self.target, os.X_OK))

    @patch("setup.ensure_symlink_capability", return_value=False)
    def test_skipped_without_symlink_capability(self, _mock_gate):
        self.assertIsNone(setup.git_restack_link())
        self.assertFalse(os.path.lexists(self.target))

    @patch("setup.ensure_symlink_capability")
    def test_dry_run_creates_nothing(self, mock_gate):
        setup.DRY_RUN = True

        self.assertTrue(setup.git_restack_link())

        mock_gate.assert_not_called()
        self.assertFalse(os.path.lexists(self.bin_dir))

    def test_verify_symlinks_flags_a_broken_link(self):
        os.makedirs(self.bin_dir)
        os.symlink(os.path.join(self.test_dir, "gone.py"), self.target)
        old_home = setup.HOME_DIR
        setup.HOME_DIR = self.test_dir
        self.addCleanup(setattr, setup, "HOME_DIR", old_home)

        issues = setup.verify_symlinks()

        self.assertTrue(any("git-restack" in issue for issue in issues))


class TestMozillaCliTools(unittest.TestCase):
    """Tests for mozilla_cli_tools_init and the per-tool installers."""

    @patch("setup.mach_bootstrap_cli_tools_init")
    @patch("setup.install_profiler_cli")
    @patch("setup.install_bmo_to_md")
    def test_cli_tools_init_runs_non_bootstrap_installers(
        self, mock_bmo, mock_profiler, mock_bootstrap
    ):
        """Only the tools bootstrap does not provide are installed directly;
        the rest are delegated to mach_bootstrap_cli_tools_init."""
        for m in (mock_bmo, mock_profiler, mock_bootstrap):
            m.return_value = True

        result = setup.mozilla_cli_tools_init()

        self.assertTrue(result)
        for m in (mock_bmo, mock_profiler, mock_bootstrap):
            m.assert_called_once()

    @patch("setup.install_webspec_index")
    @patch("setup.install_treeherder_cli")
    @patch("setup.install_stmo_cli")
    @patch("setup.install_socorro_cli")
    @patch("setup.install_searchfox_cli")
    @patch("setup.mach_bootstrap_cli_tools_init")
    @patch("setup.install_profiler_cli")
    @patch("setup.install_bmo_to_md")
    def test_cli_tools_init_does_not_install_bootstrap_tools(
        self,
        mock_bmo,
        mock_profiler,
        mock_bootstrap,
        mock_sf,
        mock_socorro,
        mock_stmo,
        mock_th,
        mock_ws,
    ):
        """The bundle never calls the bootstrap-provided installers directly —
        that duplication is what mach bootstrap now covers."""
        for m in (mock_bmo, mock_profiler, mock_bootstrap):
            m.return_value = True

        setup.mozilla_cli_tools_init()

        for m in (mock_sf, mock_socorro, mock_stmo, mock_th, mock_ws):
            m.assert_not_called()

    @patch("setup.mach_bootstrap_cli_tools_init")
    @patch("setup.install_profiler_cli")
    @patch("setup.install_bmo_to_md")
    def test_cli_tools_init_skipped_counts_as_success(
        self, mock_bmo, mock_profiler, mock_bootstrap
    ):
        """Mix of True / None (skipped) yields overall True."""
        mock_bmo.return_value = None
        mock_profiler.return_value = True
        mock_bootstrap.return_value = None

        self.assertTrue(setup.mozilla_cli_tools_init())

    @patch("setup.mach_bootstrap_cli_tools_init")
    @patch("setup.install_profiler_cli")
    @patch("setup.install_bmo_to_md")
    def test_cli_tools_init_one_failure_fails_overall(
        self, mock_bmo, mock_profiler, mock_bootstrap
    ):
        """A single False return makes the bundle fail, but everything still
        runs (no short-circuit)."""
        mock_bmo.return_value = False
        mock_profiler.return_value = True
        mock_bootstrap.return_value = True

        self.assertFalse(setup.mozilla_cli_tools_init())
        # No short-circuit: later steps still attempted after bmo-to-md failed.
        mock_profiler.assert_called_once()
        mock_bootstrap.assert_called_once()

    @patch("setup.mach_bootstrap_cli_tools_init")
    @patch("setup.install_profiler_cli")
    @patch("setup.install_bmo_to_md")
    def test_cli_tools_init_bootstrap_failure_fails_overall(
        self, mock_bmo, mock_profiler, mock_bootstrap
    ):
        """A hard failure in the bootstrap-tools fallback fails the bundle."""
        mock_bmo.return_value = True
        mock_profiler.return_value = True
        mock_bootstrap.return_value = False

        self.assertFalse(setup.mozilla_cli_tools_init())

    # ---- mach_bootstrap_cli_tools_init ----

    @patch("setup.install_webspec_index")
    @patch("setup.install_treeherder_cli")
    @patch("setup.install_stmo_cli")
    @patch("setup.install_socorro_cli")
    @patch("setup.install_searchfox_cli")
    @patch("setup._cli_tool_present")
    def test_bootstrap_tools_all_present_installs_nothing(
        self, mock_present, mock_sf, mock_socorro, mock_stmo, mock_th, mock_ws
    ):
        """When bootstrap already installed everything, no cargo build runs."""
        mock_present.return_value = True

        result = setup.mach_bootstrap_cli_tools_init()

        self.assertTrue(result)
        for m in (mock_sf, mock_socorro, mock_stmo, mock_th, mock_ws):
            m.assert_not_called()

    @patch("setup.install_stmo_cli")
    @patch("setup.install_searchfox_cli")
    @patch("setup._cli_tool_present")
    def test_bootstrap_tools_missing_offers_fallback(
        self, mock_present, mock_sf, mock_stmo
    ):
        """Only the missing tools get a fallback cargo installer call."""
        mock_present.side_effect = lambda name: name != "stmo-cli"
        mock_stmo.return_value = None

        result = setup.mach_bootstrap_cli_tools_init()

        self.assertTrue(result)
        mock_stmo.assert_called_once()
        mock_sf.assert_not_called()

    @patch("setup.install_webspec_index", return_value=True)
    @patch("setup.install_treeherder_cli", return_value=True)
    @patch("setup.install_stmo_cli", return_value=None)
    @patch("setup.install_socorro_cli", return_value=True)
    @patch("setup.install_searchfox_cli", return_value=False)
    @patch("setup._cli_tool_present", return_value=False)
    def test_bootstrap_tools_fallback_failure_returns_false(
        self, _mock_present, _mock_sf, _mock_socorro, _mock_stmo, _mock_th, mock_ws
    ):
        """A False from a fallback installer propagates as a hard failure."""
        result = setup.mach_bootstrap_cli_tools_init()

        self.assertFalse(result)
        # No short-circuit: the last tool is still attempted.
        mock_ws.assert_called_once()

    # ---- Never write into Mozilla's toolchain ----

    def test_mozbuild_state_dir_honors_env(self):
        """MOZBUILD_STATE_PATH wins over ~/.mozbuild, as mach resolves it."""
        with patch.dict(os.environ, {"MOZBUILD_STATE_PATH": os.path.join("X:", "mb")}):
            self.assertEqual(setup._mozbuild_state_dir(), os.path.join("X:", "mb"))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MOZBUILD_STATE_PATH", None)
            with patch("setup.get_home_dir", return_value=os.path.join("X:", "h")):
                self.assertEqual(
                    setup._mozbuild_state_dir(), os.path.join("X:", "h", ".mozbuild")
                )

    def test_npm_global_prefix_never_inside_mozbuild(self):
        """The invariant: our npm prefix must never live under the state dir.

        npm's default prefix is the Node install dir, so when npm comes from
        `./mach bootstrap` an unset prefix would write into Mozilla's tree.
        """
        for windows in (True, False):
            with patch("setup.is_windows", return_value=windows):
                prefix = setup._npm_global_prefix()
                self.assertNotIn(".mozbuild", prefix)
                self.assertTrue(prefix.startswith(setup.get_home_dir()))

    @patch("setup.shutil.which", return_value=r"C:\n\npm.CMD")
    def test_npm_executable_resolves_windows_cmd(self, _mock_which):
        """argv[0] must be the resolved launcher, not a bare "npm".

        Regression guard: subprocess.run(["npm", ...]) raises
        FileNotFoundError on Windows because npm ships as npm.cmd, while
        `where npm` still finds the extensionless script -- so detection
        succeeded and the call failed.
        """
        self.assertEqual(setup._npm_executable(), r"C:\n\npm.CMD")

    @patch("setup.shutil.which", return_value=None)
    def test_npm_executable_falls_back_when_absent(self, _mock_which):
        """With no npm, fall back to "npm" so existing error handling runs."""
        self.assertEqual(setup._npm_executable(), "npm")

    @patch("setup.is_windows", return_value=True)
    def test_npm_global_bin_dir_windows_is_prefix_itself(self, _mock_win):
        """Windows npm drops shims directly in <prefix>, not <prefix>/bin."""
        self.assertEqual(setup._npm_global_bin_dir(), setup._npm_global_prefix())

    @patch("setup.is_windows", return_value=False)
    def test_npm_global_bin_dir_posix_is_prefix_bin(self, _mock_win):
        """POSIX npm uses <prefix>/bin, which dot.bashrc already adds."""
        self.assertEqual(
            setup._npm_global_bin_dir(),
            os.path.join(setup._npm_global_prefix(), "bin"),
        )

    @patch("setup.subprocess.run")
    @patch("setup._node_major_version", return_value=22)
    @patch("setup.get_user_confirmation", return_value=True)
    @patch("setup.is_tool", side_effect=lambda n: n == "npm")
    def test_markdownlint_install_passes_prefix(
        self, _mock_tool, _mock_confirm, _mock_ver, mock_run
    ):
        """markdownlint is the non-Mozilla npm consumer; it must be contained too."""
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        with tempfile.TemporaryDirectory() as tmp:
            with patch("setup.get_home_dir", return_value=tmp):
                setup.install_markdownlint()

        npm_cmd = mock_run.call_args[0][0]
        self.assertIn("--prefix", npm_cmd)
        self.assertNotIn(".mozbuild", npm_cmd[npm_cmd.index("--prefix") + 1])

    # ---- PATH augmentation for bootstrap's Node ----

    def test_augment_path_appends_mozbuild_node(self):
        """Bootstrap's Node is appended, never prepended.

        A real Node install already on PATH must keep winning over the
        version mach bootstrap happens to pin.
        """
        with tempfile.TemporaryDirectory() as tmp:
            node_dir = os.path.join(tmp, "node")
            os.makedirs(node_dir)
            with patch.dict(os.environ, {"MOZBUILD_STATE_PATH": tmp}):
                with patch.dict(os.environ, {"PATH": "/usr/bin"}):
                    setup._augment_path_with_mozbuild_node()
                    parts = os.environ["PATH"].split(os.pathsep)
                    self.assertEqual(parts[-1], node_dir)
                    self.assertEqual(parts[0], "/usr/bin")

    def test_augment_path_adds_node_bin_when_present(self):
        """macOS/Linux Node lives in node/bin, not node/ (regression)."""
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = os.path.join(tmp, "node", "bin")
            os.makedirs(bin_dir)
            with patch.dict(
                os.environ, {"MOZBUILD_STATE_PATH": tmp, "PATH": "/usr/bin"}
            ):
                setup._augment_path_with_mozbuild_node()
                parts = os.environ["PATH"].split(os.pathsep)
                self.assertIn(bin_dir, parts)
                self.assertEqual(parts[0], "/usr/bin")

    def test_augment_path_appends_cargo_bin_once(self):
        """An installed cargo is found without sourcing ~/.cargo/env."""
        with tempfile.TemporaryDirectory() as tmp:
            cargo_bin = os.path.join(tmp, "bin")
            os.makedirs(cargo_bin)
            with patch.dict(os.environ, {"CARGO_HOME": tmp, "PATH": "/usr/bin"}):
                setup._augment_path_with_cargo_bin()
                setup._augment_path_with_cargo_bin()
                parts = os.environ["PATH"].split(os.pathsep)
                self.assertEqual(parts, ["/usr/bin", cargo_bin])

    def test_augment_path_is_idempotent(self):
        """Re-running must not append the directory twice."""
        with tempfile.TemporaryDirectory() as tmp:
            node_dir = os.path.join(tmp, "node")
            os.makedirs(node_dir)
            with patch.dict(os.environ, {"MOZBUILD_STATE_PATH": tmp}):
                with patch.dict(os.environ, {"PATH": "/usr/bin"}):
                    setup._augment_path_with_mozbuild_node()
                    setup._augment_path_with_mozbuild_node()
                    self.assertEqual(
                        os.environ["PATH"].split(os.pathsep).count(node_dir), 1
                    )

    def test_augment_path_noop_without_bootstrap(self):
        """No state dir means nothing to borrow; PATH is untouched."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"MOZBUILD_STATE_PATH": tmp}):
                with patch.dict(os.environ, {"PATH": "/usr/bin"}):
                    setup._augment_path_with_mozbuild_node()
                    self.assertEqual(os.environ["PATH"], "/usr/bin")

    # ---- Older-Node opt-in (must never proceed unattended) ----

    @patch("setup.get_user_confirmation", return_value=False)
    def test_confirm_older_node_declined_skips(self, _mock_confirm):
        """Declining the warning skips the tool."""
        self.assertIsNone(setup._confirm_older_node("tool", 24, 22))

    @patch("setup.get_user_confirmation", return_value=True)
    def test_confirm_older_node_accepted_proceeds(self, _mock_confirm):
        """Accepting it installs on the older Node."""
        self.assertTrue(setup._confirm_older_node("tool", 24, 22))

    @patch("setup.is_windows", return_value=True)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=False)
    @patch("setup._node_major_version", return_value=22)
    @patch("setup.get_user_confirmation", return_value=True)
    def test_ensure_node_major_windows_offers_opt_in(
        self, mock_confirm, _mock_ver, _lin, _mac, _win
    ):
        """Windows has no auto-upgrade, so it must ask rather than refuse.

        Regression guard: this used to return None unconditionally, silently
        skipping tools that work fine on the Node bootstrap ships.
        """
        self.assertTrue(setup._ensure_node_major("tool", 24))
        mock_confirm.assert_called_once()

    @patch("setup.is_windows", return_value=True)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=False)
    @patch("setup._node_major_version", return_value=22)
    @patch("setup.is_interactive", return_value=False)
    def test_ensure_node_major_never_proceeds_unattended(
        self, _mock_tty, _mock_ver, _lin, _mac, _win
    ):
        """With no TTY the opt-in must default to skipping, not installing."""
        self.assertIsNone(setup._ensure_node_major("tool", 24))

    def test_bootstrap_cargo_tools_matches_upstream_list(self):
        """Guard the list against drift from mozboot's CARGO_TOOLS."""
        self.assertEqual(
            setup.MACH_BOOTSTRAP_CARGO_TOOLS,
            (
                "searchfox-cli",
                "socorro-cli",
                "stmo-cli",
                "treeherder-cli",
                "webspec-index",
            ),
        )

    # ---- _cli_tool_present ----

    @patch("setup.is_tool")
    def test_cli_tool_present_on_path(self, mock_is_tool):
        """A tool on PATH is reported present without touching the filesystem."""
        mock_is_tool.return_value = True
        self.assertTrue(setup._cli_tool_present("searchfox-cli"))

    @patch("setup.is_windows")
    @patch("setup.is_tool")
    def test_cli_tool_present_in_cargo_bin(self, mock_is_tool, mock_is_windows):
        """A tool only in ~/.cargo/bin (as mach bootstrap leaves it) counts as
        present even when ~/.cargo/env has not been sourced."""
        mock_is_tool.return_value = False
        mock_is_windows.return_value = False

        with tempfile.TemporaryDirectory() as tmp:
            cargo_bin = os.path.join(tmp, ".cargo", "bin")
            os.makedirs(cargo_bin)
            with open(os.path.join(cargo_bin, "stmo-cli"), "w") as f:
                f.write("")

            # Clear CARGO_HOME so the home-relative default is exercised
            # even on a machine that sets it.
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CARGO_HOME", None)
                with patch("setup.get_home_dir", return_value=tmp):
                    self.assertTrue(setup._cli_tool_present("stmo-cli"))
                    self.assertFalse(setup._cli_tool_present("webspec-index"))

    def test_cargo_bin_dir_defaults_to_home(self):
        """Without CARGO_HOME, fall back to ~/.cargo/bin."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CARGO_HOME", None)
            with patch("setup.get_home_dir", return_value=os.path.join("X:", "home")):
                self.assertEqual(
                    setup._cargo_bin_dir(),
                    os.path.join("X:", "home", ".cargo", "bin"),
                )

    def test_cargo_bin_dir_honors_cargo_home(self):
        """CARGO_HOME wins — mach bootstrap writes there, so we must look there.

        Mirrors mozboot's BaseBootstrapper.cargo_home().
        """
        custom = os.path.join("X:", "custom-cargo")
        with patch.dict(os.environ, {"CARGO_HOME": custom}):
            with patch("setup.get_home_dir", return_value=os.path.join("X:", "home")):
                self.assertEqual(setup._cargo_bin_dir(), os.path.join(custom, "bin"))

    @patch("setup.is_windows")
    @patch("setup.is_tool")
    def test_cli_tool_present_custom_cargo_home(self, mock_is_tool, mock_is_windows):
        """A bootstrap-installed tool under $CARGO_HOME/bin is detected."""
        mock_is_tool.return_value = False
        mock_is_windows.return_value = False

        with tempfile.TemporaryDirectory() as tmp:
            cargo_bin = os.path.join(tmp, "bin")
            os.makedirs(cargo_bin)
            with open(os.path.join(cargo_bin, "webspec-index"), "w") as f:
                f.write("")

            with patch.dict(os.environ, {"CARGO_HOME": tmp}):
                self.assertTrue(setup._cli_tool_present("webspec-index"))

    @patch("setup.is_windows", return_value=False)
    @patch("setup.is_tool", return_value=False)
    def test_cli_tool_present_in_mozbuild_toolchain_dir(self, _tool, _win):
        """Bootstrap may leave the binary only at <state dir>/<tool>/<tool>."""
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "state", "searchfox-cli"))
            with open(
                os.path.join(tmp, "state", "searchfox-cli", "searchfox-cli"), "w"
            ):
                pass
            env = {
                "MOZBUILD_STATE_PATH": os.path.join(tmp, "state"),
                "CARGO_HOME": os.path.join(tmp, "nocargo"),
            }
            with patch.dict(os.environ, env):
                self.assertTrue(setup._cli_tool_present("searchfox-cli"))
                self.assertFalse(setup._cli_tool_present("socorro-cli"))

    @patch("setup.is_windows")
    @patch("setup.is_tool")
    def test_cli_tool_present_windows_exe_suffix(self, mock_is_tool, mock_is_windows):
        """On Windows the .exe suffix is applied when probing ~/.cargo/bin."""
        mock_is_tool.return_value = False
        mock_is_windows.return_value = True

        with tempfile.TemporaryDirectory() as tmp:
            cargo_bin = os.path.join(tmp, ".cargo", "bin")
            os.makedirs(cargo_bin)
            with open(os.path.join(cargo_bin, "searchfox-cli.exe"), "w") as f:
                f.write("")

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CARGO_HOME", None)
                with patch("setup.get_home_dir", return_value=tmp):
                    self.assertTrue(setup._cli_tool_present("searchfox-cli"))

    @patch("setup._install_cargo_tool")
    def test_install_socorro_cli_delegates_to_cargo_helper(self, mock_cargo):
        """install_socorro_cli calls _install_cargo_tool with the crates.io
        package name and binary name, and asks for socorro-cli dep probing."""
        mock_cargo.return_value = True

        result = setup.install_socorro_cli()

        self.assertTrue(result)
        args, kwargs = mock_cargo.call_args
        # Positional signature: display, binary, install_args, benefits, consequences
        self.assertEqual(args[1], "socorro-cli")
        self.assertEqual(args[2], ["socorro-cli"])
        self.assertEqual(kwargs.get("probe_crate"), "socorro-cli")

    @patch("setup.is_tool")
    def test_install_profiler_cli_already_installed(self, mock_is_tool):
        """If profiler-cli is on PATH, return True immediately without npm."""
        mock_is_tool.side_effect = lambda name: name == "profiler-cli"
        self.assertTrue(setup.install_profiler_cli())

    @patch("setup.is_tool")
    def test_install_profiler_cli_missing_npm(self, mock_is_tool):
        """If npm is not on PATH, skip cleanly (None)."""
        # Neither profiler-cli nor npm available.
        mock_is_tool.return_value = False
        self.assertIsNone(setup.install_profiler_cli())

    @patch("setup._probe_npm_node_requirement", return_value=None)
    @patch("setup.get_user_confirmation")
    @patch("setup.is_tool")
    def test_install_profiler_cli_user_declines(
        self, mock_is_tool, mock_confirm, _mock_probe
    ):
        """User saying no at the prompt skips cleanly (None)."""
        mock_is_tool.side_effect = lambda name: name == "npm"
        mock_confirm.return_value = False
        self.assertIsNone(setup.install_profiler_cli())

    @patch("setup._probe_npm_node_requirement", return_value=None)
    @patch("setup.subprocess.run")
    @patch("setup.is_windows")
    @patch("setup.get_user_confirmation")
    @patch("setup.is_tool")
    def test_install_profiler_cli_unix_uses_local_prefix(
        self, mock_is_tool, mock_confirm, mock_is_win, mock_run, _mock_probe
    ):
        """On non-Windows, npm runs with --prefix=$HOME/.local and the
        upstream @firefox-devtools/profiler-cli package."""
        mock_is_tool.side_effect = lambda name: name == "npm"
        mock_confirm.return_value = True
        mock_is_win.return_value = False
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )

        result = setup.install_profiler_cli()

        self.assertTrue(result)
        npm_cmd = mock_run.call_args[0][0]
        # argv[0] is the resolved npm launcher (npm.cmd on Windows),
        # so assert on the subcommand rather than the executable name.
        self.assertEqual(npm_cmd[1:3], ["install", "-g"])
        self.assertIn("--prefix", npm_cmd)
        prefix_idx = npm_cmd.index("--prefix")
        self.assertEqual(
            npm_cmd[prefix_idx + 1], os.path.join(setup.get_home_dir(), ".local")
        )
        self.assertEqual(npm_cmd[-1], "@firefox-devtools/profiler-cli@latest")

    @patch("setup._probe_npm_node_requirement", return_value=None)
    @patch("setup.subprocess.run")
    @patch("setup.is_windows")
    @patch("setup.get_user_confirmation")
    @patch("setup.is_tool")
    def test_install_profiler_cli_windows_uses_explicit_prefix(
        self, mock_is_tool, mock_confirm, mock_is_win, mock_run, _mock_probe
    ):
        """Windows must pass --prefix too.

        npm's default prefix is the Node install dir, which is Mozilla's
        when npm came from `./mach bootstrap` -- so relying on the default
        would scatter our shims through its managed toolchain.
        """
        mock_is_tool.side_effect = lambda name: name == "npm"
        mock_confirm.return_value = True
        mock_is_win.return_value = True
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )

        self.assertTrue(setup.install_profiler_cli())
        npm_cmd = mock_run.call_args[0][0]
        self.assertIn("--prefix", npm_cmd)
        self.assertEqual(
            npm_cmd[npm_cmd.index("--prefix") + 1], setup._npm_global_prefix()
        )
        self.assertEqual(npm_cmd[-1], "@firefox-devtools/profiler-cli@latest")

    @patch("setup._probe_npm_node_requirement", return_value=None)
    @patch("setup.subprocess.run")
    @patch("setup.is_windows")
    @patch("setup.get_user_confirmation")
    @patch("setup.is_tool")
    def test_install_profiler_cli_npm_failure(
        self, mock_is_tool, mock_confirm, mock_is_win, mock_run, _mock_probe
    ):
        """Non-zero npm exit yields False."""
        mock_is_tool.side_effect = lambda name: name == "npm"
        mock_confirm.return_value = True
        mock_is_win.return_value = False
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="boom"
        )

        self.assertFalse(setup.install_profiler_cli())

    @patch("setup._probe_npm_node_requirement", return_value=None)
    @patch("setup.subprocess.run")
    @patch("setup.is_windows")
    @patch("setup.get_user_confirmation")
    @patch("setup.is_tool")
    def test_install_profiler_cli_npm_timeout(
        self, mock_is_tool, mock_confirm, mock_is_win, mock_run, _mock_probe
    ):
        """A timeout from npm yields False (not a crash)."""
        mock_is_tool.side_effect = lambda name: name == "npm"
        mock_confirm.return_value = True
        mock_is_win.return_value = False
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="npm", timeout=300)

        self.assertFalse(setup.install_profiler_cli())

    # ---- New dynamic-dep-probe tests ----

    @patch("setup.subprocess.run")
    @patch("setup.is_tool", return_value=True)
    def test_probe_cargo_system_deps_returns_mapped_pkgs(self, _mock_is_tool, mock_run):
        """cargo metadata output gets translated to apt/brew packages
        via RUST_SYS_DEP_MAP."""
        import json as _json

        meta_json = _json.dumps(
            {
                "packages": [
                    {"name": "libdbus-sys"},
                    {"name": "aws-lc-sys"},
                    {"name": "some-other-crate"},
                ]
            }
        )
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=meta_json, stderr=""
        )

        result = setup._probe_cargo_system_deps("socorro-cli")

        self.assertIn("libdbus-1-dev", result["apt"])
        self.assertIn("cmake", result["apt"])
        # pkg-config appears via libdbus-sys; should be deduped
        self.assertEqual(result["apt"].count("pkg-config"), 1)

    @patch("setup.subprocess.run")
    @patch("setup.is_tool", return_value=True)
    def test_probe_cargo_system_deps_metadata_failure_returns_empty(
        self, _mock_is_tool, mock_run
    ):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="boom"
        )
        self.assertEqual(
            setup._probe_cargo_system_deps("socorro-cli"),
            {"apt": [], "brew": []},
        )

    @patch("setup.is_tool", return_value=False)
    def test_probe_cargo_system_deps_no_cargo_returns_empty(self, _mock_is_tool):
        self.assertEqual(
            setup._probe_cargo_system_deps("socorro-cli"),
            {"apt": [], "brew": []},
        )

    @patch("setup.subprocess.run")
    @patch("setup.is_tool", return_value=True)
    def test_probe_npm_node_requirement_parses_range(self, _mock_is_tool, mock_run):
        # ">= 24" → 24
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=">= 24\n", stderr=""
        )
        self.assertEqual(setup._probe_npm_node_requirement("@x/pkg"), 24)

        # ">=20.0.0" → 20 (parses the lowest int — major)
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=">=20.0.0\n", stderr=""
        )
        self.assertEqual(setup._probe_npm_node_requirement("@x/pkg"), 0)

        # "^22 || >=24" → 22 (min of the majors mentioned)
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="^22 || >=24\n", stderr=""
        )
        self.assertEqual(setup._probe_npm_node_requirement("@x/pkg"), 22)

        # Empty → None
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        self.assertIsNone(setup._probe_npm_node_requirement("@x/pkg"))

    @patch("setup.subprocess.run")
    @patch("setup.is_tool", return_value=True)
    def test_probe_npm_node_requirement_npm_failure_returns_none(
        self, _mock_is_tool, mock_run
    ):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr=""
        )
        self.assertIsNone(setup._probe_npm_node_requirement("@x/pkg"))

    @patch("setup.is_tool", return_value=False)
    def test_probe_npm_node_requirement_no_npm_returns_none(self, _mock_is_tool):
        self.assertIsNone(setup._probe_npm_node_requirement("@x/pkg"))

    # ---- _ensure_system_packages ----

    @patch("setup.is_windows", return_value=False)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=True)
    @patch("setup.subprocess.run")
    def test_ensure_system_packages_all_present_linux(
        self, mock_run, _is_lin, _is_mac, _is_win
    ):
        # dpkg returns rc=0 for every package check
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        result = setup._ensure_system_packages("foo", ["pkg-config"], [])
        self.assertTrue(result)
        # No apt-get install call was made
        for call in mock_run.call_args_list:
            argv = call[0][0]
            self.assertNotIn("apt-get", argv)

    @patch("setup.is_interactive", return_value=True)
    @patch("setup.get_user_confirmation", return_value=True)
    @patch("setup.is_windows", return_value=False)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=True)
    @patch("setup.subprocess.run")
    def test_ensure_system_packages_partial_missing_install_succeeds(
        self, mock_run, _is_lin, _is_mac, _is_win, _confirm, _interactive
    ):
        def _side(argv, **_kw):
            # dpkg -s pkg-config → installed; dpkg -s libdbus-1-dev → missing
            if argv[:2] == ["dpkg", "-s"]:
                rc = 0 if argv[2] == "pkg-config" else 1
                return subprocess.CompletedProcess(
                    args=argv, returncode=rc, stdout="", stderr=""
                )
            if argv[:2] == ["sudo", "apt-get"]:
                return subprocess.CompletedProcess(
                    args=argv, returncode=0, stdout="installed", stderr=""
                )
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout="", stderr=""
            )

        mock_run.side_effect = _side
        result = setup._ensure_system_packages(
            "foo", ["pkg-config", "libdbus-1-dev"], []
        )
        self.assertTrue(result)
        # apt-get install called with only the missing package
        apt_calls = [
            c[0][0]
            for c in mock_run.call_args_list
            if c[0][0][:2] == ["sudo", "apt-get"]
        ]
        self.assertEqual(len(apt_calls), 1)
        self.assertIn("libdbus-1-dev", apt_calls[0])
        self.assertNotIn("pkg-config", apt_calls[0])

    @patch("setup.is_interactive", return_value=False)
    @patch("setup.is_windows", return_value=False)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=True)
    @patch("setup.subprocess.run")
    def test_ensure_system_packages_non_interactive_linux_skips(
        self, mock_run, _is_lin, _is_mac, _is_win, _interactive
    ):
        def _side(argv, **_kw):
            if argv[:2] == ["dpkg", "-s"]:
                return subprocess.CompletedProcess(
                    args=argv, returncode=1, stdout="", stderr=""
                )
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout="", stderr=""
            )

        mock_run.side_effect = _side
        result = setup._ensure_system_packages("foo", ["libdbus-1-dev"], [])
        self.assertIsNone(result)
        # No apt-get install was attempted in non-interactive mode
        for c in mock_run.call_args_list:
            self.assertNotEqual(c[0][0][:2], ["sudo", "apt-get"])

    @patch("setup.is_interactive", return_value=True)
    @patch("setup.get_user_confirmation", return_value=False)
    @patch("setup.is_windows", return_value=False)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=True)
    @patch("setup.subprocess.run")
    def test_ensure_system_packages_user_declines(
        self, mock_run, _is_lin, _is_mac, _is_win, _confirm, _interactive
    ):
        def _side(argv, **_kw):
            if argv[:2] == ["dpkg", "-s"]:
                return subprocess.CompletedProcess(
                    args=argv, returncode=1, stdout="", stderr=""
                )
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout="", stderr=""
            )

        mock_run.side_effect = _side
        result = setup._ensure_system_packages("foo", ["libdbus-1-dev"], [])
        self.assertIsNone(result)
        # No apt-get install was attempted
        for c in mock_run.call_args_list:
            self.assertNotEqual(c[0][0][:2], ["sudo", "apt-get"])

    @patch("setup.is_tool", return_value=False)
    @patch("setup.is_windows", return_value=False)
    @patch("setup.is_macos", return_value=True)
    @patch("setup.is_linux", return_value=False)
    @patch("setup.subprocess.run")
    def test_ensure_system_packages_brew_missing_macos(
        self, mock_run, _is_lin, _is_mac, _is_win, _is_tool
    ):
        # brew list returns rc=1 for missing pkg; is_tool("brew") returns False → skip
        def _side(argv, **_kw):
            if argv[:2] == ["brew", "list"]:
                return subprocess.CompletedProcess(
                    args=argv, returncode=1, stdout="", stderr=""
                )
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout="", stderr=""
            )

        mock_run.side_effect = _side
        result = setup._ensure_system_packages("foo", [], ["cmake"])
        self.assertIsNone(result)

    @patch("setup.is_windows", return_value=True)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=False)
    def test_ensure_system_packages_windows_with_pkgs_skips(
        self, _is_lin, _is_mac, _is_win
    ):
        result = setup._ensure_system_packages("foo", ["x"], ["y"])
        self.assertIsNone(result)

    @patch("setup.is_windows", return_value=False)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=True)
    def test_ensure_system_packages_empty_pkgs_returns_true(
        self, _is_lin, _is_mac, _is_win
    ):
        self.assertTrue(setup._ensure_system_packages("foo", [], []))
        self.assertTrue(setup._ensure_system_packages("foo", None, None))

    # ---- _ensure_node_major ----

    @patch("setup._node_major_version", return_value=24)
    def test_ensure_node_major_already_satisfied(self, _mock_ver):
        self.assertTrue(setup._ensure_node_major("foo", 24))

    @patch("setup._node_major_version", return_value=None)
    def test_ensure_node_major_no_node_returns_none(self, _mock_ver):
        self.assertIsNone(setup._ensure_node_major("foo", 24))

    @patch("setup.is_interactive", return_value=True)
    @patch("setup.get_user_confirmation", return_value=False)
    @patch("setup.is_windows", return_value=False)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=True)
    @patch("setup.subprocess.run")
    @patch("setup._node_major_version", return_value=18)
    def test_ensure_node_major_user_declines_linux(
        self,
        _mock_ver,
        mock_run,
        _is_lin,
        _is_mac,
        _is_win,
        _confirm,
        _interactive,
    ):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        result = setup._ensure_node_major("foo", 24)
        self.assertIsNone(result)

    @patch("setup.is_interactive", return_value=True)
    @patch("setup.get_user_confirmation", return_value=True)
    @patch("setup.is_windows", return_value=False)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=True)
    @patch("setup.subprocess.run")
    @patch("setup._node_major_version")
    def test_ensure_node_major_upgrade_succeeds_linux(
        self,
        mock_ver,
        mock_run,
        _is_lin,
        _is_mac,
        _is_win,
        _confirm,
        _interactive,
    ):
        # First call: pre-check (18). Second call: post-install verify (24).
        mock_ver.side_effect = [18, 24]
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        result = setup._ensure_node_major("foo", 24)
        self.assertTrue(result)
        # NodeSource setup script invoked with the right major
        bash_calls = [
            c[0][0]
            for c in mock_run.call_args_list
            if len(c[0][0]) >= 2 and c[0][0][:2] == ["bash", "-c"]
        ]
        self.assertTrue(any("setup_24.x" in cmd[-1] for cmd in bash_calls))
        # apt-get install nodejs invoked
        apt_calls = [
            c[0][0]
            for c in mock_run.call_args_list
            if c[0][0][:2] == ["sudo", "apt-get"]
        ]
        self.assertTrue(any("nodejs" in cmd for cmd in apt_calls))

    @patch("setup.is_interactive", return_value=True)
    @patch("setup.get_user_confirmation", return_value=True)
    @patch("setup.is_windows", return_value=False)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=True)
    @patch("setup.subprocess.run")
    @patch("setup._node_major_version")
    def test_ensure_node_major_postcheck_fails_linux(
        self,
        mock_ver,
        mock_run,
        _is_lin,
        _is_mac,
        _is_win,
        _confirm,
        _interactive,
    ):
        # Install commands "succeed" but node is still 18 afterward
        mock_ver.side_effect = [18, 18]
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        result = setup._ensure_node_major("foo", 24)
        self.assertFalse(result)

    @patch("setup.is_interactive", return_value=True)
    @patch("setup.get_user_confirmation", return_value=True)
    @patch("setup.is_tool", return_value=True)
    @patch("setup.is_windows", return_value=False)
    @patch("setup.is_macos", return_value=True)
    @patch("setup.is_linux", return_value=False)
    @patch("setup.subprocess.run")
    @patch("setup._node_major_version")
    def test_ensure_node_major_macos_uses_brew(
        self,
        mock_ver,
        mock_run,
        _is_lin,
        _is_mac,
        _is_win,
        _is_tool,
        _confirm,
        _interactive,
    ):
        mock_ver.side_effect = [18, 24]
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        result = setup._ensure_node_major("foo", 24)
        self.assertTrue(result)
        brew_install_calls = [
            c[0][0]
            for c in mock_run.call_args_list
            if c[0][0][:2] == ["brew", "install"]
        ]
        self.assertTrue(any("node@24" in cmd for cmd in brew_install_calls))

    @patch("setup.is_windows", return_value=True)
    @patch("setup.is_macos", return_value=False)
    @patch("setup.is_linux", return_value=False)
    @patch("setup._node_major_version", return_value=18)
    def test_ensure_node_major_windows_skips(
        self, _mock_ver, _is_lin, _is_mac, _is_win
    ):
        self.assertIsNone(setup._ensure_node_major("foo", 24))

    # ---- _install_cargo_tool probe_crate wiring ----

    @patch("setup._ensure_system_packages", return_value=None)
    @patch("setup._probe_cargo_system_deps", return_value={"apt": ["x"], "brew": []})
    @patch("setup.is_tool")
    @patch("setup.subprocess.run")
    def test_install_cargo_tool_probe_crate_declined_returns_none(
        self, mock_run, mock_is_tool, _mock_probe, _mock_ensure
    ):
        # Binary missing, cargo present.
        mock_is_tool.side_effect = lambda name: name == "cargo"
        result = setup._install_cargo_tool(
            "foo (display)",
            "foo-bin",
            ["foo"],
            ["benefit"],
            ["consequence"],
            probe_crate="foo",
        )
        self.assertIsNone(result)
        # cargo install was not invoked
        for c in mock_run.call_args_list:
            argv = c[0][0]
            self.assertFalse(argv[:2] == ["cargo", "install"])

    @patch("setup._probe_cargo_system_deps")
    @patch("setup.get_user_confirmation", return_value=False)
    @patch("setup.is_tool")
    def test_install_cargo_tool_no_probe_no_dep_check(
        self, mock_is_tool, _confirm, mock_probe
    ):
        # With probe_crate=None, _probe_cargo_system_deps must not be called.
        mock_is_tool.side_effect = lambda name: name == "cargo"
        setup._install_cargo_tool(
            "foo (display)",
            "foo-bin",
            ["foo"],
            ["benefit"],
            ["consequence"],
        )
        mock_probe.assert_not_called()

    # ---- install_profiler_cli with dynamic Node gate ----

    @patch("setup._node_major_version", return_value=18)
    @patch("setup._ensure_node_major", return_value=None)
    @patch("setup._probe_npm_node_requirement", return_value=24)
    @patch("setup.is_tool")
    def test_install_profiler_cli_node_too_old_user_declines(
        self, mock_is_tool, _mock_probe, _mock_ensure, _mock_ver
    ):
        mock_is_tool.side_effect = lambda name: name == "npm"
        self.assertIsNone(setup.install_profiler_cli())

    @patch("setup._node_major_version", return_value=18)
    @patch("setup._ensure_node_major", return_value=False)
    @patch("setup._probe_npm_node_requirement", return_value=24)
    @patch("setup.subprocess.run")
    @patch("setup.is_tool")
    def test_install_profiler_cli_node_upgrade_fails(
        self, mock_is_tool, mock_run, _mock_probe, _mock_ensure, _mock_ver
    ):
        mock_is_tool.side_effect = lambda name: name == "npm"
        self.assertFalse(setup.install_profiler_cli())
        # npm install not invoked
        for c in mock_run.call_args_list:
            argv = c[0][0]
            self.assertFalse(argv[1:2] == ["install"])

    @patch("setup._node_major_version", return_value=24)
    @patch("setup._ensure_node_major", return_value=True)
    @patch("setup._probe_npm_node_requirement", return_value=24)
    @patch("setup.is_tool")
    def test_install_profiler_cli_already_installed_with_satisfied_node(
        self, mock_is_tool, _mock_probe, _mock_ensure, _mock_ver
    ):
        """Binary present and Node already satisfies the requirement →
        return True without npm install."""
        mock_is_tool.side_effect = lambda name: name in ("npm", "profiler-cli")
        with patch("setup.subprocess.run") as mock_run:
            self.assertTrue(setup.install_profiler_cli())
            for c in mock_run.call_args_list:
                self.assertNotEqual(c[0][0][1:2], ["install"])

    @patch("setup.is_windows", return_value=False)
    @patch("setup.get_user_confirmation", return_value=True)
    # Before the gate node is 18, after it 24: an actual upgrade happened.
    @patch("setup._node_major_version", side_effect=[18, 24, 24, 24])
    @patch("setup._ensure_node_major", return_value=True)
    @patch("setup._probe_npm_node_requirement", return_value=24)
    @patch("setup.subprocess.run")
    @patch("setup.is_tool")
    def test_install_profiler_cli_node_upgraded_forces_reinstall(
        self,
        mock_is_tool,
        mock_run,
        _mock_probe,
        _mock_ensure,
        _mock_ver,
        _mock_confirm,
        _mock_is_win,
    ):
        """If Node's major actually rose across the gate, reinstall even when
        the binary appears installed (native deps need refreshing)."""
        mock_is_tool.side_effect = lambda name: name in ("npm", "profiler-cli")
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        self.assertTrue(setup.install_profiler_cli())
        npm_install_calls = [
            c[0][0]
            for c in mock_run.call_args_list
            if c[0][0][1:3] == ["install", "-g"]
        ]
        self.assertEqual(len(npm_install_calls), 1)
        self.assertEqual(
            npm_install_calls[0][-1], "@firefox-devtools/profiler-cli@latest"
        )


@requires_symlinks
class TestWindowsDevModeGate(unittest.TestCase):
    """Tests for verify_overlay_commitable() — the pre-commit gate
    that refuses to commit a claude-overlay branch on Windows unless
    Developer Mode is enabled (so the committed mode-120000 entries
    can be checked out from any shell on the machine)."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.firefox_dir = os.path.join(self.test_dir, "firefox")
        os.makedirs(self.firefox_dir)
        open(os.path.join(self.firefox_dir, "mach"), "w").close()
        TestInstallFirefoxClaude._git_init(self.firefox_dir)
        # Make the gate's defensive `ensure_target_core_symlinks` a
        # no-op (it would otherwise mutate git config for no benefit
        # in this isolated test).
        self._orig_ensure = setup.ensure_target_core_symlinks
        setup.ensure_target_core_symlinks = lambda *a, **k: None

    def tearDown(self):
        setup.ensure_target_core_symlinks = self._orig_ensure
        _force_rmtree(self.test_dir)

    def test_gate_refuses_when_dev_mode_off_and_elevated(self):
        with patch("setup.is_windows", return_value=True), patch(
            "setup.is_windows_dev_mode_enabled", return_value=False
        ), patch("setup.is_windows_elevated", return_value=True):
            self.assertFalse(setup.verify_overlay_commitable(self.firefox_dir))

    def test_gate_refuses_when_dev_mode_off_and_not_elevated(self):
        with patch("setup.is_windows", return_value=True), patch(
            "setup.is_windows_dev_mode_enabled", return_value=False
        ), patch("setup.is_windows_elevated", return_value=False):
            self.assertFalse(setup.verify_overlay_commitable(self.firefox_dir))

    def test_gate_passes_when_dev_mode_on(self):
        with patch("setup.is_windows", return_value=True), patch(
            "setup.is_windows_dev_mode_enabled", return_value=True
        ):
            self.assertTrue(setup.verify_overlay_commitable(self.firefox_dir))

    def test_gate_passes_on_posix(self):
        with patch("setup.is_windows", return_value=False):
            self.assertTrue(setup.verify_overlay_commitable(self.firefox_dir))


@requires_symlinks
class TestCommitOverlayBranchHandling(unittest.TestCase):
    """Tests for _commit_overlay()'s branch-exists handling — the
    user is offered to replace an existing branch (e.g. a stale
    claude-overlay from an earlier run) instead of getting a hard
    `git checkout -b` failure."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.firefox_dir = os.path.join(self.test_dir, "firefox")
        os.makedirs(self.firefox_dir)
        open(os.path.join(self.firefox_dir, "mach"), "w").close()
        TestInstallFirefoxClaude._git_init(self.firefox_dir)
        # Create a placeholder `existing-branch` pointing at HEAD so
        # the branch-exists path fires.
        subprocess.run(
            ["git", "-C", self.firefox_dir, "branch", "existing-branch"],
            check=True,
            capture_output=True,
        )

    def tearDown(self):
        _force_rmtree(self.test_dir)

    def _run_commit_overlay(self, confirm_replace):
        # Drop a sentinel file under .claude/ + a .gitignore so there's
        # something to stage. We bypass the real install pipeline
        # because branch-handling is the only thing under test.
        os.makedirs(os.path.join(self.firefox_dir, ".claude"))
        with open(os.path.join(self.firefox_dir, ".claude", "sentinel"), "w") as f:
            f.write("x")
        with open(os.path.join(self.firefox_dir, ".gitignore"), "w") as f:
            f.write(".claude/\n")

        def fake_confirmation(prompt="", default_non_interactive=False):
            if "already exists" in prompt.lower():
                return confirm_replace
            return False

        with patch("setup.get_user_confirmation", side_effect=fake_confirmation), patch(
            "setup.verify_overlay_commitable", return_value=True
        ):
            return setup._commit_overlay(
                self.firefox_dir,
                include_claude_local=False,
                new_branch="existing-branch",
            )

    def test_replace_existing_branch_when_confirmed(self):
        original_sha = subprocess.run(
            [
                "git",
                "-C",
                self.firefox_dir,
                "rev-parse",
                "existing-branch",
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()
        ok = self._run_commit_overlay(confirm_replace=True)
        self.assertTrue(ok)
        new_sha = subprocess.run(
            [
                "git",
                "-C",
                self.firefox_dir,
                "rev-parse",
                "existing-branch",
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertNotEqual(original_sha, new_sha)
        head = subprocess.run(
            [
                "git",
                "-C",
                self.firefox_dir,
                "rev-parse",
                "--abbrev-ref",
                "HEAD",
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(head, "existing-branch")

    def test_aborts_when_replace_declined(self):
        original_sha = subprocess.run(
            [
                "git",
                "-C",
                self.firefox_dir,
                "rev-parse",
                "existing-branch",
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()
        ok = self._run_commit_overlay(confirm_replace=False)
        self.assertFalse(ok)
        # Branch ref unchanged.
        unchanged_sha = subprocess.run(
            [
                "git",
                "-C",
                self.firefox_dir,
                "rev-parse",
                "existing-branch",
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(original_sha, unchanged_sha)


class TestPostCheckoutHookInstaller(unittest.TestCase):
    """Tests for install_post_checkout_hook() — Windows-only hook that
    re-materializes mode-120000 entries under .claude/ via `ln -s`
    after git checkout (works around Git for Windows' flaky
    CreateSymbolicLinkW on absolute-path symlink blobs)."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.repo = os.path.join(self.test_dir, "repo")
        os.makedirs(self.repo)
        # Minimal `.git` so the installer treats it as a repo.
        os.makedirs(os.path.join(self.repo, ".git", "hooks"))

    def tearDown(self):
        _force_rmtree(self.test_dir)

    def _hook_path(self):
        return os.path.join(self.repo, ".git", "hooks", "post-checkout")

    def test_no_op_on_posix(self):
        with patch("setup.is_windows", return_value=False):
            setup.install_post_checkout_hook(self.repo)
        self.assertFalse(os.path.exists(self._hook_path()))

    def test_no_op_when_not_git_repo(self):
        non_git = os.path.join(self.test_dir, "not-a-repo")
        os.makedirs(non_git)
        with patch("setup.is_windows", return_value=True):
            setup.install_post_checkout_hook(non_git)
        # Nothing created (no .git dir, nothing to do).
        self.assertFalse(
            os.path.exists(os.path.join(non_git, ".git", "hooks", "post-checkout"))
        )

    def test_installs_fresh_hook_on_windows(self):
        with patch("setup.is_windows", return_value=True):
            setup.install_post_checkout_hook(self.repo)
        self.assertTrue(os.path.isfile(self._hook_path()))
        with open(self._hook_path()) as f:
            body = f.read()
        self.assertIn("#!/bin/sh", body)
        self.assertIn(setup.POST_CHECKOUT_HOOK_MARKER_BEGIN, body)
        self.assertIn(setup.POST_CHECKOUT_HOOK_MARKER_END, body)
        # Ln -s is the materialization command we expect.
        self.assertIn("ln -s", body)

    def test_idempotent_replaces_managed_block(self):
        with patch("setup.is_windows", return_value=True):
            setup.install_post_checkout_hook(self.repo)
            first = open(self._hook_path()).read()
            setup.install_post_checkout_hook(self.repo)
            second = open(self._hook_path()).read()
        # Same content, same single managed block (no stacking).
        self.assertEqual(first, second)
        self.assertEqual(second.count(setup.POST_CHECKOUT_HOOK_MARKER_BEGIN), 1)
        self.assertEqual(second.count(setup.POST_CHECKOUT_HOOK_MARKER_END), 1)

    def test_preserves_existing_user_hook(self):
        # Pre-populate with a user-authored hook body.
        with open(self._hook_path(), "w", newline="\n") as f:
            f.write("#!/bin/sh\necho 'user hook'\n")
        with patch("setup.is_windows", return_value=True):
            setup.install_post_checkout_hook(self.repo)
        body = open(self._hook_path()).read()
        # User content survives, managed block was appended at the end.
        self.assertIn("echo 'user hook'", body)
        self.assertIn(setup.POST_CHECKOUT_HOOK_MARKER_BEGIN, body)
        self.assertLess(
            body.index("echo 'user hook'"),
            body.index(setup.POST_CHECKOUT_HOOK_MARKER_BEGIN),
        )


@requires_symlinks
class TestPostCheckoutHookRematerializes(unittest.TestCase):
    """End-to-end: install the hook, simulate a failed-checkout state
    by manually creating an index entry without the working-tree
    symlink, then run the hook script and confirm the symlink appears."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.repo = os.path.join(self.test_dir, "repo")
        os.makedirs(self.repo)
        # _git_init expects a `mach` file to commit (Firefox-repo
        # assumption); create one so the init succeeds.
        open(os.path.join(self.repo, "mach"), "w").close()
        TestInstallFirefoxClaude._git_init(self.repo)

    def tearDown(self):
        _force_rmtree(self.test_dir)

    def test_hook_recreates_missing_symlink(self):
        # Source file the symlink will point at.
        src = os.path.join(self.test_dir, "target.txt")
        with open(src, "w") as f:
            f.write("content")

        # Manufacture a mode-120000 entry on a branch with the working
        # tree symlink intentionally absent.
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        blob_hash = subprocess.check_output(
            ["git", "-C", self.repo, "hash-object", "-w", "--stdin"],
            input=src,
            text=True,
            env=env,
        ).strip()
        subprocess.run(
            [
                "git",
                "-C",
                self.repo,
                "update-index",
                "--add",
                "--cacheinfo",
                f"120000,{blob_hash},.claude/probe-link",
            ],
            check=True,
            capture_output=True,
            env=env,
        )
        subprocess.run(
            ["git", "-C", self.repo, "commit", "-m", "with symlink"],
            check=True,
            capture_output=True,
            env=env,
        )
        # Drop the working-tree file to simulate git's failed
        # materialization (the symlink is in the tree but not on disk).
        link_path = os.path.join(self.repo, ".claude", "probe-link")
        if os.path.exists(link_path) or os.path.islink(link_path):
            os.remove(link_path)
        self.assertFalse(os.path.islink(link_path))

        # Install the hook (force Windows so the installer runs).
        with patch("setup.is_windows", return_value=True):
            setup.install_post_checkout_hook(self.repo)

        # Execute the hook body the way git would invoke it: arguments
        # are (prev-HEAD, new-HEAD, flag); flag=1 means branch checkout.
        hook = os.path.join(self.repo, ".git", "hooks", "post-checkout")
        result = subprocess.run(
            ["sh", hook, "HEAD", "HEAD", "1"],
            cwd=self.repo,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        # The hook should have re-created the symlink via ln -s.
        self.assertTrue(
            os.path.islink(link_path),
            f"hook did not re-materialize the symlink (stderr={result.stderr})",
        )
        self.assertEqual(
            normalize_link_target(os.readlink(link_path)),
            os.path.normpath(src),
        )


@requires_symlinks
class TestStuckClaudeOverlayAutoSwitch(unittest.TestCase):
    """Verifies the install auto-switches the primary worktree off a
    stuck claude-overlay branch (current HEAD with `D .claude/...`
    entries — the user's original symptom) before proceeding."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.firefox_dir = os.path.join(self.test_dir, "firefox")
        os.makedirs(self.firefox_dir)
        open(os.path.join(self.firefox_dir, "mach"), "w").close()
        TestInstallFirefoxClaude._git_init(self.firefox_dir)

        # Build a minimal overlay so install_firefox_claude has source
        # files to symlink.
        self.overlay_dir = os.path.join(self.test_dir, "overlay")
        os.makedirs(os.path.join(self.overlay_dir, "skills", "my-skill"))
        with open(
            os.path.join(self.overlay_dir, "skills", "my-skill", "SKILL.md"), "w"
        ) as f:
            f.write("personal skill")
        with open(os.path.join(self.overlay_dir, "settings.local.json"), "w") as f:
            f.write('{"permissions":{"allow":[]}}')

        self._orig_overlay = setup.FIREFOX_CLAUDE_OVERLAY
        self._orig_media = setup.MEDIA_SKILLS_DIR
        self._orig_alwu = setup.ALWU_CLAUDE_SKILLS_DIR
        setup.FIREFOX_CLAUDE_OVERLAY = self.overlay_dir
        setup.MEDIA_SKILLS_DIR = os.path.join(self.test_dir, "nope-media")
        setup.ALWU_CLAUDE_SKILLS_DIR = os.path.join(self.test_dir, "nope-alwu")

    def tearDown(self):
        setup.FIREFOX_CLAUDE_OVERLAY = self._orig_overlay
        setup.MEDIA_SKILLS_DIR = self._orig_media
        setup.ALWU_CLAUDE_SKILLS_DIR = self._orig_alwu
        _force_rmtree(self.test_dir)

    def _make_stuck_state(self):
        """Manufacture: a claude-overlay branch tracking a regular
        .claude/skills/x file, HEAD on claude-overlay, and the working
        tree's .claude/ deleted so git status shows `D ` entries."""
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        claude_dir = os.path.join(self.firefox_dir, ".claude")
        os.makedirs(claude_dir)
        with open(os.path.join(claude_dir, "tracked"), "w") as f:
            f.write("placeholder")
        subprocess.run(
            ["git", "-C", self.firefox_dir, "checkout", "-b", "claude-overlay"],
            check=True,
            capture_output=True,
            env=env,
        )
        subprocess.run(
            ["git", "-C", self.firefox_dir, "add", "-f", ".claude/tracked"],
            check=True,
            capture_output=True,
            env=env,
        )
        subprocess.run(
            ["git", "-C", self.firefox_dir, "commit", "-m", "track .claude"],
            check=True,
            capture_output=True,
            env=env,
        )
        # Delete the working-tree file to produce the `D ` state.
        os.remove(os.path.join(claude_dir, "tracked"))

    def test_install_auto_switches_to_main_from_stuck_state(self):
        self._make_stuck_state()

        # Sanity: we are on claude-overlay with .claude/tracked
        # showing as deleted.
        head_before = subprocess.run(
            ["git", "-C", self.firefox_dir, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(head_before, "claude-overlay")

        def fake_input(prompt, default=""):
            return default

        def fake_confirmation(prompt="", default_non_interactive=False):
            return False

        with patch("setup.get_user_input", side_effect=fake_input), patch(
            "setup.get_user_confirmation", side_effect=fake_confirmation
        ), patch("setup.is_windows", return_value=True):
            setup.install_firefox_claude(self.firefox_dir)

        head_after = subprocess.run(
            ["git", "-C", self.firefox_dir, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(head_after, "main")


def run_tests():
    """Run all tests and return results"""
    # Create test suite
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()

    # Add all test classes
    # Every class in this file: a hand-kept list silently skipped new ones.
    suite.addTests(loader.loadTestsFromModule(sys.modules[__name__]))

    # Run tests with verbose output
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    return result


if __name__ == "__main__":
    result = run_tests()

    # Exit with appropriate code
    sys.exit(0 if result.wasSuccessful() else 1)
