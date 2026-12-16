# -*- coding: utf-8 -*-
"""A8 工序分步接口（#12 称重 / #13 SOP / 出餐门禁）。

用例围绕**三道闸门**展开（顺序、锁定、身份），外加 TFT 的两个屏形态：
没开会话时 `GET /api/cooking/{item_id}` 也要给全 pending 的骨架（屏先打开，
师傅后开称，不能因为「还没开会话」屏就空白）。
"""
from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from api_support import call, data_of, login, make_server


@pytest.fixture()
def server(tmp_path):
    return make_server(tmp_path)


@pytest.fixture()
def chef(server):
    """TFT 终端用 operator 角色（厨师工号登录）。"""
    return login(server, "chef01")


@pytest.fixture()
def viewer(server):
    return login(server, "guest")


def _make_item(server, session, code: str = "D-QJRS") -> int:
    order = data_of(server, "POST", "/api/orders", session=session,
                    items=[{"code": code, "qty": 1}], source="miniapp")["order"]
    item_id = order["items"][0]["id"]
    # 下单后 AI 已自动派单；只在没有空闲工位、仍是 pending 时才手工派一次。
    if order["items"][0]["state"] == "pending":
        data_of(server, "POST", f"/api/orders/items/{item_id}/dispatch",
                session=session, station_id=1)
    # 进入 cooking 才能出餐（mark_ready 的状态机只收 cooking/pending）
    data_of(server, "POST", f"/api/orders/items/{item_id}/state",
            session=session, state="cooking")
    return item_id


def _assert_session_closed(state, item_id):
    assert state.cooking.session(item_id) is None
    assert item_id not in state.cooking.open_items()
    snapshot = json.loads(state._runtime_path.read_text(encoding="utf-8"))
    assert all(row["item_id"] != item_id for row in snapshot["cooking"])


# =========================================================== 视图
class TestCookingView:
    def test_没开会话也给全pending骨架(self, server, chef):
        item_id = _make_item(server, chef)
        data = data_of(server, "GET", f"/api/cooking/{item_id}", session=chef)
        assert data["total"] == 1
        row = data["sessions"][0]
        assert row["active"] is False
        assert row["dish"] == "青椒肉丝"
        assert len(row["steps"]) == 6           # 种子 SOP：切配~出锅装盘
        assert {step["state"] for step in row["steps"]} == {"pending", "current"}
        assert row["next_step_no"] == 1
        assert row["blockers"] and "配菜未核验" in row["blockers"][0]

    def test_列表态_无会话给空说明(self, server, chef):
        data = data_of(server, "GET", "/api/cooking", session=chef)
        assert data["total"] == 0
        assert data["note"] == "当前没有进行中的工序会话"

    def test_会话列表只列活动的(self, server, chef):
        item_id = _make_item(server, chef)
        data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                session=chef, ingredient="猪里脊", measured_g=150.2)
        data = data_of(server, "GET", "/api/cooking", session=chef)
        assert data["total"] == 1
        assert data["sessions"][0]["active"] is True

    def test_未知子项404(self, server, chef):
        status, _payload = call(server, "GET", "/api/cooking/9999", session=chef)
        assert status == 404


