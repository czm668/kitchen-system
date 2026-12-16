# -*- coding: utf-8 -*-
"""读接口与写接口。

写接口的用例基本都按「**改状态 → 查审计 → 查副作用**」三步走：只断言返回值
是不够的，因为最严重的 bug 恰恰是「返回 200 但没真的改」（动作名写错、通道
串路、审计漏记）。
"""
from __future__ import annotations

import threading

import pytest

from api_support import call, data_of, login, make_server, make_state


@pytest.fixture()
def server(tmp_path):
    server = make_server(tmp_path)
    # 本模块测读写接口契约，不测出餐门禁（配菜核验/CCP 由 test_api_cooking 覆盖）；
    # 直接走状态机，避免每次出餐都要先补齐验证数据。
    server.state.orders.ready_gate = None
    return server


@pytest.fixture()
def admin(server):
    return login(server, "admin")


@pytest.fixture()
def lead(server):
    return login(server, "lead01")


# =========================================================== 读接口
class TestViews:
    def test_metrics只读快照匿名可取(self, server):
        data = data_of(server, "GET", "/api/metrics")
        for key in ("ok", "server_time", "device_id", "online", "ticks",
                    "event_seq", "time_scale", "counts", "guards_tripped",
                    "telemetry_stale", "telemetry_points"):
            assert key in data
        assert data["ok"] is True
        assert set(data["counts"]) >= {"orders_open", "queue", "stations",
                                       "busy_stations", "tickets_open", "guards"}
        assert isinstance(data["guards_tripped"], list)
        assert isinstance(data["telemetry_stale"], int)

    def test_overview一次拿全(self, server, admin):
        data = data_of(server, "GET", "/api/overview", session=admin)
        for key in ("device_id", "channels", "degrade", "telemetry", "counts",
                    "guards", "event_seq", "profile"):
            assert key in data
        assert set(data["channels"]) >= {"CH1", "CH2", "CH3"}
        assert len(data["telemetry"]) == 12
        assert {"recent_events", "pending_tickets", "metric_limits", "environment"} <= set(data)
        assert data["environment"]["demo_enabled"] is True
        assert data["channels"]["CH1"]["restore_action"] == "gas_valve_open"
        assert data["metric_limits"]["gas_level"]["protection_max"] == 0.55

    def test_遥测曲线定长(self, server, admin):
        state = server.state
        for i in range(30):
            state.tick()
        data = data_of(server, "GET", "/api/telemetry?points=5", session=admin)
        assert len(data["series"]["t"]) == 5
        # 时间戳必须单调，否则前端折线会来回折
        stamps = [row["ts"] for row in data["series"]["t"]]
        assert stamps == sorted(stamps)

    def test_遥测可只取指定指标(self, server, admin):
        server.state.tick()
        data = data_of(server, "GET", "/api/telemetry?metrics=gas_level,hood_temp",
                       session=admin)
        assert set(data["series"]) == {"gas_level", "hood_temp"}

    def test_未采样指标标记stale(self, server, admin):
        data = data_of(server, "GET", "/api/telemetry", session=admin)
        assert data["meta"]["t"]["stale"] is True
        server.state.tick()
        data = data_of(server, "GET", "/api/telemetry", session=admin)
        assert data["meta"]["t"]["stale"] is False
        assert data["meta"]["t"]["unit"] == "°C"

    def test_工位视图带点火结论(self, server, admin):
        data = data_of(server, "GET", "/api/stations", session=admin)
        assert data["total"] == 2
        station = data["stations"][0]
        assert station["state"] in ("idle", "reserved", "busy")
        assert "flame" in station and "text" in station["flame"]

    def test_空列表带note而不是报错(self, server, admin):
        data = data_of(server, "GET", "/api/orders", session=admin)
        assert data["total"] == 0
        assert data["note"], "空列表必须给一句说明，前端不该显示红色报错"

    def test_配方带CCP与重量区间(self, server, admin):
        data = data_of(server, "GET", "/api/recipes", session=admin)
        recipes = [row for row in data["recipes"] if row["recipe"]]
        assert recipes, "种子里必须有配方"
        recipe = recipes[0]["recipe"]
        assert recipe["items"] and recipe["steps"]
        item = recipe["items"][0]
        assert item["min_g"] <= item["weight_g"] <= item["max_g"]
        assert isinstance(recipe["ccp_count"], int)

    def test_健康证台账带到期预警(self, server, admin):
        data = data_of(server, "GET", "/api/staff/certificates", session=admin)
        assert data["total"] >= 1
        row = data["certificates"][0]
        assert {"staff_id", "days_left", "valid_today", "warn"} <= set(row)
        # 按剩余天数升序：最先过期的排最前，运维从上往下处理
        days = [item["days_left"] for item in data["certificates"]
                if item["days_left"] is not None]
        assert days == sorted(days)

    def test_晨检列出未提交的人(self, server, admin):
        data = data_of(server, "GET", "/api/morning", session=admin)
        assert data["total"] >= 1
        assert all(row["state"] in ("missing", "locked", "admitted", "pending")
                   for row in data["staff"])

    def test_人员视图带在岗与占用(self, server, admin):
        data = data_of(server, "GET", "/api/staff", session=admin)
        person = data["staff"][0]
        assert person["name"]
        assert isinstance(person["qualifications"], list)
        assert isinstance(person["assignments"], list)

    def test_批次与溯源码(self, server, admin):
        data = data_of(server, "GET", "/api/batches", session=admin)
        assert data["total"] >= 1
        assert len(data["trace_codes"]) >= 1  # 完整行，供管理端编辑
        assert data["trace_codes_total"] >= 1
        assert isinstance(data["suppliers"], list) and data["suppliers"]

    def test_KPI无样本时不下发0(self, server, admin):
        """**「0」和「没有样本」必须分开**：显示「出餐 0 分钟」是能被当场问住的。"""
        data = data_of(server, "GET", "/api/kpi", session=admin)
        cook = data["cook_duration"]
        assert cook["samples"] == 0
        assert cook["value"] is None
        assert cook["note"] == "暂无样本"
        assert data["disinfection"]["samples"] == 0
        assert data["disinfection"]["value"] is None

    def test_参数页带演示换算(self, server, admin):
        data = data_of(server, "GET", "/api/params", session=admin)
        assert data["total"] > 0
        demo = data["demo_map"]
        assert demo["time_scale"] == 1.0
        assert len(demo["rows"]) >= 5
        # 每条都要有「真实值」和「生效值」，这是 A7-09 的验收要求
        for row in demo["rows"]:
            assert {"item", "real_text", "effective_text", "note"} <= set(row)

    def test_互锁视图三通道(self, server, admin):
        data = data_of(server, "GET", "/api/interlock", session=admin)
        assert [row["channel"] for row in data["channels"]] == ["CH1", "CH2", "CH3"]
        assert data["restore_requires"]["ch3_double_review"] == ["web", "tft"]


