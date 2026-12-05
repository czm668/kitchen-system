# -*- coding: utf-8 -*-
"""A10 审计链外部锚点：另存 / 打印 ``snapshot().chain_head``。

为什么需要：E1 的已知边界是「删末行（尾部截断）后链本身仍 ok=true」，
链自己发现不了。把链头摘要写到审计文件之外的独立锚点文件，
再用 ``--check`` 比对当前链头与行数，就能发现尾部截断和链体改写。

口径边界（写进论文/答辩时不要越界）：

- 本脚本只证明「当前链头与最近一次锚点不一致」→ 有改动待查；
  不证明「谁改的」，也不把锚点本身当作防篡改（锚点文件同样可被改）。
- 真正能发现尾部截断的前提是锚点**另存到审计文件之外**；
  生产用法应把 ``--print`` 输出打到集中日志或异机文件。
- 零三方依赖；只读 audit.jsonl，只写锚点 JSONL；不新增接口 / 迁移 / 表。

用法::

    python tools/anchor_audit_chain.py                       # 记录一条锚点
    python tools/anchor_audit_chain.py --check               # 与最新锚点比对
    python tools/anchor_audit_chain.py --print               # 只打印，不落盘
    python tools/anchor_audit_chain.py --self-test           # 自检：截断必须被检出
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from kitchen.api.audit import AuditLog  # noqa: E402 - 先补 sys.path 再导入

DEFAULT_AUDIT = ROOT / "var" / "api" / "audit.jsonl"
#: 故意放在 var/api 之外：同一目录的旁路文件不构成「外部」锚点。
DEFAULT_ANCHOR = ROOT / "var" / "audit_chain_anchor.jsonl"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def current_state(audit_path: Path) -> dict[str, Any]:
    """从审计文件重建 AuditLog，取 snapshot() 并补文件指纹。"""
    if not audit_path.is_file():
        raise FileNotFoundError(f"审计文件不存在：{audit_path}")
    audit = AuditLog(audit_path)
    snap = audit.snapshot()
    return {
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "audit_path": str(audit_path),
        "audit_sha256": _sha256(audit_path),
        "chain_head": snap["chain_head"],
        "count": snap["count"],
        "capacity": snap["capacity"],
        "dropped": snap["dropped"],
        "next_id": snap["next_id"],
    }


def load_anchors(anchor_path: Path) -> list[dict[str, Any]]:
    if not anchor_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in anchor_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue  # 崩溃留下的半行，与审计文件同口径跳过
        if isinstance(row, dict) and "chain_head" in row:
            out.append(row)
    return out


def append_anchor(anchor_path: Path, state: dict[str, Any]) -> None:
    anchor_path.parent.mkdir(parents=True, exist_ok=True)
    with anchor_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n")


def check_anchor(current: dict[str, Any], anchors: list[dict[str, Any]]) -> list[str]:
    """与最新锚点比对；返回待查项列表，空列表表示一致。"""
    if not anchors:
        return [f"锚点文件里没有可用记录：请先不带 --check 跑一次"]
    latest = anchors[-1]
    issues: list[str] = []
    if current["chain_head"] != latest.get("chain_head"):
        issues.append(
            f"链头不一致：锚点 {str(latest.get('chain_head'))[:16]}… "
            f"当前 {current['chain_head'][:16]}…")
    if int(current["count"]) < int(latest.get("count") or 0):
        issues.append(
            f"记录数回退：锚点 {latest.get('count')} → 当前 {current['count']}"
            "（尾部截断特征）")
    elif int(current["count"]) > int(latest.get("count") or 0):
        issues.append(
            f"链头未变但记录数增加：锚点 {latest.get('count')} → 当前 {current['count']}"
            "（有变化未重新锚定，需确认是否正常追加）")
    return issues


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

        # 模拟尾部截断：删末行后链自身 verify_rows 仍 ok=true，
        # 但外部锚点的链头与行数都会变。
        audit.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows[:-1]) + "\n",
            encoding="utf-8")
        after = current_state(audit)
        found = check_anchor(after, load_anchors(anchor))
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
    group.add_argument("--check", action="store_true", help="只比对，不写锚点")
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

    if args.check:
        issues = check_anchor(state, load_anchors(args.anchor_path))
        if issues:
            print(f"锚点比对发现 {len(issues)} 项待查：")
            for issue in issues:
                print(f"  - {issue}")
            return 1
        print(f"锚点一致：chain_head={state['chain_head'][:16]}… count={state['count']}")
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
