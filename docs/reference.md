# Files, formats and tokens

This page is the exact reference for what the plugin writes and publishes. `<plugin-id>` is the `id` in
`herdr-plugin.toml`.

## Directories

| Directory | Default | Override |
|---|---|---|
| State | `${XDG_STATE_HOME:-~/.local/state}/herdr/plugins/<plugin-id>/` | `HANDOFFS_STATE_DIR`, else `HERDR_PLUGIN_STATE_DIR` (set by Herdr for plugin commands) |
| Config | `${XDG_CONFIG_HOME:-~/.config}/herdr/plugins/config/<plugin-id>/` | `HANDOFFS_CONFIG_DIR`, else `HERDR_PLUGIN_CONFIG_DIR` |

`herdr plugin config-dir <plugin-id>` prints the config directory. The state directory is created with mode
`0700` and the files the plugin writes in it with mode `0600`. The empty `view-on` marker is the exception: it gets
the default mode of your umask.

## Files in the state directory

| Path | What it holds |
|---|---|
| `handoffs-ledger.v1.jsonl` | The ledger (below). The source of truth for every hand-off. |
| `handoffs-ledger.v1.jsonl.lock` | Lock file for ledger appends. |
| `ledger.jsonl` | An old v0 ledger, if any. Only read, by `import-v0`. |
| `pending/` | The prompt of a hand-off blocked at startup. Deleted once the prompt is sent. |
| `observers/` | One lock per running observer, so each attempt has one observer. |
| `live/<pane>.json` | Subagents and current action of one pane, from the agent hooks. Never in the ledger. |
| `titles/` | One file per renamed tab: original label and last label set (config `tab_titles`). |
| `spinner/`, `spinner.pid` | Lock and process ID of the spinner. |
| `view-on` | Present while the `view` action's agent panel view is on. |
| `agent-hooks-install.json` | What `bin/install-agent-hooks` added, so `--uninstall` removes exactly that. |
| `notify-audit.jsonl`, `notify-audit.jsonl.1` | The notification audit log (config `notify_audit`), rotated at 1 MB. |

## Ledger

`handoffs-ledger.v1.jsonl` is append-only JSON Lines: one JSON object per line, one line per event. Both builds
write the same bytes and hold the same lock, so they can share one ledger. Readers skip corrupt lines, a partial
last line and records with an unknown `schema`, and count them in `ledger_stats`.

Every record has these fields:

| Field | Type | Meaning |
|---|---|---|
| `schema` | int | Always `1`. |
| `seq` | int | Increases by one per record, across all processes. |
| `ts` | string | ISO 8601 time with zone and milliseconds. |
| `event` | string | One of the events below. |
| `attempt` | string | The attempt ID. Never reused. |

| Event | Extra fields |
|---|---|
| `created` | `kind`, `name`, `pane_id`, `tab_id`, `workspace_id`, `cwd`, `brief_path`, `report_path`, `ack`, `created_tab`, `adopted`, `prompt_sha256`, `created_at`, `source` |
| `status` | `status` (Herdr agent status), `source`, and `agent_session` (`{agent, kind, value}`) when Herdr reports a session not yet bound |
| `prompt_attempt` | `prompt_sha256`, `source`. Written before the prompt is sent. |
| `prompted` | `prompt_sha256`, `source`. The prompt reached the pane. Never completion evidence. |
| `phase` | `phase`, `detail`, `source` (the evidence), and `ack_state` (`absent` or `unknown`) for `no_ack` |
| `usage` | `source`, `model`, `output_tokens`, `input_tokens`, `peak_context`, `wall_s`: the final usage, cached from the transcript |

The prompt text never enters the ledger, only its SHA-256.

Example records (paths shortened):

```json
{"schema": 1, "seq": 165, "ts": "2026-12-13T20:52:51.439-03:00", "event": "prompted", "attempt": "TOPIC-20261202.a1", "prompt_sha256": "a9f7baa0...", "source": {"kind": "action", "action": "start", "lookup": "live", "live": {"pane_id": "w3:p9", "tab_id": "w3:t9", "workspace_id": "w3", "name": "claude-topic-a1"}}}
{"schema": 1, "seq": 167, "ts": "2026-12-13T21:04:14.796-03:00", "event": "status", "attempt": "TOPIC-20261202.a1", "status": "idle", "source": {"kind": "herdr", "event": "pane_agent_status_changed", "pane_id": "w3:p9", "state_seq": null}}
```

### Phases

