# -*- coding: utf-8 -*-
"""真实对话语料回归：正常请求不许被推成客诉。

语料在 `fixtures/intent_corpus.json`，抽样器 `tools/intent_sampler.py`
读同一份文件——**测试和抽样永远看同一批句子**，不会出现「抽样过了、CI 没跑」。

这组用例回答一个具体问题：顾客说一句人话，系统会不会莫名其妙建一张客诉单。
规则层的两条纪律在这里钉死：
* 投诉信号优先于菜单/菜名（「米饭是凉的」不能变成点单报价）；
* 菜单/点单/服务请求优先于兜底（「有饮料吗」「叫服务员」不能变成客诉）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from api_support import data_of, make_server
from tools.intent_sampler import check_one, load_corpus, seed_dish_names

KEY = "g-corpus-001"


@pytest.fixture()
def server(tmp_path):
    return make_server(tmp_path)


def _open(server):
    return data_of(server, "POST", "/api/customer/session",
                   table_id=3, guest_key=KEY, tags=[])


def _chat(server, session, text):
    return data_of(server, "POST", "/api/customer/guest/chat",
                   customer_token=session["customer_token"],
                   guest_key=KEY, text=text)


def _complaints(server, session):
    return data_of(server, "GET", "/api/customer/guest/complaints",
                   customer_token=session["customer_token"], guest_key=KEY)


@pytest.mark.parametrize("case", load_corpus(), ids=lambda c: c["text"])
def test_语料分流(case):
    """每句都用「有单/无单」两种上下文跑，两种都不能误建单。"""
    problems = check_one(case, seed_dish_names())
    assert not problems, f"{case['text']}（{case.get('why', '')}）: {problems}"


class TestEndToEnd:
    """规则对了还要确认 chat 层真的按它办：不建单、话术不假承诺。"""

    @pytest.mark.parametrize("text", [
        "服务员", "能加双筷子吗", "能给加点水吗", "空调能调小点吗",
        "有饮料吗", "来瓶可乐", "有优惠吗", "你们几点下班",
        "可以刷信用卡吗", "我吃素", "宫保鸡丁里有花生吗",
    ])
    def test_正常请求不建工单(self, server, text):
        s = _open(server)
        reply = _chat(server, s, text)
        assert reply["intent"] != "complaint"
        assert reply["routed"] is True
        assert _complaints(server, s)["total"] == 0

    def test_现场服务不假装已派人(self, server):
        # 系统没有服务员调度通道，说「已经通知服务员」就是假承诺。
        s = _open(server)
        reply = _chat(server, s, "能加双筷子吗")
        assert reply["sub"] == "service"
        assert "招手" in reply["reply"]
        assert "已经通知" not in reply["reply"]
        assert "已派" not in reply["reply"]

    def test_服务失约可以升级成投诉(self, server):
        # 应答里给的升级路径必须真的走得通：「还是没人」→ 建单。
        s = _open(server)
        reply = _chat(server, s, "还是没人")
        assert reply["intent"] == "complaint"
        assert _complaints(server, s)["total"] == 1

    def test_饮品如实说没上架(self, server):
        s = _open(server)
        reply = _chat(server, s, "有饮料吗")
        assert reply["sub"] == "drink"
        assert "没上架" in reply["reply"]
        assert reply["action"] == "none"

    def test_含菜名的温度投诉不被点单抢走(self, server):
        # 「米饭是凉的」曾因菜名命中被判点单，去报价——投诉必须优先。
        s = _open(server)
        reply = _chat(server, s, "米饭是凉的")
        assert reply["intent"] == "complaint"
        assert _complaints(server, s)["total"] == 1

    def test_过敏事故直接建单并人工接管(self, server):
        s = _open(server)
        reply = _chat(server, s, "吃了你们的水煮鱼，现在喉咙肿了")
        assert reply["intent"] == "complaint"
        assert reply["data"].get("handoff", {}).get("level") == "human_now"

    def test_过敏询问不建单(self, server):
        s = _open(server)
        reply = _chat(server, s, "我对花生过敏")
        assert reply["sub"] == "allergy"
        assert "绝对不含" not in reply["reply"]
        assert _complaints(server, s)["total"] == 0

    def test_问沽清不报价(self, server):
        s = _open(server)
        reply = _chat(server, s, "有米饭吗")
        assert reply["sub"] == "soldout"
        assert _complaints(server, s)["total"] == 0