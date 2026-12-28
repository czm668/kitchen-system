# -*- coding: utf-8 -*-
"""数字守卫：docs/requirements.json 是唯一事实源，README / 矩阵不得手抄。

背景（A27 建立，A28 升级为单一数据源）：2026-11-19 审查发现 README 把 65 条
主路由写成 57、把 19 个迁移写成 014。根因是"数字靠人抄"。本工具把口径收敛到
`docs/requirements.json`，做两层校验：

**第一层：数据源 vs 代码事实**（自动发现漂移，不信任 JSON 里的手填数字）
- 主路由数 = `routes.py` 的 `self.add(` 行数
- 扩展路由数 = 各 `*_api.py` 的 `router.add(` 行数（guest/finance/compliance/ai）
- 迁移最大编号 = `migrations/*.sql` 的最大前缀
- pytest 用例数 = `--collect-only` 的收集数
- AI 场景 = `src/kitchen/ai/specs.py::SCENARIOS` 的键 + 既有四场景

**第二层：数据源 vs 文档宣称**（README / 矩阵 / 部署文档只允许按数据源口径写）
- "N 条主路由 / N 条 JSON 路由" / "N 个 HTTP 接口" / "扩展 N 条"
- "数据库迁移 001–NNN"
- "共 N 个 pytest 用例" / "矩阵规模表 N"
- "七/7 个 AI 场景" / "N 个 AI 场景"
- deploy/README.md 与 deploy/docker-compose.yml 的当前迁移数、表数、pytest 数

不检查"取用自旧工程 001–013"这类历史说明（口径不同）。部署 README 中明确标注的
阶段历史快照章节保留当时数字，不作为当前口径校验。

**第三层：治理守卫**（2026-12-01 启用，治理体系 L0–L3 事实分级）
- L0（项目根 `00_当前状态.md`，仓库根的上一级）必须唯一存在、front-matter 合规
  （status=active、effective_date 为 YYYY-MM-DD 且不超过 14 天、owner 非空）；
- 旧入口（`00_从这里开始.md` / `00_总索引.md`）必须带 `status: superseded` 且
  `superseded_by` 指向 L0；
- L0 内叙述的 pytest / 总接口数字必须等于 requirements.json（L0 自己也不许漂移）。

用法：
    python tools/consistency_check.py        # 只检查，不改文件
    python tools/consistency_check.py --fix  # 把 README / 矩阵数字改对（仍需人工看 diff）
退出码：0 一致 / 1 漂移。挂进 tools/ci.py 第一关。零三方依赖（纯标准库 json）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "docs" / "requirements.json"


def _load_source() -> dict[str, Any]:
    return json.loads(SOURCE.read_text(encoding="utf-8"))


def _grep_count(pattern: str, *paths: str) -> int:
    """用 git grep 计数（与 CI 口径一致），失败回退到逐文件文本扫描。"""
    out = subprocess.run(
        ["git", "grep", "-c", pattern, "--", *paths],
        cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False,
    ).stdout or ""
    out = out.strip()
    if out:
        return sum(int(line.rsplit(":", 1)[-1]) for line in out.splitlines()
                   if line.rsplit(":", 1)[-1].isdigit())
    total = 0
    for rel in paths:
        p = ROOT / rel
        if p.is_file():
            total += p.read_text(encoding="utf-8").count(pattern)
    return total


def _migration_max() -> int:
    nums = []
    for p in (ROOT / "migrations").glob("*.sql"):
        head = p.name.split("_", 1)[0]
        if head.isdigit():
            nums.append(int(head))
    return max(nums, default=0)


def _pytest_count() -> int:
    try:
        # 显式 UTF-8 + replace：Windows 中文环境的默认 GBK 解码会在读取线程里
        # 抛 UnicodeDecodeError（pytest 输出含中文用例名），stdout 变成 None，
        # 随后 re.search 直接 TypeError——数字守卫自己先崩，等于没有守卫。
        # 用当前解释器而不是 PATH 里的 "python"：独立克隆/虚拟环境里两者可能不是
        # 同一个（缺 numpy 等可选依赖时会少收集用例，守卫数字随之漂移）。
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-o", "addopts=", "--collect-only", "-q", "tests/"],
            cwd=ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            check=False, timeout=120,
        )
        out = proc.stdout or ""
        m = re.search(r"(\d+)\s+tests?\s+collected", out)
        return int(m.group(1)) if m else 0
    except (OSError, subprocess.TimeoutExpired):
        return 0


def _ai_scenario_count() -> int:
    """从 specs.py 静态提取 SCENARIOS 的键数 + 既有四场景，不 import（避免副作用）。"""
    text = (ROOT / "src" / "kitchen" / "ai" / "specs.py").read_text(encoding="utf-8")
    block = re.search(r"SCENARIOS\s*:\s*dict\[str,\s*AdvSpec\]\s*=\s*\{(.*?)\n\}",
                      text, re.DOTALL)
    if not block:
        return 0
    # 数 SCENARIOS 字典顶层的所有键（`'key': AdvSpec(`），不再硬编码场景名——
    # 否则每加一个场景守卫就漏一个，得手工同步两处（R4 数字单一源的本意）。
    new = len(re.findall(r'^\s+"(\w+)":\s*AdvSpec\(', block.group(1), re.MULTILINE))
    service_text = (ROOT / "src" / "kitchen" / "ai" / "service.py").read_text(encoding="utf-8")
    legacy_block = re.search(r"_LEGACY_SCENARIOS\s*=\s*\((.*?)\)", service_text, re.DOTALL)
    legacy = (len(re.findall(r'"\w+"', legacy_block.group(1)))
              if legacy_block else 0)
    return new + legacy


def _npm_unit_count() -> int:
    """从 web/tests/*.test.js 静态统计 test()/it() 用例数（不依赖 node）。

    口径与 ``cd web && npm test`` 的 ``# pass`` 一致；静态统计让没有 Node
    的 CI 环境也能守住这个数字，动态结果由 README 的复跑命令给出。
    """
    test_dir = ROOT / "web" / "tests"
    if not test_dir.is_dir():
        return 0
    total = 0
    for path in sorted(test_dir.glob("*.test.js")):
        text = path.read_text(encoding="utf-8")
        total += len(re.findall(r"(?<![A-Za-z0-9_$])(?:test|it)\s*\(", text))
    return total


def code_facts() -> dict[str, int]:
    """从代码/磁盘自动发现的事实。与数据源比对用。"""
    breakdown = {
        name: _grep_count("router.add(", f"src/kitchen/api/{name}.py")
        for name in ("guest_api", "finance_api", "compliance_api", "ai_api")
    }
    main = _grep_count("self.add(", "src/kitchen/api/routes.py")
    ext = sum(breakdown.values())
    return {
        "main_routes": main,
        "extension_routes": ext,
        "total_endpoints": main + ext,
        "migrations": _migration_max(),
        "pytest_cases": _pytest_count(),
        "npm_unit_cases": _npm_unit_count(),
        "ai_scenarios": _ai_scenario_count(),
        "_breakdown": breakdown,
    }


def check_source_vs_code(src: dict[str, Any]) -> list[str]:
    """第一层：数据源里的手填数字若与代码事实不符，就是漂移。"""
    facts = code_facts()
    issues: list[str] = []
    scale = src["scale"]
    for key in ("main_routes", "extension_routes", "total_endpoints",
                "migrations", "pytest_cases", "npm_unit_cases"):
        if key in scale and scale[key] != facts[key]:
            issues.append(f"数据源 {key}={scale[key]}，代码实际 {facts[key]}")
    # 分项加总应等于扩展总数
    for name, actual in facts["_breakdown"].items():
        declared = src.get("extension_route_breakdown", {}).get(name)
        if declared is not None and declared != actual:
            issues.append(f"数据源扩展路由 {name}={declared}，代码实际 {actual}")
    ai = src.get("ai", {})
    if "total_scenarios" in ai and ai["total_scenarios"] != facts["ai_scenarios"]:
        issues.append(f"数据源 AI 场景={ai['total_scenarios']}，代码实际 {facts['ai_scenarios']}")
    return issues


def check_docs_vs_source(src: dict[str, Any], readme: str, matrix: str) -> list[str]:
    """第二层：README / 功能证据矩阵里的数字宣称与数据源比对。"""
    scale = src["scale"]
    ai_total = src.get("ai", {}).get("total_scenarios")
    issues: list[str] = []
    for token, actual in (("JSON 路由", scale["main_routes"]),
                          ("主路由", scale["main_routes"])):
        for m in re.finditer(rf"(\d+)\s*条\s*{token}", readme):
            if int(m.group(1)) != actual:
                issues.append(f"README {token}：写 {m.group(1)}，应为 {actual}")
    for pat in (r"HTTP API：(\d+)\s*个接口",
                r"(\d+)\s*个\s*HTTP\s*接口",
                r"合计\s*(\d+)\s*个\s*HTTP\s*接口"):
        for m in re.finditer(pat, readme):
            if int(m.group(1)) != scale["total_endpoints"]:
                issues.append(f"README 总接口：写 {m.group(1)}，"
                              f"应为 {scale['total_endpoints']}")
    for pat in (r"主路由\s*(\d+)\s*\+\s*扩展\s*(\d+)",
                r"(\d+)\s*条主路由\s*\+\s*(\d+)\s*条扩展路由",
                r"(\d+)\s*条主路由（扩展\s*(\d+)\s*条在"):
        for m in re.finditer(pat, readme):
            if int(m.group(1)) != scale["main_routes"]:
                issues.append(f"README 主路由：写 {m.group(1)}，"
                              f"应为 {scale['main_routes']}")
            if int(m.group(2)) != scale["extension_routes"]:
                issues.append(f"README 扩展路由：写 {m.group(2)}，"
                              f"应为 {scale['extension_routes']}")
    for m in re.finditer(r"数据库迁移\s*001[–-](\d+)", readme):
        if int(m.group(1)) != scale["migrations"]:
            issues.append(f"README 迁移编号：写 001–{m.group(1)}，"
                          f"应为 001–{scale['migrations']:03d}")
    # pytest 数字有五种写法（审查报告 §2.1：11+ 处漂移就是这么来的）：
    #   badge、规模表、快速开始、目录树、跑单测段。全部纳入守卫。
    pytest_patterns = (
        r"(tests-)(\d+)(-brightgreen)",              # badge
        r"(\| 测试 \| )(\d+)( 项 pytest)",           # 规模表
        r"(单测（)(\d+)( 项，纯标准库)",              # 快速开始
        r"(tests/\s+)(\d+)( 条单测)",                # 目录树
        r"(跑全部单测（)(\d+)( 条)",                  # 跑单测段
        r"(共\s*)(\d+)(\s*个\s*pytest\s*用例)",       # 既有口径
    )
    for pat in pytest_patterns:
        for m in re.finditer(pat, readme):
            if int(m.group(2)) != scale["pytest_cases"]:
                issues.append(f"README pytest 数字：写 {m.group(2)}，"
                              f"应为 {scale['pytest_cases']}（{m.group(0)[:44]}）")
    if "npm_unit_cases" in scale:
        for m in re.finditer(r"(\| 前端单测 \| )(\d+)( 条 npm)", readme):
            if int(m.group(2)) != scale["npm_unit_cases"]:
                issues.append(f"README npm 单测：写 {m.group(2)}，"
                              f"应为 {scale['npm_unit_cases']}")

    matrix_rows = (
        (r"\|\s*主路由 / 扩展路由 / 总接口\s*\|\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)",
         ("矩阵主路由", "矩阵扩展路由", "矩阵总接口"),
         (scale["main_routes"], scale["extension_routes"], scale["total_endpoints"])),
        (r"\|\s*迁移 / 表\s*\|\s*(\d+)\s*/\s*(\d+)",
         ("矩阵迁移", "矩阵表"),
         (scale["migrations"], scale["tables"])),
        (r"\|\s*AI 场景[^|]*\|\s*(\d+)", ("矩阵 AI 场景",),
         (ai_total,)),
        (r"\|\s*pytest 用例\s*\|\s*(\d+)", ("矩阵 pytest 用例",),
         (scale["pytest_cases"],)),
        (r"\|\s*npm 单测\s*\|\s*(\d+)", ("矩阵 npm 单测",),
         (scale.get("npm_unit_cases"),)),
    )
    for pat, labels, expected in matrix_rows:
        m = re.search(pat, matrix)
        if not m:
            continue
        for idx, (label, exp) in enumerate(zip(labels, expected), start=1):
            if exp is not None and int(m.group(idx)) != exp:
                issues.append(f"{label}：写 {m.group(idx)}，应为 {exp}")
    return issues