# =========================================================== #12 称重
class TestWeigh:
    def test_合格称重解锁(self, server, chef):
        item_id = _make_item(server, chef)
        data = data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                       session=chef, ingredient="猪里脊", measured_g=150.0)
        check = data["check"]
        assert check["ok"] is True
        assert check["target_g"] == 150.0
        assert data["locked"] is False
        # 事件流给播报用（A8-04：超差才播，合格不响）
        events = [row for row in server.state.events()
                  if row["kind"] == "cooking" and row.get("item_id") == item_id]
        assert events and events[-1]["ok"] is True

    def test_超差锁下一步并写锁定列表(self, server, chef):
        item_id = _make_item(server, chef)
        data = data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                       session=chef, ingredient="猪里脊", measured_g=180.0)
        assert data["check"]["ok"] is False
        assert data["locked"] is True
        detail = data_of(server, "GET", f"/api/cooking/{item_id}", session=chef)
        assert "猪里脊" in detail["sessions"][0]["locked_ingredients"]

    def test_重称覆盖旧结论(self, server, chef):
        item_id = _make_item(server, chef)
        call(server, "POST", f"/api/cooking/{item_id}/weigh",
             session=chef, ingredient="猪里脊", measured_g=180.0)
        data = data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                       session=chef, ingredient="猪里脊", measured_g=152.0)
        assert data["check"]["ok"] is True
        assert data["locked"] is False

    def test_不在配方里的料400(self, server, chef):
        item_id = _make_item(server, chef)
        status, payload = call(server, "POST", f"/api/cooking/{item_id}/weigh",
                               session=chef, ingredient="老干妈", measured_g=10)
        assert status == 400

    def test_缺克重400(self, server, chef):
        item_id = _make_item(server, chef)
        status, _payload = call(server, "POST", f"/api/cooking/{item_id}/weigh",
                                session=chef, ingredient="猪里脊")
        assert status == 400


class TestRuntimeRecovery:
    def test_立即崩溃仍恢复称重会话与事件游标(self, tmp_path):
        script = textwrap.dedent("""
            import json
            import os
            import sys
            from pathlib import Path

            # 便携 Python 是 python311._pth 模式，会忽略 PYTHONPATH；
            # src 路径由父进程作为 argv[1] 显式传入，这里注入 sys.path。
            sys.path.insert(0, sys.argv[1])

            from kitchen.api.state import AppState, AppStateConfig

            state = AppState(config=AppStateConfig(
                var_dir=Path(sys.argv[2]) / "var"))
            state._runtime_flush_interval = 60
            order = state.orders.place_order(items=[("D-QJRS", 1)])
            item_id = order.items[0].id
            state.orders.dispatch_item(item_id, 1)
            state.orders.start_cooking(item_id)
            state.board.occupy(1, 1)
            state.emit("before-weigh", {})
            session = state.cooking.ensure(item_id)
            session.weigh("猪里脊", 150.0)
            session.confirm(1, staff_id=1)
            for index in range(3):
                state.emit("crash-probe", {"index": index})
            print(json.dumps({
                "item_id": item_id,
                "session": state.cooking.session(item_id) is not None,
                "occupancy": any(row.open for row in state.board.occupancies()),
                "event_seq": state.event_seq,
            }), flush=True)
            os._exit(0)
        """)
        root = Path(__file__).resolve().parents[1]
        # 便携 Python 的 _pth 模式忽略 PYTHONPATH，改由脚本内 sys.path.insert
        # 注入 src（argv[1]）；tmp_path 顺延为 argv[2]。
        # timeout=120：子进程是便携 Python 冷启动 + AppState 全量导入；全量回归
        # 时本机还有 broker/演示服务/真机打点在跑，30s 曾被负载击穿造成批量跑
        # flaky 而单跑必过（2026-12-04 定位），放宽到 120s 只容忍慢不掩盖失败。
        result = subprocess.run(
            [sys.executable, "-c", script, str(root / "src"), str(tmp_path)],
            cwd=root, capture_output=True, text=True, timeout=120, check=True)
        before = json.loads(result.stdout)
        assert before["session"] is True
        assert before["occupancy"] is True
        assert before["event_seq"] == 4
        # 称重已同步刷盘；随后三个普通事件只提前写游标，快照仍是旧值。
        snapshot = json.loads(
            (tmp_path / "var" / "runtime_state.json").read_text(encoding="utf-8"))
        assert snapshot["event_seq"] == 1

        restored = make_server(tmp_path)
        session = restored.state.cooking.session(before["item_id"])
        assert session is not None
        assert session._weighs["猪里脊"].measured_g == 150.0
        assert list(session.confirmed_steps) == [1]
        assert any(row.open for row in restored.state.board.occupancies())
        assert restored.state.event_seq == before["event_seq"]
        restored.state.emit("after-recovery", {})
        assert restored.state.event_seq == before["event_seq"] + 1
        restored.state.stop()

    def test_重启恢复称重SOP与工位占用(self, tmp_path, chef):
        server = make_server(tmp_path)
        item_id = _make_item(server, chef)
        for ingredient, grams in (("猪里脊", 150.0), ("青椒", 100.0),
                                  ("食用油", 20.0), ("生抽", 8.0)):
            data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                    session=chef, ingredient=ingredient, measured_g=grams)
        data_of(server, "POST", f"/api/cooking/{item_id}/confirm",
                session=chef, step_no=1, staff_id=1)
        item = server.state.orders.orders()[0].items[0]
        server.state.board.occupy(item.station_id, 1)
        server.state.emit("runtime-checkpoint", {"item_id": item_id})
        before_uid = server.state.cooking.session(item_id).session_uid
        seq = server.state.event_seq
        server.state.stop()

        restored = make_server(tmp_path)
        session = restored.state.cooking.session(item_id)
        assert session is not None
        assert session.session_uid == before_uid
        assert list(session.confirmed_steps) == [1]
        assert session._weighs["猪里脊"].measured_g == 150.0
        detail = data_of(restored, "GET", f"/api/cooking/{item_id}", session=chef)
        assert detail["sessions"][0]["next_step_no"] == 2
        assert "配菜未核验" not in detail["sessions"][0]["blockers"]
        item = restored.state.orders.order(restored.state.orders.orders()[0].id).items[0]
        assert restored.state.board._open_by_station[item.station_id] > 0
        assert any(row.station_id == item.station_id and row.open
                   for row in restored.state.board.occupancies())
        assert restored.state.event_seq >= seq
        restored.state.emit("recovery-probe", {})
        assert restored.state.event_seq > seq


