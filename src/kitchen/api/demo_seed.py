# -*- coding: utf-8 -*-
"""演示数据装配：内置仿真采样帧 + 「生成演示订单」的种子逻辑。

从 `api/state.py` 拆出（阶段 2 结构优化）。`AppState.demo` 仍持有一个实例，
行为与文案不变；`AppState` 通过构造参数注入，不反向依赖 state 模块。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

if TYPE_CHECKING:  # 只用于类型标注，避免与 state 模块循环导入
    from .state import AppState

log = logging.getLogger("kitchen.api.demo_seed")

__all__ = ["DemoSeed"]


class DemoSeed:
    """演示数据装配。

    真实部署里这些来自 MySQL 种子 + 小程序下单；演示环境需要「一打开就有东西看」。
    **刻意不随机**：每次启动看到同一批订单，答辩演练时不会「昨天还有的那个单呢」。
    """

    def __init__(self, state: AppState) -> None:
        self.state = state
        self._profile = None
        self._orders: list[int] = []
        self._vision_frames = 0
        try:
            from ..sim import KitchenSimProfile
            from pathlib import Path as _Path

            path = _Path(__file__).resolve().parents[3] / "fixtures" / "kitchen_sim_profiles.json"
            if path.exists():
                self._profile = KitchenSimProfile.from_file(path)
        except Exception as exc:  # noqa: BLE001 - 仿真档位缺失不该让 API 起不来
            log.warning("仿真档位装载失败（将用固定基线）：%s", exc)

    def frame(self, moment: float) -> dict[str, float]:
        if self._profile is not None:
            try:
                return self._profile.sample_all(moment)
            except Exception as exc:  # noqa: BLE001
                log.warning("仿真采样失败，回落到基线：%s", exc)
        return {
            "t": 24.0, "h": 55.0, "gas_level": 0.06, "hood_temp": 60.0,
            "sterilize_temp": 40.0, "fridge_temp": 4.0, "freezer_temp": -18.0,
            "sample_temp": 3.0, "sct_current": 0.6, "weight_g": 100.0,
            "flame_a": 0.0, "flame_b": 0.0,
        }

    def seed_orders(self, dish_codes: Sequence[str] = ()) -> dict[str, Any]:
        """下一批演示订单。`dish_codes` 为空时按菜谱里前三个菜各下一份。"""
        state = self.state
        if not state.demo_enabled:
            raise PermissionError("演示写入已关闭；仅限显式启用的非生产演示环境")
        dishes = [d for d in state.repo.dishes() if d.enabled and not d.sold_out]
        if not dishes:
            return {"created": 0, "note": "没有可售菜品"}
        wanted = list(dish_codes) or [dish.code for dish in dishes[:3]]
        created: list[int] = []
        skipped: list[str] = []
        for code in wanted:
            try:
                dish = state.repo.dish_by_code(code)
                order = state.orders.place_order(
                    items=[(dish.id, 1)],
                    source="miniapp",
                    channel="miniapp",
                )
            except Exception as exc:  # noqa: BLE001
                # **沽清/停售不该让整批失败**：种子里本来就有一道沽清菜，
                # 前端点「生成演示订单」得到 400 是纯坑。
                skipped.append(f"{code}: {exc}")
                continue
            created.append(order.id)
            self._orders.append(order.id)
        state.emit("order", {"created": created, "source": "demo-seed"})
        return {"created": len(created), "order_ids": created, "skipped": skipped}

    def snapshot(self) -> dict[str, Any]:
        return {
            "orders": list(self._orders),
            "sim_profile": self._profile is not None,
            "vision_frames": self._vision_frames,
        }
