# Claude Code Project Context

> For user-facing documentation (commands, setup, configuration),
> see [README.md](README.md). This file contains implementation
> details for Claude Code sessions working on this repo.

## Architecture

**Shell initialization flow:**

1. Platform entry: `~/.bashrc` (Linux) or
   `~/.zshrc`/`~/.bash_profile` (macOS)
2. Common init: `dot.bashrc` sets `DOTFILES`, loads
   `utils.sh`, `git/utils.sh`, platform settings
3. Optional: Mozilla tools
   (`mozilla/firefox/alias.sh`, `mozilla/firefox/tools.sh`)

**Module organization:**

- `setup.py` - Installation orchestrator
- `config.sh` - Centralized configuration
- `utils.sh` - Cross-platform utilities
- `git/config` - Git aliases (included in ~/.gitconfig)
- `git/utils.sh` - Git workflow functions
- `git/restack.py` - `git restack` (linked as `~/.local/bin/git-restack`)
- `claude/session_sync.py` - Session transcript export CLI
- `agent-hooks/security-read-blocker.py` - PreToolUse credential-read
  blocker, shared by Claude Code and Codex (`--codex`)
- `claude/CLAUDE.md.template` - Template appended to `~/.claude/CLAUDE.md`
- `mozilla/firefox/alias.sh` - Mach shortcuts
- `mozilla/firefox/tools.sh` - pernosco-submit setup
- `mozilla/firefox/machrc` - Custom mach config
- `mozilla/firefox/dot.claude/` - Firefox Claude overlay

## Key Implementation Details

**Non-destructive setup:**

- Existing files preserved: appends loaders, not overwrites
- Uses `os.path.samefile()` to detect existing symlinks
- Git config uses `include.path` mechanism

**Cross-shell portability (bash + zsh):**

- `utils.sh`, `git/utils.sh`, `dot.settings_*`, and the
  `mozilla/firefox/*.sh` helpers are *sourced* into the interactive
  shell — zsh on macOS, bash elsewhere. Bash-isms in them fail at
  **runtime**, so `bash -n` and the syntax tests do not catch them.
- Known traps, each of which shipped as a real bug:
  - `[ x == y ]` — zsh's `[` builtin rejects `==` (`= not found`).
    Use `=` or `[[ ]]`.
  - `read -p` — in zsh `-p` means *read from the coprocess*, so it
    errors with `no coprocess` and leaves the variable empty. Use the
    `Confirm` helper in `utils.sh`.
  - Single-keypress reads differ (`read -n 1` vs `read -k 1`), so
    confirmations require Enter.
  - zsh does not word-split unquoted variables, so `for f in $files`
    and `cmd=$(...)` + `xargs $cmd` behave differently. Keep commands
    in arrays and expand with `"${arr[@]}"`.
  - zsh arrays are 1-based; avoid `${arr[0]}`.
- `test_shell_utils.sh` Test Suite 6 greps for these patterns and
  runs the sourced files under zsh. Add a guard there when you find
  a new one.
- Each sourced fragment starts with `# shellcheck shell=bash` (it has
  no shebang, and shellcheck has no zsh dialect), so `shellcheck` is
  a best-effort lint only — it will not flag the traps above.

**Platform detection:**

- `dot.bashrc` normalizes `uname -s` via a case statement
  (`MINGW*|MSYS*|CYGWIN*` → `windows`, `Darwin` → `darwin`,
  `Linux` → `linux`). Loads `~/.settings_{platform}` accordingly.
- Python side: `is_windows() / is_macos() / is_linux()` and
  `get_home_dir()` helpers in `setup.py` (top of file). All HOME
  resolution goes through `get_home_dir()`; tests can still assign
  `setup.HOME_DIR` directly to mock home.
- `can_create_symlinks()` probes via trial-symlink in a temp dir;
  `ensure_symlink_capability()` is the gate for symlink-creating
  steps and prompts the user to enable Developer Mode on Windows.
  Result is cached in `_SYMLINK_CHECK_DONE` so the prompt fires
  only once per `setup.py` invocation.
- Gate **per step**, not per group. `mozilla_init()` keeps a
  `symlink_steps` set (currently just `firefox`) and consults the gate
  only for those; `tools`/`rust` (bashrc appends), `cli-tools`
  (cargo/npm) and `pernosco` (writes a plain script) need no symlinks.
  Gating the whole function up front — as it originally did — meant a
  Windows box with Developer Mode off silently lost four steps that
  never touch symlinks. `TestMozillaInitSymlinkGate` guards this.

