# -*- coding: utf-8 -*-
"""应用状态：把六个域装成一份可查询的运行时，供管理端读写。

## 为什么要有这一层（而不是让 HTTP handler 直接 new 各种 Service）

六个域各自都能跑，但**装配顺序和共享实例**是有讲究的：

- `DispatchBoard` 必须拿到**同一个** `OrderService`，否则派单看到的是另一份订单；
- `DispatchBoard.matcher` 必须是 `AdmissionController` 的适配器，不能自己判资质
  （否则会出现「证过期但资质在册」的人被派上灶，见 A4 硬口径④）；
- 三条保守保护的输出要进**同一个** `InterlockSupervisor`，否则通道状态机分叉；
- 业务域用「后厨时区的 datetime」，保护层用「单调秒」，两者不能互相喂。

把这些写死在 `AppState.__init__` 里，handler 只负责转发。如果让每个 handler
自己拼，第 3 个 handler 就会漏掉一处，而症状是「某个页面看到的灶是空的」。

## 时间轴：一根加速轴 + 一根真实轴

演示要「60 分钟长烧压成 60 秒」，所以：

| 轴 | 来源 | 用途 |
|---|---|---|
| `now()` | `time.monotonic() - t0` | 保护层去抖、视觉去抖、SSE 节流 |
| `wall()` | `wall_base + 真实流逝 × time_scale` | 所有业务域 datetime、审计时间、展示 |

**两根轴不能混**：把加速后的秒喂给保护层，`#1` 的 30 秒确认窗口会变成 0.5 秒，
一次传感器抖动就能关阀；反过来把单调秒喂给业务域，订单 ETA 会显示成 1970 年。

## 为什么 tick 在后台线程、且不在 tick 里做网络

沿用 A6 硬口径：`tick()` 内不碰网络。后台线程只管「采一帧 → 判定 → 入队」，
补传由 `flush()` 由调用方（`/api/admin/flush` 或定时任务）显式触发。这样
「网络慢」最坏只影响上报延迟，不会把采样间隔拉长。
"""
from __future__ import annotations

import os
import json

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..application.order_dispatch import DispatchOrderService
from .ai_adapters import (
    ApiAnomalyFacts,
    ApiDishCommands,
    ApiDispatchFacts,
    ApiGuestReview,
    ApiTicketCommands,
)
from ..channels import (
    RELAY_CHANNELS, Channel, InterlockBlocked, InterlockController,
)
from ..domain import CST, parse_datetime
from ..finance.service import FinanceService
from ..compliance.service import ComplianceService
from ..guest.llm import make_provider
from ..guest.service import GuestService
from ..process.cooking import CookingBoard
from ..process.dispatch import DispatchBoard
from ..process.disinfection import DisinfectionPolicy, DisinfectionService
from ..process.journal import append_journal, replay_journal
from ..process.models import OrderEvent
from ..process.orders import OrderService, replay_events
from ..process.repository import MemoryProcessRepository
from ..process.retention import RetentionService
from ..process.trace import TraceService
from ..resilience.guards import ConservativeGuards, GuardPolicy
from ..resilience.health import SensorHealthMonitor
from ..resilience.rule_tickets import RuleTicketBoard
from ..scheduler import JobSpec, TaskScheduler
from ..resilience.offline import OfflineFirstRuntime, StepResult
from ..resilience.queue import LocalQueue
from ..resilience.upload import MemoryOfflineStore, ReplayUploader
from ..rules.config_store import load_builtin
from ..safety.interlock import InterlockSupervisor
from ..runtime import KitchenRuntime
from ..staff.admission import AdmissionController, CertificateSweeper, StaffMatcherAdapter
from ..staff.duty import DutyGuard
from ..staff.repository import MemoryStaffRepository
from ..storage.recorders import RuntimeRecorder
from ..telemetry import METRIC_META, METRIC_ORDER
from .audit import AuditLog
from .audit_anchor import AuditAnchor
from .customer import CustomerService

log = logging.getLogger("kitchen.api.state")

__all__ = ["AppState", "AppStateConfig", "TelemetryRing", "METRIC_ORDER", "METRIC_META"]


