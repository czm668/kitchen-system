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


def test_嵌入式默认不建锚点无论文开关(tmp_path):
    state = AppState(config=AppStateConfig(var_dir=tmp_path / "api"))
    assert state.audit_anchor is None
    state.stop()
    no_disk = AppState(config=AppStateConfig(audit_anchor_enabled=True))
    assert no_disk.audit_anchor is None
    no_disk.stop()
