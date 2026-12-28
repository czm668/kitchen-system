# -*- coding: utf-8 -*-
"""领域服务装配：把六个业务域、安全链路、离线补传与定时任务装到 AppState 上。

从 `api/state.py::AppState.__init__` 拆出（阶段 2 结构优化）。**只是搬家**：
每段内部语句、赋值顺序、注释与判据都和原来一致，`__init__` 按同样的先后
调用这四个函数，因此初始化顺序与外部行为零变化。

## 为什么顺序不能调

- `DispatchBoard` 必须拿到**同一个** `OrderService`，否则派单看到的是另一份订单；
- `DispatchBoard.matcher` 必须是 `AdmissionController` 的适配器，不能自己判资质
  （否则会出现「证过期但资质在册」的人被派上灶，见 A4 硬口径④）；
- `guest` 必须在 `customer` 之后装配（`register()` 会调用 `guest.bind()`）；
- `finance` 必须在 `guest` 之后（`sync()` 要读已批准的补偿凭证冲账）；
- `compliance` 必须在 `trace` 之后（`dossier()` 用 `codes_of`/`outbound_blockers`）；
- `supervisor` 建好就立刻 `_restore_runtime()`，恢复出的互锁快照要先于
  `health`/`rule_tickets` 高水位对齐，否则重启后工单号会与快照打架。

命名空间里这些属性（`repo` / `orders` / `board` / `guest` / `ai` …）都是
`AppState` 的公开面，handler 与测试直接取用，所以这里是赋值而不是返回对象。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..application.order_dispatch import DispatchOrderService
from ..channels import InterlockController
from ..compliance.service import ComplianceService
from ..finance.service import FinanceService
from ..guest.llm import make_provider
from ..guest.service import GuestService
from ..process.cooking import CookingBoard
from ..process.dispatch import DispatchBoard
from ..process.disinfection import DisinfectionService
from ..process.journal import replay_journal
from ..process.orders import OrderService
from ..process.repository import MemoryProcessRepository
from ..process.retention import RetentionService
from ..process.trace import TraceService
from ..resilience.guards import ConservativeGuards, GuardPolicy
from ..resilience.health import SensorHealthMonitor
from ..resilience.offline import OfflineFirstRuntime
from ..resilience.queue import LocalQueue
from ..resilience.rule_tickets import RuleTicketBoard
from ..resilience.upload import MemoryOfflineStore, ReplayUploader
from ..rules.config_store import load_builtin
from ..runtime import KitchenRuntime
from ..scheduler import JobSpec, TaskScheduler
from ..safety.interlock import InterlockSupervisor
from ..staff.admission import AdmissionController, CertificateSweeper, StaffMatcherAdapter
from ..staff.duty import DutyGuard
from ..staff.repository import MemoryStaffRepository
from .ai_adapters import (
    ApiAnomalyFacts,
    ApiDishCommands,
    ApiDispatchFacts,
    ApiGuestReview,
    ApiTicketCommands,
)
from .audit import AuditLog
from .audit_anchor import AuditAnchor
from .customer import CustomerService

log = logging.getLogger("kitchen.api.assembly")

if TYPE_CHECKING:  # 只用于类型标注，避免与 state 模块循环导入
    from .state import AppState

__all__ = [
    "assemble_business_domains",
    "assemble_offline_and_audit",
    "assemble_safety_chain",
    "assemble_scheduler",
]


def assemble_business_domains(
    state: AppState,
    *,
    process_seed: Any = None,
    staff_seed: Any = None,
) -> None:
    """业务域：#1–#16 的仓储、订单、看板、顾客、AI 客服、财务、合规与岗责。"""
    var = state.config.var_dir
    # ---------------------------------------------------------- 业务域
    state.repo = MemoryProcessRepository.from_seed(process_seed)
    # 配置日志重放：界面保存的菜品/配方跨重启不丢（seed 是出厂基线，
    # journal 只承载出厂之后的改动）。纯内存（var_dir=None）时自动跳过。
    state._journal_path = (
        state.config.var_dir / "config_journal.jsonl"
        if state.config.var_dir is not None else None
    )
    state._journal_applied, state._journal_skipped = replay_journal(
        state._journal_path, state.repo
    )
    state.staff_repo = MemoryStaffRepository.from_seed(staff_seed)
    # ------------------------------------------------------ 业务落库接线（A23）
    # 写器存在时：仓储/订单/看板共用同一个连接与锁；不存在时全部保持
    # None = 纯内存（既有行为零变化）。写失败只在写器内计数不抛。
    if state.recorder is not None:
        state.repo.recorder = state.recorder
        state.staff_repo.recorder = state.recorder
    state.orders = OrderService(
        state.repo, clock=state.to_datetime, sink=state._persist_order,
    )
    #: 基线物化结果（表 → 行数），写器未启用时为空字典
    state.baseline_written: dict[str, int] = {}
    state.admission = AdmissionController(state.staff_repo)
    state.board = DispatchBoard(
        state.repo, state.orders, clock=state.to_datetime,
        matcher=StaffMatcherAdapter(state.admission),
        kitchen_device_id=state.config.device_id,
    )
    state.disinfection = DisinfectionService(state.repo, clock=state.to_datetime)
    # #14 留样（A3 装配）：域层早已实现，此前只有 demo 脚本手动调。
    # 48h 保存期按 time_scale 折算（演示口径），判定逻辑不变。
    state.retention = RetentionService(
        state.repo, clock=state.to_datetime, time_scale=state.config.time_scale
    )
    # #12/#13：配菜称重 + SOP 分步 + 出餐门禁。TFT 工序屏的唯一入口。
    # 挂在运行时上（而不是每请求 new）是因为工序进度要跨请求保留。
    state.cooking = CookingBoard(
        state.repo, state.orders, clock=state.to_datetime,
    )
    state.cooking.on_change = lambda: state._persist_runtime(sync=True)
    state.board.on_change = lambda: state._persist_runtime(sync=True)
    # 出餐门禁下沉到订单域：通用 /state 与专用 /cooking/serve 共用同一判据。
    state.orders.ready_gate = state.cooking.blockers
    state.orders.on_terminal = state.cooking.close
    # A23：过程执行域的看板接同一个写器（占用/工序/留样/消毒）
    if state.recorder is not None:
        state.board.recorder = state.recorder
        state.disinfection.recorder = state.recorder
        state.retention.recorder = state.recorder
        state.cooking.recorder = state.recorder
        # 基线物化：seed + 配置日志重放后的内存快照 → 配置表（INSERT IGNORE 幂等）
        state.baseline_written = state.recorder.sync_baseline(state.repo, state.staff_repo)
    # 顾客端通道（A9）：令牌/归属/限频/通知。不复制业务逻辑，
    # 下单与催菜仍走上面的 orders——这条通道只做顾客视角的过滤。
    # 令牌摘要 + 订单归属落 customer_journal，重启后顾客凭原令牌继续查单。
    # 装配仍在 guest 之前：回放只恢复会话数据，不触发 guest.bind()。
    state.customer = CustomerService(
        state, journal_path=None if var is None else var / "customer_journal.jsonl",
    )
    # A11 扩展模块：顾客档案/画像/AI 客服/客诉与补偿审批。
    # provider 由环境变量决定（无 key 时为离线规则层，CI 不依赖网络）；
    # guest_journal 与 config_journal 同构，凭证类数据重启不丢。
    # 装配放在 customer 之后：register() 运行时会调用 guest.bind()。
    # AI API 运行时配置：页面保存后落在 var/ai_api_config.json，
    # 重启时先回放它再装配各域，保证"配置一次、重启仍生效"。
    # 回放失败只告警、退回 .env/离线层，绝不让配置文件拖垮服务启动。
    from ..ai.config import apply_config, config_path, load_config
    state._ai_config_path = config_path(var)
    state.llm_provider = make_provider()
    _saved_ai_config = load_config(state._ai_config_path)
    if _saved_ai_config:
        try:
            apply_config(state.llm_provider, _saved_ai_config,
                         path=state._ai_config_path, persist=False)
        except ValueError as exc:
            log.warning("回放 AI API 配置失败，使用环境变量/离线层：%s", exc)
    state.guest = GuestService(
        state, provider=state.llm_provider,
        journal_path=None if var is None else var / "guest_journal.jsonl",
    )
    # A12 扩展模块：经营流水 / 成本 / 毛利净利 / 日报。
    # 装配必须在 guest 之后——sync() 要读已批准的补偿凭证来冲账；
    # provider 复用同一个实例，DeepSeek 配 key 后客诉与日报一起切 live，
    # 不另起一套模型配置与审计口径。
    state.finance = FinanceService(
        state, provider=state.llm_provider,
        journal_path=None if var is None else var / "finance_journal.jsonl",
    )
    # 溯源查询（A9-05）：域层早已有 TraceService，此前只有批次页在用；
    # 顾客扫码要直接查 view/label，这里装配成正式接口。
    state.trace = TraceService(state.repo)
    # A13 扩展模块：食安合规凭证（每日检查表 / 批次一页纸 / 合规日报）。
    # 必须装配在 trace 之后——dossier() 运行时要用 codes_of/view/outbound_blockers。
    # 与 A11/A12 共用同一个 provider 实例，配 key 后三处一起切 live。
    state.compliance = ComplianceService(
        state, provider=state.llm_provider,
        journal_path=None if var is None else var / "compliance_journal.jsonl",
    )
    state.duty = DutyGuard(
        state.admission, clock=state.monotonic, wall_clock=state.to_datetime
    )


