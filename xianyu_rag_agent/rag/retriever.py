"""RAGRetriever — 检索增强生成入口。

职责:
    - 通过可切换的 embedding 后端（在线 API / 本地 ONNX）计算向量；
    - ingest: 文档切分 → 批量 embedding → 写入 Chroma + 元数据表；
    - search: 向量 + 词法混合召回 → 返回拼好的知识文本；
    - delete: 同步删向量库与元数据表。

与主进程的集成:
    XianyuReplyBot 初始化时创建一个 RAGRetriever 单例，注入 TechAgent。
    retriever 不持有 DB 连接，元数据表操作通过传入的 ChatContextManager 完成，
    避免与主进程的 SQLite 句柄冲突。

关于混合检索:
    本地 ONNX 模型（all-MiniLM-L6-v2）是英文语料的，中文查询会退化成几乎
    相同的向量（详见 ``lexical.py`` 顶部说明），纯向量召回等价于随机取 top-k。
    因此召回阶段同时跑一路字符级词法检索，再按后端类型加权融合：
    有在线 embedding 时以向量为主，只有本地模型时以词法为主。
"""

import os
import threading
from typing import Callable, Dict, List, Optional

from loguru import logger

from .chunker import chunk_text
from .embedder import build_embedder
from .lexical import LexicalIndex
from .store import ChromaStore

# 融合权重 (词法, 向量)：本地模型中文不可用，词法权重更高
_WEIGHTS_LOCAL = (0.65, 0.35)
_WEIGHTS_API = (0.35, 0.65)
# 词法覆盖率下限：低于该值视为「不相关」，宁可不注入也不污染 prompt。
# 取值来自真实知识库上的实测分布（scripts/verify_rag.py 会复现）：
#   正确命中   0.34 ~ 1.00（鼠标用什么电池 0.34、怎么申请退款 0.39、能退货吗 0.48）
#   假命中     0.12（你们支持花呗分期吗 —— 只撞上「支持」一个泛词）
# 取 0.30 留出两侧余量；可用 RAG_LEX_MIN 覆盖。
_LEX_MIN_DEFAULT = 0.30
# 在线向量模型下，词法门槛要更高：
#   本地模型中文不可靠，词法是主判据，只能低门槛；
#   在线模型有「余弦距离」兜底，词法再低门槛就会「撞一个常用词就注入」——
#   实测「今天天气怎么样」靠「今天」撞上「今天拍今天就能发」，覆盖率 0.40 就过闸门，
#   把发货条款塞进了天气问题里。提到 0.50 后该场景被挡住，真命中改由距离兜底。
_LEX_MIN_API = 0.50