_DEPLOY_HISTORY_LINE = re.compile(r"历史|时点|当次|阶段快照|不代表当前")
_DEPLOY_HISTORY_HEADING = re.compile(r"历史快照|阶段历史|当次实测")


def _runtime_write_table(line: str, match: re.Match[str]) -> bool:
    """“运行时写库覆盖 27 张表”不是 schema 总表数，不能按 52 纠正。"""
    prefix = line[:match.start()]
    return "运行时写" in prefix and "覆盖" in prefix


def _mask_deploy_history(text: str) -> list[str]:
    """保留行号，屏蔽部署手册里明确标注的阶段历史快照章节/引用块。"""
    lines = text.splitlines()
    masked = list(lines)
    skip_level: int | None = None
    history_quote = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if history_quote:
            if stripped.startswith(">") and stripped != ">":
                masked[idx] = ""
                continue
            history_quote = False
        if stripped.startswith(">") and _DEPLOY_HISTORY_LINE.search(stripped):
            history_quote = True
            masked[idx] = ""
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)", line)
        if heading:
            level = len(heading.group(1))
            if skip_level is not None:
                if level <= skip_level:
                    skip_level = None
                else:
                    masked[idx] = ""
                    continue
            if _DEPLOY_HISTORY_HEADING.search(heading.group(2)):
                skip_level = level
                masked[idx] = ""
                continue
        if skip_level is not None:
            masked[idx] = ""
    return masked