def assemble_safety_chain(state: AppState, *, rules: Any = None) -> None:
    """安全链路：规则运行时、互锁监督者、运行态恢复、健康监测、告警工单。"""
    # ---------------------------------------------------------- 安全链路
    state.runtime = KitchenRuntime(
        load_builtin() if rules is None else rules,
        device_id=state.config.device_id,
        wall_clock=state.wall_epoch,
        # #3 返岗刷卡复位要用名册查卡；没有这个回调，复位永远「未知卡号」
        card_lookup=state._flame_card,
    )
    state.supervisor = InterlockSupervisor(
        controller=InterlockController(
            clock=state.wall_epoch,
            journal_path=state._interlock_journal_path,
        ))
    state.controller: InterlockController = state.supervisor.controller
    state._restore_runtime()
    state.health = SensorHealthMonitor(
        clock=state.monotonic,
        # 工单落库需要墙钟：时间戳存的是单调轴，写库前按开单当刻的
        # time_scale 逆变换（口径同 wall_from_monotonic，审查 P1-1）。
        persist_wall=state.wall_from_monotonic,
    )
    if state.recorder is not None:
        state.health.recorder = state.recorder
    # 规则告警工单（P1-1 收口）：`verdict.ticket`（cleanup / gas 处置等）在
    # `_collect` 里开单。时钟用墙钟——与传感器工单的单调轴分开，见模块说明。
    state.rule_tickets = RuleTicketBoard(clock=state.wall_epoch)
    if state.recorder is not None:
        state.rule_tickets.recorder = state.recorder
    state._recover_persisted_ids()



