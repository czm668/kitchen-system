# -*- coding: utf-8 -*-
"""AI L1 · RAG 合规知识库回归（A1–A6）。

钉死六件事：
1. 语料 ≥60 条，每条 text 都能在 source_path 找到原文；
2. 自实现分词/倒排/BM25 可用，空查询返回空；
3. `compliance_qa` 有命中必带 citations，无命中不给结论句、不留可执行方案；
4. provider 不可用时仍返回带引用的模板答案并标 degraded；
5. 检索命中写 `var/ai_rag_hits.jsonl`（不入库）；
6. 离线评估报告编造率 = 0、hit@3 达标。
"""
from __future__ import annotations

import json
import tomllib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from kitchen.ai import AiService
from kitchen.ai.rag import (
    SNIPPET_LIMIT,
    answer_compliance_question,
    load_corpus,
    search,
    tokenize,
    verify_citations,
    verify_corpus,
)
from kitchen.ai.specs import SCENARIOS
from kitchen.guest.llm import LLMUnavailable, RuleProvider, RuntimeProvider

ROOT = Path(__file__).resolve().parents[1]


class BrokenProvider:
    """永远失败的在线 provider，用来逼出离线降级路径。"""
    mode = "live"
    model = "broken-model"

    def complete(self, scenario, facts, *, system_prompt=None):
        raise LLMUnavailable("模拟在线不可用", reason="timeout")


class EchoProvider:
    """可用的在线 provider：返回合规问答白名单内的最小 payload。"""
    mode = "live"
    model = "echo-model"

    def complete(self, scenario, facts, *, system_prompt=None):
        category = SCENARIOS["compliance_qa"].categories[0]
        return {"category": category, "sentiment": "calm",
                "summary": "在线模型给出的一句话结论",
                "reply": "建议：请值班人员复核。", "need_human": False,
                "confidence": 0.9, "tags": []}


def _qa(provider):
    svc = AiService(None, provider=provider)
    return svc.advise("compliance_qa", {"question": "留样多少克才算达标？",
                                        "items": [], "overall": "ok"})


def _sidecar_state(tmp_path: Path):
    return SimpleNamespace(config=SimpleNamespace(var_dir=tmp_path),
                           to_datetime=lambda: datetime(2026, 12, 4, 12, 0, 0))


# ---------------------------------------------------------------- A1 语料
def test_corpus_has_at_least_60_entries_with_required_fields():
    rows = load_corpus()
    assert len(rows) >= 60
    for row in rows:
        assert row["source_id"] and row["source_path"]
        assert row["title"] and row["text"] and row["scope"]


def test_every_corpus_text_is_verbatim_in_source_path():
    assert verify_corpus(load_corpus()) == []


# ---------------------------------------------------------------- A2 分词 / 检索
def test_tokenizer_handles_chinese_and_empty_input():
    tokens = tokenize("留样多少克才算达标")
    assert "留样" in tokens and "达标" in tokens
    assert tokenize("") == []
    assert tokenize("，。！？；：") == []
    assert tokenize("   ") == []


def test_bm25_returns_ranked_top_k_with_scores():
    hits = search("留样多少克才算达标？", k=3)
    assert hits and hits[0]["source_id"] == "d04-L0400"
    assert all(hit["snippet"] and hit["source_path"] for hit in hits)
    scores = [hit["score"] for hit in hits]
    assert scores == sorted(scores, reverse=True)


def test_empty_query_returns_no_hits():
    assert search("", k=3) == []
    assert search("   ", k=3) == []


# ---------------------------------------------------------------- A3 引用契约
def test_answer_with_hit_carries_verifiable_citations():
    answer = answer_compliance_question("消毒达标的标准是什么？")
    assert answer["grounded"] is True
    assert 1 <= len(answer["citations"]) <= 3
    assert verify_citations(answer["citations"]) == []
    for citation in answer["citations"]:
        assert len(citation["snippet"]) <= SNIPPET_LIMIT
        assert citation["source_id"] and citation["source_path"]
        assert citation["score"] > 0


def test_no_hit_returns_explicit_no_evidence_without_conclusion():
    answer = answer_compliance_question("火星今天的天气怎么样？")
    assert answer["grounded"] is False
    assert answer["citations"] == []
    assert answer["summary"].startswith("知识库无依据")
    assert answer["answer_mode"] == "no_evidence"


def test_verify_citations_rejects_invented_snippet():
    fake = [{"source_id": "d04-L0400", "source_path": "docs/04_功能规格与联动阈值.md",
             "snippet": "GB 9999-2099 第 9 条规定留样必须 500g"}]
    assert verify_citations(fake)