class TelemetryRing:
    """按指标保存最近 N 个点。**定长**，满了顶掉最旧的。

    不定长会随运行时间线性增长：跑一整晚（8 小时 × 1Hz × 12 指标）就是 34 万
    个点，前端一次性拉全量直接卡死。定长 600 点 = 1Hz 下 10 分钟，正好是
    「排烟积热 10 分钟温升窗口」的长度。
    """

    def __init__(self, points: int = 600) -> None:
        if points < 2:
            raise ValueError("points 至少为 2")
        self.points = int(points)
        #: 采样线程 append、请求线程遍历，**必须加锁**。`deque` 在迭代时被
        #: append 会抛 `RuntimeError: deque mutated during iteration`——症状是
        #: 曲线页偶发 500，而且只在「正好在采样」的那一刻复现。
        self._lock = threading.Lock()
        self._series: dict[str, deque[tuple[float, float]]] = {
            metric: deque(maxlen=self.points) for metric in METRIC_ORDER
        }

    def push(self, ts: float, metrics: Mapping[str, float]) -> None:
        moment = float(ts)
        rows: list[tuple[str, float]] = []
        for metric in METRIC_ORDER:
            if metric not in metrics:
                continue
            try:
                value = float(metrics[metric])
            except (TypeError, ValueError):
                continue  # 坏值不进曲线：NaN 会让整条 ECharts 折线断掉
            if value != value:  # NaN
                continue
            rows.append((metric, value))
        with self._lock:
            for metric, value in rows:
                self._series[metric].append((moment, value))

    def series(
        self,
        metrics: Iterable[str] | None = None,
        *,
        points: int | None = None,
    ) -> dict[str, list[dict[str, float]]]:
        wanted = [m for m in (metrics or METRIC_ORDER) if m in self._series]
        limit = self.points if points is None else max(1, min(int(points), self.points))
        out: dict[str, list[dict[str, float]]] = {}
        with self._lock:
            snapshot = {metric: list(self._series[metric])[-limit:]
                        for metric in wanted}
        for metric, rows in snapshot.items():
            out[metric] = [{"ts": round(ts, 3), "v": round(value, 4)}
                           for ts, value in rows]
        return out

    def latest(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            snapshot = {metric: (rows[-1] if rows else None)
                        for metric, rows in self._series.items()}
        for metric, last in snapshot.items():
            meta = METRIC_META[metric]
            rows = () if last is None else (last,)
            if not rows:
                out[metric] = {**meta, "ts": None, "v": None, "stale": True}
                continue
            ts, value = rows[-1]
            out[metric] = {**meta, "ts": round(ts, 3), "v": round(value, 4),
                           "stale": False}
        return out

    def clear(self) -> None:
        with self._lock:
            for rows in self._series.values():
                rows.clear()

    def __len__(self) -> int:
        return max((len(rows) for rows in self._series.values()), default=0)


@dataclass
class AppStateConfig:
    """运行参数。**全部有默认值**，单测只覆盖要改的那一项。"""

    device_id: str = "kitchen-node-01"
    tick_interval: float = 1.0
    #: 演示加速：1 真实秒 = time_scale 虚拟秒。1.0 = 真实时间
    time_scale: float = 1.0
    history_points: int = 600
    #: 长烧保护门限（秒）。3600 是设计值，演示期靠 time_scale 压缩
    flame_hold_sec: float = 3600.0
    #: 落盘目录。None = 纯内存（单测默认）
    var_dir: Path | None = None
    #: 运行时库（A1）：遥测帧/告警事件落库，重启后历史可查。
    #: None = 纯内存（既有默认）；指向 SQLite 文件即启用（dev 演示口径，
    #: DDL 与 migrations/ 一致，prod 换 MySQL 连接同 schema）
    db_path: Path | None = None
    #: 运行时库 URL（A18）：`mysql://user:pass@host:port/db`。
    #: 设置后优先于 db_path，走 MySQL 后端；连不上明确抛错，不静默降级。
    #: None = 沿用 db_path 的 SQLite 行为（既有 1363 例单测零影响）。
    db_url: str | None = None
    #: 定时任务托管（A3）：False = 不起调度线程（既有默认，单测零影响）。
    #: True 时托管两个真缺的任务：留样到期扫描（#14）+ 证件每日扫描（#9）。
    #: 切档/工单升级在帧内已自动化，不经调度器（见 src/kitchen/scheduler.py）。
    scheduler_enabled: bool = False
    #: 证件扫描的每日时刻（真实时刻语义，prod 06:00）
    cert_sweep_at: str = "06:00"
    #: 留样到期扫描间隔秒（prod 30；演示用 time_scale 折算，这里可再缩短）
    retention_sweep_sec: float = 30.0
    vision_online: bool = False
    queue_capacity: int = 2000
    event_capacity: int = 500
    #: 演示写入默认关闭；生产即使拿到 manager 令牌也不能造演示数据。
    demo_enabled: bool = False
    #: A10 外部锚点：默认关闭（嵌入式/单测零影响），服务入口显式开启。
    audit_anchor_enabled: bool = False
    #: 锚点文件位置；默认与审计目录同级但不同文件，生产须另存异机。
    audit_anchor_path: Path | None = None
    #: 重锚间隔（真实秒，不受 time_scale 影响）。
    audit_anchor_interval_sec: float = 300.0
    #: None = 从 KITCHEN_ENV 计算一次；显式值便于嵌入/测试。
    production: bool | None = None


class AppState:
    """全局单实例。**所有**读接口从这里的快照取数，所有写接口改这里的状态。"""

    def __init__(
        self,
        *,
        config: AppStateConfig | None = None,
        rules=None,
        process_seed: str | Path | None = None,
        staff_seed: str | Path | None = None,
        online: bool = True,
        time_scale: float | None = None,
        sock_sink: bool = True,
        auto_start: bool = False,
    ) -> None:
        self.config = config or AppStateConfig()
        env_production = os.environ.get("KITCHEN_ENV", "").strip().lower() in (
            "production", "prod")
        self.production = env_production or bool(self.config.production)
        env_demo = os.environ.get("KITCHEN_DEMO", "").strip().lower() in (
            "1", "true", "yes", "on")
        self.demo_enabled = not self.production and (
            bool(self.config.demo_enabled) or env_demo)
        if time_scale is not None:
            self.config.time_scale = float(time_scale)
        if self.config.time_scale <= 0:
            raise ValueError("time_scale 必须为正")
        self._lock = threading.RLock()
        self._t0 = time.monotonic()
        self._wall_base = time.time()
        #: 下行发布桥：通道动作裁决通过后经此发布到设备 actions topic。
        #: 由服务装配层（server --broker）注入 MqttGateway.send_action；
        #: 未装配（无 broker）时为 None，通道动作只改互锁状态不下发。
        self._action_publisher: Any | None = None
        self._ticks = 0
        self._last_tick_at: float | None = None
        self._events: deque[dict[str, Any]] = deque(maxlen=self.config.event_capacity)
        self._event_seq = 0
        self._runtime_path = (
            self.config.var_dir / "runtime_state.json"
            if self.config.var_dir is not None else None
        )
        self._runtime_archive_path = (
            self.config.var_dir / "runtime_orders_archive.jsonl"
            if self.config.var_dir is not None else None
        )
        #: 事件游标的写前日志。普通事件仍合并刷快照，但序号先原子落盘，
        #: 保证 os._exit/断电后不会复用旧序号。
        self._event_seq_path = (
            self.config.var_dir / "runtime_event_seq.wal"
            if self.config.var_dir is not None else None
        )
        #: 互锁意图必须先于运行时快照落盘；重启时恢复快照再回放增量。
        self._interlock_journal_path = (
            self.config.var_dir / "runtime_interlocks.wal"
            if self.config.var_dir is not None else None
        )
        #: 规则闩锁持久化：互锁快照会把规则触发源（rule_id）带过重启，引擎
        #: 侧若不落盘闩锁，重启后这些源就等不到 released 判决，会把通道
        #: 闩死（2026-12-05 实测：幽灵燃气告警把 CH1/CH2 闩死，风扇恢复被拦）。
        self._rules_latch_path = (
            self.config.var_dir / "runtime_rules_latch.json"
            if self.config.var_dir is not None else None
        )
        self._archived_order_ids: set[int] = set()
        self._archived_orders_dirty: set[int] = set()
        self._archived_order_revisions: dict[int, int] = {}
        self._restoring_runtime = False
        self._runtime_lock = threading.RLock()
        self._runtime_dirty = False
        self._runtime_timer: threading.Timer | None = None
        self._runtime_flush_interval = 0.2
        self._runtime_stopped = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.audit_anchor: AuditAnchor | None = None
        self._online = bool(online)
        self._vision_runtime = None
        self._vision_last: dict[str, Any] | None = None
        #: 视觉已配置但装配失败的原因（模型加载/配置错误）；看板据此报错，
        #: 而不是笼统显示「视觉运行时未装配」。装配成功时清空。
        self._vision_setup_error = ""

        var = self.config.var_dir
        if var is not None:
            var.mkdir(parents=True, exist_ok=True)

        # ---------------------------------------------------------- 运行时库（A1/A18）
        # db_path 指向 SQLite 文件即启用遥测/告警落库；db_url（mysql://）优先，
        # 走 MySQL 后端。写失败只计数不抛——落库是锦上添花，
        # 不能把采样线程打挂（口径同 AuditLog.write_failures）。
        self.recorder: RuntimeRecorder | None = None
        if self.config.db_url:
            # MySQL：URL 里带口令，绝不落日志；连接失败由 backend 直接抛出
            self.recorder = RuntimeRecorder(
                self.config.db_url, device_id=self.config.device_id
            )
        elif self.config.db_path is not None:
            self.config.db_path.parent.mkdir(parents=True, exist_ok=True)
            self.recorder = RuntimeRecorder(
                self.config.db_path, device_id=self.config.device_id
            )

        # ---------------------------------------------------------- 业务域
        self.repo = MemoryProcessRepository.from_seed(process_seed)
        # 配置日志重放：界面保存的菜品/配方跨重启不丢（seed 是出厂基线，
        # journal 只承载出厂之后的改动）。纯内存（var_dir=None）时自动跳过。
        self._journal_path = (
            self.config.var_dir / "config_journal.jsonl"
            if self.config.var_dir is not None else None
        )
        self._journal_applied, self._journal_skipped = replay_journal(
            self._journal_path, self.repo
        )
        self.staff_repo = MemoryStaffRepository.from_seed(staff_seed)
        # ------------------------------------------------------ 业务落库接线（A23）
        # 写器存在时：仓储/订单/看板共用同一个连接与锁；不存在时全部保持
        # None = 纯内存（既有行为零变化）。写失败只在写器内计数不抛。
        if self.recorder is not None:
            self.repo.recorder = self.recorder
            self.staff_repo.recorder = self.recorder
        self.orders = OrderService(
            self.repo, clock=self.to_datetime, sink=self._persist_order,
        )
        #: 基线物化结果（表 → 行数），写器未启用时为空字典
        self.baseline_written: dict[str, int] = {}
        self.admission = AdmissionController(self.staff_repo)
        self.board = DispatchBoard(
            self.repo, self.orders, clock=self.to_datetime,
            matcher=StaffMatcherAdapter(self.admission),
            kitchen_device_id=self.config.device_id,
        )
        self.disinfection = DisinfectionService(self.repo, clock=self.to_datetime)
        # #14 留样（A3 装配）：域层早已实现，此前只有 demo 脚本手动调。
        # 48h 保存期按 time_scale 折算（演示口径），判定逻辑不变。
        self.retention = RetentionService(
            self.repo, clock=self.to_datetime, time_scale=self.config.time_scale
        )
        # #12/#13：配菜称重 + SOP 分步 + 出餐门禁。TFT 工序屏的唯一入口。
        # 挂在运行时上（而不是每请求 new）是因为工序进度要跨请求保留。
        self.cooking = CookingBoard(
            self.repo, self.orders, clock=self.to_datetime,
        )
        self.cooking.on_change = lambda: self._persist_runtime(sync=True)
        self.board.on_change = lambda: self._persist_runtime(sync=True)
        # 出餐门禁下沉到订单域：通用 /state 与专用 /cooking/serve 共用同一判据。
        self.orders.ready_gate = self.cooking.blockers
        self.orders.on_terminal = self.cooking.close
        # A23：过程执行域的看板接同一个写器（占用/工序/留样/消毒）
        if self.recorder is not None:
            self.board.recorder = self.recorder
            self.disinfection.recorder = self.recorder
            self.retention.recorder = self.recorder
            self.cooking.recorder = self.recorder
            # 基线物化：seed + 配置日志重放后的内存快照 → 配置表（INSERT IGNORE 幂等）
            self.baseline_written = self.recorder.sync_baseline(self.repo, self.staff_repo)
        # 顾客端通道（A9）：令牌/归属/限频/通知。不复制业务逻辑，
        # 下单与催菜仍走上面的 orders——这条通道只做顾客视角的过滤。
        # 令牌摘要 + 订单归属落 customer_journal，重启后顾客凭原令牌继续查单。
        # 装配仍在 guest 之前：回放只恢复会话数据，不触发 guest.bind()。
        self.customer = CustomerService(
            self, journal_path=None if var is None else var / "customer_journal.jsonl",
        )
        # A11 扩展模块：顾客档案/画像/AI 客服/客诉与补偿审批。
        # provider 由环境变量决定（无 key 时为离线规则层，CI 不依赖网络）；
        # guest_journal 与 config_journal 同构，凭证类数据重启不丢。
        # 装配放在 customer 之后：register() 运行时会调用 guest.bind()。
        # AI API 运行时配置：页面保存后落在 var/ai_api_config.json，
        # 重启时先回放它再装配各域，保证"配置一次、重启仍生效"。
        # 回放失败只告警、退回 .env/离线层，绝不让配置文件拖垮服务启动。
        from ..ai.config import apply_config, config_path, load_config
        self._ai_config_path = config_path(var)
        self.llm_provider = make_provider()
        _saved_ai_config = load_config(self._ai_config_path)
        if _saved_ai_config:
            try:
                apply_config(self.llm_provider, _saved_ai_config,
                             path=self._ai_config_path, persist=False)
            except ValueError as exc:
                log.warning("回放 AI API 配置失败，使用环境变量/离线层：%s", exc)
        self.guest = GuestService(
            self, provider=self.llm_provider,
            journal_path=None if var is None else var / "guest_journal.jsonl",
        )
        # A12 扩展模块：经营流水 / 成本 / 毛利净利 / 日报。
        # 装配必须在 guest 之后——sync() 要读已批准的补偿凭证来冲账；
        # provider 复用同一个实例，DeepSeek 配 key 后客诉与日报一起切 live，
        # 不另起一套模型配置与审计口径。
        self.finance = FinanceService(
            self, provider=self.llm_provider,
            journal_path=None if var is None else var / "finance_journal.jsonl",
        )
        # 溯源查询（A9-05）：域层早已有 TraceService，此前只有批次页在用；
        # 顾客扫码要直接查 view/label，这里装配成正式接口。
        self.trace = TraceService(self.repo)
        # A13 扩展模块：食安合规凭证（每日检查表 / 批次一页纸 / 合规日报）。
        # 必须装配在 trace 之后——dossier() 运行时要用 codes_of/view/outbound_blockers。
        # 与 A11/A12 共用同一个 provider 实例，配 key 后三处一起切 live。
        self.compliance = ComplianceService(
            self, provider=self.llm_provider,
            journal_path=None if var is None else var / "compliance_journal.jsonl",
        )
        self.duty = DutyGuard(
            self.admission, clock=self.monotonic, wall_clock=self.to_datetime
        )

        # ---------------------------------------------------------- 安全链路
        self.runtime = KitchenRuntime(
            load_builtin() if rules is None else rules,
            device_id=self.config.device_id,
            wall_clock=self.wall_epoch,
            # #3 返岗刷卡复位要用名册查卡；没有这个回调，复位永远「未知卡号」
            card_lookup=self._flame_card,
        )
        self.supervisor = InterlockSupervisor(
            controller=InterlockController(
                clock=self.wall_epoch,
                journal_path=self._interlock_journal_path,
            ))
        self.controller: InterlockController = self.supervisor.controller
        self._restore_runtime()
        self.health = SensorHealthMonitor(
            clock=self.monotonic,
            # 工单落库需要墙钟：时间戳存的是单调轴，写库前按开单当刻的
            # time_scale 逆变换（口径同 wall_from_monotonic，审查 P1-1）。
            persist_wall=self.wall_from_monotonic,
        )
        if self.recorder is not None:
            self.health.recorder = self.recorder
        # 规则告警工单（P1-1 收口）：`verdict.ticket`（cleanup / gas 处置等）在
        # `_collect` 里开单。时钟用墙钟——与传感器工单的单调轴分开，见模块说明。
        self.rule_tickets = RuleTicketBoard(clock=self.wall_epoch)
        if self.recorder is not None:
            self.rule_tickets.recorder = self.recorder
        self._recover_persisted_ids()

        # 队列与补传：var_dir 没给就落系统临时目录下的固定子目录，
        # **不用 tempfile.mkdtemp()**（本机 TEMP 是 8.3 短名，不可写）
        queue_dir = var if var is not None else Path(".local/tmp/api-api-store")
        if var is None:
            queue_dir.mkdir(parents=True, exist_ok=True)
        self.store = MemoryOfflineStore()
        self.queue = LocalQueue(
            queue_dir / "queue.jsonl", device_id=self.config.device_id,
            capacity=self.config.queue_capacity, wall_clock=self.wall_epoch,
        )
        self.uploader = ReplayUploader(
            self.queue, self.store, device_id=self.config.device_id
        ) if sock_sink else None
        self.offline = OfflineFirstRuntime(
            self.runtime, self.supervisor,
            device_id=self.config.device_id,
            queue=self.queue,
            uploader=self.uploader,
            guards=ConservativeGuards(GuardPolicy(
                time_scale=self.config.time_scale,
                flame_hold_sec=self.config.flame_hold_sec,
            )),
            health=self.health,
            online=self._online,
            clock=self.monotonic,
            wall_clock=self.wall_epoch,
        )
        self.telemetry = TelemetryRing(self.config.history_points)
        self.audit = AuditLog(
            None if var is None else var / "audit.jsonl", clock=self.wall_epoch,
            sql_sink=None if self.recorder is None else self.recorder.append_audit,
        )
        if self.config.audit_anchor_enabled and self.audit.path is not None:
            # 默认写在 var/ 下（运行时产物，不入 git）；审计文件本身在 var/api/，
            # 两者分离。生产把 AUDIT_ANCHOR 日志行收进异机日志才有对比价值。
            anchor_path = self.config.audit_anchor_path or (
                var.parent / "audit_chain_anchor.jsonl"
                if var is not None else self.audit.path.parent.parent / "audit_chain_anchor.jsonl"
            )
            self.audit_anchor = AuditAnchor(
                self.audit, anchor_path,
                interval_sec=self.config.audit_anchor_interval_sec,
            )
        self.order_dispatch = DispatchOrderService(
            self.orders, audit=self.audit, events=self,
        )
        from ..ai import AiService
        self.ai = AiService(
            self, provider=self.llm_provider, dispatch_orders=self.order_dispatch,
            ticket_commands=ApiTicketCommands(self),
            guest_reviews=ApiGuestReview(self),
            dish_commands=ApiDishCommands(self),
            anomaly_facts=ApiAnomalyFacts(self),
            dispatch_facts=ApiDispatchFacts(self),
        )
        # 演示数据：订单、消毒会话、工单。单独一步，方便测试只装空壳
        self.demo = _DemoSeed(self)

        # ---------------------------------------------------------- 定时任务托管（A3）
        # 托管两个真缺的任务（切档/工单升级已在帧内自动化，不经调度器）；
        # 任务结果经 emit 进业务事件流（recorder 存在时同步落库）。
        self.scheduler: TaskScheduler | None = None
        if self.config.scheduler_enabled:
            def _cert_sweep() -> dict[str, Any]:
                sweep = CertificateSweeper(self.staff_repo).run(
                    self.to_datetime().date()
                )
                return {
                    "expired": len(sweep.expired),
                    "expiring_soon": len(sweep.expiring_soon),
                    "blocked_shifts": len(sweep.blocked_shifts),
                    "describe": sweep.describe(),
                }

            def _retention_sweep() -> dict[str, Any]:
                tasks = self.retention.sweep()
                return {
                    "opened": len(tasks),
                    "sample_ids": [task.sample_id for task in tasks],
                }

            self.scheduler = TaskScheduler(
                [
                    JobSpec("certificate-sweep", _cert_sweep,
                            at=self.config.cert_sweep_at),
                    JobSpec("retention-sweep", _retention_sweep,
                            every_sec=self.config.retention_sweep_sec),
                ],
                poll_sec=0.5,
                on_result=lambda name, result: self.emit(f"sched-{name}", result),
            )

        if auto_start:
            self.start()

    # ---------------------------------------------------------------- 时间
    # R5（审查报告 §3/§5.3）：两个时间轴必须用名字区分，不再叫 now/wall。
    # 11-18 的告警刷屏正是把单调秒当 epoch 传进 due_escalations 造成的。
    def monotonic(self) -> float:
        """单调秒（从启动起算，**不受 time_scale 影响**）。只用于计时/超时。"""
        return time.monotonic() - self._t0

    def wall_epoch(self) -> float:
        """加速后的 epoch 秒。展示、落库与业务时间戳用这个。"""
        return self._wall_base + self.monotonic() * self.config.time_scale

    def wall_from_monotonic(self, mono: float) -> float:
        """把** recorded 的单调秒**换算成墙钟（含当前 time_scale）。

        展示层换算历史时间戳必须走这里，不能用「当刻 wall_epoch − 当刻 monotonic」
        得到的漂移量去外推——那个量含 `mono_now × (scale−1)`，加速档下会把
        几小时前开的单显示到几天以后（审查 P1-1，scale=60 时实测偏 113 小时）。

        已知边界：`set_time_scale()` 会把已流逝时间按旧因子结清并重设 `_wall_base`，
        因此跨过变速点的老工单用当前线性式换算仍有偏差。演示期在启动时定档，
        不中途变速；真要支持中途变速，得把开单时的墙钟一并记在工单上。
        """
        return self._wall_base + float(mono) * self.config.time_scale

    def to_datetime(self) -> datetime:
        return datetime.fromtimestamp(self.wall_epoch(), CST)

    def set_time_scale(self, scale: float) -> dict[str, Any]:
        """改加速因子。**要把已经流逝的时间按旧因子结清**，否则历史会被重算。"""
        scale = float(scale)
        if not 1 <= scale <= 3600:
            raise ValueError("time_scale 必须在 1~3600 之间")
        with self._lock:
            elapsed = self.monotonic()
            self._wall_base = self.wall_epoch() - elapsed * scale
            self.config.time_scale = scale
            # `GuardPolicy` 是 frozen dataclass：**整体替换**而不是改字段。
            # 只换 policy 对象、保留 guards 实例，触发状态（燃气基线、长烧计时）
            # 才不会因为「演示时拖了一下滑杆」被清零。
            import dataclasses

            guards = self.offline.guards
            guards.policy = dataclasses.replace(guards.policy, time_scale=scale)
            return self.demo_map()

    def demo_map(self) -> dict[str, Any]:
        """A7-09 要求：**演示阈值与真实值的对应关系可查**（答辩防质疑）。

        静态时长来自 fixtures/kitchen_constants.json（审查报告 §3 P2）；
        长烧时长是运行期配置 `flame_hold_sec`，不写死在常量表里。
        """
        from ..constants import constants as _constants

        scale = self.config.time_scale
        policy = self.offline.guards.policy
        conf = _constants()
        specs = [(row["label"], float(row["real_sec"]), row["note"])
                 for row in conf["demo_durations"]]
        # 长烧项由运行期配置决定，按 JSON 里的 insert_at 插回原顺序
        insert_at = int(conf.get("demo_durations_insert_at", len(specs)))
        specs.insert(insert_at, (
            "#3 长烧无人看管", self.config.flame_hold_sec,
            "设计值：60 分钟无刷卡/按键 → 关气源"))
        rows = []
        for label, real_sec, note in specs:
            effective = real_sec / scale if scale > 1 else real_sec
            rows.append({
                "item": label,
                "real_sec": real_sec,
                "real_text": _duration_text(real_sec),
                "effective_sec": round(effective, 2),
                "effective_text": _duration_text(effective),
                "note": note,
            })
        return {
            "time_scale": scale,
            "scale_note": (
                "1 真实秒 = %.1f 演示秒；仅压缩时间轴，判定逻辑与阈值不变" % scale
                if scale != 1 else "真实时间（未加速）"
            ),
            "hold_effective_sec": round(policy.hold_effective_sec, 2),
            "rows": rows,
            "hard_rule": (
                "所有阈值都是配置值，没有任何一条因为演示被改小；"
                "加速只压缩真实等待时长："
                + ("×%d 下业务时长 1 分钟只需真实等待 %s，判定窗口在业务时间轴上仍是完整的 1 分钟。"
                   % (int(scale), _duration_text(60.0 / scale)) if scale > 1
                   else "当前 ×1 未加速，业务 1 分钟 = 真实等待 1 分钟；推到 ×N 后 1 分钟只需真实等待 60/N 秒。")
            ),
        }

    # ---------------------------------------------------------------- 循环
    def start(self) -> None:
        """起后台采样线程。**幂等**：重复调用不会起第二个线程。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="kitchen-tick", daemon=True
        )
        self._thread.start()
        if self.scheduler is not None:
            self.scheduler.start()
        if self.audit_anchor is not None:
            self.audit_anchor.start()

    def stop(self, *, timeout: float = 3.0) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        if self.scheduler is not None:
            self.scheduler.stop()
            self.scheduler = None
        if self.audit_anchor is not None:
            self.audit_anchor.stop(timeout=timeout)
        with self.orders.state_lock, self._runtime_lock:
            self._runtime_stopped = True
            timer = self._runtime_timer
            self._runtime_timer = None
            if timer is not None:
                timer.cancel()
            try:
                self._flush_runtime_locked()
            except Exception:
                log.exception("停止时运行态刷盘失败")
        if self.recorder is not None:
            self.recorder.close()
            self.recorder = None

    def _loop(self) -> None:
        # 先等一个间隔再采第一帧：接真 broker 时 tick_interval 被推到 3600s
        # 以关闭假采样，但原实现第一帧立即执行——启动瞬间就会打一帧
        # demo 剧情帧进真机帧流（2026-12-05 实测：剧情帧 gas_level=0.78 →
        # 规则#1 误触发 → CH1/CH2 被 P0 闩锁，风扇恢复动作被拦）。演示模式
        # 只晚一个间隔（默认 1s）出第一帧，无感知差异。
        self._stop.wait(max(0.05, min(float(self.config.tick_interval), 5.0)))
        while not self._stop.is_set():
            started = time.monotonic()
            # 每轮重读间隔：数据源开关（/api/demo/sampling）允许运行时在
            # 真机帧模式（3600s ≈ 不触发）与仿真演示模式（1s）之间切换
            interval = max(0.05, float(self.config.tick_interval))
            try:
                if interval >= 3600.0:
                    # 真机模式：tick_interval 是「关闭假采样」的哨兵值。此时
                    # 仍要按真实秒推健康监测，否则链路整体断开时心跳窗口永不
                    # 触发、看板长期 online=true；同时**不再造 demo 帧**（旧实现
                    # 满 3600s 会注入一帧剧情帧污染真机帧流）。
                    self._heartbeat()
                    interval = 5.0
                else:
                    self.tick()
            except Exception:  # noqa: BLE001 - 线程里抛异常会静默死掉，必须兜住
                log.exception("采样线程异常（继续下一帧）")
            spent = time.monotonic() - started
            self._stop.wait(max(0.0, interval - spent))

    def _heartbeat(self) -> None:
        """真机模式心跳：不造帧、不推遥测，只让传感器掉线判定按真实秒推进。

        只调 `health.observe({})`——它内部 `_check_lost` 会对「曾上报过、
        现在超过心跳阈值无读数」的指标自动开工单（工单不自动关，待人工确认）。
        新出现的故障发一条 `fault-escalate` 事件供前端实时展示。
        """
        health = self.offline.health
        if health is None:
            return
        moment = self.monotonic()
        for fault in health.observe({}, now=moment):
            self._emit("fault-escalate", fault.to_payload())

    @property
    def demo_sampling_enabled(self) -> bool:
        """内置仿真采样是否在跑（真机模式把 tick_interval 推到 3600s ≈ 不触发）。"""
        return float(self.config.tick_interval) < 3600.0

    def set_demo_sampling(self, enabled: bool) -> dict[str, Any]:
        """运行时切换内置仿真采样（页面数据源开关）。

        - 开（sim）：没有真机帧时自动补仿真基线帧，纯仿真演示用；
        - 关（mqtt）：不再补仿真帧，页面只显示设备实际上报的字段，防污染数据。

        与 MQTT 网关无关：真机帧到达时网关直接调 `tick(metrics=frame)`，
        本开关只控制「没帧时是否自动造帧」。
        """
        with self._lock:
            self.config.tick_interval = 1.0 if enabled else 3600.0
            return {
                "tick_interval": float(self.config.tick_interval),
                "mode": "sim" if enabled else "mqtt",
            }

    def tick(self, metrics: Mapping[str, float] | None = None) -> StepResult:
        """推进一帧。`metrics` 为空时用仿真档位采样（演示/联调用的就是这条路）。

        `moment`（单调秒）只喂仿真脚本与保护层；`wall`（业务时间）喂工单、
        档位表、遥测与落库。两根轴分开传，见 `offline.tick` 的说明。
        """
        with self._lock:
            moment = self.monotonic()
            wall = self.wall_epoch()
            frame = dict(metrics) if metrics is not None else self.demo.frame(moment)
            interlock_revision = self.controller.revision
            step = self.offline.tick(frame, now=moment, wall_epoch=wall)
            if self.controller.revision != interlock_revision:
                self._persist_runtime(sync=True)
            self.telemetry.push(wall, frame)
            if self.recorder is not None:
                self.recorder.record_frame(frame, datetime.fromtimestamp(wall, CST))
            self._ticks += 1
            self._last_tick_at = moment
            self._collect(step, frame)
            return step

    def _collect(self, step: StepResult, frame: Mapping[str, float]) -> None:
        """把一帧里的「值得推送的东西」转成事件，供 SSE 增量拉取。"""
        for verdict in step.verdicts:
            self._emit("rule", {
                "rule_id": verdict.rule_id, "metric": verdict.metric,
                "event": verdict.event, "level": verdict.level,
                "message": verdict.message, "actions": list(verdict.actions),
            })
        for verdict in step.guard_verdicts:
            self._emit("guard", {
                "rule_id": verdict.rule_id, "event": verdict.event,
                "metric": verdict.metric, "value": verdict.value,
                "raw": verdict.raw, "level": verdict.level,
                "message": verdict.message, "actions": list(verdict.actions),
            })
        # 规则告警工单（P1-1）：`ticket` 只在 fired/latched 时非空；released
        # 只代表回到正常，**不自动关单**——整改是否完成要人来复核，见
        # `resilience/rule_tickets.py` 的两条红线。
        for verdict in (*step.verdicts, *step.guard_verdicts):
            if verdict.ticket:
                self.rule_tickets.open(
                    rule_id=verdict.rule_id, metric=verdict.metric,
                    ticket_type=verdict.ticket, level=verdict.level,
                    message=verdict.message,
                )
            elif verdict.event == "released":
                self.rule_tickets.recover(verdict.rule_id, verdict.metric)
        # 工单时间戳是 `self.monotonic()`（单调秒，见 offline.tick → health.observe），
        # 升级判定必须用同一个时钟域。这条链上踩过三个坑：
        # 1. 判定用 epoch、开单用单调秒（或反过来）→ `now >= due_at + grace`
        #    一边永远成立，工单一开就「超时升级」；另一边永远不成立，升级从不发生；
        # 2. 只发事件不调 `escalate()` → `escalated_at` 一直是 None，
        #    `is_due_for_escalation` 每帧都成立，同一张单每秒发 3 行进
        #    `alarm_events`，跑一天 26 万行，30 GB 盘迟早撑爆（2026-11-18 云端实测）。
        # 正确语义：开单 30 分钟没人接单 → 升级一次（L1→L2），之后不再重复。
        #
        # 为什么工单用单调秒而不是业务时间：故障判定窗口（卡死 300s / 心跳 60s）
        # 量的是真实采样节奏，演示加速不能把它们也压掉，否则每切一个仿真场景都
        # 判一次掉线。展示层负责把单调秒换算成墙钟（`views.ticket_view`）。
        moment = self.monotonic()
        for ticket in self.health.due_escalations(now=moment):
            self.health.escalate(ticket.id, now=moment)
            self._emit("fault-escalate", ticket.to_payload())
        self._sync_degrade_ticket()

    def _sync_degrade_ticket(self) -> None:
        """降级状态 → 独立工单（capability_degraded）。

        `degrade()` 只产出三端横幅，安全能力降级（视觉断、配置滞后）没有
        工单载体：待办里看不见、没人接单、SLA 悬空。交给
        `rule_tickets.sync_degrade` 去重——状态变化才动单，同一条降级不会
        每秒刷一张。失败只记日志：工单同步是旁路，不能拖死采集主路径。

        **节流（每 30 tick 一次）**：`_degrade()` → `vision_status()` 是
        重计算（锁内遍历工位采样覆盖度），演示加速时一个用例 tick 数万次，
        每 tick 都算曾让全量 pytest 从 478s 涨到 70min+（2026-12-03 实测
        回退）。降级是分钟级事实，30 秒粒度足够；指纹机制保证不漏不重。
        """
        if self._ticks % 30:
            return
        try:
            report = self._degrade()
        except Exception:  # noqa: BLE001 - 旁路失败不能拖死 tick
            log.warning("降级工单同步失败", exc_info=True)
            return
        unavailable = [
            str(cap.get("label") or cap.get("key") or "?")
            for cap in report.get("capabilities") or ()
            if cap.get("state") != "full"
        ]
        self.rule_tickets.sync_degrade(
            severity=str(report.get("severity") or "normal"),
            headline=str(report.get("headline") or ""),
            unavailable=unavailable,
            wall_epoch=self.wall_epoch(),
        )

    def _recover_persisted_ids(self) -> None:
        """Align all producers before the server starts accepting requests."""
        if self.recorder is None:
            self.rule_tickets.recover_high_water(
                row.order_no for row in self.rule_tickets.tickets())
            self.health.recover_high_water(
                f"WO-SF-{row.id:04d}" for row in self.health.tickets())
            self.disinfection.recover_high_water(
                row.order_no for row in self.disinfection.tickets)
            self.retention.recover_high_water(
                row.order_no for row in self.retention.tasks)
            return
        try:
            with self.recorder._lock:
                row = self.recorder.conn.query(
                    "SELECT COALESCE(MAX(id), 0) FROM station_occupancy", [])[0]
            self.board.recover_high_water(int(row[0] or 0))
        except Exception as exc:
            raise RuntimeError("工位占用 ID 高水位恢复失败，拒绝启动") from exc
        try:
            order_id, item_id = self.recorder.order_id_bounds()
            self.orders.align_ids(order_id, item_id)
        except Exception as exc:
            raise RuntimeError("订单 ID 高水位恢复失败，拒绝启动") from exc
        self.rule_tickets.recover_high_water()
        self.health.recover_high_water()
        self.disinfection.recover_high_water()
        self.retention.recover_high_water()

    def _restore_runtime(self) -> None:
        # 与所有运行时写路径保持一致：先订单状态锁，再运行时锁。
        with self.orders.state_lock, self._runtime_lock:
            self._restore_runtime_locked()

    def _restore_runtime_locked(self) -> None:
        if self._runtime_path is None and self.recorder is None:
            return
        snapshot_exists = bool(self._runtime_path and self._runtime_path.exists())
        archive_exists = bool(self._runtime_archive_path and self._runtime_archive_path.exists())
        cursor_exists = bool(self._event_seq_path and self._event_seq_path.exists())
        journal_exists = bool(
            self._interlock_journal_path and self._interlock_journal_path.exists())
        if (not snapshot_exists and not archive_exists and not cursor_exists
                and not journal_exists and self.recorder is None):
            return
        replayed = 0
        try:
            archived = self._load_runtime_archive()
            snapshot = (json.loads(self._runtime_path.read_text(encoding="utf-8"))
                        if snapshot_exists else {})
            data = self._merge_runtime_sources(archived, snapshot)
            if self.recorder is not None:
                data = self._merge_db_order_runtime(self.recorder.order_runtime(), data)
            cursor_seq = self._load_event_seq()
            self._restoring_runtime = True
            self.orders.restore_runtime(data.get("orders") or {})
            self.controller.restore_runtime(data.get("interlocks") or {})
            replayed = self.controller.replay_trip_intents()
            self._restore_rules_latch_locked()
            self.cooking.restore_runtime(data.get("cooking") or [])
            self.board.restore_runtime(data.get("occupancy") or [])
            self._event_seq = max(
                self._event_seq, int(data.get("event_seq") or 0), cursor_seq)
            for row in data.get("customers") or []:
                key = str(row.get("token_sha256") or "")
                if len(key) == 64:
                    self.customer._orders[key] = {
                        int(order_id) for order_id in row.get("orders") or []
                        if int(order_id) in self.orders._orders
                    }
            restored_profiles: dict[str, tuple[tuple, dict[str, Any]]] = {}
            for order in sorted(self.orders.orders(), key=lambda row: row.id):
                for event in self.orders.events(order.id):
                    detail = event.detail
                    customer_key = str(detail.get("customer_key") or "")
                    if len(customer_key) != 64:
                        continue
                    self.customer._orders.setdefault(customer_key, set()).add(order.id)
                    action = detail.get("action")
                    if action not in {"place", "customer_table"}:
                        continue
                    profile = {
                        "table_id": (detail.get("table_id") if action == "customer_table"
                                     else order.table_id),
                        "customer_ref": detail.get("customer_ref"),
                        "guest_key": detail.get("guest_key"),
                    }
                    rank = (order.id, int(detail.get("_event_seq") or 0))
                    previous = restored_profiles.get(customer_key)
                    if previous is None or rank >= previous[0]:
                        restored_profiles[customer_key] = (rank, profile)
            for customer_key, (_, profile) in restored_profiles.items():
                # 有订单后，改桌与下单都先写 DB；DB 会话事实必须覆盖可能更旧的 journal。
                self.customer._profiles[customer_key] = profile
            log.info("运行态恢复：%d 单 / %d 道在制工序 / 事件游标 %d",
                     len(self.orders.orders()), len(self.cooking.export_runtime()), self._event_seq)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            log.error("运行态恢复失败，拒绝按不完整状态启动：%s", exc)
            raise
        finally:
            self._restoring_runtime = False
        if replayed:
            # WAL 已回放但快照仍是旧 revision；立即收口，避免下次重启重复回放。
            self._persist_runtime(sync=True)

    def _merge_db_order_runtime(self, database: dict, snapshot: dict) -> dict:
        """数据库是已提交事实源；按版本合并，并按事件流重放订单/子项状态。"""
        data = dict(snapshot)
        payload = snapshot.get("orders") or {}
        current = {int(row["id"]): row for row in payload.get("orders") or []}
        events_by_order: dict[int, list[dict]] = {}
        for event in payload.get("events") or []:
            events_by_order.setdefault(int(event["order_id"]), []).append(event)
        db_orders = {int(row["id"]): row for row in database.get("orders") or []}
        db_events: dict[int, list[dict]] = {}
        placements: dict[int, dict] = {}
        for event in database.get("events") or []:
            order_id = int(event["order_id"])
            db_events.setdefault(order_id, []).append(event)
            if (event.get("detail") or {}).get("action") == "place":
                placements[order_id] = event["detail"]
        db_idem = {
            (str(row.get("channel") or ""), str(row.get("event_id") or "")): row
            for row in database.get("idem") or []
        }
        snapshot_idem = {
            (str(row.get("channel") or ""), str(row.get("event_id") or "")): row
            for row in payload.get("idem") or []
        }
        tentative_keys = {key for key, row in snapshot_idem.items()
                          if row.get("committed", True) is False}
        db_event_keys = {
            (str(event.get("channel") or "tft"), str(event.get("client_event_id") or ""))
            for event in database.get("events") or [] if event.get("client_event_id")
        }
        selected_db: set[int] = set()
        for order_id, row in db_orders.items():
            old = current.get(order_id)
            if old is not None and int(old.get("version") or 0) > int(row.get("version") or 0):
                continue
            placement = placements.get(order_id) or {}
            snapshots = {int(item["id"]): item for item in placement.get("item_snapshots") or []}
            events = [OrderEvent(
                order_id=order_id,
                from_state=str(event.get("from_state") or ""),
                to_state=str(event.get("to_state") or ""),
                ts=parse_datetime(event.get("ts")),
                actor=str(event.get("actor") or ""),
                channel=str(event.get("channel") or "tft"),
                client_event_id=event.get("client_event_id"),
                detail=dict(event.get("detail") or {}),
            ) for event in db_events.get(order_id, [])]
            replayed = replay_events(events)
            if events:
                row["state"] = replayed["state"].value
                row["version"] = max(int(row.get("version") or 0), len(events))
            for item in row.get("items") or []:
                item_state = replayed["items"].get(int(item["id"]))
                if item_state is not None:
                    item["state"] = item_state.value
                if int(item["id"]) in replayed["stations"]:
                    item["station_id"] = replayed["stations"][int(item["id"])]
                saved = snapshots.get(int(item["id"]), {})
                try:
                    dish = self.repo.dish(int(item["dish_id"]))
                except Exception:
                    dish = None
                item.setdefault("dish_name", saved.get("dish_name") or getattr(dish, "name", ""))
                item.setdefault("recipe_id", saved.get("recipe_id"))
                item.setdefault("unit_price", saved.get("unit_price", getattr(dish, "price", 0.0)))
                item.setdefault("note", "")
            profile = self.customer._profiles.get(str(placement.get("customer_key") or "")) or {}
            if row.get("customer_ref") is None:
                row["customer_ref"] = placement.get("customer_ref") or profile.get("customer_ref")
            if row.get("guest_key") is None:
                row["guest_key"] = placement.get("guest_key") or profile.get("guest_key")
            if old is not None:
                for key in ("customer_ref", "guest_key"):
                    if row.get(key) is None:
                        row[key] = old.get(key)
            current[order_id] = row
            selected_db.add(order_id)
            if int(row.get("version") or 0) >= int((old or {}).get("version") or 0):
                merged_events = list(db_events.get(order_id, []))
                db_event_by_key = {
                    (str(event.get("channel") or "tft"),
                     str(event.get("client_event_id") or "")): event
                    for event in merged_events if event.get("client_event_id")
                }
                snapshot_events = events_by_order.get(order_id, [])

                def event_signature(row: dict) -> tuple:
                    detail = dict(row.get("detail") or {})
                    detail.pop("_event_seq", None)
                    return (
                        int(row["order_id"]), str(row.get("from_state") or ""),
                        str(row.get("to_state") or ""), str(row.get("actor") or ""),
                        str(row.get("channel") or "tft"),
                        str(row.get("client_event_id") or ""),
                        parse_datetime(row.get("ts")).replace(microsecond=0),
                        json.dumps(detail, ensure_ascii=False, sort_keys=True, default=str),
                    )

                db_matches: dict[int, dict] = {}
                matched_db_ids: set[int] = set()
                for snapshot_index, snapshot_event in enumerate(snapshot_events):
                    key = (str(snapshot_event.get("channel") or "tft"),
                           str(snapshot_event.get("client_event_id") or ""))
                    matched = db_event_by_key.get(key) if snapshot_event.get("client_event_id") else None
                    if matched is None:
                        signature = event_signature(snapshot_event)
                        matched = next((row for row in merged_events
                                        if id(row) not in matched_db_ids
                                        and event_signature(row) == signature), None)
                    if matched is not None:
                        db_matches[snapshot_index] = matched
                        matched_db_ids.add(id(matched))
                snapshot_to_merged = dict(db_matches)

                for index, event in enumerate(snapshot_events):
                    key = (str(event.get("channel") or "tft"),
                           str(event.get("client_event_id") or ""))
                    if (not event.get("client_event_id") or key not in tentative_keys
                            or key in db_event_keys):
                        continue
                    sequence = (event.get("detail") or {}).get("_event_seq")
                    position = None
                    if sequence is not None:
                        position = next((
                            index for index, existing in enumerate(merged_events)
                            if (existing.get("detail") or {}).get("_event_seq") is not None
                            and int((existing.get("detail") or {})["_event_seq"]) > int(sequence)
                        ), None)
                    if position is None:
                        later = next((db_matches[later_index]
                                      for later_index in range(index + 1, len(snapshot_events))
                                      if later_index in db_matches), None)
                        previous = next((snapshot_to_merged[previous_index]
                                         for previous_index in range(index - 1, -1, -1)
                                         if previous_index in snapshot_to_merged), None)
                        if later is not None:
                            position = next(i for i, row in enumerate(merged_events) if row is later)
                        else:
                            event_time = parse_datetime(event.get("ts")).replace(microsecond=0)
                            position = next((
                                i for i, row in enumerate(merged_events)
                                if parse_datetime(row.get("ts")).replace(microsecond=0) >= event_time
                            ), len(merged_events))
                            if previous is not None:
                                previous_position = next(
                                    i for i, row in enumerate(merged_events) if row is previous)
                                position = max(position, previous_position + 1)
                    merged_events.insert(position, event)
                    snapshot_to_merged[index] = event
                events_by_order[order_id] = merged_events
                if len(merged_events) != len(db_events.get(order_id, [])):
                    replayed = replay_events([
                        OrderEvent(
                            order_id=order_id, from_state=str(event.get("from_state") or ""),
                            to_state=str(event.get("to_state") or ""),
                            ts=parse_datetime(event.get("ts")),
                            actor=str(event.get("actor") or ""),
                            channel=str(event.get("channel") or "tft"),
                            client_event_id=event.get("client_event_id"),
                            detail=dict(event.get("detail") or {}),
                        ) for event in merged_events
                    ])
                    row["state"] = replayed["state"].value
                    row["version"] = max(int(row.get("version") or 0), len(merged_events))
                    for item in row.get("items") or []:
                        item_state = replayed["items"].get(int(item["id"]))
                        if item_state is not None:
                            item["state"] = item_state.value
                        if int(item["id"]) in replayed["stations"]:
                            item["station_id"] = replayed["stations"][int(item["id"])]
        merged_idem = {key: row for key, row in snapshot_idem.items()
                       if int(row["order_id"]) not in selected_db or key in tentative_keys}
        merged_idem.update(db_idem)
        data["orders"] = {
            **payload,
            "orders": [current[key] for key in sorted(current)],
            "events": [event for key in sorted(events_by_order) for event in events_by_order[key]],
            "idem": list(merged_idem.values()),
        }
        data["orders"]["next_order"] = max(int(payload.get("next_order") or 0),
                                           int(database.get("next_order") or 0))
        data["orders"]["next_item"] = max(int(payload.get("next_item") or 0),
                                          int(database.get("next_item") or 0))
        data["next_order"] = data["orders"]["next_order"]
        data["next_item"] = data["orders"]["next_item"]
        return data

    @staticmethod
    def _parse_runtime_archive_line(line: str) -> tuple[int, dict[str, Any]]:
        """解析一条完整归档记录，校验后续合并代码依赖的字段。"""
        row = json.loads(line)
        if not isinstance(row, dict):
            raise TypeError("归档行不是对象")
        order = row["order"]
        if not isinstance(order, dict):
            raise TypeError("归档 order 不是对象")
        def exact_int(value: Any, field: str) -> int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"归档 {field} 必须是整数")
            return value

        order_id = exact_int(order["id"], "order.id")
        events = row.get("events", [])
        idem = row.get("idem", [])
        if not isinstance(events, list) or not isinstance(idem, list):
            raise TypeError("归档 events/idem 必须是数组")
        for event in events:
            if not isinstance(event, dict):
                raise TypeError("归档 events 必须逐项为对象")
            if exact_int(event["order_id"], "event.order_id") != order_id:
                raise ValueError("归档 event 的 order_id 与父订单不一致")
            if not isinstance(event["from_state"], str) or not event["from_state"].strip():
                raise ValueError("归档 event 缺少 from_state")
            if not isinstance(event["to_state"], str) or not event["to_state"].strip():
                raise ValueError("归档 event 缺少 to_state")
            parse_datetime(str(event["ts"]))
            detail = event.get("detail")
            if detail is not None and not isinstance(detail, dict):
                raise TypeError("归档 event 的 detail 必须是对象")
            if isinstance(detail, dict):
                for field in ("_event_seq", "item_id", "station_id", "urge_count"):
                    if field in detail and detail[field] is not None:
                        exact_int(detail[field], f"event.detail.{field}")
        for item in idem:
            if not isinstance(item, dict):
                raise TypeError("归档 idem 必须逐项为对象")
            if exact_int(item["order_id"], "idem.order_id") != order_id:
                raise ValueError("归档 idem 的 order_id 与父订单不一致")
            if not isinstance(item.get("channel"), str) or not item["channel"].strip():
                raise ValueError("归档 idem 缺少 channel")
            if not isinstance(item.get("event_id"), str) or not item["event_id"].strip():
                raise ValueError("归档 idem 缺少 event_id")
            if "committed" in item and not isinstance(item["committed"], bool):
                raise TypeError("归档 idem 的 committed 必须是布尔值")
        event_seq = exact_int(row.get("event_seq", 0), "event_seq")
        if event_seq < 0:
            raise ValueError("归档 event_seq 不能为负数")
        return order_id, {
            "order": order, "events": events, "idem": idem, "event_seq": event_seq,
        }

    def _load_runtime_archive(self) -> dict[str, Any]:
        """读取追加式已完成订单归档；无换行结尾的崩溃残留不算已提交记录。"""
        empty: dict[str, Any] = {"orders": [], "events": [], "idem": [], "event_seq": 0}
        if self._runtime_archive_path is None or not self._runtime_archive_path.exists():
            return empty
        orders: dict[int, dict] = {}
        events: dict[int, list[dict]] = {}
        idem: dict[int, list[dict]] = {}
        event_seq = 0
        lines = self._runtime_archive_path.read_bytes().splitlines(keepends=True)
        for line_no, raw in enumerate(lines, 1):
            if not raw.endswith(b"\n"):
                log.warning("发现未写完的订单归档行 %d，忽略其余后缀", line_no)
                break
            try:
                line = raw.decode("utf-8")
                if not line.strip():
                    continue
                order_id, row = self._parse_runtime_archive_line(line)
            except (UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                log.warning("发现损坏的订单归档行 %d，忽略其余后缀：%s", line_no, exc)
                break
            orders[order_id] = row["order"]
            events[order_id] = row["events"]
            idem[order_id] = row["idem"]
            event_seq = max(event_seq, row["event_seq"])
        self._archived_order_ids = set(orders)
        return {
            "orders": list(orders.values()),
            "events": [event for rows in events.values() for event in rows],
            "idem": [row for rows in idem.values() for row in rows],
            "event_seq": event_seq,
        }

    def _truncate_runtime_archive(self, length: int) -> None:
        path = self._runtime_archive_path
        if path is None:
            return
        with path.open("r+b") as stream:
            stream.truncate(length)
            stream.flush()
            os.fsync(stream.fileno())
        self._fsync_directory(path.parent)

    def _repair_runtime_archive_tail(self) -> int:
        """截到最后一个完整有效 JSONL 记录，保留前缀并返回可追加的字节边界。"""
        path = self._runtime_archive_path
        if path is None or not path.exists():
            return 0
        data = path.read_bytes()
        valid_end = 0
        for raw in data.splitlines(keepends=True):
            if not raw.endswith(b"\n"):
                break
            try:
                line = raw.decode("utf-8")
                if not line.strip():
                    valid_end += len(raw)
                    continue
                self._parse_runtime_archive_line(line)
            except (UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                break
            valid_end += len(raw)
        if valid_end != len(data):
            log.warning("修复订单归档 torn tail：保留 %d/%d 字节", valid_end, len(data))
            self._truncate_runtime_archive(valid_end)
        return valid_end

    @staticmethod
    def _merge_runtime_sources(archived: dict, snapshot: dict) -> dict:
        """按订单版本合并归档与快照，避免替换快照前崩溃时旧状态回退。"""
        snapshot_orders_payload = snapshot.get("orders") or {}
        snapshot_orders = {
            int(row["id"]): row for row in snapshot_orders_payload.get("orders") or []
        }
        archived_orders = {
            int(row["id"]): row for row in archived.get("orders", [])
        }
        merged_orders = {**archived_orders, **snapshot_orders}
        for order_id in archived_orders.keys() & snapshot_orders.keys():
            archived_row = archived_orders[order_id]
            snapshot_row = snapshot_orders[order_id]
            if (int(archived_row.get("version") or 0), str(archived_row.get("updated_at") or "")) > (
                    int(snapshot_row.get("version") or 0), str(snapshot_row.get("updated_at") or "")):
                merged_orders[order_id] = archived_row
        snapshot_ids = set(snapshot_orders)
        archived_ids = set(archived_orders)
        newer_archived_ids = {
            order_id for order_id in archived_ids & snapshot_ids
            if merged_orders[order_id] is archived_orders[order_id]
        }
        excluded_snapshot_ids = newer_archived_ids
        data = dict(snapshot)
        data["event_seq"] = max(
            int(snapshot.get("event_seq") or 0), int(archived.get("event_seq") or 0))
        data["orders"] = {
            **snapshot_orders_payload,
            "orders": [merged_orders[key] for key in sorted(merged_orders)],
            "events": [
                row for row in archived.get("events", [])
                if int(row.get("order_id")) not in snapshot_ids
                or int(row.get("order_id")) in newer_archived_ids
            ] + [
                row for row in snapshot_orders_payload.get("events", [])
                if int(row.get("order_id")) not in excluded_snapshot_ids
            ],
            "idem": [
                row for row in archived.get("idem", [])
                if int(row.get("order_id")) not in snapshot_ids
                or int(row.get("order_id")) in newer_archived_ids
            ] + [
                row for row in snapshot_orders_payload.get("idem", [])
                if int(row.get("order_id")) not in excluded_snapshot_ids
            ],
        }
        return data

    def _persist_runtime(self, *, sync: bool = False) -> None:
        """Coalesce telemetry/event snapshots; order commits and stop stay synchronous."""
        with self.orders.state_lock, self._runtime_lock:
            if self._runtime_path is None or self._restoring_runtime:
                return
            self._runtime_dirty = True
            if not sync:
                self._schedule_runtime_flush()
                return
            self._flush_runtime_locked()

    def _schedule_runtime_flush(self) -> None:
        if self._runtime_timer is not None or self._runtime_stopped:
            return
        self._runtime_timer = threading.Timer(
            self._runtime_flush_interval, self._flush_runtime)
        self._runtime_timer.daemon = True
        self._runtime_timer.start()

    def _flush_runtime(self) -> None:
        with self.orders.state_lock, self._runtime_lock:
            self._runtime_timer = None
            if self._runtime_path is None or self._restoring_runtime:
                return
            try:
                self._flush_runtime_locked()
            except Exception:
                # Timer 线程不能因一次磁盘故障静默死亡；dirty 保留待下轮重试。
                log.warning("运行态延迟刷盘失败", exc_info=True)

    def _flush_runtime_locked(self) -> None:
        if not self._runtime_dirty:
            return
        all_orders = self.orders.orders()
        if self._runtime_archive_path is not None:
            closing_ids = {
                order.id for order in all_orders
                if order.state.value in {"served", "cancelled"}
                and order.id not in self._archived_order_ids
            }
            changed_archived_ids = self._archived_orders_dirty & {
                order.id for order in all_orders
            }
            archive_ids = closing_ids | changed_archived_ids
            if archive_ids:
                self._archive_closed_orders(self.orders.export_runtime(archive_ids))
                self._archived_orders_dirty.difference_update(changed_archived_ids)
        active_ids = {
            order.id for order in all_orders
            if order.id not in self._archived_order_ids
        }
        orders_runtime = self.orders.export_runtime(active_ids)
        data = {
            "event_seq": self._event_seq,
            "orders": orders_runtime,
            "cooking": self.cooking.export_runtime(),
            "occupancy": self.board.export_runtime(),
            "interlocks": self.controller.export_runtime(),
            "customers": [
                {"token_sha256": key, "orders": sorted(order_ids)}
                for key, order_ids in self.customer._orders.items()
            ],
        }
        temporary = self._runtime_path.with_suffix(".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, default=str)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self._runtime_path)
            self._fsync_directory(self._runtime_path.parent)
        except Exception:
            self._runtime_dirty = True
            log.warning("运行态快照写入失败（保留旧快照）", exc_info=True)
            raise
        # 规则闩锁跟随运行态刷盘节奏落盘：只在闩锁真正变化时写（引擎脏标记），
        # 否则互锁快照里的规则源会在重启后变成孤儿（见 _reconcile_rule_sources_locked）。
        if self._rules_latch_path is not None:
            try:
                self.runtime.engine.persist_if_dirty(str(self._rules_latch_path))
            except Exception:  # noqa: BLE001 - 闩锁落盘失败不拖垮运行态刷盘
                log.warning("规则闩锁状态落盘失败（下轮刷盘重试）", exc_info=True)
        self._runtime_dirty = False

    def _archive_closed_orders(self, orders_runtime: dict) -> None:
        """已完成订单移到追加式归档，主快照不再随历史体积增长。"""
        if self._runtime_archive_path is None:
            return
        closed = [row for row in orders_runtime.get("orders", [])
                  if str(row.get("state")) in {"served", "cancelled"}]
        if not closed:
            return
        closed_ids = {int(row["id"]) for row in closed}
        records = [{
            "order": row,
            "event_seq": self._event_seq,
            "events": [event for event in orders_runtime.get("events", [])
                       if int(event["order_id"]) == int(row["id"])],
            "idem": [item for item in orders_runtime.get("idem", [])
                     if int(item["order_id"]) == int(row["id"])],
        } for row in closed]
        self._runtime_archive_path.parent.mkdir(parents=True, exist_ok=True)
        # 先完成序列化，避免第 N 条 JSON 失败时前 N-1 条已成为半次提交。
        payload = b"".join(
            (json.dumps(record, ensure_ascii=False, default=str) + "\n").encode("utf-8")
            for record in records
        )
        prior_length = self._repair_runtime_archive_tail()
        try:
            with self._runtime_archive_path.open("ab") as stream:
                written = stream.write(payload)
                if written != len(payload):
                    raise OSError(f"订单归档短写：{written}/{len(payload)} 字节")
                stream.flush()
                os.fsync(stream.fileno())
            self._fsync_directory(self._runtime_archive_path.parent)
        except Exception:  # noqa: BLE001 - 写、flush、fsync 任一失败都回滚本次追加
            try:
                self._truncate_runtime_archive(prior_length)
            except Exception:  # noqa: BLE001 - 保留原始写错误，另行暴露回滚失败
                log.exception("订单归档部分写入回滚失败（目标长度 %d）", prior_length)
            raise
        self._archived_order_ids.update(closed_ids)
        for order_id in closed_ids:
            self._archived_order_revisions[order_id] = (
                self._archived_order_revisions.get(order_id, 0) + 1)

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        if os.name == "nt":
            return
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _load_event_seq(self) -> int:
        if self._event_seq_path is None or not self._event_seq_path.exists():
            return 0
        value = int(self._event_seq_path.read_text(encoding="utf-8").strip())
        if value < 0:
            raise ValueError("事件游标不能为负数")
        return value

    def _persist_event_seq(self, value: int) -> None:
        """先落游标再暴露事件；避免延迟快照期间立即崩溃造成序号回退。"""
        if self._event_seq_path is None:
            return
        temporary = self._event_seq_path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            stream.write(f"{value}\n")
            stream.flush()
            os.fsync(stream.fileno())
        # Windows 上目标文件被杀毒/索引/其他读者短暂占用时，os.replace 会返回
        # WinError 5（PermissionError）。这是热路径，只做毫秒级有界重试：
        # 最多 5 次、总退避 0.24s；耗尽仍抛原异常，不吞错。
        delay = 0.02
        for attempt in range(5):
            try:
                os.replace(temporary, self._event_seq_path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.1)
        self._fsync_directory(self._event_seq_path.parent)

    def _emit(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.orders.state_lock, self._runtime_lock:
            next_seq = self._event_seq + 1
            self._persist_event_seq(next_seq)
            self._event_seq = next_seq
            row = {
                "seq": self._event_seq,
                "kind": kind,
                "ts": round(self.wall_epoch(), 3),
                "time": self.to_datetime().strftime("%H:%M:%S"),
                **body,
            }
            self._events.append(row)
            self._persist_runtime()
        if self.recorder is not None:
            self.recorder.record_event(kind, row, self.to_datetime())
        return row

    def emit(self, kind: str, body: Mapping[str, Any] | None = None,
             **extra: Any) -> dict[str, Any]:
        """给写接口用：业务事件也走同一条流，前端只订阅一个端点。

        同时接受「一个字典」和「关键字」两种写法：调用方有的地方手里已经有
        现成的 payload，非要它再拆成 kwargs 只是多一次手抄。
        """
        merged = dict(body or {})
        merged.update(extra)
        return self._emit(kind, merged)

    def _persist_order(self, order: Any, event: Any) -> None:
        """原子提交订单与事件；运行态 JSON 只是可延迟重建的缓存。"""
        if self.recorder is None:
            if order.id in self._archived_order_ids:
                self._archived_orders_dirty.add(order.id)
            archive_revision = self._archived_order_revisions.get(order.id, 0)
            try:
                self._persist_runtime(sync=True)
            except Exception:
                if self._archived_order_revisions.get(order.id, 0) == archive_revision:
                    raise
                log.exception("订单归档已提交，但运行态快照写入失败（保留待重试）")
            return
        if not self.recorder.persist_order_with_event(order, event):
            raise OSError("订单与事件提交落库失败")
        if order.id in self._archived_order_ids:
            self._archived_orders_dirty.add(order.id)
        try:
            self._persist_runtime(sync=True)
        except Exception:
            # 数据库已提交：再抛错会让幂等重试重复插入事件。保留 dirty，由后续
            # 定时刷盘或 stop() 重试，不能把已提交事务伪装成失败。
            log.exception("订单已落库，但运行态快照写入失败（保留待重试）")

    def journal_config(self, record: dict[str, Any]) -> bool:
        """配置写操作落盘（跨重启重放）。写失败返回 False，由调用方提示。"""
        return append_journal(self._journal_path, record)

    def events(self, since: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """无游标取最近 N 条；有游标按 seq 升序取首批，避免积压跳号。"""
        with self._lock:
            if since is None:
                rows = list(self._events)
                return rows[-limit:] if limit > 0 else rows
            rows = [row for row in self._events if row["seq"] > int(since)]
            return rows[:limit] if limit > 0 else rows

    @property
    def anomaly_facts(self):
        return self.ai.anomaly_facts

    @property
    def dispatch_facts(self):
        return self.ai.dispatch_facts

    @property
    def device_id(self) -> str:
        return self.config.device_id

    @property
    def event_seq(self) -> int:
        return self._event_seq

    @property
    def ticks(self) -> int:
        return self._ticks

    # ---------------------------------------------------------------- 网络
    def set_online(self, online: bool) -> dict[str, Any]:
        report = self.offline.set_online(online, wall_epoch=self.wall_epoch())
        self._online = bool(online)
        self._emit("network", {"online": self._online,
                               "queued": len(self.queue)})
        return {
            "online": self._online,
            "replay": None if report is None else report.to_payload(),
            "queued": len(self.queue),
        }

    def flush(self) -> dict[str, Any]:
        report = self.offline.flush()
        return {
            "online": self.offline.online,
            # offline 时 report 为 None（offline.flush 不做网络 IO 的契约）：
            # 前端据 online/replay 判断「断网中补传被拒」，不弹成功提示。
            "replay": None if report is None else report.to_payload(),
            "queued": len(self.queue),
            "store_rows": len(self.store),
        }

    # ---------------------------------------------------------------- 聚合快照
    def overview(self) -> dict[str, Any]:
        """一次拿全：九个页面共用，避免现场 wifi 下打十几个请求。"""
        with self._lock:
            return self._overview()

    def _overview(self) -> dict[str, Any]:
        # 必须走 supervisor：它保留已回落触发源，controller 的快照只有当前源。
        channels = self.supervisor.channel_view()
        degrade = self.degrade()
        moment = self.wall_epoch()
        recent_events = self.events(limit=200)
        for name, row in channels.items():
            sources = set(row.get("sources", {})) | set(row.get("last_sources", []))
            related = [event for event in recent_events
                       if event.get("rule_id") in sources
                       or (event.get("kind") == "channel" and event.get("channel") == name)]
            if related:
                row["last_event"] = related[-1]
        telemetry = self.telemetry.latest()
        for row in telemetry.values():
            row["age_sec"] = None if row["ts"] is None else round(max(0.0, moment - row["ts"]), 1)
            row["stale"] = row["ts"] is None or row["age_sec"] > 10
        return {
            "device_id": self.config.device_id,
            "server_time": self.to_datetime().isoformat(timespec="seconds"),
            "epoch": round(self.wall_epoch(), 3),
            "time_scale": self.config.time_scale,
            "online": self._online,
            "ticks": self._ticks,
            "profile": self.runtime.engine.profile,
            "channels": channels,
            "degrade": degrade,
            "telemetry": telemetry,
            "recent_events": recent_events,
            "pending_tickets": [
                {**ticket.to_payload(), "id": f"rule-{ticket.id}"}
                for ticket in self.rule_tickets.tickets(open_only=True)
            ] + [
                {**ticket.to_payload(), "source": "sensor"}
                for ticket in self.health.tickets(open_only=True)
            ] + [
                {"id": f"dis-{record.id}", "state": record.state,
                 "level": 2 if record.state == "failed" else 1,
                 "message": record.describe(), "source": "disinfection"}
                for record in self.disinfection.records if not record.passed
            ] + [
                {"id": f"rw-{ticket.id}", "state": ticket.state,
                 "level": 2, "message": ticket.describe(), "source": "disinfection"}
                for ticket in self.disinfection.tickets if ticket.state != "closed"
            ],
            "environment": {
                "demo_enabled": self.demo_enabled,
                "time_scale": self.config.time_scale,
            },
            "counts": {
                "orders_open": len(self.orders.open_orders()),
                "queue": len(self.queue),
                "stations": len(self.repo.stations()),
                "busy_stations": len(self.board.occupancies()),
                "tickets_open": len([t for t in self.health.tickets(open_only=True)])
                + self.rule_tickets.open_count(),
                "guards": len(self.offline.guards.tripped()),
            },
            "guards": {
                "tripped": list(self.offline.guards.tripped()),
                "snapshot": self.offline.guards.snapshot(),
            },
            "metric_limits": self._metric_limits(),
            "disinfection_active": self._disinfection_active(),
            "event_seq": self._event_seq,
        }

    def _metric_limits(self) -> dict[str, dict[str, Any]]:
        """读数旁显示实际生效判据；没有范围规则的电流不伪造正常区间。"""
        result: dict[str, dict[str, Any]] = {}
        for rule in self.runtime.engine.get_rules():
            if not rule.enabled or not rule.accepts_profile(
                    self.runtime.engine.profile, self.runtime.engine.dataset):
                continue
            row = result.setdefault(rule.metric, {"rules": []})
            row["rules"].append({
                "id": rule.id, "op": rule.op, "threshold": rule.threshold,
                "lower": rule.lower, "upper": rule.upper,
                "level": rule.level, "bound_text": rule.describe_bound(),
            })
            if rule.op == ">":
                row["max"] = rule.threshold if "max" not in row else min(row["max"], rule.threshold)
            elif rule.op == "<":
                row["min"] = rule.threshold if "min" not in row else max(row["min"], rule.threshold)
            elif rule.op == "in":
                row.update(min=rule.lower, max=rule.upper)
        # 保护阈值是独立事实；states() 未采样时为空，也必须给出。
        policy = self.offline.guards.policy
        for metric, threshold in (
            (policy.gas_metric, policy.gas_surge_abs),
            (policy.hood_metric, policy.hood_overheat),
            (policy.sterilize_metric, policy.sterilize_overheat),
        ):
            row = result.setdefault(metric, {"rules": []})
            row["protection_max"] = min(row["protection_max"], threshold) if "protection_max" in row else threshold
        result.setdefault("sct_current", {
            "note": "仅 0 A 不能判故障：需结合排风指令与设备反馈核验",
        })
        return result

    def _disinfection_active(self) -> dict[str, Any] | None:
        session = self.disinfection._active(None)
        if session is None:
            return None
        record = session.record
        return {
            "id": record.id, "state": record.state,
            "cumulative_sec": round(record.cumulative_sec, 1),
            "remaining_sec": round(session.remaining_sec, 1),
            "target_c": session.policy.target_c, "hold_c": session.policy.hold_c,
            "note": (f"仅 {session.policy.target_c:g}~{session.policy.hold_c:g}℃ "
                     "区间累计达标时长；当前温度不等于已达标"),
        }

    def vision_on_duty(self, station_id: int):
        """工位当前在岗人（违规处置用：本人不能复核自己的违规）。"""
        for occupancy in self.board.occupancies():
            if int(occupancy.station_id) == int(station_id) and occupancy.state == "open":
                return self.staff_repo.staff(int(occupancy.staff_id))
        return None

    def vision_notify(self, kind: str, payload: dict) -> None:
        """处置事件上屏（SSE）。失败只告警，不阻断处置链路。"""
        try:
            self.emit(str(kind), dict(payload))
        except Exception as exc:  # noqa: BLE001
            log.warning("视觉处置事件写入失败：%s", exc)

    def _flame_card(self, uid: str):
        """把 staff 域的 StaffCard 适配成 flame 守卫要的形状。

        两域卡对象的字段名不同（staff: card_uid/staff_id:int，
        flame: uid/staff_id:str/expired）。直接传会让 `_card_warnings`
        访问 `card.expired` 时 AttributeError（2026-12-06 全量测试暴露）。
        """
        card = self.staff_repo.card(uid)
        if card is None:
            return None
        from ..safety.flame import StaffCard as FlameCard

        return FlameCard(uid=str(card.card_uid), staff_id=str(card.staff_id))

    def attach_vision_runtime(self, runtime) -> None:
        with self._lock:
            self._vision_runtime = runtime
            self._vision_setup_error = ""
            self.config.vision_online = True

    def set_vision_setup_error(self, message: str) -> None:
        """视觉配置了但装配失败：管理端继续可用，看板明确报原因。"""
        with self._lock:
            self._vision_setup_error = str(message or "视觉装配失败")
            self.config.vision_online = True

    def observe_vision_tick(self, result) -> None:
        payload = {
            "frame_seq": int(result.frame.seq),
            "frame_ts": result.frame.ts.isoformat(),
            "headcount": int(result.vision.headcount),
            "station_headcount": dict(result.vision.station_headcount),
            "violations": [item.describe() for item in result.violations],
            "disposals": len(result.disposals),
            "absences": [item.describe() for item in result.absences],
            "reassigns": len(result.reassigns),
            "blind": list(result.blind),
        }
        # 视觉 → #3 明火离人：每次 tick 刷新守卫。视觉线程停摆时不再调用，
        # 守卫 30s 超时后自动降级为「有人 + 视觉离线告警」——不误关阀。
        # 单灶部署用全画面人数；多灶应给每个灶一个 guard 并用 rule_ids 圈定。
        try:
            guard = getattr(self.runtime, "flame_guard", None)
            if guard is not None:
                headcount = int(result.vision.headcount)
                guard.observe_vision(no_person=headcount == 0, headcount=headcount)
        except Exception as exc:  # noqa: BLE001 - 视觉注入失败不能中断视觉线程
            log.warning("视觉信号注入 #3 失败：%s", exc)
        with self._lock:
            self._vision_last = payload
        if payload["violations"] or payload["absences"] or payload["blind"]:
            try:
                self.emit("vision", payload)
            except Exception as exc:  # noqa: BLE001 - 观测事件失败不能中断视觉线程
                log.warning("视觉观测事件写入失败：%s", exc)

    def vision_status(self) -> dict[str, Any]:
        with self._lock:
            runtime = self._vision_runtime
            configured = bool(self.config.vision_online)
            last = dict(self._vision_last) if self._vision_last is not None else None
        if runtime is None:
            business_stations = {int(station.id) for station in self.repo.stations()}
            with self._lock:
                setup_error = self._vision_setup_error
            return {
                "configured": configured,
                "running": False,
                "online": False,
                "age_sec": None,
                "frames": 0,
                "station_samples": {},
                "business_stations": sorted(business_stations),
                "configured_stations": [],
                "missing_stations": sorted(business_stations),
                "unexpected_stations": [],
                "coverage_complete": False,
                "model": None,
                "flame_linked": False,
                "flame_stations": [],
                "disposal_linked": False,
                "totals": {"violations": 0, "disposals": 0, "absences": 0},
                "last_tick": last,
                "reason": setup_error or "视觉运行时未装配",
            }
        status = runtime.snapshot()
        business_stations = {int(station.id) for station in self.repo.stations()}
        configured_stations = {
            int(roi.station_id) for roi in getattr(runtime, "rois", ())}
        station_samples = {
            int(station_id): int(samples)
            for station_id, samples in (status.get("station_samples") or {}).items()
        }
        missing_stations = business_stations - configured_stations
        unexpected_stations = configured_stations - business_stations
        status["business_stations"] = sorted(business_stations)
        status["configured_stations"] = sorted(configured_stations)
        status["missing_stations"] = sorted(missing_stations)
        status["unexpected_stations"] = sorted(unexpected_stations)
        status["station_samples"] = station_samples
        status["coverage_complete"] = bool(
            business_stations
            and not missing_stations and not unexpected_stations
            and all(station_samples.get(station_id, 0) > 0
                    for station_id in business_stations))
        linked_stations = set(status.get("flame_stations") or ())
        # flame_stations 为空 = 单灶全画面接线（link.station_id=None），视为已接入；
        # 非空时仍要求覆盖全部业务工位——部分覆盖不得声称「已接入」（多灶部署
        # 漏接一个灶会让人以为整店都在保护范围内）。
        status["flame_coverage_complete"] = bool(
            business_stations and business_stations <= linked_stations)
        status["flame_linked"] = bool(
            status.get("flame_linked")
            and (not linked_stations or business_stations <= linked_stations))
        status["disposal_linked"] = bool(
            status.get("disposal_linked") and status["coverage_complete"])
        status["configured"] = configured
        status.setdefault("reason", "")
        return status

    def degrade(self) -> dict[str, Any]:
        with self._lock:
            return self._degrade()

    def _degrade(self) -> dict[str, Any]:
        """三端降级报告；视觉能力按实际装配与帧流健康计算。"""
        from ..resilience.degrade import build_degrade

        return build_degrade(
            network_online=self._online,
            vision=self.vision_status(),
            sensor_faults=list(self.health.faulty()),
            config_degraded=bool(self.runtime.config.degraded),
            queue_pending=len(self.queue),
            wall_epoch=self.wall_epoch(),
        ).to_payload()

    def vision_latest_frame(self) -> tuple[bytes | None, dict | None]:
        """最近一帧画面与摘要（监控页/复核页）。未装配时返回 (None, None)。"""
        with self._lock:
            runtime = self._vision_runtime
        if runtime is None or not hasattr(runtime, "latest_frame"):
            return None, None
        return runtime.latest_frame()

    def vision_action(self, action: str, channel: str) -> None:
        """视觉处置的通道动作下发（切电/恢复都走这里）。

        `channel_action` 是 Web/API 触发入口（带复核人与权限校验）；视觉处置
        没有这些上下文，但它同样必须把动作转发到设备——只改互锁状态机而不
        下发，真机表现就是「看板已断电、继电器不动」。
        """
        try:
            event = self._emit("channel", {
                "action": action, "channel": channel,
                "label": "视觉处置", "by": "vision",
            })
            seq = int(event["seq"])
            publisher = self._action_publisher
            if publisher is None:
                return
            from ..channels import Channel

            publisher({
                "action": action,
                "channel": channel,
                "label": "视觉处置",
                "state": self.controller.channel_state(Channel(channel)),
                "seq": seq,
            })
        except Exception as exc:  # noqa: BLE001 - 下发失败只告警，不阻断处置
            log.warning("视觉通道动作下发失败（%s/%s）：%s", action, channel, exc)

    def set_action_publisher(self, publisher) -> None:
        """装配下行发布桥（MqttGateway.send_action）；传 None 可拆除。"""
        self._action_publisher = publisher

    def channel_action(
        self,
        action: str,
        *,
        reviewer: str,
        manual_confirmed: bool,
        source: str = "",
        channel: str | None = None,
    ) -> dict[str, Any]:
        """三通道手动动作。controller.request 是成功点，快照/事件故障仅记 warnings。"""
        from ..channels import ACTION_BINDINGS

        if (channel is not None
                and ACTION_BINDINGS[action].channel.value != str(channel).strip()):
            raise ValueError("动作目标通道与请求路径不一致")
        binding_meta = ACTION_BINDINGS[action]
        restored_manual: list[str] = []
        if binding_meta.is_restore and manual_confirmed:
            # 人工触发源由人工恢复：仅当唯一拦路的是 web:* 人工源时，才随人工
            # 恢复语义注销它们并重试。规则源/restart_state_unknown/降级占用时
            # 原样抛错——绝不先改状态再失败（否则手动 fan_on 的占用记录被
            # 一次被拦的 fan_off 悄悄抹掉）。规则触发源仍按契约 §2.3
            # 「任一触发即开、全部恢复才关」继续拦截。
            try:
                binding = self.controller.request(
                    action,
                    manual_confirmed=True,
                    source=source or f"web:{reviewer}",
                    scenario="kitchen",
                )
            except InterlockBlocked:
                remaining = self.controller.active_sources(binding_meta.channel)
                web_sources = {
                    src for src in remaining if src.startswith("web:")}
                if not web_sources or set(remaining) != web_sources:
                    raise
                for src in sorted(web_sources):
                    self.controller.note_recovered(binding_meta.channel, src)
                    restored_manual.append(src)
                binding = self.controller.request(
                    action,
                    manual_confirmed=True,
                    source=source or f"web:{reviewer}",
                    scenario="kitchen",
                )
        else:
            binding = self.controller.request(
                action,
                manual_confirmed=bool(manual_confirmed),
                source=source or f"web:{reviewer}",
                scenario="kitchen",
            )
        if channel is not None and binding.channel.value != str(channel).strip():
            raise ValueError("动作目标通道与请求路径不一致")
        warnings: list[str] = []
        command_seq: int | None = None
        if restored_manual:
            warnings.append("已随本次人工恢复注销触发源：" + "、".join(restored_manual))
        try:
            self._persist_runtime(sync=True)
        except Exception as exc:
            # controller.request 已提交并改内存；后续缓存/通知失败不能伪装成动作失败。
            warnings.append(f"通道动作已提交，但运行态快照保存失败：{exc}")
        try:
            event = self._emit("channel", {
                "action": action, "channel": binding.channel.value,
                "label": binding.label, "by": reviewer,
            })
            command_seq = int(event["seq"])
        except Exception as exc:
            warnings.append(f"通道动作已提交，但事件通知失败：{exc}")
        # 动作时间与历史源由 InterlockController 在状态迁移时统一记录。
        # 声光/语音走独立 GPIO，**不在三通道状态机里**：直接查 `channel_state`
        # 会 KeyError（`_channels` 只有 CH1~CH3），而现场表现是「报警按钮点了报错」。
        state_text = ("signal" if binding.is_signal
                      else self.controller.channel_state(binding.channel))
        # 下行发布桥（server 装配时注入）：裁决已通过，把动作转发到设备
        # actions topic。发布失败不能伪装成动作失败——controller.request
        # 已提交并改内存，只记 warning 留给前端与审计。
        publisher = self._action_publisher
        if publisher is not None:
            if command_seq is None:
                warnings.append("通道动作已提交，但事件序号缺失，未向设备下发动作")
            else:
                try:
                    publisher({
                        "action": action,
                        "channel": binding.channel.value,
                        "label": binding.label,
                        "state": state_text,
                        "seq": command_seq,
                    })
                except Exception as exc:
                    warnings.append(f"通道动作已提交，但设备下发失败：{exc}")
        return {
            "action": action,
            "channel": binding.channel.value,
            "label": binding.label,
            "state": state_text,
            "seq": command_seq,
            "warnings": warnings,
        }

    def _restore_rules_latch_locked(self) -> None:
        """恢复规则引擎闩锁；持久化文件缺失时（首次启用/旧版本数据）对账孤儿规则源。

        互锁快照/WAL 会把规则触发源（rule_id）原样带过重启。闩锁持久化在线时，
        引擎恢复闩锁并还原 alerted 标志——指标回落后 released 判决照常发出，
        规则源随帧注销。文件缺失时引擎无从配对，这类源永远等不到 released，
        会把通道闩死、人工恢复动作全部被拦（2026-12-05 实测幽灵燃气告警把
        CH1/CH2 闩死），按孤儿注销；规则条件若仍成立，下一帧会重新 trip，
        互锁安全语义不削弱。
        """
        if self._rules_latch_path is None:
            return
        if not self._rules_latch_path.exists():
            self._reconcile_rule_sources_locked()
            return
        try:
            self.runtime.engine.restore(path=str(self._rules_latch_path))
        except Exception as exc:  # noqa: BLE001 - 恢复失败不阻塞启动
            log.warning("规则闩锁状态恢复失败（按无闩锁继续）：%s", exc)

    def _reconcile_rule_sources_locked(self) -> None:
        """重启后规则源对账：引擎已不认领的规则触发源按孤儿注销。

        互锁快照/WAL 把规则触发源（rule_id）原样带过重启；规则条件若仍成立，
        下一帧会重新 trip（互锁安全语义不削弱）。但引擎侧已无对应闩锁的源
        永远等不到 released 判决，会把通道闩死、人工恢复动作全部被拦——
        只清这类孤儿。web:*（人工源，人工确认恢复时随路注销）与
        restart_state_unknown（只走带审计的确认入口）不在此列。
        """
        engine = self.runtime.engine
        for channel in RELAY_CHANNELS:
            for source in list(self.controller.active_sources(channel)):
                if source == "restart_state_unknown" or source.startswith("web:"):
                    continue
                state = engine.state_store.peek(source)
                if state is not None and state.latched:
                    continue
                self.controller.note_recovered(channel, source)
                log.warning("重启对账：注销孤儿规则触发源 %s（通道 %s，引擎无对应闩锁）",
                            source, channel.value)

    def acknowledge_restart_unknown(
        self, channel: str, *, reviewer: str, event_detail: str,
    ) -> dict[str, Any]:
        """人工确认重启未知状态；只走带 WAL 的确认入口，不用恢复动作绕过。"""
        target = Channel(channel)
        record = self.controller.acknowledge_restart_unknown(
            target, reviewer=reviewer, event_detail=event_detail,
        )
        state_text = self.controller.channel_state(target)
        warnings: list[str] = []
        try:
            self._persist_runtime(sync=True)
        except Exception as exc:
            warnings.append(f"确认已写入 WAL，但运行态快照保存失败：{exc}")
        try:
            self._emit("channel", {
                "action": "acknowledge_restart_unknown",
                "channel": target.value,
                "label": "人工确认重启状态未知",
                "by": reviewer,
                "event_detail": record["event_detail"],
                "state": state_text,
            })
        except Exception as exc:
            warnings.append(f"确认已写入 WAL，但事件通知失败：{exc}")
        return {
            "channel": target.value,
            "state": state_text,
            "sources": self.controller.active_sources(target),
            "acknowledgement": record,
            "warnings": warnings,
        }

    def review_channel(self, channel: str, *, reviewer: str, source: str = "web") -> dict[str, Any]:
        """双通道复核：只登记「有人复核过」，不产生动作。

        `confirm_manual_reset()` 的参数要跟 `{"web","tft"}` 比对，
        所以这里传的是**通道名**，人名记审计。
        """
        reviewers = self.controller.confirm_manual_reset(channel, reviewer=source)
        self._persist_runtime(sync=True)
        return {
            "channel": Channel(channel).value,
            "reviewers": sorted(reviewers),
            "state": self.controller.channel_state(channel),
        }

    # ---------------------------------------------------------------- 快照
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot()

    def _snapshot(self) -> dict[str, Any]:
        return {
            "config": {
                "device_id": self.config.device_id,
                "tick_interval": self.config.tick_interval,
                "time_scale": self.config.time_scale,
                "history_points": self.config.history_points,
                "vision_online": self.vision_status()["online"],
            },
            "runtime": self.runtime.snapshot(),
            "offline": self.offline.snapshot(now=self.monotonic()),
            "queue": self.queue.snapshot() if hasattr(self.queue, "snapshot") else {},
            "health": self.health.snapshot(now=self.monotonic()),
            "audit": self.audit.snapshot(),
            "ticks": self._ticks,
            "online": self._online,
            "demo": self.demo.snapshot(),
        }


def _duration_text(seconds: float) -> str:
    seconds = float(seconds)
    if seconds >= 3600:
        hours = seconds / 3600.0
        return f"{hours:.0f} 小时" if abs(hours - round(hours)) < 0.05 else f"{hours:.1f} 小时"
    if seconds >= 60:
        return f"{seconds / 60:.0f} 分钟"
    return f"{seconds:.1f} 秒"


class _DemoSeed:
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