def check_deploy_vs_source(src: dict[str, Any], deploy_readme: str,
                           compose: str) -> list[str]:
    """部署 README / Compose 的当前数字宣称必须跟随 requirements.json。"""
    scale = src["scale"]
    expected_migrations = int(scale["migrations"])
    expected_tables = int(scale["tables"])
    expected_pytest = int(scale["pytest_cases"])
    issues: list[str] = []
    seen: set[tuple[str, int, str, int]] = set()

    def check_doc(label: str, text: str, *, is_compose: bool) -> None:
        lines = _mask_deploy_history(text) if not is_compose else text.splitlines()
        for lineno, line in enumerate(lines, start=1):
            # pytest 的“当前规模”即使和历史时点写在同一行也必须校验。
            for pat in (r"pytest\s*规模为\s*(\d+)\s*项",
                        r"(\d+)\s*项\s*pytest",
                        r"pytest[-\s]+(\d+)"):
                for match in re.finditer(pat, line, re.IGNORECASE):
                    value = int(match.group(1))
                    key = (label, lineno, "pytest", value)
                    if value != expected_pytest and key not in seen:
                        seen.add(key)
                        issues.append(f"{label}:{lineno} pytest：写 {value}，应为 {expected_pytest}")

            # README 的历史快照/时点记录保留原数字；Compose 没有历史段落。
            if not is_compose and _DEPLOY_HISTORY_LINE.search(line):
                continue

            checks = (
                (r"(\d+)\s*份?\s*迁移", "迁移", expected_migrations),
                (r"migrations/001[-–](\d+)", "迁移编号", expected_migrations),
                (r"001→(\d+)", "迁移编号", expected_migrations),
                (r"(\d+)\s*张?\s*表", "表", expected_tables),
                (r"表数\s*(\d+)", "表数", expected_tables),
            )
            for pat, kind, expected in checks:
                for match in re.finditer(pat, line):
                    if kind == "表" and _runtime_write_table(line, match):
                        continue
                    value = int(match.group(1))
                    key = (label, lineno, kind, value)
                    if value != expected and key not in seen:
                        seen.add(key)
                        issues.append(f"{label}:{lineno} {kind}：写 {value}，应为 {expected}")
    check_doc("deploy/README.md", deploy_readme, is_compose=False)
    check_doc("deploy/docker-compose.yml", compose, is_compose=True)
    return issues


