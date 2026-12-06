"""登录态维护的失败分类、冷却与计数。

为什么需要它（改造前的行为）：
    `XianyuApis.get_token()` 重试 2 次不成就 `sys.exit(1)` 把整个进程杀掉，
    容器靠 restart 策略拉起 —— 于是风控期间会变成「启动 → 请求 → 被杀 → 再启动」
    的循环，既刷爆日志又加重风控。

上游的做法是把失败分成两类：
    - **真实故障**（网络、接口业务失败、Cookie 真的失效）→ 累加计数，连续 100 次才禁用；
    - **风控/滑块/冷却类**（确定性可恢复，等着就行）→ 不计入计数，按更长间隔重试。

这个区分是整个方案里最容易漏、但收益最大的一处。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Dict, Optional

from loguru import logger

# 这些状态属于「等一会儿会自己好」，不计入失败计数
NOT_COUNTED_STATUSES = frozenset({
    "skipped_cooldown",                  # 冷却期内
    "skipped_message_cooldown",          # 收到消息后的静默期
    "skipped_captcha_required",          # 需要滑块，当前未处理
    "skipped_risk_control",              # 风控处理中
    "failed_captcha",                    # 滑块没通过（风控问题，不是 Cookie 坏了）
    "skipped_renew_disabled",            # 续期开关关闭
    "skipped_cache_lookup_failed",       # 缓存读取失败，本轮不发请求
})

# 各状态对应的重试间隔（秒）
RETRY_SLEEP = {
    "skipped_cooldown": 300,
    "skipped_message_cooldown": 300,
    "skipped_captcha_required": 180,
    "skipped_risk_control": 180,
    "failed_captcha": 180,
}
DEFAULT_RETRY_SLEEP = 5


@dataclass
class LoginState:
    """进程内登录态统计（单账号）。"""

    max_failures: int = int(os.getenv("LOGIN_MAX_FAILURES", "100"))
    message_cooldown: int = int(os.getenv("COOKIE_MESSAGE_COOLDOWN", "300"))
    last_message_at: float = 0.0
    last_refresh_at: float = 0.0
    last_status: str = ""
    consecutive_failures: int = 0
    total_refresh: int = 0
    total_renew: int = 0
    disabled: bool = False
    history: Dict[str, int] = field(default_factory=dict)

    # ---------- 分类 ----------
    @staticmethod
    def is_counted(status: str) -> bool:
        """该状态是否应计入失败次数。"""
        return status not in NOT_COUNTED_STATUSES

    @staticmethod
    def sleep_for(status: str) -> int:
        return RETRY_SLEEP.get(status, DEFAULT_RETRY_SLEEP)

    # ---------- 冷却 ----------
    def mark_message(self) -> None:
        """收到买家消息时调用：之后一段时间内不主动刷新 Cookie。"""
        self.last_message_at = time.time()

    def in_message_cooldown(self) -> bool:
        """是否处于「刚聊过天，先别动 Cookie」的静默期。"""
        if not self.last_message_at:
            return False
        return (time.time() - self.last_message_at) < self.message_cooldown

    def cooldown_remaining(self) -> int:
        if not self.last_message_at:
            return 0
        return max(0, int(self.message_cooldown - (time.time() - self.last_message_at)))

    # ---------- 记账 ----------
    def record_success(self, status: str = "success") -> None:
        self.last_status = status
        self.last_refresh_at = time.time()
        self.total_refresh += 1
        if self.consecutive_failures:
            logger.info(f"登录态恢复正常，清零连续失败计数（此前 {self.consecutive_failures} 次）")
        self.consecutive_failures = 0
        self.history[status] = self.history.get(status, 0) + 1

    def record_failure(self, status: str) -> bool:
        """记录一次失败，返回是否应当禁用账号。"""
        self.last_status = status
        self.history[status] = self.history.get(status, 0) + 1

        if not self.is_counted(status):
            logger.warning(f"登录态异常（{status}），属于可恢复场景，不计入禁用计数")
            return False

        self.consecutive_failures += 1
        logger.warning(
            f"登录态异常（{status}），连续失败 {self.consecutive_failures}/{self.max_failures}"
        )
        if self.consecutive_failures >= self.max_failures:
            self.disabled = True
            return True
        return False

    # ---------- 诊断 ----------
    def snapshot(self) -> Dict[str, object]:
        return {
            "last_status": self.last_status,
            "consecutive_failures": self.consecutive_failures,
            "total_refresh": self.total_refresh,
            "total_renew": self.total_renew,
            "in_message_cooldown": self.in_message_cooldown(),
            "cooldown_remaining": self.cooldown_remaining(),
            "disabled": self.disabled,
            "history": dict(self.history),
        }


_state: Optional[LoginState] = None


def get_login_state() -> LoginState:
    global _state
    if _state is None:
        _state = LoginState()
    return _state
