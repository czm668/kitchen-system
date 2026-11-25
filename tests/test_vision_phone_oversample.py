# -*- coding: utf-8 -*-
"""phone 过采样与 v4 判据工具的纯函数单测（不需要 torch/ultralytics）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from kitchen.vision.models import CLASSES                            # noqa: E402
from vision_phone_oversample import (                                 # noqa: E402
    find_phone_images, plan_oversample, parse_label_lines, PHONE_ID,
)
from vision_phone_finetune import (                                   # noqa: E402
    CRITERIA, judge, orig4_mean, ap50_array, ORIG4,
)


class TestLabelParsing:
    def test_yolo_5字段_cls在首位(self):
        rows = parse_label_lines("1 0.5 0.5 0.2 0.2\n5 0.3 0.3 0.05 0.1")
        assert rows == [[1.0, 0.5, 0.5, 0.2, 0.2], [5.0, 0.3, 0.3, 0.05, 0.1]]

    def test_忽略空行注释与坏行(self):
        text = "\n# comment\n1 0.5 0.5 0.2 0.2\nbad line\n2 0.1 0.1 0.2 0.2 extra\n"
        rows = parse_label_lines(text)
        assert len(rows) == 2
        assert rows[1][0] == 2.0

    def test_phone_id来自CLASSES不是魔数(self):
        assert PHONE_ID == CLASSES.index("phone") == 5


class TestFindPhone:
    def test_只统计含phone的图(self, tmp_path):
        lab = tmp_path / "labels"
        lab.mkdir()
        (lab / "a.txt").write_text("1 0.5 0.5 0.2 0.2\n5 0.3 0.3 0.1 0.1\n5 0.7 0.7 0.1 0.1")
        (lab / "b.txt").write_text("1 0.5 0.5 0.2 0.2")
        (lab / "c.txt").write_text("5 0.4 0.4 0.1 0.1")
        got = find_phone_images(lab)
        assert got == {"a": 2, "c": 1}

    def test_目录不存在返回空(self, tmp_path):
        assert find_phone_images(tmp_path / "nope") == {}


class TestOversamplePlan:
    def test_倍数与副本数(self):
        phone = {"a": 1, "b": 2, "c": 1}
        plan = plan_oversample(phone, 10)
        # times=10 → 每张复制 9 份 → 3*9=27
        assert len(plan) == 27
        assert sum(1 for p in plan if p[1] == "b") == 9
        assert {"pos1_a", "pos9_c"} <= {p[0] for p in plan}

    def test_副本携带源框数(self):
        plan = plan_oversample({"a": 3}, 4)
        assert all(p[2] == 3 for p in plan)
        assert {p[0] for p in plan} == {"pos1_a", "pos2_a", "pos3_a"}

    @pytest.mark.parametrize("bad", [0, 1, -2])
    def test_非法倍数被拒(self, bad):
        with pytest.raises(ValueError):
            plan_oversample({"a": 1}, bad)


class TestJudge:
    def _ap(self, phone, uniform=0.70, orig4=0.92):
        ap = [orig4] * len(CLASSES)
        ap[CLASSES.index("uniform")] = uniform
        ap[CLASSES.index("phone")] = phone
        return ap

    def test_三项全过才PASS(self):
        assert judge(self._ap(0.35))["verdict"] == "PASS"

    def test_phone不达标FAIL(self):
        v = judge(self._ap(0.01))
        assert v["verdict"] == "FAIL"
        assert v["criteria"]["c3_phone_ge_0.30"]["pass"] is False
        assert "留档" in v["action"]

    def test_uniform不达标FAIL(self):
        v = judge(self._ap(0.35, uniform=0.50))
        assert v["verdict"] == "FAIL"
        assert v["criteria"]["c2_uniform_ge_0.60"]["pass"] is False

    def test_原4类回退FAIL(self):
        v = judge(self._ap(0.35, orig4=0.85))
        assert v["verdict"] == "FAIL"
        assert v["criteria"]["c1_orig4_ge_0.90"]["pass"] is False

    def test_判据阈值冻结为预声明值(self):
        assert CRITERIA == {
            "c1_orig4_mean_ap50_ge": 0.90,
            "c2_uniform_ap50_ge": 0.60,
            "c3_phone_ap50_ge": 0.30,
        }

    def test_orig4排除uniform与phone(self):
        assert set(ORIG4) == {0, 1, 2, 4}   # person/hat/mask/cigarette
        assert orig4_mean(self._ap(0.01, orig4=0.9)) == pytest.approx(0.9)


class TestAp50Array:
    class _Box:
        def __init__(self, vals):
            self.ap50 = vals

    class _Result:
        def __init__(self, vals):
            self.box = TestAp50Array._Box(vals)

    def test_从tensor或list读取(self):
        assert ap50_array(self._Result([0.1, 0.2])) == [0.1, 0.2]

    def test_用类模拟tolist(self):
        class FakeList(list):
            def tolist(self):
                return list(self)
        assert ap50_array(self._Result(FakeList([0.3, 0.4]))) == [0.3, 0.4]