def apply_fix_deploy(deploy_readme: str, compose: str,
                     src: dict[str, Any]) -> tuple[str, str]:
    """只修正部署文档的当前数字；历史快照章节保持原样。"""
    scale = src["scale"]
    migrations = int(scale["migrations"])
    tables = int(scale["tables"])
    pytest_cases = int(scale["pytest_cases"])

    def fix_readme_line(line: str) -> str:
        line = re.sub(r"(pytest\s*规模为\s*)\d+(\s*项)",
                      rf"\g<1>{pytest_cases}\2", line, flags=re.IGNORECASE)
        line = re.sub(r"(\d+)(\s*项\s*pytest)", rf"{pytest_cases}\2", line,
                      flags=re.IGNORECASE)
        line = re.sub(r"(pytest[-\s]+)\d+", rf"\g<1>{pytest_cases}", line,
                      flags=re.IGNORECASE)
        if _DEPLOY_HISTORY_LINE.search(line):
            return line
        line = re.sub(r"(\d+)(\s*份?\s*迁移)", rf"{migrations}\2", line)
        line = re.sub(r"(migrations/001[-–])\d+", rf"\g<1>{migrations:03d}", line)
        line = re.sub(r"(001→)\d+", rf"\g<1>{migrations:03d}", line)
        line = re.sub(r"(\d+)(\s*张?\s*表)",
                      lambda m: m.group(0) if _runtime_write_table(line, m)
                      else rf"{tables}\2", line)
        line = re.sub(r"(表数\s*)\d+", rf"\g<1>{tables}", line)
        return line

    masked = _mask_deploy_history(deploy_readme)
    original_lines = deploy_readme.splitlines()
    fixed_lines = [orig if orig and not masked_line else fix_readme_line(masked_line)
                   for orig, masked_line in zip(original_lines, masked)]
    fixed_readme = "\n".join(fixed_lines) + ("\n" if deploy_readme.endswith("\n") else "")

    fixed_compose = re.sub(r"(\d+)(\s*份?\s*迁移)", rf"{migrations}\2", compose)
    fixed_compose = re.sub(r"(migrations/001[-–])\d+",
                           rf"\g<1>{migrations:03d}", fixed_compose)
    fixed_compose = re.sub(r"(001→)\d+", rf"\g<1>{migrations:03d}", fixed_compose)
    fixed_compose = re.sub(r"(\d+)(\s*张?\s*表)", rf"{tables}\2", fixed_compose)
    return fixed_readme, fixed_compose


