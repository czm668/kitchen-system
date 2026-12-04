# -*- coding: utf-8 -*-
"""零 flaky 自检：六条属性用到的**实际生成器**同种子三次输出必须一致。

只测框架自带的玩具生成器还不够——业务生成器里若混入 `random` 全局状态、时间
或集合遍历顺序，框架本身不会发现。这里把真实生成器逐个跑三遍比对。
"""
from __future__ import annotations

from framework import DEFAULT_SEED, collect_samples
from test_p1_audit_chain import _generate_delete, _generate_tamper, _generate_writes
from test_p2_masking import _generate as _generate_masking
from test_p3_idempotency import _generate as _generate_idempotency
from test_p4_state_machine import _generate as _generate_transitions
from test_p5_threshold import _generate as _generate_jitter
from test_p6_numeric import (
    _generate_money,
    _generate_weigh,
)

_GENERATORS = (
    ("P1_write", _generate_writes),
    ("P1_tamper", _generate_tamper),
    ("P1_delete", _generate_delete),
    ("P2_mask", _generate_masking),
    ("P3_idem", _generate_idempotency),
    ("P4_state", _generate_transitions),
    ("P5_jitter", _generate_jitter),
    ("P6_weigh", _generate_weigh),
    ("P6_money", _generate_money),
)


def test_实际属性生成器同种子三次输出一致():
    for name, generate in _GENERATORS:
        runs = [collect_samples(generate, seed=DEFAULT_SEED, cases=8)
                for _ in range(3)]
        assert runs[0] == runs[1] == runs[2], f"{name} 生成器不可复现"