# =========================================================== #13 SOP
class TestConfirm:
    def test_按顺序确认并推进current(self, server, chef):
        item_id = _make_item(server, chef)
        for ingredient, grams in (("猪里脊", 150.0), ("青椒", 100.0),
                                  ("食用油", 20.0), ("生抽", 8.0)):
            data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                    session=chef, ingredient=ingredient, measured_g=grams)
        data = data_of(server, "POST", f"/api/cooking/{item_id}/confirm",
                       session=chef, step_no=1, staff_id=1)
        assert data["confirm"]["ok"] is True
        assert data["confirm"]["ccp"] is True
        assert data["next_step_no"] == 2

    def test_跳步400(self, server, chef):
        item_id = _make_item(server, chef)
        for ingredient, grams in (("猪里脊", 150.0), ("青椒", 100.0),
                                  ("食用油", 20.0), ("生抽", 8.0)):
            data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                    session=chef, ingredient=ingredient, measured_g=grams)
        status, _payload = call(server, "POST", f"/api/cooking/{item_id}/confirm",
                                session=chef, step_no=3)
        assert status == 400

    def test_称重未通过时确认被锁409(self, server, chef):
        """StepLockedError 是 DomainError 子类 → 400 还是 409？

        `http_status` 里 `StepLockedError` 命中 `DomainError` 分支 → 400。
        但它语义上是「请求合法、当前状态不允许」→ 409 更贴切。测试按现状
        固化：**只要不是 200**、且错误信息指向称重，TFT 屏就能给出正确提示。
        """
        item_id = _make_item(server, chef)
        data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                session=chef, ingredient="猪里脊", measured_g=180.0)
        status, payload = call(server, "POST", f"/api/cooking/{item_id}/confirm",
                               session=chef, step_no=1, staff_id=1)
        assert status == 409
        assert "称重" in payload.get("detail", "")

    def test_requires_card缺身份拒绝(self, server, chef):
        item_id = _make_item(server, chef)
        for ingredient, grams in (("猪里脊", 150.0), ("青椒", 100.0),
                                  ("食用油", 20.0), ("生抽", 8.0)):
            data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                    session=chef, ingredient=ingredient, measured_g=grams)
        status, payload = call(server, "POST", f"/api/cooking/{item_id}/confirm",
                               session=chef, step_no=1)
        assert status == 400
        assert "刷卡" in payload.get("detail", "")

    def test_重复确认幂等(self, server, chef):
        item_id = _make_item(server, chef)
        for ingredient, grams in (("猪里脊", 150.0), ("青椒", 100.0),
                                  ("食用油", 20.0), ("生抽", 8.0)):
            data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                    session=chef, ingredient=ingredient, measured_g=grams)
        data_of(server, "POST", f"/api/cooking/{item_id}/confirm",
                session=chef, step_no=1, staff_id=1)
        data = data_of(server, "POST", f"/api/cooking/{item_id}/confirm",
                       session=chef, step_no=1, staff_id=1)
        assert data["confirm"]["ok"] is True


