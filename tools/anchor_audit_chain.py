# -*- coding: utf-8 -*-
"""A10 审计链外部锚点（离线 CLI）：与运行时模块共用同一套实现。

E1 的已知边界是「删末行（尾部截断）后链本身仍 ok=true」，链自己发现不了。
本脚本把链头摘要写到审计文件之外的独立锚点文件，并用 ``--check`` 比对。
核心逻辑在 ``src/kitchen/api/audit_anchor.py``，运行时服务也调它——
CLI 与线上不能有第二套口径。

口径边界：

- 只证明「当前链头与最近一次锚定后是否变化」→ 有改动待查，不证明谁改的。
- 锚点文件本身不防改写；生产应把 ``--print`` 输出打到异机 / 集中日志。
- 零三方依赖；只读 audit.jsonl，只写锚点 JSONL；不新增接口 / 迁移 / 表。

用法::

    python tools/anchor_audit_chain.py                       # 记录一条锚点
    python tools/anchor_audit_chain.py --check               # 与最新锚点严格比对
    python tools/anchor_audit_chain.py --check-history       # 周期巡检（正常追加不误报）
    python tools/anchor_audit_chain.py --print               # 只打印，不落盘
    python tools/anchor_audit_chain.py --self-test           # 自检：截断必须被检出

``--check-history`` 适合 cron / CI 周期跑：只在记录数回退、链头命中旧锚点
等明确异常时返回 1；审计链正常追加导致的链头变化不告警。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from kitchen.api.audit import AuditLog  # noqa: E402 - 先补 sys.path 再导入
from kitchen.api.audit_anchor import (  # noqa: E402
    append_anchor,
    capture_audit,
    check_anchor,
    check_anchor_history,
    load_anchors,
)

DEFAULT_AUDIT = ROOT / "var" / "api" / "audit.jsonl"
#: 故意放在 var/api 之外：同一目录的旁路文件不构成「外部」锚点。
DEFAULT_ANCHOR = ROOT / "var" / "audit_chain_anchor.jsonl"


def current_state(audit_path: Path) -> dict:
    """从审计文件重建 AuditLog，取快照与文件指纹。"""
    if not Path(audit_path).is_file():
        raise FileNotFoundError(f"审计文件不存在：{audit_path}")
    return capture_audit(AuditLog(audit_path))


def self_test() -> int:
    """用临时合成链验证「尾部截断可被锚点发现」，不碰真实审计文件。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        audit = base / "audit.jsonl"
        anchor = base / "anchor.jsonl"
        rows = [
            {"id": i, "ts": 1700000000.0 + i, "actor": "self-test",
             "role": "system", "action": "probe", "result": "ok",
             "prev_hash": f"prev-{i - 1}", "record_hash": f"hash-{i}"}
            for i in (1, 2, 3)
        ]
        audit.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
            encoding="utf-8")
        first = current_state(audit)
        append_anchor(anchor, first)

        same = check_anchor(current_state(audit), load_anchors(anchor))
        print(f"[self-test] 未改动时待查项 = {same}")
        if same:
            return 1

        # 模拟尾部截断：链自身 verify_rows 仍 ok=true，但锚点会发现链头+行数变化。
        audit.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows[:-1]) + "\n",
            encoding="utf-8")
        found = check_anchor(current_state(audit), load_anchors(anchor))
        print(f"[self-test] 截断后待查项 = {found}")
        if len(found) < 2:
            print("[self-test] FAIL：未同时检出链头变化与记录数回退")
            return 1
        print("[self-test] PASS：链头变化 + 记录数回退均被检出")
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A10 审计链外部锚点（零三方依赖）")
    parser.add_argument("--audit-path", type=Path, default=DEFAULT_AUDIT)
    parser.add_argument("--anchor-path", type=Path, default=DEFAULT_ANCHOR)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true",
                       help="与最新锚点严格比对（正常追加会报待查，适合手工核对）")
    group.add_argument("--check-history", action="store_true",
                       help="周期巡检：只在回退/改写时告警，正常追加不报（适合 cron）")
    group.add_argument("--print", action="store_true", help="只打印 JSON，不落盘")
    group.add_argument("--self-test", action="store_true", help="内置截断检出自检")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    try:
        state = current_state(args.audit_path)
    except OSError as exc:
        print(f"读取审计文件失败：{exc}")
        return 2

    payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True)
    if args.print:
        print(payload)
        return 0

    if args.check or args.check_history:
        anchors = load_anchors(args.anchor_path)
        if args.check_history:
            issues = check_anchor_history(state, anchors)
            ok_line = (f"巡检通过：count={state['count']} "
                       f"（正常追加不告警）")
        else:
            issues = check_anchor(state, anchors)
            ok_line = (f"锚点一致：chain_head={state['chain_head'][:16]}… "
                       f"count={state['count']}")
        if issues:
            print(f"锚点比对发现 {len(issues)} 项待查：")
            for issue in issues:
                print(f"  - {issue}")
            return 1
        print(ok_line)
        return 0

    try:
        append_anchor(args.anchor_path, state)
    except OSError as exc:
        print(f"写入锚点失败：{exc}")
        return 2
    print(f"已记录锚点 → {args.anchor_path} "
          f"(chain_head={state['chain_head'][:16]}… count={state['count']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
