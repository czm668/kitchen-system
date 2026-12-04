# -*- coding: utf-8 -*-
"""A5 离线评估：合规知识库检索命中率与编造率。

**必须能离线跑**：只调 `kitchen.ai.rag` 的本地检索 + 模板答案，不访问任何
外部 LLM、不读 `.env`、不出网。评估集是仓库内固定问答对
（`src/kitchen/ai/knowledge/compliance_eval_cases.jsonl`），每条给期望 `source_id`。

输出 JSON 报告（默认 `docs/rag_eval_report.json`）：
- `hit_at_1` / `hit_at_3` / `mrr`
- `fabrication_rate`：引用片段不在 `source_path` 原文、或无引用却给结论的比例
- 逐题明细，便于答辩现场复跑与人工抽检

退出码：0 = 编造率 0 且 hit@3 ≥ 目标；1 = 不达标。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:  # 允许 `python tools/rag_eval.py` 直接跑
    sys.path.insert(0, str(ROOT / "src"))

from kitchen.ai.rag import (  # noqa: E402 - 先补 sys.path 再导入
    answer_compliance_question,
    load_corpus,
    verify_citations,
)

DEFAULT_CASES = ROOT / "src" / "kitchen" / "ai" / "knowledge" / "compliance_eval_cases.jsonl"
DEFAULT_OUTPUT = ROOT / "docs" / "rag_eval_report.json"
HIT3_TARGET = 0.9


def load_cases(path: Path) -> list[dict[str, str]]:
    cases: list[dict[str, str]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        question = str(row.get("question") or "").strip()
        expected = str(row.get("expected_source_id") or "").strip()
        if not question or not expected:
            raise ValueError(f"{path.name}:{lineno} 缺 question / expected_source_id")
        cases.append({"question": question, "expected_source_id": expected,
                      "category": str(row.get("category") or "")})
    return cases


def evaluate(cases: list[dict[str, str]], *, k: int = 3) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    hit_at_1 = hit_at_3 = 0
    reciprocal = 0.0
    fabricated_cases = 0
    no_evidence = 0
    for case in cases:
        answer = answer_compliance_question(case["question"], k=k)
        source_ids = [str(c.get("source_id")) for c in answer["citations"]]
        expected = case["expected_source_id"]
        rank = source_ids.index(expected) + 1 if expected in source_ids else None
        if rank == 1:
            hit_at_1 += 1
        if rank is not None and rank <= 3:
            hit_at_3 += 1
        if rank is not None:
            reciprocal += 1.0 / rank

        citation_issues = verify_citations(answer["citations"])
        fabricated = bool(citation_issues)
        if not answer["grounded"]:
            no_evidence += 1
            if answer["citations"]:
                fabricated = True
                citation_issues.append("无依据结论却带引用")
        else:
            top = answer["citations"][0]
            if top["snippet"] not in str(answer["summary"]):
                fabricated = True
                citation_issues.append("结论句未复述引用片段")
        if fabricated:
            fabricated_cases += 1
        rows.append({
            "question": case["question"],
            "category": case["category"],
            "expected_source_id": expected,
            "retrieved": source_ids,
            "rank": rank,
            "grounded": bool(answer["grounded"]),
            "fabricated": fabricated,
            "citation_issues": citation_issues,
            "citations": answer["citations"],
        })

    total = len(cases) or 1
    return {
        "schema": "rag-eval-report-v1",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "offline": True,
        "corpus_entries": len(load_corpus()),
        "cases": len(cases),
        "k": k,
        "target": {"hit_at_3": HIT3_TARGET, "fabrication_rate": 0.0},
        "metrics": {
            "hit_at_1": round(hit_at_1 / total, 4),
            "hit_at_3": round(hit_at_3 / total, 4),
            "mrr": round(reciprocal / total, 4),
            "fabrication_rate": round(fabricated_cases / total, 4),
            "grounded": sum(1 for row in rows if row["grounded"]),
            "no_evidence": no_evidence,
        },
        "details": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="离线评估 RAG 合规知识库")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--print", action="store_true", help="把报告打印到 stdout")
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    report = evaluate(cases, k=max(1, int(args.k)))
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(payload, encoding="utf-8")
    if args.print:
        sys.stdout.write(payload)
    metrics = report["metrics"]
    print(
        f"rag_eval: cases={report['cases']} corpus={report['corpus_entries']} "
        f"hit@1={metrics['hit_at_1']:.3f} hit@3={metrics['hit_at_3']:.3f} "
        f"MRR={metrics['mrr']:.3f} 编造率={metrics['fabrication_rate']:.3f} "
        f"→ {args.output}")
    target = report["target"]
    ok = (metrics["fabrication_rate"] <= target["fabrication_rate"]
          and metrics["hit_at_3"] >= target["hit_at_3"])
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
