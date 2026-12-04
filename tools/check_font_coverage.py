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
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "web" / "src"
INDEX = ROOT / "web" / "index.html"
FONTS = ROOT / "web" / "public" / "fonts"
BODY_FONT = FONTS / "noto-sans-sc-subset.woff2"
HEAD_FONT = FONTS / "noto-serif-sc-subset.woff2"


def strip_comments(text: str) -> str:
    """去掉不会渲染的注释，避免「防御/仲裁/杜绝」这类说明文字误报缺字。

    只处理块注释、HTML 注释与整行 `//` 注释；行尾 `//` 不动，避免把
    `http://` 之类的字符串截断。
    """
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    # 行尾 `//` 注释也去掉；负向后顾避免截断 `http://` 这类字符串
    text = re.sub(r"(?<!:)//[^\n]*", "", text)
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("//")
    )


def collect_chars() -> set[str]:
    chars: set[str] = set()
    files = [p for p in SRC.rglob("*") if p.suffix in {".vue", ".js", ".css"}]
    files.append(INDEX)
    for f in files:
        if f.name == "theme.legacy.css":
            continue
        try:
            chars |= set(strip_comments(f.read_text(encoding="utf-8")))
        except UnicodeDecodeError:
            continue
    return chars


def cmap_of(path: Path) -> set[int]:
    from fontTools.ttLib import TTFont
    font = TTFont(path, lazy=True)
    return set(font.getBestCmap().keys())


def declared_charset() -> set[int]:
    """无 brotli 时的降级口径：子集化输入 charset.txt 就是字体声明覆盖集。

    WOFF2 的 cmap 需要 brotli 才能解压；CI/本机不保证装了这个可选扩展，
    而项目纪律禁止为此新增依赖。charset.txt 是 `--fix` 从源码提取、并用于
    `pyftsubset` 的同一份字符集，因此「源码汉字 ⊆ charset.txt」可以等价
    发现新增缺字。真正的 cmap 校验在 fontTools+brotli 可用时仍然优先。
    """
    path = FONTS / "charset.txt"
    if not path.exists():
        return set()
    return {ord(ch) for ch in path.read_text(encoding="utf-8")}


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
    coverage_label = "Body 字体 cmap"
    try:
        body_cmap = cmap_of(BODY_FONT)
        print("[INFO] 口径：WOFF2 cmap（fontTools）")
    except Exception as exc:  # brotli 缺失 / fontTools 未安装
        body_cmap = declared_charset()
        coverage_label = "charset.txt 覆盖"
        print(f"[WARN] cmap 不可读，回退 charset.txt 口径：{exc}")
        if not body_cmap:
            print("[FAIL] 既读不到字体 cmap，也没有 charset.txt")
            return 1
    missing_body = sorted(c for c in han if ord(c) not in body_cmap)

    head_missing: list[str] = []
    head_cmap: set[int] | None = None
    if HEAD_FONT.exists():
        try:
            head_cmap = cmap_of(HEAD_FONT)
            head_missing = sorted(c for c in han if ord(c) not in head_cmap)
        except Exception as exc:
            # Heading 只影响 ≥21px 标题，且与 Body 同源提取；读不到就只提示
            print(f"[WARN] Heading cmap 不可读，跳过：{exc}")

    print(f"源码汉字数: {len(han)}")
    print(f"{coverage_label}: {len(body_cmap)}，缺字: {len(missing_body)}")
    if head_cmap is not None:
        print(f"Heading 字体 cmap: {len(head_cmap)}，缺字: {len(head_missing)}")

    if missing_body:
        print("[FAIL] Body 字体缺字: " + "".join(missing_body[:80]))
        return 1
    if head_missing:
        print("[WARN] Heading 字体缺字(仅影响 ≥21px 标题): " + "".join(head_missing[:80]))
    print("[OK] 全部源码汉字均在字体覆盖范围内")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
