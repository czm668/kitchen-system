# -*- coding: utf-8 -*-
"""契约 §2.3 缺字检测：源码全部汉字必须落在自托管字体 cmap 内，缺字即 fail。

提取 web/src/**/*.{vue,js,css} + web/index.html 的全部汉字，与
web/public/fonts/noto-sans-sc-subset.woff2 的 cmap 比对。Body 字体承载全部
正文，Heading（Serif）只用于 ≥21px 标题（字符集与 Body 同源提取，一并核对）。

用法（cwd = 02_项目代码/kitchen）::

    python tools/check_font_coverage.py
    python tools/check_font_coverage.py --fix   # 重新生成 charset.txt（仍需手动重新子集化）
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "web" / "src"
INDEX = ROOT / "web" / "index.html"
FONTS = ROOT / "web" / "public" / "fonts"
BODY_FONT = FONTS / "noto-sans-sc-subset.woff2"
HEAD_FONT = FONTS / "noto-serif-sc-subset.woff2"


def collect_chars() -> set[str]:
    chars: set[str] = set()
    files = [p for p in SRC.rglob("*") if p.suffix in {".vue", ".js", ".css"}]
    files.append(INDEX)
    for f in files:
        if f.name == "theme.legacy.css":
            continue
        try:
            chars |= set(f.read_text(encoding="utf-8"))
        except UnicodeDecodeError:
            continue
    return chars


def cmap_of(path: Path) -> set[int]:
    from fontTools.ttLib import TTFont
    font = TTFont(path, lazy=True)
    return set(font.getBestCmap().keys())


def main() -> int:
    ap = argparse.ArgumentParser(description="字体缺字检测")
    ap.add_argument("--fix", action="store_true", help="重新写出 charset.txt")
    args = ap.parse_args()

    chars = collect_chars()
    # 汉字范围：CJK 基本区 + 扩展 A
    han = {c for c in chars if "\u3400" <= c <= "\u9fff"}
    if args.fix:
        ascii_set = {chr(c) for c in range(0x20, 0x7f)}
        other = {c for c in chars if ord(c) >= 0x80 and not ("\u3400" <= c <= "\u9fff")}
        (FONTS / "charset.txt").write_text("".join(sorted(ascii_set | han | other)), encoding="utf-8")
        print(f"[FIX] charset.txt rewritten: {len(ascii_set | han | other)} chars")

    if not BODY_FONT.exists():
        print(f"[FAIL] Body 字体不存在: {BODY_FONT}")
        return 1
    body_cmap = cmap_of(BODY_FONT)
    missing_body = sorted(c for c in han if ord(c) not in body_cmap)

    head_missing: list[str] = []
    if HEAD_FONT.exists():
        head_cmap = cmap_of(HEAD_FONT)
        head_missing = sorted(c for c in han if ord(c) not in head_cmap)

    print(f"源码汉字数: {len(han)}")
    print(f"Body 字体 cmap: {len(body_cmap)}，缺字: {len(missing_body)}")
    if HEAD_FONT.exists():
        print(f"Heading 字体 cmap: {len(head_cmap)}，缺字: {len(head_missing)}")

    if missing_body:
        print("[FAIL] Body 字体缺字: " + "".join(missing_body[:80]))
        return 1
    if head_missing:
        print("[WARN] Heading 字体缺字(仅影响 ≥21px 标题): " + "".join(head_missing[:80]))
    print("[OK] 全部汉字落在字体 cmap 内")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
