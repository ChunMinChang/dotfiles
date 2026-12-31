# Security Hooks (Claude Code and Codex)

One hook script, `agent-hooks/security-read-blocker.py`, keeps Claude Code
and Codex from reading credentials such as SSH keys, cloud credentials,
API tokens and password stores, in every project. Each agent runs it
before a tool call: exit code 2 blocks the call, exit code 0 allows it.

- [Part 1: Claude Code](#part-1-claude-code)
- [Part 2: Codex](#part-2-codex)
- [Shared reference](#shared-reference): what is blocked, how the script
  decides, logs, overrides, customizing, testing

|                 | Claude Code                                | Codex                                                    |
| --------------- | ------------------------------------------ | -------------------------------------------------------- |
| Install         | `--claude-security`                        | `--codex-security`                                       |
| Registered in   | `~/.claude/settings.json`                  | `$CODEX_HOME/hooks.json`                                 |
| Checks          | Read, Grep, Glob (paths); Bash (commands)  | Bash (commands) only                                     |
| Active after    | installing; check with `/hooks`            | approving it once in `/hooks`, then restarting Codex     |
| Log             | `~/.claude/security-blocks.log`            | `$CODEX_HOME/security-blocks.log`                        |
| View log        | `--show-claude-security-log`               | `--show-codex-security-log`                              |
| Remove          | `--remove-claude-security`                 | `--remove-codex-security`                                |

`python setup.py --all` installs both. `$CODEX_HOME` defaults to
`~/.codex`.

---

## Part 1: Claude Code

### Install

```bash
python setup.py --claude-security            # Install (also part of --all)
python setup.py --claude-security --dry-run  # Preview
```

The installer:

1. Backs up `~/.claude/settings.json` to
   `~/.claude/settings.json.backup-claude-security`.
2. Merges a `PreToolUse` entry into `~/.claude/settings.json` whose
   `command` points directly at
   `<repo>/agent-hooks/security-read-blocker.py`. No copy is deployed.
   Re-running it replaces the entry instead of adding a second one.
3. Removes the entry that earlier versions put in `~/.claude.json`, after
   backing that file up the same way. Claude Code does not read hooks from
   `~/.claude.json`, so **those installs never blocked anything**: re-run
   the installer on every machine.
4. If an earlier install left `~/.dotfiles-claude-hooks/`, moves its log
   to `~/.claude/security-blocks.log` and removes the directory.

If `$CLAUDE_CONFIG_DIR` is set, `settings.json` is read from there instead
of `~/.claude`.

Claude Code normally picks up the change in running sessions. Run `/hooks`
in it to check, and restart it if the hook is not listed.

### What it checks

Claude Code calls the hook before Read, Grep, Glob and Bash, with a
payload such as:

```json
{
  "tool_name": "Read",
  "tool_input": {"file_path": "/home/user/.ssh/id_rsa"},
  "session_id": "...",
  "cwd": "..."
}
```

- **Read, Grep, Glob:** the path gets the full path check: safe paths,
  the whitelist, `.env` contents, then the sensitive patterns. Grep is
  also blocked on a directory with a protected file below it.
- **Bash:** the command is checked for sensitive paths, and for
  recursive searches above a protected file.

See [How the script decides](#how-the-script-decides).

### Configuration

The entry in `~/.claude/settings.json`:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Read|Bash|Grep|Glob",
        "hooks": [
          {
            "type": "command",
            "command": "/home/user/dotfiles/agent-hooks/security-read-blocker.py",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

On Windows the command is `python "<repo>/agent-hooks/security-read-blocker.py"`
with forward slashes, because Claude Code runs it through Git Bash there.

### Inspect and remove

```bash
python setup.py --show-claude-hooks                  # All hooks in ~/.claude/settings.json
python setup.py --show-claude-security-log           # Last 20 blocks
python setup.py --remove-claude-security             # Remove (backup: settings.json.backup-before-removal)
python setup.py --remove-claude-security --dry-run   # Preview
```

### Troubleshooting

**Not blocking:**

1. `python setup.py --show-claude-hooks` should list the hook with
   source `DOTFILES (security)`, and so should `/hooks` in Claude Code. A
   warning about `~/.claude.json` means the install predates the fix
   above: re-run `python setup.py --claude-security`.
2. The script should be executable on Linux and macOS:
   `ls -l <repo>/agent-hooks/security-read-blocker.py`.
3. Check that `~/.claude/settings.json` does not set `disableAllHooks`.
4. Restart Claude Code, then ask it to run `echo .arcrc`. The hook blocks
   that harmless command because it names a protected file.
5. Test the script directly:

   ```bash
   echo '{"tool_name":"Read","tool_input":{"file_path":"~/.ssh/id_rsa"}}' | \
     <repo>/agent-hooks/security-read-blocker.py
   echo $?  # 2 = blocked
   ```

**Not running:**

1. Check the hook's path in `--show-claude-hooks`. Installs from before
   the script moved point at `<repo>/claude/security-read-blocker.py`,
   which no longer exists, so nothing is checked. Re-run
   `python setup.py --claude-security`.
2. Check that the settings parse: `python -m json.tool ~/.claude/settings.json`.
3. Look for hook errors in Claude Code's output.
4. The timeout is 5 seconds; raise it in `~/.claude/settings.json` if needed.

**Blocking too much:** see what was blocked with
`--show-claude-security-log`, then use the
[whitelist](#overrides) or [adjust the patterns](#customizing).

---

## Part 2: Codex

### Install

```bash
python setup.py --codex-security             # Install (also part of --all)
python setup.py --codex-security --dry-run   # Preview
```

The installer:

1. Skips the step if `$CODEX_HOME` does not exist. Codex creates it on
   its first run, so run Codex once, then re-run `--codex-security`.
2. Backs up an existing `hooks.json` to `hooks.json.backup-codex-security`.
3. Merges a `PreToolUse` entry into `$CODEX_HOME/hooks.json` that runs
   `<repo>/agent-hooks/security-read-blocker.py --codex`. Re-running it
   replaces the entry where it stands.
4. Reports whether Codex has approved the hook, and adds a reminder to
   the end-of-run summary if not.

### Approve the hook in Codex

Codex does not run a hook from `hooks.json` until you approve it, so
until then **it blocks nothing**. To approve it:

1. Start `codex`.
2. Run `/hooks`.
3. Trust the `PreToolUse` entry from `hooks.json`.

Codex records the approval in `$CODEX_HOME/config.toml` as a hash of the
hook's command, matcher and timeout, keyed by the entry's position in
`hooks.json`. As a result:

- Editing the script does not need re-approval.
- Changing the command does, for example after moving the dotfiles
  checkout.
- Re-running the installer keeps the entry at the same position, so the
  approval stays valid.

To check whether the approval is on record, re-run
`python setup.py --codex-security`.

### What it checks

Codex has no Read, Grep or Glob tools. It reads files through shell
commands, and it sends every shell command to `PreToolUse` as `Bash`,
in the same shape Claude Code uses:

```json
{
  "tool_name": "Bash",
  "tool_input": {"command": "cat ~/.ssh/id_ed25519"},
  "session_id": "...",
  "cwd": "...",
  "turn_id": "...",
  "model": "..."
}
```

So in Codex, every check is a check of a command. Three things to know:

- `.env` files are not inspected: `cat .env` is allowed whatever the
  file contains.
- `DOTFILES_CLAUDE_SECURITY_WHITELIST` and `SAFE_PATTERNS` do not allow
  a command that spells out a sensitive path. To get past that block, use
  `DOTFILES_CLAUDE_SECURITY_DISABLED`.
- A command that reaches a file without naming it is allowed (see
  [How the script decides](#how-the-script-decides)).

`--codex` changes only where blocks are logged
(`$CODEX_HOME/security-blocks.log`) and the agent named in the message.

### Configuration

The entry in `$CODEX_HOME/hooks.json`:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "/home/user/dotfiles/agent-hooks/security-read-blocker.py --codex",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

On Windows the command is `python "<repo>\agent-hooks\security-read-blocker.py" --codex`,
because Codex runs hook commands through `cmd.exe` there.

### Inspect and remove

```bash
python setup.py --show-codex-security-log            # Last 20 blocks
python setup.py --remove-codex-security              # Remove (backup: hooks.json.backup-before-removal)
python setup.py --remove-codex-security --dry-run    # Preview
```

`--remove-codex-security` deletes `hooks.json` if nothing else is left
in it. To list hooks and their approval state, run `/hooks` in `codex`.

### Troubleshooting

**Not blocking:**

1. Re-run `python setup.py --codex-security`. It says whether the hook
   is approved; if not, approve it in `/hooks`. This also repairs
   installs from before the script moved out of `claude/`, which point
   at a path that no longer exists (and need approving again).
2. Check that `$CODEX_HOME/hooks.json` contains the entry.
3. Check that hooks are not turned off: `[features]` `hooks = false` in
   `$CODEX_HOME/config.toml` disables all hooks.
4. Restart Codex.
5. Test the script directly:

   ```bash
   echo '{"tool_name":"Bash","tool_input":{"command":"cat ~/.ssh/id_rsa"}}' | \
     <repo>/agent-hooks/security-read-blocker.py --codex
   echo $?  # 2 = blocked
   ```

**Blocking too much:** see what was blocked with
`--show-codex-security-log`, then [adjust the patterns](#customizing) or
use `DOTFILES_CLAUDE_SECURITY_DISABLED` for the session.

---

## Shared reference

### What is blocked

The `SENSITIVE_PATTERNS` list in the script:

- **SSH and GPG:** `~/.ssh/id_*`, `~/.ssh/*.pem`, `~/.ssh/*_rsa`,
  `*_ed25519`, `*_ecdsa`, `*_dsa`; everything in `~/.gnupg/`
- **Mozilla:** `~/.arcrc` (moz-phab's Phabricator API token; under
  `~/AppData/Roaming` on Windows), `~/.hgrc`,
  `~/.moz-phab-config`, `pernosco-submit` scripts
- **Cloud:** `~/.aws/credentials`, `~/.aws/config`, `~/.gcp/*.json`,
  `~/.azure/credentials`, `~/.config/gcloud/*credential*`
- **Git and API tokens:** `.git-credentials` anywhere,
  `~/.config/git/credentials`, `~/.config/gh/hosts.yml`, Git Credential
  Manager on Windows, `~/.netrc`, `~/.npmrc`, `~/.pypirc`,
  `~/.cargo/credentials*`
- **The agents' own logins:** `~/.claude/.credentials.json`,
  `~/.codex/auth.json`
- **Password stores and browsers:** `~/.password-store/`,
  `~/.local/share/keyrings/`, macOS
  `~/Library/Keychains/`, `~/.config/1Password/`, Windows Credentials,
  Firefox `key*.db` and `logins.json` (Linux and Windows profile paths),
  and any `Cookies`, `Login Data` or `Web Data` file
- **Containers:** `~/.docker/config.json`, `~/.kube/config`
- **System:** `/etc/shadow`

The path check (Claude Code's Read, Grep and Glob) also blocks `.env`
and `.env.*` files whose contents include a keyword such as `API_KEY`,
`SECRET`, `TOKEN`, `PASSWORD`, `PRIVATE_KEY`, `CREDENTIAL` or
`BUGZILLA_API_KEY` (the full list is `SENSITIVE_KEYWORDS`).

Everything else is allowed: source code, ordinary config files,
`.gitconfig`, and `.env` files without those keywords. `~/.mozbuild/` is
always allowed by the path check (`SAFE_PATTERNS`).

### How the script decides

**A path** (Claude Code's Read, Grep, Glob) goes through these steps in
order, stopping at the first that applies:

1. Matches `SAFE_PATTERNS`: allow.
2. Listed in `DOTFILES_CLAUDE_SECURITY_WHITELIST`: allow.
3. A `.env` or `.env.*` file: block if it contains a keyword, else allow.
4. Matches `SENSITIVE_PATTERNS`: block.
5. Grep only: a protected file exists below the directory: block. Glob
   is not, because it only lists names.

Patterns are `fnmatch` globs, and `~` is expanded to your home directory.

**A command** (Bash, in both agents) is blocked if any of these applies:

1. Its text contains a sensitive pattern without the `~/`, such as
   `.aws/credentials`. A `*` in the pattern matches within one shell
   word. This also blocks a harmless command that mentions a path such
   as `.npmrc`.
2. One of its words, resolved like the shell would, is a protected file
   that exists: `cat ~/.config/gh/*`, or `cd ~/.ssh && cat id_rsa`.
3. It is a recursive search (`grep -r`, `rg`, `ag`, `ack`) of a directory
   with a protected file below it, such as `grep -r token ~/.config`.

The directory checks (step 5 for paths, step 3 for commands) look for
files that exist and are readable, so a search is blocked only where it
could leak something; the message names the file. Patterns that start
with `*/`, such as `*/pernosco-submit`, are looked up only directly in
the searched directory, and `.env` files are not looked up at all.

### Logs and messages

Each block appends one JSON line to the agent's log:

```json
{"timestamp": "2026-12-15T08:42:59.535690", "tool_name": "Bash", "file_path": "cat ~/.ssh/id_ed25519", "reason": "Bash command accessing sensitive file", "session_id": "...", "cwd": "/home/user/project"}
```

For Bash, `file_path` holds the command. `reason` is one of:

- `Contains sensitive credentials or keys`
- `Contains sensitive environment variables`
- `Bash command accessing sensitive file`
- `<word> refers to sensitive file <path>`
- `Search would read sensitive file <path>; search a narrower path`

The agent sees the reason on stderr:

```
============================================================
🔒 SECURITY HOOK: Blocked Codex access to sensitive file
============================================================
Time:     2026-12-15T08:42:59.535690
Tool:     Bash
File:     cat ~/.ssh/id_ed25519
Reason:   Bash command accessing sensitive file
...
To override (use with extreme caution):
  export DOTFILES_CLAUDE_SECURITY_DISABLED=true
============================================================
```

To dig through a log (use `$CODEX_HOME/security-blocks.log` for Codex):

```bash
wc -l ~/.claude/security-blocks.log                                         # Count blocks
jq -r .file_path ~/.claude/security-blocks.log | sort | uniq -c | sort -rn  # Most blocked
```

### Overrides

The hook reads these from the agent's environment, so export them before
starting `claude` or `codex`. Their names say `CLAUDE` for historical
reasons; they apply to both agents.

| Variable                                  | Effect                                                                                                    |
| ----------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| `DOTFILES_CLAUDE_SECURITY_DISABLED=true`  | Allows everything.                                                                                        |
| `DOTFILES_CLAUDE_SECURITY_WHITELIST`      | Exact paths to allow, separated by `:` (`;` on Windows). Path check only, so Claude Code's Read, Grep, Glob. |
| `DOTFILES_CLAUDE_SECURITY_LOG_DIR`        | Directory for `security-blocks.log`, instead of `~/.claude` or `$CODEX_HOME`.                             |

```bash
DOTFILES_CLAUDE_SECURITY_DISABLED=true claude   # or: ... codex
```

Only disable the hook when you trust the code you are working with, and
only for that session.

### Customizing

Edit the lists in `<repo>/agent-hooks/security-read-blocker.py`:

- `SENSITIVE_PATTERNS` to block more files, for example `"~/my-company/secrets/*"`
- `SAFE_PATTERNS` to always allow a path in the path check
- `SENSITIVE_KEYWORDS` to change what makes a `.env` file sensitive

Both agents start the script fresh for every tool call, so edits apply
to the next call. Neither agent needs reinstalling, and Codex needs no
re-approval.

### Testing

```bash
python3 test_security_hooks.py   # The script, both agents, and setup.py flags (32 tests)
python3 -m unittest test_setup.TestClaudeSecurity test_setup.TestCodexSecurity  # Installers
```

`test_security_hooks.py` covers:

- Hook script behavior (15 tests)
- Logging, including `--codex` mode (5 tests)
- setup.py integration (7 tests)
- Hook installation (2 tests): this machine's registration, and running the
  registered command through a shell
- Cross-platform compatibility (1 test)
- Documentation (2 tests)

### Security considerations

**What this protects against:**

- **Accidental exposure:** the agent reading a credential and repeating
  it in a response, a commit or a log
- **Retention:** conversations may be kept, so a secret that is never
  read never ends up there

**What this does not protect against:**

- **Malicious local code:** anything you run yourself can still read
  your files.
- **Earlier reads:** data read before the hook was installed may still
  be in conversation history.
- **Indirect reads:** a command that prints a secret without naming its
  file (`env`, a build script, `find ~ -exec cat {} +`) gets through. So
  does a tool that prints its own token: when Phabricator rejects
  moz-phab's API token, the error message contains that token, on screen
  and in `~/.mozbuild/moz-phab/moz-phab.log`.
- **Network access:** the hook does not stop requests to credential
  services.
- **Codex before approval:** an unapproved hook blocks nothing.
- **Hook failures:** if the script cannot run (for example, Python is
  missing or the 5-second timeout passes), both agents let the call go
  ahead.

**Best practices:**

1. Run `python setup.py --all` on every machine where you use either
   agent, and approve the hook in Codex's `/hooks`.
2. Check the logs now and then for unexpected blocks.
3. Add new credential files to `SENSITIVE_PATTERNS` as you create them.
4. Disable the hook only when necessary, and only for that session.

## Support

If something goes wrong:

1. Check this document.
2. Run `python3 test_security_hooks.py`.
3. Check the logs: `--show-claude-security-log` or
   `--show-codex-security-log`.
4. File an issue in the repository.

This hook is part of the dotfiles repository and uses the same license.
It narrows what an agent can read; it does not replace keeping
credentials out of plain text and rotating them.

<!-- Parts 1 and 2 mirror each other, so their subheadings repeat. -->
<!-- markdownlint-configure-file { "MD024": { "siblings_only": true } } -->
