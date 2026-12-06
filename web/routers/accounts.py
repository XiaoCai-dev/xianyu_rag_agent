"""闲鱼账号管理：添加、查看、启用、探活、删除。

设计说明:
    库里存多个账号，但 Bot 仍然只跑一个连接 ——「启用」的本质是把该账号的
    Cookie 写回 ``.env`` 的 ``COOKIES_STR``，再通知 Bot 重启加载。
    这样多账号管理不需要改造 Bot 的连接模型，风险最小。
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import xianyu_accounts as store
from ..deps import get_context_manager

router = APIRouter(prefix="/api/accounts", tags=["accounts"])


class AccountBody(BaseModel):
    nickname: str = ""
    cookies: str
    note: str = ""


@router.get("")
def list_accounts():
    """全部闲鱼账号（Cookie 已掩码，附带登录态指标）。"""
    items = store.list_accounts()
    return {
        "items": items,
        "total": len(items),
        "enabled": next((a for a in items if a["enabled"]), None),
    }


@router.post("")
def add_account(body: AccountBody):
    """新增账号。unb 已存在时更新其 Cookie（等同刷新登录态）。"""
    try:
        account = store.add_account(body.nickname, body.cookies, body.note)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"account": account}


@router.put("/{account_id}/enable")
def enable_account(account_id: int):
    """切换 Bot 使用的账号：写 .env → 下发 restart_bot。"""
    try:
        account = store.enable_account(account_id)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e

    control_id = get_context_manager().enqueue_control("restart_bot")
    return {
        "account": account,
        "control_id": control_id,
        "message": f"已切换到「{account['nickname']}」，Bot 将在约 10 秒内重启并加载新 Cookie",
    }


@router.post("/{account_id}/verify")
def verify_account(account_id: int):
    """真实探活一次（会请求 hasLogin.do）。不要连续点。"""
    try:
        result = store.verify_account(account_id)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return result


@router.delete("/{account_id}")
def delete_account(account_id: int):
    try:
        ok = store.delete_account(account_id)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if not ok:
        raise HTTPException(404, "账号不存在")
    return {"deleted": True, "id": account_id}
