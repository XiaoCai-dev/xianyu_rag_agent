"""闲鱼账号存储。

背景:
    Bot 启动时只读 ``.env`` 里的一个 ``COOKIES_STR``，因此天然只支持单账号。
    但卖家往往有多个闲鱼号（主号 / 小号），切换账号要手动改 .env 再重启，很容易出错。

本模块做的事:
    - 把多个闲鱼账号（Cookie + 昵称 + 状态）存进业务库的 ``xianyu_accounts`` 表；
    - 「启用」某个账号时，把它的 Cookie 写回 ``.env`` 的 ``COOKIES_STR``，
      并通过控制队列通知 bot 重启 —— 复用已有的单账号链路，不改造 Bot 的连接模型；
    - Cookie 里的 ``unb`` 就是闲鱼用户 ID，用它做唯一键，天然去重。

存储位置与对话历史同库（``CHAT_DB_PATH``），这样备份 ./data 就能一起带走。
"""

import os
import sqlite3
from datetime import datetime
from typing import Dict, List, Optional

from loguru import logger

from utils.env_file import ensure_env_file, resolve_env_path
from utils.xianyu_utils import merge_cookies_preserving_order, trans_cookies
from xianyu_login import get_cookie_store

# Cookie 中缺一不可的字段，与 selftest 的判定保持一致
REQUIRED_KEYS = ["unb", "_m_h5_tk", "cookie2", "cna"]


def _db_path() -> str:
    return os.getenv("CHAT_DB_PATH", "data/chat_history.db")


def _connect() -> sqlite3.Connection:
    path = _db_path()
    folder = os.path.dirname(path)
    if folder and not os.path.exists(folder):
        os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = _connect()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS xianyu_accounts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                unb         TEXT NOT NULL UNIQUE,
                nickname    TEXT NOT NULL DEFAULT '',
                cookies     TEXT NOT NULL,
                enabled     INTEGER NOT NULL DEFAULT 0,
                status      TEXT NOT NULL DEFAULT 'unknown',
                note        TEXT,
                created_at  TEXT NOT NULL,
                checked_at  TEXT
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def mask_cookie(cookie_str: str) -> str:
    """只露头尾，避免 Cookie 明文出现在列表里。"""
    if not cookie_str:
        return ''
    if len(cookie_str) <= 32:
        return cookie_str[:10] + '••••'
    return f"{cookie_str[:18]}••••••{cookie_str[-8:]}"


def cookie_state(cookie_str: str) -> Dict:
    """从 Cookie 本身推断登录态指标（不发网络请求）。

    这几个字段和 ``CookieStore.snapshot()`` 对齐：
        - ``cookie_count``    Cookie 字段总数
        - ``has_long_login``  是否带 ``havana_lgc2_77``（长登录 token，续期的前提）
        - ``has_h5_tk``       是否带 ``_m_h5_tk``（mtop 签名 token）
    """
    try:
        cookies = trans_cookies(cookie_str or '')
    except Exception:  # noqa: BLE001
        cookies = {}
    return {
        "cookie_count": len(cookies),
        "has_long_login": bool(cookies.get("havana_lgc2_77")),
        "has_h5_tk": bool(cookies.get("_m_h5_tk")),
    }


def _row_to_dict(row: sqlite3.Row, with_cookie: bool = False) -> Dict:
    data = {
        "id": row["id"],
        "unb": row["unb"],
        "nickname": row["nickname"] or f"闲鱼账号 {row['unb'][-4:]}",
        "enabled": bool(row["enabled"]),
        "status": row["status"],
        "note": row["note"] or '',
        "created_at": row["created_at"],
        "checked_at": row["checked_at"],
        "cookie_masked": mask_cookie(row["cookies"]),
        **cookie_state(row["cookies"]),
    }
    if with_cookie:
        data["cookies"] = row["cookies"]
    return data


