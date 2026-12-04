# -*- coding: utf-8 -*-
"""A7 事故回放证据生成器（只读回放，不新增迁移/表/HTTP 接口）。

`--demo` 在隔离的 `var/` 状态里跑一次真实处置链（规则处置 → T1 撤回 →
在线模型路径），再用既有 `ai_events` + 审计 JSONL 回放，输出顺序比对与耗时。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:  # 允许 `python tools/ai_replay.py` 直接跑
    sys.path.insert(0, str(ROOT / "src"))

from kitchen.ai.replay import replay  # noqa: E402
from kitchen.ai.service import rollback_t1, scene_act  # noqa: E402
from kitchen.ai.specs import SCENARIOS  # noqa: E402


class _LiveProbe:
    """可用的在线 provider；只用于制造一条 llm_call 事件。"""

    mode = "live"
    model = "replay-live-probe"

    def complete(self, scenario, facts, *, system_prompt=None):
        return {"category": SCENARIOS["compliance_qa"].categories[0],
                "sentiment": "calm", "summary": "在线模型给出的一句话结论",
                "reply": "请值班人员复核。", "need_human": False,
                "confidence": 0.9, "tags": []}


def _build_state(var: Path):
    from kitchen.api import AppState, AppStateConfig

    return AppState(config=AppStateConfig(
        var_dir=var, tick_interval=0.05, demo_enabled=True), online=True)


def _force_gap(state) -> None:
    """给隔离状态一个确定的合规缺口，让规则层真实生成 T1 整改单。"""

    def _checklist(persist=False):
        return {"date": "2026-12-04", "overall": "fail", "overall_label": "不合格",
                "items": [{"key": "retention", "label": "留样", "state": "fail",
                           "checked": 1, "passed": 0, "gaps": ["留样不足"]}]}

    state.compliance.checklist = _checklist


def _session():
    from kitchen.api.auth import Session

    return Session(subject="lead01", role="lead",
                   issued_at=time.time(), expires_at=time.time() + 3600)


def run_demo(var: Path) -> dict[str, Any]:
    state = _build_state(var)
    try:
        _force_gap(state)
        first = scene_act(state, "compliance_qa", actor="ai", question="留样")
        rollback_t1(state, first["execution"]["execution_id"], session=_session())
        # 撤回后再处置一次，保留一条自动执行事件；随后走在线模型路径。
        scene_act(state, "compliance_qa", actor="ai", question="留样")
        state.ai.provider = _LiveProbe()
        scene_act(state, "compliance_qa", actor="ai", question="留样")
        return replay(state, audit_path=state.audit.path)
    finally:
        state.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A7 事故回放（只读）")
    parser.add_argument("--out", type=Path,
                        default=ROOT / "docs" / "ai_l1_证据" / "A7_回放对比.json")
    parser.add_argument("--var", type=Path, default=ROOT / "var" / "ai_replay_demo")
    args = parser.parse_args(argv)
    args.var.mkdir(parents=True, exist_ok=True)
    report = run_demo(args.var)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    print(f"回放 {report['事件条数']} 条，还原误差={report['还原误差']}，"
          f"耗时={report['回放耗时_ms']}ms -> {args.out}", file=sys.stderr)
    return 0 if report["还原误差"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
