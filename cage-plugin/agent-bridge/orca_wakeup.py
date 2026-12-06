#!/usr/bin/env python3
"""Optional host-side Orca wakeup helper.

Safety policy:
- Never wakes or launches Claude inside or outside the isolated environment.
- Never accepts arbitrary model-chosen target handles; only resolves recipient roles
  from host-trusted configuration (`AGENT_MAILBOX_ORCA_CODEX_TARGET`,
  `AGENT_MAILBOX_ORCA_ANTIGRAVITY_TARGET`, or `AGENT_MAILBOX_ORCA_TARGETS` JSON map).
- Only runs native `orca` / `orca.exe` from trusted absolute install paths (never `.cmd`/`.bat` or CWD).
- Supports Orca workspace auto-discovery (`auto`, `worktree:<name>`), chat session IDs
  (`orca_session_id:<id>`), and orchestration targets (`bot:<name>`, `run:<id>`, `dispatch:<id>`, `term_<id>`).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
ALLOWED_RECIPIENTS_FOR_WAKEUP = {"codex", "antigravity"}
ROLE_TARGET_ENV_VARS = {
    "codex": "AGENT_MAILBOX_ORCA_CODEX_TARGET",
    "antigravity": "AGENT_MAILBOX_ORCA_ANTIGRAVITY_TARGET",
}
ALLOWED_TARGET_PREFIXES = ("bot:", "run:", "dispatch:", "term_", "orca_session_id:", "worktree:")


def _validate_target_handle(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 128:
        return None
    if cleaned.startswith("-") or CONTROL_CHAR_RE.search(cleaned):
        return None
    if cleaned.lower() == "auto":
        return "auto"
    if len(cleaned) < 3:
        return None
    for prefix in ALLOWED_TARGET_PREFIXES:
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix) and cleaned[len(prefix) :].strip():
            return cleaned
    return None


def _resolve_trusted_orca_binary(candidate: Path) -> str | None:
    if not candidate.is_absolute():
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_file():
        return None
    name = resolved.name.lower()
    if os.name == "nt":
        # Strictly require native executable; reject .cmd/.bat wrappers.
        return str(resolved) if name == "orca.exe" else None
    return str(resolved) if name in ("orca", "orca-ide") else None


def find_orca_executable() -> str | None:
    env_override = os.environ.get("AGENT_MAILBOX_ORCA_EXE", "").strip()
    if env_override:
        return _resolve_trusted_orca_binary(Path(env_override))

    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            cand = Path(local_app_data) / "Programs" / "orca" / "resources" / "bin" / "orca.exe"
            return _resolve_trusted_orca_binary(cand)
        return None

    if sys.platform == "darwin":
        for cand in (
            Path("/Applications/Orca.app/Contents/Resources/bin/orca"),
            Path.home() / "Applications" / "Orca.app" / "Contents" / "Resources" / "bin" / "orca",
        ):
            found = _resolve_trusted_orca_binary(cand)
            if found:
                return found
    return None


def resolve_trusted_target(recipient: str) -> str | None:
    """Resolve recipient role ('codex' or 'antigravity') from host-configured settings."""
    if recipient not in ALLOWED_RECIPIENTS_FOR_WAKEUP:
        return None

    env_key = ROLE_TARGET_ENV_VARS.get(recipient)
    if env_key:
        direct_val = os.environ.get(env_key, "").strip()
        if direct_val:
            return _validate_target_handle(direct_val)

    raw_map = os.environ.get("AGENT_MAILBOX_ORCA_TARGETS", "").strip()
    if not raw_map:
        return None
    try:
        mapping = json.loads(raw_map)
    except json.JSONDecodeError:
        return None
    if not isinstance(mapping, dict):
        return None
    return _validate_target_handle(mapping.get(recipient))


def _summarize_orca_error(stdout: str, stderr: str, returncode: int) -> str:
    for blob in (stdout, stderr):
        text = (blob or "").strip()
        if not text:
            continue
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                err = parsed.get("error") if isinstance(parsed, dict) else None
                if isinstance(err, dict):
                    code = str(err.get("code", "")).strip()
                    msg = str(err.get("message", "")).strip()
                    if code == "runtime_unavailable":
                        return (
                            "Orca desktop app is not running (runtime_unavailable); "
                            "message was still saved to the local mailbox."
                        )
                    if code or msg:
                        return f"{code}: {msg}".strip(": ")[:200]
            except json.JSONDecodeError:
                pass
    err_lines = (stderr or stdout or "").strip().splitlines()
    return err_lines[0][:200] if err_lines else f"exit code {returncode}"


def _run_orca(cmd: list[str], timeout: float = 6.0) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _parse_json_obj(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text.startswith("{"):
        return None
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _extract_term_handle_from_obj(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in ("terminalHandle", "terminal", "handle"):
        val = obj.get(key)
        if isinstance(val, str) and val.startswith("term_") and not CONTROL_CHAR_RE.search(val):
            return val
    for list_key in ("panes", "terminals", "placements", "places"):
        items = obj.get(list_key)
        if isinstance(items, list):
            for item in items:
                found = _extract_term_handle_from_obj(item)
                if found:
                    return found
    for nested_key in ("result", "agent", "location"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            found = _extract_term_handle_from_obj(nested)
            if found:
                return found
    return None


def _select_best_agent(agents: list[Any], recipient: str) -> dict[str, Any] | None:
    """Pick the best matching live Orca workspace agent for recipient ('codex' or 'antigravity')."""
    if recipient not in ALLOWED_RECIPIENTS_FOR_WAKEUP:
        return None

    scored: list[tuple[tuple[int, int, int, float], dict[str, Any]]] = []
    for item in agents:
        if not isinstance(item, dict):
            continue
        provider = str(
            item.get("agent")
            or item.get("provider")
            or item.get("agentId")
            or item.get("cli")
            or ""
        ).strip().lower()
        if provider != recipient:
            continue

        session_id = str(
            item.get("orcaSessionId")
            or item.get("id")
            or item.get("sessionId")
            or ""
        ).strip()
        if session_id and not session_id.startswith("orca_session_id:") and not session_id.startswith("term_"):
            session_id = f"orca_session_id:{session_id}"
        term_handle = _extract_term_handle_from_obj(item) or ""
        if not session_id and not term_handle:
            continue

        kind = str(item.get("kind") or item.get("surface") or "").strip().lower()
        ws = item.get("workspace") if isinstance(item.get("workspace"), dict) else {}
        is_active = 1 if (item.get("isActive") or ws.get("isActive")) else 0
        sleeping = bool(item.get("sleeping") or item.get("asleep"))
        liveness = str(item.get("liveness") or "").strip().lower()
        is_live = 0 if (sleeping or liveness == "exited") else 1
        is_chat = 1 if kind in ("chat", "structured") else 0
        raw_ts = item.get("lastActivityAt") or item.get("updatedAt") or 0
        try:
            ts_val = float(raw_ts)
        except (TypeError, ValueError):
            ts_val = 0.0

        scored.append(
            (
                (is_live, is_active, is_chat, ts_val),
                {
                    "session_id": session_id,
                    "kind": kind,
                    "terminal_handle": term_handle,
                },
            )
        )

    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[0][1]


def _discover_live_orca_agent(
    orca_exe: str,
    recipient: str,
    worktree_name: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if recipient not in ALLOWED_RECIPIENTS_FOR_WAKEUP:
        return None, "Recipient is not eligible for Orca auto-discovery."
    cmd = [orca_exe, "agent", "list", "--environment", "local", "--json"]
    if worktree_name:
        cmd.extend(["--worktree", f"name:{worktree_name}"])
    rc, stdout, stderr = _run_orca(cmd, timeout=6.0)
    if rc != 0:
        return None, _summarize_orca_error(stdout, stderr, rc)
    parsed = _parse_json_obj(stdout)
    if not parsed or not parsed.get("ok"):
        return None, _summarize_orca_error(stdout, stderr, rc or 1)
    result = parsed.get("result")
    agents = result.get("agents") if isinstance(result, dict) else None
    if not isinstance(agents, list):
        return None, "Unexpected response from orca agent list."
    selected = _select_best_agent(agents, recipient)
    if not selected:
        scope = f"worktree '{worktree_name}'" if worktree_name else "any Orca workspace"
        return None, (
            f"No live '{recipient}' agent found in {scope}; "
            "open that workspace agent in Orca or check the local mailbox manually."
        )
    return selected, None


def _resolve_terminal_via_show(orca_exe: str, session_id: str) -> str | None:
    if not session_id.startswith("orca_session_id:"):
        return None
    rc, stdout, _ = _run_orca(
        [orca_exe, "agent", "show", "--environment", "local", session_id, "--json"],
        timeout=5.0,
    )
    if rc != 0:
        return None
    parsed = _parse_json_obj(stdout)
    return _extract_term_handle_from_obj(parsed) if parsed else None


def _send_via_agent_chat(orca_exe: str, session_id: str, text: str) -> tuple[bool, str]:
    rc, stdout, stderr = _run_orca(
        [orca_exe, "agent", "send", "--environment", "local", session_id, text, "--json"],
        timeout=6.0,
    )
    if rc == 0:
        return True, ""
    return False, _summarize_orca_error(stdout, stderr, rc)


def _send_via_orchestration(
    orca_exe: str,
    target: str,
    orca_type: str,
    subject: str,
    body: str,
) -> tuple[bool, str]:
    cmd = [
        orca_exe,
        "orchestration",
        "send",
        "--environment",
        "local",
        "--to",
        target,
        "--type",
        orca_type,
        "--subject",
        subject,
        "--body",
        body,
        "--json",
    ]
    rc, stdout, stderr = _run_orca(cmd, timeout=6.0)
    if rc == 0:
        return True, ""
    return False, _summarize_orca_error(stdout, stderr, rc)


def notify_host_orca(
    *,
    recipient: str,
    message_id: str,
    thread_id: str,
    sender: str,
    subject: str,
    msg_type: str = "question",
) -> dict[str, Any]:
    """Send a brief local Orca mail/chat hint to wake a host-configured Codex/Antigravity target."""
    if recipient not in ALLOWED_RECIPIENTS_FOR_WAKEUP:
        reason = (
            "External auto-wakeup is strictly disabled for Claude to prevent account risk."
            if recipient == "claude"
            else f"Host Orca auto-wakeup is not supported for recipient '{recipient}'."
        )
        return {"attempted": False, "ok": False, "reason": reason}

    configured = resolve_trusted_target(recipient)
    if not configured:
        env_key = ROLE_TARGET_ENV_VARS.get(recipient, "AGENT_MAILBOX_ORCA_TARGETS")
        return {
            "attempted": False,
            "ok": False,
            "reason": (
                f"No valid host-trusted Orca target configured for '{recipient}' "
                f"(configure {env_key} with auto, worktree:<name>, orca_session_id:<id>, "
                "bot:<name>, run:<id>, dispatch:<id>, or term_<id>)."
            ),
        }

    orca_exe = find_orca_executable()
    if not orca_exe:
        return {
            "attempted": False,
            "ok": False,
            "reason": "Trusted local Orca executable was not found on this machine.",
        }

    # Orca status messages never wake recipients; use handoff or question.
    orca_type = "handoff" if msg_type == "handoff" else "question"
    clean_subject = CONTROL_CHAR_RE.sub(" ", f"[Bridge:{thread_id}] {subject}").strip()[:140]
    body = (
        f"New bridge message {message_id} from {sender} in thread {thread_id}. "
        f"Call bridge_check_inbox(thread_id='{thread_id}', mark_read=true) to read and reply."
    )
    chat_prompt = f"{clean_subject}\n{body}"

    try:
        # Mode 1: auto / worktree:<name> live workspace agent discovery
        if configured == "auto" or configured.startswith("worktree:"):
            wt_name = configured[len("worktree:") :].strip() if configured.startswith("worktree:") else None
            discovered, err = _discover_live_orca_agent(orca_exe, recipient, worktree_name=wt_name)
            if not discovered:
                return {"attempted": True, "ok": False, "target": configured, "reason": err or "not found"}

            session_id = discovered["session_id"]
            kind = discovered["kind"]
            term_handle = discovered["terminal_handle"]

            if kind != "terminal" and session_id.startswith("orca_session_id:"):
                ok, reason = _send_via_agent_chat(orca_exe, session_id, chat_prompt)
                if ok:
                    return {
                        "attempted": True,
                        "ok": True,
                        "target": session_id,
                        "via": "agent_send",
                        "resolved_from": configured,
                    }
                # Fallback if Orca reports this session is a terminal agent
                if not term_handle:
                    term_handle = _resolve_terminal_via_show(orca_exe, session_id) or ""
                if not term_handle:
                    return {"attempted": True, "ok": False, "target": session_id, "reason": reason}

            if not term_handle and session_id.startswith("orca_session_id:"):
                term_handle = _resolve_terminal_via_show(orca_exe, session_id) or ""
            if term_handle:
                ok, reason = _send_via_orchestration(orca_exe, term_handle, orca_type, clean_subject, body)
                if ok:
                    return {
                        "attempted": True,
                        "ok": True,
                        "target": term_handle,
                        "via": "orchestration_send",
                        "type": orca_type,
                        "resolved_from": configured,
                    }
                return {"attempted": True, "ok": False, "target": term_handle, "reason": reason}

            return {
                "attempted": True,
                "ok": False,
                "target": session_id or configured,
                "reason": "Discovered Orca agent has neither a chat session ID nor a reachable terminal handle.",
            }

        # Mode 2: explicit orca_session_id:<id>
        if configured.startswith("orca_session_id:"):
            ok, reason = _send_via_agent_chat(orca_exe, configured, chat_prompt)
            if ok:
                return {"attempted": True, "ok": True, "target": configured, "via": "agent_send"}
            term_handle = _resolve_terminal_via_show(orca_exe, configured)
            if term_handle:
                ok2, reason2 = _send_via_orchestration(orca_exe, term_handle, orca_type, clean_subject, body)
                if ok2:
                    return {
                        "attempted": True,
                        "ok": True,
                        "target": term_handle,
                        "via": "orchestration_send",
                        "type": orca_type,
                        "resolved_from": configured,
                    }
                return {"attempted": True, "ok": False, "target": term_handle, "reason": reason2}
            return {"attempted": True, "ok": False, "target": configured, "reason": reason}

        # Mode 3: direct orchestration target (bot:*, run:*, dispatch:*, term_*)
        ok, reason = _send_via_orchestration(orca_exe, configured, orca_type, clean_subject, body)
        if ok:
            return {
                "attempted": True,
                "ok": True,
                "target": configured,
                "via": "orchestration_send",
                "type": orca_type,
            }
        return {"attempted": True, "ok": False, "target": configured, "reason": reason}
    except subprocess.TimeoutExpired:
        return {"attempted": True, "ok": False, "target": configured, "reason": "orca command timed out (6s)"}
    except OSError as exc:
        return {"attempted": True, "ok": False, "target": configured, "reason": str(exc)[:200]}