def parse_cookie(cookie_str: str) -> Dict:
    """解析并校验 Cookie，返回 {cookies, unb}。失败抛 ValueError。"""
    raw = (cookie_str or '').strip()
    if not raw:
        raise ValueError("Cookie 不能为空")

    parsed = trans_cookies(raw)
    missing = [k for k in REQUIRED_KEYS if not parsed.get(k)]
    if missing:
        raise ValueError(f"Cookie 缺少必需字段: {', '.join(missing)}（请从 goofish.com 复制完整 Cookie）")

    return {"cookies": raw, "unb": str(parsed["unb"])}


# 保序合并的实现放在 utils 里，与 XianyuApis 共用同一份逻辑，避免两边漂移
_merge_cookies_preserving_order = merge_cookies_preserving_order


def list_accounts() -> List[Dict]:
    init_db()
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM xianyu_accounts ORDER BY enabled DESC, id ASC"
        ).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def get_account(account_id: int, with_cookie: bool = False) -> Optional[Dict]:
    init_db()
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM xianyu_accounts WHERE id = ?", (account_id,)).fetchone()
        return _row_to_dict(row, with_cookie) if row else None
    finally:
        conn.close()


def add_account(nickname: str, cookie_str: str, note: str = '') -> Dict:
    """新增账号；unb 已存在时覆盖其 Cookie（相当于更新登录态）。"""
    parsed = parse_cookie(cookie_str)
    init_db()

    conn = _connect()
    try:
        existing = conn.execute(
            "SELECT * FROM xianyu_accounts WHERE unb = ?", (parsed["unb"],)
        ).fetchone()

        if existing:
            conn.execute(
                """UPDATE xianyu_accounts
                   SET cookies = ?, nickname = COALESCE(NULLIF(?, ''), nickname),
                       note = COALESCE(NULLIF(?, ''), note), status = 'unknown', checked_at = NULL
                   WHERE unb = ?""",
                (parsed["cookies"], nickname.strip(), note.strip(), parsed["unb"]),
            )
            conn.commit()
            logger.info(f"闲鱼账号 Cookie 已更新: unb={parsed['unb']}")
            return _row_to_dict(
                conn.execute("SELECT * FROM xianyu_accounts WHERE unb = ?", (parsed["unb"],)).fetchone()
            )

        conn.execute(
            """INSERT INTO xianyu_accounts (unb, nickname, cookies, enabled, status, note, created_at)
               VALUES (?, ?, ?, 0, 'unknown', ?, ?)""",
            (
                parsed["unb"],
                nickname.strip() or f"闲鱼账号 {parsed['unb'][-4:]}",
                parsed["cookies"],
                note.strip(),
                datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            ),
        )
        conn.commit()
        new_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        logger.info(f"闲鱼账号已添加: unb={parsed['unb']} id={new_id}")
        return get_account(new_id)
    finally:
        conn.close()


