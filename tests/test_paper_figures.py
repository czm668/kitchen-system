# -*- coding: utf-8 -*-
"""A14：论文图表生成器的解析层回归（纯函数，不加载模型、不画图）。

数据源（runs/ var/ BOM）都真实存在时才跑；换机器缺数据时跳过，
避免把「素材库未同步」误报成代码回归。
"""
from __future__ import annotations

import functools
import hashlib
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


class _LazyPaperFigures:
    """用例级才导入 `tools.paper_figures`。

    原先模块级 `pytest.importorskip("matplotlib")` 会让**整文件在收集期跳过**：
    缺 matplotlib 的解释器少收集 26 例，`consistency_check` 的 pytest 数字随
    解释器漂移。改成惰性导入后，每个用例都能被收集，运行时才按需跳过——
    收集数只取决于代码，不取决于可选依赖。
    """

    # 无实例 `__dict__`：否则 monkeypatch 会按「实例字典」记录旧值，undo 时
    # 试图 delattr 代理对象。没有实例字典，monkeypatch 才会走 getattr 分支，
    # 把旧值记录成真实模块里的值。
    __slots__ = ()

    _module = None

    @classmethod
    def _real(cls):
        pytest.importorskip(
            "matplotlib",
            reason="matplotlib 未安装（论文图可选依赖），跳过论文图回归",
        )
        if cls._module is None:
            cls._module = importlib.import_module("tools.paper_figures")
        return cls._module

    def __getattr__(self, name):
        # pytest 收集期会对模块里的每个对象探 `__test__` 等 dunder；这里必须
        # 直接抛 AttributeError，不能触发惰性导入——否则缺 matplotlib 时
        # importorskip 在收集阶段就把整文件跳过，收集数又漂了。
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return getattr(type(self)._real(), name)

    def __setattr__(self, name, value):
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            setattr(type(self)._real(), name, value)


pf = _LazyPaperFigures()


def requires_data(func):
    """数据源缺失时**运行时**跳过（收集期不跳过，保持收集数稳定）。"""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        module = _LazyPaperFigures._real()
        if not all(p.exists() for p in (module.RESULTS_CSV, module.TRAIN_LOG,
                                        module.BOM_XLSX, module.EXPERIMENT_MD)):
            pytest.skip("训练/实验/BOM 素材不在本机")
        return func(*args, **kwargs)

    return wrapper


