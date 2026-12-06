"""鉴权依赖。

单独成模块是为了避免 ``app.py`` 与 ``routers/auth.py`` 互相 import 造成循环依赖。
令牌既支持 ``Authorization: Bearer``（前端用），也支持 Cookie（方便直接浏览器调 /docs）。
"""

from fastapi import HTTPException, Request

from .auth import get_user, verify_token


def _extract_token(request: Request) -> str:
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.cookies.get("xy_token") or ""


def require_auth(request: Request):
    """校验令牌并把用户挂到 request.state，供下游路由读取。"""
    username = verify_token(_extract_token(request))
    if not username:
        raise HTTPException(401, "未登录或登录已过期")

    record = get_user(username)
    if not record:
        raise HTTPException(401, "账号已不存在")

    user = {"id": record["id"], "username": record["username"], "role": record["role"]}
    request.state.user = user
    return user
