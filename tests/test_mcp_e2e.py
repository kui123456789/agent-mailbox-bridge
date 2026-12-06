#!/usr/bin/env python3
"""End-to-end stdio JSON-RPC 2.0 MCP tests across Claude, Codex, and Antigravity,
security/protocol regression checks, and official Cage plugin validation."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CAGE_PLUGIN_DIR = REPO_ROOT / "cage-plugin" / "agent-bridge"
CAGE_SERVER = CAGE_PLUGIN_DIR / "server.py"
HOST_SERVER = REPO_ROOT / "host-mcp" / "server.py"


class StdioMCPClient:
    def __init__(self, cmd: list[str], env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self._id = 0

    def send_raw(self, raw_line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(raw_line + "\n")
        self.proc.stdin.flush()

    def read_response(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read() if self.proc.stderr else ""
            raise RuntimeError(f"MCP process exited prematurely. stderr={stderr}")
        return json.loads(line)

    def request(self, method: str, params: Any = None) -> dict[str, Any]:
        self._id += 1
        req: dict[str, Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            req["params"] = params
        self.send_raw(json.dumps(req, ensure_ascii=False))
        return self.read_response()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(json.dumps(msg, ensure_ascii=False))

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        resp = self.request("tools/call", {"name": name, "arguments": arguments})
        result = resp["result"]
        payload = json.loads(result["content"][0]["text"])
        return bool(result.get("isError", False)), payload

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        self.proc.wait(timeout=5)
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()


class TestMCPE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_dir = self.root / "mailbox"
        self.shared_dir = self.root / "shared_repo"
        self.shared_dir.mkdir(parents=True)
        self.base_env = os.environ.copy()
        self.base_env["AGENT_MAILBOX_DIR"] = str(self.db_dir)
        self.base_env["AGENT_MAILBOX_SHARED_ROOTS"] = str(self.shared_dir)
        self.base_env["AGENT_MAILBOX_MAX_AUTO_TURNS"] = "4"
        self.base_env["AGENT_MAILBOX_CLAUDE_COOLDOWN_SEC"] = "0"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_three_agent_stdio_roundtrip_and_nonblocking_wait(self) -> None:
        # Even if ambient AGENT_MAILBOX_ROLE=user is set, Cage entrypoint MUST stay pinned to 'claude'
        cage_env = self.base_env.copy()
        cage_env["AGENT_MAILBOX_ROLE"] = "user"
        claude = StdioMCPClient([sys.executable, str(CAGE_SERVER)], cage_env)
        codex = StdioMCPClient([sys.executable, str(HOST_SERVER), "--role", "codex"], self.base_env)
        agy = StdioMCPClient([sys.executable, str(HOST_SERVER), "--role", "antigravity"], self.base_env)
        try:
            for client in (claude, codex, agy):
                init = client.request(
                    "initialize",
                    {"protocolVersion": "9999-01-01", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
                )
                # Unsupported requested protocol version negotiates back to server default
                self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
                client.notify("notifications/initialized")
                ping = client.request("ping")
                self.assertEqual(ping["result"], {})

            # Host endpoints must NOT expose bridge_reset_thread_guard
            codex_tools = [t["name"] for t in codex.request("tools/list")["result"]["tools"]]
            claude_tools = [t["name"] for t in claude.request("tools/list")["result"]["tools"]]
            self.assertNotIn("bridge_reset_thread_guard", codex_tools)
            self.assertIn("bridge_reset_thread_guard", claude_tools)

            # Attempting to call guard reset directly on host endpoint must fail
            is_err, err_body = codex.call_tool("bridge_reset_thread_guard", {"thread_id": "thr_dummy"})
            self.assertTrue(is_err)
            self.assertEqual(err_body["error"], "forbidden")

            # Strict boolean check rejects string "false" for mark_read
            is_err, bool_err = codex.call_tool("bridge_check_inbox", {"mark_read": "false"})
            self.assertTrue(is_err)
            self.assertEqual(bool_err["error"], "invalid_argument")

            # 1. Claude sends a handoff with shared file attachment to Codex
            spec_file = self.shared_dir / "design.md"
            spec_file.write_text("# Spec\n", encoding="utf-8")
            is_err, sent = claude.call_tool(
                "bridge_send_message",
                {
                    "to": "codex",
                    "type": "handoff",
                    "subject": "Implement auth middleware",
                    "body": "Please implement the middleware per design.md.",
                    "attachment_path": str(spec_file),
                },
            )
            self.assertFalse(is_err)
            # Confirm role stayed hardcoded to 'claude' despite ambient AGENT_MAILBOX_ROLE=user
            self.assertEqual(sent["from"], "claude")
            tid = sent["thread_id"]

            # 2. Codex checks inbox and forwards a question to Antigravity
            is_err, inbox_c = codex.call_tool("bridge_check_inbox", {"mark_read": True})
            self.assertFalse(is_err)
            self.assertEqual(inbox_c["count"], 1)
            self.assertEqual(inbox_c["messages"][0]["from"], "claude")

            is_err, _ = codex.call_tool(
                "bridge_send_message",
                {
                    "to": "antigravity",
                    "type": "question",
                    "thread_id": tid,
                    "subject": "Need browser test check",
                    "body": "Can you verify the login page after middleware lands?",
                },
            )
            self.assertFalse(is_err)

            # 3. Non-blocking wait check: start wait_message(timeout=3) on claude,
            # send ping immediately, and verify ping replies before wait finishes.
            claude.send_raw(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 9001,
                        "method": "tools/call",
                        "params": {"name": "bridge_wait_message", "arguments": {"thread_id": tid, "timeout_sec": 3, "mark_read": True}},
                    }
                )
            )
            t0 = time.monotonic()
            claude.send_raw(json.dumps({"jsonrpc": "2.0", "id": 9002, "method": "ping"}))
            first_reply = claude.read_response()
            self.assertEqual(first_reply["id"], 9002)
            self.assertLess(time.monotonic() - t0, 1.5)

            # Now Antigravity replies back to Claude, waking wait_message
            is_err, reply_to_claude = agy.call_tool(
                "bridge_reply_message",
                {
                    "message_id": sent["message_id"],
                    "body": "Codex and I synced; ready for your final review.",
                },
            )
            self.assertFalse(is_err)
            self.assertEqual(reply_to_claude["to"], "claude")

            wait_reply = claude.read_response()
            self.assertEqual(wait_reply["id"], 9001)
            waited = json.loads(wait_reply["result"]["content"][0]["text"])
            self.assertFalse(waited["timed_out"])
            self.assertEqual(waited["count"], 1)
            self.assertEqual(waited["messages"][0]["from"], "antigravity")
        finally:
            claude.close()
            codex.close()
            agy.close()

    def test_protocol_resilience_and_host_cli_hardening(self) -> None:
        # Host CLI must reject user role, invalid env role, and removed --resume-thread option
        bad_role = subprocess.run(
            [sys.executable, str(HOST_SERVER), "--role", "user"],
            capture_output=True,
            text=True,
            env=self.base_env,
        )
        self.assertNotEqual(bad_role.returncode, 0)

        bad_env = self.base_env.copy()
        bad_env["AGENT_MAILBOX_ROLE"] = "typo_role"
        bad_env_proc = subprocess.run(
            [sys.executable, str(HOST_SERVER)],
            capture_output=True,
            text=True,
            env=bad_env,
        )
        self.assertEqual(bad_env_proc.returncode, 2)

        no_resume = subprocess.run(
            [sys.executable, str(HOST_SERVER), "--resume-thread", "thr_123456"],
            capture_output=True,
            text=True,
            env=self.base_env,
        )
        self.assertNotEqual(no_resume.returncode, 0)

        # Protocol resilience: invalid params, explicit null params, unpaired surrogate id & body,
        # concurrent wait cap, and cancellation must NOT kill stdio process
        codex = StdioMCPClient([sys.executable, str(HOST_SERVER), "--role", "codex"], self.base_env)
        try:
            # Invalid params (list instead of object) -> -32602
            bad_init = codex.request("initialize", ["not", "an", "object"])
            self.assertEqual(bad_init["error"]["code"], -32602)

            # Explicit params: null -> -32602
            codex.send_raw('{"jsonrpc":"2.0","id":49,"method":"ping","params":null}')
            null_params = codex.read_response()
            self.assertEqual(null_params["error"]["code"], -32602)

            # Missing jsonrpc field -> -32600
            codex.send_raw(json.dumps({"id": 50, "method": "ping"}))
            bad_env_reply = codex.read_response()
            self.assertEqual(bad_env_reply["error"]["code"], -32600)

            # Unpaired surrogate in request id -> -32600 with id=null, process survives
            codex.send_raw('{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}')
            bad_id_reply = codex.read_response()
            self.assertIsNone(bad_id_reply["id"])
            self.assertEqual(bad_id_reply["error"]["code"], -32600)

            # Unpaired Unicode surrogate in JSON string must return invalid_argument, not crash
            codex.send_raw('{"jsonrpc":"2.0","id":51,"method":"tools/call","params":{"name":"bridge_send_message","arguments":{"to":"antigravity","subject":"s","body":"\\ud800"}}}')
            surrogate_reply = codex.read_response()
            self.assertEqual(surrogate_reply["id"], 51)
            self.assertTrue(surrogate_reply["result"]["isError"])

            # Non-string thread_id in wait_message returns invalid_argument, not internal_error
            is_err, tid_err = codex.call_tool("bridge_wait_message", {"thread_id": 123, "timeout_sec": 1})
            self.assertTrue(is_err)
            self.assertEqual(tid_err["error"], "invalid_argument")

            # Concurrency limit (max 2 concurrent waits) rejects 3rd wait with too_many_waits,
            # and notifications/cancelled cleanly aborts active waits.
            for wid in (801, 802, 803):
                codex.send_raw(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": wid,
                            "method": "tools/call",
                            "params": {"name": "bridge_wait_message", "arguments": {"timeout_sec": 5}},
                        }
                    )
                )
            third_reply = codex.read_response()
            self.assertEqual(third_reply["id"], 803)
            self.assertTrue(third_reply["result"]["isError"])
            self.assertEqual(json.loads(third_reply["result"]["content"][0]["text"])["error"], "too_many_waits")

            # Cancel the 2 active waits
            codex.notify("notifications/cancelled", {"requestId": 801})
            codex.notify("notifications/cancelled", {"requestId": 802})

            # Process is still alive and serves subsequent ping
            alive = codex.request("ping")
            self.assertEqual(alive["result"], {})
        finally:
            codex.close()

    def test_orca_auto_wakeup_setting_behavior(self) -> None:
        env = self.base_env.copy()
        env["AGENT_MAILBOX_ORCA_CODEX_TARGET"] = "bot:codex"
        env["AGENT_MAILBOX_ORCA_EXE"] = str(self.root / "missing-orca.exe")
        claude = StdioMCPClient([sys.executable, str(CAGE_SERVER)], env)
        try:
            # Omitting wake_host_orca auto-attempts wakeup when target is configured
            is_err, res1 = claude.call_tool(
                "bridge_send_message",
                {"to": "codex", "subject": "Auto wake", "body": "ping"},
            )
            self.assertFalse(is_err)
            self.assertIn("orca_wakeup", res1)
            self.assertFalse(res1["orca_wakeup"]["attempted"])
            self.assertIn("not found", res1["orca_wakeup"]["reason"])

            # Explicitly passing wake_host_orca=False suppresses wakeup
            is_err, res2 = claude.call_tool(
                "bridge_send_message",
                {
                    "to": "codex",
                    "subject": "Silent send",
                    "body": "quiet",
                    "thread_id": res1["thread_id"],
                    "wake_host_orca": False,
                },
            )
            self.assertFalse(is_err)
            self.assertNotIn("orca_wakeup", res2)
        finally:
            claude.close()

    def test_official_cage_plugin_validator(self) -> None:
        validator_path = Path.home() / ".claude-cage" / "plugins" / "cage-plugin" / "server.py"
        if not validator_path.is_file():
            self.skipTest("Local Cage validator not installed")

        drafts_root = self.root / "drafts"
        draft_copy = drafts_root / "agent-bridge"
        shutil.copytree(
            CAGE_PLUGIN_DIR,
            draft_copy,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        if os.name == "nt":
            ext_path = draft_copy / "extension.json"
            ext_data = json.loads(ext_path.read_text(encoding="utf-8"))
            cmd = ext_data["contributes"]["mcpServers"][0]["command"]
            if cmd and cmd[0] == "python3":
                ext_data["contributes"]["mcpServers"][0]["command"] = [sys.executable, *cmd[1:]]
                ext_path.write_text(json.dumps(ext_data, indent=2) + "\n", encoding="utf-8")
        old_env = os.environ.get("PLUGIN_DRAFTS_DIR")
        os.environ["PLUGIN_DRAFTS_DIR"] = str(drafts_root)
        try:
            spec = importlib.util.spec_from_file_location("cage_plugin_validator", str(validator_path))
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            report = mod.run_validation("agent-bridge")
            self.assertTrue(report["ok"], f"Cage validation failed: {report}")
            self.assertEqual(report["errors"], [])
            self.assertEqual(report["warnings"], [])
            tool_names = [t["name"] for t in report["tools"]]
            self.assertIn("bridge_send_message", tool_names)
            self.assertIn("bridge_get_thread_messages", tool_names)
            self.assertIn("bridge_reset_thread_guard", tool_names)
        finally:
            if old_env is None:
                os.environ.pop("PLUGIN_DRAFTS_DIR", None)
            else:
                os.environ["PLUGIN_DRAFTS_DIR"] = old_env


if __name__ == "__main__":
    unittest.main()
