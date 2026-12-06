"""中文字法检索打分（IDF 加权查询覆盖率）。

为什么需要它:
    默认的本地 embedding 是 all-MiniLM-L6-v2（英文语料训练），中文进
    tokenizer 后大量退化成 ``[UNK]``。实测同一批中文查询：

        「怎么发货」  → 0.6305 / 0.6391 / 0.6624 / 0.6931
        「能退货吗」  → 0.6305 / 0.6391 / 0.6624 / 0.6931

    两个语义完全不同的问题，向量和余弦距离完全一致 —— 纯向量检索在这种
    情况下等价于随机取 top-k，相关度阈值也失去意义，不相关知识会被无差别
    注入 TechAgent。线上又没有可用的中文 embedding 接口，因此补一路不依赖
    任何模型的词法信号。

做法:
    - 中文按「字 bigram」切分，不依赖分词词典（闲鱼场景基本都是短句，
      bigram 对未登录词、商品型号都很稳）；
    - 英文/数字按词切分；
    - 打分 = 命中的查询词 IDF 之和 / 全部查询词 IDF 之和，
      取值恒在 [0, 1]，与语料规模无关，方便和向量分数加权融合。
      分母包含全部查询词，所以「问了一长句、只撞上一个高频词」会得到很低
      的分数 —— 这正是过滤「看似相关其实不相关」的关键。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Callable, Dict, List, Optional, Sequence, Tuple

# 汉字区间（基本区 + 扩展 A），其余按 ASCII 词处理
_CJK = "\u4e00-\u9fff\u3400-\u4dbf"
_TOKEN_RE = re.compile(rf"[{_CJK}]+|[a-z0-9]+")

# 单独成词时没有信息量的虚词（bigram 里已自带上下文，不需要过滤）
_STOPWORDS = frozenset("的了吗呢吧啊呀嘛哦是在有和与就都也很不我你他她它这那个们把被给让对从到")


def tokenize(text: str) -> List[str]:
    """把一段中英混排文本切成检索词（中文 bigram + 英文/数字词）。"""
    if not text:
        return []
    tokens: List[str] = []
    for match in _TOKEN_RE.finditer(text.lower()):
        piece = match.group(0)
        if piece[0].isascii():
            # 英文/数字：单字母没有检索价值，型号类（mu006）保留
            if len(piece) >= 2:
                tokens.append(piece)
            continue
        if len(piece) == 1:
            if piece not in _STOPWORDS:
                tokens.append(piece)
            continue
        tokens.extend(piece[i:i + 2] for i in range(len(piece) - 1))
    return tokens


class LexicalIndex:
    """内存中的字符级倒排索引，语料就是整个知识库（几百~几千块，开销可忽略）。"""

    def __init__(self) -> None:
        self._chunks: List[Dict] = []
        self._tfs: List[Counter] = []       # 标题 + 正文
        self._body_tfs: List[Counter] = []  # 仅正文
        self._df: Counter = Counter()
        self._n = 0
        self.rev: Optional[Tuple] = None

    # ---------- 建索引 ----------
    @property
    def size(self) -> int:
        return self._n

    def build(
        self,
        chunks: Sequence[Dict],
        rev: Optional[Tuple] = None,
        text_of: Optional[Callable[[Dict], str]] = None,
    ) -> None:
        """用一批 {id, content, metadata} 重建索引。

        Args:
            chunks: 向量库里的块
            rev: 语料版本标记（检索器用它判断是否需要重建）
            text_of: 自定义「参与检索的文本」。默认只用 content；检索器会传入
                「标题 + 正文」——商品名往往只写在标题里（如「绿联无线鼠标参数
                与成色」），不把标题算进去，「鼠标用什么电池」就永远匹配不上。
        """
        self._chunks = list(chunks)
        texts = [
            (text_of(c) if text_of else (c.get("content") or "")) for c in self._chunks
        ]
        self._tfs = [Counter(tokenize(t)) for t in texts]
        self._body_tfs = [Counter(tokenize(c.get("content") or "")) for c in self._chunks]
        self._df = Counter()
        for tf in self._tfs:
            self._df.update(tf.keys())
        self._n = len(self._chunks)
        self.rev = rev

    # ---------- 打分 ----------
    def _idf(self, term: str) -> float:
        """平滑 IDF：词越稀有，命中它的证明力越强。"""
        df = self._df.get(term, 0)
        return math.log((self._n + 1) / (df + 0.5))

    @property
    def _neutral_idf(self) -> float:
        """语料中不存在的词的权重。

        不能按「从未出现 → 最稀有 → 最大 IDF」来算：中文 bigram 会产生大量
        跨词碎片（「池续」「航多」），按最大 IDF 计权会把正确结果的覆盖率
        压得极低。这里取「在半个语料里出现过的词」作为中性基准 ——
        既保留「没对上就该扣分」的语义，又不会让碎片词喧宾夺主。
        """
        return math.log((self._n + 1) / (max(1.0, self._n * 0.5) + 0.5))

    def score(
        self,
        query: str,
        keep: Optional[Callable[[Dict], bool]] = None,
        limit: int = 50,
    ) -> List[Tuple[int, float, float]]:
        """返回 [(chunk 下标, 总覆盖率, 正文覆盖率)]，均 ∈ [0, 1]，按总覆盖率降序。

        分数含义是「查询词覆盖率」：分母包含查询里的全部词（语料中不存在的
        碎片词按中性权重计入），分子只算真正命中的词。因此「问了一长句但只
        撞上一个高频词」得分会很低，不会被当成命中。

        同时返回两个覆盖率：
            - 总覆盖率 = 标题 + 正文 的命中情况，用于判断「是否相关」；
            - 正文覆盖率 = 只看正文，用于排序 —— 同属一篇文档时，标题里的词
              会让所有块并列（问「怎么发货」时「退款时效」块也能靠标题「店铺
              退换货与发货政策」拿到同样分数），正文命中才是更强的信号。

        Args:
            query: 用户查询原文
            keep: 元数据过滤器（用于 scope / item_id 范围限定）
            limit: 最多返回多少条
        """
        if not self._n or not query:
            return []

        seen = set()
        terms: List[str] = []
        for token in tokenize(query):
            if token in seen:
                continue
            seen.add(token)
            terms.append(token)
        if not terms:
            return []

        neutral = self._neutral_idf
        weights = {
            t: (self._idf(t) if self._df.get(t, 0) > 0 else neutral) for t in terms
        }
        total = sum(weights.values()) or 1.0

        hits: List[Tuple[int, float, float]] = []
        for idx, tf in enumerate(self._tfs):
            if keep is not None and not keep(self._chunks[idx]):
                continue
            matched = 0.0
            matched_body = 0.0
            for term in terms:
                if term in tf:
                    matched += weights[term]
                if term in self._body_tfs[idx]:
                    matched_body += weights[term]
            if matched > 0:
                hits.append((idx, matched / total, matched_body / total))

        hits.sort(key=lambda item: (item[1], item[2]), reverse=True)
        return hits[:limit]

    # ---------- 取回原文 ----------
    def chunk(self, idx: int) -> Dict:
        return self._chunks[idx]
