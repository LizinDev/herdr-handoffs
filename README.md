# Hand-offs: a Herdr plugin for watched hand-offs between coding agents

Hand-offs (`agent.handoffs`) lets one coding agent (Claude Code, Codex or Antigravity CLI `agy`) delegate work to
another agent in its own [Herdr](https://github.com/herdrdev/herdr) tab. It then tells you, from the delegate's
**transcript** rather than its screen, whether the work finished. It needs no local models, GPU or network
service.

## Why use it

- **A ledger of hand-offs.** `start` reads a brief with an attempt ID (`Attempt ID: TOPIC-20261202.a1`), opens a
  tab, starts the agent, sends one line ("read the brief; first line of your reply: `ACK <ID>`") and records it in
  an append-only file. The ledger stores a hash of the prompt, never the prompt itself.
- **Completion from evidence.** When the agent goes idle, an observer waits for it to settle, then reads the
  transcript and the report file until it reaches a result: `completed` (the exact ACK as the first line of a reply
  after the prompt, plus the report written after the prompt), `no_ack`, `no_report` or `limited` (Codex usage
  limit). A late reply still completes the hand-off. The screen is never treated as ACK evidence.
- **Startup safety.** An agent stuck at a trust dialog is not prompted blind. You answer the dialog, then
  `handoffs prompt <ID>` sends the stored prompt once.
- **Sidebar tokens** on each agent row: `$ho_summary`, `$ho_state`, `$ho_icon`, `$ho_usage`, `$ho_sub`
  (subagents), `$ho_action` (reading, editing, testing...) and more. Only fixed vocabulary goes into them, never
  reply, prompt or screen text.
- **A board popup** (ATTENTION, WORKING, READY / FINISHED, subagents under their parent), a key to jump to the agent
  that needs you, the last reply of the focused agent, starting from a brief, and closing completed tabs.
- **Notifications** when a hand-off needs you or ends.
- **Optional extras:** an animated icon for working agents, short tab titles, a Claude Code status line
  (`ctx 42% · 5h 23% · ◆ rev needs you +1 · ● 3 · 2 sub`), and subagents plus the current action from the agents'
  own hooks.
- **`handoffs watch`** for the delegating agent: event-driven, prints only lines that need action.

The plugin never types into a pane, never answers a permission prompt and never opens a TCP socket. The tests
enforce these limits (see [Development](#development)).

## Requirements

- Linux and Herdr 0.9.1 or newer (0.9.5 recommended: `herdr --version`).
- Claude Code, Codex and/or Antigravity CLI. Other agents Herdr knows keep working in Herdr but get no hand-off
  state.
- `python3` 3.11 or newer for the Python fallback and the helper scripts.
- `cargo`, or Nix with flakes, to build the native binary (recommended).

## Install

[INSTALL.md](INSTALL.md) walks through every step, for NixOS and other distributions: build, link, Herdr's agent
integrations, the agent hooks, the plugin config, Herdr's config, the skill, a test round trip and uninstalling.
It is written so Claude Code can follow it: open Claude Code in this folder and ask it to "install this plugin".

The short version:

```bash
bin/build-native                      # or bin/build-native-nix on NixOS
herdr plugin link "$PWD"              # Herdr runs the plugin from this folder: do not move it after linking
herdr integration install claude      # and/or codex, antigravity-cli
```

## Quick start

A brief needs an `Attempt ID:` line, an `## Output` section naming the report and the ACK instruction. The skill
in [`skills/handoffs/SKILL.md`](skills/handoffs/SKILL.md) has a template and teaches Claude Code the workflow. By
hand, inside Herdr:

```bash
H=bin/handoffs-run       # native build if present, else the Python package: same commands, same ledger
$H start --brief ~/handoffs/2026-12-02-topic/BRIEF.md --kind codex --cwd ~/code/project --dry-run
$H start --brief ~/handoffs/2026-12-02-topic/BRIEF.md --kind codex --cwd ~/code/project -- --sandbox workspace-write
$H watch TOPIC-20261202.a1 --exit-on actionable     # run in the background: one line per event that needs you
$H reply TOPIC-20261202.a1                           # exact last reply from the transcript
$H usage TOPIC-20261202.a1                           # tokens, time, model, Codex 5h/7d limits
$H status                                            # every agent and hand-off (--json too)
$H adopt claude-x --attempt X-20261202.a2            # track an agent you prompted yourself
$H close --yes                                       # close completed tabs the plugin created
```

## Usage

### Commands

| Command | What it does |
|---|---|
| `start` | Open a tab, start the agent, send the one-line prompt and record the hand-off. |
| `adopt` | Track an agent you prompted yourself. |
| `watch` | Follow one hand-off and print only lines that need action. |
| `status` | Every agent and hand-off, as text or JSON. |
| `reply`, `usage` | The exact last reply, and tokens, time, model and limits, from the transcript. |
| `prompt` | Send the stored prompt once after a startup dialog. |
| `close` | Close completed tabs the plugin created. |
| `import-v0` | Copy hand-offs from an old v0 ledger. |

`handoffs --help` and `handoffs <command> --help` list the commands and options in both builds. For agents,
`start`, `watch` and `prompt` take `--json` and print one JSON object with the result
([JSON output](docs/commands.md#json-output)). Every option, output format and exit code is in
[docs/commands.md](docs/commands.md). The ledger, the JSON outputs, the sidebar tokens and the display states are
in [docs/reference.md](docs/reference.md).

### Herdr actions

| Action | What it does |
|---|---|
| `agent.handoffs.board` | The board popup. Keys: `enter` go to the tab, `r` last reply, `u` usage, `c` close completed tabs, `v` agent view, `R` recheck, `j`/`k` move, `q` quit. |
| `agent.handoffs.jump` | Focus the agent that needs you. |
| `agent.handoffs.reply` | Last reply of the focused agent, in a popup. |
| `agent.handoffs.start` | Start a hand-off from a brief in `briefs_dir`, in a popup. |
| `agent.handoffs.close-finished` | Close completed tabs the plugin created, in a popup. |
| `agent.handoffs.view` | Toggle Herdr's agent panel view: hand-offs and blocked agents first. |
| `agent.handoffs.refresh` | Recheck every hand-off. |

[INSTALL.md](INSTALL.md#6-herdr-config-keys-and-sidebar-rows-optional) has example key bindings and sidebar rows.

## Configuration

The plugin config is `config.json` in the folder `herdr plugin config-dir agent.handoffs` prints. Every key is
optional. All keys and defaults are in [docs/configuration.md](docs/configuration.md).

## How it works

`start` records the hand-off in the ledger, opens a tab, starts the agent and sends one line that points to the
brief. Herdr calls the plugin's hook on every agent status change. When a tracked agent goes idle, the hook starts
one detached observer for that attempt. The observer waits until the idle has settled, then reads the transcript
and the report file until it reaches a result, and records it. The sidebar tokens, the board and the
notifications are views of the ledger plus Herdr's live status.

`rust/` is a line-for-line port of the Python package `handoffs/`, with the same phases, evidence, ledger records,
lock files, tokens, JSON output and exit codes, so both can run on one ledger. The manifest runs
`bin/handoffs-run`, which uses `bin/handoffs-native` when it is built and the paths it links to still exist, and
falls back to `python3 -I bin/handoffs` otherwise. The build scripts record those paths (the dynamic loader and the
RUNPATH directories, such as the glibc and gcc library folders on NixOS) in `bin/handoffs-native.interp` with
`bin/native-interp --paths`. When that probe fails, there is no record and the binary always runs. A hook for a
pane the plugin does not track takes about 1.5 ms native and about 70 ms in Python. Build with `bin/build-native`
(cargo) or `bin/build-native-nix` (Nix flakes). To switch back to Python, delete `bin/handoffs-native`.

## Development

```bash
nix develop        # NixOS: cargo, rustc, clippy, rustfmt, python3, less   (or: nix-shell)
bin/build-native
HANDOFFS_BIN="$PWD/rust/target/release/handoffs" python3 -I -B -m unittest discover -s tests -t .
cargo test --release --manifest-path rust/Cargo.toml       # unit tests of the native helpers
nix shell nixpkgs#ruff -c ruff check .                     # lint (ruff.toml; not in the dev shell; no ruff format)
cargo fmt --check --manifest-path rust/Cargo.toml
cargo clippy --release --locked --all-targets --manifest-path rust/Cargo.toml
```

The Python suite has about 360 tests and takes two to three minutes. It needs no live Herdr: every test runs with
temporary `XDG_*` directories and a fake Herdr (an in-process runner, `tests/fake_herdr_cli.py` as
`HERDR_BIN_PATH`, or a fake Unix socket). Tests that need the native binary use `HANDOFFS_BIN`, or
`rust/target/release/handoffs` when it is unset, and are skipped when neither exists. Give `HANDOFFS_BIN` as an
absolute path.

- `tests/test_controls.py` drives the CLI as a black box (against the binary when `HANDOFFS_BIN` is set).
- `tests/test_agent_json.py` runs `--help`, `start --json`, `watch --json` and `prompt --json` on both builds,
  compares their output, and checks that `rust/src/help.rs` matches `tools/gen_help.py`.
- `tests/test_native_parity.py` compares Python and Rust on transcripts, briefs, randomized decisions, tokens,
  board rendering and a ledger written by both.
- `tests/test_boundaries.py` and `tests/test_native_boundaries.py` hold the limits: no keys or text into panes, no
  TCP, `agent prompt` only from `start` and `prompt`, `tab close` only from `close`, an allowlist of Herdr CLI
  verbs, and the manifest checked against Herdr's hook events, contexts and placements.
- `tests/test_scripts.py` covers `bin/handoffs-run`'s record check, `bin/native-interp` on ELF files built in
  the test, and both build scripts with stub `cargo` and `nix` (record, failed probe, no `python3`).
- `tests/test_transcripts.py` compares the Claude Code token counts with an optional local cross-check script,
  `claude-session-usage.py`, and is skipped when that script is not installed.

When you change code, change `handoffs/` and `rust/src/` together and run the full suite with the native build
present. After changing a command or option in `handoffs/cli.py`, run `python3 tools/gen_help.py`. Coding agents
start at [AGENTS.md](AGENTS.md).

### Layout

```
herdr-plugin.toml        manifest: startup command, 5 event hooks, 7 actions, 4 panes
INSTALL.md               step-by-step install (for Claude Code or by hand), NixOS included
AGENTS.md, CLAUDE.md     notes for coding agents working on this repo
docs/                    command, file format and configuration reference
skills/handoffs/         Claude Code skill: how to delegate and verify with this plugin
flake.nix, shell.nix     Nix build of the binary and a dev shell
bin/handoffs-run         entry point: native build or Python fallback
bin/handoffs             Python launcher
bin/build-native[-nix]   build rust/ into bin/handoffs-native and record the paths it links to
bin/native-interp        prints a binary's ELF loader and RUNPATH directories (used by the build scripts)
bin/install-agent-hooks  add or remove agent-hook and the status line in Claude's, Codex's and agy's configs
bin/notify-report        notification coverage report (config notify_audit)
handoffs/                the Python package (standard library only)
rust/src/                the native build, one module per Python module
tests/                   unit, black-box, parity and boundary tests with fakes and fixtures
tools/gen_widths.py      regenerates the terminal cell-width tables of both builds
tools/gen_help.py        regenerates rust/src/help.rs (the native --help texts) from the Python parser
```

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `start` prints `NOT PROMPTED` | The agent waits at a startup dialog. Answer it in the tab, then run `handoffs prompt <attempt>`. |
| `ACK unknown` or `ACK_UNKNOWN` | No transcript was found for the pane. Run `herdr integration install <agent>` and check `herdr integration status`. |
| `reply` fails with `no live agent` | The agent's pane is gone. `usage` still shows the last usage stored in the ledger. |
| Sidebar tokens are empty after a Herdr restart | Herdr does not keep them. The plugin's startup command restores them, or run `handoffs refresh`. |
| Herdr rejects the config after adding sidebar rows | A table defined twice, or more than 16 colour rules on one token. See the end of `~/.config/herdr/herdr-server.log`. |
| Hooks got slow after a NixOS update | A garbage collection removed the native build's glibc or gcc libraries, so `bin/handoffs-run` falls back to Python. Run `bin/build-native-nix` (or `bin/build-native`) again. |
| Errors from the plugin | `herdr plugin log list --plugin agent.handoffs` shows the output of its hooks and startup command. |

## License

MIT. See [LICENSE](LICENSE).
