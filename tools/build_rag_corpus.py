# -*- coding: utf-8 -*-
"""A1 语料构建：从仓库内**已有合规事实**抽取知识条目，产出可溯源 JSONL。

为什么用生成器而不是手抄 JSONL：
- 条目原文必须是 `source_path` 的**逐字子串**，手抄一旦多一个空格就不可核验；
- 阈值/检查项会随文档更新，生成器保证语料与源文件同步，且可重复运行。

只读输入：
- `docs/04_功能规格与联动阈值.md`（阈值、CCP、留样/消毒规则）
- `docs/12_食安合规凭证扩展设计.md`（六项检查、交付物口径）
- `src/kitchen/compliance/service.py`（检查表定义常量）

输出：`src/kitchen/ai/knowledge/compliance_knowledge.jsonl`

不写标准号、不补外部法规原文——语料里出现的每个字都必须能在源文件找到。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "src" / "kitchen" / "ai" / "knowledge" / "compliance_knowledge.jsonl"

_CJK = re.compile(r"[\u4e00-\u9fff]")
_TABLE_SEPARATOR = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)")
_SECTION_NO = re.compile(r"^###\s*#(\d+)")
_GENERIC_HEADER = re.compile(
    r"^\|\s*(项|#|级别|档位|参数|动作|判据|门|字段|列|检查项|场景|交付物|风险|保护|优先级)"
    r"\s*\|")
_COMMAND_LINE = re.compile(r"^(python|pytest|ruff|git|pip|npm|\$)\b", re.IGNORECASE)


def _scope_for_feature(number: int) -> str:
    if 1 <= number <= 7:
        return "环境安全"
    if 8 <= number <= 11:
        return "人员准入"
    if 12 <= number <= 15:
        return "过程执行"
    if number == 16:
        return "视觉识别"
    if number == 17:
        return "异常兜底"
    return "全局规则"


def _noise(text: str) -> bool:
    if len(text) < 6 or not _CJK.search(text):
        return True
    if text.startswith("```") or text.startswith("<!--"):
        return True
    if _TABLE_SEPARATOR.match(text):
        return True
    if _GENERIC_HEADER.match(text):
        return True
    if _COMMAND_LINE.match(text):
        return True
    if "http://" in text or "https://" in text:
        return True
    # 纯链接/路径/命令说明，不含判据语义
    if text.startswith("`") and text.count("`") <= 2 and len(text) < 16:
        return True
    return False


def _markdown_lines(path: Path, prefix: str, *, scope_default: str = "",
                     scope_by_feature: bool = False) -> Iterable[dict[str, Any]]:
    """按行抽取 Markdown 事实；每条 text 都是原文件的逐字子串（strip 后）。"""
    lines = path.read_text(encoding="utf-8").splitlines()
    heading = path.stem
    scope = scope_default or "合规事实"
    in_fence = False
    for lineno, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING.match(stripped)
        if match:
            level = len(match.group(1))
            # 引用条用「功能标题」而不是「实现落点」这类四级小标题。
            if level <= 3:
                heading = match.group(2).strip()
            if scope_by_feature and level <= 3:
                section = _SECTION_NO.match(stripped)
                if section:
                    scope = _scope_for_feature(int(section.group(1)))
                elif stripped.startswith("## 0."):
                    scope = "全局规则"
                elif stripped.startswith("## 六"):
                    scope = "互锁与共用末端"
                elif stripped.startswith("## 七"):
                    scope = "演示参数"
                elif stripped.startswith("## 八"):
                    scope = "现场标定"
            continue
        if _noise(stripped):
            continue
        yield {
            "source_id": f"{prefix}-L{lineno:04d}",
            "source_path": path.relative_to(ROOT).as_posix(),
            "title": heading,
            "text": stripped,
            "scope": scope,
        }


def _code_lines(path: Path, prefix: str, *, title: str, scope: str,
                needles: tuple[str, ...]) -> Iterable[dict[str, Any]]:
    """从源码抽取含指定关键字的行；原文仍是源文件的逐字子串。"""
    lines = path.read_text(encoding="utf-8").splitlines()
    for lineno, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped or not any(needle in stripped for needle in needles):
            continue
        yield {
            "source_id": f"{prefix}-L{lineno:04d}",
            "source_path": path.relative_to(ROOT).as_posix(),
            "title": title,
            "text": stripped,
            "scope": scope,
        }


def build() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    entries.extend(_markdown_lines(
        ROOT / "docs" / "04_功能规格与联动阈值.md", "d04",
        scope_default="全局规则", scope_by_feature=True))
    entries.extend(_markdown_lines(
        ROOT / "docs" / "12_食安合规凭证扩展设计.md", "d12",
        scope_default="合规凭证"))
    entries.extend(_code_lines(
        ROOT / "src" / "kitchen" / "compliance" / "service.py", "cmp",
        title="检查表定义（CHECK_META）", scope="检查表定义",
        needles=("晨检准入", "健康证有效期", "留样达标", "消毒达标",
                 "工单处置闭环", "出库门禁", "MIN_SAMPLE_G", "CERT_WARN_DAYS")))
    # 去重：同一 source_id 只保留一次；text 完全相同的不同行保留（来自不同章节）。
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for entry in entries:
        if entry["source_id"] in seen:
            continue
        seen.add(entry["source_id"])
        unique.append(entry)
    unique.sort(key=lambda row: (row["source_path"], row["source_id"]))
    return unique


def _verify(entries: list[dict[str, Any]]) -> list[str]:
    """逐条核验 text 是 source_path 的逐字子串；返回问题列表（空=全通过）。"""
    cache: dict[str, str] = {}
    issues: list[str] = []
    for entry in entries:
        path = ROOT / entry["source_path"]
        if entry["source_path"] not in cache:
            if not path.is_file():
                issues.append(f"{entry['source_id']}: 源文件不存在 {entry['source_path']}")
                continue
            cache[entry["source_path"]] = path.read_text(encoding="utf-8")
        if entry["text"] not in cache[entry["source_path"]]:
            issues.append(f"{entry['source_id']}: 原文不在 {entry['source_path']}")
    return issues


def main() -> int:
    entries = build()
    issues = _verify(entries)
    if issues:
        print("语料核验失败：")
        for issue in issues[:20]:
            print("  -", issue)
        return 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in entries) + "\n",
        encoding="utf-8")
    scopes: dict[str, int] = {}
    for row in entries:
        scopes[row["scope"]] = scopes.get(row["scope"], 0) + 1
    print(f"已生成 {len(entries)} 条 → {OUT.relative_to(ROOT).as_posix()}")
    print("scope 分布：" + "、".join(f"{k}={v}" for k, v in sorted(scopes.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
