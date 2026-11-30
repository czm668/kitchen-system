# -*- coding: utf-8 -*-
"""后厨场景执行侧驱动（P0 只声明动作与状态回写，不接 GPIO）。

执行通道映射（定稿冻结，详见素材库 docs/kitchen-contract.md §3）：
  CH1 燃气电磁阀(5V 常闭) -> gas_valve_close / gas_valve_open （#1/#2/#3 关阀）
  CH2 排风扇      -> fan_on / fan_off（逻辑互锁通道；GPIO41 低电平直控驱动板）
  CH3 工位插座电源 -> power_cut / power_restore          （#16 视觉违规断电）
  独立 GPIO 声光   -> alarm_light_on / alarm_light_off（不占三通道）
  语音播报         -> voice_play，由电脑端音频播放，**不再使用 DFPlayer**

硬约束：
- kitchen 场景**不使用** mingchu 的 `valve_close` / `valve_open` 动作名；
  关燃气阀与切工位插座是两种执行对象，动作名必须不同，禁止串路。
- 动作成功（命令 ACK 首次 acked）后按 `drivers[].states` 回写 `devices.state`；
  失败/超时不回写（平台底座能力，通过素材取用器按需接入）。
- `commands` 表没有 scenario 列，靠 `devices.scenario` 设备归属隔离；
  本场景所有命令沿用该约定，不新增场景列。
- CH3 失效安全：断电即断（常闭/失电断开），恢复必须人工确认后手动复位，
  规则引擎不得自动下发 `power_restore`；触点容量建议 10A/250V 继电器或接触器。
- CH1 失效安全：阀体为 **5V 常闭型（NC）**，继电器 CH1 的 NO 触点串在阀的 5V
  供电回路里——不吸合、掉电、断线、死机都等于阀体失电，阀自动关闭。
  继电器吸合才给阀供电保持开阀；关阀时软件释放 CH1。阀线圈两端必须并
  1N4007 续流二极管，否则关断尖峰会打坏继电器触点或干扰 S3。接线见
  `03_设计文档/02_硬件清单与GPIO分配.md` §3.1。
"""
from __future__ import annotations

from kitchen.drivers.base import DriverBase


class Relay3ChDriver(DriverBase):
    """三逻辑执行通道：CH1/CH3 继电器与 CH2 风扇 GPIO，互不共用动作名。"""

    id = "relay3ch"
    topic = ""
    metrics = ()
    actions = (
        "gas_valve_close", "gas_valve_open",   # CH1
        "fan_on", "fan_off",                   # CH2：GPIO41 低电平直控
        "power_cut", "power_restore",          # CH3
    )
    aliases = {}


class SignalDriver(DriverBase):
    """声光报警（LED + 蜂鸣器）：独立 GPIO，不占 CH1–CH3。

    `voice_play` 仍保留在动作表里，但执行端改为**电脑端音频播放**
    （答辩/演示用管理端扬声器），不再采购 DFPlayer Mini 与喇叭。
    语音编号表在 `tft/audio.py`，继续作为「事件 → 音频资产」的映射。
    """

    id = "signal"
    topic = ""
    metrics = ()
    actions = ("alarm_light_on", "alarm_light_off", "voice_play")
    aliases = {}
