# -*- coding: utf-8 -*-
"""P5 阈值裁决单调性：读数在阈值两侧抖动时，结论翻转次数不超过冷却上限。

判据来自既有设计（`RuleEngine`）：一条规则触发后，`cooldown_sec` 内不再重复
上报；恢复事件只在「真的报过警」之后发一次。于是对任意 T 秒抖动序列：

- `fired` 次数 ≤ ⌊T / cooldown⌋ + 1；
- 相邻两次 `fired` 的时间间隔 ≥ cooldown；
- `released` 次数 ≤ `fired` 次数，且第一条事件一定是 `fired`（不会先恢复）。

这就是「不让告警来回闪」的可量化上限，而不是凭感觉断言「翻转次数很少」。
"""
from __future__ import annotations

from framework import DEFAULT_CASES, DEFAULT_SEED, run_property
from kitchen.rules import EVENT_FIRED, EVENT_RELEASED, Rule, RuleEngine


def _generate(rng):
    threshold = round(rng.uniform(0.3, 0.7), 3)
    duration = rng.randint(2, 5)
    cooldown = rng.randint(10, 30)
    total = rng.randint(100, 300)
    values: list[float] = []
    while len(values) < total + 1:
        sign = 1 if rng.random() < 0.5 else -1
        amplitude = rng.uniform(0.001, 0.08)
        for _ in range(rng.randint(1, 8)):
            values.append(threshold + sign * amplitude)
    return {
        "threshold": threshold,
        "duration": duration,
        "cooldown": cooldown,
        "total": total,
        "values": values[:total + 1],
    }


def test_P5_抖动下翻转次数受冷却上限约束():
    def check(sample):
        engine = RuleEngine(
            default_duration_sec=float(sample["duration"]),
            cooldown_sec=float(sample["cooldown"]),
            clock=lambda: 0.0,
            wall_clock=lambda: 0.0,
        )
        engine.set_rules([Rule(
            id="r", metric="m", op=">", threshold=sample["threshold"],
            kind="duration", duration_sec=float(sample["duration"]),
        )])

        events = []
        fire_times: list[int] = []
        for offset, value in enumerate(sample["values"]):
            for event in engine.evaluate({"m": value}, now=float(offset)):
                events.append(event)
                if event.event == EVENT_FIRED:
                    fire_times.append(offset)

        fires = [event for event in events if event.event == EVENT_FIRED]
        releases = [event for event in events if event.event == EVENT_RELEASED]
        limit = int(sample["total"] // sample["cooldown"]) + 1

        assert len(fires) <= limit, (len(fires), limit, sample)
        for previous, current in zip(fire_times, fire_times[1:]):
            assert current - previous >= sample["cooldown"], (current - previous, sample)
        assert all(event.value > sample["threshold"] for event in fires)

        assert len(releases) <= len(fires), (len(releases), len(fires))
        if events:
            assert events[0].event == EVENT_FIRED, "未报警不应先发恢复通知"

    run_property("P5_阈值裁决_抖动翻转次数受冷却上限约束", _generate, check,
                 seed=DEFAULT_SEED, cases=DEFAULT_CASES)