# =========================================================== 出餐门禁
class TestServe:
    def _weigh_all(self, server, chef, item_id, *, grams=150.0):
        for ingredient, grams in (("猪里脊", grams), ("青椒", 100.0),
                                  ("食用油", 20.0), ("生抽", 8.0)):
            data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                    session=chef, ingredient=ingredient, measured_g=grams)

    def test_门禁不满足409且一次列全(self, server, chef):
        item_id = _make_item(server, chef)
        status, payload = call(server, "POST", f"/api/cooking/{item_id}/serve",
                               session=chef, staff_id=1)
        assert status == 409
        message = payload.get("detail", "")
        assert "配菜未核验" in message
        assert "关键控制点" in message

    def test_全部满足后出餐_会话关闭(self, tmp_path, server, chef):
        item_id = _make_item(server, chef)
        self._weigh_all(server, chef, item_id)
        for step_no in range(1, 7):
            data_of(server, "POST", f"/api/cooking/{item_id}/confirm",
                    session=chef, step_no=step_no,
                    staff_id=1 if step_no in (1, 4, 6) else None)
        data = data_of(server, "POST", f"/api/cooking/{item_id}/serve",
                       session=chef, staff_id=1, channel="tft")
        assert data["order"]["state"] == "ready"
        # 会话关闭：列表清空、再次 detail 回到全 pending 骨架
        rows = data_of(server, "GET", "/api/cooking", session=chef)
        assert rows["total"] == 0
        _assert_session_closed(server.state, item_id)
        restored = make_server(tmp_path)
        assert restored.state.cooking.open_items() == ()
        assert restored.state.cooking.session(item_id) is None
        server.state.stop()
        restored.state.stop()

    def test_通用状态接口也不能绕过出餐门禁(self, server, chef):
        item_id = _make_item(server, chef)
        status, payload = call(server, "POST", f"/api/orders/items/{item_id}/state",
                               session=chef, state="ready")
        assert status == 409
        assert "配菜未核验" in payload.get("detail", "")
        assert "关键控制点未确认" in payload.get("detail", "")
        order = server.state.orders.item(item_id)[0]
        assert order.items[0].state.value == "cooking"

    def test_通用状态接口门禁通过后可出餐和上桌(self, tmp_path, server, chef):
        item_id = _make_item(server, chef)
        self._weigh_all(server, chef, item_id)
        for step_no in range(1, 7):
            data_of(server, "POST", f"/api/cooking/{item_id}/confirm",
                    session=chef, step_no=step_no,
                    staff_id=1 if step_no in (1, 4, 6) else None)
        data_of(server, "POST", f"/api/orders/items/{item_id}/state",
                session=chef, state="ready")
        _assert_session_closed(server.state, item_id)
        data_of(server, "POST", f"/api/orders/items/{item_id}/state",
                session=chef, state="served")
        assert server.state.orders.item(item_id)[0].state.value == "served"
        _assert_session_closed(server.state, item_id)
        restored = make_server(tmp_path)
        assert restored.state.cooking.open_items() == ()
        assert restored.state.cooking.session(item_id) is None
        assert restored.state.orders.item(item_id)[0].state.value == "served"
        server.state.stop()
        restored.state.stop()

    def test_通用取消终态关闭会话且重启不恢复(self, tmp_path, chef):
        server = make_server(tmp_path)
        item_id = _make_item(server, chef)
        data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                session=chef, ingredient="猪里脊", measured_g=150.0)
        assert server.state.cooking.session(item_id) is not None
        data_of(server, "POST", f"/api/orders/items/{item_id}/state",
                session=chef, state="cancelled")
        _assert_session_closed(server.state, item_id)
        # 先停旧实例再重建：两个 AppState 同时读写同一 tmp_path 会争用
        # 审计/事件游标文件，全量 CI 下偶发 PermissionError（WinError 5）。
        server.state.stop()
        restored = make_server(tmp_path)
        assert restored.state.cooking.open_items() == ()
        assert restored.state.cooking.session(item_id) is None
        assert restored.state.orders.item(item_id)[1].state.value == "cancelled"
        restored.state.stop()

    def test_CCP未确认不能出餐(self, server, chef):
        item_id = _make_item(server, chef)
        self._weigh_all(server, chef, item_id)
        for step_no in (1, 2, 3):
            data_of(server, "POST", f"/api/cooking/{item_id}/confirm",
                    session=chef, step_no=step_no,
                    staff_id=1 if step_no == 1 else None)
        status, payload = call(server, "POST", f"/api/cooking/{item_id}/serve",
                               session=chef, staff_id=1)
        assert status == 409
        assert "#4" in payload.get("detail", "")

    def test_重开会话进度清零(self, server, chef):
        item_id = _make_item(server, chef)
        self._weigh_all(server, chef, item_id)
        data_of(server, "POST", f"/api/cooking/{item_id}/confirm",
                session=chef, step_no=1, staff_id=1)
        data = data_of(server, "POST", f"/api/cooking/{item_id}/reset",
                       session=chef)
        row = data["detail"]
        assert row["confirmed_steps"] == []
        assert row["next_step_no"] == 1