# =========================================================== 订单链路
class TestOrderFlow:
    def test_下单到出餐全链路(self, server, admin):
        order = data_of(server, "POST", "/api/orders", session=admin,
                        items=[{"code": "D-QJRS", "qty": 1}])["order"]
        # AI 在下单后已自动派单：订单可能已从 created 推进到 queued。
        assert order["state"] in ("created", "queued")
        item_id = order["items"][0]["id"]

        if order["items"][0]["state"] == "pending":
            data_of(server, "POST", f"/api/orders/items/{item_id}/dispatch",
                    session=admin, station_id=1)
        data_of(server, "POST", "/api/stations/occupy", session=admin,
                station_id=1, staff_id=1, item_id=item_id)
        data_of(server, "POST", f"/api/orders/items/{item_id}/state",
                session=admin, state="ready")
        data_of(server, "POST", "/api/stations/release", session=admin,
                station_id=1)
        data_of(server, "POST", f"/api/orders/items/{item_id}/state",
                session=admin, state="served")

        rows = data_of(server, "GET", "/api/orders", session=admin)
        same = next(o for o in rows["orders"] if o["id"] == order["id"])
        state = same["items"][0]["state"]
        assert state == "served"

        # 出餐时长现在应该有样本了
        kpi = data_of(server, "GET", "/api/kpi", session=admin)
        assert kpi["cook_duration"]["samples"] >= 1
        assert kpi["cook_duration"]["value"] is not None

    def test_退不了的迁移被拒(self, server, admin):
        order = data_of(server, "POST", "/api/orders", session=admin,
                        items=[{"code": "D-QJRS", "qty": 1}])["order"]
        item_id = order["items"][0]["id"]
        status, payload = call(server, "POST", f"/api/orders/items/{item_id}/state",
                               session=admin, state="served")
        assert status == 409, "pending 不能直接 served"
        assert payload["error"] == "InvalidTransition"

    def test_沽清菜下不了单(self, server, admin):
        status, payload = call(server, "POST", "/api/orders", session=admin,
                               items=[{"code": "D-QGD", "qty": 1}])
        assert status == 409
        assert payload["error"] == "SoldOutError"

    def test_同一工位不能被两个人占(self, server, admin):
        data_of(server, "POST", "/api/stations/occupy", session=admin,
                station_id=1, staff_id=1)
        status, payload = call(server, "POST", "/api/stations/occupy",
                               session=admin, station_id=1, staff_id=2)
        assert status == 400
        assert "StationBusyError" in payload["error"]

    def test_催菜会记录次数(self, server, admin):
        order = data_of(server, "POST", "/api/orders", session=admin,
                        items=[{"code": "D-QJRS", "qty": 1}])["order"]
        item_id = order["items"][0]["id"]
        data = data_of(server, "POST", f"/api/orders/items/{item_id}/urge",
                       session=admin)
        assert data["urge_count"] == 1
        assert server.state.audit.filter(action="order.urge")

    def test_下单幂等(self, server, admin):
        first = data_of(server, "POST", "/api/orders", session=admin,
                        items=[{"code": "D-QJRS", "qty": 1}],
                        client_event_id="evt-1")["order"]
        second = data_of(server, "POST", "/api/orders", session=admin,
                         items=[{"code": "D-QJRS", "qty": 1}],
                         client_event_id="evt-1")["order"]
        assert first["id"] == second["id"]

    def test_派单与催菜接口透传幂等键(self, server, admin):
        # 先把两个灶都占上：下单后的 AI 自动派单无空闲工位可派，子项保持
        # pending，才能单独验证人工派单接口的幂等键透传。
        data_of(server, "POST", "/api/stations/occupy", session=admin,
                station_id=1, staff_id=1)
        data_of(server, "POST", "/api/stations/occupy", session=admin,
                station_id=2, staff_id=3)
        order = data_of(server, "POST", "/api/orders", session=admin,
                        items=[{"code": "D-QJRS", "qty": 1}])["order"]
        assert order["items"][0]["state"] == "pending"
        # 腾出 ST1 供人工派单验证；释放工位不会触发 AI 重派。
        data_of(server, "POST", "/api/stations/release", session=admin, station_id=1)
        item_id = order["items"][0]["id"]
        for _ in range(2):
            dispatched = data_of(server, "POST", f"/api/orders/items/{item_id}/dispatch",
                                 session=admin, station_id=1,
                                 client_event_id="dispatch-retry")
            assert dispatched["item"]["state"] == "dispatched"
        for _ in range(2):
            urged = data_of(server, "POST", f"/api/orders/items/{item_id}/urge",
                            session=admin, client_event_id="urge-retry")
            assert urged["urge_count"] == 1
        assert len(server.state.orders.events(order["id"])) == 3

    def test_沽清开关(self, server, admin):
        data = data_of(server, "POST", "/api/dishes/1/soldout", session=admin,
                       sold_out=True)
        assert data["dish"]["sold_out"] is True
        entries = server.state.audit.filter(action="dish.soldout")
        assert entries[-1].before == {"sold_out": False}
        assert entries[-1].after == {"sold_out": True}

    def test_甘特含占用段与时长(self, server, admin):
        data_of(server, "POST", "/api/stations/occupy", session=admin,
                station_id=1, staff_id=1)
        data = data_of(server, "GET", "/api/stations/gantt", session=admin)
        assert data["total"] == 1
        segment = data["segments"][0]
        assert segment["station_id"] == 1
        assert segment["end_epoch"] is None, "还没释放的段没有结束时间"
        assert segment["elapsed_sec"] >= 0


