# -*- coding: utf-8 -*-
"""顾客档案 / 画像服务（A11 扩展模块）。

职责：匿名档案绑定（标签走白名单）、订单事实聚合、画像生成与 LLM 调用审计。
**只出统计，不出身份**——画像事实全部来自订单域的派生量，不自己存一份价格或
姓名/手机号。写操作一律经 `save_profile()` 落 journal。

本类由 `GuestService` 组合使用，与客诉 / 补偿服务共享同一实例状态。
"""
from __future__ import annotations

import logging
from typing import Any, Iterable

from kitchen.domain import NotFoundError

from .llm import TAGS, llm_run_row, run_guarded
from .models import GuestError, GuestProfile
from .service_base import GuestServiceBase

log = logging.getLogger("kitchen.guest")


class ProfileService(GuestServiceBase):
    """档案与画像。挂在 `AppState.guest`，由 `GuestService` 组合。"""

    # ------------------------------------------------------------ 档案 / 画像
    def bind(self, guest_key: str, tags: Iterable[str] = ()) -> GuestProfile:
        """开桌时绑定档案。`tags` 只收白名单（忌口/过敏标签不能让前端乱传）。"""
        key = str(guest_key or "").strip()
        if not key or len(key) > 64:
            raise GuestError("guest_key 缺失或过长")
        profile = self._profiles.get(key)
        if profile is None:
            profile = GuestProfile(
                guest_key=key,
                created_at=self.state.to_datetime().isoformat(timespec="seconds"),
            )
        cleaned = [t for t in {str(x).strip() for x in tags} if t in TAGS]
        if cleaned:
            profile.tags = sorted(set(profile.tags) | set(cleaned))
        self.save_profile(profile)
        return profile

    def profile(self, guest_key: str) -> GuestProfile:
        found = self._profiles.get(str(guest_key or ""))
        if found is None:
            raise NotFoundError("没有该顾客档案，请先开桌")
        return found

    def stats_of(self, guest_key: str) -> dict[str, Any]:
        """从订单聚合画像事实。**只出统计，不出身份**。"""
        orders = [o for o in self.state.orders.orders()
                  if o.guest_key == str(guest_key)]
        counter: dict[str, int] = {}
        hours: list[int] = []
        urge_total = 0
        amount = 0.0
        for order in orders:
            amount += order.amount
            if order.created_at:
                hours.append(order.created_at.hour)
            for item in order.items:
                counter[item.dish_name] = counter.get(item.dish_name, 0) + item.qty
                urge_total += item.urge_count
        top = [name for name, _ in sorted(counter.items(),
                                          key=lambda kv: (-kv[1], kv[0]))[:3]]
        lunch = sum(1 for h in hours if 10 <= h < 15)
        dinner = sum(1 for h in hours if 17 <= h < 22)
        daypart = "午餐" if lunch > dinner else ("晚餐" if dinner > lunch else "")
        return {
            "order_count": len(orders), "top_dishes": top, "daypart": daypart,
            "urge_total": urge_total,
            "complaint_count": self._complaint_count(guest_key),
            "total_amount": round(amount, 2),
            "tags": list(self._profiles.get(str(guest_key), GuestProfile("")).tags),
            "text": "",
        }

    def _complaint_count(self, guest_key: str) -> int:
        return sum(1 for c in self._complaints.values()
                   if c.guest_key == str(guest_key))

    def portrait(self, guest_key: str, *, refresh: bool = False) -> dict[str, Any]:
        """生成/读缓存画像。样本不足时 AI 层会明确输出「样本不足」。"""
        profile = self.profile(guest_key)
        stats = self.stats_of(guest_key)
        if profile.portrait and not refresh:
            return {"portrait": profile.portrait, "mode": profile.portrait_mode,
                    "updated_at": profile.portrait_updated_at,
                    "facts": stats, "cached": True}
        result = run_guarded(self.provider, "profile", stats)
        self._record_llm_run(result, "ok")
        profile.portrait = result.summary
        profile.portrait_mode = result.mode
        profile.portrait_updated_at = self.state.to_datetime().isoformat(timespec="seconds")
        self.save_profile(profile)
        return {"portrait": result.summary, "mode": result.mode,
                "updated_at": profile.portrait_updated_at,
                "facts": stats, "cached": False,
                "ai": result.to_dict()}

    def _record_llm_run(self, result, status: str, error: str = "") -> None:
        self._llm_runs.append({
            **llm_run_row(result, status=status, error=error),
            "ts": self.state.to_datetime().isoformat(timespec="seconds"),
        })
        if len(self._llm_runs) > 200:      # 定长，防止长跑内存无界增长
            del self._llm_runs[:-200]

    def llm_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self._llm_runs[-max(1, int(limit)):])

    def profile_view(self, guest_key: str, *, refresh: bool = False) -> dict[str, Any]:
        profile = self.profile(guest_key)
        return {"profile": profile.to_dict(),
                "portrait": self.portrait(guest_key, refresh=refresh),
                "complaints": [self._view(c) for c in self.complaints_of(guest_key)],
                "privacy_note": "本机匿名档案，仅聚合订单统计，不含姓名/手机号/openid"}
