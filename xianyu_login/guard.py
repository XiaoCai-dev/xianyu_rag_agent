"""登录态守卫：对外只暴露 ensure_token / probe / current_cookies。

决策链（顺序不能乱）：
    1. 账号已禁用 → 直接跳过
    2. 刚聊过天 → 静默期，本轮不主动刷新
    3. 直接取 Token（Cookie 还有效时这是最快的路，一次 HTTP）
    4. 取不到 → 看错误码是不是 Session 过期
       - 不是（网络/限流/接口业务失败）→ 记一次真实失败，等下一轮
       - 是 → 走接口续期
    5. 续期成功 → 重载 Cookie → 再取一次 Token
    6. 仍失败 → 记失败，超过阈值才禁用

第 4 步的判定很关键：**只有 Session 过期才值得续期**。Token 过期只是凭证过期，
Cookie 还好好的，这时候去续期纯属浪费请求、还可能踩风控。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from loguru import logger

from utils.xianyu_utils import trans_cookies

from .cookie_store import CookieStore, get_cookie_store
from .renewer import get_renewer
from .state import LoginState, get_login_state

# 判定 Session 失效的错误码（来自 mtop 响应 ret 数组）
_SESSION_EXPIRED_MARKERS = (
    "FAIL_SYS_SESSION_EXPIRED",
    "FAIL_SYS_SESSION_EXPIRED::",
    "Session过期",
    "SESSION_EXPIRED",
)
# 滑块/风控标记
_CAPTCHA_MARKERS = ("RGV587_ERROR", "被挤爆", "USER_VALIDATE", "FAIL_SYS_USER_VALIDATE")


@dataclass
class TokenOutcome:
    """一次取 Token 的结果。"""

    token: Optional[str]
    status: str          # success / failed_token / failed_renew / skipped_* / disabled
    renewed: bool = False
    message: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.token)


def looks_like_session_expired(error_text: str) -> bool:
    return any(marker in (error_text or "") for marker in _SESSION_EXPIRED_MARKERS)


def looks_like_captcha(error_text: str) -> bool:
    return any(marker in (error_text or "") for marker in _CAPTCHA_MARKERS)


class LoginGuard:
    """把 Cookie 存储、续期、失败分类串成一条可调用的链。"""

    def __init__(self, apis, store: Optional[CookieStore] = None, account_id: str = ""):
        self.apis = apis                    # XianyuApis 实例
        self.store = store or get_cookie_store()
        self.state: LoginState = get_login_state()
        self.account_id = account_id or self.store.unb()

    # ---------- 对外 ----------
    def current_cookies(self) -> str:
        """当前应当用于建连的 Cookie（会感知外部 .env 变更）。"""
        return self.store.load()

    def ensure_token(self, force: bool = False) -> TokenOutcome:
        """确保拿到一个可用 Token；必要时先续期 Cookie。"""
        if self.state.disabled:
            return TokenOutcome(None, "disabled", message="账号已因连续失败被禁用")

        if not force and self.state.in_message_cooldown():
            return TokenOutcome(
                None,
                "skipped_message_cooldown",
                message=f"消息静默期，剩余 {self.state.cooldown_remaining()} 秒",
            )

        # 1. 直接取 Token
        token, err = self._fetch_token()
        if token:
            self.state.record_success()
            return TokenOutcome(token, "success")

        # 2. 分类
        if looks_like_captcha(err):
            self.state.record_failure("skipped_captcha_required")
            logger.warning(f"【{self.account_id}】取 Token 触发风控/滑块，本轮不续期，等待下次")
            return TokenOutcome(None, "skipped_captcha_required", message=err)

        if not looks_like_session_expired(err):
            self.state.record_failure("failed_token")
            return TokenOutcome(None, "failed_token", message=err or "取 Token 失败")

        # 3. Session 过期 → 接口续期
        logger.warning(f"【{self.account_id}】Session 已过期，开始接口续期")
        old_cookies = self.store.load()
        result = get_renewer().renew(old_cookies, self.account_id)
        self.state.total_renew += 1

        if result.new_cookies_str and result.new_cookies_str != old_cookies:
            self.store.save(result.new_cookies_str, reason="接口续期")
            self.reload_cookies()

        if not result.success:
            self.state.record_failure("failed_renew")
            return TokenOutcome(None, "failed_renew", renewed=False, message=result.message)

        # 4. 续期成功 → 再取一次
        token, err = self._fetch_token()
        if token:
            self.state.record_success()
            logger.info(f"【{self.account_id}】接口续期后 Token 已恢复")
            return TokenOutcome(token, "success", renewed=True)

        self.state.record_failure("failed_after_renew")
        return TokenOutcome(None, "failed_after_renew", renewed=True, message=err)

    def reload_cookies(self, cookies_str: Optional[str] = None) -> str:
        """把最新 Cookie 灌进 XianyuApis 的 session。"""
        cookies_str = cookies_str or self.store.load()
        cookies = trans_cookies(cookies_str)
        if not cookies:
            return cookies_str
        # 先清空再写入，避免旧字段残留（update 是增量语义）
        self.apis.session.cookies.clear()
        # 逐条 set 并显式指定 domain：cookies.update(dict) 会写进 domain 为空的条目，
        # 之后响应里的 Set-Cookie 又按 .goofish.com 存一份，同名 cookie 就有了两条，
        # 取 token 时抛 CookieConflictError（实测把整条买家消息处理打挂）。
        for key, value in cookies.items():
            self.apis.session.cookies.set(key, value, domain=".goofish.com")
        return cookies_str

    def probe(self) -> bool:
        """轻量探活：调 hasLogin.do 确认登录态是否还在。"""
        try:
            ok = bool(self.apis.hasLogin())
            if ok:
                self.state.record_success("probe_ok")
            else:
                self.state.record_failure("failed_probe")
            return ok
        except Exception as e:
            logger.warning(f"【{self.account_id}】登录态探活异常: {e}")
            self.state.record_failure("failed_probe")
            return False

    def mark_message(self) -> None:
        """收到买家消息时调用，进入静默期。"""
        self.state.mark_message()

    def sleep_seconds(self, status: str) -> int:
        return self.state.sleep_for(status)

    def snapshot(self) -> dict:
        return {
            "account": self.account_id,
            "cookie": self.store.snapshot(),
            "state": self.state.snapshot(),
        }

    # ---------- 内部 ----------
    def _fetch_token(self):
        """调 XianyuApis 取 Token，返回 (token, 错误文本)。"""
        try:
            result = self.apis.get_token(self._device_id(), allow_exit=False)
        except Exception as e:
            return None, str(e)

        if not result:
            return None, getattr(self.apis, "last_token_error", "") or "取 Token 返回空"

        try:
            token = (result.get("data") or {}).get("accessToken")
        except AttributeError:
            return None, "Token 响应格式异常"
        if token:
            return token, ""
        return None, str(getattr(self.apis, "last_token_error", "") or result)[:300]

    def _device_id(self) -> str:
        """沿用 XianyuLive 算好的 device_id；没有就按 unb 现算。"""
        device_id = getattr(self.apis, "device_id", "") or ""
        if device_id:
            return device_id
        from utils.xianyu_utils import generate_device_id

        return generate_device_id(self.store.unb())
