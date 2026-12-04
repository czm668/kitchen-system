# -*- coding: utf-8 -*-
"""AI L1 · RAG 合规知识库（零三方依赖，标准库自实现）。

## 做什么

`compliance_qa` 场景的每条合规结论都必须能落到仓库内已有事实：

1. **语料**：`knowledge/compliance_knowledge.jsonl`，由
   `tools/build_rag_corpus.py` 从 `docs/04`、`docs/12`、`compliance/service.py`
   逐字抽取；每条 `text` 都能在原 `source_path` 找到原文。
2. **检索**：中文分词（语料词典 + 规则前向最大匹配）→ 倒排索引 → BM25，
   返回 top-k 与分数。**不引 jieba / rank_bm25 / faiss / embedding**。
3. **引用**：每条结果带 `source_id` + `source_path` + `title` + 原文片段
   （≤120 字）+ 命中分数；无命中时明确说“知识库无依据”，不生成结论句。
4. **侧车**：每次检索写 `var/ai_rag_hits.jsonl`（不入库、不加表）。

## 不做什么

- 不新增 HTTP 路由、不新增迁移/表、不改审计链；
- 不写标准号：语料里没有的外部法规原文，任何人（包括模型）都不得补；
- 不改 provider 状态机——本模块只提供“检索 + 模板答案”，在线模型是否可用
  由 `AiService` 判定并标 `degraded`。
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

log = logging.getLogger("kitchen.ai.rag")

__all__ = [
    "KNOWLEDGE_PATH", "SNIPPET_LIMIT", "NO_EVIDENCE_SUMMARY",
    "load_corpus", "verify_corpus", "tokenize", "KnowledgeIndex",
    "get_index", "search", "answer_compliance_question", "record_hits",
    "verify_citations", "verify_answer_grounding", "assert_answer_grounded",
]

ROOT = Path(__file__).resolve().parents[3]          # 02_项目代码/kitchen
KNOWLEDGE_PATH = Path(__file__).with_name("knowledge") / "compliance_knowledge.jsonl"
SNIPPET_LIMIT = 120
NO_EVIDENCE_SUMMARY = "知识库无依据：未在合规知识库中检索到与问题匹配的条目，暂不给出结论。"
NO_EVIDENCE_REPLY = (
    "请补充具体检查项（晨检/健康证/留样/消毒/出库门禁/工单闭环）或更多关键词；"
    "本系统不会在无依据时编造答案。"
)

_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")

#: 问题里的功能性词，不参与检索打分（避免“为什么/多少”把无关条目顶上来）。
STOPWORDS = frozenset({
    "的", "了", "吗", "呢", "是", "在", "有", "和", "与", "或", "及", "为",
    "对", "把", "被", "这", "那", "哪", "个", "请", "问", "一下", "一个",
    "什么", "怎么", "为什么", "如何", "多少", "是否", "可以", "需要", "哪些",
    "哪个", "怎样", "请问", "我们", "系统", "知识库",
})

_REQUIRED_FIELDS = ("source_id", "source_path", "title", "text", "scope")


# ---------------------------------------------------------------- 语料
def load_corpus(path: Path | str | None = None) -> list[dict[str, Any]]:
    """读 JSONL；缺字段/坏行抛 ValueError，绝不静默跳过（跳过=证据链断裂）。"""
    target = Path(path) if path is not None else KNOWLEDGE_PATH
    rows: list[dict[str, Any]] = []
    for lineno, line in enumerate(target.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"{target.name}:{lineno} 不是合法 JSON: {exc}") from None
        if not isinstance(row, dict):
            raise ValueError(f"{target.name}:{lineno} 不是对象")
        missing = [field for field in _REQUIRED_FIELDS if not str(row.get(field) or "").strip()]
        if missing:
            raise ValueError(f"{target.name}:{lineno} 缺字段: {', '.join(missing)}")
        rows.append({field: str(row[field]).strip() if field != "text" else str(row[field])
                     for field in _REQUIRED_FIELDS})
    return rows


def verify_corpus(entries: Iterable[Mapping[str, Any]] | None = None,
                  *, minimum: int = 60, sample: int | None = None) -> list[str]:
    """逐条核验 `text` 是 `source_path` 的逐字子串；返回问题列表（空=通过）。"""
    rows = list(entries) if entries is not None else load_corpus()
    issues: list[str] = []
    if len(rows) < minimum:
        issues.append(f"知识条目 {len(rows)} 条，少于下限 {minimum}")
    cache: dict[str, str] = {}
    check_rows = rows[:sample] if sample else rows
    for row in check_rows:
        source_path = str(row["source_path"])
        if source_path not in cache:
            path = ROOT / source_path
            if not path.is_file():
                issues.append(f"{row['source_id']}: 源文件不存在 {source_path}")
                continue
            cache[source_path] = path.read_text(encoding="utf-8")
        if str(row["text"]) not in cache[source_path]:
            issues.append(f"{row['source_id']}: 原文不在 {source_path}")
    return issues


# ---------------------------------------------------------------- 分词
def _normalize(text: Any) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).lower()


def _build_lexicon(texts: Iterable[str]) -> frozenset[str]:
    """语料词典：2~4 字中文 n-gram，至少在 2 条知识条目出现才收录。

    这就是“词典来自语料 + 规则”的词典侧；没有三方分词库也能做前向最大匹配。
    """
    df: Counter[str] = Counter()
    for text in texts:
        seen: set[str] = set()
        for run in _CJK_RUN.findall(_normalize(text)):
            for size in (2, 3, 4):
                for start in range(len(run) - size + 1):
                    seen.add(run[start:start + size])
        df.update(seen)
    return frozenset(term for term, count in df.items() if count >= 2)


def _tokenize_cjk(run: str, lexicon: frozenset[str]) -> list[str]:
    """中文切分：字符二元组打底 + 语料词典前向最大匹配补长词。

    只做二元组会丢掉「出库门禁」「排烟罩」这类领域长词，只做最大匹配又会因
    词典覆盖不足漏掉未登录词。两者叠加：二元组保证召回，词典长词（≥3 字）
    提高精确度；2 字词已由二元组覆盖，不重复计数。
    """
    if len(run) <= 1:
        return [run]
    tokens = [run[index:index + 2] for index in range(len(run) - 1)]
    index = 0
    while index < len(run):
        matched = ""
        for size in (4, 3, 2):
            candidate = run[index:index + size]
            if len(candidate) == size and candidate in lexicon:
                matched = candidate
                break
        if len(matched) >= 3:
            tokens.append(matched)
        index += len(matched) if matched else 1
    return tokens


def tokenize(text: Any, lexicon: frozenset[str] | None = None) -> list[str]:
    """中文按词典前向最大匹配、英文/数字按规则切分；停用词不参与打分。"""
    lexicon = lexicon if lexicon is not None else _LEXICON
    normalized = _normalize(text)
    tokens: list[str] = []
    for match in re.finditer(r"[\u4e00-\u9fff]+|[a-z0-9]+(?:\.[0-9]+)?%?", normalized):
        chunk = match.group(0)
        if _CJK_RUN.fullmatch(chunk):
            tokens.extend(_tokenize_cjk(chunk, lexicon))
        else:
            tokens.append(chunk)
    return [token for token in tokens if token and token not in STOPWORDS]


# ---------------------------------------------------------------- 索引 / BM25
class KnowledgeIndex:
    """倒排 + BM25。参数固定，保证同一语料同一查询结果可复现。"""

    K1 = 1.5
    B = 0.75
    #: 低于该分数的 top-1 视为“弱相关”，不据此输出合规结论。
    MIN_SCORE = 10.0
    #: 多词命中兜底：至少 2 个查询词命中且分数不低于该值，才算有依据。
    MIN_SCORE_MULTI = 6.0

    def __init__(self, entries: list[dict[str, Any]]):
        self.entries = entries
        self.lexicon = _build_lexicon(
            f"{row['title']} {row['text']} {row['scope']}" for row in entries)
        self._docs = [tokenize(
            f"{row['title']} {row['title']} {row['title']} {row['text']}",
            self.lexicon) for row in entries]
        self._lengths = [len(doc) for doc in self._docs]
        self._avgdl = (sum(self._lengths) / len(self._lengths)) if self._docs else 0.0
        postings: dict[str, dict[int, int]] = defaultdict(dict)
        for index, doc in enumerate(self._docs):
            for term, tf in Counter(doc).items():
                postings[term][index] = tf
        self._postings = {term: dict(tfs) for term, tfs in postings.items()}
        self._idf = {
            term: math.log(1.0 + (len(entries) - len(tfs) + 0.5) / (len(tfs) + 0.5))
            for term, tfs in self._postings.items()
        }

    def search(self, query: Any, *, k: int = 3) -> list[dict[str, Any]]:
        query_tokens = tokenize(query, self.lexicon)
        if not query_tokens or not self.entries:
            return []
        unique_terms = set(query_tokens)
        scores: dict[int, float] = defaultdict(float)
        matched: dict[int, set[str]] = defaultdict(set)
        for term, qtf in Counter(query_tokens).items():
            postings = self._postings.get(term)
            if not postings:
                continue
            idf = self._idf[term]
            for index, tf in postings.items():
                matched[index].add(term)
                length = self._lengths[index] or 1
                denominator = tf + self.K1 * (1.0 - self.B + self.B * length / self._avgdl)
                scores[index] += qtf * idf * tf * (self.K1 + 1.0) / denominator
        ranked = sorted(scores.items(), key=lambda item: (-item[1], self.entries[item[0]]["source_id"]))
        results: list[dict[str, Any]] = []
        for index, score in ranked[:max(1, int(k))]:
            row = self.entries[index]
            results.append({
                "source_id": row["source_id"],
                "source_path": row["source_path"],
                "title": row["title"],
                "scope": row["scope"],
                "snippet": row["text"][:SNIPPET_LIMIT],
                "score": round(float(score), 4),
                "matched_terms": sorted(matched[index]),
                "coverage": round(len(matched[index]) / len(unique_terms), 4),
            })
        return results


_INDEX: KnowledgeIndex | None = None
_INDEX_LOCK = threading.Lock()
_LEXICON: frozenset[str] = frozenset()


def get_index() -> KnowledgeIndex:
    global _INDEX, _LEXICON
    with _INDEX_LOCK:
        if _INDEX is None:
            entries = load_corpus()
            _INDEX = KnowledgeIndex(entries)
            _LEXICON = _INDEX.lexicon
        return _INDEX


def search(question: Any, *, k: int = 3) -> list[dict[str, Any]]:
    return get_index().search(question, k=k)


#: 回答层「事实性陈述」的可核验形状：标准号、带单位数量、中文条款序号。
#: 纯数字（如标题里的 #1）不算事实断言，避免把引用元数据误判成编造。
_STANDARD_RE = re.compile(
    r"(?:GB(?:/T)?|GBZ|ISO|HACCP|JJF)\s*[0-9][0-9.\-—]*", re.IGNORECASE)
_QUANTITY_RE = re.compile(
    r"[0-9]+(?:\.[0-9]+)?\s*(?:kg|mg|ml|mL|g|L|℃|°C|%|秒|分钟|小时|天|次|项|人|元|条|款|h)",
    re.IGNORECASE)
_ORDINAL_RE = re.compile(r"第\s*[0-9]+\s*[条款项天次]")


def _factual_tokens(text: Any) -> list[str]:
    """抽取需要被引用背书的可核验事实片段（去空白、统一小写）。"""
    raw: list[str] = []
    for pattern in (_STANDARD_RE, _QUANTITY_RE, _ORDINAL_RE):
        raw.extend(pattern.findall(str(text or "")))
    return [re.sub(r"\s+", "", token).lower() for token in raw]


def verify_answer_grounding(answer: Mapping[str, Any]) -> list[str]:
    """B4 事实层断言：回答里的事实性陈述必须能在 citations 原文里找到。

    「事实层完全由引用复述承担」——除 `citations[]` 的标题/原文片段外，
    回答正文（summary/reply）出现的任何标准号、带单位数量或条款序号都视为
    编造。返回越界片段列表（空 = 通过）。
    """
    citations = [row for row in (answer.get("citations") or [])
                 if isinstance(row, Mapping)]
    allowed_text = " ".join(
        f"{row.get('title') or ''} {row.get('snippet') or ''}"
        for row in citations)
    allowed = re.sub(r"\s+", "", allowed_text).lower()
    answer_text = " ".join(str(answer.get(key) or "")
                           for key in ("summary", "reply"))
    return [token for token in _factual_tokens(answer_text) if token not in allowed]


def assert_answer_grounded(answer: Mapping[str, Any]) -> None:
    """回答层自检：引用之外出现事实性陈述即拦截，不把编造送出去。"""
    issues = verify_answer_grounding(answer)
    if issues:
        raise ValueError("回答含引用之外的编造事实："
                         + "、".join(sorted(set(issues))[:5]))


def verify_citations(citations: Iterable[Mapping[str, Any]]) -> list[str]:
    """逐条核验引用：source_path 存在、片段是原文子串、片段 ≤120 字。"""
    issues: list[str] = []
    cache: dict[str, str] = {}
    for citation in citations:
        source_path = str(citation.get("source_path") or "")
        snippet = str(citation.get("snippet") or "")
        if len(snippet) > SNIPPET_LIMIT:
            issues.append(f"{citation.get('source_id')}: 片段超过 {SNIPPET_LIMIT} 字")
        if source_path not in cache:
            path = ROOT / source_path
            if not source_path or not path.is_file():
                issues.append(f"{citation.get('source_id')}: 源文件不存在 {source_path}")
                continue
            cache[source_path] = path.read_text(encoding="utf-8")
        if not snippet or snippet not in cache[source_path]:
            issues.append(f"{citation.get('source_id')}: 片段不在 {source_path}")
    return issues


# ---------------------------------------------------------------- 答案与侧车
def _grounded_hits(question: str, *, k: int) -> list[dict[str, Any]]:
    """过滤“碰巧共享一个常用词”的弱命中，避免把无关问题答成合规结论。"""
    hits = search(question, k=k)
    if not hits:
        return []
    unique_terms = set(tokenize(question, get_index().lexicon))
    kept: list[dict[str, Any]] = []
    for hit in hits:
        matched = set(hit.get("matched_terms") or [])
        if hit["score"] >= KnowledgeIndex.MIN_SCORE:
            kept.append(hit)
        elif len(unique_terms) <= 2 and matched:
            kept.append(hit)          # “留样/消毒”这类单词查询
        elif len(matched) >= 2 and hit["score"] >= KnowledgeIndex.MIN_SCORE_MULTI:
            kept.append(hit)
    return kept[:max(1, int(k))]


def answer_compliance_question(question: Any, *, k: int = 3) -> dict[str, Any]:
    """离线确定性答案：命中则只复述引用，未命中则明确“知识库无依据”。"""
    text = str(question or "").strip()
    citations = _grounded_hits(text, k=k) if text else []
    if not citations:
        answer = {
            "question": text, "grounded": False, "citations": [],
            "summary": NO_EVIDENCE_SUMMARY, "reply": NO_EVIDENCE_REPLY,
            "answer_mode": "no_evidence", "top_score": 0.0,
        }
        assert_answer_grounded(answer)
        return answer
    top = citations[0]
    summary = f"依据《{top['title']}》：{top['snippet']}"
    reply = (
        "以上结论仅复述下列可核验引用，不替代现场检验、不改变任何检查判定；"
        "如需处置请按检查表缺口的既有工单流程执行。")
    answer = {
        "question": text, "grounded": True, "citations": citations,
        "summary": summary[:300], "reply": reply,
        "answer_mode": "retrieval_template",
        "top_score": float(top["score"]),
    }
    # B4：结论只能复述引用；引用之外出现数字/标准号即当场拦截。
    assert_answer_grounded(answer)
    return answer


_HITS_LOCK = threading.Lock()


def _hits_path(state: Any) -> Path | None:
    var_dir = getattr(getattr(state, "config", None), "var_dir", None)
    return None if var_dir is None else Path(var_dir) / "ai_rag_hits.jsonl"


def record_hits(state: Any, question: Any, result: Mapping[str, Any]) -> None:
    """检索命中写 `var/ai_rag_hits.jsonl`；侧车失败只告警，不阻断主链路。"""
    path = _hits_path(state)
    if path is None:
        return
    record = {
        "ts": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "question": str(question or "")[:200],
        "grounded": bool(result.get("grounded")),
        "answer_mode": str(result.get("answer_mode") or ""),
        "top_score": float(result.get("top_score") or 0.0),
        "citations": [{"source_id": row.get("source_id"),
                       "score": row.get("score")}
                      for row in result.get("citations") or []],
    }
    try:
        with _HITS_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:  # 侧车是旁路，磁盘满/无权限都不能拖垮合规问答
        log.warning("RAG 命中侧车写入失败：%s", path, exc_info=True)