def test_compliance_qa_output_includes_citations():
    svc = AiService(None, provider=RuleProvider())
    out = svc.advise("compliance_qa", {"question": "留样多少克才算达标？",
                                       "items": [], "overall": "ok"})
    assert out["citations"] and out["grounded"] is True
    assert out["answer_mode"] == "retrieval_template"
    assert out["mode"] == "rule"            # 实际路径：本地规则/检索
    assert out["degraded"] is False         # 纯离线是设计路径，不是降级
    assert out["summary"].startswith("依据《")


def test_answer_layer_mode_and_degraded_cover_five_provider_states():
    """B1：五组 (mode, degraded) 必须与状态机语义逐一对齐。"""
    unconfigured = RuntimeProvider(EchoProvider())
    assert _qa(unconfigured)["mode"] == "rule"
    assert _qa(unconfigured)["degraded"] is False

    preflight = RuntimeProvider(EchoProvider())
    preflight._state = RuntimeProvider.PREFLIGHT
    out = _qa(preflight)
    assert (out["mode"], out["degraded"]) == ("rule", False)

    ready = RuntimeProvider(EchoProvider())
    ready.preflight()
    out = _qa(ready)
    assert (out["mode"], out["degraded"]) == ("llm", False)

    degraded = RuntimeProvider(BrokenProvider(), failure_threshold=3)
    with pytest.raises(LLMUnavailable):
        degraded.preflight()
    out = _qa(degraded)
    assert (out["mode"], out["degraded"]) == ("rule", True)

    open_circuit = RuntimeProvider(BrokenProvider(), failure_threshold=1)
    # 模拟已预检后业务调用连续失败：一次失败即熔断，随后走规则并标降级。
    open_circuit._state = RuntimeProvider.ONLINE_READY
    out = _qa(open_circuit)
    assert (out["mode"], out["degraded"]) == ("rule", True)
    assert open_circuit.status()["state"] == RuntimeProvider.CIRCUIT_OPEN


def test_no_hit_compliance_qa_clears_actionable_proposal(monkeypatch):
    import kitchen.ai.rag as rag

    monkeypatch.setattr(rag, "answer_compliance_question", lambda question, k=3: {
        "question": question, "grounded": False, "citations": [],
        "summary": rag.NO_EVIDENCE_SUMMARY, "reply": rag.NO_EVIDENCE_REPLY,
        "answer_mode": "no_evidence", "top_score": 0.0})
    svc = AiService(None, provider=RuleProvider())
    out = svc.advise("compliance_qa", {
        "question": "留样", "overall": "fail",
        "items": [{"label": "留样", "state": "fail", "passed": 0,
                   "checked": 1, "gaps": ["留样不足"]}],
    })
    assert out["citations"] == [] and out["grounded"] is False
    assert out["summary"].startswith("知识库无依据")
    assert out["proposal"] == {}


# ---------------------------------------------------------------- A4 降级
def test_provider_unavailable_still_returns_cited_answer():
    svc = AiService(None, provider=BrokenProvider())
    out = svc.advise("compliance_qa", {"question": "消毒达标的标准是什么？",
                                       "items": [], "overall": "ok"})
    assert out["mode"] == "rule"
    assert out["degraded"] is True
    assert out["citations"] and out["grounded"] is True
    assert out["citations"][0]["snippet"] in out["summary"]


# ---------------------------------------------------------------- A6 侧车
def test_rag_hits_written_to_var_jsonl(tmp_path):
    state = _sidecar_state(tmp_path)
    svc = AiService(state, provider=RuleProvider())
    svc.advise("compliance_qa", {"question": "留样多少克才算达标？",
                                 "items": [], "overall": "ok"})
    path = tmp_path / "ai_rag_hits.jsonl"
    assert path.is_file()
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert row["grounded"] is True
    assert row["citations"][0]["source_id"] == "d04-L0400"


# ---------------------------------------------------------------- A5 评估
def test_offline_eval_reports_zero_fabrication_and_hit3_target():
    from tools.rag_eval import DEFAULT_CASES, evaluate, load_cases

    cases = load_cases(DEFAULT_CASES)
    assert len(cases) >= 30
    report = evaluate(cases)
    assert report["offline"] is True
    assert report["metrics"]["fabrication_rate"] == 0.0
    assert report["metrics"]["hit_at_3"] >= report["target"]["hit_at_3"]


# ---------------------------------------------------------------- 零三方依赖
def test_runtime_dependencies_remain_empty():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["dependencies"] == []
