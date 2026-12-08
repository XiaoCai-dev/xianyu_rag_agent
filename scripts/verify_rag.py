"""RAG 链路自检：入库 → 检索 → 删除，全流程跑一遍并断言命中结果。

为什么需要它:
    本地向量模型（all-MiniLM-L6-v2）对中文几乎没有区分能力，历史上
    「怎么发货」和「能退货吗」算出来的余弦距离完全一样，纯向量检索等于
    随机取 top-k。这类退化不会报错、不会 500，只会让 Bot 悄悄把不相关的
    知识塞进 prompt —— 光看日志发现不了，必须用「查询 → 期望命中」的用例
    把它钉死。

覆盖范围:
    1. 切块入库（含 scope=item / shop 两种范围）
    2. 混合检索是否命中正确的块（不是「有结果就行」，而是 top1 必须包含期望关键词）
    3. 无关问题是否**不命中**（不注入噪声）
    4. 不同问题是否召回不同块（区分能力，这是原实现彻底失效的地方）
    5. 删除文档后向量块是否同步清空
    6. 命中的知识是否真的拼进了 TechAgent 的 prompt（用假客户端截获请求，不花钱）

用法:
    python scripts/verify_rag.py            # 独立临时库，不碰 data/chroma
    python scripts/verify_rag.py --verbose  # 打印每条候选的分数

退出码 0 表示全部通过，1 表示有失败用例。
"""

import os
import shutil
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

# 自检必须可复现：强制用本地向量后端，避免依赖外部 embedding 接口
os.environ.setdefault("EMBEDDING_PROVIDER", "local")
os.environ.setdefault("RAG_MAX_DISTANCE", "")
os.environ.setdefault("RAG_LEX_MIN", "")

from loguru import logger  # noqa: E402

logger.remove()
logger.add(sys.stdout, level="WARNING", format="{level: <8} | {message}")

from context_manager import ChatContextManager  # noqa: E402
from xianyu_rag_agent.rag.retriever import RAGRetriever  # noqa: E402

ITEM_ID = "1084786861089"

# ---------------------------------------------------------------- 语料
SHOP_POLICY = """店铺退换货与发货政策

一、发货说明
工作日 18:00 前拍下的订单当天发出，18:00 后顺延至次日。默认发中通快递，全国包邮（新疆、西藏、内蒙古偏远地区需补 8 元运费）。节假日期间发货可能延迟 1-2 天。

二、验货与签收
建议签收时当面验货，如发现外包装明显破损请拒收并第一时间联系我。签收后 48 小时内可反馈外观问题，超时视为验收无误。

三、退换货规则
商品存在质量问题（无法开机、功能异常、与描述不符），支持 7 天无理由退货，来回运费由我承担。非质量问题（不喜欢、买错型号、尺寸不合适）支持 7 天无理由退货，商品需保持 9 成新以上、配件齐全，退回运费由买家承担。

四、退款时效
收到退货并验收通过后，24 小时内发起退款，平台一般 1-3 个工作日到账。"""

WARRANTY = """店铺保修与售后说明

一、保修范围
本店二手数码商品自签收起提供 30 天非人为损坏保修，保修期内免费维修，不收取检测费。人为损坏（进液、摔损、私自拆修）不在保修范围内。

二、售后联系方式
请优先在闲鱼站内沟通，我会在工作时间 9:00-22:00 内回复。请不要索要微信或线下交易，平台外交易无法保障双方权益。"""

ITEM_FAQ = """绿联人体工学无线鼠标 商品FAQ

一、基本参数
品牌：绿联（UGREEN） 型号：MU006 人体工学无线鼠标
连接方式：2.4G 无线（USB 接收器），单模
供电：5 号 AA 电池 x1（出厂不含电池）
分辨率：1000/1600/2400 DPI 三档可调

二、成色说明
这件是自用闲置，9.5 成新，外观无明显划痕，滚轮与左右键手感正常，无掉漆、无拆修、无进水。接收器原装，收纳在电池仓内。

四、常见问题
Q：需要装驱动吗？
A：不需要，插上 USB 接收器即可使用，DPI 切换用底部按键。
Q：电池能用多久，会不会漏液？
A：正常续航 6-8 个月，建议用正规品牌碱性电池，长期不用请取出电池。
Q：支持 Mac 吗？
A：支持，插上即用，侧键在 Mac 上默认不生效，可用第三方工具映射。"""

