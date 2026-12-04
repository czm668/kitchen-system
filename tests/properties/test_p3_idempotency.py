# -*- coding: utf-8 -*-
"""P3 幂等不变量：同一幂等键重复提交 N 次，订单与事件数量不变。

覆盖两条真实幂等路径（`kitchen.process.orders`）：

- 下单：`(channel, client_event_id)` 命中缓存时返回同一张单，不新建；
- 状态推进：重复的同一个事件只返回既有结果，不推进版本、不追加事件。

N ∈ [2, 20] 随机，通道与幂等键随机，确保不是只测 `tft` 一条路径。
"""
from __future__ import annotations

from datetime import datetime

from framework import DEFAULT_CASES, DEFAULT_SEED, run_property
from kitchen.domain import CST
from kitchen.process import ItemState, MemoryProcessRepository, OrderService

T0 = datetime(2026, 11, 12, 11, 30, tzinfo=CST)
DISH = "D-QJRS"
_CHANNELS = ("web", "tft", "mqtt")


def _token(rng) -> str:
    return "".join(rng.choice("0123456789abcdef") for _ in range(14))


def _generate(rng):
    return {
        "repeat": rng.randint(2, 20),
        "channel": rng.choice(_CHANNELS),
        "place_key": _token(rng),
        "move_key": _token(rng),
        "qty": rng.randint(1, 3),
        "snapshot": f"cart-{_token(rng)}",
    }


def test_P3_同幂等键重复提交数量不变():
    repo = MemoryProcessRepository.from_seed()  # 静态资料只读，全套用例共用

    def check(sample):
        svc = OrderService(repo, clock=lambda: T0)
        repeat = sample["repeat"]
        channel = sample["channel"]
        place = {
            "table_id": 1,
            "items": [(DISH, sample["qty"])],
            "channel": channel,
            "client_event_id": sample["place_key"],
            "request_snapshot": sample["snapshot"],
        }

        first = svc.place_order(**place)
        for _ in range(repeat - 1):
            again = svc.place_order(**place)
            assert again.id == first.id
        assert len(svc.orders()) == 1, "重复下单不应产生第二张单"
        assert len(svc.events(first.id)) == 1, "重复下单不应追加事件"

        item = first.items[0]
        svc.dispatch_item(item.id, 1, channel=channel,
                          client_event_id=sample["move_key"])
        version = first.version
        event_count = len(svc.events(first.id))
        assert item.state is ItemState.DISPATCHED

        for _ in range(repeat - 1):
            same = svc.dispatch_item(item.id, 1, channel=channel,
                                     client_event_id=sample["move_key"])
            assert same.id == first.id
        assert first.version == version, "重复推进不应改变版本号"
        assert len(svc.events(first.id)) == event_count, "重复推进不应追加事件"
        assert item.state is ItemState.DISPATCHED

    run_property("P3_幂等_同键重复提交数量不变", _generate, check,
                 seed=DEFAULT_SEED, cases=DEFAULT_CASES)
