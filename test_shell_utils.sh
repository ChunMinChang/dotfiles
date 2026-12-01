#!/bin/bash
# Test suite for shell utilities

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
BLUE='\033[0;34m'
NC='\033[0m'

TESTS_RUN=0
TESTS_PASSED=0
TESTS_FAILED=0
declare -a FAILED_TESTS

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Source utilities
source "$SCRIPT_DIR/utils.sh" || exit 1
source "$SCRIPT_DIR/git/utils.sh" || exit 1

test_pass() {
    echo -e "${GREEN}✓${NC}"
    TESTS_PASSED=$((TESTS_PASSED + 1))
}

test_fail() {
    echo -e "${RED}✗ $1${NC}"
    TESTS_FAILED=$((TESTS_FAILED + 1))
    FAILED_TESTS+=("$1")
}

echo -e "${BLUE}====================================\n"
echo -e "Shell Utilities Test Suite\n"
echo -e "====================================${NC}\n"

# Test CommandExists
echo -e "${YELLOW}Test Suite 1: CommandExists${NC}"
TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  CommandExists with bash: "
if CommandExists bash; then test_pass; else test_fail "bash not found"; fi

TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  CommandExists with fake command: "
if CommandExists fake_cmd_12345; then test_fail "false positive"; else test_pass; fi

# Test Print functions exist
echo -e "\n${YELLOW}Test Suite 2: Print Functions${NC}"
for func in PrintError PrintHint PrintWarning PrintTitle PrintSubTitle; do
    TESTS_RUN=$((TESTS_RUN + 1))
    echo -n "  $func exists: "
    if declare -f $func &>/dev/null; then test_pass; else test_fail "$func missing"; fi
done

# Test RecursivelyFind
echo -e "\n${YELLOW}Test Suite 3: RecursivelyFind${NC}"
TEST_DIR=$(mktemp -d)
mkdir -p "$TEST_DIR/sub"
touch "$TEST_DIR/test.txt" "$TEST_DIR/sub/test.txt" "$TEST_DIR/other.md"

TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  RecursivelyFind *.txt: "
# Run in a subshell so a failed cd cannot leak into the rest of the suite
count=$(cd "$TEST_DIR" && RecursivelyFind "*.txt" 2>/dev/null | wc -l)
if [ "$count" -eq 2 ]; then test_pass; else test_fail "expected 2, got $count"; fi

rm -rf "$TEST_DIR"

# Test Git functions exist
echo -e "\n${YELLOW}Test Suite 4: Git Utilities${NC}"
for func in GitLastCommit GitUncommit GitAddExcept CreateGitBranchForPullRequest ParseGitBranch BranchInPrompt; do
    TESTS_RUN=$((TESTS_RUN + 1))
    echo -n "  $func exists: "
    if declare -f $func &>/dev/null; then test_pass; else test_fail "$func missing"; fi
done

# Test ParseGitBranch in git repo
if git rev-parse --git-dir &>/dev/null; then
    TESTS_RUN=$((TESTS_RUN + 1))
    echo -n "  ParseGitBranch returns branch: "
    branch=$(ParseGitBranch 2>/dev/null)
    if [ -n "$branch" ]; then test_pass; else test_fail "empty branch"; fi
fi

# Test Trash and HostHTTP exist
echo -e "\n${YELLOW}Test Suite 5: Other Utilities${NC}"
for func in Trash HostHTTP; do
    TESTS_RUN=$((TESTS_RUN + 1))
    echo -n "  $func exists: "
    if declare -f $func &>/dev/null; then test_pass; else test_fail "$func missing"; fi
done

# Syntax checks
echo -e "\n${YELLOW}Test Suite 6: Syntax Validation${NC}"
TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  utils.sh syntax: "
if bash -n "$SCRIPT_DIR/utils.sh" 2>/dev/null; then test_pass; else test_fail "syntax error"; fi

TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  git/utils.sh syntax: "
if bash -n "$SCRIPT_DIR/git/utils.sh" 2>/dev/null; then test_pass; else test_fail "syntax error"; fi

TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  dot.bashrc syntax: "
if bash -n "$SCRIPT_DIR/dot.bashrc" 2>/dev/null; then test_pass; else test_fail "syntax error"; fi

# These files are sourced by both bash and zsh, so bash-only constructs break
# interactive zsh sessions at runtime (not at parse time, so bash -n misses them).
SOURCED_FILES=(
    "$SCRIPT_DIR/utils.sh"
    "$SCRIPT_DIR/git/utils.sh"
    "$SCRIPT_DIR/dot.bashrc"
    "$SCRIPT_DIR/mozilla/firefox/alias.sh"
    "$SCRIPT_DIR/mozilla/firefox/tools.sh"
)

# zsh's `[` builtin rejects `==`, so single-bracket tests must use `=`
TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  no '[ x == y ]' in sourced files (zsh-incompatible): "
if grep -nE '(^|[^[])\[ [^]]*==' "${SOURCED_FILES[@]}" >/dev/null 2>&1; then
    test_fail "use '=' or '[[ ]]' instead of '[ x == y ]'"
else
    test_pass
fi

# In zsh, `read -p` means "read from the coprocess" and errors with
# "no coprocess"; use the Confirm helper (or printf + read -r) instead
TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  no 'read -p' in sourced files (zsh-incompatible): "
if grep -nE '\bread\b[^|]*-p ' "${SOURCED_FILES[@]}" >/dev/null 2>&1; then
    test_fail "use Confirm or 'printf + read -r' instead of 'read -p'"
else
    test_pass
fi

# Functional check under zsh, which is the interactive shell on macOS
if command -v zsh >/dev/null 2>&1; then
    TESTS_RUN=$((TESTS_RUN + 1))
    echo -n "  sourced files load cleanly under zsh: "
    zsh_errs=$(zsh -c "source '$SCRIPT_DIR/utils.sh'; source '$SCRIPT_DIR/git/utils.sh'" 2>&1)
    if [ -z "$zsh_errs" ]; then test_pass; else test_fail "zsh errors: $zsh_errs"; fi

    TESTS_RUN=$((TESTS_RUN + 1))
    echo -n "  Confirm accepts 'y' under zsh: "
    if [ "$(echo y | zsh -c "source '$SCRIPT_DIR/utils.sh'; Confirm x >/dev/null && echo ok" 2>&1)" = "ok" ]; then
        test_pass
    else
        test_fail "Confirm did not accept 'y' under zsh"
    fi

    TESTS_RUN=$((TESTS_RUN + 1))
    echo -n "  Confirm rejects 'n' under zsh: "
    if [ "$(echo n | zsh -c "source '$SCRIPT_DIR/utils.sh'; Confirm x >/dev/null || echo ok" 2>&1)" = "ok" ]; then
        test_pass
    else
        test_fail "Confirm did not reject 'n' under zsh"
    fi
fi

# PLATFORM normalization (set by dot.bashrc)
echo -e "\n${YELLOW}Test Suite 7: Platform Detection${NC}"
TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  dot.bashrc sets PLATFORM to a known value: "
detected_platform=$(bash -c "source '$SCRIPT_DIR/dot.bashrc' >/dev/null 2>&1; echo \$PLATFORM")
case "$detected_platform" in
  windows|darwin|linux) test_pass ;;
  *) test_fail "PLATFORM='$detected_platform' (expected windows/darwin/linux)" ;;
esac

echo -e "\n${YELLOW}Test Suite 8: Bootstrap Node PATH${NC}"
# We borrow ./mach bootstrap's Node read-only. It must be APPENDED so a real
# Node install always outranks the version bootstrap happens to pin, and it
# must be existence-gated so non-bootstrap machines are unaffected.
TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  dot.bashrc appends (not prepends) bootstrap's node dir: "
# shellcheck disable=SC2016  # literal pattern: the $ must not expand
if grep -qE 'export PATH="\$PATH:\$_mozbuild_node_dir"' "$SCRIPT_DIR/dot.bashrc"; then
    test_pass