# ---------------------------------------------------------------- 用例
# (查询, item_id, 期望命中的文档标题关键词, 期望 top1 内容包含的关键词)
# 断言到「文档」层级而不是「块」：chunker 会把不足 80 字的短段与相邻段合并，
# 同一篇 FAQ 里的「成色说明 + 常见问题」可能就是一个块，按块断言会误报。
CASES = [
    ("电池续航多久", ITEM_ID, "绿联", ["电池"]),
    ("鼠标用什么电池", ITEM_ID, "绿联", ["电池"]),
    ("支持Mac吗", ITEM_ID, "绿联", ["Mac"]),
    ("需要装驱动吗", ITEM_ID, "绿联", ["驱动"]),
    ("怎么发货", None, "退换货", ["发货"]),
    ("能退货吗", None, "退换货", ["退"]),
    ("有保修吗", None, "保修", ["保修"]),
    ("退款多久到账", None, "退换货", ["退款"]),
    # 以下必须不命中：知识库里没有对应内容，注入就是噪声
    ("今天天气怎么样", None, None, None),
    ("你们支持花呗分期吗", None, None, None),
    ("能便宜点吗", None, None, None),
]


def _capture_injection(rag, query="电池能用多久"):
    """用一个假 LLM 客户端跑一遍 TechAgent，截获它实际发出的 system prompt。

    只验证「检索结果有没有真的拼进 prompt」，不发起任何网络请求。
    """
    from XianyuAgent import TechAgent

    captured = {}

    class _FakeCompletions:
        def create(self, **kwargs):
            captured.update(kwargs)
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="好的"))]
            )

    class _FakeClient:
        def __init__(self):
            self.chat = types.SimpleNamespace(completions=_FakeCompletions())

    agent = TechAgent(_FakeClient(), "你是客服助手。", lambda text: text, rag)
    agent.generate(query, "商品：绿联 MU006", "买家：你好", item_id=ITEM_ID)
    messages = captured.get("messages") or []
    return messages, (messages[0]["content"] if messages else "")