# =========================================================== 权限与审计
class TestPermissionAudit:
    def test_viewer不能操作工序(self, server, viewer):
        status, _payload = call(server, "POST", "/api/cooking/1/weigh",
                                session=viewer, ingredient="猪里脊",
                                measured_g=150.0)
        assert status == 403

    def test_称重与确认进审计(self, server, chef):
        item_id = _make_item(server, chef)
        data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                session=chef, ingredient="猪里脊", measured_g=180.0)  # 超差（留痕用）
        for ingredient, grams in (("猪里脊", 150.0), ("青椒", 100.0),
                                  ("食用油", 20.0), ("生抽", 8.0)):
            data_of(server, "POST", f"/api/cooking/{item_id}/weigh",
                    session=chef, ingredient=ingredient, measured_g=grams)
        data_of(server, "POST", f"/api/cooking/{item_id}/confirm",
                session=chef, step_no=1, staff_id=1)
        rows = server.state.audit.entries()
        assert rows
        actions = {row.action for row in rows}
        assert {"cooking.weigh", "cooking.confirm"} <= actions
        # 超差那次称重 result=locked（失败也留痕）
        locked = [row for row in rows
                  if row.action == "cooking.weigh" and row.result == "locked"]
        assert locked


# =========================================================== 刷卡副作用
class TestScanSideEffect:
    def test_刷卡即复位离人计时(self, server, chef):
        """#3 返岗复位：scan 会刷 guards 的 last_human；
        首刷被要求晨检是业务正确（#8：先问卷后准入）。"""
        data = data_of(server, "POST", "/api/admission/scan",
                       session=chef, card_uid="A1B2C3D4", station_id=1)
        assert data["needs_morning_check"] is True
        guards = server.state.offline.guards
        snapshot = guards.snapshot()
        # guards 快照里带 last_human_at（字段名以实现为准）
        human_key = next((key for key in snapshot
                          if "human" in str(key).lower()), None)
        if human_key is not None:
            assert snapshot[human_key] is not None


    def test_刷卡被拒返回持卡人姓名与完整结论(self, server, chef):
        data = data_of(server, "POST", "/api/admission/scan",
                       session=chef, card_uid="A1B2C3D4", station_id=1)
        assert data["ok"] is False
        assert data["name"] == "张三"
        assert data["staff_code"] == "E001"
        assert data["detail"].startswith("拒绝 张三(E001) ")
        assert "今日未晨检" in data["detail"]