def assemble_offline_and_audit(state: AppState, *, sock_sink: bool = True) -> None:
    """离线队列与补传、遥测环、审计链与外部锚点、派单服务、AI 中枢。"""
    from .state import TelemetryRing  # 延迟导入：state 在模块级导入本模块，避免循环

    var = state.config.var_dir
    # 队列与补传：var_dir 没给就落系统临时目录下的固定子目录，
    # **不用 tempfile.mkdtemp()**（本机 TEMP 是 8.3 短名，不可写）
    queue_dir = var if var is not None else Path(".local/tmp/api-api-store")
    if var is None:
        queue_dir.mkdir(parents=True, exist_ok=True)
    state.store = MemoryOfflineStore()
    state.queue = LocalQueue(
        queue_dir / "queue.jsonl", device_id=state.config.device_id,
        capacity=state.config.queue_capacity, wall_clock=state.wall_epoch,
    )
    state.uploader = ReplayUploader(
        state.queue, state.store, device_id=state.config.device_id
    ) if sock_sink else None
    state.offline = OfflineFirstRuntime(
        state.runtime, state.supervisor,
        device_id=state.config.device_id,
        queue=state.queue,
        uploader=state.uploader,
        guards=ConservativeGuards(GuardPolicy(
            time_scale=state.config.time_scale,
            flame_hold_sec=state.config.flame_hold_sec,
        )),
        health=state.health,
        online=state._online,
        clock=state.monotonic,
        wall_clock=state.wall_epoch,
    )
    state.telemetry = TelemetryRing(state.config.history_points)
    state.audit = AuditLog(
        None if var is None else var / "audit.jsonl", clock=state.wall_epoch,
        sql_sink=None if state.recorder is None else state.recorder.append_audit,
    )
    if state.config.audit_anchor_enabled and state.audit.path is not None:
        # 默认写在 var/ 下（运行时产物，不入 git）；审计文件本身在 var/api/，
        # 两者分离。生产把 AUDIT_ANCHOR 日志行收进异机日志才有对比价值。
        anchor_path = state.config.audit_anchor_path or (
            var.parent / "audit_chain_anchor.jsonl"
            if var is not None else state.audit.path.parent.parent / "audit_chain_anchor.jsonl"
        )
        state.audit_anchor = AuditAnchor(
            state.audit, anchor_path,
            interval_sec=state.config.audit_anchor_interval_sec,
        )
    state.order_dispatch = DispatchOrderService(
        state.orders, audit=state.audit, events=state,
    )
    from ..ai import AiService

    state.ai = AiService(
        state, provider=state.llm_provider, dispatch_orders=state.order_dispatch,
        ticket_commands=ApiTicketCommands(state),
        guest_reviews=ApiGuestReview(state),
        dish_commands=ApiDishCommands(state),
        anomaly_facts=ApiAnomalyFacts(state),
        dispatch_facts=ApiDispatchFacts(state),
    )


