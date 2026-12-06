#!/usr/bin/env python3
"""Minimal strict JSON-RPC 2.0 stdio MCP server runtime for Agent Mailbox Bridge."""

from __future__ import annotations

import json
import sys
import threading
from typing import Any

from mailbox_core import MailboxError, MailboxStore, VALID_ROLES, VALID_TYPES
from orca_wakeup import notify_host_orca, resolve_trusted_target

SERVER_VERSION = "0.1.0"
MAX_TOTAL_ARGS_BYTES = 3800
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05",)
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
MAX_CONCURRENT_WAITS = 2


def _require_bool(args: dict[str, Any], key: str, default: bool) -> bool:
    if key not in args or args[key] is None:
        return default
    val = args[key]
    if not isinstance(val, bool):
        raise MailboxError("invalid_argument", f"{key} must be a boolean")
    return val


def _require_optional_bool(args: dict[str, Any], key: str) -> bool | None:
    if key not in args or args[key] is None:
        return None
    val = args[key]
    if not isinstance(val, bool):
        raise MailboxError("invalid_argument", f"{key} must be a boolean")
    return val


def _require_optional_str(args: dict[str, Any], key: str) -> str | None:
    if key not in args or args[key] is None:
        return None
    val = args[key]
    if not isinstance(val, str):
        raise MailboxError("invalid_argument", f"{key} must be a string")
    return val


def _is_valid_rpc_id(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return True
    if isinstance(val, str):
        try:
            val.encode("utf-8")
            return True
        except UnicodeEncodeError:
            return False
    return False


def build_tools(default_role: str, include_app_guard_reset: bool = True) -> list[dict[str, Any]]:
    other_roles = [r for r in VALID_ROLES if r != default_role]
    tools: list[dict[str, Any]] = [
        {
            "name": "bridge_send_message",
            "description": (
                "Send a collaboration message to another local agent (codex, antigravity, claude, or user). "
                "Keep inline body concise (<=2800 UTF-8 bytes); write long content to a file inside a shared "
                "project directory and pass attachment_path."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["to", "subject", "body"],
                "properties": {
                    "to": {
                        "type": "string",
                        "enum": other_roles,
                        "description": "Recipient agent role.",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Short message title (<=240 bytes).",
                    },
                    "body": {
                        "type": "string",
                        "description": "Concise message body (<=2800 bytes).",
                    },
                    "type": {
                        "type": "string",
                        "enum": list(VALID_TYPES),
                        "description": "Message intent: question, handoff, review_request, reply, or status.",
                    },
                    "thread_id": {
                        "type": "string",
                        "description": "Optional existing thread_id to continue.",
                    },
                    "attachment_path": {
                        "type": "string",
                        "description": "Optional path to a file inside an authorized shared project directory.",
                    },
                    "wake_host_orca": {
                        "type": "boolean",
                        "description": "Optional override to notify (true) or skip notifying (false) a host-configured Orca target for codex/antigravity (never claude). Auto-notifies when a target is configured and omitted.",
                    },
                },
            },
            "_meta": {"ui": {"visibility": ["model", "app"]}},
        },
        {
            "name": "bridge_check_inbox",
            "description": "Read unread or historical collaboration messages addressed to the current agent.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "unread_only": {
                        "type": "boolean",
                        "description": "Return only unread messages (default true).",
                    },
                    "thread_id": {
                        "type": "string",
                        "description": "Optional filter by thread_id.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "description": "Maximum number of messages to return (default 10).",
                    },
                    "mark_read": {
                        "type": "boolean",
                        "description": "Mark returned unread messages as read (default false).",
                    },
                    "before_ts": {
                        "type": "number",
                        "description": "Optional pagination cursor for historical queries (unread_only=false).",
                    },
                },
            },
            "_meta": {"ui": {"visibility": ["model", "app"]}},
        },
        {
            "name": "bridge_reply_message",
            "description": "Reply directly to a received message by message_id in the same thread.",
            "inputSchema": {
                "type": "object",
                "required": ["message_id", "body"],
                "properties": {
                    "message_id": {
                        "type": "string",
                        "description": "ID of the message being answered.",
                    },
                    "body": {
                        "type": "string",
                        "description": "Concise reply body (<=2800 bytes).",
                    },
                    "attachment_path": {
                        "type": "string",
                        "description": "Optional path to a file inside an authorized shared project directory.",
                    },
                    "wake_host_orca": {
                        "type": "boolean",
                        "description": "Optional override to notify (true) or skip notifying (false) a host-configured Orca target for codex/antigravity (never claude). Auto-notifies when a target is configured and omitted.",
                    },
                },
            },
            "_meta": {"ui": {"visibility": ["model", "app"]}},
        },
        {
            "name": "bridge_wait_message",
            "description": "Wait briefly (up to 30 seconds) for a new unread message in the inbox or a specific thread.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {
                        "type": "string",
                        "description": "Optional thread_id to wait on.",
                    },
                    "timeout_sec": {
                        "type": "number",
                        "minimum": 1,
                        "maximum": 30,
                        "description": "Maximum wait duration in seconds (default 20, max 30).",
                    },
                    "mark_read": {
                        "type": "boolean",
                        "description": "Mark received messages as read (default true).",
                    },
                },
            },
            "_meta": {"ui": {"visibility": ["model"]}},
        },
        {
            "name": "bridge_list_threads",
            "description": "List recent collaboration threads, unread counts, and anti-loop guard status.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "description": "Maximum threads to return (default 20).",
                    },
                    "only_locked": {
                        "type": "boolean",
                        "description": "If true, return only paused/locked threads.",
                    },
                },
            },
            "_meta": {"ui": {"visibility": ["model", "app"]}},
        },
        {
            "name": "bridge_get_thread_messages",
            "description": "Read full message history for a specific collaboration thread.",
            "inputSchema": {
                "type": "object",
                "required": ["thread_id"],
                "properties": {
                    "thread_id": {
                        "type": "string",
                        "description": "Thread ID to inspect.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "description": "Maximum messages to return (default 50).",
                    },
                },
            },
            "_meta": {"ui": {"visibility": ["model", "app"]}},
        },
    ]

    if include_app_guard_reset:
        # Strictly app-only visibility so Cage's gateway blocks model calls to this tool.
        tools.append(
            {
                "name": "bridge_reset_thread_guard",
                "description": "Resume a paused thread after manual user review (UI action only).",
                "inputSchema": {
                    "type": "object",
                    "required": ["thread_id"],
                    "properties": {
                        "thread_id": {
                            "type": "string",
                            "description": "Thread ID to resume.",
                        }
                    },
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            }
        )
    return tools


def ok_json(payload: Any) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, indent=2, ensure_ascii=False),
            }
        ]
    }


