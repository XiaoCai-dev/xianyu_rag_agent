"""登录态维持（P0/P1）。

用法（main.py 接入见 docs/登录态维持方案.md）：
    from xianyu_login import LoginGuard, get_cookie_store

    guard = LoginGuard(self.xianyu, account_id=self.myid)
    outcome = guard.ensure_token()
    if outcome.ok:
        self.current_token = outcome.token

模块划分：
    cookie_store  单一真源 + 原子写 + 外部变更感知
    renewer       三个 do 接口续期（只有 setLoginSettings 算成功）
    state         失败分类、冷却、连续失败计数
    guard         把上面三者串成 ensure_token / probe
"""

from .cookie_store import CookieStore, get_cookie_store
from .guard import LoginGuard, TokenOutcome, looks_like_captcha, looks_like_session_expired
from .renewer import CookieRenewer, RenewResult, get_renewer
from .state import LoginState, get_login_state

__all__ = [
    "CookieStore",
    "get_cookie_store",
    "CookieRenewer",
    "RenewResult",
    "get_renewer",
    "LoginState",
    "get_login_state",
    "LoginGuard",
    "TokenOutcome",
    "looks_like_captcha",
    "looks_like_session_expired",
]
