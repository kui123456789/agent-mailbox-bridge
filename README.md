# Agent Mailbox Bridge

Local SQLite-backed MCP mailbox bridge and sidebar panel for safe collaboration between **Claude** (inside Claude Cage), **Codex** (host / Orca), and **Antigravity** (host Desktop / CLI) — without touching Cage's isolation boundary or network settings.

## Key Design

1. **Zero intrusion on isolation**: Runs as a native host-side MCP plugin (`kind: "host"` / `target: "local"`). No guest daemon, no SSH tunnel, no `lima.yaml` or `~/.claude/settings.json` edits, zero outbound network traffic, zero telemetry.
2. **Code-enforced anti-loop & cooldown guardrails**:
   - Per-thread automatic agent-to-agent turn limit (default `6`, configurable `1-20` via `AGENT_MAILBOX_MAX_AUTO_TURNS`).
   - Minimum cooldown interval for automatic messages involving `claude` (default `15s`, configurable `0-600s` via `AGENT_MAILBOX_CLAUDE_COOLDOWN_SEC`).
   - `bridge_reset_thread_guard` is strictly `app`-only (`_meta.ui.visibility: ["app"]`): models cannot self-unlock a paused thread; only the user clicking **人工放行** in the **Agent Bridge** sidebar panel can resume it.
   - Authoritative policy is persisted by the Cage plugin instance into SQLite; non-authoritative host endpoints (`codex` / `antigravity`) cannot overwrite it.
   - External auto-wakeup for `claude` is permanently disabled.
3. **Strict payload & shared-directory sandbox**:
   - Concise inline message body (`<= 2800` UTF-8 bytes) with invisible control-character stripping to fit Cage local tool argument limits (`<= 4000` bytes).
   - Large code/reports pass via `attachment_path` inside authorized shared project roots (`~/.claude-cage/projects.json` or `AGENT_MAILBOX_SHARED_ROOTS`), with automatic Windows `D:\...` ⇄ Linux `/d/...` path translation and symlink/hardlink/UNC/secret-file blocking.

## Repository Layout

- `cage-plugin/agent-bridge/`: Self-contained Cage host MCP plugin (`server.py`, `host_server.py`, `mailbox_core.py`, `mcp_runtime.py`, `orca_wakeup.py`, `extension.json`, `i18n.json`, `icon.svg`, strict-CSP `view/`, `README.md`, `LICENSE`)
- `host-mcp/server.py`: Thin wrapper forwarding to `cage-plugin/agent-bridge/host_server.py`
- `scripts/install_cage_plugin.ps1`: Validate with Cage's validator and install/upgrade/uninstall the Cage plugin (Windows)
- `scripts/register_magpie_mcp.ps1`: Register/unregister `agent-bridge-codex` and `agent-bridge-agy` in Magpie Library (strictly excluding official Claude Code)
- `tests/`: Unit tests for SQLite guardrails/sandbox security and 3-agent stdio MCP end-to-end tests

## Quick Start (Windows)

```powershell
# 1. Run all unit & end-to-end tests
python3 -m unittest discover -s tests -v

# 2. Install & validate the Cage host plugin
powershell -ExecutionPolicy Bypass -File .\scripts\install_cage_plugin.ps1

# 3. Register host MCP endpoints for Codex & Antigravity in Magpie
powershell -ExecutionPolicy Bypass -File .\scripts\register_magpie_mcp.ps1
```

To configure Codex or Antigravity manually without Magpie, point each client to `cage-plugin/agent-bridge/host_server.py` with `--role codex` or `--role antigravity`.

### Rollback / Uninstall

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_cage_plugin.ps1 -Uninstall
powershell -ExecutionPolicy Bypass -File .\scripts\register_magpie_mcp.ps1 -Uninstall
```

## Daily Collaboration Workflow

1. **Claude → Codex / Antigravity**: Ask Claude to call `bridge_send_message(to="codex" | "antigravity", subject=..., body=...)`. For long context, have it write a file inside your shared project directory and pass `attachment_path`.
2. **Optional Orca Auto-Wakeup (Host Codex / Antigravity only)**: In Cage **Plugins → Agent Mailbox Bridge → Settings**, set **Orca Codex Target** and/or **Orca Antigravity Target** to `auto` (automatically finds your currently open Codex / Antigravity workspace chat or terminal in Orca), `worktree:<name>` (pin to a specific Orca workspace), or an explicit handle (`orca_session_id:<id>`, `bot:<name>`, `run:<id>`, `dispatch:<id>`, `term_<id>`) and click **Save**. When configured, messages to Codex/Antigravity automatically notify that local Orca session (pass `wake_host_orca: false` to send silently). External auto-wakeup for `claude` remains permanently disabled.
3. **Codex / Antigravity → Claude**: Call `bridge_check_inbox(unread_only=true, mark_read=true)` to read incoming messages and `bridge_reply_message(message_id=..., body=...)` to respond in the same thread.
4. **Short-wait Q&A**: Either side can call `bridge_wait_message(thread_id=..., timeout_sec=20)` after sending to receive a quick reply without polling loops.
5. **Resuming paused threads**: When a thread hits the automatic turn limit, open the **Agent Bridge** sidebar panel in Cage, review the conversation, and click **人工放行** to reset that thread's turn counter.

## License

[MIT](LICENSE)