def err_json(code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"ok": False, "error": code, "message": message}
    if details:
        body["details"] = details
    return {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": json.dumps(body, indent=2, ensure_ascii=False),
            }
        ],
    }


class BridgeMCPServer:
    def __init__(
        self,
        *,
        server_name: str,
        default_role: str,
        store: MailboxStore | None = None,
        allow_app_reset: bool = True,
    ) -> None:
        self.server_name = server_name
        self.default_role = default_role
        self.store = store or MailboxStore()
        self.allow_app_reset = allow_app_reset
        self.tools = build_tools(default_role, include_app_guard_reset=allow_app_reset)
        self._write_lock = threading.Lock()
        self._wait_lock = threading.Lock()
        self._active_waits: dict[Any, threading.Event] = {}

    def handle_tool_call(self, name: str, arguments: Any, cancel_event: threading.Event | None = None) -> dict[str, Any]:
        if arguments is None:
            args: dict[str, Any] = {}
        elif isinstance(arguments, dict):
            args = arguments
        else:
            return err_json("invalid_argument", "arguments must be a JSON object")

        try:
            raw_size = len(json.dumps(args, ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError, UnicodeEncodeError):
            return err_json("invalid_argument", "arguments contain unencodable values or invalid Unicode surrogates")
        if raw_size > MAX_TOTAL_ARGS_BYTES:
            return err_json(
                "arguments_too_large",
                f"Total tool arguments ({raw_size} bytes) exceed the {MAX_TOTAL_ARGS_BYTES}-byte limit. "
                "Write long text into a shared project file and pass attachment_path.",
            )

        try:
            if name == "bridge_send_message":
                wake_flag = _require_optional_bool(args, "wake_host_orca")
                res = self.store.send_message(
                    sender=self.default_role,
                    recipient=args.get("to", ""),
                    subject=args.get("subject", ""),
                    body=args.get("body", ""),
                    msg_type=args.get("type", "handoff"),
                    thread_id=_require_optional_str(args, "thread_id"),
                    attachment_path=_require_optional_str(args, "attachment_path"),
                )
                should_wake = wake_flag is True or (
                    wake_flag is None and resolve_trusted_target(res["to"]) is not None
                )
                if should_wake:
                    res["orca_wakeup"] = notify_host_orca(
                        recipient=res["to"],
                        message_id=res["message_id"],
                        thread_id=res["thread_id"],
                        sender=res["from"],
                        subject=str(args.get("subject", "")),
                        msg_type=res.get("type", "handoff"),
                    )
                return ok_json(res)

            if name == "bridge_check_inbox":
                unread_only = _require_bool(args, "unread_only", True)
                mark_read = _require_bool(args, "mark_read", False)
                before_ts = args.get("before_ts")
                if before_ts is not None and (isinstance(before_ts, bool) or not isinstance(before_ts, (int, float))):
                    raise MailboxError("invalid_argument", "before_ts must be a number")
                res = self.store.check_inbox(
                    recipient=self.default_role,
                    unread_only=unread_only,
                    thread_id=_require_optional_str(args, "thread_id"),
                    limit=args.get("limit", 10),
                    mark_read=mark_read,
                    before_ts=before_ts,
                )
                return ok_json(res)

            if name == "bridge_reply_message":
                wake_flag = _require_optional_bool(args, "wake_host_orca")
                res = self.store.reply_message(
                    sender=self.default_role,
                    message_id=args.get("message_id", ""),
                    body=args.get("body", ""),
                    attachment_path=_require_optional_str(args, "attachment_path"),
                )
                should_wake = wake_flag is True or (
                    wake_flag is None and resolve_trusted_target(res["to"]) is not None
                )
                if should_wake:
                    res["orca_wakeup"] = notify_host_orca(
                        recipient=res["to"],
                        message_id=res["message_id"],
                        thread_id=res["thread_id"],
                        sender=res["from"],
                        subject="Bridge reply",
                        msg_type="question",
                    )
                return ok_json(res)

            if name == "bridge_wait_message":
                mark_read = _require_bool(args, "mark_read", True)
                res = self.store.wait_message(
                    recipient=self.default_role,
                    thread_id=_require_optional_str(args, "thread_id"),
                    timeout_sec=args.get("timeout_sec", 20.0),
                    mark_read=mark_read,
                    cancel_event=cancel_event,
                )
                return ok_json(res)

            if name == "bridge_list_threads":
                only_locked = _require_bool(args, "only_locked", False)
                res = self.store.list_threads(
                    limit=args.get("limit", 20),
                    only_locked=only_locked,
                    viewer_role=self.default_role,
                )
                return ok_json(res)

            if name == "bridge_get_thread_messages":
                before_ts = args.get("before_ts")
                if before_ts is not None and (isinstance(before_ts, bool) or not isinstance(before_ts, (int, float))):
                    raise MailboxError("invalid_argument", "before_ts must be a number")
                tid = _require_optional_str(args, "thread_id") or ""
                res = self.store.get_thread_messages(
                    thread_id=tid,
                    limit=args.get("limit", 50),
                    before_ts=before_ts,
                    viewer_role=self.default_role,
                )
                return ok_json(res)

            if name == "bridge_reset_thread_guard":
                if not self.allow_app_reset:
                    return err_json("forbidden", "Thread guard reset is disabled on this endpoint")
                tid = _require_optional_str(args, "thread_id") or ""
                res = self.store.reset_thread_guard(thread_id=tid)
                return ok_json(res)

            return err_json("unknown_tool", f"unknown tool: {name}")
        except MailboxError as exc:
            return err_json(exc.code, exc.message, exc.details)
        except Exception as exc:
            sys.stderr.write(f"[agent-bridge] unexpected error in {name}: {exc}\n")
            sys.stderr.flush()
            return err_json("internal_error", "Internal mailbox error occurred")

    def dispatch(
        self,
        request: dict[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Return (result, rpc_error) tuple with full JSON-RPC 2.0 parameter validation."""
        method = request.get("method")
        if not isinstance(method, str) or not method:
            return None, {"code": -32600, "message": "Invalid Request: method must be a non-empty string"}

        if "params" in request:
            raw_params = request["params"]
            if not isinstance(raw_params, dict):
                return None, {"code": -32602, "message": "Invalid params: params must be a JSON object"}
            params: dict[str, Any] = raw_params
        else:
            params = {}

        if method == "initialize":
            req_ver = params.get("protocolVersion")
            chosen_ver = req_ver if isinstance(req_ver, str) and req_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return {
                "protocolVersion": chosen_ver,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": self.server_name, "version": SERVER_VERSION},
            }, None
        if method == "tools/list":
            return {"tools": self.tools}, None
        if method == "tools/call":
            tname = params.get("name")
            if not isinstance(tname, str) or not tname:
                return None, {"code": -32602, "message": "Invalid params: tools/call requires string name"}
            return self.handle_tool_call(tname, params.get("arguments"), cancel_event=cancel_event), None
        if method == "ping":
            return {}, None
        return None, {"code": -32601, "message": "method not found"}

    def _emit(self, reply: dict[str, Any]) -> None:
        with self._write_lock:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    def _handle_and_emit(
        self,
        req_id: Any,
        request: dict[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> None:
        try:
            result, rpc_err = self.dispatch(request, cancel_event=cancel_event)
            if cancel_event is not None and cancel_event.is_set():
                return
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
            if rpc_err is not None:
                reply["error"] = rpc_err
            else:
                reply["result"] = result
            self._emit(reply)
        except Exception as exc:
            sys.stderr.write(f"[agent-bridge] unhandled dispatch error: {exc}\n")
            sys.stderr.flush()
            self._emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": "Internal error"},
                }
            )
        finally:
            if cancel_event is not None:
                with self._wait_lock:
                    self._active_waits.pop(req_id, None)

    def serve_stdio(self) -> None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

        workers: list[threading.Thread] = []
        raw_stream = sys.stdin.buffer
        for raw_bytes in raw_stream:
            try:
                line = raw_bytes.decode("utf-8").strip()
            except UnicodeDecodeError:
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error: invalid UTF-8"},
                    }
                )
                continue
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    }
                )
                continue

            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                req_id = request.get("id") if isinstance(request, dict) and _is_valid_rpc_id(request.get("id")) else None
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32600, "message": "Invalid Request"},
                    }
                )
                continue

            method = request.get("method")
            if not isinstance(method, str) or not method:
                req_id = request.get("id") if _is_valid_rpc_id(request.get("id")) else None
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32600, "message": "Invalid Request: method must be a non-empty string"},
                    }
                )
                continue

            if "id" not in request:
                if method == "notifications/cancelled":
                    params = request.get("params")
                    if isinstance(params, dict) and "requestId" in params:
                        with self._wait_lock:
                            ev = self._active_waits.get(params["requestId"])
                            if ev is not None:
                                ev.set()
                continue

            req_id = request.get("id")
            if not _is_valid_rpc_id(req_id):
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid Request: id must be valid UTF-8 string, integer, or null"},
                    }
                )
                continue

            params = request.get("params")
            is_wait = (
                method == "tools/call"
                and isinstance(params, dict)
                and params.get("name") == "bridge_wait_message"
            )
            if is_wait:
                with self._wait_lock:
                    if len(self._active_waits) >= MAX_CONCURRENT_WAITS:
                        self._emit(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": err_json(
                                    "too_many_waits",
                                    f"At most {MAX_CONCURRENT_WAITS} concurrent wait_message calls are allowed per connection.",
                                ),
                            }
                        )
                        continue
                    cancel_ev = threading.Event()
                    self._active_waits[req_id] = cancel_ev
                try:
                    t = threading.Thread(
                        target=self._handle_and_emit,
                        args=(req_id, request, cancel_ev),
                        daemon=True,
                    )
                    t.start()
                    workers.append(t)
                    workers = [w for w in workers if w.is_alive()]
                except RuntimeError:
                    with self._wait_lock:
                        self._active_waits.pop(req_id, None)
                    self._emit(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": err_json("busy", "Could not start wait worker thread"),
                        }
                    )
            else:
                self._handle_and_emit(req_id, request)

        for w in workers:
            w.join(timeout=31.0)