| Phase | Meaning | Evidence |
|---|---|---|
| `created` | `start` recorded the hand-off. Nothing sent yet. | the action |
| `startup_blocked` | The agent waits at a startup dialog. No prompt sent. | the action and Herdr |
| `working` | The prompt was delivered, or Herdr reports `working`. | the action or Herdr |
| `needs_user` | Herdr reports `blocked`: a permission prompt or a question. | Herdr |
| `limited` | Codex stopped on its usage limit after the prompt. | transcript |
| `no_ack` | Idle or done, settled, and no exact ACK in a reply after the prompt. `ack_state` is `absent`, or `unknown` when there is no usable transcript. | transcript |
| `no_report` | ACK seen, but the report is missing or older than the prompt after `report_grace_s`. | transcript and file |
| `completed` | The ACK is the first line of an agent reply after the prompt, and the report (when one is named) was written after the prompt. | transcript and file |
| `gone` | Herdr says the pane is not found, or it runs another agent. A refresh that finds the same agent again returns it to `working`. | Herdr |
| `closed` | The plugin closed the tab it created. | the action |

`completed` and `closed` are final. A Herdr timeout or transport error is never a transition: the plugin tries
again later.

### Transcripts

The ACK, the last reply and the usage come from the agent's own session file. Herdr's agent integrations report
which session belongs to a pane.

| Agent | Transcript | Override the root with |
|---|---|---|
| Claude Code | `~/.claude/projects/<cwd slug>/<session id>.jsonl` | `CLAUDE_PROJECTS` |
| Codex | `~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<session id>.jsonl` | `CODEX_SESSIONS` |
| Antigravity CLI | `~/.gemini/antigravity-cli/brain/<session id>/.system_generated/logs/transcript.jsonl` | `AGY_BRAIN` |

These formats are internal to each agent and undocumented, so every field is optional. A missing transcript gives
`ACK unknown`, never a screen read.

## status --json

```json
{
 "schema": 1,
 "ledger": "/home/you/.local/state/herdr/plugins/<plugin-id>/handoffs-ledger.v1.jsonl",
 "ledger_stats": {"corrupt": 0, "unsupported": 0, "partial_tail": false},
 "handoffs": [
  {
   "pane": "w3:p2", "tab": "w3:t2", "name": "codex-perf-a1", "kind": "codex",
   "attempt": "PERF-20261213.a1", "phase": "completed", "status": "not listed",
   "detail": "ACK PERF-20261213.a1", "age": "26.7h",
   "provider_usage": {"source": {"kind": "transcript", "file": "..."}, "model": "gpt-6.2-astra medium",
                      "output_tokens": 23356, "input_tokens": 5133530, "peak_context": null, "wall_s": 715},
   "state": "done", "reason": "ACK ✓", "section": 2, "session": "01a27136", "action": null, "children": [],
   "ack": "ACK PERF-20261213.a1", "report": "/home/you/.../REPORT-a1.md", "ack_state": null
  }
 ]
}
```

| Field | Type | Meaning |
|---|---|---|
| `pane`, `tab` | string | Herdr pane and tab IDs. |
| `name` | string | Agent name. An untracked agent without a name shows its terminal title, and then `titled` is `true`. |
| `kind` | string or null | `claude`, `codex`, `agy` or another Herdr agent kind. |
| `attempt` | string | Attempt ID. For an agent the ledger does not track, an em dash (U+2014). |
| `phase` | string | Ledger phase (Herdr `blocked` shows as `needs_user`). For an untracked agent, Herdr's status in capitals. |
| `status` | string | Herdr's live status, or `not listed` when Herdr no longer lists the pane. |
| `detail` | string | Short evidence text for the phase. |
| `age` | string | Time since the last phase change, such as `26.7h`. Empty for untracked agents. |
| `provider_usage` | object or null | The usage record cached in the ledger when the hand-off completed (`source`, `model`, `output_tokens`, `input_tokens`, `peak_context`, `wall_s`). `null` before that and for untracked agents. |
| `state`, `reason` | string | Canonical display state and reason (below). |
| `section` | int | `0` ATTENTION, `1` WORKING, `2` READY / FINISHED. |
| `session` | string | First 8 characters of the agent session: Herdr's live one, else the one the ledger bound. `""` when there is none. |
| `action` | string or null | Current action word from the agent hooks. |
| `children` | list | Subagents: `id`, `type`, `state` (`running`, `done`, `unknown`), `age` (seconds), `action`. |
| `ack`, `report`, `ack_state` | string or null | From the ledger: expected ACK line, report path, and `absent`/`unknown` for `no_ack`. |

## usage --json

When the agent is live, `usage --json` prints what the transcript reader returns (the last reply is left out):

| Field | Type | Meaning |
|---|---|---|
| `agent` | string | `claude`, `codex` or `agy`. |
| `file` | string | The transcript file. |
| `parser` | string | Version tag of the transcript reader. |
| `model` | string or null | Model. For Codex, the model and the reasoning effort. |
| `replies` | int or null | Number of assistant replies (Claude Code, Antigravity CLI). |
| `output_tokens`, `input_tokens` | int | Session totals. For Claude Code, `input_tokens` includes cache reads and writes. For Antigravity CLI, it includes cache reads. |
| `cached_input_tokens`, `context_window` | int or null | Codex only. |
| `peak_context` | int or null | Largest context of one reply (Claude Code, Antigravity CLI). |
| `started`, `ended` | string or null | ISO 8601 times of the first and last record. |
| `wall_s` | int | Seconds from `started` to `ended`. |
| `limit` | object or null | Codex only: `{"5h": {...}, "7d": {...}}`, each with `used_percent`, `resets_at` (Unix time) and `window_minutes`. |
| `error` | object or null | Codex only: the error of the last turn, such as `{"kind": "usage_limit_exceeded", ...}`. |

