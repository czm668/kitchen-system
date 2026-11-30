# -*- coding: utf-8 -*-
"""图片字节清分标准库工具的确定性、标签同步和源只读回归。"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from kitchen.vision.models import CLASSES  # noqa: E402
from vision_deduplicate import (  # noqa: E402
    build_dataset, choose_keep_split, scan_dataset,
)


def _source(tmp_path: Path) -> Path:
    root = tmp_path / "datasets" / "vision"
    for split in ("train", "val", "test"):
        (root / "images" / split).mkdir(parents=True)
        (root / "labels" / split).mkdir(parents=True)
    return root


def _image(root: Path, split: str, stem: str, data: bytes, label: str | None = None) -> None:
    image = root / "images" / split / f"{stem}.jpg"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(data)
    target = root / "labels" / split / f"{stem}.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(label if label is not None else "0 0.5 0.5 0.2 0.2\n",
                      encoding="utf-8")


def _fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _build(tmp_path: Path, source: Path, *, force: bool = False):
    return build_dataset(
        source=source,
        destination=tmp_path / "datasets" / "vcln",
        yaml_path=tmp_path / "fixtures" / "vision_dataset_clean.yaml",
        audit_path=tmp_path / "var" / "vision_deduplicate" / "audit.json",
        force=force,
    )


def test_priority_is_fixed_test_then_val_then_train():
    assert choose_keep_split(["train", "val", "test"]) == "test"
    assert choose_keep_split(["train", "val"]) == "val"
    assert choose_keep_split(["train"]) == "train"
    with pytest.raises(ValueError):
        choose_keep_split(["train", "unknown"])


def test_same_bytes_cross_split_keeps_only_test_and_removes_labels(tmp_path):
    source = _source(tmp_path)
    same = b"identical-image-bytes"
    _image(source, "train", "train_copy", same, "5 0.5 0.5 0.1 0.1\n")
    _image(source, "val", "val_copy", same, "1 0.5 0.5 0.1 0.1\n")
    _image(source, "test", "test_copy", same, "2 0.5 0.5 0.1 0.1\n")
    before = _fingerprint(source)

    result = _build(tmp_path, source)
    clean = tmp_path / "datasets" / "vcln"
    assert result["source_counts"] == {"train": 1, "val": 1, "test": 1}
    assert result["removed_counts"] == {"train": 1, "val": 1, "test": 0}
    assert result["removed_label_counts"] == result["removed_counts"]
    assert result["clean_counts"] == {"train": 0, "val": 0, "test": 1}
    assert result["clean_label_counts"] == result["clean_counts"]
    assert (clean / "images" / "test" / "test_copy.jpg").read_bytes() == same
    assert (clean / "labels" / "test" / "test_copy.txt").read_text().startswith("2 ")
    assert not (clean / "images" / "train").joinpath("train_copy.jpg").exists()
    assert not (clean / "labels" / "train").joinpath("train_copy.txt").exists()
    assert not (clean / "labels" / "val").joinpath("val_copy.txt").exists()
    assert _fingerprint(source) == before


def test_within_split_duplicates_are_retained_but_cross_lower_split_is_removed(tmp_path):
    source = _source(tmp_path)
    _image(source, "train", "a", b"within")
    _image(source, "train", "b", b"within")
    _image(source, "train", "leak", b"cross")
    _image(source, "val", "keeper", b"cross")

    scan = scan_dataset(source)
    assert scan["within_split_duplicate_groups"] == 1
    assert scan["cross_split_duplicate_groups"] == 1
    assert scan["removed_counts"] == {"train": 1, "val": 0, "test": 0}
    result = _build(tmp_path, source)
    assert result["clean_counts"] == {"train": 2, "val": 1, "test": 0}
    clean = tmp_path / "datasets" / "vcln"
    assert {path.name for path in (clean / "images" / "train").iterdir()} == {"a.jpg", "b.jpg"}
    assert (clean / "labels" / "val" / "keeper.txt").is_file()


def test_audit_records_group_ownership_conflicts_and_clean_counts(tmp_path):
    source = _source(tmp_path)
    _image(source, "train", "a", b"same", "0 0.5 0.5 0.2 0.2\n")
    _image(source, "val", "b", b"same", "1 0.5 0.5 0.2 0.2\n")
    _build(tmp_path, source)
    audit_path = tmp_path / "var" / "vision_deduplicate" / "audit.json"
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    group = audit["duplicate_groups"][0]
    assert group["keep_split"] == "val"
    assert group["label_sha256_conflict"] is True
    assert [(row["split"], row["action"]) for row in group["files"]] == [
        ("val", "keep"), ("train", "remove"),
    ]
    assert audit["target_cross_split_duplicates"] == 0
    assert audit["clean_class_instances"]["hat"] == 1
    assert audit["clean_class_instances"]["person"] == 0
    assert audit["yaml_sha256"] == hashlib.sha256(
        (tmp_path / "fixtures" / "vision_dataset_clean.yaml").read_bytes()).hexdigest()


def test_repeated_build_is_byte_reproducible_and_source_stays_unchanged(tmp_path):
    source = _source(tmp_path)
    for index in range(5):
        _image(source, "train", f"t{index}", f"train-{index}".encode())
    _image(source, "val", "v", b"train-1")
    before = _fingerprint(source)
    _build(tmp_path, source)
    audit_path = tmp_path / "var" / "vision_deduplicate" / "audit.json"
    yaml_path = tmp_path / "fixtures" / "vision_dataset_clean.yaml"
    first_audit, first_yaml = audit_path.read_bytes(), yaml_path.read_bytes()

    _build(tmp_path, source, force=True)
    assert audit_path.read_bytes() == first_audit
    assert yaml_path.read_bytes() == first_yaml
    assert _fingerprint(source) == before
    assert scan_dataset(tmp_path / "datasets" / "vcln")["cross_split_duplicate_groups"] == 0
    assert list(CLASSES) == ["person", "hat", "mask", "uniform", "cigarette", "phone"]


def test_missing_label_and_extra_label_are_rejected(tmp_path):
    source = _source(tmp_path)
    image = source / "images" / "train" / "a.jpg"
    image.write_bytes(b"a")
    with pytest.raises(FileNotFoundError, match="缺少对应标签"):
        scan_dataset(source)
    (source / "labels" / "train" / "a.txt").write_text("", encoding="utf-8")
    (source / "labels" / "train" / "orphan.txt").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="无对应图片的标签"):
        scan_dataset(source)


def test_build_refuses_to_write_inside_source(tmp_path):
    source = _source(tmp_path)
    with pytest.raises(ValueError, match="不得位于源数据集"):
        build_dataset(source=source, destination=source / "clean",
                      yaml_path=tmp_path / "clean.yaml", audit_path=tmp_path / "audit.json")
