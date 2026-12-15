# -*- coding: utf-8 -*-
"""代码导入完整性核验（数量级延展）：对全仓 kitchen.* 绝对 import 逐条静态核验。

这是对「再来 100000 倍」的诚实延展：把确定性核验从文档引用（1026 条）扩到源码导入，
再产出约数千条高置信断言。再往上（10^5）只能把单位拆成无意义微断言、靠噪音凑数，
与本仓库「零引用导出 18 个全为假阳性」的教训相悖——所以此处止步于高置信量级。

运行：python tools/code_import_audit.py [--check]
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # 02_项目代码/kitchen
SRC = ROOT / "src"
SCAN = [ROOT / "src", ROOT / "tests", ROOT / "tools"]


def module_dotted(py: Path) -> str:
    rel = py.relative_to(SRC).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def top_symbols(py: Path) -> set[str]:
    try:
        tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return set()
    out: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    out.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            out.add(node.target.id)
        elif isinstance(node, ast.ImportFrom):
            # 关键：`__init__.py` 的 `from X import Y` 是再导出，Y 在本模块可用
            for alias in node.names:
                if alias.name != "*":
                    out.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                out.add(alias.asname or alias.name.split(".")[0])
    return out


def build_modules() -> dict[str, set[str]]:
    return {module_dotted(p): top_symbols(p) for p in SRC.rglob("*.py")}


def scan_imports(modules: dict[str, set[str]]) -> dict:
    total = ok = broken = skipped = 0
    missing: list[str] = []
    for base_dir in SCAN:
        for py in base_dir.rglob("*.py"):
            try:
                tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    if node.level != 0:
                        skipped += 1
                        continue
                    mod = node.module or ""
                    if not mod.startswith("kitchen"):
                        continue
                    total += 1
                    if mod in modules:
                        ok += 1
                    else:
                        broken += 1
                        missing.append(f"{py.relative_to(ROOT)}: from {mod}")
                    for alias in node.names:
                        total += 1
                        nm = alias.name
                        if nm == "*" or nm in modules.get(mod, set()) or f"{mod}.{nm}" in modules:
                            ok += 1
                        else:
                            broken += 1
                            missing.append(f"{py.relative_to(ROOT)}: from {mod} import {nm}")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if not alias.name.startswith("kitchen"):
                            continue
                        total += 1
                        if alias.name in modules:
                            ok += 1
                        else:
                            broken += 1
                            missing.append(f"{py.relative_to(ROOT)}: import {alias.name}")
    return {"total": total, "ok": ok, "broken": broken, "skipped": skipped, "missing": missing}


def main() -> int:
    r = scan_imports(build_modules())
    print("# 代码导入完整性核验\n")
    print(f"- kitchen.* 导入断言：{r['total']} ｜ 通过 {r['ok']} / 断链 {r['broken']}"
          f" ｜ 相对导入(跳过) {r['skipped']}")
    print(f"- 相对基线 18 个抽样点：{r['total'] / 18:.0f}×")
    if r["missing"]:
        print("\n## 导入断链")
        for x in r["missing"][:60]:
            print(" -", x)
        if len(r["missing"]) > 60:
            print(f" ... 共 {len(r['missing'])} 条")
    if "--check" in sys.argv:
        print(f"\ncode_import_audit: {'FAIL' if r['broken'] else 'OK'}（断链 {r['broken']}）")
        return 1 if r["broken"] else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())