When the agent is gone, it prints the `usage` record cached in the ledger: `source`, `model`, `output_tokens`,
`input_tokens`, `peak_context` and `wall_s`.

## Sidebar tokens

The plugin reports these as pane metadata. Add them to `[ui.sidebar.agents]` rows in Herdr's config as
`{ token = "$ho_summary" }`. Values are short, capped and stripped of control characters. Reply, prompt and screen
text never go into a token.

| Token | Example | Set for |
|---|---|---|
| `$ho_summary` | `PERF-20261213.a1 · ACK ✓` | hand-offs |
| `$ho_phase` | `completed` | hand-offs |
| `$ho_usage` | `41.2k out · 23 min · peak 162k` | hand-offs |
| `$ho_limit` | `5h 53% · 7d 69%` | Codex hand-offs |
| `$ho_state` | `done` | hand-offs |
| `$ho_reason` | `no ACK` | hand-offs |
| `$ho_icon` | `✓` | hand-offs, and every agent with `agent_marks` |
| `$ho_lead` | `● claude` (icon and name in one token) | hand-offs, and every agent with `agent_marks` |
| `$ho_sub` | `2 sub`, `2 sub · 1 stale` | agents with hooks, config `agent_tree` |
| `$ho_action` | `editing` | agents with hooks, config `agent_action` |
| `ho_v`, `ho_attempt` | `1`, the attempt ID | hand-offs. The `view` action filters on `ho_attempt`. Not meant for display. |

`$ho_lead` exists because Herdr puts ` · ` between tokens. Only Herdr's own `state_icon` gets a plain space before
the name.

`$ho_action` is one word: `reading`, `editing`, `testing`, `building`, `git`, `shell`, `web`, `delegating`,
`planning` or `tool`. `$ho_sub` and `$ho_action` carry a Herdr expiry time, so they disappear when nobody refreshes
them.

### Display states

`$ho_state` is computed from the ledger phase and Herdr's live status. It never changes the phase.

| State | Meaning | `ascii` | `geo` |
|---|---|---|---|
| `starting` | created or launching, not prompted yet | `~` | `◌` |
| `working` | working | `*` | `●` |
| `needs-you` | waits for you: a prompt or a startup dialog | `?` | `◆` |
| `blocked` | finished without the ACK or the report | `!` | `■` |
| `limited` | usage limit reached | `%` | `◇` |
| `ready` | idle, nothing owed | `.` | `○` |
| `done` | completed or closed, or a turn you have not seen yet | `+` | `✓` |
| `failed` | gone | `x` | `✕` |
| `unknown` | Herdr has no status, or the agent is not running after a restart | `-` | `·` |

The `nerd` set uses Nerd Font icons (`nf-fa-*`). `$ho_reason` is one of `not prompted`, `startup`, `prompt`,
`usage limit`, `no ACK`, `ACK unknown`, `no report`, `ACK ✓`, `gone` and `closed`, or empty while working. The board
and `status --json` (`reason`) also use `turn done`, `launching` and `not running` for live agents.

## Environment variables

| Variable | Used for |
|---|---|
| `HERDR_BIN_PATH` | The `herdr` binary. Herdr sets it for plugin commands. Default: `herdr` on `PATH`. |
| `HERDR_SOCKET_PATH` | Herdr's socket, for events and fast reads. Set inside Herdr panes. |
| `HERDR_WORKSPACE_ID` | Default workspace for `start`. Set inside Herdr panes. |
| `HERDR_PANE_ID` | The pane of `agent-hook` and `statusline`. Set inside Herdr panes. |
| `HERDR_ENV` | Must be `1` (set inside Herdr panes), or `agent-hook` ignores the payload. |
| `HERDR_TAB_ID` | The tab of `agent-hook`'s pane. Set inside Herdr panes. |
| `HERDR_PLUGIN_EVENT_JSON` | The event that `hook` handles. Set by Herdr for event hooks. |
| `HERDR_PLUGIN_CONTEXT_JSON` | The focused workspace and pane, for the popups (`start-popup` reads the workspace and the focused pane's directory). Set by Herdr for plugin panes. |
| `HERDR_PLUGIN_STATE_DIR`, `HERDR_PLUGIN_CONFIG_DIR` | Set by Herdr for plugin commands. |
| `HANDOFFS_STATE_DIR`, `HANDOFFS_CONFIG_DIR` | Override both directories (tests). |
| `XDG_STATE_HOME`, `XDG_CONFIG_HOME` | Base of the default directories. |
| `CLAUDE_PROJECTS`, `CODEX_SESSIONS`, `AGY_BRAIN` | Transcript roots (tests). |
