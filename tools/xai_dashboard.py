# -*- coding: utf-8 -*-
"""A8 XAI 可解释面板证据生成器（只读聚合，不新增迁移/表/HTTP 接口）。

`--demo` 在隔离 `var/` 状态里跑 8 个 AI 场景（4 个新场景 + 4 个既有场景），
把 `rule_hit` / `policy_decision` / `price_tag` / `latency_ms` 渲染成中文面板，
每个场景落一份 JSON。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:  # 允许 `python tools/xai_dashboard.py` 直接跑
    sys.path.insert(0, str(ROOT / "src"))

from kitchen.ai import AiService  # noqa: E402
from kitchen.ai.events import list_events  # noqa: E402
from kitchen.ai.service import _LEGACY_SCENARIOS, scene_act  # noqa: E402
from kitchen.ai.specs import SCENARIOS  # noqa: E402
from kitchen.ai.xai import build_all_panels  # noqa: E402

def _build_state(var: Path):
    from kitchen.api import AppState, AppStateConfig

    return AppState(config=AppStateConfig(
        var_dir=var, tick_interval=0.05, demo_enabled=True), online=True)


def _seed_guest(state: Any) -> None:
    """给既有 profile/support 场景造一条真实审计（离线规则层）。"""
    try:
        session = state.customer.register(table_id=1, guest_key="demo-g1")
        dishes = [d for d in state.repo.dishes() if d.enabled and not d.sold_out]
        if dishes:
            for _ in range(3):
                state.orders.place_order(
                    guest_key="demo-g1", items=[(dishes[0].id, 1)],
                    source="miniapp", channel="miniapp")
        state.guest.portrait("demo-g1", refresh=True)
        state.guest.submit(token=session["customer_token"], guest_key="demo-g1",
                           text="这菜凉了，怎么回事")
    except Exception as exc:  # noqa: BLE001 - 证据生成可降级为空态
        print(f"profile/support skip: {exc}", file=sys.stderr)


def collect_rows(state: Any) -> dict[str, list[dict[str, Any]]]:
    rows: dict[str, list[dict[str, Any]]] = {
        name: [] for name in (*SCENARIOS, *_LEGACY_SCENARIOS)}
    _seed_guest(state)
    # 新场景走真实处置链，产生带 rule_hit/policy_decision/price_tag 的 ai_events。
    scene_act(state, "anomaly_explain", actor="ai")
    scene_act(state, "dispatch_hint", actor="ai")
    scene_act(state, "compliance_qa", actor="ai", question="留样多少克才算达标？")
    scene_act(state, "violation_explain", actor="ai")
    for event in list_events(state, limit=2000):
        rows.setdefault(str(event.get("scenario") or ""), []).append(event)
    # 既有域审计：财务日报 / 合规日报各跑一次真实离线点评。
    try:
        state.finance.report()
    except Exception as exc:  # noqa: BLE001 - 单个既有域失败不该拖垮面板
        print(f"finance_daily skip: {exc}", file=sys.stderr)
    try:
        state.compliance.report()
    except Exception as exc:  # noqa: BLE001
        print(f"compliance_daily skip: {exc}", file=sys.stderr)
    svc = state.ai if isinstance(getattr(state, "ai", None), AiService) else None
    if svc is not None:
        for name, legacy_rows in svc._legacy_runs().items():
            rows.setdefault(name, []).extend(legacy_rows)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A8 XAI 面板（只读）")
    parser.add_argument("--out-dir", type=Path,
                        default=ROOT / "docs" / "ai_l1_证据" / "A8_XAI面板")
    parser.add_argument("--var", type=Path, default=ROOT / "var" / "ai_xai_demo")
    args = parser.parse_args(argv)
    args.var.mkdir(parents=True, exist_ok=True)
    state = _build_state(args.var)
    try:
        rows = collect_rows(state)
    finally:
        state.stop()
    panels = build_all_panels(rows)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for index, panel in enumerate(panels, 1):
        name = f"{index:02d}_{panel['场景标识']}.json"
        (args.out_dir / name).write_text(
            json.dumps(panel, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {
        "场景数": len(panels),
        "有事件场景": [panel["场景"] for panel in panels if panel["事件数"]],
        "空态场景": [panel["场景"] for panel in panels if not panel["事件数"]],
        "输出目录": str(args.out_dir),
    }
    (args.out_dir / "00_汇总.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"XAI 面板 {len(panels)} 个，有事件 {len(summary['有事件场景'])} 个 -> "
          f"{args.out_dir}", file=sys.stderr)
    return 0 if len(panels) == 8 else 1


if __name__ == "__main__":
    raise SystemExit(main())
