#!/usr/bin/env python3
"""Host-side shared MCP entrypoint for local Codex and Antigravity clients.

Security policy:
- Model endpoints are strictly limited to 'codex' and 'antigravity' (never 'user' or 'claude').
- Anti-loop thread guard reset is completely disabled on the host endpoint; manual resume is
  performed exclusively through the sidebar UI (app-only visibility).
- Non-authoritative host instances never overwrite the authoritative guard policy in SQLite.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from mailbox_core import MailboxStore  # noqa: E402
from mcp_runtime import BridgeMCPServer  # noqa: E402

ALLOWED_HOST_MODEL_ROLES = ("codex", "antigravity")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Host MCP server for Agent Mailbox Bridge (Codex / Antigravity)."
    )
    parser.add_argument(
        "--role",
        choices=list(ALLOWED_HOST_MODEL_ROLES),
        default=None,
        help="Default sender/recipient role (codex or antigravity). Overrides AGENT_MAILBOX_ROLE.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)

    raw_role = args.role if args.role is not None else os.environ.get("AGENT_MAILBOX_ROLE", "codex").strip()
    if raw_role not in ALLOWED_HOST_MODEL_ROLES:
        sys.stderr.write(
            f"Invalid host MCP role '{raw_role}'. Allowed roles: {', '.join(ALLOWED_HOST_MODEL_ROLES)}.\n"
        )
        return 2

    store = MailboxStore(policy_authoritative=False)
    server = BridgeMCPServer(
        server_name=f"agent-bridge-{raw_role}",
        default_role=raw_role,
        store=store,
        allow_app_reset=False,
    )
    server.serve_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