**Skipped steps and `--mach-bootstrap`:**

- Steps whose prerequisite is absent warn, return `None` and queue a
  deduplicated reminder (`add_reminder()` / `print_warning(remind=)` /
  `link()` with a missing parent dir); `show_setup_summary()` prints
  them last. Never create a directory another tool owns (`~/.mozbuild`).
- `--mach-bootstrap [DIR]` runs `./mach bootstrap` first inside
  `mozilla_init()`; steps then run in `funcs` order, not argv order.
  `_refresh_path_after_bootstrap()` re-extends PATH because setup.py
  only did so at import, before bootstrap existed. Opt-in because it
  is interactive and slow; bootstrap is never rolled back.

**Mozilla CLI tools (`--mozilla cli-tools`):**

- Split by who owns the install. `mozilla_cli_tools_init()` installs
  only what `./mach bootstrap` does *not* provide: `bmo-to-md` (cargo)
  and `profiler-cli` (npm).
- `MACH_BOOTSTRAP_CARGO_TOOLS` mirrors `BaseBootstrapper.CARGO_TOOLS`
  in firefox's `python/mozboot/mozboot/base.py`:
  `searchfox-cli`, `socorro-cli`, `stmo-cli`, `treeherder-cli`,
  `webspec-index`. Bootstrap's `ensure_cargo_tools()` unpacks a
  per-tool *prebuilt* toolchain artifact (win32/win64, macOS
  x86_64/aarch64, linux64/aarch64 all exist) and copies the binary
  into `~/.cargo/bin`. Gated behind
  `check_agentic_tools()`'s "Will you be using agentic coding tools to
  work on Firefox?" prompt, and skipped entirely under
  `--no-interactive`.
- `mach_bootstrap_cli_tools_init()` therefore *recommends* bootstrap
  rather than duplicating it, and only offers `cargo install` as a
  per-tool opt-in fallback (default No) for people with no checkout.
  Upstream builds all five from crates.io, so the fallback matches.
- Beware two false equivalences: bootstrap's `profiler-node-tools`
  artifact is the Firefox Profiler's bundled node-tools `.js` files,
  **not** a `profiler-cli` executable; and `bmo-to-md` has no
  toolchain definition upstream at all. Both stay ours.
- Some bootstraps (seen on macOS) leave the binary only at
  `<state dir>/<tool>/<tool>`, never copying it to cargo's bin, so
  `_cli_tool_present()` checks that path too. `mozilla/firefox/tools.sh` (loaded only by
  `--mozilla`) appends those dirs to PATH when the binary exists and the
  tool isn't already reachable; bash and zsh are both tested.
- We never look for the Firefox checkout to decide whether bootstrap
  ran — we look at where it *writes*. `_cli_tool_present()` checks PATH
  and then `_cargo_bin_dir()`, which mirrors mozboot's `cargo_home()`
  (`$CARGO_HOME` if set, else `~/.cargo`) — a location that depends
  only on the environment, never the repo path. Keep the two in sync:
  hardcoding `~/.cargo` misses tools on a `$CARGO_HOME` machine and
  offers a pointless rebuild.
- `is_tool()` alone is not enough: it only consults PATH via
  `where`/`which`, and cargo's bin dir is only on PATH once
  `~/.cargo/env` is sourced, which the shell running `setup.py` may
  not have done.
- If upstream's `CARGO_TOOLS` gains a tool,
  `test_bootstrap_cargo_tools_matches_upstream_list` is the tripwire.

**Node/npm — borrow Mozilla's, never write to it:**

- `./mach bootstrap` unpacks a Node toolchain into `<state dir>/node`
  but never puts it on PATH. Two things need npm and only one is
  Mozilla's: `profiler-cli` (`--mozilla cli-tools`, wants Node >= 24)
  and `markdownlint-cli` (`--dev-tools`, needs >= 20). So Node is *not*
  a Mozilla-only concern, which is why the PATH entry lives in
  `dot.bashrc` gated on `[ -d ... ]` rather than in the Mozilla module.
- **The invariant: we read that toolchain and never write into it.**
  npm's default global prefix is the Node install dir, so an unset
  `--prefix` would scatter our shims and `node_modules` through
  Mozilla's managed tree. `_npm_global_prefix()` forces every
  `npm install -g` under `$HOME/.local` (`~/.local/npm` on Windows,
  since Windows npm puts shims directly in `<prefix>`, not
  `<prefix>/bin`). Bonus: a bootstrap Node update can no longer take
  our packages with it.
