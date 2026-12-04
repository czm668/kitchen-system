# -*- coding: utf-8 -*-
"""P4 状态机不变量：随机操作序列后，状态始终合法且只走合法边。

生成器从**全部** `ItemState` 里随机取目标（含非法迁移），所以一条序列里既
会撞合法边，也会撞非法边：

- 合法边：必须成功，子项状态等于目标；
- 非法边：必须抛 `InvalidTransition`，且状态/版本原地不动（不做静默修正）；
- 收尾：`orders.state` 必须等于按子项重算的结果，`replay_events` 复原一致。
"""
from __future__ import annotations

from datetime import datetime

from framework import DEFAULT_CASES, DEFAULT_SEED, run_property
from kitchen.domain import CST, InvalidTransition
from kitchen.process import (
    ItemState,
    MemoryProcessRepository,
    OrderService,
    replay_events,
    rollup_order,
)
from kitchen.process.models import can_item_move

T0 = datetime(2026, 11, 12, 11, 30, tzinfo=CST)
DISH = "D-QJRS"
_ALL_STATES = tuple(ItemState)


def _generate(rng):
    return [rng.choice(_ALL_STATES) for _ in range(rng.randint(5, 50))]


def test_P4_随机操作序列后状态合法且只用合法边():
    repo = MemoryProcessRepository.from_seed()  # 静态资料只读，全套用例共用

    def check(targets):
        svc = OrderService(repo, clock=lambda: T0)
        order = svc.place_order(table_id=1, items=[(DISH, 1)])
        item = order.items[0]
        current = item.state

        for target in targets:
            legal = can_item_move(current, target)
            before = (item.state, order.state, order.version, order.updated_at)
            try:
                svc.move_item(
                    item.id, target,
                    station_id=1 if target is ItemState.DISPATCHED else None,
                )
            except InvalidTransition:
                assert not legal, f"合法边 {current.value}→{target.value} 被拒"
                assert (item.state, order.state, order.version,
                        order.updated_at) == before, "非法迁移不得改动状态"
            else:
                assert legal, f"非法边 {current.value}→{target.value} 被放行"
                current = target
                assert item.state is target
                assert order.state == rollup_order([row.state for row in order.items])

        # 收尾：状态属于合法枚举，订单状态与事件重放一致
        assert item.state in _ALL_STATES
        assert order.state == rollup_order([row.state for row in order.items])
        restored = replay_events(svc.events(order.id))
        assert restored["state"] == order.state
        expected_item_state = restored["items"].get(item.id, ItemState.PENDING)
        assert expected_item_state == item.state

    run_property("P4_状态机_随机操作序列后状态合法", _generate, check,
                 seed=DEFAULT_SEED, cases=DEFAULT_CASES)
