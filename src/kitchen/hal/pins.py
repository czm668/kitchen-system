# -*- coding: utf-8 -*-
"""ESP32-S3 引脚能力常量 + GPIO 分配表的**可执行版本**。

`03_设计文档/02_硬件清单与GPIO分配.md` §2.2 那张表在这里落成数据 + 校验规则。
目的很具体：改线、换板、加外设时，人不会因为忘记下面这几条而白焊一周。

四条硬约束直接来自 ESP32-S3 数据手册，与业务无关：

1. **ADC2 在 WiFi 工作时不可用**。S3 的 ADC2（GPIO 11–20）与射频共用硬件，
   `WiFi.begin()` 之后读数是随机值且**不报错**。模拟输入只能走 ADC1（GPIO 1–10）。
2. **GPIO 26–32 接 SPI flash，GPIO 33–37 被八线 PSRAM 占用**（N16R8 模组）。
   这 12 个脚不可当普通 IO；N8R2（四线 PSRAM）可放开 33–37。
3. **strapping 脚 GPIO 0/3/45/46**，上电电平不对会进下载模式或反复重启。
4. **GPIO 19/20 是 USB D-/D+，GPIO 43/44 是 UART0**，作普通 IO 会失去下载/日志。

⚠️ S3 没有 ESP32 那种「仅输入脚」，`INPUT_ONLY_PINS` 为空集；
但 flash/PSRAM 占用比 ESP32 更狠（原 ESP32 只占 6 个脚，S3 八线 PSRAM 占 12 个）。

`validate_plan()` 把这些变成可断言的检查。接进 CI 之后，分配表改错会当场失败，
而不是等焊完板子才发现 MQ-2 读数在跳。
"""
from __future__ import annotations

from dataclasses import dataclass, replace

# --------------------------------------------------------------------------
# ESP32-S3 引脚能力（事实常量，勿改；换芯片时整份替换）
# --------------------------------------------------------------------------

#: ADC1 通道，WiFi 工作期间可正常采样（S3：GPIO 1–10）
ADC1_PINS: frozenset[int] = frozenset(range(1, 11))

#: ADC2 通道，WiFi 工作期间**不可用**（射频占用）；作数字 IO 不受影响
ADC2_PINS: frozenset[int] = frozenset(range(11, 21))

#: 仅输入脚：S3 所有 GPIO 均可双向，这个集合为空；保留符号是为了上层代码不散架
INPUT_ONLY_PINS: frozenset[int] = frozenset()

#: 连接 SPI flash，绝对不可用（S3：GPIO 26–32）
FLASH_PINS: frozenset[int] = frozenset(range(26, 33))

#: 八线（Octal）PSRAM 额外占用的脚，N16R8 模组不可外接
PSRAM_OCTAL_PINS: frozenset[int] = frozenset(range(33, 38))

#: strapping 脚 → 上电时的作用
STRAPPING_PINS: dict[int, str] = {
    0: "BOOT：低电平进下载模式，正常运行需在上电瞬间为高",
    3: "JTAG 信号源选择：上电电平决定 JTAG 走 USB 还是引脚",
    45: "VDD_SPI 电压选择：上电需为低（3.3V flash），拉高会烧 1.8V 模组",
    46: "启动模式辅助选择：与 GPIO0 组合决定 boot，上电需为低",
}

#: UART0 调试串口，建议保留（烧写与日志都靠它）
UART0_PINS: frozenset[int] = frozenset({43, 44})

#: USB D-/D+，作普通 IO 会失去 USB CDC 下载与串口
USB_PINS: frozenset[int] = frozenset({19, 20})

# --------------------------------------------------------------------------
# 角色
# --------------------------------------------------------------------------
ANALOG_IN = "analog_in"
DIGITAL_IN = "digital_in"
DIGITAL_OUT = "digital_out"
BUS = "bus"


@dataclass(frozen=True)
class PinUsage:
    """一条引脚分配记录，与文档 §2.2 的表格行一一对应。"""

    gpio: int
    peripheral: str
    signal: str
    role: str
    #: strapping 脚的上电期望电平："low" / "high" / "any"；非 strapping 脚为 None
    boot_level: str | None = None
    note: str = ""

    @property
    def is_strapping(self) -> bool:
        return self.gpio in STRAPPING_PINS


@dataclass(frozen=True)
class Issue:
    """校验问题。error 必改，warning 需在文档里写明缓解措施。"""

    severity: str  # "error" | "warning"
    gpio: int | None
    message: str

    def __str__(self) -> str:
        where = f"GPIO{self.gpio}" if self.gpio is not None else "整体"
        return f"[{self.severity.upper()}] {where}: {self.message}"


