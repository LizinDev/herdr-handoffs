# Hand-offs (Herdr plugin)

- To install or reinstall the plugin, follow [INSTALL.md](INSTALL.md) step by step. Ask the user before editing
  their Claude, Codex, Antigravity (`agy`) or Herdr config files, and show them the change first.
- On NixOS, build with `bin/build-native-nix` (or run things inside `nix develop`). Don't assume a global `python3`
  or `cargo`.
- To delegate work to another agent with this plugin, use `skills/handoffs/SKILL.md`.
- When changing code: `handoffs/` (Python) and `rust/src/` (native) must stay in parity. Run the full test suite
  with the native build present (README, "Development") before calling a change done.
