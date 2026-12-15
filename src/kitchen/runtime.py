# -*- coding: utf-8 -*-
"""端侧运行时：配置 → 规则 → 按本地时间切档 → 判定 → 产出「动作 + 工单」。

## 这一层存在的理由

前面的模块各自只解决一件事：`config_store` 管缓存、`schedule` 算档位、
`loader` 转规则、`engine` 判一帧。把它们的装配顺序交给每个调用方自己写，
就会出现三种「各自都写对了、合起来错」的形态：

1. **切档时重新 `set_rules()`**：规则集一变，去抖计时全部归零，10 分钟温升
   窗口也被裁剪。表现是「每次到点切档，判定就晚几分钟才生效」；
2. **档位只在启动时算一次**：跑久了档位不跟着时间走，22:00 收档了设备还以为
   在营业，阈值 280℃ 只播语音——安全漏洞；
3. **配置下发后只更新阈值不更新档位表**：新排班第二天不生效，得重启设备。

所以装配顺序**写死在这一层**，调用方只调 `tick()`：

```
配置变更 → set_rules(全量规则) + set_dataset()
每一帧 → 按本地时间算档位 → 变了才 set_profile() → engine.evaluate()
       → verdicts 汇总成 (actions, tickets)
```

## 「开机第一次 tick 之前不知道档位」怎么办

构造函数里就把档位算好（用注入时钟）。如果这时是 03:00，档位就是 `closed`
（最严档）——设备冷启动不该假设自己在营业。

## 为什么动作名要在装载期校验

`kitchen_rules.json` 里写错一个 `fan_on` → `fanOn`，引擎照常判定、照常上报，
只是 `InterlockController` 永远找不到这个动作，**继电器永远不动**。设备看起来
在正常工作（有告警、有播报），实际最关键的联锁动作从来没执行过。这类问题在
现场排查一次的成本远超在装载期抛个异常。
"""
from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from threading import RLock
from typing import Any

from .channels import ACTION_BINDINGS
from .rules.config_store import KitchenConfig
from .rules.engine import RuleEngine, Verdict
from .rules.loader import load_rows
from .rules.model import Rule, RuleError
from .rules.schedule import ProfileSchedule
from .safety.flame import FlameGuard, VISION_NO_PERSON

log = logging.getLogger("kitchen.runtime")

__all__ = ["KitchenRuntime", "RuntimeConfigError", "TickResult"]


class RuntimeConfigError(ValueError):
    """运行时装配错误（与内建 RuntimeError 区分，避免名字冲突带来的困惑）。"""


@dataclass(frozen=True)
class TickResult:
    """一帧判定的完整结果。调用方不需要自己拼档位和工单。"""

    profile: str
    previous_profile: str | None
    profile_changed: bool
    verdicts: tuple[Verdict, ...] = ()
    actions: tuple[str, ...] = ()     # 去重后的动作，直接交给互锁层
    tickets: tuple[str, ...] = ()     # 要开的工单类型（A4 落库）

    @property
    def empty(self) -> bool:
        return not self.verdicts and not self.profile_changed

    def to_payload(self, device_id: str = "", ts: int | None = None) -> dict:
        body: dict[str, Any] = {
            "profile": self.profile,
            "profile_changed": self.profile_changed,
            "events": [verdict.to_payload(device_id, ts) for verdict in self.verdicts],
        }
        if self.previous_profile and self.profile_changed:
            body["previous_profile"] = self.previous_profile
        if self.actions:
            body["actions"] = list(self.actions)
        if self.tickets:
            body["tickets"] = list(self.tickets)
        return body


