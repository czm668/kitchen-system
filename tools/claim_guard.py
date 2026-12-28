# -*- coding: utf-8 -*-
"""全量宣称守卫（claim guard）：把「文档/代码里说得通」变成「机器逐条互证」。

## 为什么有这个工具（be-delusional 10000x 可辩护性）

既有守卫各管一段：`consistency_check.py` 只守 requirements.json 的规模数字，
`review_lint.py` 只守异常吞没与 AI 字段，pytest 只守运行时行为。但项目里数量最大的一类
宣称——「文档提到的文件存在」「路由表与文档一致」「前端引用的接口/模块存在」
「表结构如基线」「历史修复没被改回去」「没被静默 skip」——此前没有任何机器守卫。
本工具把这些宣称逐条变成可证伪断言（每条 = 一个可单独失败的检测项），
每次 CI 全量重算；任何一条对不上即退出码 1 并给出定位。

## 断言类别（每类逐条计数，重复宣称按「文档位置+内容」分条）

| 类别 | 断言内容 |
|---|---|
| doc.path_ref | 文档中出现的 `path[:line]` 引用：文件存在且行号不越界（未解析项须逐条进白名单） |
| doc.md_link | Markdown 链接目标存在 |
| route.fact | 每条 HTTP 路由：方法合法 / 路径以 `/api/` 开头 / (方法,路径) 唯一 / handler 非空且可解析；总数与 requirements.json 一致 |
| schema.fact | 迁移真跑后的 SQLite 表/列/索引与基线清单逐项一致，表数/迁移数与 requirements.json 一致 |
| web.css_var | `var(--x)` 使用必须命中已定义 token，或显式带 fallback |
| web.api_call | 前端/小程序写死的 `/api/...` 字面量必须命中真实路由模板 |
| web.import | 前端相对/别名 import 必须解析到真实文件 |
| py.import | 内部 Python import 的模块与导入符号必须真实存在（静态 AST，不执行模块） |
| test.baseline | pytest 已收集用例 ID 与基线清单逐条一致（防删测/改名洗绿） |
| history.fix_lock | 历史修复提交各有一条源码不变量锁定（改回旧实现即红） |
| skip.whitelist | tests/ 的每个 skip 站点必须在带理由白名单内，白名单不许有失效项 |
| miniapp.page | app.json 登记的每个页面四件套（js/json/wxml/wxss）齐全 |
| doc.exception | 文档引用的白名单例外条目必须真实命中且写明理由（不许过期/凑数） |
| meta.declared | 守卫自身口径也回到唯一数字源 requirements.json：`guards.*` 各项与实测总数/历史锁/skip 白名单一致，L0 引用的断言数等于声明值 |

## 用法

    python tools/claim_guard.py                 # 全量校验，失败退出 1
    python tools/claim_guard.py --json out.json # 另存本轮摘要报告
    python tools/claim_guard.py --self-test     # 反向验证：注入 ≥50 个错误必须全部被抓
    python tools/claim_guard.py --update-test-baseline   # 显式更新用例基线清单
    python tools/claim_guard.py --update-schema-baseline # 显式更新表结构基线清单

数据文件在 `docs/claim_guard/`：exceptions.json / schema_baseline.json / test_baseline.json /
history_locks.json / skip_whitelist.json。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

# 与 tools/migrate.py 同目录：作为脚本运行时 sys.path[0] 就是 tools/；
# 被 `from tools import claim_guard` 导入时补一次路径，保证可拿到迁移翻译器。
_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))
import migrate as _migrate  # noqa: E402

ROOT = _TOOLS_DIR.parent          # 本仓库根（独立克隆时为 kitchen 代码仓）
L0_NAME = "00_当前状态.md"


def _project_root() -> Path:
    """定位项目根：可显式给 KITCHEN_PROJECT_ROOT，否则按父级布局探测。

    独立克隆下仓库根之外没有 ``02_项目代码/kitchen`` 布局，此时必须退回仓库根，
    否则 ``PROJECT`` 会退化成 ``/``，rglob 扫到 /proc 直接 PermissionError。
    """
    env = os.environ.get("KITCHEN_PROJECT_ROOT", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    candidate = ROOT.parent.parent
    if (candidate / "02_项目代码").is_dir() or (candidate / L0_NAME).is_file():
        return candidate
    return ROOT


PROJECT = _project_root()          # kitchen-system（项目根；独立克隆时 = ROOT）

DATA_DIR = Path("docs") / "claim_guard"
MIN_TOTAL_CLAIMS = 10000

#: 扫描文档/索引时跳过的目录片段（归档、依赖、工具私有目录、运行期产物）
_SKIP_PARTS = {
    ".git", "node_modules", ".local", ".workbuddy", ".codeartsdoer", ".pytest_cache",
    "dist", "var", "99_归档", "硬件文档", "datasets", "runs", "backups", "vendor",
    "__pycache__",
}

_EXTS = r"jsonl|json|py|md|ts|tsx|js|vue|sql|yml|yaml|ino|cpp|h|c|txt|sh|ps1|bat|css|html|toml|log"
_REF_PAT = re.compile(
    r"(?<![\w./\\-])((?:[\w.\-\u4e00-\u9fff]+/)*[\w.\-\u4e00-\u9fff]+\.(?:"
    + _EXTS + r"))(?::(\d+))?(?![\w])"
)
_MD_LINK_PAT = re.compile(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_API_LITERAL_PAT = re.compile(r"""(['"`])(/api/[^'"`\s]*)\1""")
_TEMPLATE_EXPR = re.compile(r"\$\{[^}]*\}")
_ROUTE_PARAM = re.compile(r"\{[^/{}]+\}")


@dataclass
class Layout:
    """项目布局：proj=kitchen-system，kitchen=02_项目代码/kitchen。"""

    proj: Path
    kitchen: Path

    @property
    def independent(self) -> bool:
        """独立克隆：项目根就是本仓库（没有 02_项目代码/kitchen 的父级布局）。"""
        return self.proj == self.kitchen

    @classmethod
    def current(cls) -> "Layout":
        return cls(proj=PROJECT, kitchen=ROOT)


@dataclass
class Report:
    """一轮校验的计数与失败明细。每条 claim / 每条 failure 都带类别。"""

    counts: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    failures: list[str] = field(default_factory=list)
    notes: dict[str, Any] = field(default_factory=dict)

    def claim(self, category: str, n: int = 1) -> None:
        self.counts[category] += n

    def fail(self, category: str, message: str) -> None:
        self.failures.append(f"[{category}] {message}")

    @property
    def total(self) -> int:
        return sum(self.counts.values())


# ------------------------------------------------------------------ 通用工具


def _rel(path: Path, base: Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.as_posix()


def _is_skipped(path: Path, base: Path) -> bool:
    try:
        parts = path.relative_to(base).parts
    except ValueError:
        return True
    return any(part in _SKIP_PARTS for part in parts)


def _load_json(path: Path) -> Any:
    if not path.exists():
        raise FileNotFoundError(f"缺少数据文件：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _dump_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )


def _iter_docs(layout: Layout) -> list[Path]:
    docs = []
    for path in layout.proj.rglob("*.md"):
        if _is_skipped(path, layout.proj):
            continue
        docs.append(path)
    return sorted(docs)


def _build_index(layout: Layout) -> dict[str, list[Path]]:
    """后缀索引：把项目文件按「路径尾部片段」登记，用于文档简写路径解析。"""
    index: dict[str, list[Path]] = defaultdict(list)
    for path in layout.proj.rglob("*"):
        if not path.is_file() or _is_skipped(path, layout.proj):
            continue
        for base in (layout.proj, layout.kitchen):
            try:
                rel = path.relative_to(base).as_posix()
            except ValueError:
                continue
            parts = rel.split("/")
            for i in range(len(parts)):
                suffix = "/".join(parts[i:])
                if path not in index[suffix]:
                    index[suffix].append(path)
    return index


def _resolve_ref(layout: Layout, doc: Path, ref: str,
                 index: dict[str, list[Path]]) -> list[Path]:
    """按「文档同目录 → kitchen 根 → 项目根 → 后缀索引」解析引用。"""
    found: list[Path] = []
    for base in (doc.parent, layout.kitchen, layout.proj):
        cand = base / ref
        if cand.is_file() and not _is_skipped(cand, layout.proj):
            found.append(cand)
    parts = ref.split("/")
    for i in range(len(parts)):
        suffix = "/".join(parts[i:])
        if suffix in index:
            for cand in index[suffix]:
                if cand.is_file() and cand not in found:
                    found.append(cand)
    return found


def _line_count(path: Path) -> int:
    try:
        return path.read_bytes().count(b"\n") + 1
    except OSError:
        return 0


# ------------------------------------------------------- 1. 文档路径引用


def check_doc_paths(layout: Layout, rep: Report, index: dict[str, list[Path]] | None = None,
                    exceptions: dict[str, Any] | None = None) -> None:
    index = _build_index(layout) if index is None else index
    rules = (exceptions or _load_json(layout.kitchen / DATA_DIR / "exceptions.json"))["doc_ref"]
    compiled = [(r, re.compile(r["ref"]), re.compile(r["doc"]) if r.get("doc") else None, 0)
                for r in rules]
    for doc in _iter_docs(layout):
        doc_rel = _rel(doc, layout.proj)
        text = doc.read_text(encoding="utf-8", errors="ignore")
        for m in _REF_PAT.finditer(text):
            ref, line_s = m.group(1), m.group(2)
            line = int(line_s) if line_s else None
            targets = _resolve_ref(layout, doc, ref, index)
            if targets:
                if line is None:
                    rep.claim("doc.path_ref")
                    continue
                if any(_line_count(t) >= line for t in targets):
                    rep.claim("doc.path_ref")
                    continue
                rep.fail("doc.path_ref",
                         f"{doc_rel} 引用 {ref}:{line} 行号越界（最长 {max(_line_count(t) for t in targets)} 行）")
                continue
            # 未解析：必须命中一条带理由的例外规则（按出现次数逐条计）
            matched = None
            for idx, (rule, ref_re, doc_re, hits) in enumerate(compiled):
                if ref_re.search(ref) and (doc_re is None or doc_re.search(doc_rel)):
                    matched = idx
                    compiled[idx] = (rule, ref_re, doc_re, hits + 1)
                    break
            if matched is None:
                if layout.independent:
                    # 独立克隆里项目级文件（L0 / 03_设计文档 / 本机未入库的 secrets.h 等）
                    # 天然不可解析；没有项目根就无法区分「外部文件」与「笔误」，
                    # 记 SKIP 而不是伪造 PASS 或误报失败。
                    key = "doc_path_ref_external_skipped"
                    rep.notes[key] = rep.notes.get(key, 0) + 1
                else:
                    rep.fail("doc.path_ref", f"{doc_rel} 引用不存在的路径 {ref}"
                                            + (f":{line}" if line else ""))
            else:
                rep.notes.setdefault("doc_exception_hits", 0)
                rep.notes["doc_exception_hits"] += 1
    # 过期例外（命中 0 次）也算失败：白名单不许留僵尸规则。
    # 独立克隆只扫描本仓文档，项目级/归档文档里的旧路径不会出现，规则天然零命中，
    # 因此这里只记 SKIP，避免把「缺项目根」误判成「凑数规则」。
    stale = [rule for rule, _ref_re, _doc_re, hits in compiled if hits == 0]
    if stale and layout.independent:
        rep.notes["doc_exception_unmatched_skipped"] = len(stale)
    else:
        for rule in stale:
            rep.fail("doc.exception",
                     f"例外规则未命中任何宣称（过期/凑数）：{rule.get('ref')}（{rule.get('reason', '')}）")
    rep.claim("doc.exception", len(compiled))


# ------------------------------------------------------- 2. Markdown 链接


def check_doc_links(layout: Layout, rep: Report) -> None:
    for doc in _iter_docs(layout):
        text = doc.read_text(encoding="utf-8", errors="ignore")
        for m in _MD_LINK_PAT.finditer(text):
            target = m.group(1).strip()
            if not target or target.startswith(("http://", "https://", "mailto:", "#", "tel:")):
                continue
            clean = target.split("#", 1)[0].split("?", 1)[0]
            if not clean:
                continue
            cand = (doc.parent / clean)
            if cand.exists():
                rep.claim("doc.md_link")
            else:
                rep.fail("doc.md_link", f"{_rel(doc, layout.proj)} 链接目标不存在：{target}")


# ------------------------------------------------------------------ 3. 路由


def _extract_calls(text: str, marker: str) -> list[str]:
    """抽取 `marker(` 开始、括号配平的实参文本（支持字符串内的括号）。"""
    out = []
    start = 0
    while True:
        i = text.find(marker, start)
        if i < 0:
            break
        j = i + len(marker)
        depth = 1
        quote = ""
        escaped = False
        while j < len(text) and depth > 0:
            ch = text[j]
            if quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = ""
            elif ch in "\"'":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            j += 1
        out.append(text[i + len(marker): j - 1])
        start = j
    return out


def _split_top_args(args: str) -> list[str]:
    parts, buf, depth, quote, escaped = [], [], 0, "", False
    for ch in args:
        if quote:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch in "([{":
            depth += 1
            buf.append(ch)
        elif ch in ")]}":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        parts.append("".join(buf).strip())
    return parts


def _parse_routes(layout: Layout) -> dict[str, list[dict[str, str]]]:
    api_dir = layout.kitchen / "src" / "kitchen" / "api"
    routes_text = (api_dir / "routes.py").read_text(encoding="utf-8")
    result: dict[str, list[dict[str, str]]] = {"methods": [], "main": [], "ext": []}
    for args in _extract_calls(routes_text, "self.add("):
        parts = _split_top_args(args)
        if len(parts) < 3:
            continue
        method = parts[0].strip().strip('"\'')
        path = parts[1].strip().strip('"\'')
        handler = parts[2].strip()
        result["main"].append({"method": method, "path": path, "handler": handler})
    for name in ("guest_api", "finance_api", "compliance_api", "ai_api"):
        text = (api_dir / f"{name}.py").read_text(encoding="utf-8")
        for args in _extract_calls(text, "router.add("):
            parts = _split_top_args(args)
            if len(parts) < 3:
                continue
            result["ext"].append({
                "module": name,
                "method": parts[0].strip().strip('"\''),
                "path": parts[1].strip().strip('"'),
                "handler": parts[2].strip(),
            })
    return result


def check_routes(layout: Layout, rep: Report) -> set[str]:
    parsed = _parse_routes(layout)
    routes_text = (layout.kitchen / "src" / "kitchen" / "api" / "routes.py").read_text(
        encoding="utf-8")
    defined = set(re.findall(r"^\s+def (_\w+)\(", routes_text, flags=re.M))
    methods_ok = {"GET", "POST", "PUT", "DELETE", "PATCH"}
    seen: set[tuple[str, str]] = set()
    templates: set[str] = set()
    for group in ("main", "ext"):
        for r in parsed[group]:
            method, path, handler = r["method"], r["path"], r["handler"]
            rep.claim("route.fact") if method in methods_ok else rep.fail(
                "route.fact", f"路由方法非法：{method} {path}")
            rep.claim("route.fact") if path.startswith("/api/") else rep.fail(
                "route.fact", f"路由路径未以 /api/ 开头：{path}")
            key = (method, _ROUTE_PARAM.sub("{}", path))
            if key in seen:
                rep.fail("route.fact", f"路由重复注册：{method} {path}")
            else:
                rep.claim("route.fact")
                seen.add(key)
            if key not in seen:
                seen.add(key)
            if handler:
                rep.claim("route.fact")
            else:
                rep.fail("route.fact", f"路由缺 handler：{method} {path}")
            m = re.fullmatch(r"self\.(_\w+)", handler)
            if group == "main" and m:
                if m.group(1) in defined:
                    rep.claim("route.fact")
                else:
                    rep.fail("route.fact", f"路由 handler 未定义：{method} {path} -> {handler}")
            templates.add(_ROUTE_PARAM.sub("*", path).rstrip("/"))
    # 总数与 requirements.json 一致（唯一数据源的规模口径）
    req = _load_json(layout.kitchen / "docs" / "requirements.json")["scale"]
    actual = {
        "main_routes": len(parsed["main"]),
        "extension_routes": len(parsed["ext"]),
        "total_endpoints": len(parsed["main"]) + len(parsed["ext"]),
    }
    for k, v in actual.items():
        if v == req[k]:
            rep.claim("route.fact")
        else:
            rep.fail("route.fact", f"路由数 {k}={v} 与 requirements.json {req[k]} 不一致")
    return templates


# --------------------------------------------------------------- 4. 表结构


def _build_schema(layout: Layout) -> dict[str, Any]:
    conn = sqlite3.connect(":memory:")
    try:
        for item in _migrate.migration_files(layout.kitchen / "migrations"):
            for stmt in item.statements:
                for tr in _migrate.to_sqlite(stmt):
                    if tr.kind == "mysql_only":
                        continue
                    try:
                        conn.execute(tr.sql)
                    except sqlite3.OperationalError as exc:
                        msg = str(exc).lower()
                        if "already exists" in msg or "duplicate column name" in msg:
                            continue
                        raise
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        indexes = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")]
        cols: dict[str, list[list[str]]] = {}
        for t in sorted(tables):
            cols[t] = [[row[1], (row[2] or "").upper()]
                       for row in conn.execute(f'PRAGMA table_info("{t}")')]
        return {"tables": {t: cols[t] for t in sorted(tables)},
                "indexes": sorted(indexes),
                "migrations": len(_migrate.migration_files(layout.kitchen / "migrations"))}
    finally:
        conn.close()


def check_schema(layout: Layout, rep: Report, schema: dict[str, Any] | None = None) -> None:
    live = _build_schema(layout) if schema is None else schema
    base = _load_json(layout.kitchen / DATA_DIR / "schema_baseline.json")
    for table, cols in base["tables"].items():
        if table in live["tables"]:
            rep.claim("schema.fact")
        else:
            rep.fail("schema.fact", f"迁移后缺表：{table}")
            continue
        live_cols = dict(tuple(c) for c in live["tables"][table])
        for name, ctype in cols:
            got = live_cols.get(name)
            if got is None:
                rep.fail("schema.fact", f"表 {table} 缺列 {name}")
            elif ctype and got != ctype:
                rep.fail("schema.fact", f"表 {table}.{name} 类型 {got} ≠ 基线 {ctype}")
            else:
                rep.claim("schema.fact")
        for extra in set(live_cols) - {c[0] for c in cols}:
            rep.fail("schema.fact", f"表 {table} 出现基线外新列 {extra}（需显式更新基线）")
    for extra in set(live["tables"]) - set(base["tables"]):
        rep.fail("schema.fact", f"出现基线外新表：{extra}")
    live_idx = set(live["indexes"])
    for idx in base["indexes"]:
        if idx in live_idx:
            rep.claim("schema.fact")
        else:
            rep.fail("schema.fact", f"缺索引：{idx}")
    for extra in live_idx - set(base["indexes"]):
        rep.fail("schema.fact", f"出现基线外新索引：{extra}")
    req = _load_json(layout.kitchen / "docs" / "requirements.json")["scale"]
    if len(live["tables"]) == req["tables"]:
        rep.claim("schema.fact")
    else:
        rep.fail("schema.fact", f"表数 {len(live['tables'])} ≠ requirements {req['tables']}")
    if live["migrations"] == req["migrations"]:
        rep.claim("schema.fact")
    else:
        rep.fail("schema.fact", f"迁移数 {live['migrations']} ≠ requirements {req['migrations']}")


# ------------------------------------------------------------ 5. 前端 CSS 变量


def check_css_vars(layout: Layout, rep: Report) -> None:
    src_root = layout.kitchen / "web" / "src"
    files = [p for p in src_root.rglob("*")
             if p.suffix in {".css", ".vue", ".js", ".ts"} and p.is_file()]
    defs: set[str] = set()
    contents: dict[Path, str] = {}
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        contents[path] = text
        defs.update(re.findall(r"(--[A-Za-z0-9_-]+)\s*:", text))
    use_pat = re.compile(r"var\(\s*(--[A-Za-z0-9_-]+)\s*(,|\))")
    for path, text in contents.items():
        rel = _rel(path, layout.kitchen)
        for m in use_pat.finditer(text):
            token, sep = m.group(1), m.group(2)
            if token in defs or sep == ",":
                rep.claim("web.css_var")
            else:
                rep.fail("web.css_var", f"{rel} 使用了未定义 token 且无 fallback：{token}")


# ------------------------------------------------ 6. 前端/小程序 API 调用


def _server_extra_templates(layout: Layout) -> set[str]:
    """server.py 的两处绕过 JSON Router 的端点：_BINARY_ENDPOINTS + /api/stream/ticket。

    它们不在 routes.py 的 123 口径内（口径是主线 72 + 扩展 51），但确实是活接口，
    前端/小程序调用它们不算错，所以只并入 web.api_call 的模板库，不计入 route.fact。
    """
    path = layout.kitchen / "src" / "kitchen" / "api" / "server.py"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    extra: set[str] = set()
    block = re.search(r"_BINARY_ENDPOINTS\b.*?=\s*\{(.*?)\n\}", text, re.S)
    if block:
        for m in re.finditer(r'\(\s*"[A-Z]+"\s*,\s*"(/api/[^"]+)"\s*\)', block.group(1)):
            extra.add(_ROUTE_PARAM.sub("*", m.group(1)).rstrip("/"))
    for m in re.finditer(r'parsed\.path\s*(?:==|in)\s*[\{\(]?\s*"(/api/[^"]+)"', text):
        extra.add(_ROUTE_PARAM.sub("*", m.group(1)).rstrip("/"))
    for literal in ("/api/stream/ticket",):
        if f'"{literal}"' in text:
            extra.add(literal)
    return extra


def _match_route(norm_call: str, templates: set[str], *, prefix: bool = False) -> bool:
    base = norm_call.strip("/")
    if prefix:
        base = base.rstrip("/")
    call_segs = base.split("/")
    for tpl in templates:
        tpl_segs = tpl.strip("/").split("/")
        if prefix:
            if len(call_segs) <= len(tpl_segs) and all(
                    a == b or a == "*" for a, b in zip(call_segs, tpl_segs)):
                return True
            continue
        if len(call_segs) != len(tpl_segs):
            continue
        if all(a == b or a == "*" for a, b in zip(call_segs, tpl_segs)):
            return True
    return False


def check_web_api_calls(layout: Layout, rep: Report, templates: set[str]) -> None:
    roots = [layout.kitchen / "web" / "src", layout.kitchen / "miniapp"]
    files = []
    for root in roots:
        if root.is_dir():
            files += [p for p in root.rglob("*")
                      if p.suffix in {".js", ".vue", ".ts"} and p.is_file()]
    for path in files:
        rel = _rel(path, layout.kitchen)
        text = path.read_text(encoding="utf-8", errors="ignore")
        for m in _API_LITERAL_PAT.finditer(text):
            raw = m.group(2)
            # 末尾是 '/' 且后面紧跟字符串拼接（如 '/api/x/' + id + '/y'）→ 按前缀宣称校验
            tail = text[m.end(): m.end() + 12].lstrip()
            is_concat_prefix = raw.endswith("/") and tail.startswith(("+", ")"))
            call = raw.split("?", 1)[0].split("#", 1)[0]
            call = _TEMPLATE_EXPR.sub("*", call)
            call = re.sub(r"/{2,}", "/", call).rstrip("/") or "/"
            if is_concat_prefix:
                call += "/"
            if _match_route(call, templates, prefix=is_concat_prefix):
                rep.claim("web.api_call")
            else:
                rep.fail("web.api_call", f"{rel} 调用了不存在的接口字面量：{raw}")


# ----------------------------------------------------------- 7. 前端 import


def _resolve_web_import(layout: Layout, src_file: Path, spec: str) -> bool:
    clean = spec.split("?", 1)[0]
    if clean.startswith("@/"):
        base = layout.kitchen / "web" / "src" / clean[2:]
    elif clean.startswith("."):
        base = (src_file.parent / clean)
    else:
        return False  # 第三方/裸模块不计入
    cands = [base]
    for ext in (".js", ".ts", ".vue", ".css", ".json"):
        cands.append(base.with_name(base.name + ext))
    cands += [base / "index.js", base / "index.ts"]
    return any(c.exists() and c.is_file() for c in cands)


def check_web_imports(layout: Layout, rep: Report) -> None:
    src_root = layout.kitchen / "web" / "src"
    pat = re.compile(r"""(?:from\s*|import\s*\(\s*|import\s+)['"]([^'"]+)['"]""")
    for path in src_root.rglob("*"):
        if path.suffix not in {".js", ".vue", ".ts"} or not path.is_file():
            continue
        rel = _rel(path, layout.kitchen)
        text = path.read_text(encoding="utf-8", errors="ignore")
        for m in pat.finditer(text):
            spec = m.group(1)
            if not (spec.startswith(".") or spec.startswith("@/")):
                continue
            if _resolve_web_import(layout, path, spec):
                rep.claim("web.import")
            else:
                rep.fail("web.import", f"{rel} import 无法解析：{spec}")


# --------------------------------------------------------- 8. Python 内部 import

_SYMBOL_CACHE: dict[str, set[str]] = {}


def _module_names(path: Path) -> set[str]:
    key = str(path)
    if key in _SYMBOL_CACHE:
        return _SYMBOL_CACHE[key]
    names: set[str] = set()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        _SYMBOL_CACHE[key] = names
        return names
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    continue
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                for n in ast.walk(tgt):
                    if isinstance(n, ast.Name):
                        names.add(n.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    _SYMBOL_CACHE[key] = names
    return names


def _module_file(layout: Layout, parts: list[str]) -> Path | None:
    if not parts:
        return None
    top = parts[0]
    if top == "kitchen":
        base = layout.kitchen / "src" / "kitchen"
        rest = parts[1:]
    elif top == "tools":
        base = layout.kitchen / "tools"
        rest = parts[1:]
    elif len(parts) == 1 and (layout.kitchen / "tests" / f"{top}.py").is_file():
        return layout.kitchen / "tests" / f"{top}.py"
    else:
        return None
    if not rest:
        init = base / "__init__.py"
        return init if init.is_file() else base
    target = base.joinpath(*rest)
    if target.with_suffix(".py").is_file():
        return target.with_suffix(".py")
    if (target / "__init__.py").is_file():
        return target / "__init__.py"
    return None


def _is_internal(parts: list[str], layout: Layout) -> bool:
    if not parts:
        return False
    return parts[0] in {"kitchen", "tools"} or (
        len(parts) == 1 and (layout.kitchen / "tests" / f"{parts[0]}.py").is_file()
    )


def _current_module_parts(layout: Layout, path: Path) -> list[str] | None:
    for base, prefix in ((layout.kitchen / "src", []), (layout.kitchen, [])):
        try:
            rel = path.relative_to(base)
        except ValueError:
            continue
        if rel.parts[0] == "kitchen":
            parts = list(rel.with_suffix("").parts)
        elif rel.parts[0] in {"tools", "tests"}:
            parts = [rel.parts[0]] + list(rel.with_suffix("").parts[1:])
        else:
            continue
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        return parts
    return None


def check_py_imports(layout: Layout, rep: Report) -> None:
    py_files = []
    for d in ("src", "tools", "tests"):
        root = layout.kitchen / d
        if root.is_dir():
            py_files += [p for p in root.rglob("*.py") if p.is_file()]
    for path in py_files:
        rel = _rel(path, layout.kitchen)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError) as exc:
            rep.fail("py.import", f"{rel} 无法解析 AST：{exc}")
            continue
        mod_parts = _current_module_parts(layout, path) or []
        is_pkg = path.name == "__init__.py"
        pkg_parts = mod_parts if is_pkg else mod_parts[:-1]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if not _is_internal(parts, layout):
                        continue
                    target = _module_file(layout, parts)
                    if target is not None:
                        rep.claim("py.import")
                    else:
                        rep.fail("py.import", f"{rel}:{node.lineno} import 模块不存在：{alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    level = node.level
                    base_pkg = list(pkg_parts)
                    if level > 1:
                        base_pkg = base_pkg[:max(0, len(base_pkg) - (level - 1))]
                    mod = node.module or ""
                    parts = base_pkg + ([p for p in mod.split(".") if p] if mod else [])
                    internal = True
                else:
                    parts = (node.module or "").split(".")
                    internal = _is_internal(parts, layout)
                if not internal:
                    continue
                target = _module_file(layout, parts)
                if target is None:
                    rep.fail("py.import",
                             f"{rel}:{node.lineno} from-import 模块不存在：{node.module}")
                    continue
                rep.claim("py.import")
                names = _module_names(target) if target.suffix == ".py" else set()
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub = _module_file(layout, parts + [alias.name])
                    if alias.name in names or sub is not None:
                        rep.claim("py.import")
                    else:
                        rep.fail("py.import",
                                 f"{rel}:{node.lineno} 符号不存在：{'.'.join(parts)}.{alias.name}")


# ------------------------------------------------------------ 9. 用例基线锁定


def collect_test_ids(layout: Layout) -> list[str]:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-o", "addopts=", "-q", "--collect-only", "tests/"],
        cwd=layout.kitchen, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"pytest collect 失败（{proc.returncode}）：{proc.stdout[-400:]}")
    ids = []
    for line in (proc.stdout or "").splitlines():
        s = line.strip()
        if "::" in s and not s.startswith(("=", "-", "SKIPPED")):
            ids.append(s)
    return ids


def compare_test_baseline(collected: Iterable[str], baseline: list[str],
                          rep: Report, require_exact: bool = True) -> None:
    collected_set = set(collected)
    base_set = set(baseline)
    for tid in baseline:
        if tid in collected_set:
            rep.claim("test.baseline")
        else:
            rep.fail("test.baseline", f"基线用例消失（被删/改名）：{tid}")
    for tid in sorted(collected_set - base_set):
        rep.fail("test.baseline", f"出现基线外新用例（须显式更新基线+口径）：{tid}")
    if require_exact and len(collected) != len(set(collected)):
        rep.fail("test.baseline", "用例 ID 出现重复")


def check_test_baseline(layout: Layout, rep: Report,
                        collected: list[str] | None = None) -> None:
    baseline = _load_json(layout.kitchen / DATA_DIR / "test_baseline.json")
    ids = collect_test_ids(layout) if collected is None else collected
    compare_test_baseline(ids, baseline["ids"], rep)
    if len(ids) != baseline["collected"]:
        if not rep.failures:
            rep.fail("test.baseline", f"收集数 {len(ids)} ≠ 基线 {baseline['collected']}")


# ---------------------------------------------------- 10. 历史修复不变量锁


def check_history_locks(layout: Layout, rep: Report) -> None:
    data = _load_json(layout.kitchen / DATA_DIR / "history_locks.json")
    retired = 0
    for lock in data["locks"]:
        path = layout.kitchen / lock["file"]
        if lock.get("status") == "retired":
            # 载体文档在后续文档收口里删除：锁只验证「载体确实已下线 + 写明原因」，
            # 不计入断言数，避免用空断言凑数（诚实下限，见报告说明）。
            if not lock.get("note"):
                rep.fail("history.fix_lock", f"{lock['sha']} retired 锁缺说明")
            elif path.exists():
                rep.fail("history.fix_lock",
                         f"{lock['sha']} 标 retired 但文件又出现了：{lock['file']}")
            else:
                retired += 1
            continue
        if not path.is_file():
            rep.fail("history.fix_lock",
                     f"{lock['sha']} 锁定文件不存在：{lock['file']}")
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        ok = True
        details = []
        if "must_contain" in lock:
            if lock["must_contain"] not in text:
                ok = False
                details.append(f"缺少 {lock['must_contain']!r}")
        if "must_not_contain" in lock:
            if lock["must_not_contain"] in text:
                ok = False
                details.append(f"仍含有被修掉的 {lock['must_not_contain']!r}")
        if "must_contain" not in lock and "must_not_contain" not in lock:
            ok = False
            details.append("锁未声明 must_contain / must_not_contain")
        if ok:
            rep.claim("history.fix_lock")
        else:
            rep.fail("history.fix_lock",
                     f"{lock['sha']}（{lock['subject']}）{lock['file']} {'；'.join(details)}")
    rep.notes["history_retired"] = retired


# ------------------------------------------------------ 11. skip 白名单


def _skip_reason_text(node: ast.Call) -> str:
    """从 pytest.skip(...) / pytest.mark.skipif(..., reason=...) 提取原因文本。"""
    for kw in node.keywords:
        if kw.arg == "reason" and isinstance(kw.value, ast.Constant):
            return str(kw.value.value)
    if node.args:
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
        if isinstance(first, ast.JoinedStr):
            return "".join(v.value for v in first.values
                           if isinstance(v, ast.Constant) and isinstance(v.value, str))
    return ""


def iter_skip_sites(layout: Layout) -> list[dict[str, Any]]:
    sites = []
    tests_root = layout.kitchen / "tests"
    for path in tests_root.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            kind = None
            if isinstance(fn, ast.Attribute):
                chain = []
                cur: ast.expr = fn
                while isinstance(cur, ast.Attribute):
                    chain.append(cur.attr)
                    cur = cur.value
                if isinstance(cur, ast.Name):
                    chain.append(cur.id)
                chain = list(reversed(chain))
                if chain == ["pytest", "skip"]:
                    kind = "skip"
                elif chain[:2] == ["pytest", "mark"] and chain[-1] in {"skip", "skipif"}:
                    kind = "mark"
                elif chain[:2] == ["pytest", "mark"] and chain[-1] == "param":
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Call):
                            sfn = sub.func
                            if isinstance(sfn, ast.Attribute) and sfn.attr in {"skip", "skipif"}:
                                kind = "mark"
            elif isinstance(fn, ast.Name) and fn.id == "skip":
                kind = "skip"
            if kind is None:
                continue
            sites.append({
                "file": _rel(path, layout.kitchen),
                "line": node.lineno,
                "kind": kind,
                "reason": _skip_reason_text(node),
            })
    # 同一行只算一个站点（避免嵌套参数重复）
    uniq: dict[tuple[str, int, str], dict[str, Any]] = {}
    for s in sites:
        uniq[(s["file"], s["line"], s["reason"])] = s
    return sorted(uniq.values(), key=lambda x: (x["file"], x["line"]))


def check_skip_whitelist(layout: Layout, rep: Report) -> None:
    wl = _load_json(layout.kitchen / DATA_DIR / "skip_whitelist.json")
    entries = wl["sites"]
    used = [0] * len(entries)
    sites = iter_skip_sites(layout)
    for site in sites:
        hit = None
        for idx, entry in enumerate(entries):
            if entry["file"] == site["file"] and entry["reason_contains"] in site["reason"]:
                hit = idx
                break
        if hit is None:
            rep.fail("skip.whitelist",
                     f"{site['file']}:{site['line']} skip 站点未列入白名单：{site['reason']}")
        else:
            used[hit] += 1
            rep.claim("skip.whitelist")
    for idx, entry in enumerate(entries):
        if used[idx] == 0:
            rep.fail("skip.whitelist",
                     f"白名单条目未命中任何 skip 站点（过期/凑数）："
                     f"{entry['file']} :: {entry['reason_contains']}")
        if (entry.get("category") not in {"asset-absent", "platform", "design-scope"}
                or not entry.get("rationale")):
            rep.fail("skip.whitelist", f"白名单条目缺类别/理由：{entry.get('file')}")
    rep.notes["skip_sites"] = len(sites)
    rep.notes["skip_runtime_baseline"] = wl.get("runtime_baseline_skipped")


# ---------------------------------------------------------- 12. 小程序页面


def check_miniapp_pages(layout: Layout, rep: Report) -> None:
    app_json = layout.kitchen / "miniapp" / "app.json"
    if not app_json.is_file():
        rep.fail("miniapp.page", "缺少 miniapp/app.json")
        return
    pages = json.loads(app_json.read_text(encoding="utf-8")).get("pages", [])
    for page in pages:
        base = layout.kitchen / "miniapp" / page
        for ext in (".js", ".json", ".wxml", ".wxss"):
            if base.with_suffix(ext).is_file():
                rep.claim("miniapp.page")
            else:
                rep.fail("miniapp.page", f"页面缺文件：{page}{ext}")


# ---------------------------------------------------- 13. 守卫口径自洽（meta）


def check_meta_declared(layout: Layout, rep: Report,
                        expected_total: int | None = None) -> None:
    """守卫自身的数字口径也必须来自唯一数字源 docs/requirements.json。

    `expected_total` 非 None 时（仅全量运行）校验 `guards.claim_guard_claims`
    等于本轮实际断言总数（含本类）；子集运行（--categories）不做总数比对。
    """
    req_path = layout.kitchen / "docs" / "requirements.json"
    guards = (_load_json(req_path).get("guards") or {}) if req_path.is_file() else {}
    if not isinstance(guards, dict):
        guards = {}

    def _need(key: str) -> int | None:
        val = guards.get(key)
        if not isinstance(val, int) or isinstance(val, bool):
            rep.fail("meta.declared", f"requirements.json guards.{key} 缺失或非整数：{val!r}")
            return None
        return val

    # 1) 目标下限
    min_target = _need("claim_guard_min_target")
    if min_target is not None:
        if min_target != MIN_TOTAL_CLAIMS:
            rep.fail("meta.declared",
                     f"guards.claim_guard_min_target={min_target} ≠ MIN_TOTAL_CLAIMS={MIN_TOTAL_CLAIMS}")
        else:
            rep.claim("meta.declared")

    # 2-4) 历史修复锁口径 = history_locks.json 实算
    hist = _load_json(layout.kitchen / DATA_DIR / "history_locks.json")
    locks = hist.get("locks", [])
    counts = hist.get("counts") or {}
    active = sum(1 for lock in locks if lock.get("status") != "retired")
    retired = sum(1 for lock in locks if lock.get("status") == "retired")
    fix_count = counts.get("fix_commits")
    for key, actual in (("claim_guard_history_fix_commits", fix_count),
                        ("claim_guard_history_active_locks", active),
                        ("claim_guard_history_retired", retired)):
        val = _need(key)
        if val is not None:
            if actual is None or val != actual:
                rep.fail("meta.declared", f"guards.{key}={val}，history_locks.json 实算 {actual}")
            else:
                rep.claim("meta.declared")

    # 5-6) skip 白名单口径 = skip_whitelist.json 实算
    sk = _load_json(layout.kitchen / DATA_DIR / "skip_whitelist.json")
    sites = sk.get("sites", [])
    for key, actual in (("claim_guard_skip_whitelist_sites", len(sites)),
                        ("claim_guard_skip_runtime_baseline", sk.get("runtime_baseline_skipped"))):
        val = _need(key)
        if val is not None:
            if not isinstance(actual, int) or val != actual:
                rep.fail("meta.declared", f"guards.{key}={val}，skip_whitelist.json 实算 {actual!r}")
            else:
                rep.claim("meta.declared")

    if layout.independent:
        # L0 与全量断言总数都是「完整项目布局」口径：独立克隆没有 L0，扫描面也
        # 只剩本仓，直接把 11,768 判成漂移会永久红灯。这里记 SKIP 并留原因。
        rep.notes["meta_declared_skipped"] = (
            "独立克隆无 L0/项目级文档，claim_guard_claims 总数口径不适用")
        return

    # 7) L0 引用的断言总数必须等于声明值（防 L0 手写数字漂移）
    declared = _need("claim_guard_claims")
    l0_path = layout.proj / "00_当前状态.md"
    if declared is not None:
        l0_text = l0_path.read_text(encoding="utf-8", errors="ignore") if l0_path.is_file() else ""
        num_pat = r"(?<![\d,])(?:\d{1,3}(?:,\d{3})+|\d+)(?![\d,])"
        hit = bool(re.search(
            rf"claim_guard[^\n]{{0,400}}?{num_pat}", l0_text
        ) and any(
            int(m.group(0).replace(",", "")) == declared
            for seg in re.findall(r"claim_guard[^\n]{0,400}", l0_text)
            for m in re.finditer(num_pat, seg)
        ))
        if hit:
            rep.claim("meta.declared")
        else:
            rep.fail("meta.declared",
                     f"{_rel(l0_path, layout.proj)} 未出现与 guards.claim_guard_claims={declared} "
                     "一致的 claim_guard 断言数")

    # 8) 全量运行时：声明总数 == 本轮实际断言总数
    if expected_total is not None:
        if declared is not None:
            if declared != expected_total:
                rep.fail("meta.declared",
                         f"guards.claim_guard_claims={declared}，本轮实际断言总数 {expected_total}")
            else:
                rep.claim("meta.declared")
        else:
            rep.fail("meta.declared",
                     f"guards.claim_guard_claims 缺失，本轮实际断言总数 {expected_total}")


# ------------------------------------------------------------- 运行入口

CHECKS: list[tuple[str, Callable[["Layout", Report], None]]] = []


def run_checks(layout: Layout, categories: Iterable[str] | None = None) -> Report:
    rep = Report()
    wanted = set(categories) if categories else None
    index = None
    exceptions = None
    templates: set[str] | None = None
    if wanted is None or "doc.path_ref" in wanted or "doc.exception" in wanted:
        index = _build_index(layout)
        exceptions = _load_json(layout.kitchen / DATA_DIR / "exceptions.json")
    if wanted is None or "route.fact" in wanted or "web.api_call" in wanted:
        templates = check_routes(layout, rep) if (wanted is None or "route.fact" in wanted) else None
        if templates is None:
            # 只跑 api 调用校验时仍需要路由模板，但不必重复计 route.fact
            sub = Report()
            templates = check_routes(layout, sub)
    if wanted is None or "doc.path_ref" in wanted or "doc.exception" in wanted:
        check_doc_paths(layout, rep, index, exceptions)
    if wanted is None or "doc.md_link" in wanted:
        check_doc_links(layout, rep)
    if wanted is None or "schema.fact" in wanted:
        check_schema(layout, rep)
    if wanted is None or "web.css_var" in wanted:
        check_css_vars(layout, rep)
    if wanted is None or "web.api_call" in wanted:
        check_web_api_calls(layout, rep, (templates or set()) | _server_extra_templates(layout))
    if wanted is None or "web.import" in wanted:
        check_web_imports(layout, rep)
    if wanted is None or "py.import" in wanted:
        check_py_imports(layout, rep)
    if wanted is None or "test.baseline" in wanted:
        check_test_baseline(layout, rep)
    if wanted is None or "history.fix_lock" in wanted:
        check_history_locks(layout, rep)
    if wanted is None or "skip.whitelist" in wanted:
        check_skip_whitelist(layout, rep)
    if wanted is None or "miniapp.page" in wanted:
        check_miniapp_pages(layout, rep)
    if wanted is None or "meta.declared" in wanted:
        # 本类固定 7 条（全量时再加声明总数 1 条）=> 全量期望总数 = 之前 + 8
        check_meta_declared(layout, rep, rep.total + 8 if wanted is None else None)
    return rep


def format_report(rep: Report) -> str:
    lines = ["", "=== 全量宣称守卫（claim guard）==="]
    names = {
        "doc.path_ref": "文档路径引用", "doc.md_link": "Markdown 链接",
        "doc.exception": "例外规则有效", "route.fact": "路由事实",
        "schema.fact": "表结构事实", "web.css_var": "CSS 变量使用",
        "web.api_call": "前端 API 字面量", "web.import": "前端 import",
        "py.import": "Python 内部 import", "test.baseline": "用例基线锁定",
        "history.fix_lock": "历史修复锁定", "skip.whitelist": "skip 白名单",
        "miniapp.page": "小程序页面四件套", "meta.declared": "守卫口径自洽",
    }
    for cat, cnt in sorted(rep.counts.items(), key=lambda kv: -kv[1]):
        lines.append(f"  {names.get(cat, cat):<16} {cnt:>6} 条断言")
    if "doc_exception_hits" in rep.notes:
        lines.append(f"  {'文档引用例外命中':<16} {rep.notes['doc_exception_hits']:>6} 次（已逐条白名单）")
    if "skip_sites" in rep.notes:
        lines.append(f"  {'skip 站点':<16} {rep.notes['skip_sites']:>6} 个（运行时基线 skip="
                     f"{rep.notes.get('skip_runtime_baseline')}）")
    lines.append(f"  {'—' * 30}")
    lines.append(f"  合计 {rep.total} 条断言（目标 ≥{MIN_TOTAL_CLAIMS}）")
    if rep.failures:
        lines.append(f"  失败 {len(rep.failures)} 条：")
        for f in rep.failures[:60]:
            lines.append("   - " + f)
        if len(rep.failures) > 60:
            lines.append(f"   ... 其余 {len(rep.failures) - 60} 条省略")
    else:
        lines.append("  失败 0 条")
    return "\n".join(lines)


def update_test_baseline(layout: Layout) -> None:
    ids = collect_test_ids(layout)
    data = {
        "schema": "claim-test-baseline-v1",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "collected": len(ids),
        "ids": ids,
    }
    _dump_json(layout.kitchen / DATA_DIR / "test_baseline.json", data)
    print(f"已写入用例基线：{len(ids)} 条")


def update_schema_baseline(layout: Layout) -> None:
    schema = _build_schema(layout)
    data = {
        "schema": "claim-schema-baseline-v1",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tables": schema["tables"],
        "indexes": schema["indexes"],
    }
    _dump_json(layout.kitchen / DATA_DIR / "schema_baseline.json", data)
    print(f"已写入结构基线：{len(schema['tables'])} 表 / "
          f"{sum(len(v) for v in schema['tables'].values())} 列 / {len(schema['indexes'])} 索引")


# ------------------------------------------------------------- 反向验证


def self_test() -> int:
    """反向验证：在临时副本上注入 ≥50 个错误（错数/坏引用/旧 bug/伪造），
    每个注入都必须让对应类别的守卫报红；未注入基线必须 0 失败（恢复必绿）。
    不修改真实工程文件。
    """
    base = Layout.current()
    tmp_root = Path(tempfile.mkdtemp(prefix="claim-guard-selftest-"))
    tproj = tmp_root / "kitchen-system"

    def _ignore(_dir: str, names: list[str]) -> list[str]:
        return [n for n in names if n in _SKIP_PARTS]

    try:
        shutil.copytree(base.proj, tproj, ignore=_ignore)
    except OSError as exc:  # 复制的临时副本失败：直接报诚实错误，不静默跳过
        print(f"[self-test] 无法创建临时副本：{exc}")
        shutil.rmtree(tmp_root, ignore_errors=True)
        return 2

    tlayout = Layout(proj=tproj, kitchen=tproj / "02_项目代码" / "kitchen")
    T = tlayout.kitchen
    P = tlayout.proj
    data_dir = T / DATA_DIR
    cache: dict[str, Any] = {}
    cache["index"] = _build_index(tlayout)
    collected = collect_test_ids(tlayout)
    results: list[tuple[str, str, bool, str, bool]] = []

    def run_category(cat: str) -> Report:
        rep = Report()
        if cat in {"doc.path_ref", "doc.exception"}:
            exceptions = _load_json(data_dir / "exceptions.json")
            check_doc_paths(tlayout, rep, cache["index"], exceptions)
        elif cat == "doc.md_link":
            check_doc_links(tlayout, rep)
        elif cat == "route.fact":
            check_routes(tlayout, rep)
        elif cat == "schema.fact":
            check_schema(tlayout, rep)
        elif cat == "web.css_var":
            check_css_vars(tlayout, rep)
        elif cat == "web.api_call":
            sub = Report()
            templates = check_routes(tlayout, sub) | _server_extra_templates(tlayout)
            check_web_api_calls(tlayout, rep, templates)
        elif cat == "web.import":
            check_web_imports(tlayout, rep)
        elif cat == "py.import":
            check_py_imports(tlayout, rep)
        elif cat == "test.baseline":
            check_test_baseline(tlayout, rep, collected)
        elif cat == "history.fix_lock":
            check_history_locks(tlayout, rep)
        elif cat == "skip.whitelist":
            check_skip_whitelist(tlayout, rep)
        elif cat == "miniapp.page":
            check_miniapp_pages(tlayout, rep)
        elif cat == "meta.declared":
            check_meta_declared(tlayout, rep)
        else:
            raise ValueError(f"未知类别 {cat}")
        return rep

    def mutate(cat: str, name: str, rel: str, mode: str,
               *args: Any, expect_detected: bool = True, full_run: bool = False) -> None:
        path = (T / rel) if not rel.startswith("proj:") else (P / rel[5:])
        orig_exists = path.exists()
        orig = path.read_bytes() if orig_exists else None
        try:
            if mode == "append":
                new = (orig.decode("utf-8") if orig is not None else "") + args[0]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(new, encoding="utf-8")
            elif mode == "replace":
                old, new_s = args[0], args[1]
                text = orig.decode("utf-8") if orig is not None else ""
                if old not in text:
                    raise AssertionError(f"自测注入目标片段不存在：{rel} :: {old[:60]}")
                path.write_text(text.replace(old, new_s), encoding="utf-8")
            elif mode == "delete":
                path.unlink()
            elif mode == "json":
                data = json.loads(orig.decode("utf-8"))
                args[0](data)
                path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            elif mode == "create":
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(args[0], encoding="utf-8")
            else:
                raise ValueError(mode)
            rep = run_checks(tlayout) if full_run else run_category(cat)
            detected = bool(rep.failures)
            ok = detected == expect_detected
            detail = rep.failures[0][:120] if rep.failures else "clean"
            results.append((name, cat, ok, detail, expect_detected))
        except Exception as exc:  # 注入构造错误也要报出来，不能让自测假绿
            results.append((name, cat, False, f"注入异常：{exc}", expect_detected))
        finally:
            if orig_exists:
                path.write_bytes(orig)
            elif path.exists():
                path.unlink()

    # ---------------- A. 文档路径引用（11 注入 + 1 合法对照）
    docs_non_kitchen = ["proj:00_当前状态.md", "docs/03_数据库设计.md",
                        "docs/05_接口与通信契约.md", "docs/功能证据矩阵.md",
                        "docs/术语与边界.md", "docs/07_管理端Web与接口契约.md"]
    for i, doc in enumerate(docs_non_kitchen, 1):
        mutate("doc.path_ref", f"doc_ref_{i}", doc, "append",
               f"\n\n- 自测注入坏引用：`tests/__ghost_claim_{i}__.py`\n")
    mutate("doc.path_ref", "doc_ref_anchor_oob", "docs/README.md", "append",
           "\n\n- 自测注入：`docs/requirements.json:999999`\n")
    mutate("doc.path_ref", "doc_ref_replace", "docs/README.md", "replace",
           "tools/ci.py", "tools/ci_ghost_selftest.py")
    mutate("doc.path_ref", "doc_ref_negative_valid_anchor", "docs/README.md", "append",
           "\n\n- 合法对照：`requirements.json:1`\n", expect_detected=False)
    mutate("doc.exception", "doc_exception_stale", "docs/claim_guard/exceptions.json", "json",
           lambda d: d["doc_ref"].append({"ref": "^__never_hit_ghost__$", "reason": "自测注入过期规则"}))
    mutate("doc.path_ref", "doc_exception_removed_rule", "docs/claim_guard/exceptions.json", "json",
           lambda d: d["doc_ref"].pop(0))

    # ---------------- B. Markdown 链接（3）
    mutate("doc.md_link", "md_link_append", "docs/README.md", "append",
           "\n\n[自测坏链](../ghost_doc_xyz.md)\n")
    _readme = (T / "docs" / "README.md").read_text(encoding="utf-8")
    _link = re.search(r"\]\(([^)#\s]+)\)", _readme)
    mutate("doc.md_link", "md_link_replace", "docs/README.md", "replace",
           _link.group(1) if _link else "requirements.json", "ghost_link_target_selftest.md")
    mutate("doc.md_link", "md_link_anchor_missing", "docs/README.md", "append",
           "\n\n[自测坏链2](docs/ghost_missing.md#section)\n")

    # ---------------- C. 路由（6）
    mutate("route.fact", "route_delete_health", "src/kitchen/api/routes.py", "replace",
           'self.add("GET", "/api/health", self._ping, anonymous=True)', "")
    mutate("route.fact", "route_bad_method", "src/kitchen/api/routes.py", "replace",
           'self.add("GET", "/api/overview"', 'self.add("FETCH", "/api/overview"')
    mutate("route.fact", "route_bad_prefix", "src/kitchen/api/routes.py", "replace",
           '"/api/overview"', '"/overview"')
    mutate("route.fact", "route_duplicate", "src/kitchen/api/routes.py", "append",
           '\n        self.add("GET", "/api/health", self._ping, anonymous=True)\n')
    mutate("route.fact", "route_ghost_handler", "src/kitchen/api/routes.py", "replace",
           'self.add("GET", "/api/health", self._ping, anonymous=True)',
           'self.add("GET", "/api/health", self._ghost_handler, anonymous=True)')
    mutate("route.fact", "route_missing_handler", "src/kitchen/api/routes.py", "replace",
           'self.add("GET", "/api/health", self._ping, anonymous=True)',
           'self.add("GET", "/api/health")')

    # ---------------- D. 表结构（5）
    def _drop_col(d: dict[str, Any]) -> None:
        t = "devices" if "devices" in d["tables"] else next(iter(d["tables"]))
        d["tables"][t][0][0] += "_ghost"

    mutate("schema.fact", "schema_ghost_table", "docs/claim_guard/schema_baseline.json", "json",
           lambda d: d["tables"].update({"ghost_selftest_table": [["id", "INT"]]}))
    mutate("schema.fact", "schema_ghost_column", "docs/claim_guard/schema_baseline.json", "json",
           _drop_col)
    mutate("schema.fact", "schema_type_mismatch", "docs/claim_guard/schema_baseline.json", "json",
           lambda d: d["tables"][next(iter(d["tables"]))][0].__setitem__(1, "WRONG_TYPE"))
    mutate("schema.fact", "schema_missing_index", "docs/claim_guard/schema_baseline.json", "json",
           lambda d: d["indexes"].pop(0))
    mutate("schema.fact", "schema_migration_column_renamed", "migrations/001_core.sql", "replace",
           "id VARCHAR(48) PRIMARY KEY", "ghost_id VARCHAR(48) PRIMARY KEY")

    # ---------------- E. CSS 变量（4 + 1 合法对照）
    mutate("web.css_var", "css_ghost_token", "web/src/styles/theme.css", "append",
           "\n.selftest-ghost { color: var(--ghost-token-selftest); }\n")
    mutate("web.css_var", "css_removed_def", "web/src/styles/theme.css", "replace",
           "--sp-4: 16px;", "")
    mutate("web.css_var", "css_renamed_def", "web/src/styles/theme.css", "replace",
           "--surface-1:", "--surface-one-renamed:")
    mutate("web.css_var", "css_ghost_fallback_ok", "web/src/styles/theme.css", "append",
           "\n.selftest-ok { color: var(--ghost-token-with-fallback, #fff); }\n", expect_detected=False)

    # ---------------- F. 前端 API 字面量（4）
    mutate("web.api_call", "api_ghost_literal", "web/src/views/OrdersView.vue", "append",
           "\n// selftest\nconst __ghostApi = '/api/ghost-endpoint-selftest'\n")
    mutate("web.api_call", "api_ghost_template", "web/src/views/OrdersView.vue", "append",
           "\n// selftest\nconst __ghostApi2 = `/api/orders/${id}/ghost-action`\n")
    mutate("web.api_call", "api_ghost_miniapp", "miniapp/utils/api.js", "append",
           "\n// selftest\nconst __ghostApi3 = '/api/customer/ghost-route-selftest'\n")
    mutate("web.api_call", "api_replace_existing", "web/src/stores/auth.js", "replace",
           "/api/auth/me", "/api/auth/ghost-me")

    # ---------------- G. 前端 import（3）
    mutate("web.import", "web_import_relative_ghost", "web/src/App.vue", "append",
           "\n<script>import Ghost from './ghost-module-selftest'\n</script>\n")
    mutate("web.import", "web_import_css_ghost", "web/src/stores/auth.js", "append",
           "\nimport './styles/ghost-selftest.css'\n")
    mutate("web.import", "web_import_alias_ghost", "web/src/App.vue", "append",
           "\n<script>import G from '@/ghost/alias-selftest'\n</script>\n")

    # ---------------- H. Python 内部 import（6）
    mutate("py.import", "py_import_ghost_module", "tools/pr_size.py", "append",
           "\nimport kitchen.ghost_pkg.selftest\n")
    mutate("py.import", "py_from_ghost_module", "tools/pr_size.py", "append",
           "\nfrom kitchen.api import ghost_module_selftest\n")
    mutate("py.import", "py_from_ghost_symbol", "tools/pr_size.py", "append",
           "\nfrom kitchen.api.routes import ghost_symbol_selftest\n")
    mutate("py.import", "py_test_helper_ghost_symbol", "tests/test_ci.py", "append",
           "\nfrom api_support import ghost_helper_selftest\n")
    mutate("py.import", "py_relative_ghost", "src/kitchen/api/routes.py", "append",
           "\nfrom . import ghost_rel_mod_selftest\n")
    mutate("py.import", "py_tools_ghost", "tools/ci.py", "append",
           "\nimport tools.pr_size_ghost_selftest\n")

    # ---------------- I. 用例基线（3）
    mutate("test.baseline", "baseline_drop_id", "docs/claim_guard/test_baseline.json", "json",
           lambda d: d["ids"].pop(0))
    mutate("test.baseline", "baseline_ghost_id", "docs/claim_guard/test_baseline.json", "json",
           lambda d: d["ids"].append("tests/test_smoke.py::test_ghost_selftest"))
    mutate("test.baseline", "baseline_count_tamper", "docs/claim_guard/test_baseline.json", "json",
           lambda d: d.__setitem__("collected", d["collected"] + 1))

    # ---------------- J. 历史修复锁（8）
    locks = _load_json(data_dir / "history_locks.json")["locks"]
    active_contains = [l for l in locks if l.get("status") != "retired" and "must_contain" in l]
    active_absent = [l for l in locks if l.get("status") != "retired" and "must_not_contain" in l]
    retired_locks = [l for l in locks if l.get("status") == "retired"]
    for i, lock in enumerate(active_contains[:4], 1):
        mutate("history.fix_lock", f"history_contain_{i}", lock["file"], "replace",
               lock["must_contain"], "__SELFTEST_REMOVED__")
    for i, lock in enumerate(active_absent[:3], 1):
        mutate("history.fix_lock", f"history_absent_{i}", lock["file"], "append",
               "\n" + lock["must_not_contain"] + "\n")
    if retired_locks:
        r = retired_locks[0]
        mutate("history.fix_lock", "history_retired_revived", r["file"], "create",
               "# 自测注入：标 retired 的载体重新出现\n")

    # ---------------- K. skip 白名单（3）
    mutate("skip.whitelist", "skip_unlisted_site", "tests/test_ci.py", "append",
           '\n\ndef test__ghost_skip_selftest():\n    import pytest\n    pytest.skip("自测注入未登记跳过")\n')
    mutate("skip.whitelist", "skip_whitelist_removed_entry",
           "docs/claim_guard/skip_whitelist.json", "json",
           lambda d: d["sites"].pop(0))
    mutate("skip.whitelist", "skip_whitelist_stale_entry",
           "docs/claim_guard/skip_whitelist.json", "json",
           lambda d: d["sites"].append({"file": "tests/test_ci.py",
                                        "reason_contains": "__ghost_never__",
                                        "category": "platform", "rationale": "自测注入"}))
    # 白名单参数非法（缺理由）也要被拦
    mutate("skip.whitelist", "skip_whitelist_missing_rationale",
           "docs/claim_guard/skip_whitelist.json", "json",
           lambda d: d["sites"][0].__setitem__("rationale", ""))

    # ---------------- L. 小程序页面（2）
    mutate("miniapp.page", "miniapp_delete_page_file", "miniapp/pages/menu/menu.wxml", "delete")
    mutate("miniapp.page", "miniapp_ghost_page", "miniapp/app.json", "json",
           lambda d: d["pages"].append("pages/ghost-selftest/ghost-selftest"))

    # ---------------- M. 守卫口径自洽（4）
    mutate("meta.declared", "meta_min_target_tamper", "docs/requirements.json", "json",
           lambda d: d["guards"].__setitem__("claim_guard_min_target", 999))
    mutate("meta.declared", "meta_history_active_tamper", "docs/requirements.json", "json",
           lambda d: d["guards"].__setitem__(
               "claim_guard_history_active_locks",
               d["guards"]["claim_guard_history_active_locks"] + 1))
    mutate("meta.declared", "meta_skip_sites_tamper", "docs/requirements.json", "json",
           lambda d: d["guards"].__setitem__(
               "claim_guard_skip_whitelist_sites",
               d["guards"]["claim_guard_skip_whitelist_sites"] - 1))
    mutate("meta.declared", "meta_claims_total_tamper", "docs/requirements.json", "json",
           lambda d: d["guards"].__setitem__(
               "claim_guard_claims", d["guards"]["claim_guard_claims"] + 1),
           full_run=True)

    # 汇总 + 恢复必绿（未注入状态整轮应 0 失败）
    passed = sum(1 for r in results if r[2])
    total = len(results)
    faults = sum(1 for r in results if r[4])
    controls = total - faults
    detected_ok = sum(1 for r in results if r[4] and r[2])
    print("\n=== 宣称守卫反向验证（self-test）===")
    for name, cat, ok, detail, _expect in results:
        if not ok:
            print(f"  ✗ {name} [{cat}] 未按预期：{detail}")
    clean_rep = run_checks(tlayout)
    clean_ok = not clean_rep.failures
    print(f"  注入错误样本 {faults} 个：检出 {detected_ok}/{faults}（漏报 {faults - detected_ok}）；"
          f"合法对照 {controls} 个：{sum(1 for r in results if not r[4] and r[2])}/{controls} 保持不误报")
    print(f"  恢复基线（撤销全部注入后整轮重跑）：全量 {clean_rep.total} 条断言 / 失败 {len(clean_rep.failures)} 条")
    if not clean_ok:
        for f in clean_rep.failures[:10]:
            print("   - " + f)
    ok_all = passed == total and clean_ok and faults >= 50
    conclusion = (f"PASS（{faults}/{faults} 注入全部检出，0 漏报；恢复后 0 失败）"
                  if ok_all else "FAIL")
    print(f"  反向验证结论：{conclusion}")
    shutil.rmtree(tmp_root, ignore_errors=True)
    return 0 if ok_all else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="全量宣称守卫（claim guard）")
    parser.add_argument("--json", dest="json_out", help="把本轮摘要写入指定 JSON")
    parser.add_argument("--self-test", action="store_true", help="反向验证：注入错误必须全部检出")
    parser.add_argument("--update-test-baseline", action="store_true")
    parser.add_argument("--update-schema-baseline", action="store_true")
    parser.add_argument("--categories", help="只跑指定类别（逗号分隔，调试用）")
    args = parser.parse_args(argv)
    layout = Layout.current()

    if args.update_test_baseline:
        update_test_baseline(layout)
    if args.update_schema_baseline:
        update_schema_baseline(layout)
    if args.self_test:
        return self_test()
    if args.update_test_baseline or args.update_schema_baseline:
        return 0

    categories = [c.strip() for c in args.categories.split(",")] if args.categories else None
    rep = run_checks(layout, categories)
    print(format_report(rep))
    ok = not rep.failures and rep.total >= MIN_TOTAL_CLAIMS
    if rep.total < MIN_TOTAL_CLAIMS:
        print(f"  ✗ 断言总数 {rep.total} 未达硬目标 {MIN_TOTAL_CLAIMS}——按诚实下限报实测值，不放水。")
    if args.json_out:
        _dump_json(Path(args.json_out), {
            "schema": "claim-guard-report-v1",
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "total_claims": rep.total,
            "min_target": MIN_TOTAL_CLAIMS,
            "counts": dict(rep.counts),
            "notes": rep.notes,
            "failures": rep.failures,
            "ok": ok,
        })
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