- Never `npm config set prefix` — that writes `~/.npmrc`, which mach's
  own npm invocations may read. Per-invocation `--prefix` only.
- PATH entry is **appended**, not prepended, so a real Node install
  always outranks the version bootstrap happens to pin.
  `_augment_path_with_mozbuild_node()` mirrors it for setup.py's own
  process; Test Suite 8 in `test_shell_utils.sh` guards both.
- `MOZBUILD_STATE_PATH` is honored, same lesson as `$CARGO_HOME`.
- **Never spawn a bare `"npm"`.** On Windows npm ships as `npm.cmd`
  plus an extensionless shell script; `CreateProcess` can only run the
  former, so `subprocess.run(["npm", ...])` raises `FileNotFoundError`
  while `where npm` still finds it — detection succeeds, the call
  fails. All call sites use `_npm_executable()` (`shutil.which`, which
  honors PATHEXT). This was latent until npm first appeared on PATH.
- A package declaring a Node floor above what's installed is a
  *prompt*, not a refusal: npm itself treats `engines` as advisory
  (EBADENGINE warns, exit 0), and profiler-cli 0.7.0 was verified to
  load real profiles and answer queries on bootstrap's Node 22 despite
  declaring >= 24. `_confirm_older_node()` warns, explains, and asks;
  it defaults to No and must never proceed unattended.

**Line endings (LF everywhere):**

- `.gitattributes` declares `* text=auto eol=lf` so checkouts always
  produce LF, regardless of the user's `core.autocrlf`.
- `git/config` sets `[core] autocrlf = input` to override Git for
  Windows' system-level `autocrlf = true` (which would otherwise
  rewrite LF→CRLF on checkout).
- `.editorconfig` enforces LF on the editor side for tools that
  respect it (VS Code, vim+plugin, JetBrains, etc.).
- If new files land with CRLF: `git add --renormalize .` re-stages
  them per the rules above; convert the working copy with a
  `\r\n` → `\n` rewrite if needed.

**Naming conventions:**

- Python: `snake_case` (PEP 8)
- Shell functions: `PascalCase`
- Variables: `snake_case`
- Constants/env vars: `UPPER_CASE`

**Rollback mechanism:**

- `ChangeTracker` records all changes during setup
- On failure: rollback in reverse order (LIFO)
- Restores symlinks, removes appended lines, unsets config

**Verification:**

- Validates symlinks, readability, bash syntax, git config
- Exit code 0 only if all verifications pass

**Error handling:**

- Functions return True/False/None (success/failure/skipped)
- `show_setup_summary()` with symbols
- Exit codes: 0=success, 1=failure, 130=Ctrl+C

## git restack (`git/restack.py`)

Stdlib-only, repo-agnostic: nothing Firefox-specific is hardcoded.
Layers come only from `restack.layer` config. Installed by
`git_restack_link()` from `git_init()`; a missing symlink capability
skips it without failing `git_init()`.

- **Parents are detected before anything moves**, from history, not
  current ancestry. A branch built on an older, since-rewritten layer is
  otherwise attributed to the base, and a plain `git rebase <layer>`
  replays the stale layer commit (which conflicts whenever the layer's
  content changed). Every rebase is `--onto <new parent> <old fork
  point>`. What counts as "sits on" differs by candidate kind (see
  `detect_parents()`): base = merge-base; layer = any commit the layer
  ever pointed at (reflog + record); target = its current tip or a
  placement restack recorded.
- **Never read a feature branch's reflog for parentage.**
  `git checkout -b b a` writes a's tip into b's reflog, so it can't tell
  "b made from a" from "a made from b". Using it (as
  `merge-base --fork-point` does) reset a real branch to a copy of
  another in the Firefox checkout. Layers are exempt because nobody
  makes a layer from a feature branch.
  `TestBranchReflogsAreNotTrusted` guards this.
- **`.git/restack-tips`** (common dir, so all worktrees share it):
  `<sha> <branch> [<dependent>]` lines. Each real run (not `-n`) adds
  every layer's tip plus where each branch sits on a non-base parent
  (before moving), and the new placement (after). It is saved in a
  `finally`, so a failed run still records. Layer reflogs are only two
  weeks deep in the Firefox checkout (the overlay was recreated), which
  is why this exists. Pruning is by need, not age: keep an entry while
  it is its branch's tip or another local branch (not the base)
  contains it. That costs about 0.1 s per entry with a commit-graph.
