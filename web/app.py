"""FastAPI 应用入口。

启动: uvicorn web.app:app --host 0.0.0.0 --port 8000

注意：``web/__init__.py`` 已负责加载 .env，无需在此重复。
"""

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger

from utils.logger_setup import intercept_stdlib_logging, setup_logging

from .routers import dashboard, conversations, rag, prompts, config, logs

# web 进程日志落盘（data/logs/web.log），网页「运行日志」可直接查看
_log_path = setup_logging("web")
intercept_stdlib_logging(logging.INFO)
logger.info(f"Web 服务启动，日志文件: {_log_path}")

app = FastAPI(
    title="闲鱼 RAG Agent 后端 API",
    version="0.2.0",
    description="纯后端服务：不再内置前端页面，交互请使用 /docs 或自行接入客户端。",
)

# 允许本地开发时前端跨域
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 注册 API 路由
app.include_router(dashboard.router)
app.include_router(conversations.router)
app.include_router(rag.router)
app.include_router(prompts.router)
app.include_router(config.router)
app.include_router(logs.router)


@app.get("/api/health")
def health():
    return {"status": "ok"}


# 根路径：不再提供页面，只给出 API 入口，避免访问 / 时误以为服务挂了
@app.get("/")
def root():
    return {
        "service": "闲鱼 RAG Agent 后端 API",
        "version": app.version,
        "docs": "/docs",
        "openapi": "/openapi.json",
        "health": "/api/health",
        "note": "前端已移除，本服务仅暴露 REST API",
    }
