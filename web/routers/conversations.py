"""会话浏览与人工回复。

读：列出会话、查看单会话消息历史、查看商品信息。
写：网页端人工发消息（经 control_queue 交给 Bot 的 websocket 通道）、
    切换会话的自动/人工模式。
"""

import sqlite3

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from ..deps import get_context_manager

router = APIRouter(prefix="/api/conversations", tags=["conversations"])

# 单条人工回复的长度上限。闲鱼 IM 单条文本本来也不适合太长，
# 这里只做兜底，避免误粘贴一整篇文档出去。
MAX_MESSAGE_LEN = 500


class SendBody(BaseModel):
    text: str
    user_id: str = ""
    item_id: str = ""


class ModeBody(BaseModel):
    mode: str


def _buyer_id(cm, chat_id: str) -> str:
    """该会话的买家 user_id。

    优先取 role='user' 的消息（Bot 收到买家消息时写入的）；
    老数据里 role 标错时可能拿不到，此时退回该会话下最近出现过的 user_id。
    """
    conn = sqlite3.connect(cm.db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT user_id FROM messages WHERE chat_id=? AND role='user' "
            "ORDER BY id DESC LIMIT 1",
            (chat_id,),
        )
        row = cur.fetchone()
        if row and row[0]:
            return row[0]
        cur.execute(
            "SELECT user_id FROM messages WHERE chat_id=? AND user_id IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (chat_id,),
        )
        row = cur.fetchone()
        return row[0] if row and row[0] else ""
    finally:
        conn.close()


@router.get("")
def list_conversations(page: int = Query(1, ge=1), size: int = Query(20, ge=1, le=100)):
    """分页列出会话概览（按最近活跃排序）。

    额外带出「最后一条消息」（含角色）、买家 user_id，以及买家的真实昵称/头像
    和会话当前模式（auto 自动回复 / manual 人工接管）。
    """
    cm = get_context_manager()
    conn = sqlite3.connect(cm.db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    offset = (page - 1) * size

    cur.execute(
        """
        WITH base AS (
            SELECT chat_id,
                   MAX(timestamp) AS last_active,
                   COUNT(*) AS msg_count,
                   MAX(CASE WHEN role='user' THEN user_id END) AS user_id,
                   MAX(item_id) AS item_id
            FROM messages
            GROUP BY chat_id
        )
        SELECT b.chat_id,
               b.last_active,
               b.msg_count,
               b.user_id,
               b.item_id,
               (SELECT content FROM messages WHERE chat_id = b.chat_id
                 ORDER BY timestamp DESC, id DESC LIMIT 1) AS last_message,
               (SELECT role FROM messages WHERE chat_id = b.chat_id
                 ORDER BY timestamp DESC, id DESC LIMIT 1) AS last_role,
               c.nickname   AS nickname,
               c.avatar_url AS avatar_url,
               m.mode       AS mode
        FROM base b
        LEFT JOIN contacts   c ON c.user_id   = b.user_id
        LEFT JOIN chat_modes m ON m.chat_id   = b.chat_id
        ORDER BY b.last_active DESC
        LIMIT ? OFFSET ?
        """,
        (size, offset),
    )
    rows = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT COUNT(DISTINCT chat_id) AS n FROM messages")
    total = cur.fetchone()["n"]
    conn.close()

    for row in rows:
        row["mode"] = row.get("mode") or "auto"

    return {"items": rows, "total": total, "page": page, "size": size}


@router.get("/{chat_id}")
def get_conversation(chat_id: str):
    """获取单个会话的完整消息历史 + 买家身份 + 当前模式。"""
    cm = get_context_manager()
    conn = sqlite3.connect(cm.db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, role, content, timestamp, intent
        FROM messages WHERE chat_id=? ORDER BY timestamp ASC
        """,
        (chat_id,),
    )
    messages = [dict(r) for r in cur.fetchall()]

    # 议价次数
    cur.execute("SELECT count FROM chat_bargain_counts WHERE chat_id=?", (chat_id,))
    row = cur.fetchone()
    bargain_count = row["count"] if row else 0

    # 商品信息
    cur.execute("SELECT item_id FROM messages WHERE chat_id=? LIMIT 1", (chat_id,))
    mr = cur.fetchone()
    item_info = None
    if mr:
        cur.execute(
            "SELECT item_id, price, description FROM items WHERE item_id=?", (mr["item_id"],)
        )
        ir = cur.fetchone()
        item_info = dict(ir) if ir else None
    conn.close()

    buyer_id = _buyer_id(cm, chat_id)
    contact = cm.get_contact(buyer_id) or {}

    return {
        "chat_id": chat_id,
        "messages": messages,
        "bargain_count": bargain_count,
        "item": item_info,
        "mode": cm.get_chat_mode(chat_id),
        "buyer": {
            "user_id": buyer_id,
            "nickname": contact.get("nickname") or "",
            "avatar_url": contact.get("avatar_url") or "",
        },
    }


@router.post("/{chat_id}/send")
def send_message(chat_id: str, body: SendBody):
    """网页端人工回复：写控制队列，由 Bot 通过已建立的 websocket 发出去。

    不在这里直接调闲鱼接口 —— 发送必须复用 Bot 那条长连接的会话上下文
    （token / 设备指纹 / cid），另开一条连接更容易触发风控。
    """
    cm = get_context_manager()

    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "消息内容不能为空")
    if len(text) > MAX_MESSAGE_LEN:
        raise HTTPException(400, f"消息过长（上限 {MAX_MESSAGE_LEN} 字）")

    user_id = (body.user_id or "").strip() or _buyer_id(cm, chat_id)
    if not user_id:
        raise HTTPException(400, "找不到该会话的买家 ID，无法发送")

    # 先切人工接管再入队：Bot 下一轮轮询看到 manual 就不会再自动回一句，
    # 避免「人工发完、Bot 紧跟重复回复」。
    cm.set_chat_mode(chat_id, "manual")

    control_id = cm.enqueue_control(
        "send_message",
        {
            "chat_id": chat_id,
            "user_id": user_id,
            "text": text,
            "item_id": (body.item_id or "").strip(),
        },
    )
    if control_id is None:
        raise HTTPException(500, "写入发送队列失败")

    return {
        "control_id": control_id,
        "mode": "manual",
        "message": "已排队，Bot 连通后发出（超过 5 分钟未发出会自动作废）",
    }


@router.put("/{chat_id}/mode")
def set_mode(chat_id: str, body: ModeBody):
    """切换会话模式：auto（Bot 自动回复）/ manual（人工接管）。"""
    if body.mode not in ("auto", "manual"):
        raise HTTPException(400, "mode 只能是 auto 或 manual")
    cm = get_context_manager()
    cm.set_chat_mode(chat_id, body.mode)
    return {"chat_id": chat_id, "mode": body.mode}