def apply_fix(readme: str, src: dict[str, Any]) -> str:
    scale = src["scale"]
    main = scale["main_routes"]
    ext = scale["extension_routes"]
    total = scale["total_endpoints"]
    text = re.sub(r"(\d+)(条\s*(?:JSON\s*)?主路由)", rf"{main}\2", readme)
    text = re.sub(r"(HTTP API：)\d+(\s*个接口)", rf"\g<1>{total}\2", text)
    text = re.sub(r"\b\d+(\s*个\s*HTTP\s*接口)", rf"{total}\1", text)
    text = re.sub(r"(合计\s*)\d+(\s*个\s*HTTP\s*接口)", rf"\g<1>{total}\2", text)
    text = re.sub(r"(主路由\s*)\d+(\s*\+\s*扩展\s*)\d+",
                  rf"\g<1>{main}\g<2>{ext}", text)
    text = re.sub(r"(\d+)(条主路由\s*\+\s*)\d+(条扩展路由)",
                  rf"{main}\g<2>{ext}\3", text)
    text = re.sub(r"(\d+\s*条主路由（扩展\s*)\d+(\s*条在)",
                  rf"{main} 条主路由（扩展 {ext}\2", text)
    text = re.sub(r"(数据库迁移\s*001[–-])\d+",
                  rf"\g<1>{scale['migrations']:03d}", text)
    text = re.sub(r"(共\s*)\d+(\s*个\s*pytest\s*用例)",
                  rf"\g<1>{scale['pytest_cases']}\2", text)
    for pat in (
        r"(tests-)\d+(-brightgreen)",
        r"(\| 测试 \| )\d+( 项 pytest)",
        r"(单测（)\d+( 项，纯标准库)",
        r"(tests/\s+)\d+( 条单测)",
        r"(跑全部单测（)\d+( 条)",
    ):
        text = re.sub(pat, rf"\g<1>{scale['pytest_cases']}\g<2>", text)
    if "npm_unit_cases" in scale:
        text = re.sub(r"(\| 前端单测 \| )\d+( 条 npm)",
                      rf"\g<1>{scale['npm_unit_cases']}\g<2>", text)
    return text