# --------------------------------------------------------------------------
# 当前分配表（与 03_设计文档/02_硬件清单与GPIO分配.md §2.2 保持一致）
# --------------------------------------------------------------------------
PIN_PLAN: tuple[PinUsage, ...] = (
    # --- SPI 总线：TFT / RC522 / MAX6675 共用，只登记一次 ---
    PinUsage(12, "SPI", "SCK", BUS, note="TFT / RC522 / MAX6675 共用（FSPI）"),
    PinUsage(11, "SPI", "MOSI", BUS, note="共用；GPIO11 属 ADC2，作数字脚不受 WiFi 影响"),
    PinUsage(13, "SPI", "MISO", BUS, note="TFT 可只写不接；RC522 与 MAX6675 必须接"),
    # --- 2.8" TFT (LVGL) ---
    PinUsage(14, "TFT", "CS", DIGITAL_OUT),
    PinUsage(15, "TFT", "DC", DIGITAL_OUT),
    PinUsage(16, "TFT", "RST", DIGITAL_OUT, note="可腾出：改接 3.3V 常高后作 I2C"),
    PinUsage(17, "TFT", "TOUCH_CS", DIGITAL_OUT, note="XPT2046 触摸片选；IRQ 不用，改轮询"),
    # --- RC522 ---
    PinUsage(21, "RC522", "CS", DIGITAL_OUT, note="SPI 片选"),
    PinUsage(47, "RC522", "RST", DIGITAL_OUT),
    # --- MAX6675 双路热电偶 ---
    PinUsage(38, "MAX6675_CH1", "CS", DIGITAL_OUT, note="排烟管壁温"),
    PinUsage(18, "MAX6675_CH2", "CS", DIGITAL_OUT, note="消毒柜温度；GPIO39 片选链路异常，已改 GPIO18"),
    # --- HX711 称重 ---
    PinUsage(4, "HX711", "DOUT", DIGITAL_IN, note="GPIO4 属 ADC1，作数字输入无副作用"),
    PinUsage(5, "HX711", "SCK", DIGITAL_OUT),
    # --- DHT11 ---
    PinUsage(6, "DHT11", "DATA", DIGITAL_IN, note="定版用模块（板载上拉），无需另配 4.7kΩ；若换裸件才需在 3.3V 侧加 4.7kΩ（单总线需双向）"),
    # --- DS18B20 x3 单总线 ---
    PinUsage(7, "DS18B20", "DQ", DIGITAL_IN, note="三条探头共用一条总线，4.7kΩ 上拉；需双向"),
    # --- 火焰传感器 A/B（必须 ADC1）---
    PinUsage(1, "FLAME_A", "AO", ANALOG_IN, note="ADC1_CH0，WiFi 下可用"),
    PinUsage(2, "FLAME_B", "AO", ANALOG_IN, note="ADC1_CH1，WiFi 下可用"),
    # --- MQ-2 ---
    PinUsage(8, "MQ2", "AO", ANALOG_IN, note="ADC1_CH7；模块 AO 需分压到 3.3V 以内"),
    # --- SCT-013（真机暂缓，脚位预留）---
    PinUsage(10, "SCT013", "ADC", ANALOG_IN, note="ADC1_CH9；burden + 偏置后进 ADC1"),
    # --- 执行末端：继电器 CH1/CH3 + 风扇驱动板 GPIO41 ---
    PinUsage(40, "RELAY_CH1", "IN", DIGITAL_OUT, boot_level="high",
             note="燃气阀：NO 触点串在 5V 常闭电磁阀供电回路，不吸合/掉电＝阀关闭"),
    PinUsage(41, "FAN_DRIVER", "GPIO", DIGITAL_OUT, boot_level="high",
             note="排风扇驱动板低电平触发：HIGH 停止、LOW 转动；CH2/IN2 不接"),
    PinUsage(42, "RELAY_CH3", "IN", DIGITAL_OUT, boot_level="high",
             note="工位插座：常开触点(NO)，吸合才供电；掉电即断电（拦截侧安全）"),
    # --- 声光 ---
    PinUsage(48, "BUZZER", "IN", DIGITAL_OUT, boot_level="low", note="5V 有源蜂鸣器模块（高电平触发），低电平不响＝安全"),
    PinUsage(9, "LED", "IN", DIGITAL_OUT, boot_level="high",
             note="状态灯，高电平点亮；非 strapping 脚"),
)


