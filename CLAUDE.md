@AGENTS.md

# Claude Code

- To install or reinstall the plugin, follow [INSTALL.md](INSTALL.md) step by step. Ask the user before editing
  their Claude, Codex, Antigravity (`agy`) or Herdr config files, and show them the change first.
- On NixOS, build with `bin/build-native-nix` (or run things inside `nix develop`). Don't assume a global `python3`
  or `cargo`.
- To delegate work to another agent with this plugin, use `skills/handoffs/SKILL.md`.
