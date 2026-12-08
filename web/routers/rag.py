"""RAG 知识库管理：列表、上传入库、删除、检索测试。"""

import os
import sqlite3
import tempfile

from fastapi import APIRouter, File, Form, UploadFile, HTTPException

from ..deps import get_rag, get_rag_error, get_context_manager

router = APIRouter(prefix="/api/rag", tags=["rag"])


def _rag_or_503():
    """取 RAG 实例，不可用时抛出带原因的 503，便于前端定位配置问题。"""
    rag = get_rag()
    if not rag:
        raise HTTPException(503, f"RAG 未就绪：{get_rag_error() or '未知原因'}")
    return rag


def _attach_item_titles(db_path: str, docs: list) -> None:
    """给商品专属文档补上商品名。

    只显示一串 item_id，用户根本看不出这条知识绑在哪个商品上 ——
    「知识库明明有内容却不生效」十有八九是绑错了商品（比如绑在 A 商品上，
    却在 B 商品的会话里测试）。这里从 items 表把描述第一行带出来。
    """
    ids = {d.get("item_id") for d in docs if d.get("item_id")}
    if not ids:
        return
    titles = {}
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            placeholders = ",".join("?" * len(ids))
            for row in conn.execute(
                f"SELECT item_id, description FROM items WHERE item_id IN ({placeholders})",
                tuple(ids),
            ):
                first_line = (row["description"] or "").strip().splitlines()
                titles[row["item_id"]] = first_line[0][:40] if first_line else ""
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 展示用信息，取不到就不显示
        return
    for d in docs:
        d["item_title"] = titles.get(d.get("item_id") or "", "")


@router.get("")
def list_docs():
    """列出所有知识文档。"""
    rag = _rag_or_503()
    docs = rag.list_documents()
    _attach_item_titles(get_context_manager().db_path, docs)
    return {"items": docs, "stats": rag.stats()}


@router.post("/ingest")
async def ingest_doc(
    file: UploadFile = File(...),
    scope: str = Form("shop"),
    item_id: str = Form(None),
    title: str = Form(None),
):
    """上传文档并入库。支持 txt/md。"""
    rag = _rag_or_503()
    if scope == "item" and not item_id:
        raise HTTPException(400, "scope=item 时必须提供 item_id")

    raw = await file.read()
    if not raw.strip():
        raise HTTPException(400, "文件内容为空，无法入库")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("gbk", errors="ignore")

    doc_title = title or os.path.splitext(file.filename or "未命名")[0]
    try:
        n = rag.ingest(text=text, scope=scope, item_id=item_id, title=doc_title)
    except Exception as e:  # noqa: BLE001 - 把向量化失败原因透出
        raise HTTPException(500, f"入库失败（向量化异常）：{e}") from e
    if n == 0:
        raise HTTPException(400, "切分后没有有效内容，请确认文档不是只有空白字符")
    return {"ingested_chunks": n, "title": doc_title, "scope": scope, "item_id": item_id}


@router.delete("/{doc_id}")
def delete_doc(doc_id: str):
    """删除指定文档。"""
    rag = _rag_or_503()
    removed = rag.delete_document(doc_id)
    return {"removed": removed, "doc_id": doc_id}


@router.post("/{doc_id}/rebind")
def rebind_doc(doc_id: str, item_id: str = None, scope: str = None):
    """把文档重新绑定到另一个商品（商品下架重发、item_id 变了时用）。

    只改元数据，不动原文和向量 —— 换绑定没必要重算 embedding，更不该
    改变已经确认过的切块边界。
    """
    rag = _rag_or_503()
    try:
        n = rag.rebind_document(doc_id, item_id=item_id or None, scope=scope)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e

    # bot 进程的检索缓存必须一起作废：它靠「块数」判断要不要重建词法索引，
    # 而改绑定不改块数 —— 不发这条命令，bot 会继续按旧 item_id 过滤，
    # 表现为「管理页已经绑到新商品，问答却还是查不到」。
    get_context_manager().enqueue_control("reload_rag")

    return {
        "doc_id": doc_id,
        "rebound_chunks": n,
        "scope": scope or ("item" if item_id else "shop"),
        "item_id": item_id or "",
    }


@router.get("/search")
def search_docs(q: str = "", item_id: str = None, top_k: int = 3):
    """检索测试接口。

    同时返回拼好的注入文本（result，兼容旧调用）和逐条命中明细（items），
    后者带 score / lexical / vector 三个分数，供管理界面展示召回质量。
    """
    rag = _rag_or_503()
    if not q.strip():
        return {"result": "", "items": []}

    hits = rag.search_scored(q, item_id=item_id or None, top_k=top_k)
    items = [
        {
            "content": h["content"],
            "title": (h.get("metadata") or {}).get("title") or "",
            "scope": (h.get("metadata") or {}).get("scope") or "shop",
            "item_id": (h.get("metadata") or {}).get("item_id") or "",
            "doc_id": (h.get("metadata") or {}).get("doc_id") or "",
            "score": h["score"],
            "lexical": round(h["lexical"], 4),
            "vector": h["vector"],
            "distance": None if h["distance"] is None else round(h["distance"], 4),
        }
        for h in hits
    ]
    result = "\n".join(f"[{i}] {h['content']}" for i, h in enumerate(hits, 1))
    return {"query": q, "result": result, "items": items}


@router.get("/{doc_id}/chunks")
def list_doc_chunks(doc_id: str):
    """预览某篇文档切分后的所有块，用于核对入库质量。"""
    rag = _rag_or_503()
    doc = next((d for d in rag.list_documents() if d.get("doc_id") == doc_id), None)
    chunks = rag.list_chunks(doc_id)
    return {
        "doc": doc,
        "chunks": [
            {"id": c.get("id"), "content": c.get("content") or ""}
            for c in chunks
        ],
    }