# --------------------------------------------------------------------------
# PCF8575 扩展方案（GPIO 用满后的腾脚路径）
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class ExtensionStep:
    gpio: int
    current: str
    change: str
    becomes: str


#: GPIO 已全部分配。要加设备时按这两步腾脚，代价最小
EXTENSION_PLAN: tuple[ExtensionStep, ...] = (
    ExtensionStep(9, "LED", "移除，或改挂 PCF8575 的 P0（反正是状态指示）", "I2C SDA"),
    ExtensionStep(16, "TFT RST", "改接 3.3V 常高（模块自身有 RC 上电复位）", "I2C SCL"),
)


def i2c_pins_after_extension() -> tuple[int, int]:
    """返回按下 `EXTENSION_PLAN` 腾脚后的 I2C (SDA, SCL)。"""
    return (EXTENSION_PLAN[0].gpio, EXTENSION_PLAN[1].gpio)


# --------------------------------------------------------------------------
# 校验
# --------------------------------------------------------------------------
def validate_plan(plan: tuple[PinUsage, ...] | list[PinUsage] = PIN_PLAN,
                  *, octal_psram: bool = True) -> list[Issue]:
    """检查分配表是否违反 ESP32-S3 硬约束。返回空列表表示通过。

    检查项与「焊完才发现」的典型故障一一对应：
    - 模拟输入落在 ADC2  → WiFi 一开就读到随机值
    - 用到 flash / 八线 PSRAM 脚 → 直接起不来
    - 占 USB / UART0     → 失去下载与日志
    - 同一脚被两个外设占用 → 功能互相打架

    `octal_psram=False` 用于 N8R2（四线 PSRAM）模组，那时 GPIO 33–37 可外接。
    """
    issues: list[Issue] = []
    seen: dict[int, PinUsage] = {}

    for usage in plan:
        gpio = usage.gpio

        if gpio in FLASH_PINS:
            issues.append(Issue("error", gpio,
                                f"{usage.peripheral} 用了 SPI flash 引脚，芯片无法正常启动"))
        elif octal_psram and gpio in PSRAM_OCTAL_PINS:
            issues.append(Issue(
                "error", gpio,
                f"{usage.peripheral} 用了八线 PSRAM 占用脚（GPIO33–37），"
                f"N16R8 模组上该脚连接内部 PSRAM，外接必然冲突"))

        if usage.role == ANALOG_IN:
            if gpio in ADC2_PINS:
                issues.append(Issue(
                    "error", gpio,
                    f"{usage.peripheral} 的模拟输入落在 ADC2。WiFi 工作时 ADC2 被射频占用，"
                    f"读数是随机值且不报错；只能用 ADC1（GPIO 1–10）"))
            elif gpio not in ADC1_PINS:
                issues.append(Issue("error", gpio,
                                    f"{usage.peripheral} 声明为模拟输入，但 GPIO{gpio} 不是 ADC 引脚"))

        if usage.role == DIGITAL_OUT and gpio in INPUT_ONLY_PINS:
            issues.append(Issue(
                "error", gpio,
                f"{usage.peripheral}.{usage.signal} 需要输出，但 GPIO{gpio} 是仅输入脚"
                f"（无驱动能力、无内部上拉）"))

        if gpio in USB_PINS:
            issues.append(Issue("warning", gpio,
                                f"{usage.peripheral} 占用了 USB D-/D+，USB CDC 下载与串口会失效"))

        if usage.role != BUS and gpio in UART0_PINS:
            issues.append(Issue("warning", gpio,
                                f"{usage.peripheral} 占用了 UART0，烧写与日志会受影响"))

        if usage.is_strapping and usage.boot_level is None:
            issues.append(Issue(
                "warning", gpio,
                f"{usage.peripheral} 用了 strapping 脚（{STRAPPING_PINS[gpio]}），"
                f"但未声明上电期望电平"))

        if gpio in seen:
            prev = seen[gpio]
            issues.append(Issue(
                "error", gpio,
                f"重复分配：{prev.peripheral}.{prev.signal} 与 "
                f"{usage.peripheral}.{usage.signal} 都占了 GPIO{gpio}"))
        else:
            seen[gpio] = usage

    return issues


