#!/usr/bin/env python3
"""Cage host-side MCP entrypoint (strictly pinned to identity: claude).

Policy authority:
- Cage plugin settings (AGENT_MAILBOX_MAX_AUTO_TURNS, AGENT_MAILBOX_CLAUDE_COOLDOWN_SEC)
  are persisted into the shared SQLite mailbox as authoritative guardrails so host
  endpoints (Codex / Antigravity) enforce the exact same limits.
- Sender role is strictly hardcoded to 'claude' so ambient env variables cannot elevate it to 'user'.
"""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from mailbox_core import MailboxStore  # noqa: E402
from mcp_runtime import BridgeMCPServer  # noqa: E402


def main() -> None:
    store = MailboxStore(policy_authoritative=True)
    server = BridgeMCPServer(
        server_name="agent-bridge",
        default_role="claude",
        store=store,
        allow_app_reset=True,
    )
    server.serve_stdio()


if __name__ == "__main__":
    main()