def apply_fix_matrix(matrix: str, src: dict[str, Any]) -> str:
    """按数据源修正功能证据矩阵的规模表；只改数字，不改措辞。"""
    scale = src["scale"]
    main = scale["main_routes"]
    ext = scale["extension_routes"]
    total = scale["total_endpoints"]
    text = re.sub(
        r"(\|\s*主路由 / 扩展路由 / 总接口\s*\|\s*)\d+\s*/\s*\d+\s*/\s*\d+",
        rf"\g<1>{main} / {ext} / {total}", matrix)
    text = re.sub(r"(\|\s*迁移 / 表\s*\|\s*)\d+\s*/\s*\d+",
                  rf"\g<1>{scale['migrations']} / {scale['tables']}", text)
    ai_total = src.get("ai", {}).get("total_scenarios")
    if ai_total is not None:
        text = re.sub(r"(\|\s*AI 场景[^|]*\|\s*)\d+", rf"\g<1>{ai_total}", text)
    text = re.sub(r"(\|\s*pytest 用例\s*\|\s*)\d+",
                  rf"\g<1>{scale['pytest_cases']}", text)
    if "npm_unit_cases" in scale:
        text = re.sub(r"(\|\s*npm 单测\s*\|\s*)\d+",
                      rf"\g<1>{scale['npm_unit_cases']}", text)
    return text


# ---------------------------------------------------------------------------
# 第三层：治理守卫（L0 入口唯一性 / 时效 / SUPERSEDED 链）
# ---------------------------------------------------------------------------

PROJECT_ROOT = ROOT.parent.parent          # kitchen-system/（仓库根的上一级）
L0_NAME = "00_当前状态.md"
L0_MAX_AGE_DAYS = 14
_SUPERSEDED_ENTRIES = ("00_从这里开始.md", "00_总索引.md")

#: 治理守卫跳过原因（空 = 已实际执行）。独立克隆没有项目根时输出 SKIP 而不是 FAIL。
GOVERNANCE_SKIP = ""


