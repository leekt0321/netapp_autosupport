"""User accounts, admin approval, feature permissions and login sessions.

Stored in the same SQLite file as the inventory so one backup covers both.
Standard library only: PBKDF2 password hashes, random session tokens stored
as SHA-256 digests (a copied database does not yield usable sessions).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

DEFAULT_ADMIN = ("admin", "1234qwer")
# Viewing reports is granted to every approved account; these are the extras.
PERMISSIONS = {
    "upload": "ASUP 업로드",
    "export": "Excel/JSON 내보내기",
    "manage": "사이트·장비 관리",
    "delete": "이력·사이트 삭제",
    "admin": "사용자 관리(관리자)",
}
REQUESTABLE = ["upload", "export", "manage", "delete"]
SESSION_SECONDS = 12 * 60 * 60
PBKDF2_ITERATIONS = 260_000
LOGIN_FAILURE_LIMIT = 5
LOGIN_LOCK_SECONDS = 5 * 60
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")


class AuthError(Exception):
    """Raised with an HTTP status: 401 not logged in, 403 not allowed."""

    def __init__(self, message: str, status: int = 401):
        super().__init__(message)
        self.status = status


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iterations, salt, expected = stored.split("$")
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), expected)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def clean_permissions(values, allowed=PERMISSIONS) -> list[str]:
    if not isinstance(values, list):
        raise ValueError("권한 목록 형식이 올바르지 않습니다.")
    unknown = [value for value in values if value not in allowed]
    if unknown:
        raise ValueError(f"알 수 없는 권한입니다: {', '.join(map(str, unknown))}")
    return [key for key in PERMISSIONS if key in values]


def validate_password(password) -> str:
    if not isinstance(password, str) or not 8 <= len(password) <= 128:
        raise ValueError("비밀번호는 8~128자로 입력하세요.")
    return password


class Auth:
    def __init__(self, database: Path):
        self.database = Path(database)
        self.lock = threading.RLock()
        self.initialized = False
        self.failures: dict[str, tuple[int, float]] = {}

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.database, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def ensure(self) -> None:
        with self.lock:
            if self.initialized:
                return
            self.database.parent.mkdir(parents=True, exist_ok=True)
            with self.transaction() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending','active','disabled')),
                    permissions TEXT NOT NULL DEFAULT '[]',
                    requested_permissions TEXT NOT NULL DEFAULT '[]',
                    default_password INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    approved_at TEXT,
                    approved_by TEXT,
                    last_login_at TEXT)""")
                db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL)""")
                db.execute("CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id)")
                if not db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                    self._create_default_admin(db)
            self.initialized = True

    @staticmethod
    def _create_default_admin(db) -> None:
        username, password = DEFAULT_ADMIN
        db.execute("INSERT INTO users (id, username, name, password_hash, status, permissions, default_password, created_at, approved_at, approved_by)"
                   " VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (uuid.uuid4().hex, username, "관리자", hash_password(password), "active",
                    json.dumps(list(PERMISSIONS)), 1, now(), now(), "system"))
        print(f"Default admin account created: {username} (change the password after first login)", flush=True)

    def reset_admin(self) -> None:
        """Recovery: restore admin/1234qwer with every permission and active status."""
        self.ensure()
        username, password = DEFAULT_ADMIN
        with self.lock, self.transaction() as db:
            row = db.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
            if not row:
                self._create_default_admin(db)
                return
            db.execute("UPDATE users SET password_hash=?, status='active', permissions=?, default_password=1 WHERE id=?",
                       (hash_password(password), json.dumps(list(PERMISSIONS)), row["id"]))
            db.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))

    # ---- public representation -------------------------------------------------

    @staticmethod
    def _public(row) -> dict:
        return {
            "id": row["id"], "username": row["username"], "name": row["name"], "status": row["status"],
            "permissions": json.loads(row["permissions"]),
            "requestedPermissions": json.loads(row["requested_permissions"]),
            "defaultPassword": bool(row["default_password"]),
            "createdAt": row["created_at"], "approvedAt": row["approved_at"],
            "approvedBy": row["approved_by"], "lastLoginAt": row["last_login_at"],
        }

    # ---- registration and login ------------------------------------------------

    def register(self, username, name, password, permissions) -> dict:
        self.ensure()
        if not isinstance(username, str) or not USERNAME_RE.fullmatch(username.strip()):
            raise ValueError("아이디는 영문·숫자·. _ - 조합 3~32자로 입력하세요.")
        username = username.strip()
        name = name.strip() if isinstance(name, str) else ""
        if not 1 <= len(name) <= 50:
            raise ValueError("이름은 1~50자로 입력하세요.")
        validate_password(password)
        requested = clean_permissions(permissions or [], REQUESTABLE)
        with self.lock, self.transaction() as db:
            if db.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                raise ValueError("이미 사용 중이거나 승인 대기 중인 아이디입니다.")
            user_id = uuid.uuid4().hex
            db.execute("INSERT INTO users (id, username, name, password_hash, status, permissions, requested_permissions, created_at)"
                       " VALUES (?,?,?,?,?,?,?,?)",
                       (user_id, username, name, hash_password(password), "pending", "[]", json.dumps(requested), now()))
            return self._public(db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())

    def login(self, username, password) -> tuple[str, dict]:
        self.ensure()
        if not isinstance(username, str) or not isinstance(password, str):
            raise AuthError("아이디와 비밀번호를 입력하세요.")
        key = username.strip().lower()
        count, locked_until = self.failures.get(key, (0, 0.0))
        if locked_until > time.time():
            minutes = max(1, round((locked_until - time.time()) / 60))
            raise AuthError(f"로그인 실패가 반복되어 잠겼습니다. {minutes}분 후 다시 시도하세요.")
        with self.lock, self.transaction() as db:
            row = db.execute("SELECT * FROM users WHERE username=?", (username.strip(),)).fetchone()
            # Hash even for unknown users so response time does not reveal which accounts exist.
            valid = verify_password(password, row["password_hash"] if row else hash_password("unused-dummy"))
            if not row or not valid:
                count += 1
                self.failures[key] = (count, time.time() + LOGIN_LOCK_SECONDS if count >= LOGIN_FAILURE_LIMIT else 0.0)
                raise AuthError("아이디 또는 비밀번호가 올바르지 않습니다.")
            if row["status"] == "pending":
                raise AuthError("관리자 승인 대기 중인 계정입니다. 승인 후 로그인할 수 있습니다.", 403)
            if row["status"] == "disabled":
                raise AuthError("비활성화된 계정입니다. 관리자에게 문의하세요.", 403)
            self.failures.pop(key, None)
            token = secrets.token_urlsafe(32)
            created = time.time()
            db.execute("DELETE FROM sessions WHERE expires_at < ?", (created,))
            db.execute("INSERT INTO sessions VALUES (?,?,?,?)", (token_digest(token), row["id"], created, created + SESSION_SECONDS))
            db.execute("UPDATE users SET last_login_at=? WHERE id=?", (now(), row["id"]))
            return token, self._public(db.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone())

    def logout(self, token: str | None) -> None:
        if not token:
            return
        self.ensure()
        with self.lock, self.transaction() as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (token_digest(token),))

    def user_for_token(self, token: str | None) -> dict:
        if not token:
            raise AuthError("로그인이 필요합니다.")
        self.ensure()
        current = time.time()
        with self.lock, self.transaction() as db:
            row = db.execute("SELECT users.*, sessions.expires_at FROM sessions JOIN users ON users.id = sessions.user_id"
                             " WHERE sessions.token_hash=?", (token_digest(token),)).fetchone()
            if not row or row["expires_at"] < current or row["status"] != "active":
                if row:
                    db.execute("DELETE FROM sessions WHERE token_hash=?", (token_digest(token),))
                raise AuthError("로그인이 필요합니다. 세션이 만료되었을 수 있습니다.")
            # Sliding expiry: active users stay logged in; idle sessions end after 12 hours.
            if row["expires_at"] - current < SESSION_SECONDS / 2:
                db.execute("UPDATE sessions SET expires_at=? WHERE token_hash=?", (current + SESSION_SECONDS, token_digest(token)))
            return self._public(row)

    def change_password(self, user_id: str, current_password, new_password) -> None:
        self.ensure()
        validate_password(new_password)
        with self.lock, self.transaction() as db:
            row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            if not row or not isinstance(current_password, str) or not verify_password(current_password, row["password_hash"]):
                raise ValueError("현재 비밀번호가 올바르지 않습니다.")
            if current_password == new_password:
                raise ValueError("새 비밀번호가 현재 비밀번호와 같습니다.")
            db.execute("UPDATE users SET password_hash=?, default_password=0 WHERE id=?", (hash_password(new_password), user_id))

    # ---- administration --------------------------------------------------------

    def users(self) -> list[dict]:
        self.ensure()
        with self.lock, self.transaction() as db:
            rows = db.execute("SELECT * FROM users ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'active' THEN 1 ELSE 2 END, created_at").fetchall()
            return [self._public(row) for row in rows]

    @staticmethod
    def _target(db, user_id):
        row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise ValueError("사용자를 찾을 수 없습니다.")
        return row

    @staticmethod
    def _active_admins(db, excluding: str) -> int:
        rows = db.execute("SELECT permissions FROM users WHERE status='active' AND id<>?", (excluding,)).fetchall()
        return sum("admin" in json.loads(row["permissions"]) for row in rows)

    def approve(self, user_id: str, permissions, actor: dict) -> dict:
        granted = clean_permissions(permissions)
        with self.lock, self.transaction() as db:
            row = self._target(db, user_id)
            if row["status"] != "pending":
                raise ValueError("승인 대기 중인 계정만 승인할 수 있습니다.")
            db.execute("UPDATE users SET status='active', permissions=?, approved_at=?, approved_by=? WHERE id=?",
                       (json.dumps(granted), now(), actor["username"], user_id))
            return self._public(self._target(db, user_id))

    def reject(self, user_id: str) -> None:
        with self.lock, self.transaction() as db:
            if self._target(db, user_id)["status"] != "pending":
                raise ValueError("승인 대기 중인 계정만 거절할 수 있습니다.")
            db.execute("DELETE FROM users WHERE id=?", (user_id,))

    def update_user(self, user_id: str, data: dict, actor: dict) -> dict:
        with self.lock, self.transaction() as db:
            row = self._target(db, user_id)
            if row["status"] == "pending":
                raise ValueError("승인 대기 중인 계정은 승인 또는 거절하세요.")
            permissions = json.loads(row["permissions"])
            status = row["status"]
            if "permissions" in data:
                permissions = clean_permissions(data["permissions"])
            if "status" in data:
                if data["status"] not in {"active", "disabled"}:
                    raise ValueError("상태 값이 올바르지 않습니다.")
                status = data["status"]
            losing_admin = "admin" in json.loads(row["permissions"]) and ("admin" not in permissions or status != "active")
            if losing_admin and user_id == actor["id"]:
                raise ValueError("자신의 관리자 권한이나 계정 상태는 변경할 수 없습니다.")
            if losing_admin and not self._active_admins(db, user_id):
                raise ValueError("활성 관리자가 최소 한 명은 있어야 합니다.")
            db.execute("UPDATE users SET permissions=?, status=? WHERE id=?", (json.dumps(permissions), status, user_id))
            if status != "active":
                db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            return self._public(self._target(db, user_id))

    def reset_password(self, user_id: str, new_password) -> None:
        validate_password(new_password)
        with self.lock, self.transaction() as db:
            self._target(db, user_id)
            db.execute("UPDATE users SET password_hash=?, default_password=1 WHERE id=?", (hash_password(new_password), user_id))
            db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))

    def delete_user(self, user_id: str, actor: dict) -> None:
        with self.lock, self.transaction() as db:
            row = self._target(db, user_id)
            if user_id == actor["id"]:
                raise ValueError("자신의 계정은 삭제할 수 없습니다.")
            if "admin" in json.loads(row["permissions"]) and row["status"] == "active" and not self._active_admins(db, user_id):
                raise ValueError("활성 관리자가 최소 한 명은 있어야 합니다.")
            db.execute("DELETE FROM users WHERE id=?", (user_id,))