def main() -> int:
    verbose = "--verbose" in sys.argv
    workdir = tempfile.mkdtemp(prefix="rag_verify_")
    chroma_dir = os.path.join(workdir, "chroma")
    db_path = os.path.join(workdir, "chat.db")

    print(f"临时工作目录: {workdir}")
    print(f"向量后端: {os.getenv('EMBEDDING_PROVIDER')}\n")

    failures = []
    try:
        cm = ChatContextManager(db_path=db_path)
        rag = RAGRetriever(context_manager=cm, persist_dir=chroma_dir, collection_name="verify_kb")

        # ---- 1. 入库 ----
        print("=" * 68)
        print("1) 入库")
        for title, text, scope, item_id in [
            ("店铺退换货与发货政策", SHOP_POLICY, "shop", None),
            ("店铺保修与售后说明", WARRANTY, "shop", None),
            ("绿联无线鼠标参数与成色", ITEM_FAQ, "item", ITEM_ID),
        ]:
            n = rag.ingest(text=text, scope=scope, item_id=item_id, title=title)
            print(f"   {title:<20} scope={scope:<5} 块数={n}")
            if n <= 0:
                failures.append(f"入库失败：{title} 切出 0 块")

        stats = rag.stats()
        print(f"   统计: 文档 {stats['doc_count']} 篇 / 向量 {stats['vector_count']} 块 / 检索模式 {stats['retrieval']}")
        if stats["vector_count"] != sum(d["chunk_count"] for d in rag.list_documents()):
            failures.append("向量块数与文档登记块数不一致")

        # ---- 2. 检索 ----
        print("\n2) 检索（top1 必须落在期望文档、且内容包含期望关键词）")
        print(f"   {'查询':<18}{'范围':<6}{'命中文档':<22}{'得分':<7}判定")
        top1_doc = {}
        for query, item_id, doc_kw, content_kw in CASES:
            hits = rag.search_scored(query, item_id=item_id, top_k=3)
            scope_label = "商品" if item_id else "店铺"
            if doc_kw is None:
                ok = len(hits) == 0
                title = "—"
                score = "—"
            else:
                title = (hits[0]["metadata"].get("title") or "") if hits else "（无命中）"
                score = f"{hits[0]['score']:.2f}" if hits else "—"
                ok = (
                    bool(hits)
                    and doc_kw in title
                    and any(k in hits[0]["content"] for k in content_kw)
                )
                if hits:
                    top1_doc[query] = title
            mark = "PASS" if ok else "FAIL"
            print(f"   {query:<18}{scope_label:<6}{title[:20]:<22}{score:<7}{mark}")
            if not ok:
                detail = (
                    f"期望不命中，实际命中 {len(hits)} 条"
                    if doc_kw is None
                    else f"期望命中「{doc_kw}」文档且含 {content_kw}，实际: {title or '无命中'}"
                )
                failures.append(f"{query} → {detail}")
            if verbose:
                for i, h in enumerate(hits, 1):
                    print(
                        f"        #{i} score={h['score']:.3f} lex={h['lexical']:.3f} "
                        f"vec={h['vector']:.3f} d={h['distance']}"
                        f" | {(h['metadata'].get('title') or '')[:12]}"
                        f" | {h['content'][:36].replace(chr(10), ' ')}"
                    )

        # ---- 3. 区分能力 ----
        # 原实现（纯向量 + 中文退化）会把所有查询都映射到同一篇文档，
        # 这里断言「期望文档不同的查询，不能落到同一篇文档」。
        print("\n3) 区分能力（期望文档不同的查询不应落到同一篇）")
        groups = {}
        for query, item_id, doc_kw, _ in CASES:
            if doc_kw is None or query not in top1_doc:
                continue
            groups.setdefault(doc_kw, []).append((query, top1_doc[query]))
        collapsed = []
        seen_titles = {}
        for doc_kw, rows in groups.items():
            titles = {title for _, title in rows}
            for title in titles:
                if title in seen_titles and seen_titles[title] != doc_kw:
                    collapsed.append(f"{seen_titles[title]} 与 {doc_kw} 都落到「{title}」")
                seen_titles[title] = doc_kw
            if len(titles) > 1:
                collapsed.append(f"期望同一文档的查询落到了不同文档: {titles}")
        if collapsed:
            for c in collapsed:
                print(f"   FAIL {c}")
                failures.append(f"召回塌缩: {c}")
        else:
            print(f"   PASS {len(groups)} 组查询分别落在「{'」「'.join(groups.keys())}」")

        # ---- 4. 删除 ----
        print("\n4) 删除文档")
        doc = next(d for d in rag.list_documents() if d["title"] == "店铺保修与售后说明")
        removed = rag.delete_document(doc["doc_id"])
        left = rag.search_scored("有保修吗", top_k=3)
        ok = removed > 0 and not left
        print(f"   清理 {removed} 块，删除后检索命中 {len(left)} 条 —— {'PASS' if ok else 'FAIL'}")
        if not ok:
            failures.append("删除后仍能检索到该文档的块")

        # ---- 5. 注入 prompt ----
        print("\n5) 注入 TechAgent prompt（假客户端截获请求）")
        _messages, system_prompt = _capture_injection(rag)
        ok = "知识库参考" in system_prompt and "电池" in system_prompt
        # 注入块必须显式声明优先级：default_prompt 写着「具体服务细节以商品
        # 描述为准」，不压过它，知识库注入了模型也照样回「以详情页为准」。
        if "优先级高于上文" not in system_prompt:
            ok = False
            failures.append("注入块没有声明优先级，会被 default_prompt 的「以商品描述为准」压掉")
        print(f"   system prompt 长度 {len(system_prompt)}，含知识块 —— {'PASS' if ok else 'FAIL'}")
        if not ok:
            failures.append("命中的知识没有拼进 TechAgent 的 system prompt")
        elif verbose:
            tail = system_prompt.split("▲知识库参考")[-1][:140].replace("\n", " ")
            print(f"   注入内容片段: …{tail}")

        # ---- 6. 未命中时必须给模型「无依据」约束 ----
        print("\n6) 未命中时注入「无依据」约束")
        _m, miss_prompt = _capture_injection(rag, query="今天天气怎么样")
        miss_ok = "未检索到与本问题相关的店铺规则" in miss_prompt and "不要编造" in miss_prompt
        print(f"   未命中约束 —— {'PASS' if miss_ok else 'FAIL'}")
        if not miss_ok:
            failures.append("未命中时没有告知模型「知识库无依据」，模型会按先验编造参数")

    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    print("\n" + "=" * 68)
    if failures:
        print(f"结果: FAIL（{len(failures)} 项）")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("结果: PASS（入库 / 检索 / 区分能力 / 删除 全部通过）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
