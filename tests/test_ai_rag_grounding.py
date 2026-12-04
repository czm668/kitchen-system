# -*- coding: utf-8 -*-
"""B4：RAG 事实层只由引用复述承担，引用外的事实性陈述必须被拦截。"""
from __future__ import annotations

import pytest

from kitchen.ai.rag import (
    answer_compliance_question,
    assert_answer_grounded,
    verify_answer_grounding,
)


def test_answer_grounding_accepts_verbatim_citation_answer():
    answer = answer_compliance_question("留样多少克才算达标？")
    assert answer["grounded"] is True
    assert verify_answer_grounding(answer) == []
    assert_answer_grounded(answer)  # 正例：不抛异常


def test_answer_grounding_blocks_facts_outside_citations():
    fabricated = {
        "summary": "依据《功能规格与联动阈值》：留样必须 500g，并符合 GB 9999-2099 第 9 条。",
        "reply": "按上述标准执行。",
        "citations": [{
            "source_id": "d04-L0400",
            "source_path": "docs/04_功能规格与联动阈值.md",
            "title": "功能规格与联动阈值",
            "snippet": "留样不少于 125g，冷藏保存 48 小时。",
        }],
    }
    issues = verify_answer_grounding(fabricated)
    assert "500g" in issues and "gb9999-2099" in issues
    with pytest.raises(ValueError, match="编造"):
        assert_answer_grounded(fabricated)
