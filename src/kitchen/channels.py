# -*- coding: utf-8 -*-
"""后厨场景「执行对象映射层」（P1 / T2 可运行实现）。

契约依据：素材库 `docs/kitchen-contract.md` §2.1–§2.6、本工程 `scenarios/kitchen.json` 的
`drivers[relay3ch|signal].actions / states`。

这个模块解决的不是「怎么发 MQTT」，而是**防止把动作发错执行对象**：
- 6 个三通道动作各自绑定唯一通道，业务代码一律通过 `validate_routing` /
  `InterlockController.request` 取绑定，禁止直写 GPIO / channel 号；
- 「关燃气阀」(CH1) 与「切工位插座」(CH3) 动作名不同、通道不同，
  交叉映射在映射层就被拒绝，不会等到继电器动作才出事；
- 互锁优先级、闩锁（任一触发即开、全部恢复才关）、人工确认、CH3 失效安全
  与 Web+TFT 双通道复核统一在这里裁决（契约 §2.3 / §2.4 / §1.4）。

设计约束：
- 纯标准库、纯函数为主，不连数据库、不发 MQTT、不读 .env，便于单测；
- 不依赖旧工程 kernel/、不连数据库、不引用 mingchu 场景；
- 声光走独立 GPIO，不占 CH1–CH3（契约 §2.5）；语音由电脑端播放，不占端侧 GPIO。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from functools import wraps
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

# kitchen.json 中 relay3ch 绑定的设备；commands 表无 scenario 列，靠设备归属隔离（§2.6）
RELAY_DEVICE_ID = "kitchen-node-01"


class Channel(str, Enum):
    """执行末端。GPIO_SIGNAL 是独立通道，不参与三路互锁。"""

    CH1 = "CH1"  # 燃气电磁阀（5V 常闭，继电器 CH1）
    CH2 = "CH2"  # 排风扇逻辑互锁通道（GPIO41 直控低电平驱动板）
    CH3 = "CH3"  # 工位插座电源（继电器 CH3）
    GPIO_SIGNAL = "GPIO_SIGNAL"  # 声光（语音改为电脑端播放）


RELAY_CHANNELS: tuple[Channel, ...] = (Channel.CH1, Channel.CH2, Channel.CH3)
ALL_CHANNELS: tuple[Channel, ...] = (*RELAY_CHANNELS, Channel.GPIO_SIGNAL)

# 互锁优先级（契约 §2.3）：数值越小优先级越高
PRIORITY_GAS_LEAK = 0            # P0 燃气泄漏 #1
PRIORITY_FLAME_UNATTENDED = 1    # P1 明火离人 #3
PRIORITY_HOOD_HEAT = 2           # P2 排烟积热 #2
PRIORITY_VISION_VIOLATION = 3    # P3 视觉违规 #16
# 契约 §2.3 只排到 P3。下面两档是 A2 阶段新增的**辅助触发源**：它们只共用
# CH2 排风与声光，从不驱动 CH1 燃气阀、也不切 CH3 工位电，所以插在 P3 之后
# 不改变契约里四档的相对顺序，也不会让设备类异常压过安全类异常。
PRIORITY_EQUIPMENT = 4           # P4 设备类异常 #5/#6/#15（冷链、留样柜、消毒柜）
PRIORITY_ENV_COMFORT = 5         # P5 环境舒适 #7 温湿度（辅助展示，最低）
PRIORITY_MANUAL = 99             # 人工/未知触发源，最低优先级

# 互锁通道状态（契约 §1.4）
NORMAL = "normal"
LATCHED = "latched"
RELEASING = "releasing"
MANUAL_RESET_REQUIRED = "manual_reset_required"
DEGRADED = "degraded"
_CHANNEL_STATES = frozenset({NORMAL, LATCHED, RELEASING, MANUAL_RESET_REQUIRED, DEGRADED})


class ActuationError(ValueError):
    """执行映射/裁决失败的基类。"""


class UnknownActionError(ActuationError):
    """动作未在映射层登记（含 mingchu 的 valve_close 等跨场景动作名）。"""


class MisrouteError(ActuationError):
    """动作 → 通道 / 设备不一致，属于防误发硬拦截。"""


class InterlockBlocked(ActuationError):
    """互锁条件未满足：人工确认、触发源未全恢复、双通道复核、断网降级。"""


@dataclass(frozen=True)
class ActionBinding:
    """动作到执行对象的唯一绑定。"""

    action: str
    channel: Channel
    state_key: str
    state_value: str
    kind: str  # trip=触发保护 / restore=恢复 / signal=独立 GPIO
    label: str = ""
    device_id: str = RELAY_DEVICE_ID
    manual_confirm: bool = False  # 恢复动作是否需要人工确认（契约 §2.3 ③）

    @property
    def is_restore(self) -> bool:
        return self.kind == "restore"

    @property
    def is_signal(self) -> bool:
        return self.kind == "signal"

    def state_effect(self) -> dict[str, str]:
        """动作成功后回写 devices.state 的效果，必须与 kitchen.json 的 states 一致。"""
        return {self.state_key: self.state_value}


def _bindings() -> dict[str, ActionBinding]:
    rows = (
        # action, channel, state_key, state_value, kind, label
        ("gas_valve_close", Channel.CH1, "gas_valve", "closed", "trip", "关闭燃气电磁阀"),
        ("gas_valve_open", Channel.CH1, "gas_valve", "open", "restore", "开启燃气电磁阀"),
        ("fan_on", Channel.CH2, "fan", "on", "trip", "启动排风"),
        ("fan_off", Channel.CH2, "fan", "off", "restore", "停止排风"),
        ("power_cut", Channel.CH3, "station_power", "cut", "trip", "切断工位插座"),
        ("power_restore", Channel.CH3, "station_power", "on", "restore", "恢复工位插座"),
        # 独立 GPIO：不占三通道，不受互锁优先级抑制（§2.5 / §2.3 ④）
        ("alarm_light_on", Channel.GPIO_SIGNAL, "alarm_light", "on", "signal", "声光报警开"),
        ("alarm_light_off", Channel.GPIO_SIGNAL, "alarm_light", "off", "signal", "声光报警关"),
        ("voice_play", Channel.GPIO_SIGNAL, "voice", "played", "signal", "语音播报"),
    )
    result: dict[str, ActionBinding] = {}
    for action, channel, key, value, kind, label in rows:
        result[action] = ActionBinding(
            action=action,
            channel=channel,
            state_key=key,
            state_value=value,
            kind=kind,
            label=label,
            # 三通道恢复动作一律需人工确认；声光开关不需要
            manual_confirm=(kind == "restore"),
        )
    return result


ACTION_BINDINGS: dict[str, ActionBinding] = _bindings()
RELAY_ACTIONS: tuple[str, ...] = tuple(
    action for action, binding in ACTION_BINDINGS.items() if not binding.is_signal
)
SIGNAL_ACTIONS: tuple[str, ...] = tuple(
    action for action, binding in ACTION_BINDINGS.items() if binding.is_signal
)


def resolve_action(action: str) -> ActionBinding:
    """按动作名取唯一绑定；未登记动作直接抛错（禁止隐式兜底到别的通道）。"""
    binding = ACTION_BINDINGS.get(str(action).strip())
    if binding is None:
        raise UnknownActionError(
            f"动作 {action!r} 未在执行对象映射层登记；"
            f"kitchen 场景可用动作：{sorted(ACTION_BINDINGS)}"
        )
    return binding


def validate_routing(
    action: str,
    channel: Channel | str | None = None,
    device_id: str | None = None,
    scenario: str = "kitchen",
) -> ActionBinding:
    """无状态防误发校验：场景 → 动作 → 通道 → 设备四者必须一致。

    供命令下发、模拟器 ack 回放、固件出口共用。调用方传错 channel 或 device_id
    时抛 MisrouteError，而不是「尽量找一个能用的通道」。

    `scenario` 默认值 kitchen：mingchu / lab_safety 也有 `fan_on/fan_off`，
    但它们与 kitchen 的 CH2 排风不是同一套执行对象，跨场景复用映射层必须被拦截。
    """
    if str(scenario).strip() != "kitchen":
        raise MisrouteError(
            f"执行对象映射层只服务 kitchen 场景，收到 {scenario!r}；"
            f"旧场景动作不得经本映射层下发"
        )
    binding = resolve_action(action)
    if channel is not None and Channel(channel) != binding.channel:
        raise MisrouteError(
            f"动作 {action!r} 只能走 {binding.channel.value}，"
            f"收到 {Channel(channel).value}；跨通道下发已被拦截"
        )
    if device_id is not None and device_id != binding.device_id:
        raise MisrouteError(
            f"动作 {action!r} 归属设备 {binding.device_id}，收到 {device_id}"
        )
    return binding


def crosscheck_manifest(manifest) -> list[str]:
    """映射层与场景 manifest 双向核对，返回问题列表（空列表=通过）。

    双向：① 映射层每个动作都要在 manifest 声明且 states 一致；
    ② manifest 声明的动作必须都在映射层登记（防止新增动作绕过映射层）。
    这是 T2 的「三通道互不串路」在配置侧的兜底。
    """
    problems: list[str] = []
    declared: dict[str, tuple[str, dict]] = {}
    for driver in manifest.drivers:
        for action in driver.actions:
            declared[action] = (driver.id, dict(driver.states.get(action) or {}))

    for action, binding in ACTION_BINDINGS.items():
        if action not in declared:
            problems.append(f"映射层动作 {action} 未在 manifest 声明")
            continue
        driver_id, states = declared[action]
        if states != binding.state_effect():
            problems.append(
                f"{action} 的 states 不一致：映射层 {binding.state_effect()} / manifest {states}"
            )
        expected_driver = "signal" if binding.is_signal else "relay3ch"
        if driver_id != expected_driver:
            problems.append(f"{action} 应由 {expected_driver} 驱动声明，实际 {driver_id}")

    for action in declared:
        if action not in ACTION_BINDINGS:
            problems.append(f"manifest 动作 {action} 未在执行对象映射层登记")

    # 6 个三通道动作按「每通道 1 个触发 + 1 个恢复」分布，且不得挤占独立 GPIO
    channels = [ACTION_BINDINGS[a].channel for a in RELAY_ACTIONS]
    if set(channels) != set(RELAY_CHANNELS):
        problems.append("三通道动作未恰好覆盖 CH1–CH3")
    for channel in RELAY_CHANNELS:
        count = channels.count(channel)
        if count != 2:
            problems.append(
                f"{channel.value} 应有且仅有 2 个动作（trip/restore），实际 {count}"
            )
    if any(binding.channel is Channel.GPIO_SIGNAL for binding in ACTION_BINDINGS.values()
           if not binding.is_signal):
        problems.append("三通道动作被错误映射到独立 GPIO")
    if any(binding.channel in RELAY_CHANNELS for action, binding in ACTION_BINDINGS.items()
           if action in SIGNAL_ACTIONS):
        problems.append("声光动作占用了 CH1–CH3")

    return problems


@dataclass
class _ChannelLatch:
    """单通道闩锁：触发源集合 + 状态 + 人工复位复核记录。"""

    sources: dict[str, int] = field(default_factory=dict)  # source -> priority
    state: str = NORMAL
    reset_reviewers: set[str] = field(default_factory=set)
    changed_at: float = field(default_factory=time.time)
    trigger_history: list[str] = field(default_factory=list)
    revision: int = 0


class InterlockPersistenceError(OSError):
    """互锁写前日志损坏；必须人工核查，绝不能按正常状态继续。"""


def _synchronized(method):
    """控制器所有公开入口共用一把可重入锁，查询也不能撞见半次状态迁移。"""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapped


class InterlockController:
    """三通道互锁裁决器；可配置写前日志，避免触发后快照前崩溃丢闩锁。

    典型用法::

        ctrl = InterlockController()
        ctrl.request("gas_valve_close", source="gas_leak",
                     priority=PRIORITY_GAS_LEAK)          # 允许
        ctrl.request("fan_off", manual_confirmed=True)    # 抛 InterlockBlocked
        ctrl.note_recovered(Channel.CH1, "gas_leak")
        ctrl.request("gas_valve_open", manual_confirmed=True)  # 允许
    """

    def __init__(
        self,
        device_id: str = RELAY_DEVICE_ID,
        clock=time.time,
        *,
        journal_path: str | Path | None = None,
    ) -> None:
        self.device_id = device_id
        self._clock = clock
        self._lock = threading.RLock()
        self._channels: dict[Channel, _ChannelLatch] = {
            channel: _ChannelLatch(changed_at=float(clock())) for channel in RELAY_CHANNELS
        }
        self._degraded = False  # 断网降级（契约 §1.4 任一 → degraded）
        self._revision = 0
        self._journal_path = Path(journal_path) if journal_path is not None else None
        self._journal_records: list[dict[str, Any]] = []
        self._acknowledgements: dict[str, dict[str, Any]] = {}
        self._journal_error: str | None = None
        self._load_journal()

    @property
    @_synchronized
    def revision(self) -> int:
        return self._revision

    @property
    @_synchronized
    def degraded(self) -> bool:
        return self._degraded

    def _changed(self) -> None:
        revision = self._revision + 1
        channels = self._runtime_snapshot()
        for channel in self._channels:
            row = channels[channel.value]
            row["revision"] = revision
        try:
            self._append_journal({
                "kind": "state", "revision": revision,
                "degraded": self._degraded, "channels": channels,
                "acknowledgements": {
                    key: dict(value) for key, value in self._acknowledgements.items()
                },
                "ts": float(self._clock()),
            })
        except Exception as exc:
            self._journal_error = f"互锁状态日志写入失败：{exc}"
            self._fail_closed_unknown()
            if isinstance(exc, InterlockPersistenceError):
                raise
            raise InterlockPersistenceError(self._journal_error) from exc
        self._revision = revision
        for latch in self._channels.values():
            latch.revision = revision

    def _load_journal(self) -> None:
        path = self._journal_path
        if path is None:
            return
        high_path = Path(str(path) + ".high-water")
        try:
            high_water = 0
            if high_path.exists():
                raw_high = high_path.read_text(encoding="utf-8").strip()
                if not raw_high.isdigit():
                    raise ValueError("WAL 高水位非法")
                high_water = int(raw_high)
            if not path.exists():
                if high_water:
                    raise ValueError("WAL 高水位存在但日志缺失")
                return
            content = path.read_text(encoding="utf-8")
            if content and not content.endswith("\n"):
                raise ValueError("WAL 末行缺少换行，记录可能未写完")
            lines = content.splitlines()
            records: list[dict[str, Any]] = []
            previous = 0
            for line_no, line in enumerate(lines, 1):
                if not line.strip():
                    raise ValueError(f"第 {line_no} 行为空")
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError(f"第 {line_no} 行不是对象")
                revision = row.get("revision")
                if (isinstance(revision, bool) or not isinstance(revision, int)
                        or revision != previous + 1):
                    raise ValueError(f"第 {line_no} 行 revision 必须从 1 起逐条连续递增")
                kind = row.get("kind")
                if kind == "trip":
                    channel = Channel(row.get("channel"))
                    source = str(row.get("source") or "").strip()
                    priority = row.get("priority")
                    if not source or isinstance(priority, bool) or not isinstance(priority, int):
                        raise ValueError(f"第 {line_no} 行 trip 字段非法")
                    float(row.get("ts"))
                elif kind == "acknowledge":
                    channel = Channel(row.get("channel"))
                    if not str(row.get("reviewer") or "").strip():
                        raise ValueError(f"第 {line_no} 行缺少复核人")
                    if not str(row.get("event_detail") or "").strip():
                        raise ValueError(f"第 {line_no} 行缺少事件详情")
                    float(row.get("ts"))
                elif kind == "reset":
                    Channel(row.get("channel"))
                    float(row.get("ts"))
                elif kind == "state":
                    if not isinstance(row.get("degraded"), bool):
                        raise ValueError(f"第 {line_no} 行 state.degraded 非法")
                    channels = row.get("channels")
                    if not isinstance(channels, dict) or set(channels) != {
                        channel.value for channel in RELAY_CHANNELS
                    }:
                        raise ValueError(f"第 {line_no} 行 state.channels 非法")
                    for channel in RELAY_CHANNELS:
                        state_row = channels[channel.value]
                        if not isinstance(state_row, dict):
                            raise ValueError(f"第 {line_no} 行 {channel.value} 状态非法")
                        if state_row.get("state") not in _CHANNEL_STATES:
                            raise ValueError(f"第 {line_no} 行 {channel.value} 状态值非法")
                        sources = state_row.get("sources")
                        if not isinstance(sources, dict) or any(
                            not str(source).strip()
                            or isinstance(priority, bool)
                            or not isinstance(priority, int)
                            for source, priority in sources.items()
                        ):
                            raise ValueError(f"第 {line_no} 行 {channel.value} 触发源非法")
                        latch_revision = state_row.get("revision")
                        if (isinstance(latch_revision, bool)
                                or not isinstance(latch_revision, int)
                                or latch_revision != revision):
                            raise ValueError(f"第 {line_no} 行 {channel.value} revision 不一致")
                        if not isinstance(state_row.get("reset_reviewers"), list) or not isinstance(
                            state_row.get("trigger_history"), list
                        ):
                            raise ValueError(f"第 {line_no} 行 {channel.value} 复核或历史非法")
                        float(state_row.get("changed_at"))
                    acknowledgements = row.get("acknowledgements")
                    if not isinstance(acknowledgements, dict) or any(
                        not isinstance(record, dict)
                        for record in acknowledgements.values()
                    ):
                        raise ValueError(f"第 {line_no} 行 state.acknowledgements 非法")
                    float(row.get("ts"))
                else:
                    raise ValueError(f"第 {line_no} 行 kind 非法")
                previous = revision
                records.append(row)
            last_revision = records[-1]["revision"] if records else 0
            if high_path.exists() and high_water != last_revision:
                raise ValueError(f"WAL 尾部记录与高水位不一致：高水位 {high_water}，实际 {last_revision}")
            if not high_path.exists() and last_revision:
                self._write_high_water(last_revision)
            self._journal_records = records
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            self._journal_error = f"互锁写前日志损坏：{exc}"
            self._fail_closed_unknown()

    def _fail_closed_unknown(self) -> None:
        for latch in self._channels.values():
            latch.sources = {"restart_state_unknown": PRIORITY_MANUAL}
            latch.reset_reviewers.clear()
            latch.trigger_history.clear()
            latch.state = MANUAL_RESET_REQUIRED
            latch.changed_at = float(self._clock())
            latch.revision = self._revision

    def _write_high_water(self, revision: int) -> None:
        path = self._journal_path
        if path is None:
            return
        high_path = Path(str(path) + ".high-water")
        temporary = Path(str(high_path) + ".tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        with temporary.open("w", encoding="utf-8") as stream:
            stream.write(str(revision) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, high_path)
        self._fsync_directory(path.parent)

    def _append_journal(self, row: dict[str, Any]) -> None:
        path = self._journal_path
        if path is None:
            return
        if self._journal_error is not None:
            raise InterlockPersistenceError(self._journal_error)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._write_high_water(int(row["revision"]))
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            self._fsync_directory(path.parent)
        except OSError as exc:
            # 写失败可能已留下半行；宁可全通道待人工核查，也不能继续追加或放行。
            self._journal_error = f"互锁写前日志写入失败：{exc}"
            self._fail_closed_unknown()
            raise InterlockPersistenceError(self._journal_error) from exc
        self._journal_records.append(row)

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        if os.name == "nt":
            return
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _persist_trip(self, channel: Channel, source: str, priority: int) -> int:
        revision = self._revision + 1
        self._append_journal({
            "kind": "trip", "revision": revision,
            "channel": channel.value, "source": source, "priority": priority,
            "ts": float(self._clock()),
        })
        return revision

    def _persist_reset(self, channel: Channel) -> int:
        # reset 同样消耗 revision；不落 WAL 会让后续 trip 的 revision 出现空洞。
        revision = self._revision + 1
        self._append_journal({
            "kind": "reset", "revision": revision,
            "channel": channel.value, "ts": float(self._clock()),
        })
        return revision

    def _apply_reset(self, latch: _ChannelLatch) -> None:
        latch.sources.clear()
        latch.reset_reviewers.clear()
        latch.trigger_history.clear()
        latch.state = NORMAL
        latch.changed_at = float(self._clock())

    # ------------------------------------------------------------ 状态查询
    @_synchronized
    def channel_state(self, channel: Channel | str) -> str:
        latch = self._channels[Channel(channel)]
        return DEGRADED if self._degraded else latch.state

    @_synchronized
    def is_latched(self, channel: Channel | str) -> bool:
        return bool(self._channels[Channel(channel)].sources)

    @_synchronized
    def active_sources(self, channel: Channel | str) -> dict[str, int]:
        return dict(self._channels[Channel(channel)].sources)

    def _runtime_snapshot(self) -> dict[str, dict]:
        """持久化用快照：state 始终是底层闩锁状态，不叠加断网展示态。"""
        return {
            channel.value: {
                "state": latch.state,
                "sources": dict(latch.sources),
                "reset_reviewers": sorted(latch.reset_reviewers),
                "changed_at": round(latch.changed_at, 3),
                "trigger_history": list(latch.trigger_history),
                "revision": latch.revision,
            }
            for channel, latch in self._channels.items()
        }

    @_synchronized
    def snapshot(self) -> dict[str, dict]:
        """给日志 / 演示页用的只读快照。"""
        channels = self._runtime_snapshot()
        if self._degraded:
            for row in channels.values():
                row["state"] = DEGRADED
        return channels

    @_synchronized
    def export_runtime(self) -> dict[str, Any]:
        return {
            "degraded": self._degraded,
            "revision": self._revision,
            "channels": self._runtime_snapshot(),
            "journal_error": self._journal_error,
            "acknowledgements": {key: dict(value) for key, value in self._acknowledgements.items()},
        }

    @staticmethod
    def _restored_latch_state(
        channel: Channel, state: Any, sources: dict[str, int],
    ) -> str:
        """把快照 / WAL 状态归一为底层闩锁状态。

        DEGRADED 只是 snapshot() 的展示态；旧记录只有该值时按触发源与
        CH3 失效安全规则反推，绝不能把它写回 latch.state。
        """
        state = str(state or MANUAL_RESET_REQUIRED)
        if state == DEGRADED:
            if sources:
                return MANUAL_RESET_REQUIRED if channel is Channel.CH3 else LATCHED
            return NORMAL
        if state not in _CHANNEL_STATES:
            return MANUAL_RESET_REQUIRED
        if sources and state == NORMAL:
            return MANUAL_RESET_REQUIRED if channel is Channel.CH3 else LATCHED
        return state

    @_synchronized
    def restore_runtime(self, payload: dict[str, Any]) -> None:
        """恢复快照，不自动回放日志；启动装配须在恢复后显式调用 replay_trip_intents。"""
        self._degraded = bool(payload.get("degraded", False))
        revision = payload.get("revision", 0)
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise ValueError("互锁快照 revision 必须为非负整数")
        rows = payload.get("channels", {})
        if not isinstance(rows, dict):
            raise ValueError("互锁快照 channels 必须为对象")
        acknowledgements = payload.get("acknowledgements", {})
        if not isinstance(acknowledgements, dict):
            raise ValueError("互锁快照 acknowledgements 必须为对象")
        self._acknowledgements = {
            str(channel): dict(record) for channel, record in acknowledgements.items()
            if isinstance(record, dict)
        }
        for channel in RELAY_CHANNELS:
            latch = self._channels[channel]
            row = rows.get(channel.value)
            if not isinstance(row, dict):
                latch.sources = {"restart_state_unknown": PRIORITY_MANUAL}
                latch.reset_reviewers.clear()
                latch.trigger_history.clear()
                latch.state = MANUAL_RESET_REQUIRED
                latch.changed_at = float(self._clock())
                latch.revision = revision
                continue
            sources = row.get("sources")
            if not isinstance(sources, dict):
                raise ValueError(f"{channel.value} 触发源快照非法")
            latch.sources = {str(key): int(value) for key, value in sources.items()}
            latch_revision = row.get("revision", 0)
            if (isinstance(latch_revision, bool) or not isinstance(latch_revision, int)
                    or latch_revision < 0 or latch_revision > revision):
                raise ValueError(f"{channel.value} 快照 revision 非法")
            latch.revision = latch_revision
            latch.state = self._restored_latch_state(channel, row.get("state"), latch.sources)
            latch.reset_reviewers = {
                str(value) for value in (row.get("reset_reviewers") or [])
            }
            latch.trigger_history = [str(value) for value in (row.get("trigger_history") or [])]
            try:
                latch.changed_at = float(row.get("changed_at", self._clock()))
            except (TypeError, ValueError):
                latch.changed_at = float(self._clock())
        self._revision = revision
        for record in self._journal_records:
            record_revision = int(record["revision"])
            if record_revision > revision:
                continue
            if record["kind"] == "state":
                for state_channel in RELAY_CHANNELS:
                    state_latch = self._channels[state_channel]
                    if record_revision >= state_latch.revision:
                        self._apply_state_channel(record, state_channel)
                continue
            channel = Channel(record["channel"])
            latch = self._channels[channel]
            if record_revision < latch.revision:
                continue
            if record["kind"] == "trip":
                latch.sources[str(record["source"])] = int(record["priority"])
                self._remember_trigger(latch, str(record["source"]))
                latch.state = MANUAL_RESET_REQUIRED if channel is Channel.CH3 else LATCHED
                if channel is Channel.CH3:
                    latch.reset_reviewers.clear()
            elif record["kind"] == "acknowledge":
                self._apply_restart_unknown_acknowledgement(channel, latch)
                self._acknowledgements[channel.value] = dict(record)
            else:
                self._apply_reset(latch)
            latch.revision = record_revision
        if self._journal_error is not None:
            # 快照不能把已经发现的日志损坏“洗白”。
            self._fail_closed_unknown()

    @_synchronized
    def replay_trip_intents(self) -> int:
        """回放 revision 大于当前快照的触发、状态迁移、确认与 reset 记录。"""
        if self._journal_error is not None:
            return 0
        replayed = 0
        for row in self._journal_records:
            revision = int(row["revision"])
            if revision <= self._revision:
                continue
            if row["kind"] == "state":
                self._apply_state_record(row)
                self._revision = revision
                replayed += 1
                continue
            channel = Channel(row["channel"])
            latch = self._channels[channel]
            if row["kind"] == "trip":
                source = str(row["source"])
                priority = int(row["priority"])
                latch.sources[source] = priority
                self._remember_trigger(latch, source)
                latch.state = MANUAL_RESET_REQUIRED if channel is Channel.CH3 else LATCHED
                if channel is Channel.CH3:
                    latch.reset_reviewers.clear()
            elif row["kind"] == "acknowledge":
                self._apply_restart_unknown_acknowledgement(channel, latch)
                self._acknowledgements[channel.value] = dict(row)
            else:
                self._apply_reset(latch)
            self._revision = revision
            latch.revision = revision
            replayed += 1
        return replayed

    def _apply_state_record(self, record: dict[str, Any]) -> None:
        revision = int(record["revision"])
        self._degraded = bool(record["degraded"])
        self._acknowledgements = {
            key: dict(value) for key, value in record["acknowledgements"].items()
        }
        for channel in RELAY_CHANNELS:
            self._apply_state_channel(record, channel)

    def _apply_state_channel(self, record: dict[str, Any], channel: Channel) -> None:
        revision = int(record["revision"])
        latch = self._channels[channel]
        row = record["channels"][channel.value]
        latch.sources = {str(key): int(value) for key, value in row["sources"].items()}
        latch.state = self._restored_latch_state(channel, row["state"], latch.sources)
        latch.reset_reviewers = {str(value) for value in row["reset_reviewers"]}
        latch.trigger_history = [str(value) for value in row["trigger_history"]]
        latch.changed_at = float(row["changed_at"])
        latch.revision = revision

    def _apply_restart_unknown_acknowledgement(
        self, channel: Channel, latch: _ChannelLatch,
    ) -> None:
        """live ack 与 WAL 回放共用同一状态迁移，避免两条路径语义漂移。"""
        latch.sources.pop("restart_state_unknown", None)
        if not latch.sources:
            latch.state = RELEASING
        elif channel is Channel.CH3:
            latch.state = MANUAL_RESET_REQUIRED
        else:
            latch.state = LATCHED
        latch.changed_at = float(self._clock())

    # ------------------------------------------------------------ 触发源管理
    @_synchronized
    def note_trigger(self, channel: Channel | str, source: str,
                     priority: int = PRIORITY_MANUAL) -> None:
        """登记一个触发源（任一触发即开）。source 为空时用 anonymous。"""
        channel = Channel(channel)
        source = source or "anonymous"
        priority = int(priority)
        revision = self._persist_trip(channel, source, priority)
        latch = self._channels[channel]
        latch.sources[source] = priority
        self._remember_trigger(latch, source)
        latch.state = MANUAL_RESET_REQUIRED if channel is Channel.CH3 else LATCHED
        if channel is Channel.CH3:
            latch.reset_reviewers.clear()
        self._revision = revision
        latch.revision = revision

    def _remember_trigger(self, latch: _ChannelLatch, source: str) -> None:
        if source not in latch.trigger_history:
            latch.trigger_history.append(source)
        latch.changed_at = float(self._clock())

    @_synchronized
    def note_recovered(self, channel: Channel | str, source: str) -> bool:
        """触发源恢复；全部恢复后进入 releasing。返回该通道是否完全无触发源。"""
        if source == "restart_state_unknown":
            raise InterlockBlocked("restart_state_unknown 只能通过带审计的人工确认解除")
        latch = self._channels[Channel(channel)]
        latch.sources.pop(source, None)
        if not latch.sources and latch.state in (LATCHED, MANUAL_RESET_REQUIRED):
            latch.state = RELEASING
            latch.changed_at = float(self._clock())
        self._changed()
        return not latch.sources

    @_synchronized
    def confirm_manual_reset(self, channel: Channel | str, reviewer: str) -> set[str]:
        """CH3 人工复位复核：Web + TFT 双通道齐全才允许 power_restore（§2.4）。"""
        latch = self._channels[Channel(channel)]
        latch.reset_reviewers.add(str(reviewer).strip().lower())
        self._changed()
        return set(latch.reset_reviewers)

    @_synchronized
    def set_degraded(self, degraded: bool) -> None:
        """断网：端侧按 NVS 最后配置执行保守保护，期间禁止自动恢复。"""
        self._degraded = bool(degraded)
        self._changed()

    # ------------------------------------------------------------ 动作裁决
    @_synchronized
    def request(
        self,
        action: str,
        *,
        channel: Channel | str | None = None,
        device_id: str | None = None,
        manual_confirmed: bool = False,
        source: str = "",
        priority: int = PRIORITY_MANUAL,
        scenario: str = "kitchen",
    ) -> ActionBinding:
        """校验并裁决一个动作；通过返回绑定，不通过抛 ActuationError 子类。

        硬规则（契约 §2.3）：
        1. 动作 → 通道 → 设备必须一致（防串路 / 防误发）；
        2. 声光走独立 GPIO，不受互锁抑制；
        3. 恢复动作必须人工确认，且该通道触发源**全部**恢复；
        4. 高优先级触发源仍占用通道时，低优先级的恢复请求一律拒绝；
        5. CH3 恢复额外要求 Web + TFT 双通道复核；
        6. 断网降级期间禁止下发恢复动作。
        """
        binding = validate_routing(action, channel=channel, device_id=device_id,
                                   scenario=scenario)
        if device_id is None:
            # 未显式指定时按控制器自身归属校验，防止跨设备下发
            validate_routing(action, device_id=self.device_id, scenario=scenario)

        # ② 声光：任何优先级都可驱动，且不占三通道
        if binding.is_signal:
            return binding

        latch = self._channels[binding.channel]

        if binding.is_restore:
            # ⑥ 断网降级
            if self.degraded:
                raise InterlockBlocked(
                    f"{action}：断网降级期间禁止自动恢复，需人工现场处置"
                )
            # ③ 人工确认：规则引擎不得自动下发恢复动作
            if not manual_confirmed:
                raise InterlockBlocked(
                    f"{action} 属于恢复动作，必须人工确认后下发（契约 §2.3 ③）"
                )
            # ④ 任一触发源即开、全部恢复才关；高优先级占用期间不得释放
            if latch.sources:
                blockers = ", ".join(
                    f"{name}(P{level})" for name, level in sorted(
                        latch.sources.items(), key=lambda item: item[1]
                    )
                )
                raise InterlockBlocked(
                    f"{action}：通道 {binding.channel.value} 仍有未恢复触发源 [{blockers}]，"
                    f"高优先级占用期间禁止恢复"
                )
            # ⑤ CH3 失效安全：断电即断，恢复需 Web + TFT 双通道复核
            if binding.channel is Channel.CH3:
                reviewers = {"web", "tft"}
                if not reviewers.issubset(latch.reset_reviewers):
                    missing = sorted(reviewers - latch.reset_reviewers)
                    raise InterlockBlocked(
                        f"power_restore 需 Web + TFT 双通道人工复核，缺少：{missing}"
                    )
            latch.state = NORMAL
            latch.changed_at = float(self._clock())
            latch.trigger_history.clear()
            latch.reset_reviewers.clear()
            self._changed()
            return binding

        # trip：先 fsync 意图，再改内存。快照延迟到 0.2s 也不能丢安全闩锁。
        channel = binding.channel
        source = source or "anonymous"
        priority = int(priority)
        revision = self._persist_trip(channel, source, priority)
        latch.sources[source] = priority
        self._remember_trigger(latch, source)
        latch.state = MANUAL_RESET_REQUIRED if channel is Channel.CH3 else LATCHED
        if channel is Channel.CH3:
            latch.reset_reviewers.clear()  # 每次断电都必须重新复核
        self._revision = revision
        latch.revision = revision
        return binding

    @_synchronized
    def acknowledge_restart_unknown(
        self, channel: Channel | str, *, reviewer: str, event_detail: str,
    ) -> dict[str, Any]:
        """显式确认重启状态未知；复核人与事件详情先落审计日志再解除未知源。"""
        channel = Channel(channel)
        reviewer = str(reviewer or "").strip()
        event_detail = str(event_detail or "").strip()
        if not reviewer or not event_detail:
            raise ValueError("确认重启状态未知必须提供复核人和事件详情")
        if self._journal_error is not None:
            raise InterlockPersistenceError(self._journal_error)
        latch = self._channels[channel]
        if "restart_state_unknown" not in latch.sources:
            previous = self._acknowledgements.get(channel.value)
            if (previous is not None and previous.get("reviewer") == reviewer
                    and previous.get("event_detail") == event_detail):
                return dict(previous)
            raise InterlockBlocked(f"{channel.value} 没有 restart_state_unknown，无需确认")
        revision = self._revision + 1
        record = {
            "kind": "acknowledge", "revision": revision,
            "channel": channel.value, "reviewer": reviewer,
            "event_detail": event_detail, "ts": float(self._clock()),
        }
        self._append_journal(record)
        self._apply_restart_unknown_acknowledgement(channel, latch)
        self._acknowledgements[channel.value] = dict(record)
        self._revision = revision
        latch.revision = revision
        return dict(record)

    @_synchronized
    def reset_channel(self, channel: Channel | str) -> None:
        """测试 / 人工强制清状态；重启未知状态只能走带审计的确认方法。"""
        channel = Channel(channel)
        latch = self._channels[channel]
        if "restart_state_unknown" in latch.sources:
            raise InterlockBlocked(
                f"{channel.value} 含 restart_state_unknown，必须记录复核人与事件详情后确认"
            )
        revision = self._persist_reset(channel)
        self._apply_reset(latch)
        self._revision = revision
        latch.revision = revision
