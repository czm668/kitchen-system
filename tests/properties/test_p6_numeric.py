# -*- coding: utf-8 -*-
"""P6 数值边界不变量：称重容差与金额半舍入在 0.5 边界附近不累计漂移。

两段：

- **称重**：`RecipeItem.bounds()` 的区间必须关于目标对称、上下界本身算合格、
  再偏离 0.001 g 即不合格；重复称同一味料 N 次后结论只取最后一次（重新称
  覆盖旧结论），显示层四舍五入到 1 位小数的误差 ≤ 0.05 g。
- **金额**：整数分累加，入口 `_cents()` 对半分位严格 `ROUND_HALF_UP`；显示
  `_yuan()` 再转回分**零丢失**；N 笔三分位金额逐笔取整后与「精确总和再取整」
  的差 ≤ N×0.5 + 0.5 分——这是逐笔半舍入的硬上限，不是经验容差。
"""
from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from framework import DEFAULT_CASES, DEFAULT_SEED, run_property
from kitchen.domain import CST
from kitchen.finance.service import _cents, _yuan
from kitchen.process import MemoryProcessRepository, OrderService
from kitchen.process.cooking import CookingSession

T0 = datetime(2026, 11, 12, 11, 30, tzinfo=CST)
DISH = "D-QJRS"
_CENT = Decimal("0.01")


def _generate_weigh(rng):
    steps = rng.randint(1, 20)
    return {
        "ingredient": rng.choice(("猪里脊", "生抽")),
        "steps": steps,
        "fractions": [rng.uniform(-1.8, 1.8) for _ in range(steps)],
        "jitters": [rng.choice((-2.0, -1.0, -0.5, -0.1, 0.0, 0.1, 0.5, 1.0, 2.0))
                    for _ in range(steps)],
    }


def test_P6_称重边界判定与重复称重不累计():
    repo = MemoryProcessRepository.from_seed()  # 静态资料只读，全套用例共用

    def check(sample):
        svc = OrderService(repo, clock=lambda: T0)
        order = svc.place_order(table_id=1, items=[(DISH, 1)])
        item = order.items[0]
        svc.dispatch_item(item.id, 1)
        svc.start_cooking(item.id)
        session = CookingSession(repo, svc, item.id, session_uid="S1", clock=lambda: T0)

        row = next(entry for entry in session.recipe_items
                   if entry.ingredient == sample["ingredient"])
        low, high = row.bounds()
        target = row.weight_g
        half_width = (high - low) / 2.0

        # 区间对称且上下界本身算合格；再偏 0.001 g 即不合格
        assert abs((low + high) / 2.0 - target) <= 1e-9 * max(1.0, abs(target))
        assert abs(half_width - max(abs(target) * row.tolerance_pct / 100.0, 1.0)) <= 1e-12
        assert session.weigh(sample["ingredient"], low).ok
        assert session.weigh(sample["ingredient"], high).ok
        assert not session.weigh(sample["ingredient"], low - 0.001).ok
        assert not session.weigh(sample["ingredient"], high + 0.001).ok

        last = None
        for index in range(sample["steps"]):
            measured = max(
                0.0,
                target + sample["fractions"][index] * half_width + sample["jitters"][index],
            )
            last = session.weigh(sample["ingredient"], measured)
            assert last.ok == (low <= measured <= high), (measured, low, high)
            # 显示层一位小数的舍入误差不超过 0.05 g（既有容差）
            assert abs(last.measured_g - measured) <= 0.05 + 1e-9
            assert abs(last.delta_g - (last.measured_g - last.target_g)) <= 0.05 + 1e-9

        assert last is not None
        stored = session.weighed(sample["ingredient"])
        assert stored is not None and stored.measured_g == last.measured_g
        assert session.locked == (not last.ok), "重复称重应只保留最后一次结论"

    run_property("P6_数值边界_称重边界判定与重复称重不累计", _generate_weigh, check,
                 seed=DEFAULT_SEED, cases=DEFAULT_CASES)


def _generate_money(rng):
    half_amounts = [
        f"{rng.randint(0, 99999)}.{rng.randint(0, 9)}{rng.randint(0, 9)}5"
        for _ in range(rng.randint(3, 10))
    ]
    amounts = [
        f"{rng.randint(0, 999999)}.{rng.randint(0, 9)}{rng.randint(0, 9)}{rng.randint(0, 9)}"
        for _ in range(rng.randint(2, 30))
    ]
    return {
        "cents": rng.randint(0, 100_000_000),
        "half_amounts": half_amounts,
        "amounts": amounts,
    }


def test_P6_金额半舍入与显示往返不累计():
    def check(sample):
        cents = sample["cents"]
        assert _cents(_yuan(cents)) == cents, "显示元转回分必须零丢失"

        for value in sample["half_amounts"]:
            expected = int(
                Decimal(value).quantize(_CENT, rounding=ROUND_HALF_UP) * 100
            )
            assert _cents(value) == expected, (value, _cents(value), expected)

        total = sum(_cents(value) for value in sample["amounts"])
        exact = sum(Decimal(value) for value in sample["amounts"])
        limit = len(sample["amounts"]) * 0.5 + 0.5 + 1e-9
        assert abs(total - _cents(str(exact))) <= limit, (total, exact, limit)

    run_property("P6_数值边界_金额半舍入与显示往返不累计", _generate_money, check,
                 seed=DEFAULT_SEED, cases=DEFAULT_CASES)
