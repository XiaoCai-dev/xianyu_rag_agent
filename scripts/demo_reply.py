"""演示用：把几条买家消息直接喂给 Agent，看路由 + RAG + 回复效果。

不连接闲鱼、不写数据库，纯本地跑一条完整链路，适合在没有可用 Cookie 时演示
「多专家路由 + 知识库检索增强」这部分能力。

用法:
    python scripts/demo_reply.py
    python scripts/demo_reply.py "能便宜点吗" "电池能用多久"
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from dotenv import load_dotenv

load_dotenv(".env")

from loguru import logger

logger.remove()
logger.add(sys.stdout, level="INFO", format="{level: <8} | {message}")

from XianyuAgent import XianyuReplyBot
from context_manager import ChatContextManager

ITEM_ID = os.getenv("DEMO_ITEM_ID", "1084786861089")
DEFAULT_QUESTIONS = [
    "能便宜点吗，25包邮行不行",
    "这个鼠标电池能用多久？支持Mac吗",
    "如果收到发现坏了，能退货吗",
]


def main() -> None:
    questions = sys.argv[1:] or DEFAULT_QUESTIONS

    cm = ChatContextManager()
    item = cm.get_item_info(ITEM_ID) or {}
    item_desc = "当前商品的信息如下：" + json.dumps(
        {
            "title": item.get("title", ""),
            "desc": item.get("desc", ""),
            "price_range": f"¥{round(float(item.get('soldPrice', 0)), 2)}",
        },
        ensure_ascii=False,
    )

    bot = XianyuReplyBot()
    print(f"\n商品: {item.get('title', '')[:40]}")
    print(f"RAG: {'已就绪' if bot.rag else '降级运行（无知识库）'}\n")

    history = [
        {"role": "user", "content": "在吗"},
        {"role": "assistant", "content": "在的，有什么想了解的随时问我～"},
    ]

    for q in questions:
        reply = bot.generate_reply(q, item_desc, context=history, item_id=ITEM_ID)
        print(f"买家: {q}")
        print(f"路由: {bot.last_intent}")
        print(f"回复: {reply}\n")


if __name__ == "__main__":
    main()
