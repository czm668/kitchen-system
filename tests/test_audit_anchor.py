# -*- coding: utf-8 -*-
"""A10 审计链外部锚点：链头另存、截断发现与运行时启停。

口径按 E1 边界写：锚点只证明「链头与顺序自上次锚定后是否变化」，
不证明不可篡改；锚点文件本身不防改写，生产须另存异机。
"""
from __future__ import annotations

import json
import time

from kitchen.api.audit import AuditLog
from kitchen.api.audit_anchor import (
    AuditAnchor,
    append_anchor,
    capture_audit,
    check_anchor,
    check_anchor_history,
    load_anchors,
)
from kitchen.api.state import AppState, AppStateConfig


def _rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def test_锚点快照含链头与审计文件指纹(tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    log = AuditLog(audit_path, clock=lambda: 1000.0)
    log.record(actor="张三", role="lead", action="param.save")
    state = capture_audit(log)
    assert state["count"] == 1
    assert len(state["chain_head"]) == 64
    assert len(state["audit_sha256"]) == 64
    assert state["audit_path"] == str(audit_path)


def test_删末行后锚点检出链头与行数双变化(tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    anchor_path = tmp_path.parent / "anchor.jsonl"
    log = AuditLog(audit_path, clock=lambda: 1000.0)
    for i in range(3):
        log.record(actor="张三", role="lead", action="param.save", detail=str(i))
    baseline = capture_audit(log)
    append_anchor(anchor_path, baseline)
    assert check_anchor(capture_audit(log), load_anchors(anchor_path)) == []

    original = _rows(audit_path)
    audit_path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in original[:-1]) + "\n",
        encoding="utf-8")
    issues = check_anchor(capture_audit(AuditLog(audit_path)), load_anchors(anchor_path))
    assert len(issues) == 2
    assert "链头不一致" in issues[0]
    assert "记录数回退" in issues[1]


def test_读锚点跳过半行与空行(tmp_path):
    path = tmp_path / "anchor.jsonl"
    path.write_text('{"chain_head": "a", "count": 1}\n\n坏行\n'
                    '{"chain_head": "b", "count": 2}\n', encoding="utf-8")
    rows = load_anchors(path)
    assert [row["chain_head"] for row in rows] == ["a", "b"]


def test_周期线程启动即锚定且可停止(tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    anchor_path = tmp_path / "anchor.jsonl"
    log = AuditLog(audit_path, clock=lambda: 1000.0)
    log.record(actor="张三", role="lead", action="param.save")
    anchor = AuditAnchor(log, anchor_path, interval_sec=1.0, log_line=False)
    anchor.start()
    thread = anchor._thread
    assert thread is not None and thread.is_alive()
    time.sleep(2.2)
    anchor.stop()
    assert not thread.is_alive()
    assert anchor._thread is None
    assert len(load_anchors(anchor_path)) >= 2


def _build_chain(audit_path, count, *, clock=1000.0):
    """造一条指定长度的审计链，返回重建后的 AuditLog。"""
    log = AuditLog(audit_path, clock=lambda: clock)
    for i in range(count):
        log.record(actor="张三", role="lead", action="param.save", detail=str(i))
    return AuditLog(audit_path, clock=lambda: clock)


def test_正常追加不会被周期巡检误报(tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    anchor_path = tmp_path / "anchors" / "anchor.jsonl"
    log = _build_chain(audit_path, 2)
    append_anchor(anchor_path, capture_audit(log))

    log.record(actor="张三", role="lead", action="param.save", detail="new")
    anchors = load_anchors(anchor_path)
    # 严格比对会报「链头不一致」，但周期巡检必须放行正常追加。
    assert check_anchor(capture_audit(log), anchors)
    assert check_anchor_history(capture_audit(log), anchors) == []


def test_周期巡检检出尾部截断与锚点序列回退(tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    anchor_path = tmp_path / "anchors" / "anchor.jsonl"
    log = _build_chain(audit_path, 4)
    append_anchor(anchor_path, capture_audit(log))

    original = _rows(audit_path)
    audit_path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in original[:-2]) + "\n",
        encoding="utf-8")
    issues = check_anchor_history(capture_audit(AuditLog(audit_path)),
                                  load_anchors(anchor_path))
    assert any("历史峰值 4 → 当前 2" in issue for issue in issues)

    # 锚点文件自身被截断也属回退：追加一条 count 更小的锚点。
    append_anchor(anchor_path, {"chain_head": "0" * 64, "count": 1})
    issues = check_anchor_history(capture_audit(AuditLog(audit_path)),
                                  load_anchors(anchor_path))
    assert any("锚点序列回退" in issue for issue in issues)


def test_周期巡检检出回滚到旧锚点(tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    anchor_path = tmp_path / "anchors" / "anchor.jsonl"
    log = _build_chain(audit_path, 2)
    first = capture_audit(log)
    append_anchor(anchor_path, first)
    log.record(actor="张三", role="lead", action="param.save", detail="new")
    append_anchor(anchor_path, capture_audit(log))

    # 当前链回到第一次锚定时的状态：count=2 命中旧锚点，峰值仍是 3。
    issues = check_anchor_history(first, load_anchors(anchor_path))
    assert any("命中更早锚点" in issue or "审计链回退" in issue for issue in issues)


def test_告警落独立文件并打结构化日志(tmp_path, caplog):
    audit_path = tmp_path / "audit.jsonl"
    anchor_path = tmp_path / "anchors" / "anchor.jsonl"
    alert_path = tmp_path / "anchors" / "alerts.jsonl"
    log = _build_chain(audit_path, 3)
    append_anchor(anchor_path, capture_audit(log))

    original = _rows(audit_path)
    audit_path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in original[:-1]) + "\n",
        encoding="utf-8")
    truncated = AuditLog(audit_path)
    with caplog.at_level("WARNING", logger="kitchen.api.audit_anchor"):
        AuditAnchor(truncated, anchor_path, log_line=True,
                    alert_path=alert_path).record_once()

    alerts = _rows(alert_path)
    assert len(alerts) == 1
    assert alerts[0]["kind"] == "alert"
    assert any("审计链回退" in issue for issue in alerts[0]["issues"])
    assert any("AUDIT_ANCHOR_ALERT" in rec.message for rec in caplog.records)


def test_嵌入式默认不建锚点无论文开关(tmp_path):
    state = AppState(config=AppStateConfig(var_dir=tmp_path / "api"))
    assert state.audit_anchor is None
    state.stop()
    no_disk = AppState(config=AppStateConfig(audit_anchor_enabled=True))
    assert no_disk.audit_anchor is None
    no_disk.stop()