# =========================================================== 通道与联锁
class TestChannelActions:
    def test_触发立刻登记(self, server, admin):
        data = data_of(server, "POST", "/api/channels/CH1/actions", session=admin,
                       action="gas_valve_close")
        assert data["channel"] == "CH1"
        assert data["state"] in ("latched", "manual_reset_required")

    def test_恢复必须人工确认(self, server, admin):
        data_of(server, "POST", "/api/channels/CH1/actions", session=admin,
                action="gas_valve_close")
        status, payload = call(server, "POST", "/api/channels/CH1/actions",
                               session=admin, action="gas_valve_open")
        assert status == 409
        assert payload["error"] == "InterlockBlocked"

    def test_有触发源时确认了也不给恢复(self, server, admin):
        """规则触发源占用期间，人工确认的恢复一律被拒。

        2026-12-05 契约修订：`web:*` **人工源**由人工恢复随路注销（否则手动
        fan_on 之后 fan_off 永远被拦死，见 `_restore_rules_latch_locked` 同批
        修复）；但**规则源**（燃气泄漏在途等）占用通道时，确认键绝对不能把
        泄漏中的燃气阀打开——这才是这条测试的本意，规则源场景保持 409。
        """
        data_of(server, "POST", "/api/channels/CH2/actions", session=admin,
                action="fan_on")
        # 场景一：只有人工源 → 同一操作者确认恢复，随路注销并放行
        off = data_of(server, "POST", "/api/channels/CH2/actions", session=admin,
                      action="fan_off", manual_confirmed=True)
        assert off["state"] == "normal"
        assert any("已随本次人工恢复注销触发源" in w for w in off["warnings"])

        # 场景二：规则源（P2 积热）占用 → 人工确认也放不了行，且人工源不被误清
        data_of(server, "POST", "/api/channels/CH2/actions", session=admin,
                action="fan_on")
        server.state.controller.note_trigger("CH2", "hood_heat", 2)
        status, payload = call(server, "POST", "/api/channels/CH2/actions",
                               session=admin, action="fan_off",
                               manual_confirmed=True)
        assert status == 409
        assert "仍有未恢复触发源" in payload["detail"]
        assert "hood_heat" in payload["detail"]
        assert server.state.controller.active_sources("CH2") == {
            "web:admin": 99, "hood_heat": 2}

    def test_CH3需要双通道复核(self, server, admin, lead):
        data_of(server, "POST", "/api/channels/CH3/actions", session=admin,
                action="power_cut")
        # 触发源先注销（视觉违规消失 / 人工确认现场已处置）——这是复位的**前置**
        # 条件；不注销直接复位，任何通道都只会报「仍有未恢复触发源」
        server.state.controller.note_recovered("CH3", "web:admin")
        # 只有 web 一票 → 还是不给恢复
        data_of(server, "POST", "/api/channels/CH3/review", session=lead,
                channel="CH3")
        status, payload = call(server, "POST", "/api/channels/CH3/actions",
                               session=admin, action="power_restore",
                               manual_confirmed=True)
        assert status == 409
        assert "双通道" in payload["detail"]

    def test_声光不受互锁抑制(self, server, admin):
        data_of(server, "POST", "/api/channels/CH3/actions", session=admin,
                action="power_cut")
        data = data_of(server, "POST", "/api/channels/GPIO_SIGNAL/actions",
                       session=admin, action="alarm_light_on")
        assert data["channel"] == "GPIO_SIGNAL"

    def test_未知动作被拒(self, server, admin):
        status, payload = call(server, "POST", "/api/channels/CH1/actions",
                               session=admin, action="valve_close")
        assert status == 400
        assert payload["error"] == "UnknownActionError"

    def test_失败的复位也进审计(self, server, admin):
        """被互锁拦下的复位照样留痕——被拒的那次比成功的更值得记。

        2026-12-05 契约修订：纯人工源占道时确认恢复会放行（人工源随路注销），
        所以这里补一个规则触发源制造真实的「复位被拦」。
        """
        data_of(server, "POST", "/api/channels/CH1/actions", session=admin,
                action="gas_valve_close")
        server.state.controller.note_trigger("CH1", "1", 0)
        call(server, "POST", "/api/channels/CH1/actions", session=admin,
             action="gas_valve_open", manual_confirmed=True)
        entries = server.state.audit.filter(action="channel.action")
        assert [entry.result for entry in entries] == ["ok", "blocked"]


