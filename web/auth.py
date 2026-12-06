"""账号与令牌。

设计取舍:
    - 只用标准库（hashlib / hmac / secrets / sqlite3），不引入 jwt、passlib 等依赖，
      避免为一个单店铺后台多装一套密码学栈；
    - 用户库独立为 ``data/auth.db``，与业务库 ``chat_history.db`` 分离，
      这样备份/迁移业务数据时不会把账号一起带走；
    - 首次启动若库中没有任何用户，自动创建 admin 并生成随机初始密码，
      写入 ``data/initial_password.txt``（0600）同时打印到日志；
      该文件在用户改密后自动删除，避免明文长期驻留磁盘。

令牌格式: ``base64url(payload).base64url(hmac_sha256(secret, payload))``
    无状态，服务重启后仍有效；密钥持久化在 ``data/.secret_key``。
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from typing import Dict, List, Optional

from loguru import logger

from utils.env_file import PROJECT_ROOT

DATA_DIR = os.path.join(PROJECT_ROOT, "data")
AUTH_DB_PATH = os.getenv("AUTH_DB_PATH") or os.path.join(DATA_DIR, "auth.db")
SECRET_PATH = os.path.join(DATA_DIR, ".secret_key")
INITIAL_PWD_PATH = os.path.join(DATA_DIR, "initial_password.txt")

TOKEN_TTL = int(os.getenv("TOKEN_TTL", str(7 * 24 * 3600)))  # 默认 7 天
_PBKDF2_ROUNDS = 200_000
# 去掉容易混淆的字符（0/O/1/l/I），方便用户手抄
_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"


# ----------------------------------------------------------------------
# 基础工具
# ----------------------------------------------------------------------
def _connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(AUTH_DB_PATH), exist_ok=True)
    conn = sqlite3.connect(AUTH_DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _init_db() -> None:
    conn = _connect()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                salt          TEXT NOT NULL,
                role          TEXT NOT NULL DEFAULT 'admin',
                created_at    TEXT NOT NULL,
                last_login_at TEXT
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def hash_password(password: str, salt: Optional[str] = None) -> Dict[str, str]:
    """PBKDF2-HMAC-SHA256 派生，返回 {hash, salt}。"""
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), _PBKDF2_ROUNDS
    )
    return {"hash": digest.hex(), "salt": salt}


def verify_password(password: str, password_hash: str, salt: str) -> bool:
    candidate = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), _PBKDF2_ROUNDS
    ).hex()
    return hmac.compare_digest(candidate, password_hash)


# ----------------------------------------------------------------------
# 用户 CRUD
# ----------------------------------------------------------------------
def count_users() -> int:
    _init_db()
    conn = _connect()
    try:
        return conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
    finally:
        conn.close()


def list_users() -> List[Dict]:
    _init_db()
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT id, username, role, created_at, last_login_at FROM users ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_user(username: str) -> Optional[Dict]:
    _init_db()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ?", (username,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def create_user(username: str, password: str, role: str = "admin") -> Dict:
    """新建账号，用户名冲突时抛 ValueError。"""
    _init_db()
    username = (username or "").strip()
    if not username:
        raise ValueError("用户名不能为空")
    if len(password) < 6:
        raise ValueError("密码至少 6 位")

    cred = hash_password(password)
    conn = _connect()
    try:
        cur = conn.execute(
            """INSERT INTO users (username, password_hash, salt, role, created_at)
               VALUES (?, ?, ?, ?, datetime('now','localtime'))""",
            (username, cred["hash"], cred["salt"], role),
        )
        conn.commit()
        return {"id": cur.lastrowid, "username": username, "role": role}
    except sqlite3.IntegrityError as e:
        raise ValueError(f"用户名「{username}」已存在") from e
    finally:
        conn.close()


def authenticate(username: str, password: str) -> Optional[Dict]:
    """校验账号密码，成功时刷新 last_login_at 并返回用户信息。"""
    user = get_user(username)
    if not user:
        return None
    if not verify_password(password, user["password_hash"], user["salt"]):
        return None

    conn = _connect()
    try:
        conn.execute(
            "UPDATE users SET last_login_at = datetime('now','localtime') WHERE id = ?",
            (user["id"],),
        )
        conn.commit()
    finally:
        conn.close()

    return {"id": user["id"], "username": user["username"], "role": user["role"]}


def change_password(username: str, old_password: str, new_password: str) -> None:
    user = get_user(username)
    if not user:
        raise ValueError("账号不存在")
    if not verify_password(old_password, user["password_hash"], user["salt"]):
        raise ValueError("原密码不正确")
    if len(new_password) < 6:
        raise ValueError("新密码至少 6 位")

    cred = hash_password(new_password)
    conn = _connect()
    try:
        conn.execute(
            "UPDATE users SET password_hash = ?, salt = ? WHERE id = ?",
            (cred["hash"], cred["salt"], user["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    # 改密后清掉明文初始密码文件
    try:
        if os.path.exists(INITIAL_PWD_PATH):
            os.remove(INITIAL_PWD_PATH)
    except OSError:
        pass


# ----------------------------------------------------------------------
# 令牌
# ----------------------------------------------------------------------
def _load_secret() -> bytes:
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(SECRET_PATH):
        with open(SECRET_PATH, "rb") as f:
            data = f.read()
        if len(data) >= 32:
            return data
    secret = secrets.token_bytes(32)
    with open(SECRET_PATH, "wb") as f:
        f.write(secret)
    try:
        os.chmod(SECRET_PATH, 0o600)
    except OSError:
        pass
    return secret


_SECRET = _load_secret()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_token(username: str) -> str:
    payload = json.dumps(
        {"u": username, "exp": int(time.time()) + TOKEN_TTL, "n": secrets.token_hex(4)},
        separators=(",", ":"),
    ).encode()
    sig = hmac.new(_SECRET, payload, hashlib.sha256).digest()
    return f"{_b64e(payload)}.{_b64e(sig)}"


def verify_token(token: str) -> Optional[str]:
    """校验令牌，返回用户名；任何异常都当作未登录。"""
    if not token or "." not in token:
        return None
    try:
        head, sig = token.split(".", 1)
        payload = _b64d(head)
        expected = hmac.new(_SECRET, payload, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _b64d(sig)):
            return None
        data = json.loads(payload)
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return data.get("u")
    except Exception:  # noqa: BLE001
        return None


# ----------------------------------------------------------------------
# 首次启动引导
# ----------------------------------------------------------------------
def bootstrap() -> Optional[str]:
    """首次启动生成 admin + 随机密码。返回明文密码（仅首次），否则 None。"""
    if count_users() > 0:
        return None

    password = "".join(secrets.choice(_ALPHABET) for _ in range(14))
    create_user("admin", password, role="admin")

    os.makedirs(DATA_DIR, exist_ok=True)
    with open(INITIAL_PWD_PATH, "w", encoding="utf-8") as f:
        f.write(
            "闲鱼 RAG Agent — 初始管理员账号\n"
            "================================\n"
            f"用户名: admin\n"
            f"密码:   {password}\n\n"
            "登录后请立即在「账号设置」中修改密码，此文件会自动删除。\n"
            f"生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        )
    try:
        os.chmod(INITIAL_PWD_PATH, 0o600)
    except OSError:
        pass

    logger.warning("=" * 62)
    logger.warning("  首次启动：已创建管理员账号")
    logger.warning(f"  用户名: admin    密码: {password}")
    logger.warning(f"  同时写入: {INITIAL_PWD_PATH}")
    logger.warning("  登录后请尽快修改密码")
    logger.warning("=" * 62)
    return password


def initial_password_exists() -> bool:
    return os.path.exists(INITIAL_PWD_PATH)