else
    test_fail "bootstrap node dir must be appended: PATH=\$PATH:<dir>"
fi

TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  bootstrap node dir is existence-gated: "
# shellcheck disable=SC2016  # literal pattern: the $ must not expand
if grep -qE '\[ -d "\$_mozbuild_node_dir" \]' "$SCRIPT_DIR/dot.bashrc"; then
    test_pass
else
    test_fail "guard the PATH entry with [ -d ... ]"
fi

TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  MOZBUILD_STATE_PATH is honored: "
# shellcheck disable=SC2016  # literal pattern: the $ must not expand
if grep -q 'MOZBUILD_STATE_PATH:-\$HOME/.mozbuild' "$SCRIPT_DIR/dot.bashrc"; then
    test_pass
else
    test_fail "resolve the state dir via \${MOZBUILD_STATE_PATH:-\$HOME/.mozbuild}"
fi

# npm must never be spawned as a bare "npm": on Windows it ships as npm.cmd
# and CreateProcess cannot run the extensionless shell script, so
# subprocess.run(["npm", ...]) raises FileNotFoundError even though
# `where npm` finds it. All call sites go through _npm_executable().
TESTS_RUN=$((TESTS_RUN + 1))
echo -n "  setup.py spawns npm via _npm_executable(), never bare \"npm\": "
if grep -nE '\[\s*"npm"' "$SCRIPT_DIR/setup.py" >/dev/null 2>&1; then
    test_fail "use _npm_executable() as argv[0] (bare \"npm\" fails on Windows)"
else
    test_pass
fi

# Bootstrap CLI tools in <state dir>/<tool>/ are put on PATH, only if present
# and not already reachable, in both bash and zsh.
fake_state=$(mktemp -d)
mkdir -p "$fake_state/searchfox-cli" "$fake_state/stmo-cli"
printf '#!/bin/sh\n' > "$fake_state/searchfox-cli/searchfox-cli"
chmod +x "$fake_state/searchfox-cli/searchfox-cli"
# stmo-cli: directory exists but binary is not executable -> must be ignored
: > "$fake_state/stmo-cli/stmo-cli"
for sh_bin in bash zsh; do
    command -v "$sh_bin" >/dev/null 2>&1 || continue
    TESTS_RUN=$((TESTS_RUN + 1))
    echo -n "  tools.sh adds existing bootstrap tool dirs to PATH ($sh_bin): "
    # Clean PATH so tools already installed on this machine don't leak in.
    sh_path=$(command -v "$sh_bin")
    out=$(PATH=/usr/bin:/bin MOZBUILD_STATE_PATH="$fake_state" DOTFILES="$SCRIPT_DIR" "$sh_path" -f -c \
        "source '$SCRIPT_DIR/mozilla/firefox/tools.sh'; echo \"\$PATH\"; command -v searchfox-cli" 2>&1)
    if echo "$out" | head -1 | grep -qF "$fake_state/searchfox-cli" \
        && ! echo "$out" | head -1 | grep -qF "$fake_state/stmo-cli" \
        && echo "$out" | tail -1 | grep -qF "$fake_state/searchfox-cli/searchfox-cli"; then
        test_pass
    else
        test_fail "unexpected: $out"
    fi
done
rm -rf "$fake_state"

# Summary
echo -e "\n${BLUE}====================================\nTest Summary\n====================================${NC}\n"
echo "Tests run:    $TESTS_RUN"
echo -e "Tests passed: ${GREEN}$TESTS_PASSED${NC}"
echo -e "Tests failed: ${RED}$TESTS_FAILED${NC}\n"

if [ $TESTS_FAILED -eq 0 ]; then
    echo -e "${GREEN}✓ All tests passed!${NC}"
    exit 0
else
    echo -e "${RED}✗ Failed tests:${NC}"
    for test in "${FAILED_TESTS[@]}"; do
        echo -e "  ${RED}- $test${NC}"
    done
    exit 1
fi
