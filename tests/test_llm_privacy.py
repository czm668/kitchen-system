# -*- coding: utf-8 -*-
"""LLM 出网隐私护栏：嵌套 dict/list 敏感键必须逐层剥离。"""
from __future__ import annotations

import json

from kitchen.guest.llm import DeepSeekProvider, sanitize_outbound_facts


class _Response:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self) -> bytes:
        payload = {"choices": [{"message": {"content": json.dumps({"ok": True})}}]}
        return json.dumps(payload).encode("utf-8")


class _CapturingOpener:
    def __init__(self) -> None:
        self.requests = []

    def open(self, request, *, timeout):
        self.requests.append(request)
        return _Response()


def test_nested_mapping_and_sequence_secrets_are_removed_before_request():
    facts = {
        "text": "顾客说菜凉了",
        "customer_token": "top-token",
        "profile": {
            "OpenID": "nested-openid",
            "PHONE": "13800000000",
            "guest_key": "nested-guest",
            "name": " benign ",
        },
        "items": [
            {"api_key": "nested-key", "password": "nested-password", "dish": "鱼"},
            {"secret": "nested-secret", "authorization": "Bearer nested", "qty": 1},
        ],
        "nested": [[{"ToKeN": "deep-token", "keep": "yes"}]],
    }
    original = json.loads(json.dumps(facts))
    opener = _CapturingOpener()
    provider = DeepSeekProvider("server-key", opener=opener)

    assert provider.complete("support", facts) == {"ok": True}
    assert facts == original  # 过滤不得改写调用方证据

    request = opener.requests[0]
    body = json.loads(request.data.decode("utf-8"))
    user = json.loads(body["messages"][1]["content"])
    assert user["facts"] == {
        "text": "顾客说菜凉了",
        "profile": {"name": " benign "},
        "items": [{"dish": "鱼"}, {"qty": 1}],
        "nested": [[{"keep": "yes"}]],
    }
    assert "nested-openid" not in request.data.decode("utf-8")
    assert "nested-key" not in request.data.decode("utf-8")
    assert request.get_header("Authorization") == "Bearer server-key"


def test_sensitive_key_matching_is_case_insensitive_at_every_depth():
    value = {"A": [{"CUSTOMER_TOKEN": "x", "Api-Key": "y", "safe": 1}]}
    assert sanitize_outbound_facts(value) == {"A": [{"safe": 1}]}