# =========================================================== 参数与兜底
class TestParams:
    def test_改阈值留下改前改后(self, server, admin):
        before = data_of(server, "GET", "/api/params", session=admin)
        rule = next(row for row in before["rules"] if row["upper_bound"] is not None)
        data = data_of(server, "PUT", "/api/params", session=admin,
                       rules=[{"id": rule["id"], "upper_bound": 123.0}])
        key = f"{rule['id']}.upper_bound"
        assert data["changed"][key] == [rule["upper_bound"], 123.0]
        entry = server.state.audit.filter(action="param.save")[-1]
        assert entry.before[key] == rule["upper_bound"]
        assert entry.after[key] == 123.0

    def test_并发阈值保存合并而非互相覆盖(self, server, admin, monkeypatch):
        before = data_of(server, "GET", "/api/params", session=admin)
        rules = [row for row in before["rules"] if row["duration_sec"] is not None][:2]
        assert len(rules) == 2
        original = server.state.runtime.apply_config
        guard = threading.Lock()
        start = threading.Barrier(2)
        first_inside = threading.Event()
        second_inside = threading.Event()
        first_completed = threading.Event()
        entered = 0
        overlapped = False
        results = []

        def tracked(config):
            nonlocal entered, overlapped
            with guard:
                entered += 1
                call_no = entered
                if call_no >= 2 and not first_completed.is_set():
                    overlapped = True
                if call_no == 1:
                    first_inside.set()
                else:
                    second_inside.set()
            if call_no == 1:
                second_inside.wait(0.5)
            result = original(config)
            if call_no == 1:
                first_completed.set()
            return result

        monkeypatch.setattr(server.state.runtime, "apply_config", tracked)

        def save(index):
            start.wait()
            rule = rules[index]
            results.append(call(
                server, "PUT", "/api/params", session=admin,
                rules=[{"id": rule["id"], "duration_sec": rule["duration_sec"] + 11 + index}],
            ))

        threads = [threading.Thread(target=save, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        assert all(not thread.is_alive() for thread in threads)
        assert first_inside.is_set() and second_inside.is_set()
        assert not overlapped, "阈值读改写必须串行"
        assert [status for status, _ in results] == [200, 200]
        after = data_of(server, "GET", "/api/params", session=admin)
        saved = {row["id"]: row for row in after["rules"]}
        for index, rule in enumerate(rules):
            assert saved[rule["id"]]["duration_sec"] == rule["duration_sec"] + 11 + index
        assert after["version"] == before["version"] + 2
        assert len(server.state.audit.filter(action="param.save")) == 2

    def test_没变化时不写审计(self, server, admin):
        before = data_of(server, "GET", "/api/params", session=admin)
        rule = next(row for row in before["rules"] if row["upper_bound"] is not None)
        data = data_of(server, "PUT", "/api/params", session=admin,
                       rules=[{"id": rule["id"], "upper_bound": rule["upper_bound"]}])
        assert data["changed"] == {}
        assert not server.state.audit.filter(action="param.save")

    def test_非法阈值不污染配置且后续合法保存可恢复(self, server, admin):
        before = data_of(server, "GET", "/api/params", session=admin)
        rule = next(row for row in before["rules"] if row["window_sec"] is not None)
        status, _ = call(server, "PUT", "/api/params", session=admin,
                         rules=[{"id": rule["id"], "window_sec": 0}])
        assert status == 400
        after_failure = data_of(server, "GET", "/api/params", session=admin)
        assert after_failure["rules"] == before["rules"]
        assert after_failure["version"] == before["version"]
        assert not server.state.audit.filter(action="param.save")

        duration_rule = next(row for row in before["rules"] if row["duration_sec"] is not None)
        status, payload = call(
            server, "PUT", "/api/params", session=admin,
            rules=[{"id": duration_rule["id"],
                    "duration_sec": duration_rule["duration_sec"] + 1}],
        )
        assert status == 200, payload
        payload = payload["data"]
        assert payload["version"] == before["version"] + 1
        saved = {row["id"]: row for row in data_of(
            server, "GET", "/api/params", session=admin)["rules"]}
        assert saved[duration_rule["id"]]["duration_sec"] == duration_rule["duration_sec"] + 1

    def test_非法边界字符串被拒且不污染配置(self, server, admin):
        before = data_of(server, "GET", "/api/params", session=admin)
        rule = next(row for row in before["rules"] if str(row["id"]) == "14")
        status, payload = call(
            server, "PUT", "/api/params", session=admin,
            rules=[{"id": rule["id"], "lower_bound": "bad"}],
        )
        assert status == 400, payload
        assert "数值字段" in payload["detail"]
        after = data_of(server, "GET", "/api/params", session=admin)
        assert after["rules"] == before["rules"]
        assert after["version"] == before["version"]
        assert not server.state.audit.filter(action="param.save")

    def test_未知阈值id被拒(self, server, admin):
        status, payload = call(server, "PUT", "/api/params", session=admin,
                               rules=[{"id": "no-such-rule", "level": 2}])
        assert status == 400
        assert "未知阈值" in payload["detail"]

    def test_加速因子改变换算表(self, server, admin):
        data = data_of(server, "POST", "/api/params/time-scale", session=admin,
                       time_scale=60)
        assert data["time_scale"] == 60
        row = next(item for item in data["rows"] if "#3 长烧" in item["item"])
        assert row["real_sec"] == 3600.0
        assert row["effective_sec"] == pytest.approx(60.0)
        # 展示文案按「人话」给：3600 秒 = 1.0 小时，压缩后 = 1 分钟
        assert row["real_text"] == "1 小时"
        assert row["effective_text"] == "1 分钟"

    def test_加速不改阈值只改时间轴(self, server, admin):
        before = data_of(server, "GET", "/api/params", session=admin)
        data_of(server, "POST", "/api/params/time-scale", session=admin,
                time_scale=60)
        after = data_of(server, "GET", "/api/params", session=admin)
        assert before["rules"] == after["rules"], "演示加速绝不能改阈值"
        assert "没有任何一条因为演示被改小" in after["demo_map"]["hard_rule"]

    def test_演示硬规则在x1说明真实等待而非恒真(self, server, admin):
        data = data_of(server, "GET", "/api/params", session=admin)
        rule = data["demo_map"]["hard_rule"]
        # 缺陷 5e8eaa1：×1 旧文案读起来是恒真（"1 分钟在演示里等于 1 分钟"）
        assert "在演示里等于" not in rule
        assert "当前 ×1 未加速" in rule
        assert "业务 1 分钟 = 真实等待 1 分钟" in rule

    @pytest.mark.parametrize("scale", [0, 3601, 10 ** 400])
    def test_非法加速因子被拒(self, server, admin, scale):
        status, payload = call(server, "POST", "/api/params/time-scale", session=admin,
                               time_scale=scale)
        assert status == 400
        assert "1~3600" in payload["detail"]

    def test_断网后降级报告说是离线(self, server, admin):
        data = data_of(server, "POST", "/api/network", session=admin, online=False)
        assert data["online"] is False
        report = data_of(server, "GET", "/api/degrade", session=admin)
        assert report["severity"] == "offline"
        assert "本地保护仍生效" in report["headline"]

    def test_断网补传不伪装成功且带online标记(self, server, admin):
        data_of(server, "POST", "/api/network", session=admin, online=False)
        payload = server.state.flush()
        # 缺陷 5e8eaa1：offline 时 report 为 None，必须带 online=False 让前端不弹成功提示
        assert payload["online"] is False
        assert payload["replay"] is None
        assert payload["queued"] >= 0

    def test_断网期间仍然保护(self, server, admin):
        """验收项：拔网 30 秒，三条保护仍然生效。这里用一帧超限气体验证。"""
        data_of(server, "POST", "/api/network", session=admin, online=False)
        state = server.state
        for _ in range(2):
            state.tick({"t": 24.0, "h": 50.0, "gas_level": 0.9, "hood_temp": 60.0,
                        "sterilize_temp": 40.0, "fridge_temp": 4.0,
                        "freezer_temp": -18.0, "sample_temp": 3.0,
                        "sct_current": 0.5, "weight_g": 100.0,
                        "flame_a": 0.0, "flame_b": 0.0})
        overview = data_of(server, "GET", "/api/overview", session=admin)
        assert "guard:gas_surge" in overview["guards"]["tripped"]
        assert overview["counts"]["queue"] >= 1, "离线期间数据必须进本地队列"

    def test_恢复联网自动补传(self, server, admin):
        data_of(server, "POST", "/api/network", session=admin, online=False)
        state = server.state
        state.tick({"gas_level": 0.06, "t": 24.0, "h": 50.0, "hood_temp": 60.0,
                    "sterilize_temp": 40.0, "fridge_temp": 4.0,
                    "freezer_temp": -18.0, "sample_temp": 3.0,
                    "sct_current": 0.5, "weight_g": 100.0,
                    "flame_a": 0.0, "flame_b": 0.0})
        data = data_of(server, "POST", "/api/network", session=admin, online=True)
        assert data["replay"] is not None
        assert data["queued"] == 0

    def test_补传两次不重复入库(self, server, admin):
        """同一批数据补传两遍，服务端行数不变（唯一键 `(device_id, seq)`）。"""
        data_of(server, "POST", "/api/network", session=admin, online=False)
        server.state.tick({"gas_level": 0.06})
        server.state.tick({"gas_level": 0.07})
        # 离线时 `flush()` 是空操作（不碰网络），所以要先恢复联网
        first = data_of(server, "POST", "/api/network", session=admin, online=True)
        assert first["replay"]["accepted"] >= 2
        assert first["queued"] == 0
        snapshot = data_of(server, "POST", "/api/admin/flush", session=admin)
        assert snapshot["queued"] == 0
        # 再补传一次：队列已空，服务端行数不能涨（唯一键去重）
        second = data_of(server, "POST", "/api/admin/flush", session=admin)
        assert second["store_rows"] == snapshot["store_rows"]


# =========================================================== 档位人工接管
class TestProfileSet:
    """POST /api/profile：dry_run 预检 / 真切换 / auto 交还 / 权限与审计。

    切档是「一键改变整个厨房的安全策略」的动作，这里的每条用例都对应
    前端的一道保险：预检无副作用、切换当场重判、交还可恢复、谁切的留痕。
    """

    def _frame(self, **overrides):
        frame = {"gas_level": 0.06, "t": 24.0, "h": 50.0, "hood_temp": 60.0,
                 "sterilize_temp": 40.0, "fridge_temp": 4.0,
                 "freezer_temp": -18.0, "sample_temp": 3.0,
                 "sct_current": 0.5, "weight_g": 100.0,
                 "flame_a": 0.0, "flame_b": 0.0}
        frame.update(overrides)
        return frame

    def test_未登录拒绝(self, server):
        status, payload = call(server, "POST", "/api/profile", profile="closed")
        assert status == 401

    def test_无参数写权限拒绝(self, server):
        # chef01 只有 ai.read/order.write/state.read：不能动全局档位
        chef = login(server, "chef01")
        status, payload = call(server, "POST", "/api/profile", session=chef,
                               profile="closed")
        assert status == 403

    def test_未知档位被拒且不改现状(self, server, admin):
        before = data_of(server, "GET", "/api/params", session=admin)
        status, payload = call(server, "POST", "/api/profile", session=admin,
                               profile="party")
        assert status == 400
        assert "未知档位" in payload["detail"]
        after = data_of(server, "GET", "/api/params", session=admin)
        assert after["profile"] == before["profile"]
        assert after["manual_profile"] is None

    def test_预检无副作用且能报出立即越界(self, server, admin):
        state = server.state
        # 罩温 292：超收档上限（200）但未超营业上限（280）
        state.tick(self._frame(hood_temp=292.0))
        before = data_of(server, "GET", "/api/params", session=admin)
        data = data_of(server, "POST", "/api/profile", session=admin,
                       profile="closed", dry_run=True)
        assert data["dry_run"] is True
        assert data["resolved_profile"] == "closed"
        fired = {row["metric"] for row in data["would_fire"]}
        assert "hood_temp" in fired
        hood = next(row for row in data["would_fire"] if row["metric"] == "hood_temp")
        assert hood["value"] == 292.0
        assert hood["upper_bound"] == 200.0
        # 预检绝不能动档位：dry_run 之后再查，档位与接管状态原样
        after = data_of(server, "GET", "/api/params", session=admin)
        assert after["profile"] == before["profile"]
        assert after["manual_profile"] is None
        assert not server.state.audit.filter(action="profile.set")

    def test_预检no_data如实交代(self, server, admin):
        # 不喂 flame_b：目标档位涉及但探头没数据的指标要列出来，
        # 不许把「没数据」伪装成「没风险」
        frame = self._frame()
        del frame["flame_b"]
        server.state.tick(frame)
        data = data_of(server, "POST", "/api/profile", session=admin,
                       profile="closed", dry_run=True)
        assert "flame_b" in data["no_data"]
        assert "hood_temp" not in data["no_data"]

    def test_真切换立即生效并重判联动(self, server, admin):
        state = server.state
        params_before = data_of(server, "GET", "/api/params", session=admin)
        ticks_before = state.ticks
        state.tick(self._frame(hood_temp=205.0))  # 营业档上限 280：不触发
        data = data_of(server, "POST", "/api/profile", session=admin,
                       profile="closed")
        assert data["dry_run"] is False
        assert data["profile"] == "closed"
        assert data["previous"] == params_before["profile"]
        assert data["manual"] is True
        # 切档当场重判了一帧（与采样线程的下一帧同语义）
        assert state.ticks == ticks_before + 2
        assert isinstance(data["fired"], list)
        assert isinstance(data["actions"], list)
        # 下一帧 tick 不许把手动档冲回排班档——接管必须持续
        state.tick(self._frame())
        assert state.runtime.engine.profile == "closed"
        assert state.runtime.manual_profile == "closed"
        # 审计 + 事件流留痕
        entry = server.state.audit.filter(action="profile.set")[-1]
        assert entry.target == "closed"
        assert entry.after["profile"] == "closed"
        kinds = [row["kind"] for row in state.events(limit=50)]
        assert "profile" in kinds

    def test_切到收紧档后新判据当场出结论(self, server, admin):
        """runtime 级：罩温 205 在营业档（280）安全，切到收档（200）就该报。

        显式推进墙钟绕过 3 秒默认持续时长——真实现场每秒一帧，切档后
        3 秒内新判据就会出结论；测试里把两帧的墙钟拉开 10 秒是同一件事。

        先显式钉到营业档：冷启动档位随真实墙钟变（2026-12-04 实测清晨/深夜
        冷启动即 closed，205 在第一帧就开始计时、第二帧 fire 并闩锁，断言的
        第三帧反而为空——按时间开关的测试等于批量 flaky）。钉死初始档后
        「营业→收档切换才出结论」的语义才与运行时刻无关。
        """
        state = server.state
        state.runtime.set_profile_manual("business")
        base_now = state.monotonic()
        base_wall = state.wall_epoch()
        state.offline.tick(self._frame(hood_temp=205.0),
                           now=base_now, wall_epoch=base_wall)
        # 直调 runtime 接管，避免中间夹一帧演示帧打乱去抖计时
        server.state.runtime.set_profile_manual("closed")
        # 第一帧开始计时，第二帧过了持续时长才确认——现场 3 秒即出结论
        state.offline.tick(self._frame(hood_temp=205.0),
                           now=base_now + 10, wall_epoch=base_wall + 10)
        step = state.offline.tick(self._frame(hood_temp=205.0),
                                  now=base_now + 20, wall_epoch=base_wall + 20)
        hood = [v for v in step.verdicts if v.metric == "hood_temp"]
        assert hood and hood[0].event == "fired"
        assert "fan_on" in step.actions
        # 收档档触发清理工单（kitchen_rules.json closed 档配置）
        assert any(v.metric == "hood_temp" and v.ticket == "cleanup"
                   for v in step.verdicts)

    def test_auto交还排班且manual清空(self, server, admin):
        data_of(server, "POST", "/api/profile", session=admin, profile="closed")
        data = data_of(server, "POST", "/api/profile", session=admin,
                       profile="auto")
        assert data["manual"] is False
        assert data["profile"] == data["schedule_profile"]
        params = data_of(server, "GET", "/api/params", session=admin)
        assert params["manual_profile"] is None
        assert params["profile"] == params["schedule_profile"]

    def test_重复切同档幂等(self, server, admin):
        first = data_of(server, "POST", "/api/profile", session=admin,
                        profile="prep")
        second = data_of(server, "POST", "/api/profile", session=admin,
                         profile="prep")
        assert first["profile"] == second["profile"] == "prep"
        assert len(server.state.audit.filter(action="profile.set")) >= 2

    def test_配置热更新保留人工接管(self, server, admin):
        data_of(server, "POST", "/api/profile", session=admin, profile="closed")
        # 参数保存触发 apply_config：接管状态不许被配置下发冲掉
        before = data_of(server, "GET", "/api/params", session=admin)
        rule = next(row for row in before["rules"]
                    if row["profile"] == "closed" and row["upper_bound"] is not None)
        data_of(server, "PUT", "/api/params", session=admin,
                rules=[{"id": rule["id"], "upper_bound": rule["upper_bound"]}])
        params = data_of(server, "GET", "/api/params", session=admin)
        assert params["manual_profile"] == "closed"
        assert params["profile"] == "closed"

    def test_接管中排班档位仍可观测(self, server, admin):
        """接管后 schedule_profile 继续报「排班本该在哪档」，交接看板用。"""
        data_of(server, "POST", "/api/profile", session=admin, profile="closed")
        params = data_of(server, "GET", "/api/params", session=admin)
        assert params["profile"] == "closed"
        assert params["schedule_profile"] in ("business", "prep", "closed")
        runtime = server.state.runtime.snapshot()
        assert runtime["manual_profile"] == "closed"
        assert runtime["schedule_profile"] == params["schedule_profile"]


# =========================================================== 演示与审计
class TestDemoAndAudit:
    def test_造演示订单跳过沽清(self, server, admin):
        data = data_of(server, "POST", "/api/demo/orders", session=admin)
        assert data["created"] >= 1
        assert isinstance(data["skipped"], list)

    def test_生产模式管理员也不能写演示数据(self, tmp_path):
        production = make_server(tmp_path, state=make_state(tmp_path, demo_enabled=False))
        admin = login(production, "admin")
        for path, body in (("/api/demo/orders", {}), ("/api/demo/inject", {"metrics": {"gas_level": 0.9}})):
            status, payload = call(production, "POST", path, session=admin, **body)
            assert status == 403
            assert "演示写入已关闭" in payload["detail"]
        status, payload = call(production, "POST", "/api/params/time-scale",
                               session=admin, time_scale=60)
        assert status == 403
        assert "演示加速已关闭" in payload["detail"]

    def test_信号注入产出告警(self, server, admin):
        data = data_of(server, "POST", "/api/demo/inject", session=admin,
                       metrics={"gas_level": 0.95, "t": 24.0, "h": 50.0,
                                "hood_temp": 60.0, "sterilize_temp": 40.0,
                                "fridge_temp": 4.0, "freezer_temp": -18.0,
                                "sample_temp": 3.0, "sct_current": 0.5,
                                "weight_g": 100.0, "flame_a": 0.0,
                                "flame_b": 0.0})
        assert data["injected"]["gas_level"] == 0.95
        # 注入也要留痕，否则事后分不清「真报警」还是「演出来的」
        assert server.state.audit.filter(action="demo.inject")

    def test_刷卡被拒也记录(self, server, admin):
        data = data_of(server, "POST", "/api/admission/scan", session=admin,
                       card_uid="不存在的卡")
        assert data["ok"] is False
        entry = server.state.audit.filter(action="admission.scan")[-1]
        assert entry.result == "denied"

    def test_审计条目可筛选(self, server, admin):
        data_of(server, "POST", "/api/demo/orders", session=admin)
        data = data_of(server, "GET", "/api/audit?action=demo.seed_orders",
                       session=admin)
        assert data["returned"] >= 1
        assert all(row["action"] == "demo.seed_orders" for row in data["entries"])

    def test_事件流有增量序号(self, server, admin):
        state = server.state
        state.tick()
        first = state.event_seq
        state.tick()
        rows = state.events(since=first - 1)
        assert rows
        assert all(row["seq"] > first - 1 for row in rows)
        assert rows[-1]["seq"] == state.event_seq



class TestRecipeVersionValidation:
    def test_空配料名不能保存为新版本(self, server, admin):
        status, payload = call(server, "POST", "/api/recipes/3/versions",
                               session=admin,
                               items=[{"ingredient": "  ", "weight_g": 100}],
                               steps=[])
        assert status == 400
        assert "缺名称" in payload.get("detail", "")

    def test_零克重不能保存为新版本(self, server, admin):
        status, payload = call(server, "POST", "/api/recipes/3/versions",
                               session=admin,
                               items=[{"ingredient": "土豆", "weight_g": 0}],
                               steps=[])
        assert status == 400
        assert "克重必须大于 0" in payload.get("detail", "")