def validate_extension_plan(
    plan: tuple[PinUsage, ...] | list[PinUsage] = PIN_PLAN,
) -> list[Issue]:
    """检查 PCF8575 腾脚方案的副作用。

    S3 上选的 GPIO9/GPIO16 都不是 strapping 脚，正常情况下返回空列表；
    检查逻辑仍保留——将来若有人把 SDA/SCL 改到 0/3/45/46，这里会立刻报 warning。
    """
    issues: list[Issue] = []
    sda, scl = i2c_pins_after_extension()

    if sda in STRAPPING_PINS or scl in STRAPPING_PINS:
        bad = sda if sda in STRAPPING_PINS else scl
        issues.append(Issue(
            "warning", bad,
            f"I2C 用了 strapping 脚 GPIO{bad}（{STRAPPING_PINS[bad]}）。缓解措施："
            f"总线加 4.7kΩ 上拉保证复位期为高；复位期间软件不发起 I2C 事务；"
            f"PCF8575 的 P 口默认输入态，不会主动拉低总线"))

    if sda in USB_PINS or scl in USB_PINS:
        bad = sda if sda in USB_PINS else scl
        issues.append(Issue(
            "warning", bad,
            f"I2C 用了 USB 脚 GPIO{bad}，USB CDC 下载与串口会失效"))

    for step in EXTENSION_PLAN:
        usage = next((u for u in plan if u.gpio == step.gpio), None)
        if usage is None:
            issues.append(Issue("error", step.gpio,
                                f"腾脚方案假定 GPIO{step.gpio} 当前被 {step.current} 占用，"
                                f"但分配表里没有这条记录"))

    return issues


def extension_plan_summary() -> str:
    """生成可直接贴进文档的腾脚说明。"""
    lines = ["GPIO 已分配完毕。要接 PCF8575（I2C 扩展，约 +8 元）时按以下两步腾脚：", ""]
    for i, step in enumerate(EXTENSION_PLAN, 1):
        lines.append(f"{i}. GPIO{step.gpio}（当前：{step.current}）→ {step.change}"
                     f"，腾出后作 {step.becomes}")
    sda, scl = i2c_pins_after_extension()
    lines += [
        "",
        f"腾脚后 I2C：SDA=GPIO{sda}，SCL=GPIO{scl}，两条线各 4.7kΩ 上拉到 3.3V。",
        "⚠️ GPIO9 与 GPIO16 都不是 strapping 脚，上电无 boot 风险；"
        "GPIO16 虽属 ADC2，但作 I2C 数字脚不受 WiFi 射频影响。",
    ]
    return "\n".join(lines)


def plan_table(plan: tuple[PinUsage, ...] | list[PinUsage] = PIN_PLAN) -> str:
    """把分配表渲染成 Markdown 表格，便于与文档比对。"""
    head = "| GPIO | 外设 | 信号 | 角色 | 约束 |\n|---:|---|---|---|---|"
    rows = [head]
    for u in sorted(plan, key=lambda x: x.gpio):
        caps = []
        if u.gpio in ADC1_PINS:
            caps.append("ADC1")
        if u.gpio in ADC2_PINS:
            caps.append("ADC2(禁模拟)")
        if u.gpio in FLASH_PINS:
            caps.append("flash占用")
        if u.gpio in PSRAM_OCTAL_PINS:
            caps.append("PSRAM占用")
        if u.gpio in USB_PINS:
            caps.append("USB")
        if u.is_strapping:
            caps.append(f"strapping({u.boot_level or '未声明'})")
        note = u.note or "-"
        rows.append(f"| {u.gpio} | {u.peripheral} | {u.signal} | {u.role} | {note}；{'/'.join(caps) or '-'} |")
    return "\n".join(rows)


def clone_with_changes(**changes: object) -> tuple[PinUsage, ...]:
    """按 GPIO 号改分配表，供测试构造错配场景。

    用法：`clone_with_changes(**{"35": PinUsage(35, "MQ2", "AO", DIGITAL_OUT)})`
    """
    by_gpio = {str(u.gpio): u for u in PIN_PLAN}
    for key, value in changes.items():
        if key not in by_gpio:
            raise KeyError(f"分配表中没有 GPIO{key}")
        if not isinstance(value, PinUsage):
            raise TypeError("期望 PinUsage 实例")
        by_gpio[key] = value
    return tuple(by_gpio.values())


__all__ = [
    "ADC1_PINS", "ADC2_PINS", "INPUT_ONLY_PINS", "FLASH_PINS", "PSRAM_OCTAL_PINS",
    "STRAPPING_PINS", "UART0_PINS", "USB_PINS", "ANALOG_IN", "DIGITAL_IN", "DIGITAL_OUT", "BUS",
    "PinUsage", "Issue", "PIN_PLAN", "EXTENSION_PLAN",
    "validate_plan", "validate_extension_plan", "i2c_pins_after_extension",
    "extension_plan_summary", "plan_table", "clone_with_changes", "replace",
]