- `lookalike_warnings()` only warns, never moves anything. It flags a branch whose
  own commits include a subject from a layer it isn't placed on, which
  is how a layer version that neither the reflog nor the record knows
  shows up.
- **Avoid `git replay`.** It keeps commits that become empty, while
  `git rebase` drops them, so a patch that landed upstream would survive
  as an empty commit. It also needs git 2.44 (Ubuntu 24.04 has 2.43).
  `replay_in_memory()` builds on `merge-tree --write-tree --merge-base`
  (2.40) and mirrors rebase's empty-commit rules. Below 2.40 it falls
  back to checking out each branch, which requires a clean tree.
- **The base comes from `upstream`, not from what it tracks**, once
  `upstream/<base>` is fetched (`resolve_upstream()`). Cloning a fork
  leaves `main` tracking `origin`, which nobody syncs, so following the
  tracking branch reported "up to date" 651 commits behind in the
  Firefox checkout. This matches `default_base()`, which also asks
  `upstream` first. `restack.upstream` / `--upstream` override it, and
  the plan prints a note when the tracking branch is overridden.
  `TestBaseTrackingAFork` guards this.
- `<base>@{push}` is computed from config (`push_destination()`), not
  `rev-parse`, which fails until the remote-tracking ref exists. A push
  target equal to the upstream is refused: in a fork clone with
  `branch.main.remote=upstream` and no `remote.pushDefault`, a bare
  `git push` from main targets upstream.
- `--push` only takes a value as `--push=<remote>` (`normalize_argv()`),
  like git's optional-value flags, so `--push topic` restacks `topic`.
- Every precondition (dirty tree, operation in progress, push target)
  is checked before the base moves.

## Security hooks (`agent-hooks/security-read-blocker.py`)

One script, two installers: `claude_security_init()`
(`~/.claude/settings.json`) and `codex_security_init()` (`$CODEX_HOME/hooks.json`). Both point the
hook command at the in-repo script, and `--all` runs both.

- **Moving or renaming the script disables installed hooks without a
  sound.** Both configs hold its absolute path; a missing script is a
  non-2 exit, which both agents treat as "allow". Every machine must
  re-run `--claude-security --codex-security`, and Codex then needs a
  fresh `/hooks` approval because the command changed. It moved from
  `claude/` to `agent-hooks/` once, deliberately. Keep the basename:
  `_is_security_hook_entry()` finds old entries by it, which is what
  lets a re-run replace an old-path entry instead of adding a second.

- **Claude Code reads user hooks only from `settings.json`.** The
  installer used `~/.claude.json` until 2026-12-31, so the hook never ran,
  and every test passed because they only checked the file we wrote. After
  touching the installer, check a live session: ask it to run
  `echo .arcrc`, which must be blocked. `~/.claude.json` is Claude Code's
  own state file; we only remove our old entry from it.
- **The payloads already match.** Codex sends every shell command
  (`exec_command`, unified exec) to PreToolUse as `tool_name: "Bash"`
  with `tool_input.command` as a string, and blocks on exit 2 with
  stderr, like Claude Code. `--codex` only moves the log to
  `$CODEX_HOME` and names Codex in the message. Codex has no
  Read/Grep/Glob tools, so its matcher is just `Bash`; a matcher made
  only of `[A-Za-z0-9_|]` is an exact match, not a regex.
- **Codex runs nothing until the user approves it in `/hooks`.** It
  records `trusted_hash` under
  `[hooks.state."<abs hooks.json>:pre_tool_use:<group>:<handler>"]` in
  `$CODEX_HOME/config.toml`, and treats a hook whose hash changed as
  modified, so it is skipped again. `codex_hook_trust_hash()` reproduces
  Codex's `hook_hash()` (codex-rs `hooks/src/engine/discovery.rs`) so
  setup can report whether approval is on record. Never write that
  state ourselves: it is Codex's review gate. If Codex changes the
  scheme, setup only over-reminds; a stale formula cannot produce a
  matching hash. The expected values in `TestCodexSecurity` came from
  codex-cli 0.174.0. To re-check against a newer Codex, ask
  `codex app-server` for `hooks/list` with a scratch `CODEX_HOME`: each
  hook reports `currentHash` and `trustStatus`.
