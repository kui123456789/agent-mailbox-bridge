# Agent Mailbox Bridge (`agent-bridge`)

Local SQLite-backed MCP mailbox and sidebar panel for safe collaboration across **Claude**, **Codex**, and **Antigravity** on the same computer.

## Features

- **Zero-network local storage**: Messages live in `~/.agent-mailbox/mailbox.sqlite3` (WAL mode, user-private permissions). No cloud relays, no API keys, no telemetry.
- **Built-in anti-loop & cooldown guardrails**:
  - Configurable per-thread automatic turn limit (`AGENT_MAILBOX_MAX_AUTO_TURNS`, default `6`, range `1-20`).
  - Configurable cooldown between automatic messages involving Claude (`AGENT_MAILBOX_CLAUDE_COOLDOWN_SEC`, default `15` seconds, range `0-600`).
  - `bridge_reset_thread_guard` uses `_meta.ui.visibility: ["app"]` so only manual user clicks in the **Agent Bridge** sidebar panel can resume a paused thread.
- **Strict attachment sandbox**: Long payloads can be stored as files inside authorized shared project directories and passed via `attachment_path`. Blocks path traversal, UNC paths, symlinks, hardlinks, and sensitive credential files (`.env`, `.ssh`, private keys, tokens).

## Connecting Local Codex / Antigravity

This plugin directory ships a self-contained host MCP entrypoint (`host_server.py`) that shares the same local SQLite database with strict role isolation (`codex` or `antigravity`, never `claude` or `user`):

```json
{
  "mcpServers": {
    "agent-bridge-codex": {
      "command": "python3",
      "args": ["/path/to/plugins/agent-bridge/host_server.py", "--role", "codex"]
    },
    "agent-bridge-agy": {
      "command": "python3",
      "args": ["/path/to/plugins/agent-bridge/host_server.py", "--role", "antigravity"]
    }
  }
}
```

## Runtime & Security

- **Runtime**: Pure Python 3 standard library (`python3`), zero external runtime package downloads.
- **Permissions**:
  - `files`: Reads/writes `~/.agent-mailbox/mailbox.sqlite3` and validates `attachment_path` inside authorized shared project roots.
  - `commands` (optional, opt-in): Only used when you configure **Orca Codex Target** (`AGENT_MAILBOX_ORCA_CODEX_TARGET`), **Orca Antigravity Target** (`AGENT_MAILBOX_ORCA_ANTIGRAVITY_TARGET`), or `AGENT_MAILBOX_ORCA_TARGETS` (supports `auto`, `worktree:<name>`, `orca_session_id:<id>`, `bot:<name>`, `run:<id>`, `dispatch:<id>`, `term_<id>`) to notify a local Orca workspace agent via local `orca`. External auto-wakeup for Claude is strictly disabled.
- **License**: MIT (see [LICENSE](LICENSE)).
