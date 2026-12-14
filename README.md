# Hand-offs: a Herdr plugin for watched hand-offs between coding agents

`agent.handoffs` lets one coding agent (Claude Code, Codex, Antigravity CLI `agy`) delegate work to another agent in its own
[Herdr](https://github.com/herdrdev/herdr) tab. It then tells you, from the delegate's **transcript** rather than the
screen, whether the work actually finished. Linux, Herdr 0.9.1+ (0.9.5 recommended). It needs no local models,
GPU or network service.

**Installing with Claude Code:** open Claude Code in this folder and ask it to "install this plugin". `CLAUDE.md`
sends it to [INSTALL.md](INSTALL.md), which covers NixOS (flake build) and other distros, the agent hooks, the
skill, the plugin config and the Herdr config.

## What it does

- **A ledger of hand-offs.** `start` reads a brief file with an attempt ID (`Attempt ID: TOPIC-20261202.a1`),
  opens a tab, starts the agent, sends one line ("read the brief; first line of your reply: `ACK <ID>`") and
  records it in an append-only JSONL ledger (`~/.local/state/herdr/plugins/agent.handoffs/`, mode 0600). The ledger
  stores a hash of the prompt, never the prompt itself.
- **Completion from evidence.** On idle/done a per-attempt observer debounces, then reads the transcript and
  the report file until it reaches a result: `completed` (exact ACK as the first line of a reply after the prompt,
  plus the report written after the prompt), `no_ack`, `no_report` or `limited` (Codex usage limit). A late reply
  still completes. The screen is never treated as ACK evidence.
- **Startup safety.** An agent stuck at a trust dialog is not prompted blind. You answer the dialog, then
  `handoffs prompt <ID>` sends the stored prompt once.
- **Sidebar tokens** on each agent row: `$ho_summary`, `$ho_state`, `$ho_reason`, `$ho_icon`, `$ho_lead`,
  `$ho_usage`, `$ho_limit`, `$ho_sub` (subagents), `$ho_action` (reading / editing / testing ...). Only fixed
  vocabulary goes into metadata, never reply, prompt or screen text.
- **A board popup** (ATTENTION / WORKING / READY-FINISHED, selected row expanded, subagents under their parent),
  jump to the agent that needs you, last reply of the focused agent, start from a brief, close finished tabs (after
  a fresh identity check; adopted tabs are never closed), agent-panel view.
- **Notifications only for what Herdr can't know**: ACK seen or missing, report missing, usage limit.
- **Optional extras**: animated icon for working agents, short tab titles, a Claude Code status line
  (`ctx 42% · 5h 23% · ◆ rev needs you +1 · ● 3 · 2 sub`), and subagents plus the current action from Claude's,
  Codex's and Antigravity CLI's own hooks (`bin/install-agent-hooks`).
- **`handoffs watch`** for the delegating agent: event-driven, prints only lines that need action, exits at the end.

The plugin never types into a pane, never answers a permission prompt and never opens a TCP socket. The tests
enforce these limits (see Tests).

## Using it from an agent

The skill in [`skills/handoffs/SKILL.md`](skills/handoffs/SKILL.md) teaches Claude Code the workflow. By hand:

```bash
H=bin/handoffs-run       # native build if present, else the Python package: same commands, same ledger
$H start --brief ~/handoffs/2026-12-02-topic/BRIEF.md --kind codex --cwd ~/code/project --dry-run
$H start --brief ~/handoffs/2026-12-02-topic/BRIEF.md --kind codex --cwd ~/code/project -- --sandbox workspace-write
$H watch TOPIC-20261202.a1 --exit-on actionable     # run in the background: one line per event that needs you
$H reply TOPIC-20261202.a1                           # exact last reply from the transcript
$H usage TOPIC-20261202.a1                           # tokens, time, model, Codex 5h/7d limits
$H status                                            # every agent and hand-off as text (--json too)
$H adopt claude-x --attempt X-20261202.a2            # track an agent you prompted yourself
$H close --yes                                       # close completed tabs the plugin created
```

A brief needs an `Attempt ID:` line, an `## Output` heading naming the report (`` - `~/handoffs/.../REPORT.md` ``)
and the ACK instruction. The skill has a template.

## Herdr actions

| action | what |
|---|---|
| `agent.handoffs.board` | the board popup (`enter` go to tab, `r` last reply, `u` usage, `c` close finished, `v` agent view, `R` recheck) |
| `agent.handoffs.jump` | focus the agent that needs you |
| `agent.handoffs.reply` | last reply of the focused agent |
| `agent.handoffs.start` | start a hand-off from a brief in `briefs_dir` |
| `agent.handoffs.close-finished` | close finished tabs the plugin created |
| `agent.handoffs.view` | toggle the agent panel view (hand-offs and blocked first) |
| `agent.handoffs.refresh` | recheck every hand-off |

INSTALL.md has example key bindings, sidebar rows and every config option.

## Native build and Python fallback

`rust/` is a line-for-line port of `handoffs/` (same phases, evidence, ledger records, lock files, tokens, JSON
output and exit codes), so both can run on one ledger. The manifest runs `bin/handoffs-run`, which uses
`bin/handoffs-native` when it is built and falls back to `python3 -I bin/handoffs` otherwise. Hooks for panes
the plugin doesn't track take ~1.5 ms native and ~70 ms in Python. Build with `bin/build-native` (cargo) or
`bin/build-native-nix` (NixOS / Nix flakes). To switch back, delete `bin/handoffs-native`.

## Tests

```bash
nix develop        # NixOS: cargo, rustc, clippy, rustfmt, python3, less   (or: nix-shell)
bin/build-native
python3 -I -B -m unittest discover -s tests -t .          # ~290 tests, ~2 min; fake Herdr, no live server
cargo test --release --manifest-path rust/Cargo.toml       # unit tests of the native helpers
```

Every test runs with temporary `XDG_*` directories and a fake Herdr (an in-process runner, `tests/fake_herdr_cli.py`
as `HERDR_BIN_PATH`, or a fake Unix socket). Some suites only run when the native build exists:

- `tests/test_controls.py` drives the CLI as a black box (`HANDOFFS_BIN=rust/target/release/handoffs` runs it
  against the binary);
- `tests/test_native_parity.py` diffs Python and Rust on transcripts, briefs, randomized decisions, tokens, board
  rendering and a ledger written by both;
- `tests/test_boundaries.py` and `tests/test_native_boundaries.py` hold the limits: no keys or text into panes, no
  TCP, `agent prompt` only from `start`/`prompt`, `tab close` only from `close`, an allowlist of Herdr CLI verbs,
  and the manifest checked against Herdr's hook events, contexts and placements.

## Layout

```
herdr-plugin.toml        manifest: startup, 5 event hooks, 7 actions, 4 panes
INSTALL.md               step-by-step install (for Claude Code or by hand), NixOS included
skills/handoffs/         Claude Code skill: how to delegate and verify with this plugin
flake.nix, shell.nix     Nix build of the binary and a dev shell
bin/handoffs-run         entry point: native build or Python fallback
bin/build-native[-nix]   build rust/ into bin/handoffs-native
bin/install-agent-hooks  add/remove agent-hook and the status line in Claude's, Codex's and agy's configs
bin/notify-report        notification coverage report (config notify_audit)
handoffs/                the Python package (stdlib only): herdr client, ledger, transcripts, assess, observer,
                         display, hook, watch, actions, board, spin, titles, live, audit
rust/src/                the native build, one module per Python module
tests/                   unit, black-box, parity and boundary tests with fakes and fixtures
```
