# -*- coding: utf-8 -*-
"""属性测试框架自检：同种子可复现、零全局随机污染、失败信息可定位。

这组用例不是「测业务」，而是保证上面六条属性的**判别力**可信：如果框架本身
同一 seed 两次生成不同输入，或者失败信息里没有样本，那六条属性全绿也说明不了
任何事。
"""
from __future__ import annotations

import random

import pytest

from framework import (
    DEFAULT_SEED,
    PropertyFailed,
    collect_samples,
    run_property,
)


def _generate(rng: random.Random) -> list[int]:
    return [rng.randint(-50, 50) for _ in range(rng.randint(1, 6))]


def test_同种子连跑三次样本完全一致():
    first = collect_samples(_generate, seed=DEFAULT_SEED, cases=120)
    second = collect_samples(_generate, seed=DEFAULT_SEED, cases=120)
    third = collect_samples(_generate, seed=DEFAULT_SEED, cases=120)
    assert first == second == third


def test_不同种子生成不同样本():
    assert collect_samples(_generate, seed=1, cases=20) != collect_samples(
        _generate, seed=2, cases=20)


def test_不污染全局random状态():
    state = random.getstate()
    run_property("P0_非负", _generate, lambda sample: None, seed=7, cases=50)
    assert random.getstate() == state


def test_属性通过时返回实际用例数():
    assert run_property("P0_非负", _generate, lambda sample: None, seed=7,
                        cases=37) == 37


def test_故意破坏不变量时打印种子样本与失败位置():
    """契约 §8 DoD-3：临时改断言后测试必须失败，且能凭输出复现。"""

    def always_false(sample):
        assert sum(sample) < -10_000, "故意破坏：这个不变量不可能成立"

    with pytest.raises(PropertyFailed) as caught:
        run_property("P0_故意破坏", _generate, always_false,
                     seed=20261204, cases=10)
    text = str(caught.value)
    assert "属性失败：P0_故意破坏" in text
    assert "种子：20261204" in text
    assert "断言失败位置：" in text and "test_framework.py" in text
    assert "← 失败" in text
    assert "原因：AssertionError: 故意破坏" in text


def test_生成器自身异常也带完整上下文():
    def broken(rng):
        raise ValueError("生成器坏了")

    with pytest.raises(PropertyFailed) as caught:
        run_property("P0_生成器异常", broken, lambda sample: None,
                     seed=3, cases=5)
    text = str(caught.value)
    assert "种子：3" in text and "生成器坏了" in text
