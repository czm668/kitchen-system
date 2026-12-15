# -*- coding: utf-8 -*-
"""phone 过采样与 v4 判据工具的纯函数单测（不需要 torch/ultralytics）。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

def _junction_fallback(link: Path, target: Path) -> bool:
    """Windows 无 symlink 特权时改用目录联接点构造等价链接。"""
    if os.name != "nt":
        return False
    link.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    return result.returncode == 0


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from kitchen.vision.models import CLASSES                            # noqa: E402
import vision_phone_oversample as vpo                                 # noqa: E402
import vision_phone_oversample_verify as vpov                         # noqa: E402
import vision_phone_finetune as vpf                                   # noqa: E402
from vision_phone_oversample import (                                 # noqa: E402
    find_phone_images, plan_oversample, parse_label_lines, PHONE_ID,
)
from vision_phone_finetune import (                                   # noqa: E402
    CRITERIA, judge, orig4_mean, ap50_array, ORIG4, validate_training_data,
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


def _patch_oversample_paths(monkeypatch, root: Path) -> None:
    monkeypatch.setattr(vpo, "ROOT", root)
    monkeypatch.setattr(vpo, "SRC", root / "datasets" / "vision")
    monkeypatch.setattr(vpo, "DST", root / "datasets" / "vpo")
    monkeypatch.setattr(vpo, "STAGE", root / "var" / "phone_oversample")
    monkeypatch.setattr(vpo, "HOLD", root / "var" / "phone_oversample" / "HOLD")
    monkeypatch.setattr(vpo, "AUDIT", root / "var" / "phone_oversample" / "audit.json")
    monkeypatch.setattr(vpo, "NEW_YAML", root / "fixtures" / "vision_dataset_phone_os.yaml")


def _write_source_image(root: Path, split: str, stem: str, data: bytes) -> None:
    image = root / "datasets" / "vision" / "images" / split / f"{stem}.jpg"
    label = root / "datasets" / "vision" / "labels" / split / f"{stem}.txt"
    image.parent.mkdir(parents=True, exist_ok=True)
    label.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(data)
    label.write_text(f"{PHONE_ID} 0.5 0.5 0.1 0.1\n", encoding="utf-8")


def test_build_rejects_same_bytes_with_different_names_across_splits(monkeypatch, tmp_path):
    _patch_oversample_paths(monkeypatch, tmp_path)
    same = b"same-image-bytes"
    for i in range(30):
        _write_source_image(tmp_path, "train", f"train_{i}", f"train-{i}".encode())
    _write_source_image(tmp_path, "train", "duplicate_source", same)
    _write_source_image(tmp_path, "val", "renamed_val", same)

    with pytest.raises(RuntimeError, match="跨 split 重复图片内容"):
        vpo.build(times=2)

    audit = json.loads(vpo.AUDIT.read_text(encoding="utf-8"))
    assert audit["ok"] is False
    assert audit["cross_split_duplicates"]
    assert audit["duplicate_groups"][0]["cross_split"] is True


def test_build_allows_and_audits_train_only_duplicate_content(monkeypatch, tmp_path):
    _patch_oversample_paths(monkeypatch, tmp_path)
    for i in range(30):
        data = b"train-duplicate" if i in (0, 1) else f"unique-{i}".encode()
        _write_source_image(tmp_path, "train", f"train_{i}", data)
    for split in ("val", "test"):
        (tmp_path / "datasets" / "vision" / "images" / split).mkdir(parents=True)
        (tmp_path / "datasets" / "vision" / "labels" / split).mkdir(parents=True)
    vpo.NEW_YAML.parent.mkdir(parents=True, exist_ok=True)

    result = vpo.build(times=2)
    assert result["copies"] == 30
    audit = json.loads(vpo.AUDIT.read_text(encoding="utf-8"))
    assert audit["duplicate_check"]["ok"] is True
    assert audit["duplicate_check"]["cross_split_duplicates"] == []
    assert any(group["splits"] == ["train"] for group in audit["duplicate_groups"])


def test_verify_fails_after_injected_cross_split_duplicate(monkeypatch, tmp_path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    for root in (src, dst):
        for split in ("train", "val", "test"):
            (root / "images" / split).mkdir(parents=True)
            (root / "labels" / split).mkdir(parents=True)
    (src / "images" / "train" / "a.jpg").write_bytes(b"train-a")
    (src / "images" / "val" / "b.jpg").write_bytes(b"val-b")
    (src / "images" / "test" / "c.jpg").write_bytes(b"test-c")
    for split, stem in (("train", "a"), ("val", "b"), ("test", "c")):
        (src / "labels" / split / f"{stem}.txt").write_text(
            f"{PHONE_ID} 0.5 0.5 0.1 0.1\n", encoding="utf-8")
        (dst / "images" / split / f"{stem}.jpg").write_bytes(
            (src / "images" / split / f"{stem}.jpg").read_bytes())
        (dst / "labels" / split / f"{stem}.txt").write_text(
            (src / "labels" / split / f"{stem}.txt").read_text(encoding="utf-8"),
            encoding="utf-8")

    yaml = tmp_path / "dataset.yaml"
    yaml.write_text("names:\n" + "".join(
        f"  {i}: {name}\n" for i, name in enumerate(CLASSES)), encoding="utf-8")
    audit = tmp_path / "audit.json"
    audit.write_text(json.dumps({
        "train_phone_images_total": 1,
        "train_phone_ratio": 0.5,
    }), encoding="utf-8")
    monkeypatch.setattr(vpov, "SRC", src)
    monkeypatch.setattr(vpov, "DST", dst)
    monkeypatch.setattr(vpov, "NEW_YAML", yaml)
    monkeypatch.setattr(vpov, "AUDIT", audit)

    # 同字节换名注入 val，文件名检查与内容检查都必须失败。
    (dst / "images" / "val" / "injected.jpg").write_bytes(b"train-a")
    (dst / "labels" / "val" / "injected.txt").write_text(
        f"{PHONE_ID} 0.5 0.5 0.1 0.1\n", encoding="utf-8")
    report = vpov.static_checks()
    assert report["ok"] is False
    checks = {row["name"]: row for row in report["checks"]}
    assert checks["目标数据集无跨 split 重复图片内容"]["pass"] is False
    assert checks["val 与原集文件集合一致（冻结）"]["pass"] is False


def test_build_rejects_polluted_existing_target_even_with_force(monkeypatch, tmp_path):
    _patch_oversample_paths(monkeypatch, tmp_path)
    for i in range(30):
        _write_source_image(tmp_path, "train", f"train_{i}", f"unique-{i}".encode())
    for split in ("val", "test"):
        (tmp_path / "datasets" / "vision" / "images" / split).mkdir(parents=True)
        (tmp_path / "datasets" / "vision" / "labels" / split).mkdir(parents=True)
    polluted = vpo.DST / "images" / "train" / "a.jpg"
    injected = vpo.DST / "images" / "val" / "renamed.jpg"
    polluted.parent.mkdir(parents=True)
    injected.parent.mkdir(parents=True)
    polluted.write_bytes(b"same")
    injected.write_bytes(b"same")
    marker = vpo.DST / "keep-until-manual-review"
    marker.write_text("polluted", encoding="utf-8")

    with pytest.raises(RuntimeError, match="目标数据集已被污染"):
        vpo.build(times=2, force=True)
    assert marker.read_text(encoding="utf-8") == "polluted"
    audit = json.loads(vpo.AUDIT.read_text(encoding="utf-8"))
    assert audit["ok"] is False
    assert audit["target_duplicate_check"]["cross_split_duplicates"]


def test_finetune_deterministic_and_immutable_run_manifest(monkeypatch, tmp_path):
    from types import SimpleNamespace

    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    monkeypatch.setattr(vpf, "DATA_YAML", tmp_path / "fixtures" / "vision_dataset_phone_os.yaml")
    monkeypatch.setattr(vpf, "VAL_YAML", tmp_path / "fixtures" / "vision_dataset_clean.yaml")
    monkeypatch.setattr(vpf, "BASE_WEIGHTS", tmp_path / "weights" / "kitchen.pt")
    monkeypatch.setattr(vpf, "CLEAN_ROOT", tmp_path / "datasets" / "vcln")
    monkeypatch.setattr(vpf, "VPO_ROOT", tmp_path / "datasets" / "vpo")
    monkeypatch.setattr(vpf, "GATE_AUDIT", tmp_path / "var" / "vision_clean" / "train_gate.json")
    monkeypatch.setattr(vpf, "RUN_DIR", tmp_path / "runs" / "vision" / "kitchen-v4-clean")
    monkeypatch.setattr(vpf, "BEST", vpf.RUN_DIR / "weights" / "best.pt")
    monkeypatch.setattr(vpf, "VERDICT", vpf.RUN_DIR / "verdict.json")
    monkeypatch.setattr(vpf, "RUN_MANIFEST", vpf.RUN_DIR / "run_manifest.json")
    for root in (vpf.CLEAN_ROOT, vpf.VPO_ROOT):
        for split in ("train", "val", "test"):
            (root / "images" / split).mkdir(parents=True)
            (root / "labels" / split).mkdir(parents=True)
        for split, stem in (("train", "train"), ("val", "val"), ("test", "test")):
            image_bytes = (f"{root.name}-{split}" if split == "train" else split).encode()
            (root / "images" / split / f"{stem}.jpg").write_bytes(image_bytes)
            (root / "labels" / split / f"{stem}.txt").write_text(
                "".join(f"{class_id} 0.5 0.5 0.1 0.1\n" for class_id in range(len(CLASSES))),
                encoding="utf-8")
    for path in (vpf.DATA_YAML, vpf.VAL_YAML, vpf.BASE_WEIGHTS):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(path.name.encode("utf-8"))
    vpf.DATA_YAML.write_text(
        "path: datasets/vpo\ntrain: images/train\nval: images/val\ntest: images/test\n",
        encoding="utf-8")
    vpf.VAL_YAML.write_text(
        "path: datasets/vcln\ntrain: images/train\nval: images/val\ntest: images/test\n",
        encoding="utf-8")
    monkeypatch.setattr(vpf, "_ensure_font_cache", lambda: None)

    calls = {"init": [], "train": [], "val": [], "cwd": []}

    class FakeYOLO:
        def __init__(self, weights):
            calls["init"].append(weights)

        def train(self, **kwargs):
            calls["train"].append(kwargs)
            calls["cwd"].append(Path.cwd())
            vpf.BEST.parent.mkdir(parents=True, exist_ok=True)
            vpf.BEST.write_bytes(b"best")
            (vpf.BEST.parent / "last.pt").write_bytes(b"last")
            (vpf.RUN_DIR / "results.csv").write_text("epoch\n1\n", encoding="utf-8")
            (vpf.RUN_DIR / "args.yaml").write_text(
                "epochs: 30\nimgsz: 416\n", encoding="utf-8", newline="\n")

        def val(self, **kwargs):
            calls["val"].append(kwargs)
            calls["cwd"].append(Path.cwd())
            ap = [0.93, 0.93, 0.93, 0.70, 0.93, 0.35]
            return SimpleNamespace(
                box=SimpleNamespace(
                    ap50=ap, ap=ap, p=ap, r=ap, map=0.75, map50=0.82,
                    mp=0.8, mr=0.75, fitness=0.75, ap_class_index=list(range(6)),
                ),
                speed={"preprocess": 1.0, "inference": 2.0, "postprocess": 1.0},
            )

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=FakeYOLO))
    command = ["python", "tools/vision_phone_finetune.py", "train", "--epochs", "30"]
    result = vpf.train(30, command=command)

    train_kwargs = calls["train"][0]
    val_kwargs = calls["val"][0]
    assert train_kwargs["seed"] == val_kwargs["seed"] == 2026
    assert train_kwargs["deterministic"] is val_kwargs["deterministic"] is True
    assert train_kwargs["imgsz"] == val_kwargs["imgsz"] == 416
    assert val_kwargs["data"] == str(vpf.VAL_YAML)
    assert Path(val_kwargs["data"]).name == "vision_dataset_clean.yaml"
    assert calls["cwd"] == [tmp_path, tmp_path]
    assert result["verdict"] == "PASS", result

    manifest = json.loads(vpf.RUN_MANIFEST.read_text(encoding="utf-8"))
    assert manifest["command"] == command
    assert manifest["package_versions"]["python"]
    assert {"ultralytics", "torch", "numpy"} <= set(manifest["package_versions"])
    assert len(manifest["inputs"]) == 3
    assert all(len(row["sha256"]) == 64 for row in manifest["inputs"])
    assert manifest["training"]["dataset"]["root"] == "datasets/vpo"
    assert manifest["training"]["dataset"]["file_count"] == 6
    assert manifest["training"]["args_yaml"]["path"].endswith("args.yaml")
    assert manifest["data_gate"]["vpo_val_test_match_clean"] is True
    assert {row["path"] for row in manifest["outputs"]} >= {
        "runs/vision/kitchen-v4-clean/weights/best.pt",
        "runs/vision/kitchen-v4-clean/verdict.json",
    }

    before = vpf.RUN_MANIFEST.read_bytes()
    assert b"\r\n" not in before
    with pytest.raises(RuntimeError, match="禁止覆盖"):
        vpf.train(30, command=command)
    assert vpf.RUN_MANIFEST.read_bytes() == before
    assert len(calls["train"]) == 1


def test_finetune_resume_uses_existing_last_checkpoint(monkeypatch, tmp_path):
    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    monkeypatch.setattr(vpf, "RUN_DIR", tmp_path / "runs" / "vision" / "kitchen-v4-clean")
    monkeypatch.setattr(vpf, "RUN_MANIFEST", vpf.RUN_DIR / "run_manifest.json")
    monkeypatch.setattr(vpf, "BASE_WEIGHTS", tmp_path / "weights" / "kitchen.pt")
    vpf.BASE_WEIGHTS.parent.mkdir(parents=True)
    vpf.BASE_WEIGHTS.write_bytes(b"base")
    checkpoint = vpf.RUN_DIR / "weights" / "last.pt"
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_bytes(b"last")
    monkeypatch.setattr(vpf, "validate_training_data", lambda: {"ok": True})
    monkeypatch.setattr(vpf, "_ensure_font_cache", lambda: None)
    monkeypatch.setattr(vpf, "eval_and_judge", lambda: {"verdict": "PASS"})
    def write_manifest(**kwargs):
        vpf.RUN_MANIFEST.parent.mkdir(parents=True, exist_ok=True)
        vpf.RUN_MANIFEST.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(vpf, "_write_run_manifest", write_manifest)
    calls = []

    class FakeYOLO:
        def __init__(self, weights):
            calls.append(("init", weights))

        def train(self, **kwargs):
            calls.append(("train", kwargs))

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=FakeYOLO))
    result = vpf.train(30, command=["vision", "train", "--resume"], resume=True)

    assert result["verdict"] == "PASS"
    assert calls == [("init", str(checkpoint)), ("train", {"resume": True})]


def test_missing_val_instances_make_ap_uninterpretable_and_cannot_pass(tmp_path):
    ap = [0.95] * len(CLASSES)
    counts = {name: 1 for name in CLASSES}
    counts["phone"] = 0
    verdict = judge(ap, class_instances=counts)
    assert verdict["per_class_AP50"]["phone"] is None
    assert verdict["raw_per_class_AP50_placeholders"]["phone"] == 0.95
    assert verdict["criteria"]["c3_phone_ge_0.30"] == {
        "pass": False, "value": None, "threshold": 0.30, "interpretable": False,
    }
    assert verdict["verdict"] == "FAIL"
    assert verdict["uninterpretable_classes"] == ["phone"]

    counts["person"] = 0
    verdict = judge(ap, class_instances=counts)
    assert verdict["orig4_mean_AP50"] is None
    assert verdict["criteria"]["c1_orig4_ge_0.90"]["pass"] is False


def test_training_gate_rejects_vpo_val_label_drift(monkeypatch, tmp_path):
    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    monkeypatch.setattr(vpf, "DATA_YAML", tmp_path / "fixtures" / "vision_dataset_phone_os.yaml")
    monkeypatch.setattr(vpf, "VAL_YAML", tmp_path / "fixtures" / "vision_dataset_clean.yaml")
    monkeypatch.setattr(vpf, "CLEAN_ROOT", tmp_path / "datasets" / "vcln")
    monkeypatch.setattr(vpf, "VPO_ROOT", tmp_path / "datasets" / "vpo")
    monkeypatch.setattr(vpf, "GATE_AUDIT", tmp_path / "var" / "vision_clean" / "train_gate.json")
    for root in (vpf.CLEAN_ROOT, vpf.VPO_ROOT):
        for split in ("train", "val", "test"):
            (root / "images" / split).mkdir(parents=True)
            (root / "labels" / split).mkdir(parents=True)
            stem = f"{root.name}-{split}" if split == "train" else split
            (root / "images" / split / f"{stem}.jpg").write_bytes(
                stem.encode() if split == "train" else split.encode())
            (root / "labels" / split / f"{stem}.txt").write_text(
                "0 0.5 0.5 0.1 0.1\n", encoding="utf-8")
    vpf.DATA_YAML.parent.mkdir(parents=True)
    vpf.VAL_YAML.parent.mkdir(parents=True, exist_ok=True)
    vpf.DATA_YAML.write_text(
        "path: datasets/vpo\ntrain: images/train\nval: images/val\ntest: images/test\n",
        encoding="utf-8")
    vpf.VAL_YAML.write_text(
        "path: datasets/vcln\ntrain: images/train\nval: images/val\ntest: images/test\n",
        encoding="utf-8")
    (vpf.VPO_ROOT / "labels" / "val" / "val.txt").write_text(
        "1 0.5 0.5 0.1 0.1\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="vpo val/test 与 clean 逐文件不一致"):
        vpf.validate_training_data()
    gate = json.loads(vpf.GATE_AUDIT.read_text(encoding="utf-8"))
    assert gate["vpo_val_test_match_clean"] is False
    assert gate["vpo_val_test_mismatches"] == ["val"]


@pytest.mark.parametrize("polluted_name", ["source_clean", "target_vpo"])
def test_finetune_train_rejects_pollution_before_yolo_initialization(monkeypatch, tmp_path,
                                                                     polluted_name):
    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    monkeypatch.setattr(vpf, "DATA_YAML", tmp_path / "fixtures" / "vision_dataset_phone_os.yaml")
    monkeypatch.setattr(vpf, "VAL_YAML", tmp_path / "fixtures" / "vision_dataset_clean.yaml")
    monkeypatch.setattr(vpf, "BASE_WEIGHTS", tmp_path / "weights" / "kitchen.pt")
    monkeypatch.setattr(vpf, "CLEAN_ROOT", tmp_path / "datasets" / "vcln")
    monkeypatch.setattr(vpf, "VPO_ROOT", tmp_path / "datasets" / "vpo")
    monkeypatch.setattr(vpf, "GATE_AUDIT", tmp_path / "var" / "vision_clean" / "train_gate.json")
    monkeypatch.setattr(vpf, "RUN_DIR", tmp_path / "runs" / "vision" / "kitchen-v4-clean")
    monkeypatch.setattr(vpf, "BEST", vpf.RUN_DIR / "weights" / "best.pt")
    monkeypatch.setattr(vpf, "VERDICT", vpf.RUN_DIR / "verdict.json")
    monkeypatch.setattr(vpf, "RUN_MANIFEST", vpf.RUN_DIR / "run_manifest.json")
    for root in (vpf.CLEAN_ROOT, vpf.VPO_ROOT):
        for split in ("train", "val", "test"):
            (root / "images" / split).mkdir(parents=True)
            (root / "labels" / split).mkdir(parents=True)
        for split in ("train", "val", "test"):
            stem = f"{root.name}-{split}" if split == "train" else split
            image_bytes = (stem if split == "train" else split).encode()
            (root / "images" / split / f"{stem}.jpg").write_bytes(image_bytes)
            (root / "labels" / split / f"{stem}.txt").write_text("0 0.5 0.5 0.2 0.2\n")
    # 同字节换名注入任一受门禁的数据集；另一个数据集保持干净。
    polluted_root = vpf.CLEAN_ROOT if polluted_name == "source_clean" else vpf.VPO_ROOT
    polluted_bytes = f"{polluted_root.name}-train".encode()
    (polluted_root / "images" / "val" / "injected.jpg").write_bytes(polluted_bytes)
    (polluted_root / "labels" / "val" / "injected.txt").write_text("0 0.5 0.5 0.2 0.2\n")
    vpf.DATA_YAML.parent.mkdir(parents=True)
    vpf.VAL_YAML.parent.mkdir(parents=True, exist_ok=True)
    vpf.DATA_YAML.write_text(
        "path: datasets/vpo\ntrain: images/train\nval: images/val\ntest: images/test\n",
        encoding="utf-8")
    vpf.VAL_YAML.write_text(
        "path: datasets/vcln\ntrain: images/train\nval: images/val\ntest: images/test\n",
        encoding="utf-8")
    vpf.BASE_WEIGHTS.parent.mkdir(parents=True)
    vpf.BASE_WEIGHTS.write_bytes(b"base")
    initialized = []

    class ForbiddenYOLO:
        def __init__(self, weights):
            initialized.append(weights)
            raise AssertionError("污染门禁前不得初始化 YOLO")

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=ForbiddenYOLO))
    with pytest.raises(RuntimeError, match="清分/污染门禁拒绝训练"):
        vpf.train(30)
    assert initialized == []
    gate = json.loads(vpf.GATE_AUDIT.read_text(encoding="utf-8"))
    assert gate["ok"] is False
    assert bool(gate["scans"]["source_clean"]["cross_split_duplicates"]) == (
        polluted_name == "source_clean")
    assert bool(gate["scans"]["target_vpo"]["cross_split_duplicates"]) == (
        polluted_name == "target_vpo")


@pytest.mark.parametrize("split", ["train", "val", "test"])
def test_clean_yaml_gate_rejects_alias_split_directories(monkeypatch, tmp_path, split):
    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    monkeypatch.setattr(vpf, "DATA_YAML", tmp_path / "fixtures" / "vision_dataset_phone_os.yaml")
    monkeypatch.setattr(vpf, "VAL_YAML", tmp_path / "fixtures" / "vision_dataset_clean.yaml")
    monkeypatch.setattr(vpf, "CLEAN_ROOT", tmp_path / "datasets" / "vcln")
    monkeypatch.setattr(vpf, "VPO_ROOT", tmp_path / "datasets" / "vpo")
    monkeypatch.setattr(vpf, "GATE_AUDIT", tmp_path / "var" / "vision_clean" / "train_gate.json")
    for directory in (vpf.CLEAN_ROOT / "images" / "val", vpf.CLEAN_ROOT / "labels" / "val"):
        directory.mkdir(parents=True)
    vpf.DATA_YAML.parent.mkdir(parents=True)
    vpf.DATA_YAML.write_text(
        "path: datasets/vpo\ntrain: images/train\nval: images/val\ntest: images/test\n",
        encoding="utf-8")
    vpf.VAL_YAML.write_text(
        f"path: datasets/vcln\ntrain: images/train\nval: images/val\ntest: images/test\n"
        .replace(f"{split}: images/{split}", f"{split}: images/{split}-alias"),
        encoding="utf-8")
    monkeypatch.setattr(vpf, "scan_image_duplicates", lambda root: {
        "cross_split_duplicates": [], "split_counts": {},
    })
    monkeypatch.setattr(vpf, "_val_test_hashes", lambda root: {"val": [], "test": []})
    with pytest.raises(RuntimeError, match=f"评测 YAML {split} 未指向"):
        vpf.validate_training_data()


@pytest.mark.parametrize("nested_key", ["path", "train", "val", "test"])
def test_clean_yaml_gate_rejects_nested_controlled_keys(monkeypatch, tmp_path, nested_key):
    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    monkeypatch.setattr(vpf, "DATA_YAML", tmp_path / "fixtures" / "vision_dataset_phone_os.yaml")
    monkeypatch.setattr(vpf, "VAL_YAML", tmp_path / "fixtures" / "vision_dataset_clean.yaml")
    monkeypatch.setattr(vpf, "CLEAN_ROOT", tmp_path / "datasets" / "vcln")
    monkeypatch.setattr(vpf, "VPO_ROOT", tmp_path / "datasets" / "vpo")
    monkeypatch.setattr(vpf, "GATE_AUDIT", tmp_path / "var" / "vision_clean" / "train_gate.json")
    for directory in (vpf.CLEAN_ROOT / "images" / "val", vpf.CLEAN_ROOT / "labels" / "val"):
        directory.mkdir(parents=True)
    vpf.DATA_YAML.parent.mkdir(parents=True)
    vpf.DATA_YAML.write_text(
        "path: datasets/vpo\ntrain: images/train\nval: images/val\ntest: images/test\n",
        encoding="utf-8")
    vpf.VAL_YAML.write_text(
        "path: datasets/vcln\ntrain: images/train\nval: images/test\ntest: images/test\n"
        f"meta:\n  {nested_key}: images/val\n",
        encoding="utf-8")
    monkeypatch.setattr(vpf, "scan_image_duplicates", lambda root: {
        "cross_split_duplicates": [], "split_counts": {},
    })
    monkeypatch.setattr(vpf, "_val_test_hashes", lambda root: {"val": [], "test": []})
    with pytest.raises(RuntimeError, match="嵌套受控键"):
        vpf.validate_training_data()


@pytest.mark.parametrize("duplicate_key", ["val", "'val'", '"val"'])
def test_clean_yaml_gate_rejects_duplicate_controlled_keys(monkeypatch, tmp_path,
                                                            duplicate_key):
    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    monkeypatch.setattr(vpf, "VAL_YAML", tmp_path / "vision.yaml")
    vpf.VAL_YAML.write_text(
        f"path: datasets/vcln\nval: images/test\n{duplicate_key}: images/val\n",
        encoding="utf-8")
    with pytest.raises(ValueError, match="重复受控键 val"):
        vpf._yaml_settings(vpf.VAL_YAML)


def test_clean_yaml_gate_rejects_escaped_controlled_key(monkeypatch, tmp_path):
    monkeypatch.setattr(vpf, "VAL_YAML", tmp_path / "vision.yaml")
    vpf.VAL_YAML.write_text(
        'path: datasets/vcln\nval: images/val\n"v\\u0061l": images/test\n',
        encoding="utf-8")
    with pytest.raises(ValueError, match="转义标量"):
        vpf._yaml_settings(vpf.VAL_YAML)


@pytest.mark.parametrize("extra", [
    "defaults: &defaults\n  split: images/test\n<<: *defaults\n",
    "? val\n: images/test\n",
])
def test_clean_yaml_gate_rejects_merge_and_explicit_key_syntax(monkeypatch, tmp_path,
                                                               extra):
    monkeypatch.setattr(vpf, "VAL_YAML", tmp_path / "vision.yaml")
    vpf.VAL_YAML.write_text(
        "path: datasets/vcln\ntrain: images/train\nval: images/val\ntest: images/test\n"
        + extra, encoding="utf-8")
    with pytest.raises(ValueError, match="不支持|嵌套受控键"):
        vpf._yaml_settings(vpf.VAL_YAML)


def test_eval_refuses_to_overwrite_a_manifested_run(monkeypatch, tmp_path):
    monkeypatch.setattr(vpf, "RUN_MANIFEST", tmp_path / "run_manifest.json")
    vpf.RUN_MANIFEST.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(vpf, "validate_training_data", lambda: pytest.fail("门禁不应执行"))
    with pytest.raises(RuntimeError, match="禁止覆盖评测产物"):
        vpf.eval_and_judge()


@pytest.mark.parametrize("verdict_name", ["PASS", "FAIL"])
@pytest.mark.parametrize("evaluation_error", [False, True])
@pytest.mark.parametrize("pending_write_error", [False, True])
def test_publish_never_keeps_contaminated_v4_active(monkeypatch, tmp_path,
                                                     verdict_name, evaluation_error,
                                                     pending_write_error):
    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    monkeypatch.setattr(vpf, "DATA_YAML", tmp_path / "fixtures" / "vision_dataset_phone_os.yaml")
    monkeypatch.setattr(vpf, "VAL_YAML", tmp_path / "fixtures" / "vision_dataset_clean.yaml")
    monkeypatch.setattr(vpf, "BASE_WEIGHTS", tmp_path / "weights" / "kitchen.pt")
    monkeypatch.setattr(vpf, "PUBLISHED_WEIGHTS", tmp_path / "weights" / "kitchen-v4.pt")
    monkeypatch.setattr(vpf, "ACTIVE_MANIFEST", tmp_path / "src" / "kitchen" / "ai" / "active_vision_model.json")
    monkeypatch.setattr(vpf, "CLEAN_ROOT", tmp_path / "datasets" / "vcln")
    monkeypatch.setattr(vpf, "RUN_DIR", tmp_path / "runs" / "vision" / "kitchen-v4-clean")
    monkeypatch.setattr(vpf, "BEST", vpf.RUN_DIR / "weights" / "best.pt")
    monkeypatch.setattr(vpf, "VERDICT", vpf.RUN_DIR / "verdict.json")
    monkeypatch.setattr(vpf, "RUN_MANIFEST", vpf.RUN_DIR / "run_manifest.json")
    training, gate = _training_probe(monkeypatch, tmp_path)
    monkeypatch.setattr(vpf, "validate_training_data", lambda: {"ok": True})
    for path in (vpf.DATA_YAML, vpf.VAL_YAML, vpf.BASE_WEIGHTS,
                 vpf.PUBLISHED_WEIGHTS, vpf.BEST, vpf.RUN_MANIFEST):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(path.name.encode("utf-8"))
    (vpf.CLEAN_ROOT / "images" / "val").mkdir(parents=True)
    (vpf.CLEAN_ROOT / "labels" / "val").mkdir(parents=True)
    (vpf.CLEAN_ROOT / "images" / "val" / "a.jpg").write_bytes(b"image")
    (vpf.CLEAN_ROOT / "labels" / "val" / "a.txt").write_text(
        "".join(f"{i} 0.5 0.5 0.1 0.1\n" for i in range(len(CLASSES))), encoding="utf-8")
    ap50 = {name: (0.1 if verdict_name == "FAIL" and name == "phone" else 0.95)
            for name in CLASSES}
    per_class = {
        name: {"precision": 0.8, "recall": 0.8, "AP50": ap50[name], "AP50-95": 0.6}
        for name in CLASSES
    }
    verdict = judge([ap50[name] for name in CLASSES],
                    class_instances={name: 1 for name in CLASSES})
    verdict.update({
        "weights_sha256": vpf._sha256(vpf.BEST),
        "overall": {"mAP50": sum(ap50.values()) / len(CLASSES), "mAP50-95": 0.6},
        "per_class_metrics": per_class,
        "ap_class_index": list(range(len(CLASSES))),
    })
    vpf.VERDICT.write_text(json.dumps(verdict), encoding="utf-8")
    vpf.RUN_MANIFEST.write_text(json.dumps({
        "schema": "vision-run-manifest-v1",
        "inputs": [
            {"path": vpf._rel(path), "sha256": vpf._sha256(path)}
            for path in (vpf.BASE_WEIGHTS, vpf.DATA_YAML, vpf.VAL_YAML)
        ],
        "training": training,
        "outputs": [
            {"path": vpf._rel(path), "sha256": vpf._sha256(path)}
            for path in (vpf.BEST, vpf.VERDICT)
        ],
        "validation": vpf._validation_record(),
        "data_gate": gate,
    }), encoding="utf-8")
    vpf.ACTIVE_MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    vpf.ACTIVE_MANIFEST.write_text(json.dumps({
        "model": "kitchen-v4", "weights": "weights/kitchen-v4.pt",
    }), encoding="utf-8")

    def evaluate(weights):
        if verdict_name == "FAIL" and evaluation_error:
            raise RuntimeError("基线评测失败")
        return {
            "mAP50": 0.7, "mAP50-95": 0.5,
            "per_class_AP50": [0.8 for _ in CLASSES],
        }

    monkeypatch.setattr(vpf, "_evaluate", evaluate)
    external_paths: list[Path] = []
    linked_targets = [
        vpf.ACTIVE_MANIFEST.with_suffix(".json.tmp"),
        tmp_path / "var" / "vision-remediation" / "publication.json",
    ]
    if verdict_name == "PASS":
        linked_targets.append(vpf.PUBLISHED_WEIGHTS.with_suffix(".pt.tmp"))
    for index, destination in enumerate(linked_targets):
        destination.parent.mkdir(parents=True, exist_ok=True)
        external = tmp_path / f"external-{index}.bin"
        external.write_bytes(b"keep-external")
        try:
            os.link(external, destination)
        except OSError:
            pytest.skip("当前平台不允许创建硬链接")
        external_paths.append(external)

    if verdict_name == "FAIL" and pending_write_error and not evaluation_error:
        old_manifest = vpf.ACTIVE_MANIFEST.read_bytes()
        original_write = vpf._atomic_write_text

        def fail_pending(destination, text):
            if destination == vpf.ACTIVE_MANIFEST:
                raise OSError("pending manifest 写入失败")
            return original_write(destination, text)

        monkeypatch.setattr(vpf, "_atomic_write_text", fail_pending)
        with pytest.raises(RuntimeError, match="pending manifest 写入失败"):
            vpf.publish()
        assert not vpf.PUBLISHED_WEIGHTS.exists()
        assert not vpf.ACTIVE_MANIFEST.exists()
        blocked = list(vpf.ACTIVE_MANIFEST.parent.glob("blocked-manifests/*.blocked"))
        assert len(blocked) == 1 and blocked[0].read_bytes() == old_manifest
        assert list((tmp_path / "var" / "vision-remediation" / "weights").glob("*.pt"))
        assert all(path.read_bytes() == b"keep-external" for path in external_paths)
        return

    if verdict_name == "FAIL" and evaluation_error:
        with pytest.raises(RuntimeError, match="基线评测失败"):
            vpf.publish()
        assert not vpf.PUBLISHED_WEIGHTS.exists()
        pending = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
        assert pending["model"] == "kitchen-v1"
        assert pending["weights"] == "weights/kitchen.pt"
        assert pending["expected_mAP50"] is None
        assert all(value is None for value in pending["expected_per_class_AP50"].values())
        assert list((tmp_path / "var" / "vision-remediation" / "weights").glob("*.pt"))
        assert all(path.read_bytes() == b"keep-external" for path in external_paths)
        return

    publication = vpf.publish()
    assert all(path.read_bytes() == b"keep-external" for path in external_paths)
    active = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
    assert active["weights_sha256"] == vpf._sha256(
        vpf.PUBLISHED_WEIGHTS if verdict_name == "PASS" else vpf.BASE_WEIGHTS)
    assert publication["quarantined_contaminated_v4"] is not None
    quarantine = tmp_path / publication["quarantined_contaminated_v4"]
    assert quarantine.is_file()
    if verdict_name == "PASS":
        assert active["model"] == "kitchen-v4"
        assert active["weights"] == "weights/kitchen-v4.pt"
        assert active["dataset_yaml"] == "fixtures/vision_dataset_phone_os.yaml"
        assert vpf.PUBLISHED_WEIGHTS.read_bytes() == vpf.BEST.read_bytes()
    else:
        assert active["model"] == "kitchen-v1"
        assert active["weights"] == "weights/kitchen.pt"
        assert active["dataset_yaml"] == "fixtures/vision_dataset_clean.yaml"
        assert active["fallback"]["reason"]
        evaluation_path = tmp_path / active["evaluation"]
        assert vpf._sha256(evaluation_path) == active["evaluation_sha256"]
        evaluation = json.loads(evaluation_path.read_text(encoding="utf-8"))
        assert evaluation["dataset_yaml"] == active["dataset_yaml"]
        assert evaluation["metrics"]["per_class_AP50"] == [0.8 for _ in CLASSES]
        assert active["expected_per_class_AP50"] == {
            name: 0.8 for name in CLASSES
        }
        assert not vpf.PUBLISHED_WEIGHTS.exists()


def _training_probe(monkeypatch, tmp_path):
    monkeypatch.setattr(vpf, "VPO_ROOT", tmp_path / "datasets" / "vpo")
    monkeypatch.setattr(vpf, "GATE_AUDIT", tmp_path / "var" / "vision_clean" / "train_gate.json")
    for split in ("train", "val", "test"):
        (vpf.VPO_ROOT / "images" / split).mkdir(parents=True)
        (vpf.VPO_ROOT / "labels" / split).mkdir(parents=True)
        (vpf.VPO_ROOT / "images" / split / f"{split}.jpg").write_bytes(
            f"vpo-{split}".encode())
        (vpf.VPO_ROOT / "labels" / split / f"{split}.txt").write_text(
            "0 0.5 0.5 0.1 0.1\n", encoding="utf-8")
    gate = {
        "schema": "vision-clean-train-gate-v1", "ok": True, "errors": [],
        "vpo_val_test_match_clean": True, "vpo_val_test_mismatches": [],
    }
    vpf.GATE_AUDIT.parent.mkdir(parents=True, exist_ok=True)
    vpf.GATE_AUDIT.write_text(json.dumps(gate), encoding="utf-8", newline="\n")
    vpf.RUN_DIR.mkdir(parents=True, exist_ok=True)
    (vpf.RUN_DIR / "args.yaml").write_text("epochs: 30\n", encoding="utf-8", newline="\n")
    return vpf._training_record(), gate


def _publication_probe(monkeypatch, tmp_path, verdict_name="PASS", *, zero_instance=None):
    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    monkeypatch.setattr(vpf, "DATA_YAML", tmp_path / "fixtures" / "vision_dataset_phone_os.yaml")
    monkeypatch.setattr(vpf, "VAL_YAML", tmp_path / "fixtures" / "vision_dataset_clean.yaml")
    monkeypatch.setattr(vpf, "BASE_WEIGHTS", tmp_path / "weights" / "kitchen.pt")
    monkeypatch.setattr(vpf, "CLEAN_ROOT", tmp_path / "datasets" / "vcln")
    monkeypatch.setattr(vpf, "RUN_DIR", tmp_path / "runs" / "vision" / "kitchen-v4-clean")
    monkeypatch.setattr(vpf, "BEST", vpf.RUN_DIR / "weights" / "best.pt")
    monkeypatch.setattr(vpf, "VERDICT", vpf.RUN_DIR / "verdict.json")
    monkeypatch.setattr(vpf, "RUN_MANIFEST", vpf.RUN_DIR / "run_manifest.json")
    training, gate = _training_probe(monkeypatch, tmp_path)
    vpf.BEST.parent.mkdir(parents=True)
    vpf.BEST.write_bytes(b"clean-best")
    for path in (vpf.DATA_YAML, vpf.VAL_YAML, vpf.BASE_WEIGHTS):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(path.name.encode("utf-8"))
    (vpf.CLEAN_ROOT / "images" / "val").mkdir(parents=True)
    (vpf.CLEAN_ROOT / "labels" / "val").mkdir(parents=True)
    (vpf.CLEAN_ROOT / "images" / "val" / "a.jpg").write_bytes(b"clean-val-image")
    counts = {name: 1 for name in CLASSES}
    if zero_instance is not None:
        counts[zero_instance] = 0
    (vpf.CLEAN_ROOT / "labels" / "val" / "a.txt").write_text(
        "".join(f"{i} 0.5 0.5 0.1 0.1\n" for i, name in enumerate(CLASSES)
                if counts[name]), encoding="utf-8")
    ap = [0.0 if not counts[name] else
          (0.1 if verdict_name == "FAIL" and name == "phone" else 0.95)
          for name in CLASSES]
    interpretable = [index for index, name in enumerate(CLASSES) if counts[name]]
    verdict = judge(ap, class_instances=counts)
    verdict.update({
        "weights_sha256": vpf._sha256(vpf.BEST),
        "overall": {
            "mAP50": sum(ap[index] for index in interpretable) / len(interpretable),
            "mAP50-95": 0.6,
        },
        "per_class_metrics": {
            name: {"AP50": ap[index], "AP50-95": 0.6}
            for index, name in enumerate(CLASSES)
        },
        "ap_class_index": interpretable,
    })
    vpf.VERDICT.write_text(json.dumps(verdict), encoding="utf-8")
    vpf.RUN_MANIFEST.write_text(json.dumps({
        "schema": "vision-run-manifest-v1",
        "inputs": [
            {"path": vpf._rel(path), "sha256": vpf._sha256(path)}
            for path in (vpf.BASE_WEIGHTS, vpf.DATA_YAML, vpf.VAL_YAML)
        ],
        "training": training,
        "outputs": [
            {"path": vpf._rel(path), "sha256": vpf._sha256(path)}
            for path in (vpf.BEST, vpf.VERDICT)
        ],
        "validation": vpf._validation_record(),
        "data_gate": gate,
    }), encoding="utf-8")
    return verdict


def _existing_publication_probe(monkeypatch, tmp_path, verdict_name="PASS"):
    _publication_probe(monkeypatch, tmp_path, verdict_name)
    monkeypatch.setattr(vpf, "RUN_DIR", tmp_path / "runs" / "vision" / "kitchen-v4-clean")
    monkeypatch.setattr(vpf, "PUBLISHED_WEIGHTS", tmp_path / "weights" / "kitchen-v4.pt")
    monkeypatch.setattr(vpf, "ACTIVE_MANIFEST", tmp_path / "src" / "kitchen" / "ai" / "active_vision_model.json")
    monkeypatch.setattr(vpf, "validate_training_data", lambda: {"ok": True})
    vpf.PUBLISHED_WEIGHTS.parent.mkdir(parents=True, exist_ok=True)
    vpf.PUBLISHED_WEIGHTS.write_bytes(b"old-active")
    vpf.ACTIVE_MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    vpf.ACTIVE_MANIFEST.write_text('{"model":"kitchen-v4"}\n', encoding="utf-8")
    return vpf.PUBLISHED_WEIGHTS.read_bytes(), vpf.ACTIVE_MANIFEST.read_bytes()


def test_publish_fallback_allows_zero_instance_classes(monkeypatch, tmp_path):
    _publication_probe(monkeypatch, tmp_path, "FAIL", zero_instance="phone")
    monkeypatch.setattr(vpf, "PUBLISHED_WEIGHTS", tmp_path / "weights" / "kitchen-v4.pt")
    monkeypatch.setattr(
        vpf, "ACTIVE_MANIFEST",
        tmp_path / "src" / "kitchen" / "ai" / "active_vision_model.json")
    monkeypatch.setattr(vpf, "validate_training_data", lambda: {"ok": True})
    monkeypatch.setattr(vpf, "_evaluate", lambda weights: {
        "mAP50": 0.8, "mAP50-95": 0.6,
        "per_class_AP50": [0.8 for _ in CLASSES],
        "ap_class_index": [index for index, name in enumerate(CLASSES) if name != "phone"],
    })

    vpf.publish()
    active = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
    assert active["model"] == "kitchen-v1"
    assert active["expected_per_class_AP50"]["phone"] is None
    evaluation = json.loads((tmp_path / active["evaluation"]).read_text(encoding="utf-8"))
    assert evaluation["metrics"]["ap_class_index"] == [0, 1, 2, 3, 4]


def test_publish_staging_failure_keeps_existing_weights_and_manifest(monkeypatch, tmp_path):
    old_weights, old_manifest = _existing_publication_probe(monkeypatch, tmp_path)

    def fail_stage(source, destination):
        raise OSError("权重暂存失败")

    monkeypatch.setattr(vpf, "_stage_copy", fail_stage)
    with pytest.raises(OSError, match="权重暂存失败"):
        vpf.publish()
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == old_weights
    assert vpf.ACTIVE_MANIFEST.read_bytes() == old_manifest


def test_publish_install_failure_rolls_back_weights_and_manifest(monkeypatch, tmp_path):
    old_weights, old_manifest = _existing_publication_probe(monkeypatch, tmp_path)
    original_replace = vpf.os.replace
    failed = False

    def fail_manifest_once(source, destination):
        nonlocal failed
        if Path(destination) == vpf.ACTIVE_MANIFEST and not failed:
            failed = True
            raise OSError("manifest 安装失败")
        return original_replace(source, destination)

    monkeypatch.setattr(vpf.os, "replace", fail_manifest_once)
    with pytest.raises(OSError, match="manifest 安装失败"):
        vpf.publish()
    assert failed
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == old_weights
    assert vpf.ACTIVE_MANIFEST.read_bytes() == old_manifest
    assert not (tmp_path / "var" / "vision-remediation" / "publication.json").exists()


def test_publish_install_ignores_staged_path_swap_after_verification(monkeypatch, tmp_path):
    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    staged = tmp_path / "weights.tmp"
    destination = tmp_path / "weights" / "kitchen-v4.pt"
    destination.parent.mkdir()
    expected_bytes = b"verified-model-bytes"
    staged.write_bytes(expected_bytes)
    expected = vpf._sha256(staged)
    original_replace = vpf.os.replace
    attacked = False

    def swap_staged_path(source, target):
        nonlocal attacked
        if Path(target) == destination:
            staged.write_bytes(b"tampered-after-check")
            attacked = True
        return original_replace(source, target)

    monkeypatch.setattr(vpf.os, "replace", swap_staged_path)
    vpf._install_staged([(destination, staged)], expected_hashes={staged: expected})

    assert attacked
    assert destination.read_bytes() == expected_bytes
    assert vpf._sha256(destination) == expected


def test_publish_backup_failure_cleans_partial_backups(monkeypatch, tmp_path):
    old_weights, old_manifest = _existing_publication_probe(monkeypatch, tmp_path)
    original_copy = vpf.shutil.copy2

    def fail_active_backup(source, destination):
        if Path(destination).name.startswith(vpf.ACTIVE_MANIFEST.name):
            raise OSError("manifest 备份失败")
        return original_copy(source, destination)

    monkeypatch.setattr(vpf.shutil, "copy2", fail_active_backup)
    with pytest.raises(OSError, match="manifest 备份失败"):
        vpf.publish()
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == old_weights
    assert vpf.ACTIVE_MANIFEST.read_bytes() == old_manifest
    assert not list(tmp_path.rglob("*.bak"))


def test_publish_quarantine_failure_keeps_safe_pending_manifest(monkeypatch, tmp_path):
    old_weights, _ = _existing_publication_probe(monkeypatch, tmp_path, "FAIL")
    original_unlink = vpf.Path.unlink

    def fail_quarantine(source, target):
        raise PermissionError("污染权重隔离失败")

    def fail_weight_delete(path, *args, **kwargs):
        if path == vpf.PUBLISHED_WEIGHTS:
            raise PermissionError("污染权重删除失败")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(vpf, "_quarantine_weight", fail_quarantine)
    monkeypatch.setattr(vpf.Path, "unlink", fail_weight_delete)
    with pytest.raises(RuntimeError, match="污染权重隔离失败"):
        vpf.publish()
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == old_weights
    pending = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
    assert pending["model"] == "kitchen-v1"
    assert pending["weights"] == "weights/kitchen.pt"
    assert pending["expected_mAP50"] is None
    assert all(value is None for value in pending["expected_per_class_AP50"].values())
    assert not (tmp_path / "var" / "vision-remediation" / "publication.json").exists()


def test_publish_quarantine_mkdir_failure_keeps_safe_pending_manifest(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")
    quarantine_dir = tmp_path / "var" / "vision-remediation" / "weights"
    original_mkdir = vpf.Path.mkdir

    def fail_quarantine_mkdir(path, *args, **kwargs):
        if path == quarantine_dir:
            raise PermissionError("隔离目录创建失败")
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(vpf.Path, "mkdir", fail_quarantine_mkdir)
    with pytest.raises(RuntimeError, match="隔离目录创建失败"):
        vpf.publish()
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == b"old-active"
    pending = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
    assert pending["model"] == "kitchen-v1"
    assert pending["weights"] == "weights/kitchen.pt"
    assert pending["expected_mAP50"] is None
    assert not (tmp_path / "var" / "vision-remediation" / "publication.json").exists()


def test_publish_old_weight_hash_failure_keeps_safe_pending_manifest(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")
    original_sha256 = vpf._sha256

    def fail_old_weight_hash(path):
        if path == vpf.PUBLISHED_WEIGHTS:
            raise OSError("旧权重哈希读取失败")
        return original_sha256(path)

    monkeypatch.setattr(vpf, "_sha256", fail_old_weight_hash)
    with pytest.raises(RuntimeError, match="旧权重哈希读取失败"):
        vpf.publish()
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == b"old-active"
    pending = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
    assert pending["model"] == "kitchen-v1"
    assert pending["weights"] == "weights/kitchen.pt"
    assert pending["expected_mAP50"] is None
    assert not (tmp_path / "var" / "vision-remediation" / "publication.json").exists()


def test_publish_pending_and_delete_failure_after_quarantine_fails_closed(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")
    old_manifest = vpf.ACTIVE_MANIFEST.read_bytes()
    original_unlink = vpf.Path.unlink

    def fail_pending(destination, text):
        raise PermissionError("pending manifest 写入失败")

    def fail_weight_delete(path, *args, **kwargs):
        if path == vpf.PUBLISHED_WEIGHTS:
            raise PermissionError("污染权重删除失败")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(vpf, "_atomic_write_text", fail_pending)
    monkeypatch.setattr(vpf.Path, "unlink", fail_weight_delete)
    with pytest.raises(RuntimeError, match="pending manifest 写入失败"):
        vpf.publish()
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == b"old-active"
    assert not vpf.ACTIVE_MANIFEST.exists()
    blocked = list(vpf.ACTIVE_MANIFEST.parent.glob("blocked-manifests/*.blocked"))
    assert len(blocked) == 1 and blocked[0].read_bytes() == old_manifest
    quarantined = list((tmp_path / "var" / "vision-remediation" / "weights").glob("*.pt"))
    assert len(quarantined) == 1
    assert quarantined[0].read_bytes() == b"old-active"
    assert not (tmp_path / "var" / "vision-remediation" / "publication.json").exists()


def test_quarantine_hash_collision_preserves_both_weights(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")
    old_hash = vpf._sha256(vpf.PUBLISHED_WEIGHTS)
    target = tmp_path / "var" / "vision-remediation" / "weights" / (
        f"kitchen-v4-contaminated-{old_hash[:12]}.pt")
    target.parent.mkdir(parents=True)
    target.write_bytes(b"different-existing-quarantine")
    result = vpf._quarantine_weight(vpf.PUBLISHED_WEIGHTS, target)
    assert result != target
    assert result.read_bytes() == b"old-active"
    assert target.read_bytes() == b"different-existing-quarantine"
    assert not vpf.PUBLISHED_WEIGHTS.exists()


def test_publish_retry_preserves_verified_quarantine_reference(monkeypatch, tmp_path):
    old_weights, _ = _existing_publication_probe(monkeypatch, tmp_path, "FAIL")

    def fail_evaluation(weights):
        raise RuntimeError("基线评测失败")

    def successful_evaluation(weights):
        return {
            "mAP50": 0.7, "mAP50-95": 0.5,
            "per_class_AP50": [0.8 for _ in CLASSES],
        }

    monkeypatch.setattr(vpf, "_evaluate", fail_evaluation)
    with pytest.raises(RuntimeError, match="基线评测失败"):
        vpf.publish()
    pending = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
    reference = pending["fallback"]["quarantined_contaminated_v4"]
    quarantine_hash = pending["fallback"]["quarantined_contaminated_v4_sha256"]
    quarantine = tmp_path / reference
    assert quarantine.read_bytes() == old_weights
    assert quarantine_hash == vpf._sha256(quarantine)

    monkeypatch.setattr(vpf, "_evaluate", successful_evaluation)
    publication = vpf.publish()
    assert publication["quarantined_contaminated_v4"] == reference
    assert publication["quarantined_contaminated_v4_sha256"] == quarantine_hash
    assert quarantine.read_bytes() == old_weights
    active = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
    assert active["fallback"]["quarantined_contaminated_v4"] == reference
    assert active["fallback"]["quarantined_contaminated_v4_sha256"] == quarantine_hash

    repeated = vpf.publish()
    assert repeated["quarantined_contaminated_v4"] == reference
    assert repeated["quarantined_contaminated_v4_sha256"] == quarantine_hash


def test_publish_retry_rejects_tampered_quarantine(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")

    def fail_evaluation(weights):
        raise RuntimeError("基线评测失败")

    def successful_evaluation(weights):
        return {
            "mAP50": 0.7, "mAP50-95": 0.5,
            "per_class_AP50": [0.8 for _ in CLASSES],
        }

    monkeypatch.setattr(vpf, "_evaluate", fail_evaluation)
    with pytest.raises(RuntimeError, match="基线评测失败"):
        vpf.publish()
    pending = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
    quarantine = tmp_path / pending["fallback"]["quarantined_contaminated_v4"]
    quarantine.write_bytes(b"tampered")
    pending_bytes = vpf.ACTIVE_MANIFEST.read_bytes()

    monkeypatch.setattr(vpf, "_evaluate", successful_evaluation)
    with pytest.raises(RuntimeError, match="隔离权重哈希不符"):
        vpf.publish()
    assert vpf.ACTIVE_MANIFEST.read_bytes() == pending_bytes
    assert not (tmp_path / "var" / "vision-remediation" / "publication.json").exists()


def test_publish_retry_uses_recorded_quarantine_despite_corrupt_name_collision(
        monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")
    old_hash = vpf._sha256(vpf.PUBLISHED_WEIGHTS)
    collision = tmp_path / "var" / "vision-remediation" / "weights" / (
        f"kitchen-v4-contaminated-{old_hash[:12]}.pt")
    collision.parent.mkdir(parents=True)
    collision.write_bytes(b"corrupt-unreferenced-quarantine")

    def successful_evaluation(weights):
        return {
            "mAP50": 0.7, "mAP50-95": 0.5,
            "per_class_AP50": [0.8 for _ in CLASSES],
        }

    monkeypatch.setattr(vpf, "_evaluate", successful_evaluation)
    first = vpf.publish()
    reference = first["quarantined_contaminated_v4"]
    quarantine_hash = first["quarantined_contaminated_v4_sha256"]
    assert reference != vpf._rel(collision)
    assert quarantine_hash == old_hash
    assert (tmp_path / reference).read_bytes() == b"old-active"
    assert collision.read_bytes() == b"corrupt-unreferenced-quarantine"

    repeated = vpf.publish()
    assert repeated["quarantined_contaminated_v4"] == reference
    assert repeated["quarantined_contaminated_v4_sha256"] == quarantine_hash
    assert collision.read_bytes() == b"corrupt-unreferenced-quarantine"


def test_publish_retry_rejects_missing_quarantine_hash(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")

    def fail_evaluation(weights):
        raise RuntimeError("基线评测失败")

    monkeypatch.setattr(vpf, "_evaluate", fail_evaluation)
    with pytest.raises(RuntimeError, match="基线评测失败"):
        vpf.publish()
    pending = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
    del pending["fallback"]["quarantined_contaminated_v4_sha256"]
    pending_bytes = json.dumps(pending, ensure_ascii=False, indent=2) + "\n"
    vpf.ACTIVE_MANIFEST.write_text(pending_bytes, encoding="utf-8")

    def successful_evaluation(weights):
        return {
            "mAP50": 0.7, "mAP50-95": 0.5,
            "per_class_AP50": [0.8 for _ in CLASSES],
        }

    monkeypatch.setattr(vpf, "_evaluate", successful_evaluation)
    with pytest.raises(RuntimeError, match="缺少有效 SHA-256"):
        vpf.publish()
    assert vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8") == pending_bytes
    assert not (tmp_path / "var" / "vision-remediation" / "publication.json").exists()


def test_publish_retry_discovers_single_quarantine_after_pending_write_failure(
        monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")
    original_write = vpf._atomic_write_text

    def fail_evaluation(weights):
        raise RuntimeError("基线评测失败")

    def fail_pending(destination, text):
        if destination == vpf.ACTIVE_MANIFEST:
            raise PermissionError("pending manifest 写入失败")
        return original_write(destination, text)

    def successful_evaluation(weights):
        return {
            "mAP50": 0.7, "mAP50-95": 0.5,
            "per_class_AP50": [0.8 for _ in CLASSES],
        }

    monkeypatch.setattr(vpf, "_evaluate", fail_evaluation)
    monkeypatch.setattr(vpf, "_atomic_write_text", fail_pending)
    with pytest.raises(RuntimeError, match="pending manifest 写入失败"):
        vpf.publish()
    publication_path = tmp_path / "var" / "vision-remediation" / "publication.json"
    publication_path.unlink(missing_ok=True)
    quarantine = next((tmp_path / "var" / "vision-remediation" / "weights").glob("*.pt"))
    expected_hash = vpf._sha256(quarantine)

    monkeypatch.setattr(vpf, "_atomic_write_text", original_write)
    monkeypatch.setattr(vpf, "_evaluate", successful_evaluation)
    publication = vpf.publish()
    assert publication["quarantined_contaminated_v4"] == vpf._rel(quarantine)
    assert publication["quarantined_contaminated_v4_sha256"] == expected_hash


def test_publish_rejects_tampered_staged_weights(monkeypatch, tmp_path):
    old_weights, old_manifest = _existing_publication_probe(monkeypatch, tmp_path)
    original_stage = vpf._stage_copy

    def tamper_stage(source, destination):
        staged = original_stage(source, destination)
        if destination == vpf.PUBLISHED_WEIGHTS:
            staged.write_bytes(b"tampered-after-staging")
        return staged

    monkeypatch.setattr(vpf, "_stage_copy", tamper_stage)
    with pytest.raises(RuntimeError, match="暂存权重与已评测字节不一致"):
        vpf.publish()
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == old_weights
    assert vpf.ACTIVE_MANIFEST.read_bytes() == old_manifest
    assert not list(tmp_path.rglob("*.tmp"))


def test_publish_quarantine_failure_preserves_existing_audit(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")

    def successful_evaluation(weights):
        return {
            "mAP50": 0.7, "mAP50-95": 0.5,
            "per_class_AP50": [0.8 for _ in CLASSES],
        }

    monkeypatch.setattr(vpf, "_evaluate", successful_evaluation)
    first = vpf.publish()
    reference = first["quarantined_contaminated_v4"]
    expected_hash = first["quarantined_contaminated_v4_sha256"]
    vpf.PUBLISHED_WEIGHTS.write_bytes(b"new-contaminated")

    def fail_quarantine(source, target):
        raise PermissionError("新污染权重隔离失败")

    def fail_evaluation(weights):
        raise RuntimeError("基线评测失败")

    monkeypatch.setattr(vpf, "_quarantine_weight", fail_quarantine)
    monkeypatch.setattr(vpf, "_evaluate", fail_evaluation)
    with pytest.raises(RuntimeError, match="新污染权重隔离失败"):
        vpf.publish()
    pending = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
    assert pending["fallback"]["quarantined_contaminated_v4"] == reference
    assert pending["fallback"]["quarantined_contaminated_v4_sha256"] == expected_hash
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == b"new-contaminated"


@pytest.mark.parametrize("target", ["weights", "manifest", "publication"])
def test_publish_rejects_tampering_after_initial_stage_hash(monkeypatch, tmp_path, target):
    old_weights, old_manifest = _existing_publication_probe(monkeypatch, tmp_path)
    original_install = vpf._install_staged

    def tamper_before_install(staged, *, expected_hashes=None):
        for destination, temporary in staged:
            selected = (
                (target == "weights" and destination == vpf.PUBLISHED_WEIGHTS)
                or (target == "manifest" and destination == vpf.ACTIVE_MANIFEST)
                or (target == "publication" and destination.name == "publication.json")
            )
            if selected:
                temporary.write_bytes(b"tampered-before-install")
        return original_install(staged, expected_hashes=expected_hashes)

    monkeypatch.setattr(vpf, "_install_staged", tamper_before_install)
    with pytest.raises(RuntimeError, match="发布安装前暂存字节哈希不符"):
        vpf.publish()
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == old_weights
    assert vpf.ACTIVE_MANIFEST.read_bytes() == old_manifest
    assert not (tmp_path / "var" / "vision-remediation" / "publication.json").exists()
    assert not list(tmp_path.rglob("*.tmp"))


@pytest.mark.parametrize("target", ["weights", "manifest", "publication"])
def test_publish_rejects_tampering_during_installation_backup(monkeypatch, tmp_path, target):
    old_weights, old_manifest = _existing_publication_probe(monkeypatch, tmp_path)
    publication_path = tmp_path / "var" / "vision-remediation" / "publication.json"
    old_publication = None
    if target == "publication":
        old_publication = b"old-publication"
        publication_path.parent.mkdir(parents=True, exist_ok=True)
        publication_path.write_bytes(old_publication)
    original_copy = vpf.shutil.copy2
    tampered = False

    def tamper_after_backup(source, destination):
        nonlocal tampered
        result = original_copy(source, destination)
        destination = Path(destination)
        selected = (
            (target == "weights" and destination.name.startswith(vpf.PUBLISHED_WEIGHTS.name + "."))
            or (target == "manifest" and destination.name.startswith(vpf.ACTIVE_MANIFEST.name + "."))
            or (target == "publication" and destination.name.startswith("publication.json."))
        )
        if selected and not tampered:
            target_path = {
                "weights": vpf.PUBLISHED_WEIGHTS,
                "manifest": vpf.ACTIVE_MANIFEST,
                "publication": destination.parent / "publication.json",
            }[target]
            staged = next(destination.parent.glob(target_path.name + ".*.tmp"))
            staged.write_bytes(b"tampered-after-backup")
            tampered = True
        return result

    monkeypatch.setattr(vpf.shutil, "copy2", tamper_after_backup)
    with pytest.raises(RuntimeError, match="发布替换前暂存字节哈希不符"):
        vpf.publish()
    assert tampered
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == old_weights
    assert vpf.ACTIVE_MANIFEST.read_bytes() == old_manifest
    if old_publication is None:
        assert not publication_path.exists()
    else:
        assert publication_path.read_bytes() == old_publication
    assert not list(tmp_path.rglob("*.tmp"))


def test_recorded_quarantine_rejects_malformed_candidate_name(monkeypatch, tmp_path):
    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    quarantine_dir = tmp_path / "weights"
    quarantine_dir.mkdir()
    (quarantine_dir / "kitchen-v4-contaminated-evidence.pt").write_bytes(b"evidence")
    with pytest.raises(RuntimeError, match="文件名格式非法"):
        vpf._recorded_quarantine(
            tmp_path / "missing-active.json",
            tmp_path / "missing-publication.json",
            quarantine_dir)


def test_publish_rejects_ambiguous_old_and_new_quarantine(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")

    def successful_evaluation(weights):
        return {
            "mAP50": 0.7, "mAP50-95": 0.5,
            "per_class_AP50": [0.8 for _ in CLASSES],
        }

    monkeypatch.setattr(vpf, "_evaluate", successful_evaluation)
    vpf.publish()
    pending_bytes = vpf.ACTIVE_MANIFEST.read_bytes()
    vpf.PUBLISHED_WEIGHTS.write_bytes(b"new-contaminated")
    original_quarantine = vpf._quarantine_weight

    def quarantine_then_fail(source, target):
        result = original_quarantine(source, target)
        raise PermissionError("隔离后审计写入失败")

    def fail_evaluation(weights):
        raise RuntimeError("基线评测失败")

    monkeypatch.setattr(vpf, "_quarantine_weight", quarantine_then_fail)
    monkeypatch.setattr(vpf, "_evaluate", fail_evaluation)
    with pytest.raises(RuntimeError, match="多个隔离权重"):
        vpf.publish()
    assert not vpf.ACTIVE_MANIFEST.exists()
    blocked = list(vpf.ACTIVE_MANIFEST.parent.glob("blocked-manifests/*.blocked"))
    assert len(blocked) == 1 and blocked[0].read_bytes() == pending_bytes
    assert not vpf.PUBLISHED_WEIGHTS.exists()


def test_publish_rejects_symlinked_active_weight(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")
    real = tmp_path / "real-contaminated.pt"
    real.write_bytes(b"contaminated")
    vpf.PUBLISHED_WEIGHTS.unlink()
    try:
        vpf.PUBLISHED_WEIGHTS.symlink_to(real)
    except OSError as exc:
        pytest.skip(f"当前平台不允许创建符号链接：{exc}")
    with pytest.raises(RuntimeError, match="路径包含符号链接或目录联接点"):
        vpf.publish()
    assert real.read_bytes() == b"contaminated"


def test_publish_rejects_symlinked_quarantine_directory(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")
    quarantine_dir = tmp_path / "var" / "vision-remediation" / "weights"
    real = tmp_path / "real-quarantine"
    real.mkdir()
    try:
        quarantine_dir.symlink_to(real, target_is_directory=True)
    except OSError as exc:
        if not _junction_fallback(quarantine_dir, real):
            pytest.skip(f"当前平台不允许创建目录符号链接：{exc}")
    with pytest.raises(RuntimeError, match="路径包含符号链接或目录联接点"):
        vpf.publish()
    assert not list(real.iterdir())
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == b"old-active"


def test_publish_rejects_symlinked_quarantine_ancestor(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")
    remediation = tmp_path / "var" / "vision-remediation"
    real = tmp_path / "external-remediation"
    real.mkdir()
    try:
        remediation.symlink_to(real, target_is_directory=True)
    except OSError as exc:
        if not _junction_fallback(remediation, real):
            pytest.skip(f"当前平台不允许创建目录符号链接：{exc}")
    with pytest.raises(RuntimeError, match="发布锁路径包含符号链接或目录联接点"):
        vpf.publish()
    assert not list(real.iterdir())
    assert vpf.PUBLISHED_WEIGHTS.read_bytes() == b"old-active"


@pytest.mark.parametrize("verdict_name", ["PASS", "FAIL"])
def test_publish_rejects_quarantine_source_replaced_during_copy(
        monkeypatch, tmp_path, verdict_name):
    old_weights, old_manifest = _existing_publication_probe(
        monkeypatch, tmp_path, verdict_name)
    original_stage = vpf._stage_copy
    quarantine_dir = tmp_path / "var" / "vision-remediation" / "weights"

    def tamper_quarantine_stage(source, destination):
        staged = original_stage(source, destination)
        if source == vpf.PUBLISHED_WEIGHTS and destination.parent == quarantine_dir:
            staged.write_bytes(b"replaced-during-quarantine-copy")
        return staged

    monkeypatch.setattr(vpf, "_stage_copy", tamper_quarantine_stage)
    with pytest.raises(RuntimeError, match="污染权重暂存字节与已校验哈希不符"):
        vpf.publish()
    assert not list(quarantine_dir.glob("*.pt"))
    if verdict_name == "PASS":
        assert vpf.PUBLISHED_WEIGHTS.read_bytes() == old_weights
        assert vpf.ACTIVE_MANIFEST.read_bytes() == old_manifest
    else:
        pending = json.loads(vpf.ACTIVE_MANIFEST.read_text(encoding="utf-8"))
        assert pending["model"] == "kitchen-v1"
        assert vpf.PUBLISHED_WEIGHTS.read_bytes() == old_weights


def test_recorded_quarantine_rejects_symlinked_candidate(monkeypatch, tmp_path):
    _existing_publication_probe(monkeypatch, tmp_path, "FAIL")
    quarantine_dir = tmp_path / "var" / "vision-remediation" / "weights"
    quarantine_dir.mkdir(parents=True)
    external = tmp_path / "external.pt"
    external.write_bytes(b"contaminated")
    candidate = quarantine_dir / "kitchen-v4-contaminated-0123456789ab.pt"
    try:
        candidate.symlink_to(external)
    except OSError as exc:
        pytest.skip(f"当前平台不允许创建符号链接：{exc}")
    with pytest.raises(RuntimeError, match="隔离权重路径包含符号链接或目录联接点"):
        vpf._recorded_quarantine(
            vpf.ACTIVE_MANIFEST,
            tmp_path / "var" / "vision-remediation" / "publication.json",
            quarantine_dir)


@pytest.mark.skipif(os.name != "nt", reason="目录联接点仅验证 Windows")
def test_recorded_quarantine_rejects_malformed_named_junction(monkeypatch, tmp_path):
    monkeypatch.setattr(vpf, "ROOT", tmp_path)
    quarantine_dir = tmp_path / "weights"
    quarantine_dir.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    candidate = quarantine_dir / "kitchen-v4-contaminated-malformed.pt"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(candidate), str(external)],
        check=True, capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    try:
        with pytest.raises(RuntimeError, match="路径包含符号链接或目录联接点"):
            vpf._recorded_quarantine(
                tmp_path / "missing-active.json",
                tmp_path / "missing-publication.json",
                quarantine_dir)
    finally:
        subprocess.run(["cmd", "/c", "rmdir", str(candidate)], check=True)


def test_publish_lock_serializes_concurrent_publications(monkeypatch, tmp_path):
    _publication_probe(monkeypatch, tmp_path)
    first_entered = threading.Event()
    release_first = threading.Event()
    second_entered = threading.Event()
    state = {"active": 0, "maximum": 0}
    errors = []

    def serialized_work():
        state["active"] += 1
        state["maximum"] = max(state["maximum"], state["active"])
        try:
            if state["active"] == 1:
                first_entered.set()
                if not release_first.wait(5):
                    raise RuntimeError("首个发布未释放")
            else:
                second_entered.set()
            return {"ok": True}
        finally:
            state["active"] -= 1

    def run():
        try:
            vpf.publish()
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(vpf, "_publish_unlocked", serialized_work)
    first = threading.Thread(target=run)
    second = threading.Thread(target=run)
    first.start()
    assert first_entered.wait(5)
    second.start()
    assert not second_entered.wait(0.2)
    release_first.set()
    first.join(5)
    second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert not errors
    assert state["maximum"] == 1


def test_publish_rejects_replaced_best_weights(monkeypatch, tmp_path):
    _publication_probe(monkeypatch, tmp_path)
    vpf.BEST.write_bytes(b"replaced-after-evaluation")
    with pytest.raises(RuntimeError, match="哈希不匹配"):
        vpf._verified_clean_verdict({"instances": {name: 1 for name in CLASSES}})


def test_publish_rejects_changed_clean_val_after_evaluation(monkeypatch, tmp_path):
    _publication_probe(monkeypatch, tmp_path)
    (vpf.CLEAN_ROOT / "images" / "val" / "a.jpg").write_bytes(b"replaced-after-evaluation")
    with pytest.raises(RuntimeError, match="clean val 内容哈希不一致"):
        vpf._verified_clean_verdict({"instances": {name: 1 for name in CLASSES}})


def test_publish_rejects_changed_training_data_after_evaluation(monkeypatch, tmp_path):
    _publication_probe(monkeypatch, tmp_path)
    (vpf.VPO_ROOT / "images" / "train" / "train.jpg").write_bytes(b"changed-after-evaluation")
    with pytest.raises(RuntimeError, match="训练数据/参数哈希不一致"):
        vpf._verified_clean_verdict({"instances": {name: 1 for name in CLASSES}})


def test_publish_pass_requires_training_data_binding(monkeypatch, tmp_path):
    _publication_probe(monkeypatch, tmp_path)
    manifest = json.loads(vpf.RUN_MANIFEST.read_text(encoding="utf-8"))
    del manifest["training"]
    vpf.RUN_MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RuntimeError, match="PASS 发布缺少训练数据/参数哈希绑定"):
        vpf._verified_clean_verdict({"instances": {name: 1 for name in CLASSES}})


def test_publish_pass_requires_args_yaml_binding(monkeypatch, tmp_path):
    _publication_probe(monkeypatch, tmp_path)
    (vpf.RUN_DIR / "args.yaml").unlink()
    manifest = json.loads(vpf.RUN_MANIFEST.read_text(encoding="utf-8"))
    manifest["training"] = vpf._training_record()
    vpf.RUN_MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RuntimeError, match="PASS 发布缺少训练参数 args.yaml 哈希绑定"):
        vpf._verified_clean_verdict({"instances": {name: 1 for name in CLASSES}})


def test_publish_rejects_tampered_criteria(monkeypatch, tmp_path):
    verdict = _publication_probe(monkeypatch, tmp_path)
    verdict["criteria"]["c3_phone_ge_0.30"]["pass"] = False
    vpf.VERDICT.write_text(json.dumps(verdict), encoding="utf-8")
    manifest = json.loads(vpf.RUN_MANIFEST.read_text(encoding="utf-8"))
    for record in manifest["outputs"]:
        if record["path"] == vpf._rel(vpf.VERDICT):
            record["sha256"] = vpf._sha256(vpf.VERDICT)
    vpf.RUN_MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RuntimeError, match="criteria 与冻结判据重算不一致"):
        vpf._verified_clean_verdict({"instances": {name: 1 for name in CLASSES}})


@pytest.mark.parametrize("missing", ["BASE_WEIGHTS", "DATA_YAML", "VAL_YAML"])
def test_publish_requires_every_training_input(monkeypatch, tmp_path, missing):
    _publication_probe(monkeypatch, tmp_path)
    manifest = json.loads(vpf.RUN_MANIFEST.read_text(encoding="utf-8"))
    removed = vpf._rel(getattr(vpf, missing))
    manifest["inputs"] = [row for row in manifest["inputs"] if row["path"] != removed]
    vpf.RUN_MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RuntimeError, match="缺少必要输入"):
        vpf._verified_clean_verdict({"instances": {name: 1 for name in CLASSES}})


@pytest.mark.parametrize("field", ["mAP50", "mAP50-95"])
def test_publish_rejects_non_finite_overall_metrics(monkeypatch, tmp_path, field):
    verdict = _publication_probe(monkeypatch, tmp_path)
    verdict["overall"][field] = float("nan")
    vpf.VERDICT.write_text(json.dumps(verdict), encoding="utf-8")
    manifest = json.loads(vpf.RUN_MANIFEST.read_text(encoding="utf-8"))
    for record in manifest["outputs"]:
        if record["path"] == vpf._rel(vpf.VERDICT):
            record["sha256"] = vpf._sha256(vpf.VERDICT)
    vpf.RUN_MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RuntimeError, match="不是有限的 AP 指标"):
        vpf._verified_clean_verdict({"instances": {name: 1 for name in CLASSES}})


def test_verify_current_clean_binding_rejects_active_hash_drift(monkeypatch, tmp_path):
    import kitchen.ai.vision_manifest as vision_manifest

    _publication_probe(monkeypatch, tmp_path)
    active = {
        "model": "kitchen-v4",
        "run_manifest": vpf._rel(vpf.RUN_MANIFEST),
        "run_manifest_sha256": vpf._sha256(vpf.RUN_MANIFEST),
        "verdict": vpf._rel(vpf.VERDICT),
        "verdict_sha256": vpf._sha256(vpf.VERDICT),
    }
    monkeypatch.setattr(vision_manifest, "load_active_manifest",
                        lambda *args, **kwargs: active)
    monkeypatch.setattr(vpf, "validate_training_data", lambda: {"ok": True})
    monkeypatch.setattr(vpf, "_class_instance_counts", lambda root: {
        "instances": {name: 1 for name in CLASSES},
    })

    assert vpf.verify_current_clean_binding()["verified"] is True
    active["run_manifest_sha256"] = "0" * 64
    with pytest.raises(RuntimeError, match="run_manifest_sha256 与当前 clean run 不一致"):
        vpf.verify_current_clean_binding()


def test_eval_current_clean_binding_flag_is_supported(monkeypatch):
    calls = []

    def verify():
        calls.append(True)
        return {"verified": True, "model": "kitchen-v1", "clean_verdict": "FAIL"}

    monkeypatch.setattr(vpf, "verify_current_clean_binding", verify)
    assert vpf.main(["eval", "--current-clean-binding"]) == 0
    assert calls == [True]
