#!/usr/bin/env python3
"""Local SQLite WAL mailbox store with anti-ban guardrails and shared-path sandbox."""

from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

VALID_ROLES = ("claude", "codex", "antigravity", "user")
VALID_TYPES = ("question", "handoff", "review_request", "reply", "status")
MAX_SUBJECT_BYTES = 240
MAX_BODY_BYTES = 2800
MAX_THREAD_ID_LEN = 64
MAX_LIMIT = 50
DEFAULT_MAX_AUTO_TURNS = 6
DEFAULT_CLAUDE_COOLDOWN_SEC = 15.0

LINUX_DRIVE_RE = re.compile(r"^/([a-zA-Z])/(.*)$")
WINDOWS_DRIVE_RE = re.compile(r"^[a-zA-Z]:[\\/]")
THREAD_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")
DISALLOWED_CONTROL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)
SENSITIVE_FILENAMES = {
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "known_hosts",
    "authorized_keys",
    "账户恢复密钥.txt",
    "plugin-secrets.json",
    "host-tools.token",
    "claude-accounts.json",
    "credentials.json",
}
SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx")
SENSITIVE_DIR_SEGMENTS = {".ssh", ".gnupg", ".aws"}


class MailboxError(ValueError):
    """Domain validation or safety guardrail error."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def sanitize_text(value: Any, field: str, max_bytes: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise MailboxError("invalid_argument", f"{field} must be a string")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    if DISALLOWED_CONTROL_RE.search(normalized):
        raise MailboxError(
            "invalid_control_chars",
            f"{field} contains disallowed invisible or control characters",
        )
    stripped = normalized.strip()
    if not allow_empty and not stripped:
        raise MailboxError("invalid_argument", f"{field} must not be empty")
    try:
        encoded_len = len(normalized.encode("utf-8"))
    except UnicodeEncodeError:
        raise MailboxError("invalid_argument", f"{field} contains invalid Unicode surrogates")
    if encoded_len > max_bytes:
        raise MailboxError(
            "payload_too_large",
            f"{field} exceeds {max_bytes} UTF-8 bytes ({encoded_len} bytes). "
            "Write large content to a file inside a shared project directory and pass attachment_path.",
            {"max_bytes": max_bytes, "actual_bytes": encoded_len},
        )
    return normalized


def validate_role(role: Any, field: str) -> str:
    if not isinstance(role, str) or role not in VALID_ROLES:
        raise MailboxError(
            "invalid_role",
            f"{field} must be one of: {', '.join(VALID_ROLES)}",
        )
    return role


def validate_msg_type(msg_type: Any) -> str:
    if not isinstance(msg_type, str) or msg_type not in VALID_TYPES:
        raise MailboxError(
            "invalid_type",
            f"type must be one of: {', '.join(VALID_TYPES)}",
        )
    return msg_type


def validate_thread_id(thread_id: Any) -> str:
    if not isinstance(thread_id, str) or not THREAD_ID_RE.match(thread_id):
        raise MailboxError(
            "invalid_thread_id",
            "thread_id must be 4-64 ASCII letters, digits, underscores, or hyphens",
        )
    return thread_id


def parse_env_int(name: str, default: int, lo: int, hi: int) -> tuple[int, bool]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default, False
    try:
        val = int(raw)
    except ValueError:
        return default, False
    return max(lo, min(hi, val)), True


def parse_env_float(name: str, default: float, lo: float, hi: float) -> tuple[float, bool]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default, False
    try:
        val = float(raw)
    except ValueError:
        return default, False
    return max(lo, min(hi, val)), True


def safe_home() -> Path:
    for env_key in ("USERPROFILE", "HOME"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return Path(val)
    try:
        return Path.home()
    except RuntimeError:
        return Path.cwd()


def default_mailbox_dir() -> Path:
    custom = os.environ.get("AGENT_MAILBOX_DIR", "").strip()
    if custom:
        return Path(custom).expanduser()
    return safe_home() / ".agent-mailbox"


def _harden_posix_permissions(path: Path, is_dir: bool) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


def load_shared_roots(explicit_roots: list[str | Path] | None = None) -> list[Path]:
    """Load authorized shared workspace root directories."""
    raw_entries: list[Path] = []
    if explicit_roots is not None:
        raw_entries.extend(Path(p).expanduser() for p in explicit_roots if str(p).strip())
    else:
        env_roots = os.environ.get("AGENT_MAILBOX_SHARED_ROOTS", "").strip()
        if env_roots:
            for item in env_roots.split(os.pathsep):
                if item.strip():
                    raw_entries.append(Path(item.strip()).expanduser())
        else:
            home = safe_home()
            cage_projects = home / ".claude-cage" / "projects.json"
            if cage_projects.is_file():
                try:
                    data = json.loads(cage_projects.read_text(encoding="utf-8"))
                    for p in data.get("paths") or []:
                        if isinstance(p, str) and p.strip():
                            raw_entries.append(Path(p.strip()).expanduser())
                except Exception:
                    pass
            cage_dl = home / ".claude-cage-downloads"
            if cage_dl.is_dir():
                raw_entries.append(cage_dl)

    resolved: list[Path] = []
    seen_ids: set[tuple[int, int]] = set()
    for entry in raw_entries:
        raw_str = str(entry)
        if _is_unc_or_device_path(raw_str):
            continue
        try:
            canon = entry.resolve(strict=True)
            st = os.stat(canon)
        except (OSError, RuntimeError):
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        ident = (st.st_dev, st.st_ino)
        if ident not in seen_ids:
            seen_ids.add(ident)
            resolved.append(canon)
    return resolved


def _is_unc_or_device_path(raw_path: str) -> bool:
    s = raw_path.strip()
    return s.startswith("\\\\") or s.startswith("//")


def cage_path_to_host(raw_path: str) -> Path:
    """Convert Linux mount path (/d/workspace/demo/a.md) to Windows host path when applicable."""
    cleaned = raw_path.strip()
    match = LINUX_DRIVE_RE.match(cleaned)
    if match and os.name == "nt":
        drive = match.group(1).upper()
        rest = match.group(2).replace("/", "\\")
        return Path(f"{drive}:\\{rest}")
    return Path(cleaned).expanduser()


def host_path_to_cage(host_path: str | Path) -> str:
    """Convert Windows host path (D:\\workspace\\demo\\a.md) to Linux mount path (/d/workspace/demo/a.md)."""
    p = Path(host_path)
    drive = p.drive
    if drive and len(drive) == 2 and drive[1] == ":":
        letter = drive[0].lower()
        tail = p.as_posix()[2:].lstrip("/")
        return f"/{letter}/{tail}" if tail else f"/{letter}"
    return p.as_posix()


def is_sensitive_path(path: Path) -> bool:
    name_lower = path.name.lower()
    if name_lower in SENSITIVE_FILENAMES or name_lower.startswith(".env."):
        return True
    if any(name_lower.endswith(suf) for suf in SENSITIVE_SUFFIXES):
        return True
    parts_lower = [part.lower() for part in path.parts]
    if any(seg in parts_lower for seg in SENSITIVE_DIR_SEGMENTS):
        return True
    if ".git" in parts_lower and name_lower == "config":
        return True
    return False


def _lexical_under_root(candidate: Path, root: Path) -> Path | None:
    """Lexically normalize candidate without touching filesystem and verify it falls under root.

    Prevents Windows UNC / external filesystem probes before authorization is checked.
    """
    cand_str = os.path.normpath(str(candidate))
    root_str = os.path.normpath(str(root))
    if not os.path.isabs(cand_str):
        return None
    if os.name == "nt":
        c_drive, _ = os.path.splitdrive(cand_str)
        r_drive, _ = os.path.splitdrive(root_str)
        if not c_drive or c_drive.lower() != r_drive.lower():
            return None
        try:
            rel = os.path.relpath(cand_str, root_str)
        except ValueError:
            return None
    else:
        try:
            rel = os.path.relpath(cand_str, root_str)
        except ValueError:
            return None

    rel_parts = Path(rel).parts
    if not rel_parts or rel_parts == (".",) or ".." in rel_parts:
        return None
    return Path(rel)


def _is_samefile_ancestor(target: Path, root: Path) -> bool:
    """Verify containment by filesystem object identity (safe under NTFS case-sensitive dirs)."""
    try:
        root_st = os.stat(root)
    except OSError:
        return False
    cur = target
    while True:
        try:
            cur_st = os.stat(cur)
            if os.path.samestat(cur_st, root_st):
                return True
        except OSError:
            return False
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent


def validate_attachment_path(raw_path: str, shared_roots: list[Path]) -> str:
    """Resolve and enforce strict sandbox containment within authorized shared project roots.

    Defends against:
    - UNC/network share probing before authorization
    - Symlink / reparse-point escape outside shared roots
    - NTFS case-sensitive directory collisions via filesystem object identity
    - Hard-linked secret files (rejects st_nlink > 1)
    - Restricted credential filenames (.env, .ssh, *.pem, *.key, etc.)
    """
    cleaned = sanitize_text(raw_path, "attachment_path", max_bytes=512)
    if _is_unc_or_device_path(cleaned):
        raise MailboxError(
            "path_outside_sandbox",
            "Network/UNC or device paths are not permitted for attachment_path",
        )
    if not shared_roots:
        raise MailboxError(
            "no_shared_roots",
            "No authorized shared project directories are configured. "
            "Add a shared project in Cage or set AGENT_MAILBOX_SHARED_ROOTS.",
        )

    candidate = cage_path_to_host(cleaned)
    if not candidate.is_absolute():
        raise MailboxError(
            "path_outside_sandbox",
            "attachment_path must be an absolute path inside an authorized shared project directory",
        )
    if ".." in candidate.parts:
        raise MailboxError(
            "path_outside_sandbox",
            "attachment_path must not contain '..' traversal segments",
        )

    # 1. Lexical containment check BEFORE any filesystem stat/resolve call
    matched_root: Path | None = None
    rel_path: Path | None = None
    for root in shared_roots:
        rel = _lexical_under_root(candidate, root)
        if rel is not None:
            matched_root = root
            rel_path = rel
            break
    if matched_root is None or rel_path is None:
        raise MailboxError(
            "path_outside_sandbox",
            "attachment_path must reside inside an authorized shared project directory",
        )

    # 2. Walk components from authorized root, rejecting symlinks / reparse points at each hop
    cur = matched_root
    for part in rel_path.parts:
        cur = cur / part
        try:
            lst = os.lstat(cur)
        except OSError:
            raise MailboxError(
                "attachment_not_found",
                "attachment_path does not exist or cannot be accessed",
            )
        if stat.S_ISLNK(lst.st_mode) or (
            os.name == "nt" and bool(getattr(lst, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        ):
            raise MailboxError(
                "symlink_blocked",
                "attachment_path cannot traverse symbolic links or junction points",
            )

    try:
        resolved = cur.resolve(strict=True)
        st = os.stat(resolved)
    except OSError:
        raise MailboxError(
            "attachment_not_found",
            "attachment_path does not exist or cannot be accessed",
        )

    if not stat.S_ISREG(st.st_mode):
        raise MailboxError("attachment_not_file", "attachment_path must point to an existing regular file")

    if is_sensitive_path(resolved):
        raise MailboxError(
            "sensitive_path_blocked",
            "attachment_path references a restricted credential or environment file",
        )

    if st.st_nlink > 1:
        raise MailboxError(
            "hardlink_blocked",
            "attachment_path cannot reference a hard-linked file",
        )

    if not _is_samefile_ancestor(resolved, matched_root):
        raise MailboxError(
            "path_outside_sandbox",
            "attachment_path resolved outside the authorized shared project directory",
        )

    return str(resolved)


class MailboxStore:
    """Concurrency-safe local SQLite WAL mailbox with shared authoritative anti-ban guardrails."""

    def __init__(
        self,
        db_dir: Path | str | None = None,
        shared_roots: list[str | Path] | None = None,
        max_auto_turns: int | None = None,
        claude_cooldown_sec: float | None = None,
        policy_authoritative: bool = False,
    ) -> None:
        self.db_dir = Path(db_dir).expanduser() if db_dir is not None else default_mailbox_dir()
        self.db_path = self.db_dir / "mailbox.sqlite3"
        self.explicit_shared_roots = shared_roots

        if max_auto_turns is not None:
            self._local_max_auto_turns = max(1, min(20, int(max_auto_turns)))
            self._local_max_explicit = True
        else:
            self._local_max_auto_turns, self._local_max_explicit = parse_env_int(
                "AGENT_MAILBOX_MAX_AUTO_TURNS", DEFAULT_MAX_AUTO_TURNS, 1, 20
            )

        if claude_cooldown_sec is not None:
            self._local_cooldown_sec = max(0.0, min(600.0, float(claude_cooldown_sec)))
            self._local_cooldown_explicit = True
        else:
            self._local_cooldown_sec, self._local_cooldown_explicit = parse_env_float(
                "AGENT_MAILBOX_CLAUDE_COOLDOWN_SEC",
                DEFAULT_CLAUDE_COOLDOWN_SEC,
                0.0,
                600.0,
            )

        self.policy_authoritative = bool(policy_authoritative)
        self._init_db()

    @property
    def max_auto_turns(self) -> int:
        with self._connect(write=False) as conn:
            return self._effective_policy(conn)[0]

    @property
    def claude_cooldown_sec(self) -> float:
        with self._connect(write=False) as conn:
            return self._effective_policy(conn)[1]

    @contextmanager
    def _connect(self, write: bool = False, snapshot: bool = False) -> Iterator[sqlite3.Connection]:
        self.db_dir.mkdir(parents=True, exist_ok=True)
        _harden_posix_permissions(self.db_dir, is_dir=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        _harden_posix_permissions(self.db_path, is_dir=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            elif snapshot:
                conn.execute("BEGIN DEFERRED")
            yield conn
            if (write or snapshot) and conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if (write or snapshot) and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _effective_policy(self, conn: sqlite3.Connection) -> tuple[int, float]:
        """Compute effective (max_auto_turns, claude_cooldown_sec) from DB authoritative policy."""
        rows = {
            str(r["key"]): str(r["value"])
            for r in conn.execute(
                "SELECT key, value FROM schema_meta WHERE key IN ('policy_max_auto_turns', 'policy_claude_cooldown_sec')"
            ).fetchall()
        }
        db_max: int | None = None
        if "policy_max_auto_turns" in rows:
            try:
                db_max = max(1, min(20, int(rows["policy_max_auto_turns"])))
            except ValueError:
                db_max = None

        db_cd: float | None = None
        if "policy_claude_cooldown_sec" in rows:
            try:
                db_cd = max(0.0, min(600.0, float(rows["policy_claude_cooldown_sec"])))
            except ValueError:
                db_cd = None

        if db_max is not None:
            eff_max = min(db_max, self._local_max_auto_turns) if self._local_max_explicit else db_max
        else:
            eff_max = self._local_max_auto_turns

        if db_cd is not None:
            eff_cd = max(db_cd, self._local_cooldown_sec) if self._local_cooldown_explicit else db_cd
        else:
            eff_cd = self._local_cooldown_sec

        return eff_max, eff_cd

    def _init_db(self) -> None:
        with self._connect(write=True) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS threads (
                    id TEXT PRIMARY KEY,
                    subject TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    updated_ts REAL NOT NULL DEFAULT 0,
                    auto_turns INTEGER NOT NULL DEFAULT 0,
                    locked INTEGER NOT NULL DEFAULT 0,
                    locked_reason TEXT NOT NULL DEFAULT ''
                )
                """
            )
            # Smooth migration for existing tables missing updated_ts
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
            if "updated_ts" not in cols:
                conn.execute("ALTER TABLE threads ADD COLUMN updated_ts REAL NOT NULL DEFAULT 0")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES threads(id),
                    sender TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    msg_type TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    attachment_host_path TEXT NOT NULL DEFAULT '',
                    reply_to_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'unread',
                    created_at TEXT NOT NULL,
                    created_ts REAL NOT NULL,
                    read_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_messages_recipient_status
                ON messages(recipient, status, created_ts)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_messages_thread_ts
                ON messages(thread_id, created_ts)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rate_limits (
                    key TEXT PRIMARY KEY,
                    last_sent_ts REAL NOT NULL
                )
                """
            )
            conn.execute("INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('version', '2')")

            # Only the authoritative Cage instance may overwrite existing DB policy.
            # Non-authoritative host instances only seed defaults on an empty DB and tighten locally.
            if self.policy_authoritative:
                conn.execute(
                    """
                    INSERT INTO schema_meta(key, value) VALUES ('policy_max_auto_turns', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (str(self._local_max_auto_turns),),
                )
                conn.execute(
                    """
                    INSERT INTO schema_meta(key, value) VALUES ('policy_claude_cooldown_sec', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (str(self._local_cooldown_sec),),
                )
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('policy_max_auto_turns', ?)",
                    (str(DEFAULT_MAX_AUTO_TURNS),),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('policy_claude_cooldown_sec', ?)",
                    (str(DEFAULT_CLAUDE_COOLDOWN_SEC),),
                )

    def _shared_roots(self) -> list[Path]:
        return load_shared_roots(self.explicit_shared_roots)

    def _format_message(self, row: sqlite3.Row, viewer_role: str, shared_roots: list[Path]) -> dict[str, Any]:
        att_host = row["attachment_host_path"] or ""
        item: dict[str, Any] = {
            "id": row["id"],
            "thread_id": row["thread_id"],
            "from": row["sender"],
            "to": row["recipient"],
            "type": row["msg_type"],
            "subject": row["subject"],
            "body": row["body"],
            "reply_to_id": row["reply_to_id"] or None,
            "status": row["status"],
            "created_at": row["created_at"],
            "created_ts": float(row["created_ts"]),
            "read_at": row["read_at"] or None,
        }
        if att_host:
            try:
                verified = validate_attachment_path(att_host, shared_roots)
                item["attachment_host_path"] = verified
                item["attachment_cage_path"] = host_path_to_cage(verified)
                item["attachment_path"] = (
                    item["attachment_cage_path"] if viewer_role == "claude" else verified
                )
            except MailboxError:
                item["attachment_revoked"] = True
        return item

    def send_message(
        self,
        *,
        sender: str,
        recipient: str,
        subject: str,
        body: str,
        msg_type: str = "handoff",
        thread_id: str | None = None,
        attachment_path: str | None = None,
        reply_to_id: str | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        s_role = validate_role(sender, "from")
        r_role = validate_role(recipient, "to")
        if s_role == r_role:
            raise MailboxError("self_message_forbidden", "sender and recipient must be different roles")

        m_type = validate_msg_type(msg_type)
        clean_subject = sanitize_text(subject, "subject", MAX_SUBJECT_BYTES)
        clean_body = sanitize_text(body, "body", MAX_BODY_BYTES)

        shared_roots = self._shared_roots()
        att_host = ""
        if attachment_path is not None and str(attachment_path).strip():
            att_host = validate_attachment_path(str(attachment_path), shared_roots)

        clean_thread_id: str | None = None
        if thread_id is not None and str(thread_id).strip():
            clean_thread_id = validate_thread_id(str(thread_id).strip())

        msg_id = f"msg_{uuid.uuid4().hex[:12]}"
        involves_claude = s_role == "claude" or r_role == "claude"

        with self._connect(write=True) as conn:
            # Sample timestamp AFTER acquiring BEGIN IMMEDIATE write lock so lock waits never erode cooldown.
            now = float(now_ts) if now_ts is not None else time.time()
            now_iso = utc_now_iso()
            eff_max_turns, eff_cooldown = self._effective_policy(conn)

            # 1. Cooldown check for any non-user message involving Claude
            if involves_claude and s_role != "user" and eff_cooldown > 0:
                rl_row = conn.execute(
                    "SELECT last_sent_ts FROM rate_limits WHERE key = 'claude_channel'"
                ).fetchone()
                if rl_row is not None:
                    elapsed = now - float(rl_row["last_sent_ts"])
                    if elapsed < eff_cooldown:
                        retry_after = round(eff_cooldown - elapsed, 2)
                        raise MailboxError(
                            "cooldown_active",
                            f"Claude collaboration cooldown active. Wait {retry_after}s before sending again.",
                            {"retry_after_sec": retry_after, "cooldown_sec": eff_cooldown},
                        )

            # 2. Validate reply_to_id if provided
            resolved_reply_to = ""
            parent_recipient = ""
            if reply_to_id:
                parent = conn.execute(
                    "SELECT id, thread_id, sender, recipient FROM messages WHERE id = ?",
                    (reply_to_id,),
                ).fetchone()
                if parent is None:
                    raise MailboxError("message_not_found", f"reply_to_id '{reply_to_id}' was not found")
                resolved_reply_to = str(parent["id"])
                parent_recipient = str(parent["recipient"])
                if clean_thread_id and clean_thread_id != parent["thread_id"]:
                    raise MailboxError(
                        "thread_mismatch",
                        "thread_id does not match the parent message's thread",
                    )
                clean_thread_id = str(parent["thread_id"])

            # 3. Create or inspect thread and enforce anti-loop auto-turn circuit breaker
            locked_after_send = False
            if clean_thread_id is None:
                clean_thread_id = f"thr_{uuid.uuid4().hex[:10]}"
                auto_turns = 0 if s_role == "user" else 1
                locked_after_send = s_role != "user" and auto_turns >= eff_max_turns
                lock_reason = (
                    f"Reached {eff_max_turns} automatic turns without user confirmation"
                    if locked_after_send
                    else ""
                )
                conn.execute(
                    """
                    INSERT INTO threads(
                        id, subject, created_by, created_at, updated_at, updated_ts,
                        auto_turns, locked, locked_reason
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_thread_id,
                        clean_subject,
                        s_role,
                        now_iso,
                        now_iso,
                        now,
                        auto_turns,
                        1 if locked_after_send else 0,
                        lock_reason,
                    ),
                )
            else:
                t_row = conn.execute(
                    "SELECT id, auto_turns, locked, locked_reason FROM threads WHERE id = ?",
                    (clean_thread_id,),
                ).fetchone()
                if t_row is None:
                    auto_turns = 0 if s_role == "user" else 1
                    locked_after_send = s_role != "user" and auto_turns >= eff_max_turns
                    lock_reason = (
                        f"Reached {eff_max_turns} automatic turns without user confirmation"
                        if locked_after_send
                        else ""
                    )
                    conn.execute(
                        """
                        INSERT INTO threads(
                            id, subject, created_by, created_at, updated_at, updated_ts,
                            auto_turns, locked, locked_reason
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_thread_id,
                            clean_subject,
                            s_role,
                            now_iso,
                            now_iso,
                            now,
                            auto_turns,
                            1 if locked_after_send else 0,
                            lock_reason,
                        ),
                    )
                else:
                    if s_role == "user":
                        auto_turns = 0
                        conn.execute(
                            """
                            UPDATE threads
                            SET updated_at = ?, updated_ts = ?, auto_turns = 0, locked = 0, locked_reason = ''
                            WHERE id = ?
                            """,
                            (now_iso, now, clean_thread_id),
                        )
                    else:
                        if int(t_row["locked"]) != 0:
                            raise MailboxError(
                                "thread_guard_locked",
                                f"Thread '{clean_thread_id}' is paused by the anti-loop guardrail "
                                f"({t_row['locked_reason'] or 'auto-turn limit reached'}). "
                                "Ask the user to review and click Resume in the sidebar panel.",
                                {"thread_id": clean_thread_id, "auto_turns": int(t_row["auto_turns"])},
                            )
                        cur_turns = int(t_row["auto_turns"])
                        if cur_turns >= eff_max_turns:
                            reason = f"Reached {eff_max_turns} automatic turns without user confirmation"
                            conn.execute(
                                "UPDATE threads SET locked = 1, locked_reason = ?, updated_at = ?, updated_ts = ? WHERE id = ?",
                                (reason, now_iso, now, clean_thread_id),
                            )
                            conn.execute("COMMIT")
                            raise MailboxError(
                                "thread_guard_locked",
                                f"Thread '{clean_thread_id}' reached the safety limit of {eff_max_turns} "
                                "automatic turns and is now paused. Ask the user to review and resume it.",
                                {
                                    "thread_id": clean_thread_id,
                                    "auto_turns": cur_turns,
                                    "max_auto_turns": eff_max_turns,
                                },
                            )
                        auto_turns = cur_turns + 1
                        locked_after_send = auto_turns >= eff_max_turns
                        lock_reason = (
                            f"Reached {eff_max_turns} automatic turns without user confirmation"
                            if locked_after_send
                            else ""
                        )
                        conn.execute(
                            """
                            UPDATE threads
                            SET auto_turns = ?, locked = ?, locked_reason = ?, updated_at = ?, updated_ts = ?
                            WHERE id = ?
                            """,
                            (auto_turns, 1 if locked_after_send else 0, lock_reason, now_iso, now, clean_thread_id),
                        )

            # 4. Insert message and update parent status ONLY when original recipient replies
            conn.execute(
                """
                INSERT INTO messages(
                    id, thread_id, sender, recipient, msg_type, subject, body,
                    attachment_host_path, reply_to_id, status, created_at, created_ts, read_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'unread', ?, ?, '')
                """,
                (
                    msg_id,
                    clean_thread_id,
                    s_role,
                    r_role,
                    m_type,
                    clean_subject,
                    clean_body,
                    att_host,
                    resolved_reply_to,
                    now_iso,
                    now,
                ),
            )
            if resolved_reply_to and s_role == parent_recipient:
                conn.execute(
                    "UPDATE messages SET status = 'replied', read_at = CASE WHEN read_at = '' THEN ? ELSE read_at END WHERE id = ?",
                    (now_iso, resolved_reply_to),
                )
            if involves_claude and s_role != "user":
                conn.execute(
                    """
                    INSERT INTO rate_limits(key, last_sent_ts) VALUES ('claude_channel', ?)
                    ON CONFLICT(key) DO UPDATE SET last_sent_ts = excluded.last_sent_ts
                    """,
                    (now,),
                )

        remaining = max(0, eff_max_turns - auto_turns)
        result: dict[str, Any] = {
            "ok": True,
            "message_id": msg_id,
            "thread_id": clean_thread_id,
            "from": s_role,
            "to": r_role,
            "type": m_type,
            "created_at": now_iso,
            "auto_turns_used": auto_turns,
            "auto_turns_remaining": remaining,
            "thread_locked": locked_after_send,
        }
        if locked_after_send:
            result["guard_notice"] = (
                "This was the final automatic turn for this thread. The thread is now paused "
                "until the user reviews and clicks Resume in the sidebar panel."
            )
        if att_host:
            result["attachment_host_path"] = att_host
            result["attachment_cage_path"] = host_path_to_cage(att_host)
        return result

    def reply_message(
        self,
        *,
        sender: str,
        message_id: str,
        body: str,
        attachment_path: str | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        s_role = validate_role(sender, "from")
        if not isinstance(message_id, str) or not message_id.strip():
            raise MailboxError("invalid_argument", "message_id must be a non-empty string")
        with self._connect(write=False) as conn:
            parent = conn.execute(
                "SELECT id, thread_id, sender, recipient, subject FROM messages WHERE id = ?",
                (message_id.strip(),),
            ).fetchone()
        if parent is None:
            raise MailboxError("message_not_found", f"message '{message_id}' was not found")

        target_recipient = str(parent["sender"])
        if target_recipient == s_role:
            target_recipient = str(parent["recipient"])
        if target_recipient == s_role:
            raise MailboxError("self_message_forbidden", "cannot reply to own message without another party")

        raw_subj = str(parent["subject"])
        reply_subj = raw_subj if raw_subj.lower().startswith("re:") else f"Re: {raw_subj}"
        while len(reply_subj.encode("utf-8")) > MAX_SUBJECT_BYTES:
            reply_subj = reply_subj[:-1]

        return self.send_message(
            sender=s_role,
            recipient=target_recipient,
            subject=reply_subj,
            body=body,
            msg_type="reply",
            thread_id=str(parent["thread_id"]),
            attachment_path=attachment_path,
            reply_to_id=str(parent["id"]),
            now_ts=now_ts,
        )

    def check_inbox(
        self,
        *,
        recipient: str,
        unread_only: bool = True,
        thread_id: str | None = None,
        limit: int = 10,
        mark_read: bool = False,
        before_ts: float | None = None,
    ) -> dict[str, Any]:
        r_role = validate_role(recipient, "recipient")
        try:
            lim = max(1, min(MAX_LIMIT, int(limit)))
        except (TypeError, ValueError):
            lim = 10

        clauses = ["recipient = ?"]
        params: list[Any] = [r_role]
        if unread_only:
            clauses.append("status = 'unread'")
        if thread_id and str(thread_id).strip():
            clauses.append("thread_id = ?")
            params.append(validate_thread_id(str(thread_id).strip()))
        if before_ts is not None:
            clauses.append("created_ts < ?")
            params.append(float(before_ts))

        # Unread queue stays FIFO; historical queries return newest N (with before_ts pagination).
        order = "created_ts ASC, id ASC" if unread_only else "created_ts DESC, id DESC"
        sql = "SELECT * FROM messages WHERE " + " AND ".join(clauses) + f" ORDER BY {order} LIMIT ?"
        params.append(lim)

        shared_roots = self._shared_roots()
        with self._connect(write=bool(mark_read)) as conn:
            rows = conn.execute(sql, params).fetchall()
            if mark_read and rows:
                now_iso = utc_now_iso()
                ids = [str(r["id"]) for r in rows if r["status"] == "unread"]
                if ids:
                    placeholders = ",".join("?" for _ in ids)
                    conn.execute(
                        f"UPDATE messages SET status = 'read', read_at = ? WHERE id IN ({placeholders})",
                        [now_iso, *ids],
                    )
                    if unread_only:
                        rows = conn.execute(
                            f"SELECT * FROM messages WHERE id IN ({placeholders}) ORDER BY created_ts ASC, id ASC",
                            ids,
                        ).fetchall()
                    else:
                        rows = conn.execute(sql, params).fetchall()

        if not unread_only:
            rows = list(reversed(rows))

        messages = [self._format_message(r, r_role, shared_roots) for r in rows]
        next_before_ts = messages[0]["created_ts"] if (not unread_only and len(messages) == lim) else None
        return {
            "recipient": r_role,
            "unread_only": bool(unread_only),
            "count": len(messages),
            "next_before_ts": next_before_ts,
            "messages": messages,
        }

    def get_thread_messages(
        self,
        *,
        thread_id: str,
        limit: int = 50,
        before_ts: float | None = None,
        viewer_role: str = "user",
    ) -> dict[str, Any]:
        clean_tid = validate_thread_id(thread_id.strip())
        try:
            lim = max(1, min(MAX_LIMIT, int(limit)))
        except (TypeError, ValueError):
            lim = 50

        shared_roots = self._shared_roots()
        with self._connect(write=False, snapshot=True) as conn:
            t_row = conn.execute("SELECT * FROM threads WHERE id = ?", (clean_tid,)).fetchone()
            if t_row is None:
                raise MailboxError("thread_not_found", f"thread '{clean_tid}' was not found")
            total = int(
                conn.execute("SELECT COUNT(*) AS c FROM messages WHERE thread_id = ?", (clean_tid,)).fetchone()["c"]
            )
            if before_ts is not None:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE thread_id = ? AND created_ts < ? ORDER BY created_ts DESC, id DESC LIMIT ?",
                    (clean_tid, float(before_ts), lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE thread_id = ? ORDER BY created_ts DESC, id DESC LIMIT ?",
                    (clean_tid, lim),
                ).fetchall()

        messages = [self._format_message(r, viewer_role, shared_roots) for r in reversed(rows)]
        next_before_ts = messages[0]["created_ts"] if (len(messages) == lim and total > len(messages)) else None
        return {
            "thread_id": clean_tid,
            "subject": t_row["subject"],
            "total_messages": total,
            "returned": len(messages),
            "truncated": total > len(messages),
            "next_before_ts": next_before_ts,
            "messages": messages,
        }

    def wait_message(
        self,
        *,
        recipient: str,
        thread_id: str | None = None,
        timeout_sec: float = 20.0,
        mark_read: bool = False,
        poll_interval_sec: float = 0.4,
        cancel_event: Any = None,
    ) -> dict[str, Any]:
        r_role = validate_role(recipient, "recipient")
        try:
            timeout = max(0.5, min(30.0, float(timeout_sec)))
        except (TypeError, ValueError):
            timeout = 20.0
        clean_tid = validate_thread_id(thread_id.strip()) if thread_id and thread_id.strip() else None

        deadline = time.monotonic() + timeout
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "recipient": r_role,
                    "unread_only": True,
                    "count": 0,
                    "messages": [],
                    "timed_out": False,
                    "cancelled": True,
                }
            res = self.check_inbox(
                recipient=r_role,
                unread_only=True,
                thread_id=clean_tid,
                limit=10,
                mark_read=mark_read,
            )
            if res["count"] > 0:
                res["timed_out"] = False
                res["cancelled"] = False
                return res
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                res["timed_out"] = True
                res["cancelled"] = False
                return res
            sleep_for = min(poll_interval_sec, remaining)
            if cancel_event is not None:
                cancel_event.wait(sleep_for)
            else:
                time.sleep(sleep_for)

    def list_threads(
        self,
        *,
        limit: int = 20,
        only_locked: bool = False,
        viewer_role: str = "user",
    ) -> dict[str, Any]:
        try:
            lim = max(1, min(MAX_LIMIT, int(limit)))
        except (TypeError, ValueError):
            lim = 20

        shared_roots = self._shared_roots()
        with self._connect(write=False, snapshot=True) as conn:
            eff_max_turns, eff_cooldown = self._effective_policy(conn)
            total_threads = int(conn.execute("SELECT COUNT(*) AS c FROM threads").fetchone()["c"])
            locked_total = int(
                conn.execute("SELECT COUNT(*) AS c FROM threads WHERE locked != 0").fetchone()["c"]
            )
            # Prioritize locked threads first when not filtered, or return strictly locked threads.
            if only_locked:
                t_rows = conn.execute(
                    "SELECT * FROM threads WHERE locked != 0 ORDER BY updated_ts DESC, id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
            else:
                t_rows = conn.execute(
                    "SELECT * FROM threads ORDER BY locked DESC, updated_ts DESC, id DESC LIMIT ?",
                    (lim,),
                ).fetchall()

            threads: list[dict[str, Any]] = []
            for t in t_rows:
                tid = str(t["id"])
                total_msgs = int(
                    conn.execute("SELECT COUNT(*) AS c FROM messages WHERE thread_id = ?", (tid,)).fetchone()["c"]
                )
                m_rows = conn.execute(
                    "SELECT * FROM messages WHERE thread_id = ? ORDER BY created_ts DESC, id DESC LIMIT 3",
                    (tid,),
                ).fetchall()
                unread_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) AS c FROM messages WHERE thread_id = ? AND status = 'unread'",
                        (tid,),
                    ).fetchone()["c"]
                )
                threads.append(
                    {
                        "thread_id": tid,
                        "subject": t["subject"],
                        "created_by": t["created_by"],
                        "updated_at": t["updated_at"],
                        "auto_turns": int(t["auto_turns"]),
                        "max_auto_turns": eff_max_turns,
                        "locked": bool(t["locked"]),
                        "locked_reason": t["locked_reason"] or None,
                        "unread_count": unread_cnt,
                        "total_messages": total_msgs,
                        "messages_truncated": total_msgs > len(m_rows),
                        "recent_messages": [
                            self._format_message(m, viewer_role, shared_roots) for m in reversed(m_rows)
                        ],
                    }
                )
        return {
            "count": len(threads),
            "total_threads": total_threads,
            "locked_total": locked_total,
            "only_locked": bool(only_locked),
            "max_auto_turns": eff_max_turns,
            "claude_cooldown_sec": eff_cooldown,
            "threads": threads,
        }

    def reset_thread_guard(self, *, thread_id: str) -> dict[str, Any]:
        """Reset only a currently locked target thread's auto-turn guard; preserve global Claude cooldown."""
        clean_tid = validate_thread_id(thread_id.strip())
        with self._connect(write=True) as conn:
            now = time.time()
            now_iso = utc_now_iso()
            row = conn.execute("SELECT id, locked FROM threads WHERE id = ?", (clean_tid,)).fetchone()
            if row is None:
                raise MailboxError("thread_not_found", f"thread '{clean_tid}' was not found")
            if int(row["locked"]) == 0:
                raise MailboxError("thread_not_locked", f"thread '{clean_tid}' is not paused")
            conn.execute(
                """
                UPDATE threads
                SET auto_turns = 0, locked = 0, locked_reason = '', updated_at = ?, updated_ts = ?
                WHERE id = ?
                """,
                (now_iso, now, clean_tid),
            )
        return {
            "ok": True,
            "thread_id": clean_tid,
            "auto_turns": 0,
            "locked": False,
            "resumed_at": now_iso,
        }
