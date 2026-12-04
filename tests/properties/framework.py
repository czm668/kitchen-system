# -*- coding: utf-8 -*-
"""零依赖属性测试框架（C1）。

## 为什么不用 hypothesis

`pyproject.toml` 的运行时 `dependencies = []`，test 组只有 pytest。属性测试
只需要三件事：**固定种子、生成器、失败时打印反例**，标准库足够。引入
hypothesis 会改依赖与 CI 安装步骤，离线环境还可能装不上。

## 三条硬口径

1. **随机源只用 `random.Random(seed)`**：不碰 `random` 全局状态，因此同一
   种子连跑多少次都得到同一批输入，也不会污染其他测试的随机序列。
2. **失败必须可复现**：异常信息里带属性名、种子、第几个用例、最近 3 个输入
   样本、断言失败的文件:行号。有这五项就足够现场定位，不追求完整 shrinking。
3. **生成器只产合法输入**：非法输入的「应被拒绝」单独写成断言，避免生成器
   自己制造假失败（契约 §9 T-2）。

## 用法

    from framework import run_property

    def generate(rng):
        return [rng.randint(0, 9) for _ in range(rng.randint(1, 5))]

    def check(sample):
        assert sum(sample) >= 0

    def test_非负和():
        run_property("P0_非负和", generate, check, seed=20261204, cases=200)

失败时抛 `PropertyFailed`（AssertionError 子类），pytest 直接显示完整反例。
"""
from __future__ import annotations

import random
import traceback
from collections import deque
from collections.abc import Callable
from typing import Any

#: 默认用例数（契约 §5：每条属性 ≥200 例）
DEFAULT_CASES = 200

#: P1 的「组」数（契约允许降到 ≥100；每组内含多次写入）
AUDIT_CASES = 120

#: 全项目统一的默认种子。改种子只需改这一处，或在用例里显式传 seed。
DEFAULT_SEED = 20261204

Generator = Callable[[random.Random], Any]
Check = Callable[[Any], None]


class PropertyFailed(AssertionError):
    """属性失败。信息里固定包含：属性名 / 种子 / 用例序号 / 样本 / 失败位置。"""


def _assert_location(exc: BaseException) -> str:
    """取断言失败的最内层用户代码位置（`文件:行 in 函数`）。"""
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "（无 traceback）"
    frame = frames[-1]
    return f"{frame.filename}:{frame.lineno} in {frame.name}"


def _short(value: Any, limit: int = 500) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + f"…（共 {len(text)} 字符）"


def run_property(
    name: str,
    generate: Generator,
    check: Check,
    *,
    seed: int = DEFAULT_SEED,
    cases: int = DEFAULT_CASES,
) -> int:
    """跑一条属性，返回实际执行的用例数。

    `generate(rng)` 只能用传入的 rng；`check(sample)` 用普通 assert。失败时抛
    `PropertyFailed`，并附带最近 3 个样本（契约 §2 T2 的简化版 shrinking）。
    """
    if cases < 1:
        raise ValueError("cases 至少为 1")
    rng = random.Random(seed)
    recent: deque[tuple[int, Any]] = deque(maxlen=3)
    for index in range(cases):
        try:
            sample = generate(rng)
        except Exception as exc:  # noqa: BLE001 - 生成器异常同样要带种子与位置
            raise PropertyFailed(_failure_text(
                name, seed, index, recent, exc, _assert_location(exc),
            )) from exc
        recent.append((index, sample))
        try:
            check(sample)
        except Exception as exc:  # noqa: BLE001 - 属性失败要包住任意断言/领域异常
            raise PropertyFailed(_failure_text(
                name, seed, index, recent, exc, _assert_location(exc),
            )) from exc
    return cases


def collect_samples(
    generate: Generator,
    *,
    seed: int = DEFAULT_SEED,
    cases: int = DEFAULT_CASES,
) -> list[Any]:
    """只收集样本，供「同种子三次一致」的零 flaky 自检使用。"""
    rng = random.Random(seed)
    return [generate(rng) for _ in range(cases)]


def _failure_text(
    name: str,
    seed: int,
    index: int,
    recent: deque[tuple[int, Any]],
    exc: BaseException,
    location: str,
) -> str:
    lines = [
        f"属性失败：{name}",
        f"  种子：{seed}",
        f"  用例序号：{index}（从 0 开始，共运行到第 {index + 1} 个）",
        f"  断言失败位置：{location}",
        f"  原因：{type(exc).__name__}: {exc}",
        "  最近输入样本（最多 3 个，含失败样本）：",
    ]
    for sample_index, sample in recent:
        mark = "  ← 失败" if sample_index == index else ""
        lines.append(f"    #{sample_index}: {_short(sample)}{mark}")
    lines.append("  复现：用同一 seed 重跑该测试；要缩小样本请直接改 generate 的随机范围。")
    return "\n".join(lines)