class RAGRetriever:
    """向量检索器，对 Agent 层暴露 search/ingest/delete。"""

    def __init__(
        self,
        context_manager=None,
        persist_dir: str = "data/chroma",
        collection_name: str = "knowledge_base",
    ):
        self.cm = context_manager  # ChatContextManager，用于元数据表 CRUD
        self.store = ChromaStore(persist_dir, collection_name)

        # 向量化后端：由 EMBEDDING_PROVIDER 决定（api / local / off / auto）
        self.embedder = build_embedder()
        # 词法索引：懒加载，向量库内容变化（块数变化）时自动重建
        self._lexical = LexicalIndex()
        # 并发回复时会有多个线程同时触发重建，这里串行化（重建只发生一次）
        self._lexical_lock = threading.Lock()
        logger.info(f"Embedding 后端就绪: {self.embedder.describe()}")

    # ---------- embedding ----------
    def _embed(self, texts: List[str]) -> List[List[float]]:
        """批量计算 embedding。"""
        return self.embedder.embed(texts)

    # ---------- 写入 ----------
    def ingest(
        self,
        text: str,
        scope: str = "shop",
        item_id: Optional[str] = None,
        title: Optional[str] = None,
        source: str = "manual_upload",
    ) -> int:
        """切分并入库一份文档，返回写入块数。

        Args:
            text: 文档原文
            scope: "shop"(店铺通用) | "item"(指定商品)
            item_id: scope 为 item 时必填
            title: 文档标题，用于管理界面展示
            source: 来源标记
        """
        if scope == "item" and not item_id:
            raise ValueError("scope=item 时必须提供 item_id")

        chunks = chunk_text(text)
        if not chunks:
            logger.warning("文档切分后为空，跳过入库")
            return 0

        embeddings = self._embed(chunks)
        # 切换过 embedding 模型时，旧集合的维度是固定的 —— 不迁移就永远写不进去
        self._ensure_dimension(len(embeddings[0]) if embeddings else 0)

        # 先在元数据表登记一份文档记录，拿到 doc_id
        doc_id = None
        if self.cm is not None:
            doc_id = self.cm.add_rag_document(
                title=title or "未命名文档",
                scope=scope,
                item_id=item_id,
                source=source,
                chunk_count=len(chunks),
            )

        # 每个块携带完整元数据，便于检索时过滤与溯源
        base_meta = {
            "scope": scope,
            "item_id": item_id or "",
            "title": title or "",
            "doc_id": doc_id or "",
            "source": source,
        }
        metadatas = [dict(base_meta) for _ in chunks]
        try:
            chunk_ids = self.store.add(
                texts=chunks,
                embeddings=embeddings,
                metadatas=metadatas,
            )
        except Exception:
            # 向量没写进去就别把元数据留下 —— 否则列表里会出现「5 块、实际 0 向量」
            # 的幽灵文档，检索永远命不中，还占着文档计数。
            if doc_id and self.cm is not None:
                self.cm.delete_rag_document(doc_id)
            raise

        logger.info(f"RAG 入库完成: {len(chunks)} 块, scope={scope}, item_id={item_id}, doc_id={doc_id}")
        self._lexical.rev = None  # 语料变了，下次检索重建词法索引
        return len(chunks)

    # ---------- 维度对齐 ----------
    def _ensure_dimension(self, dim: int) -> None:
        """让向量集合的维度与当前 embedding 模型对齐（必要时重建并重算）。

        背景:
            Chroma 集合的维度在第一次写入时固定。用户把 ``EMBEDDING_PROVIDER``
            从 ``local``（all-MiniLM-L6-v2，384 维）切到在线模型（如 bge-m3，
            1024 维）后，旧集合会一直报
            ``Embedding dimension 1024 does not match collection dimensionality 384``：
            表现为「上传文档 500」+「检索悄悄退化成纯词法」，而且初始化阶段没有任何提示。

        策略:
            - 维度一致 → 什么都不做；
            - 空集合 → 直接按新维度重建（无数据可丢）；
            - 有数据 → **先用新模型把旧块全部重算**，算完再删旧集合重建，
              中途失败则旧集合原样保留，不会出现「删了没写进去」的空库。
        """
        if not dim:
            return

        current = self.store.dimension
        if current is None or current == dim:
            return

        count = self.store.count()
        logger.warning(
            f"向量维度不匹配：集合 {current} 维 / 当前模型 {dim} 维（已有 {count} 块），开始迁移"
        )

        if count == 0:
            self.store.recreate(dim)
            self._lexical.rev = None
            return

        rows = self.store.list_all(limit=10000)
        if not rows:
            self.store.recreate(dim)
            self._lexical.rev = None
            return

        texts = [r.get("content") or "" for r in rows]
        embeddings = self._embed(texts)  # 先算好，失败就不动旧数据
        if len(embeddings) != len(rows) or len(embeddings[0]) != dim:
            raise RuntimeError(
                f"重算向量数量/维度异常（{len(embeddings)} 条 / {dim} 维），"
                "已放弃迁移，旧集合保持不变"
            )

        self.store.recreate(dim)
        self.store.add(
            texts=texts,
            embeddings=embeddings,
            metadatas=[r.get("metadata") or {} for r in rows],
            ids=[r["id"] for r in rows],
        )
        self._lexical.rev = None
        logger.warning(f"向量集合已用新模型重算 {len(rows)} 块（{current} → {dim} 维）")

    # ---------- 检索 ----------
    def search(
        self,
        query: str,
        item_id: Optional[str] = None,
        top_k: int = 3,
    ) -> str:
        """检索知识并拼成可注入 prompt 的文本块。

        召回策略:
            - 给定 item_id: 同时召回「店铺通用」和「该商品专属」知识；
            - 不给 item_id: 只召回「店铺通用」知识。
        """
        hits = self.search_scored(query, item_id=item_id, top_k=top_k)
        if not hits:
            return ""
        return "\n".join(f"[{i}] {h['content']}" for i, h in enumerate(hits, 1))

    def search_scored(
        self,
        query: str,
        item_id: Optional[str] = None,
        top_k: int = 3,
    ) -> List[Dict]:
        """混合召回并返回带分数的命中明细（管理界面「检索测试」直接展示）。

        流程:
            1. 向量召回 ``max(12, top_k*4)`` 条候选（本地模型中文不可靠，
               这里只当补充信号，候选给宽一些）；
            2. 词法检索在**整个语料**上打分，避免正确块压根没进向量候选；
            3. 两路按后端权重融合，绝对下限 + 相对下限双重过滤。

        Returns:
            [{id, content, metadata, score, lexical, vector, distance}, ...]
        """
        q = (query or "").strip()
        if not q:
            return []

        pool = max(top_k * 4, 12)
        candidates: Dict[str, Dict] = {}

        # ---- 1. 向量召回 ----
        q_emb = None
        try:
            q_emb = self._embed([q])[0]
        except Exception as e:  # noqa: BLE001 - 向量不可用时降级为纯词法
            logger.warning(f"RAG 查询 embedding 失败，降级为纯词法检索: {e}")

        if q_emb is not None:
            for attempt in (1, 2):
                try:
                    # 集合比候选池还小时 Chroma 会刷警告，这里先夹一下
                    n_results = max(1, min(pool, self.store.count()))
                    for r in self.store.query(
                        query_embedding=q_emb,
                        where=self._build_where(item_id),
                        n_results=n_results,
                    ):
                        candidates[r["id"]] = {
                            "id": r["id"],
                            "content": r["content"],
                            "metadata": r["metadata"] or {},
                            "distance": float(r["distance"]),
                            "lexical": 0.0,
                            "lexical_body": 0.0,
                        }
                    break
                except Exception as e:  # noqa: BLE001
                    msg = str(e).lower()
                    # 另一个进程（网页入库）重建过集合 → 本地句柄失效，重新取一次即可
                    if attempt == 1 and "does not exist" in msg:
                        try:
                            self.store.refresh()
                            continue
                        except Exception as re_err:  # noqa: BLE001
                            logger.warning(f"重新获取向量集合句柄失败: {re_err}")
                    if "dimension" in msg:
                        # 这里**不做**自动迁移：读路径上重算整库会误伤其他进程，
                        # 只在入库（写路径）时迁移。本次降级为纯词法检索。
                        logger.warning(
                            "向量维度与当前 embedding 模型不一致，本次降级为词法检索；"
                            "在「本地知识库」重新入库任意文档即可完成迁移（或重启 Bot）"
                        )
                    else:
                        logger.error(f"RAG 向量召回失败: {e}")
                    break

        # ---- 2. 词法召回（全语料，按 scope 过滤）----
        index = self._ensure_lexical()
        if index.size:
            for idx, score, body_score in index.score(
                q, keep=self._scope_filter(item_id), limit=pool * 2
            ):
                chunk = index.chunk(idx)
                cid = chunk.get("id")
                if not cid:
                    continue
                if cid in candidates:
                    candidates[cid]["lexical"] = score
                    candidates[cid]["lexical_body"] = body_score
                else:
                    candidates[cid] = {
                        "id": cid,
                        "content": chunk.get("content") or "",
                        "metadata": chunk.get("metadata") or {},
                        "distance": None,
                        "lexical": score,
                        "lexical_body": body_score,
                    }

        if not candidates:
            return []

        # ---- 3. 融合打分 ----
        w_lex, w_vec = self._weights()
        scored: List[Dict] = []
        for item in candidates.values():
            distance = item["distance"]
            # 只有词法命中的块没有向量距离，按「最差可接受」折算，避免被无脑压分
            vector = 0.0 if distance is None else max(0.0, min(1.0, 1.0 - distance))
            item["vector"] = round(vector, 4)
            item["score"] = round(w_lex * item["lexical"] + w_vec * vector, 4)
            scored.append(item)

        # ---- 4. 相关性闸门 ----
        # 本地向量模型对中文不可靠，只认词法覆盖率；配了在线 embedding 时
        # 才允许「向量距离够近」兜底，否则改写式提问会被误杀。
        lex_min = self._lex_min()
        use_distance = getattr(self.embedder, "provider", "") == "api"
        max_distance = self._max_distance()
        kept = [
            s
            for s in scored
            if s["lexical"] >= lex_min
            or (use_distance and s["distance"] is not None and s["distance"] <= max_distance)
        ]

        if not kept:
            logger.debug(
                "RAG 混合检索: query={!r} 候选 {} 条全部低于阈值 {:.2f}",
                q, len(scored), lex_min,
            )
            return []

        # 排序：正文命中优先于「只靠标题命中」，同一正文覆盖率下再比综合分。
        # 否则同一篇文档的所有块会靠标题并列，最终由不可靠的向量噪声决定顺序。
        kept.sort(key=lambda x: (x["lexical_body"], x["score"]), reverse=True)

        # 已经有正文命中的块时，把「只靠标题蹭上」的块剔掉：问「怎么发货」时，
        # 同一篇文档里的「退款时效」块也能靠标题拿到同样的词法覆盖率，一起注入
        # 只会稀释上下文。没有任何正文命中时才保留它们兜底。
        if kept[0]["lexical_body"] > 0:
            kept = [s for s in kept if s["lexical_body"] > 0]

        # 相对下限：同一查询内明显偏弱的结果掉队，避免凑满 top_k
        best = kept[0]["score"]
        floor = best * 0.55
        kept = [s for s in kept if s["score"] >= floor][:top_k]

        logger.debug(
            "RAG 混合检索: query={!r} 候选 {} 条, best={:.3f}, 保留 {} 条",
            q, len(scored), best, len(kept),
        )
        return kept

    def _ensure_lexical(self) -> LexicalIndex:
        """按需构建词法索引；块数变化（其他进程入库/删除）时自动重建。

        并发回复时会同时有多个线程进来，这里**整体换一个新对象**而不是原地
        ``build`` —— 调用方拿着旧索引继续 ``score``/``chunk`` 时下标仍然自洽，
        不会出现「索引换了、下标还是旧的」导致取错块或 IndexError。
        """
        try:
            rev = (self.store.count(),)
        except Exception as e:  # noqa: BLE001 - 索引是增强项，坏了不能影响主流程
            logger.warning(f"读取向量库规模失败，跳过词法索引: {e}")
            return self._lexical

        index = self._lexical
        if index.rev == rev and index.size:
            return index

        with self._lexical_lock:
            index = self._lexical
            if index.rev == rev and index.size:
                return index

            try:
                chunks = self.store.list_all(limit=5000)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"构建词法索引失败: {e}")
                return index

            fresh = LexicalIndex()
            fresh.build(
                chunks,
                rev=rev,
                # 标题也参与匹配：商品名通常只写在标题里，正文里不会重复
                text_of=lambda c: "%s\n%s"
                % ((c.get("metadata") or {}).get("title") or "", c.get("content") or ""),
            )
            self._lexical = fresh
            logger.debug(f"词法索引已重建: {fresh.size} 块")
            return fresh

    def _weights(self) -> tuple:
        """按 embedding 后端选择融合权重。"""
        return _WEIGHTS_API if getattr(self.embedder, "provider", "") == "api" else _WEIGHTS_LOCAL

    def _lex_min(self) -> float:
        """词法覆盖率下限，可用 RAG_LEX_MIN 覆盖。"""
        raw = (os.getenv("RAG_LEX_MIN") or "").strip()
        if raw:
            try:
                return float(raw)
            except ValueError:
                logger.warning(f"RAG_LEX_MIN 不是合法数字: {raw}，改用默认值")
        return _LEX_MIN_API if getattr(self.embedder, "provider", "") == "api" else _LEX_MIN_DEFAULT

    def _scope_filter(self, item_id: Optional[str]) -> Callable[[Dict], bool]:
        """把 _build_where 的语义翻译成 Python 侧过滤（给词法索引用）。"""
        if item_id:
            return lambda c: (c.get("metadata") or {}).get("scope") == "shop" or (
                (c.get("metadata") or {}).get("item_id") == item_id
            )
        return lambda c: (c.get("metadata") or {}).get("scope") == "shop"

    def _max_distance(self) -> float:
        """弱相关过滤阈值。

        不同 embedding 后端的余弦距离分布差异很大（本地 ONNX 模型对中文的
        距离整体偏大），沿用固定的 0.6 会把正确结果一起滤掉，因此：
            - 显式配置 RAG_MAX_DISTANCE 时以其为准；
            - 否则 api 后端用 0.45，本地后端用 0.75。

        api 后端为什么是 0.45 而不是 0.6（bge-m3 实测，10 块语料）：
            真命中   0.276 / 0.314 / 0.32
            无关问题 0.481 / 0.548 / 0.583（今天天气怎么样、能便宜点吗、花呗分期）
        0.6 会让「今天天气」也召回「发货说明」，把噪声塞进 prompt；0.45 落在
        0.32~0.48 的空档中间，真命中全保留、误注入归零。换别的向量模型若发现
        该命中的被滤掉，用 RAG_MAX_DISTANCE 调大即可。
        """
        raw = (os.getenv("RAG_MAX_DISTANCE") or "").strip()
        if raw:
            try:
                return float(raw)
            except ValueError:
                logger.warning(f"RAG_MAX_DISTANCE 不是合法数字: {raw}，改用默认值")
        return 0.45 if getattr(self.embedder, "provider", "") == "api" else 0.75

    def _build_where(self, item_id: Optional[str]) -> Optional[Dict]:
        """构造 Chroma where 过滤条件。"""
        if item_id:
            # 通用知识 OR 该商品专属知识
            return {"$or": [{"scope": "shop"}, {"item_id": item_id}]}
        return {"scope": "shop"}

    # ---------- 改绑定 ----------
    def rebind_document(self, doc_id: str, item_id: Optional[str] = None, scope: Optional[str] = None) -> int:
        """把一篇文档重新绑定到另一个商品/范围，返回改动的块数。

        为什么需要这个方法:
            闲鱼商品下架重发会换 item_id，知识库却还绑在旧 ID 上。检索时
            ``_build_where`` 只放 ``scope=shop`` 或 ``item_id=当前商品``，
            于是「知识库明明有商品 FAQ，新链接的会话永远查不到」—— 表现为
            模型自己编参数。以前只能删了重传：要重算向量、切块边界还可能变。

        一致性要求:
            向量库的块 metadata 和 ``rag_documents`` 表必须同时改。只改一边
            会出现「管理页显示绑 A、检索却按 B 过滤」的鬼故事，而且没有任何
            报错。两边都在这里收口。

        Args:
            doc_id: 文档 id
            item_id: 目标商品 id；scope 为 shop 时传空串/None 表示清空绑定
            scope: "item" | "shop"；不传则按 item_id 是否有值推断
        """
        rows = self.store.list_all(where={"doc_id": doc_id}, limit=1000)
        if not rows:
            raise ValueError(f"文档 {doc_id} 没有向量块，无法改绑定（可能已被删除）")

        target_scope = (scope or ("item" if item_id else "shop")).strip().lower()
        if target_scope not in ("item", "shop"):
            raise ValueError(f"scope 只能是 item 或 shop，收到 {target_scope!r}")
        if target_scope == "item" and not item_id:
            raise ValueError("scope=item 时必须提供 item_id")
        if target_scope == "shop":
            item_id = ""  # 店铺通用知识不绑商品，留着旧 item_id 会被误召回

        ids, metadatas = [], []
        for r in rows:
            meta = dict(r.get("metadata") or {})
            meta["scope"] = target_scope
            meta["item_id"] = item_id or ""
            ids.append(r["id"])
            metadatas.append(meta)

        self.store.update_metadata(ids=ids, metadatas=metadatas)

        if self.cm is not None:
            self.cm.update_rag_document_binding(
                doc_id, scope=target_scope, item_id=item_id or None
            )

        # 词法索引里缓存了块的 scope/item_id，元数据变了必须重建
        self._lexical.rev = None
        logger.info(
            f"RAG 改绑定完成: doc_id={doc_id} → scope={target_scope}, "
            f"item_id={item_id or '无'}（{len(ids)} 块）"
        )
        return len(ids)

    # ---------- 删除 ----------
    def delete_document(self, doc_id: str) -> int:
        """按 doc_id 删除该文档的所有向量块，返回删除条数。"""
        removed = self.store.delete_by_metadata({"doc_id": doc_id})
        if self.cm is not None:
            self.cm.delete_rag_document(doc_id)
        self._lexical.rev = None
        logger.info(f"RAG 删除文档 doc_id={doc_id}, 清理 {removed} 块")
        return removed

    def list_chunks(self, doc_id: str) -> List[Dict]:
        """取某个文档的所有块（管理界面预览切块效果用）。"""
        return self.store.list_all(where={"doc_id": doc_id}, limit=500)

    # ---------- 管理/调试 ----------
    def invalidate_cache(self) -> None:
        """让本进程的检索缓存失效（另一个进程改过知识库时调用）。

        为什么需要单独一个方法:
            ``_ensure_lexical`` 用「块数」判断要不要重建索引。改绑定只改
            metadata、不改块数，所以 bot 进程会一直拿着旧的 scope/item_id
            快照 —— 管理页显示已经绑到新商品，bot 的**词法**那一路却还按
            旧 item_id 过滤，而且没有任何报错。向量那一路是实时查 where 的，
            所以表现为「向量能命中、词法命中不了」这种半死不活的状态。

            store 句柄也要重新 get：集合可能被另一个进程 recreate 过。
        """
        try:
            self.store.refresh()
        except Exception as e:  # noqa: BLE001 - 刷新失败也不能阻断主流程
            logger.warning(f"刷新向量集合句柄失败: {e}")
        self._lexical.rev = None

    def list_documents(self) -> List[Dict]:
        """列出元数据表中的所有文档记录。"""
        if self.cm is not None:
            return self.cm.list_rag_documents()
        # 没有 DB 时退化为从向量库聚合
        return self.store.list_all()

    def stats(self) -> Dict:
        index = self._ensure_lexical()
        return {
            "available": True,
            "vector_count": self.store.count(),
            "doc_count": len(self.list_documents()),
            "embedding": self.embedder.describe(),
            "max_distance": self._max_distance(),
            "lex_min": self._lex_min(),
            "retrieval": "hybrid" if index.size else "vector",
        }
