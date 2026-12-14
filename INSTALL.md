# Installing Hand-offs (written for Claude Code to follow)

You are installing the `agent.handoffs` Herdr plugin on the user's machine. Work through the steps in order. Show
the user what each step changes before you change their config files. Ask before you edit `~/.claude/settings.json`,
`~/.codex/hooks.json`, `~/.gemini/config/hooks.json` or `~/.config/herdr/config.toml`. Every step can be undone; "Uninstall" at the end says how.

Requirements: Linux, Herdr 0.9.1 or newer (0.9.5 recommended: `herdr --version`), Claude Code, Codex and/or Antigravity CLI (`agy`). No local
models are used or needed. Update Herdr with `herdr update`, or on NixOS through nixpkgs (`nix flake update` and a
rebuild): `herdr update` doesn't work on Nix installs. Hand-offs tracks Claude Code, Codex and Antigravity CLI (`agy`) agents. Other agents
Herdr knows about (opencode, for example) keep working in Herdr but get no hand-off state.

**Home Manager / NixOS:** if any config file below is a symlink into `/nix/store`, don't edit it in place (it's
read-only). Make the change in the file it comes from in the user's Nix config repo, show them the diff, and let
them rebuild (`nixos-rebuild switch` or `home-manager switch`). Herdr's plugin registry (`~/.config/herdr/plugins.json`)
stays writable even when Home Manager owns `config.toml`, so `herdr plugin link` works as usual.

## 0. Where the repo lives

Clone or copy it somewhere permanent, e.g. `~/code/herdr-handoffs`. Herdr runs the plugin from that folder, so
don't move it after linking (if you do, unlink and link again). Below, `REPO` is that path.

## 1. Build the native binary

The plugin runs `bin/handoffs-run`, which runs `bin/handoffs-native` when it exists and otherwise falls back to
the Python package (`python3`, 3.11+, stdlib only). Build the native binary: each hook then takes about 1 ms
instead of about 70 ms, and Herdr doesn't need `python3` on its PATH.

**NixOS** (also any machine with Nix and flakes):

```bash
cd REPO && bin/build-native-nix
```

This builds with `nix build` and copies the binary to `bin/handoffs-native`. `.nix-result` is a GC root that keeps
the binary's glibc alive. Don't delete it, and re-run the script after big NixOS upgrades. Without flakes, run
`nix-shell --run bin/build-native`, but then garbage collection can delete the glibc the binary links to: prefer the
flake.

**Other distros** (needs `cargo`):

```bash
cd REPO && bin/build-native
```

Check: `REPO/bin/handoffs-native debug parse status` prints `{"ok": true, "cmd": "status"}`.

## 2. Link the plugin into Herdr

```bash
herdr plugin link REPO
herdr plugin list                                   # agent.handoffs, enabled
herdr plugin action list --plugin agent.handoffs    # 7 actions
```

Herdr runs the plugin's startup command when its server starts. To apply it now without restarting, run
`REPO/bin/handoffs-run startup`.

## 3. Herdr's own agent integrations (if not done yet)

The plugin finds each agent's transcript by the session Herdr records. Herdr records it through its own hooks:

```bash
herdr integration status
herdr integration install claude     # and/or: codex, antigravity-cli
```

## 4. The agent hooks (optional: subagents, current action, Claude status line)

`bin/install-agent-hooks` adds `handoffs agent-hook` to Claude Code's `~/.claude/settings.json`, Codex's
`~/.codex/hooks.json` (SubagentStart, SubagentStop, PreToolUse, Stop; plus Notification for Claude) and Antigravity CLI's
`~/.gemini/config/hooks.json` (`handoffs` group: PreToolUse and Stop). It backs up
each changed file first, is idempotent, and `--uninstall` removes exactly what it added.

```bash
python3 REPO/bin/install-agent-hooks --status
python3 REPO/bin/install-agent-hooks --dry-run --statusline    # show the user what would change
python3 REPO/bin/install-agent-hooks --statusline              # after the user agrees
```