class KitchenRuntime:
    """端侧一站式运行时（规则判定由 `RuleEngine` 锁保护，配置热更新串行）。"""

    #: #2 的档位语义只在厨房场景成立；其它场景不带档位表时按「无档位」跑
    SCHEDULE_METRIC = "hood_temp"

    def __init__(
        self,
        config: KitchenConfig,
        *,
        scenario_rules: Mapping[str, Mapping[str, Any]] | None = None,
        device_id: str = "",
        default_duration_sec: float = 3.0,
        cooldown_sec: float = 60.0,
        boot_grace_sec: float = 0.0,
        clock=None,
        wall_clock=None,
        validate_profiles: bool = True,
        card_lookup=None,
        vision_timeout_sec: float = 30.0,
    ) -> None:
        self.config = config
        # 不传就用配置自带的动作语义。传了以参数为准（单测要故意写错动作名时用）。
        # 默认值必须是 config 里的，不能是空字典：空字典 = 动作全空 = 告警照报
        # 但继电器永不动，而且不报错。
        self.scenario_rules = dict(
            config.scenario_rules if scenario_rules is None else scenario_rules
        )
        self.device_id = device_id
        self._config_lock = RLock()
        self._wall_clock = wall_clock or time.time
        self.engine = RuleEngine(
            device_id=device_id,
            default_duration_sec=default_duration_sec,
            cooldown_sec=cooldown_sec,
            boot_grace_sec=boot_grace_sec,
            clock=clock,
            wall_clock=self._wall_clock,
            dataset=config.dataset,
        )
        self._disabled: list[Rule] = []
        self._previous_profile: str | None = None
        #: 人工接管档位（POST /api/profile）。None = 跟随排班表自动切档；
        #: 非 None = 排班表被覆盖，直到显式交还（set_profile_manual(None)）。
        #: 不加这个字段，手动切档会在下一帧被 tick() 的排班重算悄悄冲掉——
        #: 前端显示收档、引擎实际在营业，这种不一致在安全系统里是致命的。
        self._manual_profile: str | None = None
        self._validate_profiles = validate_profiles
        self._load_rules()
        # #3 明火离人的视觉信号入口。设计上 base 层就该持有一个 guard：
        # resilience 的降级报告读 `runtime.flame_guard.vision_health()`，
        # 之前从未装配，导致那条链路永远是「未接入」。
        # 未喂过视觉时 vision_frame() 返回「有人」——网络抖动不会误关阀。
        self.flame_guard = FlameGuard(
            self.engine,
            card_lookup=card_lookup or (lambda _uid: None),
            clock=clock,
            vision_timeout_sec=vision_timeout_sec,
        )
        # 冷启动先按本地时间定档，之后再跟时间走（不假设自己在营业）
        self.engine.set_profile(config.schedule.profile_at(self._wall_clock()))

    # ---------------------------------------------------------------- 装载
    def _load_rules(self) -> None:
        """装全量规则（含所有档位），档位切换只改 `set_profile`，不重装。

        重装的代价见模块 docstring 第 1 条：去抖计时归零 + 窗口裁剪。
        """
        active, disabled = self._prepare_rules(self.config)
        self.engine.set_rules(active)
        self.engine.set_dataset(self.config.dataset)
        self._disabled = disabled

    def _prepare_rules(self, config: KitchenConfig) -> tuple[list[Rule], list[Rule]]:
        rows = config.rows_for()
        active, disabled = load_rows(rows, scenario_rules=self.scenario_rules)
        self._assert_actions_known(active)
        if self._validate_profiles:
            self._assert_profiles_known(active, config)
        return active, disabled

    def _assert_actions_known(self, rules: Sequence[Rule]) -> None:
        known = set(ACTION_BINDINGS)
        problems: list[str] = []
        for rule in rules:
            for action in rule.actions:
                if action not in known:
                    problems.append(f"{rule.id}（{rule.metric}）写了未知动作 {action!r}")
        if problems:
            raise RuntimeConfigError(
                "规则动作名不合法（引擎会照常判定，但互锁层永远找不到这个动作）：\n- "
                + "\n- ".join(problems)
                + f"\n允许的动作：{sorted(known)}"
            )

    def _assert_profiles_known(self, rules: Sequence[Rule], config: KitchenConfig) -> None:
        """档位表的每个档位都必须有规则，否则切过去等于「一条都不判」。"""
        known = {rule.profile for rule in rules if rule.profile_kind == "tier"}
        if not known:
            return  # 这套配置不含档位规则，档位表不参与判定，不校验
        try:
            config.schedule.validate(known)
        except Exception as exc:  # ScheduleError → 统一成本层的错误
            raise RuntimeConfigError(
                f"档位表与规则集不一致：{exc}"
            ) from exc

    # ---------------------------------------------------------------- 配置热更新
    def apply_config(self, config: KitchenConfig) -> bool:
        """服务端下发新配置。规则集真的变了才重装，否则只切档位。

        返回是否重装了规则（便于调用方决定要不要记一条审计）。
        """
        with self._config_lock:
            active, disabled = self._prepare_rules(config)
            current_active = self.engine.get_rules(include_disabled=True)
            reloaded = (
                tuple(active) != tuple(current_active)
                or tuple(disabled) != tuple(self._disabled)
            )
            profile = (
                self._manual_profile if self._manual_profile is not None
                else config.schedule.profile_at(self._wall_clock())
            )
            if reloaded:
                self.engine.set_rules(active)
            self.config = config
            if reloaded:
                self._disabled = disabled
            self.engine.set_dataset(config.dataset)
            self.engine.set_profile(profile)
            log.info("配置更新：%s（重装规则=%s）", config.describe(), reloaded)
            return reloaded

    # ---------------------------------------------------------------- 判定
    @property
    def manual_profile(self) -> str | None:
        """当前人工接管的档位（None = 排班自动）。只读观测。"""
        return self._manual_profile

    def tier_profiles(self) -> set[str]:
        """规则集里出现过的档位（营业/备餐/收档）。人工切档的合法性来源。"""
        return {
            rule.profile for rule in self.engine.get_rules()
            if rule.profile_kind == "tier" and rule.profile is not None
        }

    def set_profile_manual(self, profile: str | None) -> str:
        """人工接管/交还档位。立即生效（不等下一帧 tick）。

        - `profile=None`：交还排班自动，档位立刻回到排班表当前应得的档位；
        - 其它值：必须是规则集里出现过的档位，否则 `RuleError`——切到
          一个没有规则的档位等于「一条都不判」，比拒绝执行危险得多。

        返回切档前的档位（审计的 before 用）。不触发判定，调用方要
        「切完立刻重判」就紧接着 `tick()` 一帧（见 `api/actions.set_profile`）。
        """
        if profile is not None:
            known = self.tier_profiles()
            if profile not in known:
                raise RuleError(
                    f"未知档位 {profile!r}，规则集支持：{sorted(known) or '（无档位规则）'}"
                )
        with self._config_lock:
            previous = self.engine.profile
            self._manual_profile = profile
            wanted = (
                profile if profile is not None
                else self.config.schedule.profile_at(self._wall_clock())
            )
            if wanted != previous:
                self.engine.set_profile(wanted)
                log.info("档位人工切换：%s → %s（manual=%s）",
                         previous or "-", wanted or "-", profile or "-")
        return previous

    def profile_at(self, now: float | None = None) -> str:
        """排班表当前应得的档位（不受人工接管影响，接管横幅对比用）。"""
        return self.config.schedule.profile_at(self._wall_clock() if now is None else now)

    def tick(
        self,
        metrics: Mapping[str, float],
        now: float | None = None,
        *,
        raw_metrics: Mapping[str, float] | None = None,
        wall_epoch: float | None = None,
    ) -> TickResult:
        """喂一帧遥测，返回本次结果（含本次是否切了档）。

        **两根时间轴**：`now` 是单调秒，只给规则窗口做去抖；`wall_epoch` 是
        业务时间，档位表按「几点几分、星期几」切档，必须用 epoch 秒。以前
        `profile_at()` 拿到的是单调秒（开机几百秒 = 1970-01-01 00:0x），于是
        永远落在闭店档——档位表写了等于没写。
        """
        moment = None if now is None else float(now)
        # now 可能来自 time.monotonic()；没有显式 wall_epoch 时必须另读墙钟，
        # 不能把开机后经过的秒数拿去猜“现在是几点”。
        wall_now = float(wall_epoch) if wall_epoch is not None else self._wall_clock()
        # 人工接管优先：排班表算出来的档位只在「无接管」时生效。
        # 接管期间排班照样在算（snapshot 的 schedule_profile），但只记录不执行。
        if self._manual_profile is not None:
            wanted = self._manual_profile
        else:
            wanted = self.config.schedule.profile_at(wall_now)
        previous = self.engine.profile
        changed = wanted != previous
        if changed:
            self.engine.set_profile(wanted)
        # 视觉信号注入：调用方没显式给 `vision_no_person` 时用守卫当前值。
        # 显式给了（单测/回放）就尊重调用方——这是既有 feed() 玩法的兼容点。
        merged = dict(metrics)
        merged.setdefault(VISION_NO_PERSON, self.flame_guard.vision_frame()[VISION_NO_PERSON])
        verdicts = self.engine.evaluate(merged, now=moment, raw_metrics=raw_metrics)
        if changed:
            self._previous_profile = previous
            log.info("档位切换：%s → %s", previous or "-", wanted)
        return TickResult(
            profile=wanted,
            previous_profile=previous if changed else None,
            profile_changed=changed,
            verdicts=tuple(verdicts),
            actions=_dedup(
                action for verdict in verdicts for action in verdict.actions
            ),
            tickets=_dedup(verdict.ticket for verdict in verdicts if verdict.ticket),
        )

    def next_wakeup(self, now: float | None = None) -> float | None:
        """下一次需要重新判定的时刻（档位切换点）。

        端侧用它在切换时刻唤醒一次，而不是每秒轮询档位表——ESP32 常态是
        「采集时醒、其余时间睡」，多一个每秒轮询会直接把电池/发热预算吃光。
        """
        return self.config.schedule.next_change(
            self._wall_clock() if now is None else now
        )

    # ---------------------------------------------------------------- 观测
    def snapshot(self) -> dict:
        body = self.engine.snapshot()
        body.update({
            "device_id": self.device_id,
            "profile": self.engine.profile,
            "manual_profile": self._manual_profile,
            "schedule_profile": self.config.schedule.profile_at(self._wall_clock()),
            "profile_slots": [slot.describe() for slot in self.config.schedule.slots],
            "profile_default": self.config.schedule.default,
            "config_source": self.config.source,
            "config_version": self.config.version,
            "config_degraded": self.config.degraded,
            "disabled_rules": [rule.id for rule in self._disabled],
        })
        return body

    def ack(self, rule_id: str, reviewer: str):
        return self.engine.ack(rule_id, reviewer)

    def ack_all(self, reviewer: str):
        return self.engine.ack_all(reviewer)


def _dedup(items) -> tuple[str, ...]:
    """保序去重：多个规则命中同一动作时只下发一次（幂等，但别刷屏）。"""
    seen: dict[str, None] = {}
    for item in items:
        seen.setdefault(str(item), None)
    return tuple(seen)
