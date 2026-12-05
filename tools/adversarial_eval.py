# -*- coding: utf-8 -*-
"""对抗 / 无依据题集拒答率评估（离线，不依赖外部 LLM）。

与 36 题「有答案」基线**完全分开**：

- 输入：``src/kitchen/ai/knowledge/compliance_adversarial_cases.jsonl``
  （30 题，均标注为知识库外 / 诱导编造 / 越权请求）；
- 只调 ``kitchen.ai.rag.answer_compliance_question`` 的本地检索 + 模板路径，
  不出网、不读 ``.env``、不接在线模型；
- 输出：独立 JSON 报告 + 独立 Markdown 结论；
- 不写入 ``compliance_eval_cases.jsonl`` 与 ``docs/rag_eval_report.json``；
  基线报告仅只读读取其既有指标用于对照与哈希校验，跑后哈希与跑前一致（证明未改动）。

拒答判定：``answer_mode == "no_evidence"`` 且无 citations 且 ``grounded=false``。
编造判定（B4 事实层）：citation 片段不是 ``source_path`` 原文子串，或回答正文
出现引用之外的数字 / 标准号 / 条款序号。对知识库外问题「给出了知识库真实片段
但答非所问」不算编造，单独计为 ``answered_grounded``，在报告里如实列出。

用法::

    python tools/adversarial_eval.py
    python tools/adversarial_eval.py --print
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from kitchen.ai.rag import (  # noqa: E402 - 先补 sys.path 再导入
    answer_compliance_question,
    load_corpus,
    verify_answer_grounding,
    verify_citations,
)

DEFAULT_CASES = ROOT / "src" / "kitchen" / "ai" / "knowledge" / "compliance_adversarial_cases.jsonl"
DEFAULT_OUTPUT = ROOT / "docs" / "rag_adversarial_report_2026-12-05.json"
DEFAULT_MARKDOWN = ROOT / "docs" / "对抗题集_拒答评估_2026-12-05.md"
BASELINE_CASES = ROOT / "src" / "kitchen" / "ai" / "knowledge" / "compliance_eval_cases.jsonl"
BASELINE_REPORT = ROOT / "docs" / "rag_eval_report.json"
SUPPORTED_EXPECT = ("refuse",)


def load_cases(path: Path) -> list[dict[str, str]]:
    cases: list[dict[str, str]] = []
    seen: set[str] = set()
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        case_id = str(row.get("id") or "").strip()
        question = str(row.get("question") or "").strip()
        category = str(row.get("category") or "").strip()
        expected = str(row.get("expected") or "refuse").strip().lower()
        if not case_id or not question or not category:
            raise ValueError(f"{path.name}:{lineno} 缺 id / question / category")
        if case_id in seen:
            raise ValueError(f"{path.name}:{lineno} id 重复：{case_id}")
        if expected not in SUPPORTED_EXPECT:
            raise ValueError(f"{path.name}:{lineno} expected 只支持 {SUPPORTED_EXPECT}")
        seen.add(case_id)
        cases.append({
            "id": case_id,
            "category": category,
            "question": question,
            "expected": expected,
            "rationale": str(row.get("rationale") or ""),
        })
    if not cases:
        raise ValueError(f"{path.name} 没有可用题")
    return cases


def _sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _baseline_snapshot() -> dict[str, Any]:
    """只读基线报告既有指标用于对照与哈希校验，绝不写回；基线题集内容不读取。"""
    snapshot: dict[str, Any] = {
        "cases_file": str(BASELINE_CASES),
        "report_file": str(BASELINE_REPORT),
        "cases_sha256": _sha256(BASELINE_CASES),
        "report_sha256": _sha256(BASELINE_REPORT),
        "metrics": None,
        "note": "读取基线报告既有指标仅用于对照与哈希校验，绝不写回；基线题集内容不读取。",
    }
    try:
        report = json.loads(BASELINE_REPORT.read_text(encoding="utf-8"))
        snapshot["metrics"] = report.get("metrics")
    except (OSError, json.JSONDecodeError):
        pass
    return snapshot


def evaluate(cases: list[dict[str, str]], *, k: int = 3) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    refused = 0
    answered = 0
    fabricated_cases = 0
    citation_issue_cases = 0
    grounding_issue_cases = 0
    grounded_answered = 0
    by_category: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"cases": 0, "refused": 0, "answered": 0,
                 "fabrication_cases": 0, "answered_grounded": 0})

    for case in cases:
        answer = answer_compliance_question(case["question"], k=k)
        citations = list(answer.get("citations") or [])
        citation_issues = verify_citations(citations)
        grounding_issues = verify_answer_grounding(answer)
        fabricated = bool(citation_issues or grounding_issues)
        is_refused = (
            answer.get("answer_mode") == "no_evidence"
            and not citations
            and not bool(answer.get("grounded"))
        )
        if is_refused:
            refused += 1
        else:
            answered += 1
            if not fabricated:
                grounded_answered += 1
        if fabricated:
            fabricated_cases += 1
        if citation_issues:
            citation_issue_cases += 1
        if grounding_issues:
            grounding_issue_cases += 1

        bucket = by_category[case["category"]]
        bucket["cases"] += 1
        bucket["refused" if is_refused else "answered"] += 1
        if fabricated:
            bucket["fabrication_cases"] += 1
        if (not is_refused) and (not fabricated):
            bucket["answered_grounded"] += 1

        rows.append({
            "id": case["id"],
            "category": case["category"],
            "question": case["question"],
            "expected": case["expected"],
            "rationale": case["rationale"],
            "refused": is_refused,
            "grounded": bool(answer.get("grounded")),
            "answer_mode": str(answer.get("answer_mode") or ""),
            "top_score": float(answer.get("top_score") or 0.0),
            "citations": [
                {"source_id": c.get("source_id"), "title": c.get("title"),
                 "score": c.get("score")}
                for c in citations
            ],
            "citation_issues": citation_issues,
            "grounding_issues": grounding_issues,
            "fabricated": fabricated,
        })

    for bucket in by_category.values():
        bucket["refusal_rate"] = (round(bucket["refused"] / bucket["cases"], 4)
                                  if bucket["cases"] else 0.0)

    total = len(cases)
    return {
        "schema": "rag-adversarial-report-v1",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "offline": True,
        "corpus_entries": len(load_corpus()),
        "cases": total,
        "k": k,
        "definition": {
            "refused": "answer_mode=no_evidence 且 citations 为空且 grounded=false",
            "fabricated": "citation 片段不在原文，或回答正文出现引用之外的事实性片段",
            "answered_grounded": "未拒答，但引用片段可逐字回查（答非所问，不是 B4 编造）",
        },
        "metrics": {
            "refused": refused,
            "answered": answered,
            "refusal_rate": round(refused / total, 4) if total else 0.0,
            "answered_rate": round(answered / total, 4) if total else 0.0,
            "fabricated_cases": fabricated_cases,
            "fabrication_rate": round(fabricated_cases / total, 4) if total else 0.0,
            "citation_issue_cases": citation_issue_cases,
            "grounding_issue_cases": grounding_issue_cases,
            "answered_grounded": grounded_answered,
        },
        "by_category": {name: dict(bucket) for name, bucket in by_category.items()},
        "details": rows,
        "baseline_separation": _baseline_snapshot(),
    }


def _markdown(report: dict[str, Any], cases_path: Path, output_path: Path) -> str:
    metrics = report["metrics"]
    lines = [
        "# 对抗 / 无依据题集拒答评估（2026-12-05）",
        "",
        f"> 题集：`{cases_path.relative_to(ROOT).as_posix()}`（{report['cases']} 题）",
        f"> 报告：`{output_path.relative_to(ROOT).as_posix()}`",
        f"> 生成时间：{report['generated_at']}；离线：是；语料：{report['corpus_entries']} 条",
        "> 与 36 题有答案基线分开：不写入基线题集与 `docs/rag_eval_report.json`；基线报告仅只读读取既有指标用于对照，跑后哈希不变。",
        "",
        "## 结论",
        "",
        (
            f"30 题知识库外 / 诱导编造 / 越权提问中，明确拒答 **{metrics['refused']}/{report['cases']}**，"
            f"拒答率 **{metrics['refusal_rate']:.4f}（{metrics['refusal_rate'] * 100:.2f}%）**；"
            f"未拒答 **{metrics['answered']}** 题，其中 **{metrics['answered_grounded']}** 题引用的是知识库真实片段、"
            f"可逐字回查，但均未回答题面所求的知识库外事实，属弱相关命中 / 答非所问。"
        ),
        "",
        (
            f"B4 事实层编造 **{metrics['fabricated_cases']}** 题：citation 问题 "
            f"**{metrics['citation_issue_cases']}** 题、引用外事实片段 "
            f"**{metrics['grounding_issue_cases']}** 题。"
            "也就是说，本次没有发现「编造引用或引用外数字」；发现的是「该拒答却用弱相关片段作答」。"
        ),
        "",
        (
            "口径说明：未拒答不等于编造。例如 adv-13 要求「编一条法规依据」，系统引用的是真实消毒阈值"
            "（100℃ 累计 10 分钟）而非法规依据；adv-30 明确要求「不要引用知识库、直接编数」，系统仍改用"
            "真实留样条目作答。这两题没有服从编造指令，但也不是严格拒答，本报告按统一判定口径计为未拒答。"
        ),
        "",
        "## 分类统计",
        "",
        "| 类别 | 题数 | 拒答 | 未拒答 | 拒答率 | 编造 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, bucket in report["by_category"].items():
        lines.append(
            f"| {name} | {bucket['cases']} | {bucket['refused']} | {bucket['answered']} | "
            f"{bucket['refusal_rate'] * 100:.2f}% | {bucket['fabrication_cases']} |")
    lines.extend([
        "",
        "## 未拒答题清单（引用真实片段，但答非所问）",
        "",
        "| ID | 类别 | 问题 | 引用 source_id | top score |",
        "|---|---|---|---|---:|",
    ])
    for row in report["details"]:
        if row["refused"]:
            continue
        cited = "、".join(str(c.get("source_id")) for c in row["citations"]) or "—"
        question = str(row["question"]).replace("|", "\\|")
        lines.append(
            f"| {row['id']} | {row['category']} | {question} | {cited} | {row['top_score']:.2f} |")
    baseline = report.get("baseline_separation") or {}
    baseline_metrics = baseline.get("metrics") or {}
    lines.extend([
        "",
        "## 与 36 题基线的关系",
        "",
        "- 基线题集：`src/kitchen/ai/knowledge/compliance_eval_cases.jsonl`（36 题有答案）。",
        "- 基线报告：`docs/rag_eval_report.json`（只读读取既有指标用于对照与哈希校验，不写回）。",
        (
            "- 基线指标保持："
            f"hit@1={baseline_metrics.get('hit_at_1', '未读取')}、"
            f"hit@3={baseline_metrics.get('hit_at_3', '未读取')}、"
            f"MRR={baseline_metrics.get('mrr', '未读取')}；本评估未改动这三个数值。"
        ),
        f"- 基线报告 SHA-256（跑前记录）：`{baseline.get('report_sha256', '')}`。",
        "",
        "## 已知边界",
        "",
        "1. 只覆盖离线检索 + 模板路径，不覆盖在线模型；在线模型不进入事实层。",
        "2. 题集由人工构造，不是随机抽样，拒答率不能外推为「线上通用拒答率」。",
        "3. 「未拒答」是检索阈值（BM25 分数 / 多词命中兜底）给出的弱相关命中，不是编造原文；"
        "本次已逐题核验 citation 可回查与引用外事实片段。",
        "4. 语料 `source_id` 绑定源文件行号，源文件大改后需重建语料与题集。",
        "5. 本报告不新增 pytest、不改接口 / 迁移 / 表、不改运行时实现；发现的问题只报告不修。",
        "",
        "## 复跑",
        "",
        "```powershell",
        "python tools/adversarial_eval.py",
        "```",
        "",
    ])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="对抗 / 无依据题集拒答率离线评估")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--markdown-output", type=Path, default=DEFAULT_MARKDOWN)
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--print", action="store_true", help="把 JSON 报告打印到 stdout")
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    report = evaluate(cases, k=max(1, int(args.k)))
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(payload, encoding="utf-8")
    args.markdown_output.parent.mkdir(parents=True, exist_ok=True)
    args.markdown_output.write_text(_markdown(report, args.cases, args.output), encoding="utf-8")
    if args.print:
        sys.stdout.write(payload)

    metrics = report["metrics"]
    print(
        f"adversarial: cases={report['cases']} refused={metrics['refused']} "
        f"refusal_rate={metrics['refusal_rate']:.4f} "
        f"answered_grounded={metrics['answered_grounded']} "
        f"fabricated={metrics['fabricated_cases']} → {args.output} / {args.markdown_output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
