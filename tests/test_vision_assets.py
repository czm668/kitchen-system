# -*- coding: utf-8 -*-
"""视觉验证集分块交付的完整性与安全导入回归。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from tools import vision_assets as assets


@pytest.fixture
def vision_package(tmp_path):
    root = tmp_path / "source" / "datasets" / "vision"
    images = root / "images" / "val"
    labels = root / "labels" / "val"
    images.mkdir(parents=True)
    labels.mkdir(parents=True)
    (images / "a.jpg").write_bytes(b"controlled-image-a")
    (images / "b.jpg").write_bytes(b"controlled-image-b")
    (labels / "a.txt").write_text("0 0.5 0.5 0.2 0.2\n", encoding="utf-8")
    (labels / "b.txt").write_text("1 0.4 0.4 0.1 0.1\n", encoding="utf-8")
    package_dir = tmp_path / "package"
    data = assets.pack_validation(output=package_dir, root=root, chunk_bytes=11)
    return root, package_dir, data


def _make_junction(link: Path, target: Path) -> None:
    if os.name != "nt":
        pytest.skip("目录联接点仅适用于 Windows")
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        pytest.skip("当前 Windows 环境不允许创建目录联接点")


def test_controlled_package_imports_and_verifies_content_tree(vision_package, tmp_path):
    source, package_dir, data = vision_package
    target = tmp_path / "clone" / "datasets" / "vision"

    archive = assets.verify_archive(data, package_dir)
    result = assets.import_validation(package_dir=package_dir, root=target)

    assert archive["archive_sha256"] == data["archive_sha256"]
    assert result["file_count"] == 4
    assert result["tree_sha256"] == data["tree_sha256"]
    assert assets.verify_extracted(data, target) == result
    assert (target / "images" / "val" / "a.jpg").read_bytes() == b"controlled-image-a"


def test_chunk_corruption_is_rejected_before_import(vision_package, tmp_path):
    _, package_dir, data = vision_package
    chunk = package_dir / data["chunks"][0]["name"]
    chunk.write_bytes(chunk.read_bytes()[:-1] + b"X")

    with pytest.raises(ValueError, match="分块 SHA-256 不符"):
        assets.import_validation(package_dir=package_dir,
                                 root=tmp_path / "clone" / "datasets" / "vision")


def test_content_change_is_rejected_after_import(vision_package, tmp_path):
    _, package_dir, data = vision_package
    target = tmp_path / "clone" / "datasets" / "vision"
    assets.import_validation(package_dir=package_dir, root=target)
    (target / "labels" / "val" / "a.txt").write_text("0 0 0 1 1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="内容树 SHA-256"):
        assets.verify_extracted(data, target)


def test_import_refuses_existing_invalid_root_without_mutation(vision_package, tmp_path):
    _, package_dir, _ = vision_package
    target = tmp_path / "clone" / "datasets" / "vision"
    assets.import_validation(package_dir=package_dir, root=target)
    changed = target / "labels" / "val" / "a.txt"
    changed.write_text("0 0 0 1 1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="手动移走旧目录"):
        assets.import_validation(package_dir=package_dir, root=target)

    assert changed.read_text(encoding="utf-8") == "0 0 0 1 1\n"
    assert not list(target.parent.glob(".vision.reimport-*"))


def test_archive_path_traversal_is_rejected(vision_package, tmp_path):
    _, _, data = vision_package
    archive = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../escape.jpg", b"bad")
    with pytest.raises(ValueError, match="不安全路径"):
        assets._extract(archive, tmp_path / "out", data)


@pytest.mark.parametrize("name", [
    "datasets/vision/images/val/C:/x.jpg",
    "datasets/vision/labels/val/C:x.txt",
])
def test_verify_archive_rejects_windows_drive_member(vision_package, tmp_path,
                                                     monkeypatch, name):
    _, package_dir, data = vision_package
    archive = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(name, b"bad")
    monkeypatch.setattr(assets, "_assemble", lambda *a, **k: shutil.copyfile(archive, a[1]))
    with pytest.raises(ValueError, match="不安全路径"):
        assets.verify_archive(data, package_dir)


def test_package_manifest_records_expected_validation_counts(vision_package):
    _, package_dir, data = vision_package
    loaded = assets._load_package(package_dir / "package.json")

    assert loaded["val_images"] == 2
    assert loaded["val_labels"] == 2
    assert loaded["val_instances"] == 2
    assert loaded["file_count"] == 4
    assert json.loads((package_dir / "package.json").read_text(encoding="utf-8")) == data


def test_pack_is_byte_reproducible_and_does_not_modify_clean_val(vision_package, tmp_path):
    source, package_dir, first = vision_package
    before = {path.relative_to(source): path.read_bytes()
              for path in source.rglob("*") if path.is_file()}
    second_dir = tmp_path / "package-second"
    second = assets.pack_validation(output=second_dir, root=source, chunk_bytes=11)
    assert second == first
    assert (second_dir / "package.json").read_bytes() == (package_dir / "package.json").read_bytes()
    for chunk in first["chunks"]:
        assert ((second_dir / chunk["name"]).read_bytes()
                == (package_dir / chunk["name"]).read_bytes())
    after = {path.relative_to(source): path.read_bytes()
             for path in source.rglob("*") if path.is_file()}
    assert after == before
    assert assets.DATASET_ROOT.name == "vcln"


def test_repository_package_matches_imported_clean_val():
    if not assets.DATASET_ROOT.is_dir():
        pytest.skip("clean val 尚未从受控分块包导入")
    package = assets._load_package()
    assert assets.verify_archive(package)["archive_sha256"] == package["archive_sha256"]
    assert assets.verify_extracted(package)["file_count"] == package["file_count"]
    sources = json.loads((assets.PACKAGE_DIR / "SOURCES.json").read_text(encoding="utf-8"))
    assert sources["verification"] == {
        key: package[key] for key in
        ("archive_sha256", "tree_sha256", "val_images", "val_labels", "val_instances")
    }


@pytest.mark.parametrize("archive_name", [
    "../escape.zip", "/tmp/escape.zip", "dir/val.zip", "val.txt", "C:escape.zip",
])
def test_package_rejects_unsafe_archive_name(vision_package, archive_name):
    _, package_dir, data = vision_package
    data["archive_name"] = archive_name
    (package_dir / "package.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="archive_name"):
        assets._load_package(package_dir / "package.json")


def test_assemble_hash_failure_does_not_clobber_destination(vision_package, tmp_path):
    _, package_dir, data = vision_package
    data["archive_sha256"] = "0" * 64
    destination = tmp_path / "existing.zip"
    destination.write_bytes(b"keep-old-archive")
    with pytest.raises(ValueError, match="重组归档 SHA-256"):
        assets._assemble(data, destination, package_dir)
    assert destination.read_bytes() == b"keep-old-archive"
    assert not list(tmp_path.glob("existing.zip.*.tmp"))


@pytest.mark.parametrize("kind", ["duplicate", "symlink"])
def test_verify_archive_rejects_duplicate_and_symlink(vision_package, tmp_path, monkeypatch, kind):
    _, package_dir, data = vision_package
    archive = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        name = "datasets/vision/images/val/a.jpg"
        info = zipfile.ZipInfo(name)
        if kind == "symlink":
            info.external_attr = 0o120777 << 16
        zf.writestr(info, b"target")
        if kind == "duplicate":
            zf.writestr(name, b"duplicate")
    monkeypatch.setattr(assets, "_assemble", lambda *a, **k: shutil.copyfile(archive, a[1]))
    with pytest.raises(ValueError, match="重复文件|符号链接"):
        assets.verify_archive(data, package_dir)


def test_pack_and_verify_do_not_follow_source_symlink(vision_package):
    source, _, _ = vision_package
    target = source / "outside.jpg"
    target.write_bytes(b"outside")
    link = source / "images" / "val" / "link.jpg"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("当前平台不允许创建符号链接")
    with pytest.raises(ValueError, match="符号链接"):
        assets._dataset_files(source)


@pytest.mark.parametrize("kind,split", [("images", "images"), ("val", "images"),
                                        ("images", "labels"), ("val", "labels")])
def test_pack_and_verify_reject_source_directory_symlink(vision_package, kind, split):
    source, _, _ = vision_package
    directory = source / split
    if kind == "val":
        directory = directory / "val"
    outside = source.parent / f"outside-{split}-{kind}"
    shutil.move(str(directory), str(outside))
    try:
        directory.symlink_to(outside, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("当前平台不允许创建符号链接")
        # Windows 未开开发者模式时 symlink 需特权；目录联接点同样落到拒绝分支。
        _make_junction(directory, outside)
    with pytest.raises(ValueError, match="符号链接|目录联接点"):
        assets._dataset_files(source)


def test_dataset_files_reject_windows_junction(vision_package):
    source, _, _ = vision_package
    directory = source / "images" / "val"
    outside = source.parent / "outside-junction"
    shutil.move(str(directory), str(outside))
    (outside / "external.jpg").write_bytes(b"outside")
    _make_junction(directory, outside)
    with pytest.raises(ValueError, match="符号链接或目录联接点"):
        assets._dataset_files(source)


@pytest.mark.parametrize("kind", ["root", "images"])
def test_import_refuses_target_junction_without_touching_external(vision_package,
                                                                  tmp_path, kind):
    _, package_dir, _ = vision_package
    root = tmp_path / "clone" / "datasets" / "vision"
    outside = tmp_path / "outside-target"
    external_val = outside / "val" if kind == "root" else outside
    external_val.mkdir(parents=True)
    marker = external_val / "marker.jpg"
    marker.write_bytes(b"keep")
    if kind == "root":
        root.parent.mkdir(parents=True)
        _make_junction(root, outside)
    else:
        root.mkdir(parents=True)
        _make_junction(root / "images", outside)
    with pytest.raises(ValueError, match="符号链接或目录联接点|已存在"):
        assets.import_validation(package_dir=package_dir, root=root)
    assert marker.read_bytes() == b"keep"
    assert not (external_val / "a.jpg").exists()


def test_import_does_not_stage_when_target_parent_is_a_junction(vision_package,
                                                                tmp_path, monkeypatch):
    _, package_dir, _ = vision_package
    root = tmp_path / "clone" / "datasets" / "vision"
    root.parent.mkdir(parents=True)
    outside = tmp_path / "outside-parent"
    outside.mkdir()
    previous = root.parent.with_name("datasets-original")
    os.replace(root.parent, previous)
    _make_junction(root.parent, outside)
    monkeypatch.setattr(assets, "_extract", lambda *a, **k: pytest.fail("不应开始暂存"))
    with pytest.raises(ValueError, match="符号链接或目录联接点"):
        assets.import_validation(package_dir=package_dir, root=root)
    assert list(outside.iterdir()) == []


def test_verify_cli_does_not_depend_on_active_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(assets, "verify_archive", lambda: {
        "archive_bytes": 0, "archive_sha256": "0" * 64,
    })
    monkeypatch.setattr(assets, "verify_extracted", lambda **k: {
        "file_count": 0, "tree_sha256": "0" * 64,
    })
    assert assets.main(["verify"]) == 0


def test_pack_cli_rejects_external_root(tmp_path):
    assert assets.main(["pack", "--root", str(tmp_path / "external")]) == 1


def test_repository_package_rejects_external_root(tmp_path, monkeypatch):
    controlled = tmp_path / "controlled"
    monkeypatch.setattr(assets, "PACKAGE_DIR", controlled)
    with pytest.raises(ValueError, match="只能从 datasets/vcln"):
        assets.pack_validation(output=controlled, root=tmp_path / "external")