def delete_account(account_id: int) -> bool:
    init_db()
    conn = _connect()
    try:
        row = conn.execute("SELECT enabled FROM xianyu_accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            return False
        if row["enabled"]:
            raise ValueError("该账号正在使用中，请先切换到其他账号再删除")
        conn.execute("DELETE FROM xianyu_accounts WHERE id = ?", (account_id,))
        conn.commit()
        return True
    finally:
        conn.close()


def enable_account(account_id: int) -> Dict:
    """把该账号设为启用：写回 .env 的 COOKIES_STR，其余账号置为备用。

    写盘统一走 ``CookieStore.save``，保证原子替换 ——
    bot 进程按 mtime 感知变更，不会读到半截 .env。
    重启 Bot 由调用方（路由层）下发控制命令。
    """
    init_db()
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM xianyu_accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            raise ValueError("账号不存在")

        conn.execute("UPDATE xianyu_accounts SET enabled = 0")
        conn.execute("UPDATE xianyu_accounts SET enabled = 1 WHERE id = ?", (account_id,))
        conn.commit()

        saved = get_cookie_store().save(row["cookies"], reason=f"切换到账号 {row['unb']}")
        if not saved:
            logger.warning("Cookie 写入 .env 未发生变更（内容与当前一致）")

        logger.info(f"已切换到闲鱼账号 unb={row['unb']}")
        return _row_to_dict(conn.execute("SELECT * FROM xianyu_accounts WHERE id = ?", (account_id,)).fetchone())
    finally:
        conn.close()


def verify_account(account_id: int) -> Dict:
    """对指定账号做一次真实探活（会请求 hasLogin.do，注意频控）。

    成功时把最新的 Cookie 写回（hasLogin 可能刷新短会话），
    并在账号启用状态下同步到 .env。
    """
    init_db()
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM xianyu_accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            raise ValueError("账号不存在")
        cookies_str, enabled, unb = row["cookies"], bool(row["enabled"]), row["unb"]
    finally:
        conn.close()

    from XianyuApis import XianyuApis

    apis = XianyuApis()
    apis.session.cookies.update(trans_cookies(cookies_str))
    try:
        ok = bool(apis.hasLogin())
    except Exception as e:  # noqa: BLE001
        set_status(account_id, "invalid")
        return {"ok": False, "detail": f"探活异常: {type(e).__name__}: {e}"}

    set_status(account_id, "ok" if ok else "invalid")
    if not ok:
        return {"ok": False, "detail": "登录态已失效，请重新复制 Cookie"}

    # hasLogin 会刷新短会话，把最新的写回库存。
    # 注意：requests 的 CookieJar 遍历顺序与原字符串不同，若直接拼接会「顺序变了
    # 但值没变」，导致每次都判定为有变更、白白重写 .env 并触发 Bot 热重载。
    # 因此先按原顺序合并，再按语义（解析后的字典）判断是否真的需要落盘。
    latest = _merge_cookies_preserving_order(
        cookies_str, '; '.join(f"{c.name}={c.value}" for c in apis.session.cookies)
    )
    if latest and latest != cookies_str:
        conn = _connect()
        try:
            conn.execute("UPDATE xianyu_accounts SET cookies = ? WHERE id = ?", (latest, account_id))
            conn.commit()
        finally:
            conn.close()
        if enabled:
            get_cookie_store().save(latest, reason=f"账号 {unb} 探活后续期")

    return {"ok": True, "detail": "登录态有效", "unb": unb}


def set_status(account_id: int, status: str) -> None:
    """记录最近一次校验结果：ok / invalid / unknown。"""
    init_db()
    conn = _connect()
    try:
        conn.execute(
            "UPDATE xianyu_accounts SET status = ?, checked_at = ? WHERE id = ?",
            (status, datetime.now().strftime('%Y-%m-%d %H:%M:%S'), account_id),
        )
        conn.commit()
    finally:
        conn.close()


def current_account() -> Optional[Dict]:
    """返回当前启用的账号（含 Cookie），没有则 None。"""
    init_db()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM xianyu_accounts WHERE enabled = 1 ORDER BY id LIMIT 1"
        ).fetchone()
        return _row_to_dict(row, with_cookie=True) if row else None
    finally:
        conn.close()


def bootstrap_from_env() -> None:
    """首次使用时，把 .env 里已有的 COOKIES_STR 导入成一条启用记录。

    这样升级到「多账号」后，用户原来的登录态不会凭空消失。
    """
    init_db()
    conn = _connect()
    try:
        count = conn.execute("SELECT COUNT(*) AS n FROM xianyu_accounts").fetchone()["n"]
    finally:
        conn.close()
    if count > 0:
        return

    cookie_str = (os.getenv("COOKIES_STR") or '').strip()
    if not cookie_str or cookie_str == "your_cookies_here":
        return

    try:
        parsed = parse_cookie(cookie_str)
    except ValueError as e:
        logger.warning(f"现有 COOKIES_STR 无法导入为闲鱼账号（{e}），请到「账号设置」手动添加")
        return

    conn = _connect()
    try:
        conn.execute(
            """INSERT INTO xianyu_accounts (unb, nickname, cookies, enabled, status, note, created_at)
               VALUES (?, ?, ?, 1, 'unknown', '从 .env 导入', ?)""",
            (parsed["unb"], f"闲鱼账号 {parsed['unb'][-4:]}", parsed["cookies"],
             datetime.now().strftime('%Y-%m-%d %H:%M:%S')),
        )
        conn.commit()
        logger.info(f"已从 .env 导入闲鱼账号 unb={parsed['unb']}")
    finally:
        conn.close()
