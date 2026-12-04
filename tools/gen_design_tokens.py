"""跨端设计 token 生成器（21 号契约 §8.3 / T21）。

单一源：`web/design-tokens.json`
产出：
  · `web/src/styles/theme.css` 的 `:root { ... }` 变量值
  · `miniapp/app.wxss` 的 `page { ... }` 变量值

只改「已存在的变量声明」，不新增选择器、不碰其它样式，避免生成器把手工
维护的组件样式冲掉。**零运行时依赖**，只用标准库。

用法（cwd = 02_项目代码/kitchen）::

    python tools/gen_design_tokens.py --check   # 只比对，漂移则退出 1
    python tools/gen_design_tokens.py --write   # 写回两个文件
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOKENS = ROOT / "web" / "design-tokens.json"
THEME = ROOT / "web" / "src" / "styles" / "theme.css"
APP_WXSS = ROOT / "miniapp" / "app.wxss"


def _block_span(text: str, selector: str) -> tuple[int, int]:
    """返回 `selector {` 到匹配 `}` 之间的内容区间（不含花括号）。"""
    match = re.search(rf"(^|\n)\s*{re.escape(selector)}\s*\{{", text)
    if not match:
        raise SystemExit(f"[FAIL] 找不到选择器 {selector}")
    start = match.end()
    depth = 1
    i = start
    while i < len(text) and depth:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
        i += 1
    if depth:
        raise SystemExit(f"[FAIL] 选择器 {selector} 的花括号不配对")
    return start, i - 1


def _current_values(text: str, selector: str) -> dict[str, str]:
    start, end = _block_span(text, selector)
    block = text[start:end]
    return {
        name: value.strip()
        for name, value in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", block)
    }


def _patch(text: str, selector: str, values: dict[str, str]) -> tuple[str, list[str]]:
    start, end = _block_span(text, selector)
    block = text[start:end]
    changed: list[str] = []
    for name, expected in values.items():
        pattern = re.compile(rf"({re.escape(name)}\s*:\s*)([^;]+)(;)")

        def repl(match: re.Match[str]) -> str:
            current = match.group(2).strip()
            if current != expected:
                changed.append(f"{name}: {current} -> {expected}")
            return f"{match.group(1)}{expected}{match.group(3)}"

        block, count = pattern.subn(repl, block, count=1)
        if count == 0:
            raise SystemExit(f"[FAIL] {selector} 缺少变量声明 {name}")
    return text[:start] + block + text[end:], changed


def load_tokens() -> dict:
    return json.loads(TOKENS.read_text(encoding="utf-8"))


def verify_mapping(tokens: dict) -> list[str]:
    """校验小程序每个 token 的 value 与它指向的 Web token 一致。"""
    problems: list[str] = []
    web = tokens["web"]
    for name, item in tokens["miniapp"].items():
        source = item.get("web")
        if source and item["value"] != web.get(source):
            problems.append(
                f"{name}={item['value']} 与 Web {source}={web.get(source)} 不一致"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="跨端设计 token 生成")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="只比对，不写文件")
    group.add_argument("--write", action="store_true", help="写回 theme.css 与 app.wxss")
    args = parser.parse_args(argv)

    tokens = load_tokens()
    problems = verify_mapping(tokens)
    if problems:
        print("[FAIL] design-tokens.json 自身不一致：")
        for item in problems:
            print("  - " + item)
        return 1

    theme_text = THEME.read_text(encoding="utf-8")
    app_text = APP_WXSS.read_text(encoding="utf-8")
    theme_new, theme_changed = _patch(theme_text, ":root", tokens["web"])
    miniapp_values = {name: item["value"] for name, item in tokens["miniapp"].items()}
    app_new, app_changed = _patch(app_text, "page", miniapp_values)

    print(f"Web theme.css 差异 {len(theme_changed)} 项")
    for item in theme_changed:
        print("  · " + item)
    print(f"小程序 app.wxss 差异 {len(app_changed)} 项")
    for item in app_changed:
        print("  · " + item)

    # §8.2 允许不同项：只确认记录在案，不参与对齐
    print(f"允许不同项（已记录）：{len(tokens['allowedDifferent'])} 项")
    for item in tokens["allowedDifferent"]:
        print(f"  · {item['token']}：{item['reason']}")

    if args.check:
        if theme_changed or app_changed:
            print("[FAIL] token 漂移：请运行 --write")
            return 1
        print("[OK] 两端 token 已对齐")
        return 0

    if theme_changed:
        THEME.write_text(theme_new, encoding="utf-8")
    if app_changed:
        APP_WXSS.write_text(app_new, encoding="utf-8")
    print("[OK] 已写回" if (theme_changed or app_changed) else "[OK] 无变化")
    return 0


if __name__ == "__main__":
    sys.exit(main())
