"""ChromaDB 向量库封装。

设计要点:
    - embedding 由调用方（RAGRetriever）预计算后传入，store 不绑定具体 embedding 模型；
    - 支持元数据过滤（scope / item_id），用于按商品范围检索；
    - 持久化到本地目录，与主进程共享。
"""

import os
import uuid as _uuid
from typing import Dict, List, Optional

from loguru import logger

# Chroma 在某些环境会输出大量 telemetry 日志，提前抑制
os.environ.setdefault("CHROMA_TELEMETRY_DISABLED", "1")


class ChromaStore:
    """对 ChromaDB 的薄封装，屏蔽其 API 细节，便于后续替换向量库。"""

    def __init__(
        self,
        persist_dir: str = "data/chroma",
        collection_name: str = "knowledge_base",
    ):
        import chromadb
        from chromadb.config import Settings

        self.persist_dir = persist_dir
        self.collection_name = collection_name
        if persist_dir:
            os.makedirs(persist_dir, exist_ok=True)

        # 使用持久化客户端，进程退出后数据落盘
        self._client = chromadb.PersistentClient(
            path=persist_dir,
            settings=Settings(anonymized_telemetry=False, allow_reset=False),
        )
        self._collection = self._client.get_or_create_collection(
            name=collection_name,
            metadata={"hnsw:space": "cosine"},
        )
        # 集合维度缓存，惰性读取（None = 还没读过）
        self._dimension: Optional[int] = None
        logger.debug(f"Chroma 集合就绪: {collection_name} @ {persist_dir}")

    # ---- 维度 ----
    @property
    def dimension(self) -> Optional[int]:
        """集合当前锁定的向量维度，读不到返回 None。

        Chroma 的维度在**第一次写入时就被固定**了：换成维度不同的 embedding
        模型后，所有写入都会报
        ``Embedding dimension 1024 does not match collection dimensionality 384``，
        而且这个错误只在真正写/查时才冒出来，初始化阶段完全静默。
        RAGRetriever 靠这个值判断是否需要重建集合。
        """
        if self._dimension is None:
            self._dimension = self._read_dimension()
        return self._dimension

    def _read_dimension(self) -> Optional[int]:
        """从 Chroma 的 sqlite 元数据表读维度（官方 API 不暴露该字段）。"""
        if not self.persist_dir:
            return None
        db = os.path.join(self.persist_dir, "chroma.sqlite3")
        if not os.path.exists(db):
            return None
        try:
            import sqlite3

            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    "SELECT dimension FROM collections WHERE name = ?",
                    (self.collection_name,),
                ).fetchone()
            finally:
                conn.close()
            return int(row[0]) if row and row[0] is not None else None
        except Exception as e:  # noqa: BLE001 - 读不到就当未知，不影响主流程
            logger.debug(f"读取向量集合维度失败（忽略）: {e}")
            return None

    def recreate(self, dimension: Optional[int] = None) -> None:
        """删除并重建集合 —— 向量模型维度变化后必须走这里。"""
        try:
            self._client.delete_collection(self.collection_name)
        except Exception as e:  # noqa: BLE001 - 集合可能本来就不存在
            logger.warning(f"删除旧向量集合失败（继续重建）: {e}")
        self._collection = self._client.create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},
        )
        self._dimension = dimension
        logger.info(
            f"向量集合已重建: {self.collection_name}（目标维度 {dimension or '待写入'}）"
        )

    def refresh(self) -> None:
        """重新获取集合句柄。

        集合被**另一个进程**（网页入库时迁移维度）删掉重建后，本进程手里的
        旧句柄会一直报 ``Collection xxx does not exist``。重新 get 一次即可，
        不涉及任何数据改写。
        """
        self._collection = self._client.get_or_create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},
        )
        self._dimension = None
        logger.info(f"向量集合句柄已刷新: {self.collection_name}")

    # ---- 写入 ----
    def add(
        self,
        texts: List[str],
        embeddings: List[List[float]],
        metadatas: List[Dict],
        ids: Optional[List[str]] = None,
    ) -> List[str]:
        """写入一批文档块，返回块 id 列表。"""
        if not texts:
            return []
        if ids is None:
            ids = [_uuid.uuid4().hex for _ in texts]
        # upsert：同 id 会覆盖，便于重建索引
        self._collection.upsert(
            ids=ids,
            documents=texts,
            embeddings=embeddings,
            metadatas=metadatas,
        )
        if embeddings:
            self._dimension = len(embeddings[0])
        return ids

    # ---- 检索 ----
    def query(
        self,
        query_embedding: List[float],
        where: Optional[Dict] = None,
        n_results: int = 3,
    ) -> List[Dict]:
        """向量检索，返回 top-k 结果（含原文、元数据、距离）。"""
        kwargs = dict(
            query_embeddings=[query_embedding],
            n_results=n_results,
            include=["documents", "metadatas", "distances"],
        )
        if where:
            kwargs["where"] = where

        res = self._collection.query(**kwargs)
        docs = res.get("documents", [[]])[0]
        metas = res.get("metadatas", [[]])[0]
        dists = res.get("distances", [[]])[0]
        ids = res.get("ids", [[]])[0]

        return [
            {
                "id": ids[i],
                "content": docs[i],
                "metadata": metas[i],
                "distance": dists[i],
            }
            for i in range(len(docs))
        ]

    # ---- 删除 ----
    def delete(self, ids: List[str]) -> None:
        if ids:
            self._collection.delete(ids=ids)

    # ---- 元数据 ----
    def update_metadata(self, ids: List[str], metadatas: List[Dict]) -> int:
        """只更新元数据，不动向量与原文。

        用于「商品换链接后把知识重新绑到新 item_id」：向量是按原文算的，
        内容没变就不该重算（重算要调 embedding 接口，还可能改变切块边界）。

        注意必须传**全量** metadata：Chroma 的 update 对缺省字段不做清除，
        只传 {"item_id": 新值} 会让旧值被覆盖，但漏传的字段可能残留成 null。
        """
        if not ids:
            return 0
        if len(ids) != len(metadatas):
            raise ValueError("ids 与 metadatas 数量不一致")
        self._collection.update(ids=ids, metadatas=metadatas)
        return len(ids)

    def delete_by_metadata(self, where: Dict) -> int:
        """按元数据删除，返回删除条数。"""
        got = self._collection.get(where=where, include=[])
        ids = got.get("ids", [])
        if ids:
            self._collection.delete(ids=ids)
        return len(ids)

    # ---- 查询全部（用于管理界面列表）----
    def list_all(self, where: Optional[Dict] = None, limit: int = 1000) -> List[Dict]:
        """列出文档块，可按元数据过滤。"""
        got = self._collection.get(where=where, limit=limit, include=["documents", "metadatas"])
        ids = got.get("ids", [])
        docs = got.get("documents", [])
        metas = got.get("metadatas", [])
        return [
            {"id": ids[i], "content": docs[i], "metadata": metas[i]}
            for i in range(len(ids))
        ]

    def count(self) -> int:
        return self._collection.count()
