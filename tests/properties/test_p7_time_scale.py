# -*- coding: utf-8 -*-
"""P7 演示换算不变量：同一 time_scale 下 `demo_map()` 幂等、换算公式精确、×1 不伪装加速。

这是答辩最容易被追问的一张表：良率行、阈值行都靠它解释「演示加速只压缩真实等待，
不改判定窗口」。此前只有渲染断言，没有属性级证明。
"""
from __future__ import annotations

from framework import run_property
from kitchen.api import AppState, AppStateConfig

_SCALES = (1, 2, 5, 10, 60, 300, 3600)


def _state(scale: float) -> AppState:
    # var_dir=None → 纯内存，不落盘、不起后台线程
    return AppState(config=AppStateConfig(demo_enabled=True, time_scale=scale), online=True)


def _generate(rng):
    return {"scale": rng.choice(_SCALES), "repeat": rng.randint(2, 5)}


def test_P7_演示换算表幂等且公式精确():
    def check(sample):
        scale = sample["scale"]
        st = _state(scale)
        first = st.demo_map()
        for _ in range(sample["repeat"] - 1):
            assert st.demo_map() == first, "重复读取 demo_map 结果漂移"
        assert first["time_scale"] == scale
        for row in first["rows"]:
            if scale == 1:
                assert row["effective_sec"] == row["real_sec"], "×1 不应压缩"
                assert row["effective_text"] == row["real_text"]
            else:
                assert row["effective_sec"] == round(row["real_sec"] / scale, 2), (row, scale)
        rule = first["hard_rule"]
        if scale == 1:
            assert "当前 ×1 未加速" in rule
            assert "在演示里等于" not in rule
        else:
            assert f"×{int(scale)}" in rule

    run_property("P7_演示换算表幂等且公式精确", _generate, check, cases=30)