@pytest.mark.parametrize("binding", [
    r"model=D:\runs\vision\kitchen-v4.pt",
    'model="D:/runs/vision/kitchen-v4.pt"',
    "model: 'runs/vision/kitchen-v4.pt'",
])
def test_训练日志模型路径提取完整标识(monkeypatch, tmp_path, binding):
    log_path = tmp_path / "train.log"
    log_path.write_text(
        binding + "\n"
        "all 100 200 0.90 0.80 0.85 0.60\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pf, "TRAIN_LOG", log_path)
    parsed = pf.parse_train_log()
    assert parsed["model"] == "kitchen-v4"


@requires_data
def test_训练曲线读到完整_clean_v4_30_epochs():
    rows = pf.parse_results()
    assert len(rows) == 30
    assert rows[-1]["epoch"] == 30
    assert 0.0 <= rows[-1]["metrics/mAP50(B)"] <= 1.0
    assert 0.0 <= rows[-1]["metrics/mAP50-95(B)"] <= 1.0


def test_活性manifest固定_clean_val与已发布权重():
    assert pf.ACTIVE["model"] in {"kitchen-v4", "kitchen-v1"}
    assert pf.WEIGHTS == pf.ACTIVE["weights_path"]
    assert pf.ACTIVE["val_path"] == ROOT / "fixtures" / "vision_dataset_clean.yaml"
    assert pf.ACTIVE["imgsz"] == 416
    assert pf.ACTIVE["seed"] == 2026


@requires_data
def test_分项AP50_只取活性manifest且缺类不补零():
    log = pf.parse_train_log()
    cls = log["classes"]
    assert cls["all"]["mAP50"] == pf.ACTIVE["expected_mAP50"]
    assert cls["all"]["mAP50_95"] == pf.ACTIVE["expected_mAP50_95"]
    for name, expected in pf.ACTIVE["expected_per_class_AP50"].items():
        assert cls[name]["mAP50"] == expected
        if expected is None:
            assert cls[name]["mAP50_95"] is None
    assert log["speed_ms"]["inference"] > 0
    assert log["per_class_source"] == "active_vision_model.json"


@requires_data
def test_回退指标不混用失败训练日志且缺类保持null(monkeypatch):
    active = dict(pf.ACTIVE)
    active["model"] = "kitchen-v1"
    active["expected_mAP50"] = 0.61
    active["expected_mAP50_95"] = 0.42
    active["expected_per_class_AP50"] = dict(pf.ACTIVE["expected_per_class_AP50"])
    active["expected_per_class_AP50"].update({"uniform": None, "phone": None})
    monkeypatch.setattr(pf, "ACTIVE", active)
    classes = pf.parse_train_log()["classes"]
    assert classes["all"]["mAP50"] == 0.61
    assert classes["all"]["mAP50_95"] == 0.42
    assert classes["uniform"]["mAP50"] is None
    assert classes["phone"]["mAP50"] is None


@requires_data
def test_pending活性指标不崩溃且check保持只读(monkeypatch, tmp_path):
    active = dict(pf.ACTIVE)
    active["model"] = "kitchen-v1"
    active["expected_mAP50"] = None
    active["expected_mAP50_95"] = None
    active["expected_per_class_AP50"] = {name: None for name in active["class_names"]}
    monkeypatch.setattr(pf, "ACTIVE", active)
    classes = pf.parse_train_log()["classes"]
    assert classes["all"]["mAP50"] is None
    assert classes["all"]["mAP50_95"] is None
    assert all(row["mAP50"] is None and row["mAP50_95"] is None
               for row in classes.values())
    assert pf.main(["--check", "--out", str(tmp_path)]) == 0
    assert not list(tmp_path.iterdir())


@requires_data
def test_pending指标跳过AP图并清理旧图(monkeypatch, tmp_path):
    active = dict(pf.ACTIVE)
    active["model"] = "kitchen-v1"
    active["expected_mAP50"] = None
    active["expected_mAP50_95"] = None
    active["expected_per_class_AP50"] = {name: None for name in active["class_names"]}
    monkeypatch.setattr(pf, "ACTIVE", active)
    stale = tmp_path / "02_分项AP.png"
    stale.write_bytes(b"stale")
    marker = tmp_path / "figures_manifest.json"
    original_replace = pf.os.replace
    observed_marker = False

    def check_marker_order(source, destination):
        nonlocal observed_marker
        if Path(destination) == marker:
            assert not stale.exists()
            observed_marker = True
        return original_replace(source, destination)

    monkeypatch.setattr(pf.os, "replace", check_marker_order)
    assert pf.main(["--out", str(tmp_path), "--dpi", "40"]) == 0
    assert observed_marker
    assert not stale.exists()
    manifest = json.loads(marker.read_text(encoding="utf-8"))
    assert any("02_分项AP.png" in row for row in manifest["skipped_figures"])
    assert "02_分项AP.png" not in manifest["figures"]


@requires_data
def test_出图失败不留下半套新图(monkeypatch, tmp_path):
    old = tmp_path / "01_训练曲线.png"
    old.write_bytes(b"keep-old")

    def fail_cost(bom, out, dpi):
        raise RuntimeError("成本图失败")

    monkeypatch.setattr(pf, "fig_cost", fail_cost)
    with pytest.raises(RuntimeError, match="成本图失败"):
        pf.main(["--out", str(tmp_path), "--dpi", "40"])
    assert old.read_bytes() == b"keep-old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["01_训练曲线.png"]


@requires_data
def test_落盘失败回滚已替换图与旧manifest(monkeypatch, tmp_path):
    old = tmp_path / "01_训练曲线.png"
    old_manifest = tmp_path / "figures_manifest.json"
    old.write_bytes(b"keep-old-figure")
    old_manifest.write_bytes(b"keep-old-manifest")
    original_replace = pf.os.replace
    failed = False

    def fail_latency_once(source, destination):
        nonlocal failed
        if Path(destination) == tmp_path / "04_推理延迟.png" and not failed:
            failed = True
            raise OSError("延迟图落盘失败")
        return original_replace(source, destination)

    monkeypatch.setattr(pf.os, "replace", fail_latency_once)
    with pytest.raises(OSError, match="延迟图落盘失败"):
        pf.main(["--out", str(tmp_path), "--dpi", "40"])
    assert failed
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {
        "01_训练曲线.png": b"keep-old-figure",
        "figures_manifest.json": b"keep-old-manifest",
    }


@requires_data
def test_回滚失败保留可人工恢复备份(monkeypatch, tmp_path):
    training = tmp_path / "01_训练曲线.png"
    latency = tmp_path / "04_推理延迟.png"
    marker = tmp_path / "figures_manifest.json"
    training.write_bytes(b"old-training")
    latency.write_bytes(b"old-latency")
    marker.write_bytes(b"old-manifest")
    original_replace = pf.os.replace
    install_failed = False
    rollback_failed = False

    def fail_install_then_rollback(source, destination):
        nonlocal install_failed, rollback_failed
        source = Path(source)
        destination = Path(destination)
        if destination == latency and not install_failed:
            install_failed = True
            raise OSError("延迟图落盘失败")
        if (install_failed and destination == training and source.suffix == ".bak"
                and not rollback_failed):
            rollback_failed = True
            raise OSError("训练图回滚失败")
        return original_replace(source, destination)

    monkeypatch.setattr(pf.os, "replace", fail_install_then_rollback)
    with pytest.raises(RuntimeError, match="回滚失败.*备份保留于") as caught:
        pf.main(["--out", str(tmp_path), "--dpi", "40"])
    assert install_failed and rollback_failed
    assert training.read_bytes() != b"old-training"
    assert latency.read_bytes() == b"old-latency"
    assert marker.read_bytes() == b"old-manifest"
    recovery = next(path for path in tmp_path.glob(".paper-figures-recovery-*")
                    if path.is_dir())
    assert {path.name: path.read_bytes() for path in recovery.iterdir()} == {
        "01_训练曲线.png": b"old-training",
        "04_推理延迟.png": b"old-latency",
        "figures_manifest.json": b"old-manifest",
    }
    assert str(recovery) in str(caught.value)


@requires_data
def test_跳过图删除失败回滚且不更新manifest(monkeypatch, tmp_path):
    old = tmp_path / "01_训练曲线.png"
    old_manifest = tmp_path / "figures_manifest.json"
    stale = tmp_path / "02_分项AP.png"
    old.write_bytes(b"keep-old-figure")
    old_manifest.write_bytes(b"keep-old-manifest")
    stale.write_bytes(b"keep-stale")
    active = dict(pf.ACTIVE)
    active["expected_per_class_AP50"] = {
        name: None for name in active["class_names"]
    }
    monkeypatch.setattr(pf, "ACTIVE", active)
    original_unlink = pf.Path.unlink
    failed = False

    def fail_stale_once(path, *args, **kwargs):
        nonlocal failed
        if path == stale and not failed:
            failed = True
            raise OSError("旧 AP 图删除失败")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(pf.Path, "unlink", fail_stale_once)
    with pytest.raises(OSError, match="旧 AP 图删除失败"):
        pf.main(["--out", str(tmp_path), "--dpi", "40"])
    assert failed
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {
        "01_训练曲线.png": b"keep-old-figure",
        "figures_manifest.json": b"keep-old-manifest",
        "02_分项AP.png": b"keep-stale",
    }


@requires_data
def test_BOM_按类别汇总且如实保留合计差异():
    bom = pf.parse_bom()
    assert "传感" in bom and bom["传感"] == 92.0
    assert abs(sum(bom.values()) - 255.7) < 1e-6  # 与 BOM「合计 257.7」差 2 元，图中已标注待核对


@requires_data
def test_对比实验解析出四组延迟():
    exp = pf.parse_experiment()
    values = dict(exp["scenarios"])
    assert values["明火离人"] == 12.0
    assert values["冷链超限"] == 3.0
    assert values["燃气泄漏"] == 0.0 and values["排烟超温"] == 0.0
    assert exp["false_alarm_per_hour"] == 0.0


@requires_data
def test_未提供PR图时明确拒绝伪造(tmp_path: Path):
    if pf.PR_PNG is not None:
        pytest.skip("当前活性 manifest 提供了 PR 图")
    with pytest.raises(FileNotFoundError, match="不能伪造"):
        pf.fig_pr(tmp_path, 50)


@requires_data
def test_check_模式只读不写(tmp_path: Path):
    assert pf.main(["--check", "--out", str(tmp_path)]) == 0
    assert not list(tmp_path.iterdir())


def test_缺少同模型测速时明确缺失且不借用失败v4速度(monkeypatch, tmp_path):
    active = dict(pf.ACTIVE)
    active["model"] = "kitchen-v1"
    active["weights_sha256"] = "a" * 64
    monkeypatch.setattr(pf, "ACTIVE", active)
    failed_v4_log = {
        "speed_ms": {"preprocess": 0.1, "inference": 1.7,
                     "loss": 0.0, "postprocess": 0.8},
        "equipment": "failed v4",
    }

    lat = pf.load_latency(tmp_path, failed_v4_log)

    assert lat["mode"] == "missing"
    assert "缺少当前活性模型实测数据" in lat["note"]
    assert "speed_ms" not in lat and "samples_ms" not in lat


def test_延迟样本模型与哈希匹配时复用(monkeypatch, tmp_path):
    active = dict(pf.ACTIVE)
    active["model"] = "kitchen-v1"
    active["weights_sha256"] = "a" * 64
    monkeypatch.setattr(pf, "ACTIVE", active)
    record = {
        "mode": "measured",
        "model": "kitchen-v1",
        "weights_sha256": "a" * 64,
        "count": 2,
        "samples_ms": [1.25, 1.75],
    }
    (tmp_path / "latency_samples.json").write_text(
        json.dumps(record), encoding="utf-8")

    assert pf.load_latency(tmp_path, {}) == record


def test_延迟样本哈希不符时忽略并明确缺失(monkeypatch, tmp_path):
    active = dict(pf.ACTIVE)
    active["model"] = "kitchen-v1"
    active["weights_sha256"] = "a" * 64
    monkeypatch.setattr(pf, "ACTIVE", active)
    record = {
        "mode": "measured",
        "model": "kitchen-v1",
        "weights_sha256": "b" * 64,
        "count": 1,
        "samples_ms": [9.99],
    }
    (tmp_path / "latency_samples.json").write_text(
        json.dumps(record), encoding="utf-8")

    lat = pf.load_latency(tmp_path, {})

    assert lat["mode"] == "missing"
    assert "不匹配" in lat["reason"]
    assert "samples_ms" not in lat and "speed_ms" not in lat


def test_延迟样本模型不符时忽略并明确缺失(monkeypatch, tmp_path):
    active = dict(pf.ACTIVE)
    active["model"] = "kitchen-v1"
    active["weights_sha256"] = "a" * 64
    monkeypatch.setattr(pf, "ACTIVE", active)
    record = {
        "mode": "measured",
        "model": "kitchen-v4",
        "weights_sha256": "a" * 64,
        "count": 1,
        "samples_ms": [9.99],
    }
    (tmp_path / "latency_samples.json").write_text(
        json.dumps(record), encoding="utf-8")

    lat = pf.load_latency(tmp_path, {})

    assert lat["mode"] == "missing"
    assert "不匹配" in lat["reason"]
    assert "samples_ms" not in lat


def test_训练日志显式绑定同模型时才可作测速参考(monkeypatch, tmp_path):
    active = dict(pf.ACTIVE)
    active["model"] = "kitchen-v1"
    active["weights_sha256"] = "a" * 64
    monkeypatch.setattr(pf, "ACTIVE", active)
    log = {
        "model": "kitchen-v1",
        "weights_sha256": "a" * 64,
        "speed_ms": {"preprocess": 0.1, "inference": 1.7,
                     "loss": 0.0, "postprocess": 0.8},
        "equipment": "same model",
    }

    lat = pf.load_latency(tmp_path, log)

    assert lat["mode"] == "reference"
    assert lat["speed_ms"] == log["speed_ms"]
    assert lat["model"] == "kitchen-v1"
    assert lat["weights_sha256"] == "a" * 64


def test_缺失延迟图只写缺失提示不画数值(monkeypatch, tmp_path):
    lat = {
        "mode": "missing",
        "note": "缺少当前活性模型实测数据",
        "reason": "训练日志未明确绑定当前活性 model 与 weights_sha256",
    }
    captured = []
    original_close = pf.plt.close

    def capture_close(fig):
        captured.append(fig)
        original_close(fig)

    monkeypatch.setattr(pf.plt, "close", capture_close)
    assert pf.fig_latency(lat, tmp_path, 40) == "04_推理延迟.png"
    fig = captured[0]
    ax = fig.axes[0]
    texts = [ax.get_title(), *(text.get_text() for text in ax.texts)]
    assert any("缺少当前活性模型实测数据" in text for text in texts)
    assert not ax.patches and not ax.lines


def test_bench延迟样本写入活性模型与权重哈希(monkeypatch, tmp_path):
    active = dict(pf.ACTIVE)
    active["model"] = "kitchen-v1"
    active["weights_path"] = tmp_path / "kitchen.pt"
    active["weights_sha256"] = hashlib.sha256(b"fake weights").hexdigest()
    active["val_images"] = tmp_path / "val"
    active["imgsz"] = 416
    active["weights_path"].write_bytes(b"fake weights")
    active["val_images"].mkdir()
    (active["val_images"] / "frame.jpg").write_bytes(b"fake image")
    monkeypatch.setattr(pf, "ACTIVE", active)
    monkeypatch.setattr(pf, "WEIGHTS", active["weights_path"])
    monkeypatch.setattr(pf, "VAL_IMAGES", active["val_images"])

    loaded = []

    class FakeYOLO:
        def __init__(self, path):
            loaded.append(Path(path).read_bytes())

        def predict(self, path, **kwargs):
            return []

    fake_torch = SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: False))
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=FakeYOLO))
    monkeypatch.setattr(pf.time, "perf_counter", iter([1.0, 1.002]).__next__)

    record = pf.bench_latency(1, tmp_path / "out")
    saved = json.loads((tmp_path / "out" / "latency_samples.json").read_text(
        encoding="utf-8"))

    assert record == saved
    assert loaded == [b"fake weights"]
    assert saved["model"] == "kitchen-v1"
    assert saved["weights_sha256"] == active["weights_sha256"]
    assert saved["samples_ms"] == [2.0]