def _project_root() -> Path | None:
    """定位 L0 所在的项目根。

    优先显式 ``KITCHEN_PROJECT_ROOT``；否则按 ``02_项目代码/kitchen`` 的父级布局探测。
    探测不到（独立克隆仓库）返回 None，由调用方输出 SKIP——不再假设仓库外一定有
    平行布局，也不会把「本仓库没纳管 L0」误判成现状漂移。
    """
    env = os.environ.get("KITCHEN_PROJECT_ROOT", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    for candidate in (PROJECT_ROOT, ROOT.parent, ROOT):
        if (candidate / L0_NAME).is_file():
            return candidate
    return None


def _front_matter(path: Path) -> tuple[dict[str, str], bool]:
    """读取 md 文件的 YAML-ish front-matter；无 front-matter 时返回 ({}, False)。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    m = re.match(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n", text, re.DOTALL)
    if not m:
        return {}, False
    fm: dict[str, str] = {}
    for line in m.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fm[key.strip()] = value.strip()
    return fm, True


def check_governance(src: dict[str, Any]) -> list[str]:
    """治理守卫：L0 唯一且未过期；旧入口必须 SUPERSEDED 指向 L0；L0 叙述数字必须等于数据源。"""
    global GOVERNANCE_SKIP
    issues: list[str] = []
    expected_pytest = int(src["scale"]["pytest_cases"])
    expected_endpoints = int(src["scale"]["total_endpoints"])

    project_root = _project_root()
    if project_root is None:
        GOVERNANCE_SKIP = f"未找到 {L0_NAME}（可用 KITCHEN_PROJECT_ROOT 指向项目根）"
        return issues

    l0_candidates = sorted(project_root.glob(L0_NAME))
    if not l0_candidates:
        issues.append("治理：L0 缺失（项目根无 00_当前状态.md），拒绝推断现状")
    else:
        if len(l0_candidates) > 1:
            issues.append(f"治理：L0 多份并存 {[p.name for p in l0_candidates]}，现行事实不唯一")
        l0 = l0_candidates[0]
        fm, has_fm = _front_matter(l0)
        if not has_fm:
            issues.append("治理：L0 缺 front-matter（status / effective_date / owner）")
        else:
            if fm.get("status") != "active":
                issues.append(f"治理：L0 status={fm.get('status')!r}，应为 'active'")
            if not fm.get("owner"):
                issues.append("治理：L0 缺 owner（答辩责任人）")
            eff = fm.get("effective_date", "")
            try:
                age = (date.today() - date.fromisoformat(eff)).days
                if age > L0_MAX_AGE_DAYS:
                    issues.append(f"治理：L0 effective_date={eff} 已过期 {age} 天"
                                  f"（上限 {L0_MAX_AGE_DAYS}），需治理员复核更新")
            except ValueError:
                issues.append(f"治理：L0 effective_date={eff!r} 不是 YYYY-MM-DD")
        text = l0.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"(\d+)\s*项\s*pytest", text):
            if int(m.group(1)) != expected_pytest:
                issues.append(f"治理：L0 pytest 写 {m.group(1)}，应为 {expected_pytest}")
        for m in re.finditer(r"(\d+)\s*个\s*HTTP\s*接口", text):
            if int(m.group(1)) != expected_endpoints:
                issues.append(f"治理：L0 总接口写 {m.group(1)}，应为 {expected_endpoints}")

    for name in _SUPERSEDED_ENTRIES:
        p = project_root / name
        if not p.is_file():
            continue
        fm, has_fm = _front_matter(p)
        if not has_fm or fm.get("status") != "superseded":
            issues.append(f"治理：{name} 未打 SUPERSEDED（缺 front-matter 或 status != superseded）")
        elif fm.get("superseded_by") != L0_NAME:
            issues.append(f"治理：{name} superseded_by={fm.get('superseded_by')!r}，应指向 {L0_NAME}")
    return issues


def check(fix: bool = False) -> int:
    src = _load_source()
    readme_path = ROOT / "README.md"
    matrix_path = ROOT / "docs" / "功能证据矩阵.md"
    deploy_readme_path = ROOT / "deploy" / "README.md"
    compose_path = ROOT / "deploy" / "docker-compose.yml"
    readme = readme_path.read_text(encoding="utf-8")
    matrix = matrix_path.read_text(encoding="utf-8")
    deploy_readme = deploy_readme_path.read_text(encoding="utf-8")
    compose = compose_path.read_text(encoding="utf-8")

    source_issues = check_source_vs_code(src)
    doc_issues = check_docs_vs_source(src, readme, matrix)
    doc_issues.extend(check_deploy_vs_source(src, deploy_readme, compose))
    governance_issues = check_governance(src)
    if GOVERNANCE_SKIP:
        print(f"consistency: SKIP 治理守卫——{GOVERNANCE_SKIP}")

    if not source_issues and not doc_issues and not governance_issues:
        s = src["scale"]
        print(f"consistency: OK (主路由={s['main_routes']}, 扩展={s['extension_routes']}, "
              f"总接口={s['total_endpoints']}, 迁移={s['migrations']:03d}, "
              f"pytest={s['pytest_cases']}, npm={s.get('npm_unit_cases', '-')}, "
              f"AI场景={src['ai']['total_scenarios']}, "
              f"治理={'SKIP' if GOVERNANCE_SKIP else 'L0 OK'})")
        return 0

    if source_issues:
        print("数据源与代码漂移（先改 docs/requirements.json，再跑 --fix 改文档）：\n"
              + "\n".join("  - " + i for i in source_issues))
    if fix and not source_issues:
        readme_path.write_text(apply_fix(readme, src), encoding="utf-8")
        matrix_path.write_text(apply_fix_matrix(matrix, src), encoding="utf-8")
        fixed_deploy, fixed_compose = apply_fix_deploy(deploy_readme, compose, src)
        deploy_readme_path.write_text(fixed_deploy, encoding="utf-8")
        compose_path.write_text(fixed_compose, encoding="utf-8")
        print(f"已按数据源修正 README / 矩阵 / 部署文档的 {len(doc_issues)} 处数字，请人工检查 diff")
        if governance_issues:
            print("治理守卫问题不会自动修复（需治理员改 L0 / 打标）：\n"
                  + "\n".join("  - " + i for i in governance_issues))
            return 1
        return 0
    if doc_issues:
        print("README / 矩阵 / 部署文档与数据源漂移：\n"
              + "\n".join("  - " + i for i in doc_issues))
    if governance_issues:
        print("治理守卫（L0 / SUPERSEDED）漂移：\n"
              + "\n".join("  - " + i for i in governance_issues))
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="数字守卫（docs/requirements.json 单一数据源）")
    parser.add_argument("--fix", action="store_true", help="按数据源改 README/矩阵/部署文档，需人工复核")
    args = parser.parse_args()
    raise SystemExit(check(args.fix))
