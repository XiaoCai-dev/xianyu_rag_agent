"""FastAPI 应用入口。

启动: uvicorn web.app:app --host 0.0.0.0 --port 8000

注意：``web/__init__.py`` 已负责加载 .env，无需在此重复。

鉴权范围:
    除 ``/api/auth/*``、``/api/health``、静态资源与文档页外，所有 /api 接口
    都要求登录（Bearer 令牌或 Cookie）。此前控制面完全裸奔，公网部署等于
    把 API Key、Cookie、提示词一并交出去。
"""

import logging
import os

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger

from utils.logger_setup import intercept_stdlib_logging, setup_logging

from . import auth as auth_store
from . import xianyu_accounts
from .routers import dashboard, conversations, rag, prompts, config, logs, accounts
from .routers import auth as auth_router
from .security import require_auth

# web 进程日志落盘（data/logs/web.log），网页「运行日志」可直接查看
_log_path = setup_logging("web")
intercept_stdlib_logging(logging.INFO)
logger.info(f"Web 服务启动，日志文件: {_log_path}")

# 首次启动创建 admin 并生成随机初始密码（已存在用户时什么都不做）
auth_store.bootstrap()

# 把 .env 里已有的 COOKIES_STR 导入成第一条闲鱼账号，避免升级后登录态「消失」
xianyu_accounts.bootstrap_from_env()

app = FastAPI(
    title="闲鱼 RAG Agent 管理后台",
    version="1.0.0",
    description="闲鱼智能客服的管控平台：会话、知识库、提示词、配置与日志。",
)

# 前后端同源部署，默认无需跨域；需要独立前端时用 CORS_ORIGINS 显式放开
_origins = [o.strip() for o in (os.getenv("CORS_ORIGINS") or "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["*"],
    allow_credentials=bool(_origins),
    allow_methods=["*"],
    allow_headers=["*"],
)

# 公开路由：登录/注册本身不能要求登录
app.include_router(auth_router.router)

# 业务路由：统一挂鉴权
_protected = [Depends(require_auth)]
app.include_router(dashboard.router, dependencies=_protected)
app.include_router(conversations.router, dependencies=_protected)
app.include_router(accounts.router, dependencies=_protected)
app.include_router(rag.router, dependencies=_protected)
app.include_router(prompts.router, dependencies=_protected)
app.include_router(config.router, dependencies=_protected)
app.include_router(logs.router, dependencies=_protected)


@app.get("/api/health")
def health():
    return {"status": "ok"}


# 前端静态资源（CSS/JS）
class NoCacheStaticFiles(StaticFiles):
    """静态资源强制协商缓存。

    Starlette 默认不发 Cache-Control，浏览器就会启用启发式缓存 ——
    改完前端普通刷新根本不回源，页面还是旧的，只能硬刷新。
    这里统一加 no-cache：浏览器每次都会带 If-None-Match 来问，
    没变就 304（几乎零成本），变了立刻拿到新文件。
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


_STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(_STATIC_DIR):
    app.mount("/static", NoCacheStaticFiles(directory=_STATIC_DIR), name="static")


def _index_response() -> FileResponse:
    """返回 index.html，并禁止缓存 —— 否则改了入口页也看不到。"""
    resp = FileResponse(os.path.join(_STATIC_DIR, "index.html"))
    resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


@app.get("/")
def spa():
    index = os.path.join(_STATIC_DIR, "index.html")
    if not os.path.exists(index):
        return JSONResponse(
            {"error": "前端资源缺失", "hint": "请确认 web/static/index.html 存在"},
            status_code=500,
        )
    return _index_response()


@app.get("/{full_path:path}")
def spa_fallback(full_path: str):
    """前端用 hash 路由，理论上不需要 fallback；保留以兼容直接访问子路径。"""
    if full_path.startswith(("api/", "static/", "docs", "openapi.json")):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    index = os.path.join(_STATIC_DIR, "index.html")
    if os.path.exists(index):
        return _index_response()
    return JSONResponse({"detail": "Not Found"}, status_code=404)
