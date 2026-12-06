"""Cookie 单一真源与热更新。

背景（改造前的问题）：
    `XianyuLive.cookies_str` 是启动时从 .env 读出的一份**内存快照**，
    WebSocket 握手直接用它（main.py 建连处）。而 `XianyuApis.clear_duplicate_cookies()`
    只更新了 `self.session.cookies` 和 .env，**从不回写 `XianyuLive.cookies_str`**。
    于是续期或人工换 Cookie 之后重连，握手里带的仍是旧 Cookie —— 表现为
    「日志说刷新成功了，但账号还是掉线」。

本模块把 Cookie 收敛成一个可被多进程共享、可被外部修改后自动感知的真源：
    - 写入：原子替换（tmp + os.replace），避免 web 进程读到半截内容；
    - 读取：按 mtime 缓存，别的进程改过 .env 会自动重新加载；
    - 解析：统一走 utils.xianyu_utils.trans_cookies，不重复实现。
"""

from __future__ import annotations

import errno
import os
import tempfile
import threading
import time
from typing import Dict, Optional, Tuple

from loguru import logger

from utils.env_file import resolve_env_path
from utils.xianyu_utils import trans_cookies

_COOKIE_KEY = "COOKIES_STR"


class CookieStore:
    """读写 .env 中的 COOKIES_STR，并提供合并 Set-Cookie 的能力。"""

    def __init__(self, env_path: Optional[str] = None):
        self.env_path = env_path or resolve_env_path()
        self._lock = threading.RLock()
        self._cache: str = ""
        self._cache_mtime: float = 0.0
        self._last_saved_at: float = 0.0

    # ---------- 读 ----------
    def load(self, force: bool = False) -> str:
        """读取当前 Cookie 字符串；文件被外部修改时自动重新加载。"""
        with self._lock:
            try:
                mtime = os.path.getmtime(self.env_path)
            except OSError:
                return self._cache

            if not force and mtime == self._cache_mtime and self._cache:
                return self._cache

            try:
                with open(self.env_path, "r", encoding="utf-8") as f:
                    content = f.read()
            except OSError as e:
                logger.warning(f"读取 .env 失败，沿用内存中的 Cookie: {e}")
                return self._cache

            for line in content.splitlines():
                if line.startswith(f"{_COOKIE_KEY}="):
                    value = line[len(_COOKIE_KEY) + 1:].strip()
                    if value and value != self._cache:
                        if self._cache:
                            logger.info("检测到 .env 中的 Cookie 已更新，重新加载")
                        self._cache = value
                        self._cache_mtime = mtime
                    return self._cache
            return self._cache

    def as_dict(self) -> Dict[str, str]:
        return trans_cookies(self.load())

    def unb(self) -> str:
        return self.as_dict().get("unb", "")

    # ---------- 写 ----------
    def save(self, cookies_str: str, reason: str = "") -> bool:
        """原子写回 .env。返回是否真的发生了变更。"""
        cookies_str = (cookies_str or "").strip()
        if not cookies_str:
            return False

        with self._lock:
            if cookies_str == self.load():
                return False

            try:
                with open(self.env_path, "r", encoding="utf-8") as f:
                    lines = f.read().splitlines()

                replaced = False
                for idx, line in enumerate(lines):
                    if line.startswith(f"{_COOKIE_KEY}="):
                        lines[idx] = f"{_COOKIE_KEY}={cookies_str}"
                        replaced = True
                        break
                if not replaced:
                    lines.append(f"{_COOKIE_KEY}={cookies_str}")

                # 原子替换：同目录 tmp 文件 + os.replace，避免另一进程读到半截
                directory = os.path.dirname(os.path.abspath(self.env_path)) or "."
                fd, tmp_path = tempfile.mkstemp(prefix=".env.", dir=directory)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write("\n".join(lines) + "\n")
                    try:
                        os.replace(tmp_path, self.env_path)
                    except OSError as e:
                        # 容器里 `./.env:/app/.env` 是**文件级** bind mount，
                        # 内核不允许用 rename 覆盖挂载点，只会回 EBUSY/EXDEV。
                        # 这时退回原地覆盖写：虽然非原子，但 .env 只有几 KB，
                        # 写入窗口在微秒级；总好过「Cookie 永远存不进去」。
                        if e.errno not in (errno.EBUSY, errno.EXDEV, errno.EPERM):
                            raise
                        logger.warning(
                            f"os.replace 被拒（errno={e.errno} {e.strerror}），"
                            f"改用原地覆盖写：{self.env_path}"
                        )
                        with open(self.env_path, "w", encoding="utf-8") as f:
                            f.write("\n".join(lines) + "\n")
                finally:
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)

                self._cache = cookies_str
                self._cache_mtime = os.path.getmtime(self.env_path)
                self._last_saved_at = time.time()
                logger.info(f"Cookie 已写回 .env{'（' + reason + '）' if reason else ''}")
                return True
            except Exception as e:
                logger.error(f"写回 .env 失败: {e}")
                return False

    # ---------- Set-Cookie 合并 ----------
    @staticmethod
    def parse_set_cookie(raw: str) -> Optional[Tuple[str, str]]:
        """解析单个 Set-Cookie 头，返回 (name, value)。"""
        if not raw or "=" not in raw:
            return None
        pair = raw.split(";", 1)[0].strip()
        if "=" not in pair:
            return None
        name, value = pair.split("=", 1)
        name, value = name.strip(), value.strip()
        return (name, value) if name else None

    @classmethod
    def merge(cls, base: str, set_cookie_headers: list[str]) -> Tuple[str, list[str]]:
        """把 Set-Cookie 头合并进 Cookie 字符串。

        Returns:
            (新 Cookie 字符串, 实际变更的字段名列表)
        """
        if not set_cookie_headers:
            return base, []

        try:
            merged = dict(trans_cookies(base)) if base else {}
        except Exception:
            merged = {}

        changed: list[str] = []
        for raw in set_cookie_headers:
            parsed = cls.parse_set_cookie(raw)
            if not parsed:
                continue
            name, value = parsed
            # 删除型 Set-Cookie（Max-Age=0 / 1970）不应写入
            if "Max-Age=0" in raw or "1970" in raw:
                continue
            if merged.get(name) != value:
                if name not in changed:
                    changed.append(name)
                merged[name] = value

        if not changed:
            return base, []
        return "; ".join(f"{k}={v}" for k, v in merged.items()), changed

    def snapshot(self) -> Dict[str, object]:
        """给日志/诊断用的当前状态快照（不返回 Cookie 明文）。"""
        cookies = self.as_dict()
        return {
            "env_path": self.env_path,
            "cookie_count": len(cookies),
            "unb": cookies.get("unb", ""),
            "has_long_login": bool(cookies.get("havana_lgc2_77")),
            "has_h5_tk": bool(cookies.get("_m_h5_tk")),
            "mtime": self._cache_mtime,
            "last_saved_at": self._last_saved_at,
        }


_store: Optional[CookieStore] = None


def get_cookie_store() -> CookieStore:
    """进程内单例。"""
    global _store
    if _store is None:
        _store = CookieStore()
    return _store
