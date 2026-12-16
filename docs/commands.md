# Command reference

`handoffs` is one CLI with two builds that accept the same commands and share one ledger:

| Entry point | What it runs |
|---|---|
| `bin/handoffs-run` | the native build (`bin/handoffs-native`) when it exists, else the Python package. Use this one. |
| `bin/handoffs-native` | the native build only (made by the build script, not in git) |
| `bin/handoffs` | the Python package only (`python3 -I`, standard library only) |

Below, `handoffs` means `<repo>/bin/handoffs-run`. Commands that talk to Herdr need a running Herdr server. Inside
a Herdr pane the plugin finds it through `HERDR_SOCKET_PATH` and `HERDR_BIN_PATH`. Outside Herdr it runs `herdr`
from your `PATH`.

`handoffs --help` lists the commands and exit codes, and `handoffs <command> --help` lists a command's options.
Both builds print help without reading the ledger or calling Herdr. The native build's help text is generated from
the Python parser (`tools/gen_help.py`), so both builds list the same options.

Both builds read the command line the way Python's `argparse` does:

- An option that takes a value never takes another option as its value. `--prompt --help` is a usage error
  (`argument --prompt: expected one argument`), and nothing starts. Write `--prompt=--help` for a value that starts
  with `-`. A lone `-`, values with a space, and anything that starts with `-` and a digit, or with `-.` and a
  digit, are taken as values (`-5`, `-1e3`, `-1.`, `-.5`). The option's own type check still applies:
  `--timeout -1abc` is `invalid float value`. Watch intervals accept finite values up to 2147483647 seconds.
  Timeout must be nonnegative. Heartbeat and poll must be positive.
- `-h` or `--help` prints the help even after an unknown option (`handoffs watch --bogus --help`), but not after a
  bad value (`--exit-on never --help` is a usage error) and not among the agent's arguments after `--`. The help
  takes no value: `--help=1` and `-h=1` are usage errors (`ignored explicit argument '1'`).
- A long option may be shortened to any unambiguous prefix (`--tim 60` is `--timeout 60`). An ambiguous one
  (`watch A --h`, which could be `--help` or `--heartbeat`) is a usage error when the parser reaches it, so a
  `--help` before it still prints the help.
- A `--` before the command makes the next word the command, whatever it looks like: `handoffs -- status` runs
  `status`, and `handoffs -- --help` is `invalid choice: '--help'`.

## JSON output

`start`, `watch` and `prompt` take `--json` and then print exactly one JSON object on stdout, on one line, also when
the command fails. `--json` may come before or after the command (`handoffs --json prompt A` is
`handoffs prompt A --json`). The object is an envelope:

```json
{"schema": 1, "ok": true, "result": {"...": "..."}}
{"schema": 1, "ok": false, "error": {"code": "action_failed", "message": "unknown attempt NOPE-20261107.a1"}}
```

| Field | Type | Meaning |
|---|---|---|
| `schema` | integer | Always `1` for this shape. |
| `ok` | boolean | `true` when the command could do its job, including outcomes such as "not prompted" or "timeout". The exit code still tells them apart. |
| `result` | object | Present when `ok` is `true`. Described under each command. |
| `error.code` | string | `usage_error` (bad command line, exit `2`), `action_failed` (refused or bad input), `herdr_failed` (a Herdr call failed), `ledger_failed` (the state directory cannot be created, the ledger cannot be read, or a ledger write failed), `not_found` (`watch` only: no such hand-off), `os_error` (Python build only). |
| `error.message` | string | The same message the command prints on stderr. |

A usage error (unknown option, missing argument, bad value) exits `2` with the usage and the message on stderr.
When `--json` appears before any `--`, stdout also gets one error envelope with `error.code` `usage_error`, for any
command (`handoffs close --json` gives `unrecognized arguments: --json`). A `--json` after `--` belongs to the agent
and is not read. Without `--json`, stdout stays empty.

```json
{"schema": 1, "ok": false, "error": {"code": "usage_error", "message": "the following arguments are required: key"}}
```

