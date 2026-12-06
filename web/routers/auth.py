"""账号接口：登录 / 当前用户 / 改密。

账号策略:
    系统只有一个管理员账号，由首次启动自动创建并生成随机密码。
    前端不提供注册入口；``/register`` 默认关闭（``ALLOW_REGISTER=0``），
    仅保留给需要临时开号的场景，改 .env 后重启 web 进程才生效。
"""

import os
import time
from typing import Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .. import auth as store
from ..security import require_auth

router = APIRouter(prefix="/api/auth", tags=["auth"])

# 登录失败限流：同一 IP 连续失败 5 次锁 60 秒，防在线爆破
_MAX_FAILS = 5
_LOCK_SECONDS = 60
_fails: Dict[str, list] = {}


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_lock(ip: str) -> None:
    record = _fails.get(ip)
    if not record:
        return
    count, until = record
    if count >= _MAX_FAILS and time.time() < until:
        wait = int(until - time.time()) + 1
        raise HTTPException(429, f"尝试过于频繁，请 {wait} 秒后再试")


def _record_fail(ip: str) -> None:
    count, _ = _fails.get(ip, (0, 0))
    _fails[ip] = (count + 1, time.time() + _LOCK_SECONDS)


def _clear_fail(ip: str) -> None:
    _fails.pop(ip, None)


def allow_register() -> bool:
    """默认关闭；只有显式设置 ALLOW_REGISTER=1 才允许开新号。"""
    return (os.getenv("ALLOW_REGISTER") or "0").strip().lower() in ("1", "true", "yes", "on")


# ----------------------------------------------------------------------
class LoginBody(BaseModel):
    username: str
    password: str


class RegisterBody(BaseModel):
    username: str
    password: str


class PasswordBody(BaseModel):
    old_password: str
    new_password: str


@router.get("/bootstrap-info")
def bootstrap_info():
    """登录页用：是否还有初始密码文件，以及注册是否开放。"""
    return {
        "has_initial_password": store.initial_password_exists(),
        "password_file": "data/initial_password.txt",
        "register_open": allow_register(),
        "has_users": store.count_users() > 0,
    }


@router.post("/login")
def login(body: LoginBody, request: Request):
    ip = _client_ip(request)
    _check_lock(ip)

    user = store.authenticate(body.username.strip(), body.password)
    if not user:
        _record_fail(ip)
        raise HTTPException(401, "用户名或密码不正确")

    _clear_fail(ip)
    return {"token": store.make_token(user["username"]), "user": user}


@router.post("/register")
def register(body: RegisterBody):
    if not allow_register():
        raise HTTPException(403, "注册已关闭：系统仅保留一个管理员账号")
    try:
        user = store.create_user(body.username.strip(), body.password)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"token": store.make_token(user["username"]), "user": user}


@router.get("/me")
def me(request: Request, _=Depends(require_auth)):
    """由 require_auth 注入 request.state.user。"""
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(401, "未登录")
    return {"user": user}


@router.get("/users")
def list_accounts(_=Depends(require_auth)):
    """账号列表（不含任何密码字段）。"""
    return {"items": store.list_users()}


@router.post("/password")
def update_password(body: PasswordBody, request: Request, _=Depends(require_auth)):
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(401, "未登录")
    try:
        store.change_password(user["username"], body.old_password, body.new_password)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    # 改密后旧令牌仍有效（无状态），这里下发新令牌方便前端替换
    return {"ok": True, "token": store.make_token(user["username"])}