- The state key includes the group's **position**, so re-installing
  replaces our entry where it stands. Removing it and appending again
  would cost a re-approval whenever another group follows ours.
- `$CODEX_HOME` belongs to Codex. If it is missing, the step is
  skipped (`None`), never created.
- **The Bash check has to follow `cd`.** Most agent commands are
  `cd <repo> && rg ...`, and `rg` with no path searches the current
  directory. Using the payload's `cwd` instead blocks all of those in a
  session started in `~`, which is above `~/.ssh`. Before changing the
  check, replay the commands in `~/.claude/projects` through
  `check_bash_command()` and look at what is newly blocked.
- Both hooks fail open (Codex's default `onFailure` is continue), the
  same as Claude Code's non-2 exits.

## Session Sync (`claude/session_sync.py`)

**Architecture:** Single-file stdlib-only CLI with two-pass
streaming (metadata scan, then markdown render). Never holds
entire JSONL in memory.

**JSONL format quirks:**

- User text can be a plain string or a list of single chars
  (`extract_user_text()` handles both)
- Tool results pair with tool_use by `tool_use_id` — state
  machine in `render_markdown()` uses `pending_tool_uses` dict
- `file-history-snapshot`, `hook_progress` types: skip
- `system` with `subtype: "local_command"`: skip (noisy)
- `progress` type: subagent messages, excluded by default

**Project path disambiguation:**

- `compute_project_paths()` uses minimum trailing path
  components to make each cwd unique across all sessions
- Only computed in `sync-all`; single `export` uses basename

**State tracking:**

- `.claude-sync-manifest.json` in dest dir, mtime-based
- `needs_sync()` compares stored mtime; `--force` bypasses
- Atomic writes via `.tmp` + `os.rename()`

**Setup integration:** `claude_session_sync_init()` in
`setup.py` — symlinks script to `~/.local/bin`, appends
`CLAUDE.md.template` to `~/.claude/CLAUDE.md` with dedup
check on `## Session Transcript Sync` marker.

**Env var:** `$CLAUDE_TRANSCRIPT_DIR` — default dest for all
subcommands. `resolve_dest()` checks args first, then env.

## Testing

See [README.md](README.md#testing) for how to run tests.

**Test suites:**

- `test_setup.py` - 197 tests (symlinks, file ops, main flow,
  Windows elevation/Dev Mode probes, Windows Dev Mode commit
  gate, claude-overlay branch-exists handling, stuck-state
  auto-switch, Windows post-checkout hook for re-materializing
  symlink-blob entries that git checkout failed to create)
- `test_shell_utils.sh` - 27 tests (functions, git utils,
  Test Suite 6's guards against bash-isms that break zsh, and
  Test Suite 8's guards on the bootstrap-Node PATH entry)
- `test_security_hooks.py` - 31 tests (security hooks, incl. `--codex`;
  `check_hook()` runs cases against a throwaway home)
- `test_prompt_colors.sh` - 22 tests (prompt colors; the 12 zsh
  assertions report as skipped, not failed, when zsh is absent)
- `claude/test_session_sync.py` - 56 tests (parsing, rendering, manifest, discovery, env var)
- `git/test_restack.py` - 61 tests (real throwaway repos: parent
  detection incl. rewritten/recreated layers and expired reflogs, the
  tips record and its pruning, lookalike warnings, in-memory rebase,
  push targets, a base tracking the fork, worktrees, git < 2.40
  fallback)

Skill test suites (run manually, not part of `test_all.sh`):

- `mozilla/firefox/dot.claude/skills/triage/scripts/test_triage_scripts.py` -
  72 tests (scope profiles, pending store, BMO REST, apply-pending, render-report)
- `mozilla/firefox/dot.claude/skills/media-security-report/scripts/test_media_security_report.py` -
  54 tests (moz.yaml parsing, revision/BUG_COMPONENT fallbacks, checkout
  resolution, forge grammars, revision pinning, report requirements per
  channel, hygiene scan, policy/markdown sync)

Both run with `python3 -m unittest discover -s <that scripts dir>`.

**Coverage:**

- Path handling, file operations, symlink validation
- Append operations with deduplication
- Git workflow functions, verification functions
- Integration tests (--mozilla, --dev-tools, -v, --dry-run)
- Session sync: JSONL parsing, markdown rendering, tool pairing,
  manifest roundtrip, project disambiguation, env var fallback
