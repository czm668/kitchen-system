# -*- coding: utf-8 -*-
from __future__ import annotations

from tools import review_lint


def _source(tmp_path, text: str):
    path = tmp_path / "sample.py"
    path.write_text(text, encoding="utf-8")
    return path


def test_RL003拦截未脱敏的审计敏感键(tmp_path):
    path = _source(tmp_path, "state.audit.record(action='x', after={'api_key': 'secret-value'})\n")
    issues = review_lint.lint_audit_payload(path, ("password",))
    assert len(issues) == 1
    assert "RL003" in issues[0] and "api_key" in issues[0]


def test_RL003允许已覆盖的敏感键(tmp_path):
    path = _source(tmp_path, "audit.record(action='x', before={'new_password': 'x'})\n")
    assert review_lint.lint_audit_payload(path, review_lint.REQUIRED_MASK_KEYS) == []


def test_RL003递归检查嵌套审计内容(tmp_path):
    path = _source(
        tmp_path,
        "_audit(state, session, 'x', after={'changes': [{'phone': 'secret-value'}]})\n",
    )
    issues = review_lint.lint_audit_payload(path, ("password",))
    assert len(issues) == 1 and "phone" in issues[0]


def test_RL003基础脱敏键被删除必须报错(tmp_path, monkeypatch):
    api = tmp_path / "api"
    api.mkdir()
    (api / "audit.py").write_text('_MASK_KEYS = ("password",)\n', encoding="utf-8")
    monkeypatch.setattr(review_lint, "SRC", tmp_path)
    _keys, issues = review_lint._load_mask_keys()
    assert issues and "RL003" in issues[0] and "token" in issues[0]


def test_RL001拒绝泛化中文理由并要求具体处理(tmp_path, monkeypatch):
    monkeypatch.setattr(review_lint, "ROOT", tmp_path)
    bad = _source(tmp_path, """try:
    work()
except Exception:
    pass  # 裸吞：出问题查不出来
""")
    issues = review_lint.lint_swallow(bad)
    assert len(issues) == 1 and "RL001" in issues[0]

    good = _source(tmp_path, """try:
    work()
except Exception:  # noqa: BLE001 - 供应商已删，快照对比跳过
    pass
""")
    assert review_lint.lint_swallow(good) == []