A missing ledger is an empty one. A state directory that cannot be created, or a ledger file that exists but cannot
be read, stops every command that uses the ledger with exit `1` and `ledger_failed`, before Herdr is called. A read
that fails later (an I/O error while a command or `watch` runs) is the same `ledger_failed` error, and nothing is
appended after it. The ledger is never read as an empty one, so `watch` cannot report a false `not_found`. Herdr's
event hook is the exception: it reads an unreadable ledger as an empty one, so it records nothing.

`status`, `reply` and `usage` keep their own JSON shapes, described below.

## Commands for you and your agents

| Command | What it does |
|---|---|
| [`start`](#start) | Open a tab, start an agent, send the one-line prompt and record the hand-off. |
| [`adopt`](#adopt) | Track an agent you prompted yourself. |
| [`watch`](#watch) | Follow one hand-off and print only lines that need action. |
| [`status`](#status) | Show every agent and hand-off, as text or JSON. |
| [`reply`](#reply) | Print the agent's exact last reply, read from its transcript. |
| [`usage`](#usage) | Print tokens, time, model and Codex limits from the transcript. |
| [`prompt`](#prompt) | Send the stored prompt once, after a start that stopped at a startup dialog. |
| [`close`](#close) | Close the completed tabs the plugin created. |
| [`import-v0`](#import-v0) | Copy hand-offs from an old v0 ledger into the v1 ledger. |

`<attempt|name|pane>` accepts an attempt ID (`TOPIC-20261202.a1`), a Herdr agent name (`codex-topic-a1`) or a
pane ID (`w1:p3`).

### start

```
handoffs start --brief FILE [--kind codex|claude|agy] [--name NAME] [--cwd DIR] [--attempt ID]
               [--report FILE] [--prompt TEXT] [--workspace ID] [--dry-run] [--json] [-- AGENT-ARGS...]
```

Reads the brief, creates a tab in the workspace, starts the agent there, waits until it is ready, sends one line
and records every step in the ledger. The line tells the agent to read the brief and to start its final reply
with `ACK <attempt ID>`.

| Option | Default | Meaning |
|---|---|---|
| `--brief FILE` | required | The brief. Its `Attempt ID:` line gives the attempt ID and its `## Output` section names the report file. |
| `--kind` | `codex` | Agent to start: `codex`, `claude` or `agy` (Antigravity CLI). |
| `--name` | `<kind>-<slug>-<aN>` | Herdr agent name. Must match `[a-z][a-z0-9_-]{0,31}` and not be in use. The default comes from the attempt ID: `TOPIC-20261202.a1` gives `codex-topic-a1`. |
| `--cwd` | current directory | Working directory of the agent. |
| `--attempt` | from the brief | Attempt ID. Allowed characters: letters, digits, `_ . : -`. Must end in `.a<n>` when read from the brief. An ID already in the ledger is refused: retries use `.a2`, `.a3`. |
| `--report` | from the brief | Report file the agent must write. |
| `--prompt` | the one-line prompt | Replace the prompt text. |
| `--workspace` | `$HERDR_WORKSPACE_ID` | Herdr workspace for the new tab. Required outside Herdr. |
| `--dry-run` | off | Print the plan as JSON and change nothing. |
| `--json` | off | Print one JSON object (see below) instead of the text lines. |
| `-- AGENT-ARGS` | none | Passed to the agent, for example `-- --sandbox workspace-write`. |

Output on success:

```
PROMPTED codex-topic-a1 TOPIC-20261202.a1 tab w1:t4 pane w1:p7
watch: handoffs watch TOPIC-20261202.a1
```

If the agent stops at a startup dialog (a folder trust question, for example), or its readiness cannot be
confirmed, nothing is sent. The first line then starts with `NOT PROMPTED` and adds a note. Answer the dialog in
the tab, then run [`prompt`](#prompt).

`--dry-run` prints the plan. For
`handoffs start --brief ~/handoffs/2026-12-02-topic/BRIEF.md --cwd ~/code/project --dry-run -- --sandbox workspace-write`:

```json
{
 "attempt": "TOPIC-20261202.a1",
 "ack": "ACK TOPIC-20261202.a1",
 "report": "/home/you/handoffs/2026-12-02-topic/REPORT.md",
 "brief": "/home/you/handoffs/2026-12-02-topic/BRIEF.md",
 "name": "codex-topic-a1",
 "kind": "codex",
 "cwd": "/home/you/code/project",
 "workspace": "w1",
 "native_args": [
  "--sandbox",
  "workspace-write"
 ],
 "prompt": "Attempt ID: TOPIC-20261202.a1. Read the brief /home/you/handoffs/2026-12-02-topic/BRIEF.md and do what it says, within its limits. The first line of your final reply must be exactly: ACK TOPIC-20261202.a1"
}
```

With `--json`, `start` prints the receipt as a [JSON envelope](#json-output). Example from a test run:

```json
{"schema": 1, "ok": true, "result": {"dry_run": false, "attempt": "CTL-20261107.a1", "name": "claude-ctl-a1", "tab": "w1:t5", "pane": "w1:p5", "prompted": false, "note": "blocked at startup (trust dialog?): answer it in its tab, then `handoffs prompt CTL-20261107.a1`", "watch": "handoffs watch CTL-20261107.a1"}}
```

| Field | Type | Meaning |
|---|---|---|
| `dry_run` | boolean | `false` for a real start. |
| `attempt`, `name` | string | The attempt ID and the Herdr agent name. |
| `tab`, `pane` | string | The tab and pane the plugin created. |
| `prompted` | boolean | `true` when the prompt was sent. |
| `note` | string or null | Why the prompt was not sent, or why the agent did not start. `null` when prompted. |
| `watch` | string | The command that follows this hand-off. |

`--dry-run --json` prints `{"schema": 1, "ok": true, "result": {"dry_run": true, "plan": {...}}}` with the plan
shown above.

Exit codes: `0` prompted (or a dry run), `2` started but not prompted, `1` error (message on stderr; with `--json`
also an error envelope on stdout).

### adopt

```
handoffs adopt <agent> --attempt ID [--report FILE] [--brief FILE] [--since TIME]
```

Registers an agent that you prompted yourself (for example with `herdr agent prompt`), so the plugin tracks it
like a started one. `<agent>` is a Herdr agent name or pane ID. `--since` is an ISO 8601 time with a time zone
(`2026-12-02T10:00:00-03:00`): replies before it never count as the ACK. Without it, the adopt time is used. The
plugin never closes an adopted tab.

Output: `ADOPTED <name> <attempt> (the plugin will not close this tab)`.

### watch

```
handoffs watch <attempt|name> [--exit-on done|actionable] [--blocked auto|print|skip]
               [--timeout SECONDS] [--heartbeat SECONDS] [--poll SECONDS] [--json]
```

Runs the hand-off's observer in this process. It wakes on Herdr events for the hand-off's pane and, between
events, only checks the transcript and the report file for changes. It prints one line per actionable result and
nothing for ordinary status changes. Run it as a background command so the delegating agent wakes once per line.

| Option | Default | Meaning |
|---|---|---|
| `--exit-on` | `done` | `done`: keep running until the hand-off ends. `actionable`: exit after the first printed line. |
| `--blocked` | `auto` | Whether to print `NEEDS_USER`. `auto` prints it only when the plugin is not enabled in Herdr (when it is, the plugin already notifies you). |
| `--timeout` | none | Use 0 for an immediate check. Give up after this many seconds and print `TIMEOUT`. |
| `--heartbeat` | `tick_s` (2) | Seconds between file checks. |
| `--poll` | `10` | Seconds between Herdr reads when there is no Herdr socket. |
| `--json` | off | Print the lines on stderr and, at the end, one JSON object with the final result on stdout. |

Each line has the form `HH:MM:SS <TAG> <agent name> <attempt>`, then a space, an em dash (U+2014), a space and
a detail. A `COMPLETED` line shows the ACK, the report path and the token summary. `NEEDS_USER` and
`STARTUP_BLOCKED` lines end with `(tab <tab>)`. The `TIMEOUT` line has no time and no detail:
`TIMEOUT <agent name> <attempt> still <phase>`. Tags:

| Tag | Meaning |
|---|---|
| `STARTUP_BLOCKED` | The agent waits at a startup dialog. Nothing was sent. |
| `NEEDS_USER` | The agent waits for a permission answer or a question. |
| `LIMITED` | Codex stopped on its usage limit. |
| `NO_ACK` | The agent finished a turn without the ACK line. |
| `ACK_UNKNOWN` | No usable transcript, so the ACK cannot be checked. The screen is never used as evidence. |
| `NO_REPORT` | ACK seen, but the report file is missing or older than the prompt. |
| `COMPLETED` | ACK seen and the report written after the prompt. |
| `GONE` | The pane is gone or runs another agent. |
| `TIMEOUT` | `--timeout` passed. |

After `NO_ACK` or `NO_REPORT`, `watch` keeps following the files for `followup_s` (30 minutes by default). A late
reply or report still turns the hand-off into `completed`.

Exit codes: `0` completed, `1` gone, closed, not in the ledger or error, `2` another actionable result (limited,
no ACK, no report, or any other printed line with `--exit-on actionable`), `3` timeout.

With `--json`, the lines go to stderr and stdout gets one [JSON envelope](#json-output) when `watch` ends. Example
from a test run with `--timeout 1`:

```json
{"schema": 1, "ok": true, "result": {"attempt": "CTL-20261107.a1", "name": "claude-ctl-a1", "outcome": "timeout", "phase": "no_ack", "ack_state": "unknown", "detail": "ACK unknown: no readable transcript (the screen is never ACK evidence)", "timed_out": true}}
```

| Field | Type | Meaning |
|---|---|---|
| `attempt`, `name` | string | The hand-off (`name` may be `null` for an adopted pane without a name). |
| `outcome` | string | How `watch` ended, one value per exit code: `completed` (0), `gone` or `closed` (1), `actionable` (2), `timeout` (3). |
| `phase` | string | The hand-off's phase when `watch` decided to end (see [reference.md](reference.md)). A phase another process records after that decision is not in the result, so `outcome` and `phase` always agree. |
| `ack_state` | string or null | `absent` or `unknown` after a `no_ack`, else `null`. |
| `detail` | string or null | The detail of that phase, or `null`. |
| `timed_out` | boolean | `true` when `--timeout` ended it. |

A hand-off that is not in the ledger gives exit `1` and an error envelope with `error.code` `not_found`.

### status

```
handoffs status [--json]
```

Prints the board as text: every agent Herdr knows about, grouped into ATTENTION, WORKING and READY / FINISHED,
with subagents under their parent and each subagent's current action in the DETAIL column. Example
(trimmed, `"glyphs": "geo"`):

```
Agents · 8 · 0 need you                                                    20:56:43  14/12

READY / FINISHED (7)
  AGENT              KIND   ATTEMPT                STATE       AGE  DETAIL
✓ codex-perf-a1      codex  PERF-20261213.a1       done      26.7h  ACK ✓ · 23.4k out · 12 min
✕ codex-knowledge-a1 codex  KNOWLEDGE.a1           failed    30.5h  gone · agent not found
```

`--json` prints a document with `schema` (1), `ledger` (path), `ledger_stats` and `handoffs` (one object per
row). The fields are listed in [reference.md](reference.md#status---json).

### reply

```
handoffs reply <attempt|name|pane> [--json]
```

Prints the agent's last reply from its transcript, after a `[<source>]` line that names the transcript file.
When the transcript has no reply, it prints the pane's recent screen text instead and labels the source
`screen (...)`. Screen text is shown for reading only and never counts as the ACK. With `--json`:
`{"source": "...", "text": "..."}`. The agent must still be live in Herdr.

### usage

```
handoffs usage <attempt|name|pane> [--json]
```

Reads the transcript and prints one line that starts with the agent kind, for example:

```
codex gpt-6.2-astra medium · 23.4k out · 12 min · input 5,133,530
```

For Codex the line ends with the 5-hour and 7-day limits. When the agent is gone, the last usage stored in the
ledger is shown. `--json` prints the usage object (fields in
[reference.md](reference.md#usage---json)).

### prompt

```
handoffs prompt <attempt> [--json]
```

Sends the stored prompt to a hand-off that `start` recorded as `startup_blocked`. `<attempt>` must be the exact
attempt ID (names and panes are not accepted). It sends only when the live pane, tab, workspace and agent name still
match the record and the agent is `idle` or `done`.

| Result | Output | Exit code |
|---|---|---|
| Sent | `PROMPTED <attempt>` | `0` |
| Already sent, or the hand-off changed while checking | `NOT SENT <attempt>: <reason>` | `0` |
| Refused (unknown attempt, adopted pane, not `startup_blocked`, agent not ready, identity changed, no stored prompt) | `handoffs prompt: <reason>` on stderr | `1` |

With `--json` it prints a [JSON envelope](#json-output) instead. Example from a test run, for a second call:

```json
{"schema": 1, "ok": true, "result": {"attempt": "CTL-20261107.a1", "sent": false, "reason": "CTL-20261107.a1 was already prompted at 2026-12-15T00:25:37.575-03:00"}}
```

`result` has `attempt` (string), `sent` (boolean) and `reason` (string, or `null` when sent). A refusal gives an
error envelope with `error.code` `action_failed` and exit `1`.

### close

```
handoffs close [--yes]
```

Lists the completed hand-offs whose tabs the plugin created, and checks each one against Herdr right before
closing: workspace, tab, root pane and agent name must match, and the tab must hold no other pane. Without
`--yes` it only prints the list and `(dry run: pass --yes to close the matching ones)`. Adopted tabs are never
closed.

### import-v0

```
handoffs import-v0 [--dry-run] [--from PATH]
```

Copies hand-offs from a v0 ledger (`ledger.jsonl` in the state directory, or `--from PATH`) into the v1 ledger and
prints a JSON summary. The v0 file is only read. Attempts already in v1 are skipped, so running it twice adds
nothing.

| Field | Type | Meaning |
|---|---|---|
| `attempts` | array of strings | Attempt IDs copied (or that would be copied with `--dry-run`), sorted. |
| `records` | integer | v1 records written (or that would be written). |
| `unreadable_v0_lines` | integer | v0 lines that were not valid JSON records. |
| `v0_path` | string | The v0 file read. |
| `dry_run` | boolean | `true` with `--dry-run`. |

## Commands Herdr and the agents run

You do not run these by hand. They are listed so you can read the manifest (`herdr-plugin.toml`) and the agent
hook configs.

| Command | Run by | What it does |
|---|---|---|
| `startup` | Herdr, when its server starts | Rebuild every hand-off's sidebar tokens from the ledger (Herdr does not keep them across restarts) and start the spinner when it is configured. |
| `refresh` | the `refresh` action | Recheck every hand-off. Same as `startup` without starting background processes. |
| `hook` | Herdr pane and tab events | Record the new status of a tracked pane and start its observer on idle or done. Panes the ledger does not track cost one file read. |
| `observe <attempt>` | `hook` | The detached per-attempt observer. One per attempt. |
| `jump` | the `jump` action | Focus the hand-off that needs you most, else any blocked agent. |
| `view` | the `view` action | Toggle Herdr's agent panel between your default view and one that puts hand-offs and blocked agents first. |
| `board`, `reply-popup`, `start-popup`, `close-popup` | the plugin's popup panes | The board, the last reply, the start dialog and the close dialog. |
| `tabbar` | a `tab_bar_right` command entry | One line: who needs you and how many agents work. |
| `spinner [--stop]` | `startup` | Animate the icon of working agents (config `spinner`). `--stop` ends it and restores the static icons. Exit code `1` when no spinner was stopped. |
| `agent-hook` | Claude Code, Codex and Antigravity CLI hooks | Read one hook payload on stdin and update the subagent and action tokens of the agent's pane. |
| `statusline` | Claude Code's `statusLine` | Read Claude's status line input on stdin and print one line (see below). Creates no files. |

`statusline` prints context use and the 5-hour window (and the 7-day window from 50 %) from Claude's own input,
then the first other agent that needs you, how many agents work, and this pane's subagents:

```
ctx 42% · 5h 23% · ◆ rev needs you +1 · ● 3 · 2 sub
```

When Herdr does not answer within one second, the part after the context and limits is left out.

## Exit codes and errors

| Code | Meaning |
|---|---|
| `0` | Success. |
| `1` | A Herdr, ledger or input error. The message goes to stderr as `handoffs <command>: <error>`. With `--json`, `start`, `watch` and `prompt` also print an error envelope on stdout. |
| `2` | Bad arguments (usage error; with `--json`, also a `usage_error` envelope on stdout), or the command-specific meaning above (`start`, `watch`). |
| `3` | `watch --timeout` passed. |

## Helper scripts

### bin/install-agent-hooks

```
python3 bin/install-agent-hooks [--status | --uninstall] [--statusline] [--dry-run]
                                [--claude PATH] [--codex PATH] [--agy PATH]
```

Adds `handoffs agent-hook` to the agents' hook configs, next to Herdr's own hooks:

| Agent | Default file | Events |
|---|---|---|
| Claude Code | `~/.claude/settings.json` | SubagentStart, SubagentStop, PreToolUse, Stop, Notification |
| Codex | `~/.codex/hooks.json` | SubagentStart, SubagentStop, PreToolUse, Stop |
| Antigravity CLI | `~/.gemini/config/hooks.json` | a `handoffs` group with PreToolUse and Stop |

| Option | Meaning |
|---|---|
| `--status` | Show what is installed in each file. Changes nothing. |
| `--uninstall` | Remove exactly what an earlier install added. |
| `--statusline` | Also set Claude Code's `statusLine` to `handoffs statusline`, only when none is set or it is already ours. |
| `--dry-run` | Print what would change. |
| `--claude`, `--codex`, `--agy` | Use this file instead of the default. Naming one limits the run to the files you name. |

A file whose folder does not exist is skipped. A symlinked file is edited at its target. Every changed file is
backed up first as `<file>.handoffs-<UTC time>-<pid>-<n>.bak`. Running it twice changes nothing. The hooks do
nothing until the plugin config turns on `agent_tree`, `agent_action` or `notify_audit`. Codex asks you to trust new
hooks the next time it starts.

### bin/notify-report

```
python3 bin/notify-report [--since TIME] [--json] [--file PATH]...
```

Reads the notification audit log (config `notify_audit`) and prints, per agent kind and change (`needs you`,
`turn done`, `exit`), how many changes Herdr reported and which of them also got a plugin notification, a native
Claude Code notification, both or neither. Notifications with no matching Herdr change are listed separately.
`--since` counts only changes from an ISO 8601 time on (earlier records are still read, so a notification is never
credited to the wrong change). `--file` reads other log files (repeatable; default: `notify-audit.jsonl.1` and
`notify-audit.jsonl` in the state directory). It only reads. Exit codes: `0` success, `2` when `--since` is not an
ISO 8601 time.

`--json` prints one object:

| Field | Type | Meaning |
|---|---|---|
| `matrix` | object | `{<agent kind>: {<change>: {"herdr", "plugin", "native", "both", "herdr only", "repeats"}}}`, each an integer count. |
| `unmatched` | array | Notifications with no matching Herdr change: `{"src", "pane", "kind", "what", "t"}`. |
| `alerts` | object | How many changes had 1, 2 or 3 sources (Herdr, plugin, native), keyed `"1"`, `"2"`, `"3"`. |
| `records` | integer | Audit records counted (from `--since` on). |