On NixOS without a global `python3`, run it as `nix shell nixpkgs#python3 -c python3 REPO/bin/install-agent-hooks ...`.

**If `~/.claude/settings.json`, `~/.codex/hooks.json` or `~/.gemini/config/hooks.json` (Antigravity CLI) is a symlink into `/nix/store`** (home-manager manages it),
don't run the installer, because it can't write there. Instead, add the same entries to the user's home-manager
config (`programs.claude-code.settings.hooks` or wherever they keep it). Each entry is a command hook whose command
is `REPO/bin/handoffs-run agent-hook`, for the events listed above, and for the status line
`REPO/bin/handoffs-run statusline`. Antigravity's file has its own shape (`install_agy` in `bin/install-agent-hooks`):

```json
{"handoffs": {
  "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "REPO/bin/handoffs-run agent-hook", "timeout": 5}]}],
  "Stop": [{"type": "command", "command": "REPO/bin/handoffs-run agent-hook", "timeout": 5}]
}}
```

Show them the diff and let them run `home-manager switch` themselves.

`--statusline` sets Claude's status line only when none is set (or it is ours). Leave it out if the user already
has one they like.

The hook does nothing until the plugin config turns on the live features. Step 5 does that. Codex asks the user to
trust new hooks once, the next time it starts.

## 5. Plugin config

`herdr plugin config-dir agent.handoffs` prints the folder. Create `config.json` there. A good start:

```json
{
  "glyphs": "geo",
  "agent_marks": true,
  "agent_tree": true,
  "agent_action": true,
  "tab_titles": true,
  "briefs_dir": "~/handoffs"
}
```

| key | default | what it does |
|---|---|---|
| `glyphs` | `"ascii"` | icon set: `ascii` (safe everywhere), `nerd` (needs a Nerd Font), `geo` (`◌ ● ◆ ■ ◇ ○ ✓ ✕ ·`) or a map like `{"base": "geo", "working": "▶"}` |
| `agent_marks` | `false` | publish `$ho_icon`/`$ho_lead` for every agent, not only hand-offs |
| `spinner` | off | e.g. `"⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"` animates working agents (needs `agent_marks`); costs Herdr a few % CPU |
| `spinner_ms` | `250` | frame interval (minimum 50) |
| `agent_tree` | `false` | subagents of each agent (needs step 4) |
| `agent_action` | `false` | current action word: reading, editing, testing... (needs step 4) |
| `tab_titles` | `false` | rename tabs the plugin created to `<icon> <attempt> <project>` |
| `notify` | `true` | notifications Herdr can't know about: ACK seen/missing, report missing, usage limit |
| `briefs_dir` | `"~/handoffs"` | where the start popup looks for `*BRIEF*.md` / `*PROMPT*.md` |
| `notify_audit` | `false` | log notifications for `bin/notify-report` |

Apply it with `REPO/bin/handoffs-run refresh` (or restart the Herdr server).

## 6. Herdr config: keys and sidebar rows (optional)

Read `~/.config/herdr/config.toml` first, and check where it lives: `ls -l ~/.config/herdr/config.toml`. If it's a
symlink into `/nix/store`, Home Manager manages it: find its source in the user's Nix config repo (search it for
`herdr/config.toml`, usually an `xdg.configFile."herdr/config.toml".source = ...` line) and make the changes below in
that file instead.

Pick `prefix+<key>` combinations that aren't already bound in the user's config or Herdr's defaults (`herdr --help`
and the default config list them). Append, for example:

```toml
[[keys.command]]
key = "prefix+a"
type = "plugin_action"
command = "agent.handoffs.board"
description = "hand-offs board"

[[keys.command]]
key = "prefix+f"
type = "plugin_action"
command = "agent.handoffs.jump"
description = "go to the agent that needs me"

[[keys.command]]
key = "prefix+u"
type = "plugin_action"
command = "agent.handoffs.reply"
description = "last reply of the focused agent"

[[keys.command]]
key = "prefix+t"
type = "plugin_action"
command = "agent.handoffs.start"
description = "start a hand-off from a brief"

[[keys.command]]
key = "prefix+m"
type = "plugin_action"
command = "agent.handoffs.view"
description = "agent panel: hand-offs first"
```

Sidebar agent rows using the plugin's tokens. If the config already has a `[ui.sidebar.agents]` table, merge
these rows into it instead of adding a second table (TOML rejects a table defined twice, and Herdr then rejects the
whole config). Herdr allows at most 16 colour rules per token, and a config with more is rejected as a whole:

```toml
[ui.sidebar.agents]
row_gap = 0
rows = [
  [{ token = "$ho_lead" }, "workspace", "tab"],
  ["state_text", { token = "$ho_summary", rules = [
      { contains = "needs you", fg = "#f7768e", bold = true },
      { contains = "limit", fg = "#e0af68", bold = true },
      { contains = "no ", fg = "#e0af68" },
      { contains = "unknown", fg = "#e0af68" },
      { contains = "ACK ✓", fg = "#9ece6a" } ] }, { token = "$ho_sub", dim = true }, { token = "$ho_action", dim = true }],
  [{ token = "$ho_usage", dim = true }, { token = "$ho_limit", dim = true }],
]
```

`$ho_lead` only has a value with `agent_marks` on. Without it, use `"state_icon", "agent"` there. Then run
`herdr server reload-config` (on Home Manager, after the user's rebuild) and check the end of
`~/.config/herdr/herdr-server.log` for a config error (a rejected config keeps the previous one).

Tab bar (optional): add
`{ type = "command", command = "REPO/bin/handoffs-run tabbar", interval_seconds = 5, timeout_seconds = 3 }` to the
user's existing `tab_bar_right` list.

## 7. The skill

Copy or link the usage skill so Claude Code knows how to hand off work:

```bash
mkdir -p ~/.claude/skills && ln -sfn REPO/skills/handoffs ~/.claude/skills/handoffs
```

(On home-manager setups the user may prefer `home.file.".claude/skills/handoffs".source = REPO/skills/handoffs;`.)

## 8. Verify

```bash
REPO/bin/handoffs-run status                         # "Agents · N · 0 need you" and the agents Herdr sees
herdr plugin log list --plugin agent.handoffs        # startup ran, no errors
python3 REPO/bin/install-agent-hooks --status        # if step 4 was done
```

Then a real round trip, inside Herdr:

```bash
mkdir -p ~/handoffs/test && cat > ~/handoffs/test/BRIEF.md <<'B'
Attempt ID: SMOKE-20261202.a1

Write the word ok to ~/handoffs/test/REPORT.md and nothing else.

## Output
- `~/handoffs/test/REPORT.md`

The first line of your final reply must be exactly: ACK SMOKE-20261202.a1
B
REPO/bin/handoffs-run start --brief ~/handoffs/test/BRIEF.md --kind claude --cwd ~/handoffs/test
REPO/bin/handoffs-run watch SMOKE-20261202.a1 --exit-on done --timeout 600
```

If the new Claude tab stops at the folder-trust dialog, the user answers it, then run
`REPO/bin/handoffs-run prompt SMOKE-20261202.a1`. `watch` should end with `completed`. Close the tab with
`REPO/bin/handoffs-run close --yes` and delete `~/handoffs/test`.

## Uninstall

```bash
python3 REPO/bin/install-agent-hooks --uninstall
herdr plugin unlink agent.handoffs
rm ~/.claude/skills/handoffs
```

Remove the keys and sidebar rows you added to `config.toml` (on Home Manager, in its source file, then rebuild).
The ledger stays in `~/.local/state/herdr/plugins/agent.handoffs/`. Delete it if the user wants no trace.
