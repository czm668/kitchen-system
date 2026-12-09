# -*- coding: utf-8 -*-
"""全库快速检索：一条命令跨 100+ 文档与 40+ 脚本出 `path:line + 片段`。

替代“多轮 grep / 逐个打开找某规则、接口、数字在哪”，把分钟级翻找降到秒级。

用法::

    python tools/docfind.py 联动阈值            # 同时含“联动”“阈值”的行
    python tools/docfind.py GPIO41 -n 15        # 最多 15 条
    python tools/docfind.py 订单 状态机 --ext .py .md
    python tools/docfind.py --name docfind       # 只按文件名/路径匹配
    python tools/docfind.py 阈值 -i              # 忽略大小写（默认即忽略）

只读、不写任何文件；自动定位到含 `03_设计文档` 的仓库根，跳过 datasets/weights/
归档/厂商参考等大目录与二进制文件。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

TEXT_EXT = {
    ".md", ".py", ".vue", ".js", ".ts", ".json", ".html", ".sql", ".yaml", ".yml",
    ".txt", ".c", ".h", ".ino", ".css", ".sh", ".ps1", ".bat", ".toml", ".ini", ".cfg",
}
SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".pytest_cache", "dist", "dist-demo", "var",
    ".local", ".workbuddy", "datasets", "weights", "runs", "vendor", "99_归档",
    "硬件文档", ".codeartsdoer", ".history", "backups", ".screenshots", ".acl-recovery",
    ".arts", ".security", "kitchen-assets", ".pio",
}
MAX_BYTES = 2 * 1024 * 1024
SNIPPET = 160
ROOT_MARKERS = ("03_设计文档", "02_项目代码", "00_当前状态.md")


def find_repo_root(start: Path) -> Path:
    for parent in [start, *start.parents]:
        if any((parent / marker).exists() for marker in ROOT_MARKERS):
            return parent
    return start


def iter_files(base: Path):
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if path.suffix.lower() not in TEXT_EXT:
                continue
            try:
                if path.stat().st_size > MAX_BYTES:
                    continue
            except OSError:
                continue
            yield path


def make_snippet(line: str) -> str:
    text = line.strip()
    if len(text) > SNIPPET:
        text = text[:SNIPPET] + " …"
    return text


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="全库快速检索")
    parser.add_argument("keywords", nargs="*", help="关键词，多个为“同时包含”")
    parser.add_argument("-n", "--max", type=int, default=40, help="最多输出条数")
    parser.add_argument("--ext", nargs="*", default=None, help="限定扩展名，如 .py .md")
    parser.add_argument("--path", default=None, help="限定子目录（相对仓库根）")
    parser.add_argument("--name", action="store_true", help="只匹配文件名/路径")
    parser.add_argument("-i", "--ignore-case", action="store_true", default=True)
    parser.add_argument("--case", dest="ignore_case", action="store_false", help="区分大小写")
    args = parser.parse_args(argv[1:])

    if not args.keywords:
        parser.print_help()
        return 2

    root = find_repo_root(Path(__file__).resolve().parent)
    base = (root / args.path) if args.path else root
    if not base.exists():
        print(f"路径不存在: {base}")
        return 2

    kws = [k if args.ignore_case is False else k.lower() for k in args.keywords]
    exts = {e.lower() if e.startswith(".") else "." + e.lower() for e in args.ext} if args.ext else None

    hits: list[tuple[int, str, int, str]] = []
    scanned = 0
    for path in iter_files(base):
        if exts and path.suffix.lower() not in exts:
            continue
        scanned += 1
        rel = path.relative_to(root).as_posix()
        rel_cmp = rel if args.ignore_case is False else rel.lower()
        name_hit = all(k in rel_cmp for k in kws)
        if args.name:
            if name_hit:
                hits.append((1000, rel, 0, "[文件名匹配]"))
            continue
        try:
            with path.open(encoding="utf-8", errors="ignore") as fh:
                for lineno, line in enumerate(fh, 1):
                    cmp = line if args.ignore_case is False else line.lower()
                    if not all(k in cmp for k in kws):
                        continue
                    score = sum(cmp.count(k) for k in kws) * 10
                    if name_hit:
                        score += 100
                    if line.lstrip().startswith("#"):
                        score += 30
                    hits.append((score, rel, lineno, make_snippet(line)))
        except OSError:
            continue

    hits.sort(key=lambda h: (-h[0], h[1], h[2]))
    print(f"扫描 {scanned} 个文件，命中 {len(hits)} 行（关键词: {' '.join(args.keywords)}）")
    for score, rel, lineno, snippet in hits[: args.max]:
        if lineno:
            print(f"{rel}:{lineno}  {snippet}")
        else:
            print(rel)
    if len(hits) > args.max:
        print(f"… 共 {len(hits)} 条，仅显示前 {args.max}（用 -n 调整）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))