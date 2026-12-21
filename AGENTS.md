# Hand-offs (`agent.handoffs`): notes for coding agents

Hand-offs is a Herdr plugin that starts a delegate agent (Claude Code, Codex or `agy`) in its own tab, records
the hand-off in an append-only ledger and decides from the delegate's transcript whether it finished. Status:
active. MIT-licensed.

## Layout

| Path | What it is |
|---|---|
| `herdr-plugin.toml` | Manifest. The startup command, the event hooks, the panes and the actions without a popup run `bin/handoffs-run`. Popup actions run `$HERDR_BIN_PATH plugin pane open ... --entrypoint <pane>`, and that pane then runs `bin/handoffs-run`. |
| `bin/handoffs-run` | Entry point: `bin/handoffs-native` when built and every path in `bin/handoffs-native.interp` (loader, RUNPATH) exists, else the Python launcher `bin/handoffs`. |
| `bin/build-native`, `bin/build-native-nix` | Build `rust/` into `bin/handoffs-native` with cargo or with the flake, and record its loader and RUNPATH with `bin/native-interp --paths`. |
| `handoffs/` | Python package, standard library only. `cli.py` is the parser and dispatch, `herdr.py` the only Herdr client. |
| `rust/src/` | Native port, one module per Python module (plus `util`, `term`, `error`, `debug`, generated `help.rs`). |
| `tests/` | `unittest` suite: unit, black-box CLI, Python/Rust parity and boundary tests, with fakes and fixtures. |
| `tools/` | Generators: `gen_help.py` writes `rust/src/help.rs`, `gen_widths.py` writes both width tables. |
| `docs/` | Command, file format and configuration reference. |
| `INSTALL.md`, `skills/handoffs/` | Step-by-step install, and the skill that tells an agent how to delegate with the plugin. |

## Commands

Run from the repo root. On NixOS, enter `nix develop` (or `nix-shell`) first: it has cargo, rustc, clippy,
rustfmt and python3, but not ruff, so the lint line below fetches it with `nix shell`.

```bash
cargo build --release --locked --manifest-path rust/Cargo.toml       # binary for the tests
HANDOFFS_BIN="$PWD/rust/target/release/handoffs" python3 -I -B -m unittest discover -s tests -t .
cargo test --release --manifest-path rust/Cargo.toml
cargo fmt --check --manifest-path rust/Cargo.toml
cargo clippy --release --locked --all-targets --manifest-path rust/Cargo.toml
nix shell nixpkgs#ruff -c ruff check .                               # lint only: the code is not ruff-formatted
python3 tools/gen_help.py                                            # after changing a command or option in cli.py
```

The Python suite has about 360 tests and takes two to three minutes. `HANDOFFS_BIN` must be absolute. Native
tests are skipped when no binary exists, so build first. One file: `python3 -I -B -m unittest discover -s tests
-t . -p test_ledger.py` (`-I` drops the current directory from `sys.path`, so `-m unittest tests.x` fails).

## Conventions

- Python 3.11 or newer, standard library only. Rust 2021 with the pinned crates in `rust/Cargo.toml` and the
  committed `Cargo.lock`. `rust/rustfmt.toml` and `ruff.toml` hold the style settings.
- **Two builds, one behaviour.** Every change to `handoffs/` needs the same change in `rust/src/`: same phases,
  ledger records, tokens, JSON, commands and options, and exit codes. `tests/test_native_parity.py` and
  `tests/test_agent_json.py` compare them.
- **CLI contract** (the full tables are in [docs/commands.md](docs/commands.md)):
  - `--help` on any command exits 0 before reading any state. The Python build prints argparse's layout. The
    native build prints `cli.help_text()`, which `tools/gen_help.py` renders from the same parser into
    `rust/src/help.rs`. Commands, options and defaults match, the formatting does not.
  - `start`, `watch` and `prompt` with `--json` print one envelope on stdout, also on an operational error:
    `{"schema": 1, "ok": true, "result": {...}}` or `{"schema": 1, "ok": false, "error": {"code", "message"}}`.
    `status`, `reply` and `usage` with `--json` print their own JSON on success, and nothing on stdout on an
    error (the message goes to stderr).
  - Exit codes: 0 success. 1 operational error, and `watch` when the hand-off is gone or closed. 2 usage error,
    `start` when the tab was created but not prompted (`ok: true`), and `watch` for another actionable result.
    3 `watch --timeout` ran out. Exit 2 is therefore not always a usage error: read the envelope.
  - Nothing is interactive without a terminal: `close` lists only, and closes with `--yes`.
- Errors: Python raises `ActionError`, `HerdrError` or `LedgerError`, and `cli.main` turns them into a message on
  stderr and exit 1. Rust mirrors this in `error.rs`. Hooks never fail their caller.

## Invariants

- **Interfaces do not change, they only grow:** command names, flags, exit codes, `--json` shapes, the ledger
  format (`handoffs-ledger.v1.jsonl`), sidebar token names, config keys, the plugin id and the ACK protocol
  (`ACK <attempt ID>` as the first line of the final reply). See [docs/reference.md](docs/reference.md).
- **Limits the tests enforce:** never send keys or text into a pane, `agent prompt` only from `start` and `prompt`,
  `tab close` only from `close`, Herdr CLI verbs from an allowlist, no TCP connections.
- **Completion comes from evidence:** the transcript and the report file, never the screen.
- **Tests never touch a live install:** they use temporary `XDG_*` directories and a fake Herdr
  (`tests/fakes.py`, `tests/fake_herdr_cli.py`). Do not run `herdr plugin link`, the installer or `bin/build-native`
  in a checkout that Herdr runs, unless you mean to update it.

## Read more

- [README.md](README.md): what it does, install summary, Herdr config, development and troubleshooting.
- [INSTALL.md](INSTALL.md): the full install, NixOS included.
- [docs/commands.md](docs/commands.md), [docs/reference.md](docs/reference.md),
  [docs/configuration.md](docs/configuration.md).
