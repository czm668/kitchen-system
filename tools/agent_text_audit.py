# -*- coding: utf-8 -*-
"""面向智能体的非结构化文本盘点器（审计 A 阶段的可执行替代）。

把「人工列清单、量字节、判断指针/重复」变成一条命令的事：
  python tools/agent_text_audit.py            # 打印 markdown 盘点表
  python tools/agent_text_audit.py --json     # 输出机器可读 JSON
  python tools/agent_text_audit.py --check    # CI 用：镜像副本漂移 / 过期声明即 FAIL

为什么用脚本而不是再写一份「文档清单.md」：
  清单本身就是会漂移的重复文本。以脚本为唯一盘点出口，清单永远跟仓库同步。

范围（agent-facing = 会被智能体在完成任务时主动检索/引用的文本）：
  - 仓库根 `00_当前状态.md`（L0 唯一入口）
  - 代码工程 `docs/*.md`（规格说明，随 CI）
  - 仓库根 `03_设计文档/*.md`（设计/治理文档，含 docs 的镜像副本）
显式排除：第三方库文档（硬件文档/**，厂商 LVGL/TFT 例程）、论文正文、历史记忆、
         归档（99_归档/**）、过程交付报告——这些不是「完成任务所需的现行指令」。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # 02_项目代码/kitchen
REPO = ROOT.parent.parent                              # kitchen-system 仓库根
DOCS = ROOT / "docs"
DOC3 = REPO / "03_设计文档"
STATUS_MD = REPO / "00_当前状态.md"

#: 同一主题在两处各存一份、且都应是「现行本」→ 内容必须一致，否则就是漂移副本。
MIRROR_NAMES = [f for f in DOCS.glob("*.md") if f.name[:2].isdigit()]


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def _frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"^---\n(.*?)\n---", text, re.S)
    if not m:
        return {}
    out: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def _is_pointer(path: Path) -> bool:
    """指针文件 = 很短且声明 superseded_by 指向别处。"""
    text = _read(path)
    fm = _frontmatter(text)
    return fm.get("status") == "superseded" or len(text.splitlines()) < 20 and "superseded_by" in fm


def classify(path: Path) -> str:
    """粗分类：供人工复核的初判，不追求自动定论。"""
    text = _read(path)
    fm = _frontmatter(text)
    if fm.get("status") == "superseded":
        return "指针(重复已消解)"
    # 与 docs 同名的编号 03 副本（README 是目录导航，不是镜像，排除）
    twin = DOCS / path.name
    if (path.parent == DOC3 and path.name[:2].isdigit()
            and twin.exists() and not _is_pointer(path)):
        return "重复副本(与docs镜像)"
    low = text.lower()
    if re.search(r"pytest|接口|路由|迁移|表数|total_endpoints", text) and DOCS in path.parents:
        return "含数字宣称(consistency_check守护)"
    if "GPIO" in text or "引脚" in text or "pin" in low:
        return "含引脚分配(test_hal_pins守护)"
    if "MQTT" in text or "metrics" in low or "actions" in low:
        return "含接口契约(kitchen.json/manifest守护)"
    if any(k in text for k in ("交付边界", "不要越界", "裁决", "口径", "命名约定", "术语")):
        return "判断性(口径/边界/命名)"
    return "领域说明(待逐条复核)"


def inventory() -> list[dict]:
    rows: list[dict] = []
    targets: list[Path] = []
    if STATUS_MD.exists():
        targets.append(STATUS_MD)
    targets += sorted(DOCS.glob("*.md"))
    targets += sorted(DOC3.glob("*.md"))
    for p in targets:
        text = _read(p)
        rows.append({
            "path": str(p.relative_to(REPO)).replace("\\", "/"),
            "bytes": p.stat().st_size,
            "lines": len(text.splitlines()),
            "class": classify(p),
        })
    rows.sort(key=lambda r: r["bytes"], reverse=True)
    return rows


def mirror_drift() -> list[dict]:
    """找出「docs 里是全文、03 里也是全文且内容不同」的漂移副本。"""
    drifts: list[dict] = []
    for docs_file in MIRROR_NAMES:
        twin = DOC3 / docs_file.name
        if not twin.exists() or _is_pointer(twin):
            continue
        a = _read(docs_file).splitlines()
        b = _read(twin).splitlines()
        if a != b:
            # 用 difflib 量化差异行数
            import difflib
            diff = list(difflib.unified_diff(a, b, lineterm=""))
            drifts.append({
                "name": docs_file.name,
                "docs_lines": len(a),
                "doc3_lines": len(b),
                "diff_lines": len([d for d in diff if d[:1] in "+-" and d[:3] not in ("+++", "---")]),
            })
    return drifts


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    rows = inventory()
    drifts = mirror_drift()

    if "--json" in argv:
        print(json.dumps({"inventory": rows, "mirror_drift": drifts},
                         ensure_ascii=False, indent=2))
        return 0

    total_bytes = sum(r["bytes"] for r in rows)
    print(f"# 面向智能体文本盘点（{len(rows)} 份，合计 {total_bytes:,} 字节 / "
          f"{total_bytes/1024:.1f} KB）\n")
    print("| 字节 | 行 | 分类 | 文件 |")
    print("|---:|---:|---|---|")
    for r in rows:
        print(f"| {r['bytes']:,} | {r['lines']} | {r['class']} | {r['path']} |")

    if drifts:
        print("\n## 镜像漂移副本（docs 与 03 同名且内容不同）\n")
        print("| 文件 | docs 行 | 03 行 | 差异行 |")
        print("|---|---:|---:|---:|")
        for d in drifts:
            print(f"| {d['name']} | {d['docs_lines']} | {d['doc3_lines']} | {d['diff_lines']} |")

    if "--check" in argv:
        # CI 断言：不允许存在漂移副本（要么同步、要么改指针）
        if drifts:
            print("\nagent_text_audit: FAIL（存在漂移镜像副本，应删重复或改指针）", file=sys.stderr)
            return 1
        print("\nagent_text_audit: OK（无漂移镜像副本）")
    return 0


if __name__ == "__main__":
    sys.exit(main())