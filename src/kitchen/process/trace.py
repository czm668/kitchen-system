# -*- coding: utf-8 -*-
"""供应链与溯源（A4-08）：供应商 → 批次 → 溯源码 → 顾客扫码一屏。

## 一条链，四个查询点

```
供应商 suppliers ──┐
                   ├─→ 批次 dish_batches ─→ 溯源码 trace_codes ─→ 顾客扫码视图
检验记录 payload ──┘                         （贴盒/贴袋）        （小程序 H5）
```

溯源的价值不在「存了什么」，而在**扫出来能不能回答顾客的那三个问题**：
这是哪一批、谁供的、有没有检测记录。所以 `resolve()` 一次性把四张表拼成一屏，
而不是让前端串四个接口——接口串起来必然出现「批次查到了、供应商 404」的半残页面。

## 检测记录存 `trace_codes.payload`，不新建表

`payload` 是 JSON：`{"检测":"合格","检验员":"王组长","报告":"JC-2026-1120"}`。
检测项目在不同品类上差别很大（肉类查瘦肉精、蔬菜查农残），建表就得为每类
建一张明细表或塞一张 `(key, value)` 竖表——前者维护成本高，后者查询要转置。
一张品类内固定的短报告，JSON 足够，且导出时原样进台账。

## 二维码放在这一层，不放前端

标签要能离线打印（后厨那台打印机没网），所以编码必须在服务端/端侧完成。
`qr` 模块是纯标准库实现，`label_png()` 直接出图，扫码枪与手机都能读。

## 出库门禁

`outbound_blockers()` 把 #15 的「该批餐具禁止出库」、批次/原料过期与检测结论并到一起。
门禁放在溯源层而不是消毒层：出库这个动作同时要看**食品安全**（过期）与
**合规**（消毒未达标），分两处判，迟早有一处漏。
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from kitchen.domain import CST, DomainError, NotFoundError, now_cst

from . import qr
from .repository import MemoryProcessRepository

log = logging.getLogger(__name__)

__all__ = [
    "TraceError",
    "TRACE_URL_TEMPLATE",
    "TraceView", "TraceService",
]

#: 溯源码对应的顾客端地址。真机部署时从配置读域名，这里给默认值让演示能直接跑
TRACE_URL_TEMPLATE = "https://k.example.com/t/{code}"


class TraceError(DomainError):
    """溯源数据不完整或操作不合法。"""


_INSPECTION_META = {
    "检验员", "报告", "报告号", "项目", "备注", "dish", "ingredients",
    "batch_no", "supplier", "license_no",
}
_PENDING_RESULTS = {"未检测", "待检测", "未送检", "暂无", "暂无记录", "待检验", "pending", "unknown"}
_FAILED_RESULTS = {
    "不合格", "不通过", "未通过", "失败", "超标", "异常", "阳性", "不符合",
    "不符合要求", "failed", "fail", "rejected",
}
_QUALIFIED_RESULTS = {
    "合格", "通过", "检测合格", "检验合格", "符合", "符合要求", "ok", "pass", "passed",
}


def _aggregate_inspection(states: list[str]) -> str:
    if "failed" in states:
        return "failed"
    if not states:
        return "pending"
    if any(state != "qualified" for state in states):
        return "unknown"
    return "qualified"


def _inspection_state(value: object) -> str:
    if isinstance(value, bool):
        return "failed" if not value else "unknown"
    if isinstance(value, Mapping):
        return _aggregate_inspection([
            _inspection_state(value[key]) for key in value if key not in _INSPECTION_META
        ])
    if isinstance(value, (list, tuple)):
        return _aggregate_inspection([_inspection_state(item) for item in value])
    text = str(value or "").strip().lower()
    if not text or text in _PENDING_RESULTS:
        return "pending"
    if text in _FAILED_RESULTS:
        return "failed"
    if text in _QUALIFIED_RESULTS:
        return "qualified"
    return "unknown"


def _qualification_token_valid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return True
    if isinstance(parsed, str):
        return _qualification_token_valid(parsed)
    if isinstance(parsed, list):
        return bool(parsed) and all(_qualification_token_valid(item) for item in parsed)
    return False


def supplier_qualifications(value: object) -> list[str]:
    """供应商资质统一成去重字符串列表。

    种子与数据库把资质存成 JSON 数组文本（`'["营业执照"]'`），而管理端保存、
    配置日志重放得到的是 list。两种来源在读写之间必须归一：否则 `/api/batches`
    把字符串交给前端，前端按数组 `.join()` 会直接崩掉整页；而 TraceView 仍需
    返回 JSON 文本，供小程序 `JSON.parse` 与历史契约使用。
    """
    if isinstance(value, (list, tuple)):
        items: list[str] = []
        for entry in value:
            text = str(entry).strip()
            if text and text not in items:
                items.append(text)
        return items
    text = str(value or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, str):
        return supplier_qualifications(parsed)
    if isinstance(parsed, list):
        return supplier_qualifications(parsed)
    return [part.strip() for part in re.split(r"[,，]", text) if part.strip()]


def supplier_qualifications_text(value: object) -> str | None:
    """TraceView 对外口径：始终是 JSON 数组文本（没有则 None）。"""
    items = supplier_qualifications(value)
    return json.dumps(items, ensure_ascii=False) if items else None


def _supplier_qualifications_valid(value: object) -> bool:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return False
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return not text.startswith(("[", "{")) and _qualification_token_valid(text)
    if not isinstance(value, (list, tuple)):
        return False
    return bool(value) and all(_qualification_token_valid(item) for item in value)


def _inspection_summary(value: object) -> str:
    if not isinstance(value, Mapping):
        return "pending"
    return _aggregate_inspection([
        _inspection_state(item) for key, item in value.items() if key not in _INSPECTION_META
    ])


@dataclass(frozen=True)
class TraceView:
    """扫码结果一屏。字段名与顾客端页面一一对应，不做二次映射。"""

    code: str
    batch_no: str | None
    dish_name: str | None
    produced_at: datetime | None
    expire_at: datetime | None
    supplier: str | None
    license_no: str | None
    qualifications: str | None
    inspection: dict[str, object]
    qr_url: str
    # 原料溯源：一盘菜的配方 → 每种原料的到货批次/供应商/检疫。
    # 成品批次（上面 batch_no 等）只留作出餐/留样追溯，不再是溯源主体。
    dish_id: int | None = None
    ingredients: tuple[dict[str, object], ...] = ()
    recipe: dict[str, object] | None = None
    proof: dict[str, object] | None = None
    qualification_evidence_valid: bool = False

    @property
    def expired(self) -> bool:
        return self.expire_at is not None and self.expire_at < now_cst()

    def describe(self) -> str:
        shelf = "已过保质期" if self.expired else (
            f"保质至 {self.expire_at:%Y-%m-%d %H:%M}" if self.expire_at else "未标保质期")
        return (f"{self.code} → {self.batch_no} {self.dish_name or ''}"
                f"｜{self.supplier or '供应商未登记'}（{self.license_no or '无证号'}）"
                f"｜{shelf}")

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "batch_no": self.batch_no,
            "dish": self.dish_name,
            "produced_at": self.produced_at.isoformat() if self.produced_at else None,
            "expire_at": self.expire_at.isoformat() if self.expire_at else None,
            "supplier": self.supplier,
            "license_no": self.license_no,
            "qualifications": self.qualifications,
            "inspection": self.inspection,
            "expired": self.expired,
            "qr_url": self.qr_url,
            "dish_id": self.dish_id,
            "ingredients": [dict(row) for row in self.ingredients],
            "recipe": dict(self.recipe) if self.recipe else None,
            "proof": dict(self.proof) if self.proof else None,
        }


class TraceService:
    """供应商/批次/溯源码的查询与标签生成。"""

    def __init__(
        self,
        repo: MemoryProcessRepository,
        *,
        url_template: str = TRACE_URL_TEMPLATE,
        domain: str | None = None,
    ) -> None:
        self.repo = repo
        self.url_template = url_template
        self.domain = domain

    # ------------------------------------------------------------ 查询
    def view(self, code: str) -> TraceView:
        """扫码 → 一屏溯源信息。缺哪个环节就明确说缺哪个。"""
        text = str(code).strip()
        if not text:
            raise TraceError("扫码内容为空")
        row = self.repo.trace_code(text)          # 不存在抛 NotFoundError
        code_key = text.upper()
        batch_no = dish_name = None
        produced_at = expire_at = None
        batch_id = row.get("batch_id")
        if batch_id is not None:
            batch = self.repo.batch(int(batch_id))
            batch_no = str(batch.get("batch_no") or "") or None
            produced_at = batch.get("produced_at") if isinstance(batch.get("produced_at"), datetime) else None
            expire_at = batch.get("expire_at") if isinstance(batch.get("expire_at"), datetime) else None
            dish_id = batch.get("dish_id")
            if dish_id is not None:
                try:
                    dish_name = self.repo.dish(int(dish_id)).name
                except NotFoundError:
                    dish_name = None
        supplier = license_no = qualifications = None
        supplier_id = row.get("supplier_id")
        if supplier_id is not None:
            info = self.repo.supplier(int(supplier_id))
            supplier = str(info.get("name") or "") or None
            license_no = str(info.get("license_no") or "") or None
            qualifications = info.get("qualifications")
        payload = row.get("payload")
        # 溯源主体：按配方把这道菜拆成原料，每种原料查到货批次/供应商/检疫。
        # 成品批次（batch_no 等）保留只作出餐与留样追溯，回答不了「肉哪来的」。
        # dish_id 优先取溯源码自带字段（新种子直接标菜），没有再回退到成品批次反查。
        dish_id_value = None
        raw_dish = row.get("dish_id")
        if raw_dish not in (None, ""):
            try:
                dish_id_value = int(raw_dish) or None
            except (ValueError, TypeError):
                dish_id_value = None
        if dish_id_value is None and batch_id is not None:
            try:
                dish_id_value = int(self.repo.batch(int(batch_id)).get("dish_id") or 0) or None
            except (NotFoundError, ValueError, TypeError):
                dish_id_value = None
        ingredients, recipe_meta, proof = self._ingredient_trace(
            dish_id_value, declared=list(payload.get("ingredients") or [])
            if isinstance(payload, dict) else [])
        return TraceView(
            code=code_key,
            batch_no=batch_no,
            dish_name=dish_name,
            produced_at=produced_at,
            expire_at=expire_at,
            supplier=supplier,
            license_no=license_no,
            qualifications=supplier_qualifications_text(qualifications),
            inspection=dict(payload) if isinstance(payload, dict) else {},
            qr_url=self.label_url(code_key),
            dish_id=dish_id_value,
            ingredients=ingredients,
            recipe=recipe_meta,
            proof=proof,
            qualification_evidence_valid=_supplier_qualifications_valid(qualifications),
        )

    def _ingredient_trace(
        self, dish_id: int | None, *, declared: list[dict[str, object]]
    ) -> tuple[tuple[dict[str, object], ...], dict[str, object] | None,
               dict[str, object] | None]:
        """沿「菜品 → 原料声明/配方 → 原料批次 → 供应商」组装一屏。

        原料来源有两条声明路径，都不碰出餐门禁（不给无配方菜硬塞配方，否则
        CookingSession 会强制称重把它卡死）：
        - `declared`：溯源码 payload 里的 `ingredients`，适合还在补配方的菜；
        - 配方 `recipe_items`：已经规范化的菜，顺便带出 SOP/称重口径。

        三种事实分开、不互相冒充：配方/SOP 是**标准**，原料批次/检疫是**到货
        事实**，称重/留样是否发生是**执行记录**——查不到就标「未记录」，绝不
        把标准写成「已执行」，那是伪造合格证。
        """
        if dish_id is None and not declared:
            return (), None, None
        try:
            recipe = self.repo.recipe_for(dish_id) if dish_id is not None else None
        except NotFoundError:
            recipe = None

        # 原料清单：payload 声明优先（覆盖全品类），配方项作为标准补充
        raw_items: list[tuple[str, float | None, float | None]] = []
        for entry in declared:
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            weight = entry.get("weight_g")
            raw_items.append((name, float(weight) if weight is not None else None,
                              float(entry.get("tolerance_pct") or 5)))
        if recipe is not None:
            for row in self.repo.recipe_items(recipe.id):
                if not any(name == row.ingredient for name, _, _ in raw_items):
                    raw_items.append((row.ingredient, row.weight_g, row.tolerance_pct))

        now = datetime.now(CST)
        ingredients: list[dict[str, object]] = []
        for name, weight, tolerance in raw_items:
            batches = self.repo.ingredient_batches_of(name)
            latest = batches[0] if batches else None
            ing_supplier = license_no = None
            if latest is not None:
                try:
                    sup = self.repo.supplier(int(latest.get("supplier_id") or 0))
                    ing_supplier = str(sup.get("name") or "") or None
                    license_no = str(sup.get("license_no") or "") or None
                except (NotFoundError, ValueError, TypeError):
                    pass
            inspection = dict(latest.get("inspection") or {}) if latest else {}
            received = latest.get("received_at") if latest else None
            expire = latest.get("expire_at") if latest else None
            ingredients.append({
                "name": name,
                "weight_g": weight,
                "tolerance_pct": tolerance,
                "batch_no": str(latest.get("batch_no") or "") if latest else None,
                "supplier": ing_supplier,
                "license_no": license_no,
                "received_at": received.isoformat() if isinstance(received, datetime) else None,
                "expire_at": expire.isoformat() if isinstance(expire, datetime) else None,
                "expired": bool(isinstance(expire, datetime) and expire < now),
                "inspection": inspection,
                "note": "未登记原料批次" if latest is None else None,
            })

        steps = self.repo.sop_steps(recipe.id) if recipe is not None else ()
        recipe_meta: dict[str, object] | None = None
        if recipe is not None:
            recipe_meta = {
                "id": recipe.id, "version": recipe.version, "name": recipe.name,
                "item_count": len(self.repo.recipe_items(recipe.id)),
                "step_count": len(steps),
            }
        proof: dict[str, object] = {
            "sop_steps": [
                {"step_no": s.step_no, "title": s.title, "ccp": s.ccp,
                 "heat_level": s.heat_level, "duration_sec": s.duration_sec,
                 "requires_card": s.requires_card}
                for s in steps
            ],
            "ccp_count": sum(1 for s in steps if s.ccp),
            "weigh_items": [
                {"name": i.ingredient, "target_g": i.weight_g,
                 "tolerance_pct": i.tolerance_pct}
                for i in (self.repo.recipe_items(recipe.id) if recipe is not None else ())
            ],
            # 下面三项是「标准/要求」，不是已完成的事实；执行记录从订单侧查，
            # 演示环境无对应订单时如实标未记录。
            "weigh_executed": False,
            "retention_required_g": 125,
            "retention_executed": False,
            "note": ("配方与工序为厨房标准；实际称重/留样需按订单执行记录核验"
                     if recipe is not None else
                     "这道菜尚未登记标准配方，仅能追溯到原料到货；称重/留样执行记录未登记"),
        }
        return tuple(ingredients), recipe_meta, proof

    def batches_of(self, dish_id: int) -> tuple[dict[str, object], ...]:
        """某道菜的所有批次（按生产时间倒序）——出库/召回时按菜反查。"""
        rows = [self.repo.batch(batch_id) for batch_id in self.repo.batch_ids()
                if int(self.repo.batch(batch_id).get("dish_id") or 0) == int(dish_id)]
        rows.sort(key=lambda row: row.get("produced_at") or datetime.min.replace(tzinfo=CST),
                  reverse=True)
        return tuple(rows)

    def codes_of(self, batch_id: int) -> tuple[str, ...]:
        return tuple(code for code, row in self.repo.trace_rows()
                     if int(row.get("batch_id") or 0) == int(batch_id))

    # ------------------------------------------------------------ 出库门禁
    def outbound_blockers(
        self,
        code: str,
        *,
        forbid_outbound: bool = False,
        now: datetime | None = None,
    ) -> tuple[str, ...]:
        """出库前全部阻塞原因，**一次列全**（同 `CookingSession.blockers()` 口径）。

        `forbid_outbound` 由 #15 消毒会话传入：消毒不达标 → 该批餐具禁止出库。
        """
        reasons: list[str] = []
        view = self.view(code)
        moment = now or now_cst()
        if forbid_outbound:
            reasons.append("消毒未达标：该批餐具禁止出库，需复消合格后放行")
        if view.expire_at is not None and view.expire_at < moment:
            reasons.append(f"已过保质期（{view.expire_at:%Y-%m-%d %H:%M}）")
        if view.supplier is None:
            reasons.append("供应商未登记，追溯链不完整")
        elif not view.qualification_evidence_valid:
            reasons.append("供应商资质缺失或无效，追溯链不完整")
        inspection = _inspection_summary(view.inspection)
        if inspection == "failed":
            reasons.append("检测结论不合格，不能出库")
        elif inspection != "qualified":
            reasons.append("检测结论未确认合格，不能出库")
        for ingredient in view.ingredients:
            name = str(ingredient.get("name") or "未命名原料")
            ingredient_expiry = ingredient.get("expire_at")
            try:
                expired = ingredient_expiry is not None and datetime.fromisoformat(
                    str(ingredient_expiry)
                ) < moment
            except ValueError:
                expired = False
            if expired:
                reasons.append(f"原料{name}已过期，不能出库")
            ingredient_inspection = _inspection_summary(ingredient.get("inspection"))
            if ingredient_inspection == "failed":
                reasons.append(f"原料{name}检疫不合格，不能出库")
            elif ingredient_inspection != "qualified":
                reasons.append(f"原料{name}检疫结论未确认合格，不能出库")
        return tuple(reasons)

    # ------------------------------------------------------------ 标签
    def label_url(self, code: str) -> str:
        """二维码里放**短链**，不放整串 JSON。

        放 JSON 会让码变密：同样的 3cm 标签上，版本从 v3 涨到 v7，模块边长
        缩到 0.3mm，后厨那台热敏打印机打出来就是一团糊。短链只占 40 字节。
        """
        return self.url_template.format(code=str(code).strip().upper())

    def label_png(self, code: str, *, scale: int = 6, quiet: int = 4) -> bytes:
        return qr.to_png(qr.encode(self.label_url(code)), scale=scale, quiet=quiet)

    def label_ascii(self, code: str, *, quiet: int = 2) -> str:
        return qr.to_ascii(qr.encode(self.label_url(code)), quiet=quiet)

    # ------------------------------------------------------------ 快照
    def snapshot(self) -> dict[str, object]:
        return {
            "suppliers": len(self.repo.suppliers()),
            "batches": len(self.repo.batch_ids()),
            "ingredient_batches": len(self.repo.ingredient_batch_ids()),
            "trace_codes": len(self.repo.trace_rows()),
        }
