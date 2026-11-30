# -*- coding: utf-8 -*-
"""真实对话抽样器：把 `fixtures/intent_corpus.json` 逐句跑意图分流，检查
「正常请求有没有被推成客诉」。

用法（在 `02_项目代码/kitchen` 下）：
    python tools/intent_sampler.py            # 只打印失配与统计
    python tools/intent_sampler.py -v         # 打印每一句
    python tools/intent_sampler.py --check    # 有失配时退出码 1（可进 CI）

判定口径与 `chat.send()` 保持一致：
* `intent=complaint` → 建工单；
* `intent=other` 也走建工单分支（chat 的兜底），**但 `other/service` 除外**——
  现场服务请求在 chat 里单独处理，不建单；
* 其余 intent 都被分流，不建工单。

菜名从 `fixtures/seed_kitchen.sql` 解析（只取 `INSERT ... INTO dishes` 这一段，
不把工位/配方等其他表的名字当菜名），不连库。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kitchen.guest.intent import classify_intent  # noqa: E402

CORPUS = ROOT / "fixtures" / "intent_corpus.json"
SEED = ROOT / "fixtures" / "seed_kitchen.sql"


def seed_dish_names() -> tuple[str, ...]:
    """从种子 SQL 的 dishes 段取菜名：`(id,'CODE','名称','分类',...)`。"""
    text = SEED.read_text(encoding="utf-8")
    start = text.index("INSERT IGNORE INTO dishes")
    block = text[start:text.index(";", start)]
    names = re.findall(r"\(\s*\d+\s*,\s*'[A-Z0-9-]+'\s*,\s*'([^']+)'\s*,", block)
    return tuple(dict.fromkeys(names))


def is_ticket(result: dict) -> bool:
    """与 chat.send() 的建单分支一致：other+service 不建单，其余 other 建单。"""
    return result["intent"] == "complaint" or (
        result["intent"] == "other" and result.get("sub") != "service")


def load_corpus() -> list[dict]:
    data = json.loads(CORPUS.read_text(encoding="utf-8"))
    return list(data["cases"])


def check_one(case: dict, dishes: tuple[str, ...]) -> list[str]:
    """返回该句的问题列表（空列表=通过）。两个 has_order 都要对。"""
    problems: list[str] = []
    for has_order in (False, True):
        r = classify_intent(case["text"], has_order=has_order, dish_names=dishes)
        got_ticket = is_ticket(r)
        want_ticket = case["expect"] == "ticket"
        tag = f"has_order={has_order}"
        if got_ticket != want_ticket:
            problems.append(f"{tag}: intent={r['intent']} sub={r['sub'] or '-'}，"
                            f"期望 {'建单' if want_ticket else '不建单'}")
        elif not want_ticket and case.get("sub") and r["sub"] != case["sub"]:
            problems.append(f"{tag}: sub={r['sub'] or '-'}，期望 {case['sub']}")
    return problems


def main() -> int:
    # Windows 控制台默认 GBK，中文与符号会炸；统一按 UTF-8 输出。
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - 老环境没有 reconfigure 就按原样输出
        pass
    ap = argparse.ArgumentParser(description="真实对话抽样")
    ap.add_argument("-v", "--verbose", action="store_true", help="打印每一句")
    ap.add_argument("--check", action="store_true", help="有失配退出 1")
    args = ap.parse_args()

    dishes = seed_dish_names()
    cases = load_corpus()
    bad: list[tuple[dict, list[str]]] = []
    for case in cases:
        problems = check_one(case, dishes)
        if problems:
            bad.append((case, problems))
        if args.verbose:
            r = classify_intent(case["text"], has_order=True, dish_names=dishes)
            flag = "✗" if problems else "✓"
            print(f"{flag} {case['text']:<22} -> {r['intent']:<12} "
                  f"{r['sub'] or '-':<12} 期望={case['expect']}")
    no_ticket = sum(1 for c in cases if c["expect"] == "no_ticket")
    ticket = len(cases) - no_ticket
    print(f"\n语料 {len(cases)} 句（非客诉 {no_ticket} / 客诉 {ticket}）"
          f"｜菜名 {len(dishes)} 道｜失配 {len(bad)} 句")
    for case, problems in bad:
        print(f"\n✗ {case['text']}   （{case.get('why', '')}）")
        for p in problems:
            print(f"    {p}")
    if args.check and bad:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())