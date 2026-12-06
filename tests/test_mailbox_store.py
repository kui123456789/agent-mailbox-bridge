#!/usr/bin/env python3
"""Unit tests for MailboxStore, guardrails, path sandbox, and Orca wakeup policy."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent.parent / "cage-plugin" / "agent-bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from mailbox_core import (  # noqa: E402
    MailboxError,
    MailboxStore,
    cage_path_to_host,
    host_path_to_cage,
)
from orca_wakeup import find_orca_executable, notify_host_orca, resolve_trusted_target  # noqa: E402


class TestMailboxStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_dir = self.root / "db"
        self.shared_dir = self.root / "shared_proj"
        self.outside_dir = self.root / "outside_secret"
        self.shared_dir.mkdir(parents=True)
        self.outside_dir.mkdir(parents=True)
        self.store = MailboxStore(
            db_dir=self.db_dir,
            shared_roots=[self.shared_dir],
            max_auto_turns=3,
            claude_cooldown_sec=15.0,
            policy_authoritative=True,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_three_party_flow_and_third_party_reply_preserves_recipient_status(self) -> None:
        m1 = self.store.send_message(
            sender="claude",
            recipient="codex",
            subject="Review parser refactor",
            body="Please check edge cases in parser.py.",
            msg_type="review_request",
            now_ts=1000.0,
        )
        self.assertTrue(m1["ok"])
        tid = m1["thread_id"]

        # Third party (antigravity) references m1 before codex reads it;
        # codex's unread inbox must STILL keep m1 unread.
        m2 = self.store.reply_message(
            sender="antigravity",
            message_id=m1["message_id"],
            body="FYI I checked UI side too.",
            now_ts=1020.0,
        )
        self.assertEqual(m2["to"], "claude")
        inbox_codex = self.store.check_inbox(recipient="codex", unread_only=True, mark_read=False)
        self.assertEqual(inbox_codex["count"], 1)
        self.assertEqual(inbox_codex["messages"][0]["status"], "unread")

        # Original recipient (codex) replies to m1 -> now m1 becomes 'replied'
        m3 = self.store.reply_message(
            sender="codex",
            message_id=m1["message_id"],
            body="Parser edge cases verified.",
            now_ts=1040.0,
        )
        self.assertEqual(m3["to"], "claude")
        self.assertTrue(m3["thread_locked"])
        self.assertEqual(m3["auto_turns_remaining"], 0)
        self.assertIn("guard_notice", m3)

        inbox_codex_after = self.store.check_inbox(recipient="codex", unread_only=True)
        self.assertEqual(inbox_codex_after["count"], 0)

    def test_anti_loop_locks_immediately_on_final_turn_and_preserves_global_cooldown(self) -> None:
        # Thread A reaches its 3rd automatic turn -> immediately locked in DB
        m1 = self.store.send_message(
            sender="codex",
            recipient="antigravity",
            subject="Thread A",
            body="Turn 1",
            now_ts=100.0,
        )
        tid_a = m1["thread_id"]
        self.store.send_message(
            sender="antigravity",
            recipient="codex",
            subject="Thread A",
            body="Turn 2",
            thread_id=tid_a,
            now_ts=101.0,
        )
        m3 = self.store.send_message(
            sender="codex",
            recipient="antigravity",
            subject="Thread A",
            body="Turn 3 (final)",
            thread_id=tid_a,
            now_ts=102.0,
        )
        self.assertTrue(m3["thread_locked"])

        # Locked immediately so sidebar shows Resume button without needing a failed 4th message
        locked_only = self.store.list_threads(only_locked=True)
        self.assertEqual(locked_only["locked_total"], 1)
        self.assertEqual(locked_only["threads"][0]["thread_id"], tid_a)

        # Thread B sends a Claude message at t=200.0 (sets global Claude cooldown until t=215.0)
        self.store.send_message(
            sender="codex",
            recipient="claude",
            subject="Thread B",
            body="Ping Claude",
            now_ts=200.0,
        )

        # Resetting unrelated Thread A must NOT wipe global Claude cooldown!
        res = self.store.reset_thread_guard(thread_id=tid_a)
        self.assertFalse(res["locked"])

        with self.assertRaises(MailboxError) as ctx_cd:
            self.store.send_message(
                sender="antigravity",
                recipient="claude",
                subject="Thread B too fast",
                body="Should still be blocked by global cooldown",
                now_ts=205.0,
            )
        self.assertEqual(ctx_cd.exception.code, "cooldown_active")

        # Thread A itself can now continue normally
        m_resumed = self.store.send_message(
            sender="antigravity",
            recipient="codex",
            subject="Thread A",
            body="Turn 1 after user resume",
            thread_id=tid_a,
            now_ts=206.0,
        )
        self.assertTrue(m_resumed["ok"])
        self.assertEqual(m_resumed["auto_turns_used"], 1)

    def test_cross_process_policy_authority_enforced_by_host(self) -> None:
        # Authoritative Cage store sets strict 60s cooldown and 2 auto turns
        MailboxStore(
            db_dir=self.db_dir,
            shared_roots=[self.shared_dir],
            max_auto_turns=2,
            claude_cooldown_sec=60.0,
            policy_authoritative=True,
        )
        # Host store with conflicting weaker settings (20 turns, 0s cooldown) MUST NOT weaken
        # Cage's authoritative DB policy (2 turns, 60s cooldown)!
        host_store = MailboxStore(
            db_dir=self.db_dir,
            shared_roots=[self.shared_dir],
            max_auto_turns=20,
            claude_cooldown_sec=0.0,
            policy_authoritative=False,
        )
        self.assertEqual(host_store.max_auto_turns, 2)
        self.assertEqual(host_store.claude_cooldown_sec, 60.0)

        # Resetting an unlocked thread must be rejected
        m_open = host_store.send_message(
            sender="codex",
            recipient="claude",
            subject="Sync check",
            body="First",
            now_ts=1000.0,
        )
        with self.assertRaises(MailboxError) as ctx_unlock:
            host_store.reset_thread_guard(thread_id=m_open["thread_id"])
        self.assertEqual(ctx_unlock.exception.code, "thread_not_locked")

        with self.assertRaises(MailboxError) as ctx:
            host_store.send_message(
                sender="antigravity",
                recipient="claude",
                subject="Sync check 2",
                body="Within 60s must fail",
                now_ts=1030.0,
            )
        self.assertEqual(ctx.exception.code, "cooldown_active")

    def test_attachment_sandbox_blocks_unc_hardlink_sensitive_and_revocation(self) -> None:
        good_file = self.shared_dir / "review_notes.md"
        good_file.write_text("# Notes\n", encoding="utf-8")

        env_file = self.shared_dir / ".env"
        env_file.write_text("SECRET=1\n", encoding="utf-8")

        # Hard link to secret under innocent name inside shared_dir must be rejected
        hardlink_file = self.shared_dir / "innocent_copy.txt"
        os.link(env_file, hardlink_file)

        outside_file = self.outside_dir / "private.txt"
        outside_file.write_text("PRIVATE\n", encoding="utf-8")

        # Valid shared attachment passes and translates for Claude viewer
        m = self.store.send_message(
            sender="codex",
            recipient="claude",
            subject="With attachment",
            body="See attached review notes.",
            attachment_path=str(good_file),
            now_ts=2000.0,
        )
        self.assertIn("attachment_cage_path", m)
        inbox = self.store.check_inbox(recipient="claude")
        self.assertEqual(inbox["messages"][0]["attachment_path"], host_path_to_cage(good_file))

        # Revoking shared root hides old attachment path on subsequent reads
        revoked_store = MailboxStore(db_dir=self.db_dir, shared_roots=[])
        revoked_inbox = revoked_store.check_inbox(recipient="claude")
        self.assertTrue(revoked_inbox["messages"][0].get("attachment_revoked"))
        self.assertNotIn("attachment_path", revoked_inbox["messages"][0])

        # UNC path blocked lexically before touching network
        with self.assertRaises(MailboxError) as ctx_unc:
            self.store.send_message(
                sender="codex",
                recipient="antigravity",
                subject="UNC",
                body="Try UNC",
                attachment_path=r"\\192.0.2.1\share\leak.txt",
            )
        self.assertEqual(ctx_unc.exception.code, "path_outside_sandbox")

        # Hardlink blocked
        with self.assertRaises(MailboxError) as ctx_hl:
            self.store.send_message(
                sender="codex",
                recipient="antigravity",
                subject="Hardlink",
                body="Try hardlink",
                attachment_path=str(hardlink_file),
            )
        self.assertEqual(ctx_hl.exception.code, "hardlink_blocked")

        # Outside sandbox blocked
        with self.assertRaises(MailboxError) as ctx_out:
            self.store.send_message(
                sender="codex",
                recipient="antigravity",
                subject="Escape",
                body="Try outside",
                attachment_path=str(outside_file),
            )
        self.assertEqual(ctx_out.exception.code, "path_outside_sandbox")

        # Sensitive file blocked
        with self.assertRaises(MailboxError) as ctx_sens:
            self.store.send_message(
                sender="codex",
                recipient="antigravity",
                subject="Sensitive",
                body="Try secret",
                attachment_path=str(env_file),
            )
        self.assertEqual(ctx_sens.exception.code, "sensitive_path_blocked")

    def test_historical_inbox_pagination_and_thread_full_history(self) -> None:
        m0 = self.store.send_message(
            sender="user",
            recipient="codex",
            subject="History",
            body="msg 0",
            now_ts=10.0,
        )
        tid = m0["thread_id"]
        for i in range(1, 6):
            self.store.send_message(
                sender="user",
                recipient="codex",
                subject="History",
                body=f"msg {i}",
                thread_id=tid,
                now_ts=10.0 + i,
            )
        # Mark all read
        self.store.check_inbox(recipient="codex", unread_only=True, limit=10, mark_read=True)

        # Historical query returns newest 2 with cursor
        page1 = self.store.check_inbox(recipient="codex", unread_only=False, limit=2)
        self.assertEqual([m["body"] for m in page1["messages"]], ["msg 4", "msg 5"])
        self.assertIsNotNone(page1["next_before_ts"])

        page2 = self.store.check_inbox(
            recipient="codex",
            unread_only=False,
            limit=2,
            before_ts=page1["next_before_ts"],
        )
        self.assertEqual([m["body"] for m in page2["messages"]], ["msg 2", "msg 3"])

        full = self.store.get_thread_messages(thread_id=tid, limit=50)
        self.assertEqual(full["total_messages"], 6)
        self.assertEqual(len(full["messages"]), 6)

    def test_windows_cage_path_conversion(self) -> None:
        if os.name == "nt":
            self.assertEqual(host_path_to_cage(r"D:\workspace\demo\spec.md"), "/d/workspace/demo/spec.md")
            self.assertEqual(str(cage_path_to_host("/d/workspace/demo/spec.md")), r"D:\workspace\demo\spec.md")

    def test_concurrent_send_respects_guard_limit(self) -> None:
        first = self.store.send_message(
            sender="codex",
            recipient="antigravity",
            subject="Concurrency",
            body="Seed",
            now_ts=3000.0,
        )
        tid = first["thread_id"]
        successes: list[str] = []
        errors: list[str] = []
        lock = threading.Lock()

        def worker(i: int) -> None:
            try:
                res = self.store.send_message(
                    sender="antigravity" if i % 2 == 0 else "codex",
                    recipient="codex" if i % 2 == 0 else "antigravity",
                    subject="Concurrency",
                    body=f"msg {i}",
                    thread_id=tid,
                    now_ts=3001.0 + i,
                )
                with lock:
                    successes.append(res["message_id"])
            except MailboxError as exc:
                with lock:
                    errors.append(exc.code)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(successes), 2)
        self.assertEqual(len(errors), 4)
        self.assertTrue(all(code == "thread_guard_locked" for code in errors))

    def test_orca_wakeup_security_policies(self) -> None:
        # Never wakes Claude
        res = notify_host_orca(
            recipient="claude",
            message_id="msg_1",
            thread_id="thr_1",
            sender="codex",
            subject="Hello",
        )
        self.assertFalse(res["attempted"])
        self.assertFalse(res["ok"])

        # Rejects .cmd / .bat override
        fake_cmd = self.root / "orca.cmd"
        fake_cmd.write_text("@echo off\n", encoding="utf-8")
        old_exe = os.environ.get("AGENT_MAILBOX_ORCA_EXE")
        os.environ["AGENT_MAILBOX_ORCA_EXE"] = str(fake_cmd)
        try:
            self.assertIsNone(find_orca_executable())
        finally:
            if old_exe is None:
                os.environ.pop("AGENT_MAILBOX_ORCA_EXE", None)
            else:
                os.environ["AGENT_MAILBOX_ORCA_EXE"] = old_exe

        # Only resolves host-trusted configured targets, never claude
        old_targets = os.environ.get("AGENT_MAILBOX_ORCA_TARGETS")
        old_codex = os.environ.get("AGENT_MAILBOX_ORCA_CODEX_TARGET")
        old_agy = os.environ.get("AGENT_MAILBOX_ORCA_ANTIGRAVITY_TARGET")
        os.environ["AGENT_MAILBOX_ORCA_TARGETS"] = '{"codex": "dispatch:abc", "claude": "term_bad"}'
        os.environ.pop("AGENT_MAILBOX_ORCA_CODEX_TARGET", None)
        os.environ.pop("AGENT_MAILBOX_ORCA_ANTIGRAVITY_TARGET", None)
        try:
            self.assertEqual(resolve_trusted_target("codex"), "dispatch:abc")
            self.assertIsNone(resolve_trusted_target("claude"))

            # Direct per-role setting overrides JSON map and supports auto, worktree:<name>, and Unicode bot names
            os.environ["AGENT_MAILBOX_ORCA_CODEX_TARGET"] = "auto"
            os.environ["AGENT_MAILBOX_ORCA_ANTIGRAVITY_TARGET"] = "worktree:演示项目"
            self.assertEqual(resolve_trusted_target("codex"), "auto")
            self.assertEqual(resolve_trusted_target("antigravity"), "worktree:演示项目")

            os.environ["AGENT_MAILBOX_ORCA_CODEX_TARGET"] = "bot:代码审查助手"
            os.environ["AGENT_MAILBOX_ORCA_ANTIGRAVITY_TARGET"] = "run:r_999"
            self.assertEqual(resolve_trusted_target("codex"), "bot:代码审查助手")
            self.assertEqual(resolve_trusted_target("antigravity"), "run:r_999")

            # Auto-discovery candidate selection ignores claude, normalizes raw UUID orcaSessionId,
            # and prioritizes live active matching agent
            from orca_wakeup import _select_best_agent
            picked = _select_best_agent(
                [
                    {"agent": "claude", "orcaSessionId": "c1-uuid", "kind": "chat", "isActive": True},
                    {"agent": "codex", "orcaSessionId": "old-uuid", "kind": "chat", "sleeping": True, "updatedAt": 999},
                    {"agent": "codex", "orcaSessionId": "11111111-2222-3333-4444-555555555555", "kind": "chat", "workspace": "demo", "updatedAt": 100},
                ],
                "codex",
            )
            self.assertIsNotNone(picked)
            self.assertEqual(picked["session_id"], "orca_session_id:11111111-2222-3333-4444-555555555555")
            self.assertIsNone(_select_best_agent([{"agent": "claude", "orcaSessionId": "c1-uuid"}], "claude"))

            # Rejects option injection, unknown prefixes, and control chars
            for bad in ("--interrupt", "bot:", "worktree:", "unknown:123", "bot:ok\n--evil"):
                os.environ["AGENT_MAILBOX_ORCA_CODEX_TARGET"] = bad
                self.assertIsNone(resolve_trusted_target("codex"))
        finally:
            for key, old in (
                ("AGENT_MAILBOX_ORCA_TARGETS", old_targets),
                ("AGENT_MAILBOX_ORCA_CODEX_TARGET", old_codex),
                ("AGENT_MAILBOX_ORCA_ANTIGRAVITY_TARGET", old_agy),
            ):
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old


if __name__ == "__main__":
    unittest.main()