def test_bench拒绝与活性哈希不符的权重(monkeypatch, tmp_path):
    active = dict(pf.ACTIVE)
    active["weights_path"] = tmp_path / "kitchen.pt"
    active["weights_sha256"] = "a" * 64
    active["val_images"] = tmp_path / "val"
    active["weights_path"].write_bytes(b"tampered")
    active["val_images"].mkdir()
    (active["val_images"] / "frame.jpg").write_bytes(b"fake image")
    monkeypatch.setattr(pf, "ACTIVE", active)
    monkeypatch.setattr(pf, "WEIGHTS", active["weights_path"])
    monkeypatch.setattr(pf, "VAL_IMAGES", active["val_images"])
    called = []
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: False)))
    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(
        YOLO=lambda path: called.append(path)))

    with pytest.raises(ValueError, match="哈希已漂移"):
        pf.bench_latency(1, tmp_path / "out")
    assert called == []
    assert not (tmp_path / "out" / "latency_samples.json").exists()


@requires_data
def test_实测样本清单可复现():
    path = pf.DEFAULT_OUT / "latency_samples.json"
    if not path.exists():
        pytest.skip("尚未执行 --bench")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mode"] == "measured"
    assert data["model"] == pf.ACTIVE["model"]
    assert data["weights_sha256"].lower() == pf.ACTIVE["weights_sha256"].lower()
    assert len(data["samples_ms"]) == data["count"] >= 1
    assert all(v > 0 for v in data["samples_ms"])