def assemble_scheduler(state: AppState) -> None:
    """定时任务托管：留样到期扫描 + 证件每日扫描（未启用时不建调度器）。"""
    # ---------------------------------------------------------- 定时任务托管（A3）
    # 托管两个真缺的任务（切档/工单升级已在帧内自动化，不经调度器）；
    # 任务结果经 emit 进业务事件流（recorder 存在时同步落库）。
    state.scheduler: TaskScheduler | None = None
    if state.config.scheduler_enabled:
        def _cert_sweep() -> dict[str, Any]:
            sweep = CertificateSweeper(state.staff_repo).run(
                state.to_datetime().date()
            )
            return {
                "expired": len(sweep.expired),
                "expiring_soon": len(sweep.expiring_soon),
                "blocked_shifts": len(sweep.blocked_shifts),
                "describe": sweep.describe(),
            }

        def _retention_sweep() -> dict[str, Any]:
            tasks = state.retention.sweep()
            return {
                "opened": len(tasks),
                "sample_ids": [task.sample_id for task in tasks],
            }

        state.scheduler = TaskScheduler(
            [
                JobSpec("certificate-sweep", _cert_sweep,
                        at=state.config.cert_sweep_at),
                JobSpec("retention-sweep", _retention_sweep,
                        every_sec=state.config.retention_sweep_sec),
            ],
            poll_sec=0.5,
            on_result=lambda name, result: state.emit(f"sched-{name}", result),
        )
