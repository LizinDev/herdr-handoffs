# Configuration

The plugin reads `config.json` in its config directory. `herdr plugin config-dir agent.handoffs` prints the
directory (by default `~/.config/herdr/plugins/config/agent.handoffs/`). The file is optional. Keys you leave out
keep their defaults, and an unreadable file counts as empty. Each command reads the file when it runs. Run
`bin/handoffs-run refresh` to apply a change to the sidebar right away, and restart the Herdr server (or run
`bin/handoffs-run startup`) after changing `spinner`.

A good start:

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

## Display

| Key | Default | Meaning |
|---|---|---|
| `glyphs` | `"ascii"` | Icon set for `$ho_icon`, the board and the tab bar: `"ascii"` (works everywhere), `"nerd"` (needs a Nerd Font) or `"geo"` (Unicode shapes `◌ ● ◆ ■ ◇ ○ ✓ ✕ ·`). Or a map such as `{"base": "geo", "working": "▶"}`: each value's first character replaces that state's icon, and the other states come from `base`. |
| `agent_marks` | `false` | Publish `$ho_icon` and `$ho_lead` for every agent, not only hand-offs. Use it to replace Herdr's `state_icon`, whose glyphs are fixed. Costs one Herdr read and one report per event. |
| `spinner` | off | Animate the icon of working agents. A string (one frame per character, such as `"⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"`) or a list of one-character frames, at least two. Needs `agent_marks`. `startup` starts one spinner process per user. |
| `spinner_ms` | `250` | Frame interval in milliseconds. Minimum `50`. |
| `tab_titles` | `false` | Rename tabs the plugin created to `<icon> <short attempt> <project>`, such as `* a14 my-project`, and keep the icon current. Adopted and manual tabs are never renamed. A tab someone renames is left alone from then on. Turning it off restores the original names at the next update or `refresh`. |
| `tab_title_max` | `24` | Maximum tab title length. |

Each spinner frame is one Herdr metadata report per working agent, and Herdr redraws every client for each report.
Expect a few percent of one CPU core for the Herdr server with two working agents at 250 ms. Herdr allows at most
16 colour rules per token, so ten spinner frames (matched with `starts_with`) leave six rules for the states.

## Subagents and current action

These need the agent hooks (`bin/install-agent-hooks`, see [commands.md](commands.md#bininstall-agent-hooks)).

| Key | Default | Meaning |
|---|---|---|
| `agent_tree` | `false` | Track each agent's subagents (`$ho_sub`, rows under the agent on the board). |
| `agent_action` | `false` | Track each agent's current action (`$ho_action`, such as `editing`). |
| `tree_ttl_s` | `900` | A running subagent not heard from for this long shows as stale. It is dropped after four times this. |
| `tree_done_s` | `30` | How long a finished subagent stays visible. |
| `action_ttl_s` | `120` | How long an action stays visible without a new hook event. |

## Notifications

| Key | Default | Meaning |
|---|---|---|
| `notify` | `true` | Show a Herdr notification when a hand-off reaches an actionable phase: blocked at startup, needs you, usage limit, no ACK, no report, completed or gone. Only the process that records the phase change notifies, so you get one notification per change. |
| `sound` | `{"needs_user": "none", "completed": "none", "no_ack": "request", "limited": "request", "no_report": "request", "gone": "none"}` | Herdr notification sound per phase. A partial map is merged with the default. |
| `notify_audit` | `false` | Log every Herdr pane event, every plugin notification and every Claude Code `Notification` hook to `notify-audit.jsonl` in the state directory, for `bin/notify-report`. No message text is logged. |

## Observer timing

The observer decides when a hand-off ends. Every window starts at the idle or done transition, not at the start
of the hand-off.

| Key | Default | Meaning |
|---|---|---|
| `settle_s` | `20` | An idle shorter than this is a pause, not an end. |
| `stable_s` | `3` | The transcript must be unchanged this long before it is read as final. |
| `report_grace_s` | `120` | After the ACK, wait this long for the report before `no_report`. |
| `followup_s` | `1800` | After `no_ack` or `no_report`, keep watching the files this long for a late reply or report. |
| `tick_s` | `2` | Seconds between file checks. |
| `herdr_recheck_s` | `30` | Read Herdr at most this often when no event arrives. |
| `observer_spawn` | `true` | Start a detached observer per hand-off on idle or done. |
| `observer_max_s` | `settle_s + report_grace_s + followup_s + 60` | Maximum lifetime of a detached observer. |

## Start popup

| Key | Default | Meaning |
|---|---|---|
| `briefs_dir` | `"~/handoffs"` | Folder the start popup (`start` action) lists briefs from: the newest files named `*BRIEF*.md` at any depth below a subfolder, and `*PROMPT*.md` directly in a subfolder. Up to nine are shown. |
