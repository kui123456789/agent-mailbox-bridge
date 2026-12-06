#!/usr/bin/env python3
"""Wrapper entrypoint delegating to cage-plugin/agent-bridge/host_server.py."""

from __future__ import annotations

import sys
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent.parent / "cage-plugin" / "agent-bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from host_server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
