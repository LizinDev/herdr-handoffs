"""handoffs: a Herdr plugin for watched hand-offs between agents (prototype, stdlib only).

Modules:
    herdr        CLI and socket client (the only place that talks to Herdr)
    paths        state/config locations shared by the plugin and the parent session
    ledger       hand-off ledger v1 (append-only JSONL, schema 1) and the read-only v0 importer
    transcripts  Claude/Codex transcripts: last reply, ACK, tokens, time, Codex limits
    assess       the phase of one hand-off (needs_user, limited, no_ack, completed, ...): a pure decision
    observer     the event-complete per-attempt observer (debounce from idle, bounded terminal result)
    display      sidebar tokens, state labels, notifications (presentation only)
    brief        attempt ID, ACK line and report path from a brief file
    hook         Herdr event hook and the startup refresh
    watch        event-driven hand-off watcher for the parent session (actionable lines only)
    board        text board and its curses popup
    cli          the `handoffs` command
"""

PLUGIN_ID = "agent.handoffs"
SOURCE = "plugin:" + PLUGIN_ID
