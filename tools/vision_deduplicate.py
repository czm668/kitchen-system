# -*- coding: utf-8 -*-
"""按图片字节 SHA-256 确定性清分 YOLO 数据集（仅标准库）。

同一哈希跨 split 时固定保留 test，其次 val，train；同一 split 内重复全部保留。
图片和对应标签一起进入新数据集，源数据集只读。默认使用短目录名 datasets/vcln，
避免 Windows MAX_PATH。

    python tools/vision_deduplicate.py scan
    python tools/vision_deduplicate.py build --force

审计不包含时间戳或临时目录名；相同源数据重复构建得到相同清单和 YAML。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kitchen.vision.models import CLASSES  # noqa: E402

SRC = ROOT / "datasets" / "vision"
DST = ROOT / "datasets" / "vcln"
YAML = ROOT / "fixtures" / "vision_dataset_clean.yaml"
AUDIT = ROOT / "var" / "vision_deduplicate" / "audit.json"
SPLITS = ("train", "val", "test")
PRIORITY = {"test": 0, "val": 1, "train": 2}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}

__all__ = [
    "scan_dataset", "choose_keep_split", "build_dataset", "dataset_yaml_text",
    "sha256_file", "SRC", "DST", "YAML", "AUDIT",
]


def _lp(path: Path) -> str:
    """Windows 长路径前缀；所有源/目标文件操作统一经过这里。"""
    value = str(path.absolute())
    if os.name == "nt" and not value.startswith("\\\\"):
        value = "\\\\?\\" + value
    return value


def sha256_file(path: Path | str) -> str:
    digest = hashlib.sha256()
    with open(_lp(Path(path)), "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8", newline="\n")
    os.replace(_lp(temporary), _lp(path))


def _tree_digest(records: list[dict], hash_key: str) -> str:
    digest = hashlib.sha256()
    for row in sorted(records, key=lambda item: item["path"]):
        digest.update(row["path"].encode("utf-8"))
        digest.update(b"\0")
        digest.update(row[hash_key].encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def choose_keep_split(splits: list[str] | tuple[str, ...] | set[str]) -> str:
    """返回跨 split 同字节组的固定保留方；同 split 组也返回该 split。"""
    if not splits or any(split not in PRIORITY for split in splits):
        raise ValueError(f"非法 split：{splits}")
    return min(splits, key=lambda split: PRIORITY[split])


def _label_for(image: Path, root: Path) -> Path:
    return root / "labels" / image.parent.name / f"{image.stem}.txt"


def _instance_counts(root: Path, files: list[dict]) -> dict[str, int]:
    counts = {name: 0 for name in CLASSES}
    for row in files:
        label = root / "labels" / row["split"] / f"{Path(row['path']).stem}.txt"
        with open(_lp(label), encoding="utf-8", errors="strict") as fh:
            for line in fh:
                text = line.strip()
                if not text or text.startswith("#"):
                    continue
                class_id = int(text.split()[0])
                if not 0 <= class_id < len(CLASSES):
                    raise ValueError(f"标签类别越界：{label} class_id={class_id}")
                counts[CLASSES[class_id]] += 1
    return counts


def scan_dataset(source: Path) -> dict:
    """扫描源数据集并计算每个文件的确定性 keep/remove 动作。

    同 split 内重名 stem（即使后缀不同）拒绝，避免标签归属不确定。
    每张图片必须有且只有一个对应标签；额外标签也拒绝。
    """
    source = Path(source)
    if not source.is_dir():
        raise FileNotFoundError(f"源数据集不存在：{source}")
    files: list[dict] = []
    label_paths: set[str] = set()
    seen_stems: set[tuple[str, str]] = set()
    source_counts: dict[str, int] = {}
    for split in SPLITS:
        images_dir = source / "images" / split
        labels_dir = source / "labels" / split
        if not images_dir.is_dir() or not labels_dir.is_dir():
            raise FileNotFoundError(f"源数据集缺少 split 目录：{images_dir} / {labels_dir}")
        label_paths.update(path.relative_to(source).as_posix()
                           for path in labels_dir.glob("*.txt") if path.is_file())
        count = 0
        for image in sorted(images_dir.iterdir(), key=lambda path: path.name):
            if not image.is_file() or image.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            key = (split, image.stem)
            if key in seen_stems:
                raise ValueError(f"同 split 图片 stem 冲突：{split}/{image.stem}")
            seen_stems.add(key)
            label = _label_for(image, source)
            if not label.is_file():
                raise FileNotFoundError(f"图片缺少对应标签：{image}")
            relative = image.relative_to(source).as_posix()
            files.append({
                "sha256": sha256_file(image),
                "split": split,
                "name": image.name,
                "path": relative,
                "label": label.relative_to(source).as_posix(),
                "label_sha256": sha256_file(label),
            })
            count += 1
        source_counts[split] = count

    referenced_labels = {row["label"] for row in files}
    extra_labels = sorted(label_paths - referenced_labels)
    if extra_labels:
        raise ValueError(f"存在无对应图片的标签：{extra_labels[:3]}")

    by_hash: dict[str, list[dict]] = {}
    for row in files:
        by_hash.setdefault(row["sha256"], []).append(row)
    groups: list[dict] = []
    removed_counts = {split: 0 for split in SPLITS}
    for digest, members in sorted(by_hash.items()):
        members = sorted(members, key=lambda row: (PRIORITY[row["split"]], row["path"]))
        if len(members) < 2:
            continue
        splits = sorted({row["split"] for row in members}, key=lambda split: PRIORITY[split])
        keep_split = choose_keep_split(splits)
        for row in members:
            row["action"] = "keep" if row["split"] == keep_split else "remove"
            if row["action"] == "remove":
                removed_counts[row["split"]] += 1
        label_hashes = sorted({row["label_sha256"] for row in members})
        groups.append({
            "sha256": digest,
            "splits": splits,
            "cross_split": len(splits) > 1,
            "keep_split": keep_split,
            "same_split_duplicates_retained": len(splits) == 1,
            "label_sha256_conflict": len(label_hashes) > 1,
            "files": members,
        })

    kept = [row for row in files if row.get("action") != "remove"]
    clean_counts = {split: sum(row["split"] == split for row in kept) for split in SPLITS}
    combinations = Counter(
        "+".join(split for split in SPLITS if split in group["splits"])
        for group in groups if group["cross_split"]
    )
    cross_groups = [group for group in groups if group["cross_split"]]
    return {
        "schema": "vision-dedup-scan-v1",
        "algorithm": "image-byte-sha256",
        "priority": ["test", "val", "train"],
        "source_counts": source_counts,
        "removed_counts": removed_counts,
        "removed_label_counts": dict(removed_counts),
        "clean_counts": clean_counts,
        "clean_label_counts": dict(clean_counts),
        "cross_split_duplicate_groups": len(cross_groups),
        "cross_split_combinations": dict(sorted(combinations.items())),
        "within_split_duplicate_groups": sum(not group["cross_split"] for group in groups),
        "label_hash_conflict_groups": sum(group["label_sha256_conflict"] for group in groups),
        "source_images_tree_sha256": _tree_digest(files, "sha256"),
        "source_labels_tree_sha256": _tree_digest(files, "label_sha256"),
        "clean_images_tree_sha256": _tree_digest(kept, "sha256"),
        "clean_labels_tree_sha256": _tree_digest(kept, "label_sha256"),
        "source_class_instances": _instance_counts(source, files),
        "clean_class_instances": _instance_counts(source, kept),
        "duplicate_groups": groups,
        "files": files,
    }


def dataset_yaml_text() -> str:
    names = "\n".join(f"  {index}: {name}" for index, name in enumerate(CLASSES))
    return (
        "# 由 tools/vision_deduplicate.py 生成，勿手改。\n"
        "# 图片字节 SHA-256 清分：test > val > train；同 split 重复保留。\n"
        "path: datasets/vcln\n"
        "train: images/train\n"
        "val: images/val\n"
        "test: images/test\n\n"
        f"names:\n{names}\n"
    )


def _link_or_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(_lp(source), _lp(destination))
    except OSError:
        shutil.copy2(_lp(source), _lp(destination))
    if sha256_file(source) != sha256_file(destination):
        raise RuntimeError(f"复制后 SHA-256 不一致：{destination}")


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def build_dataset(*, source: Path = SRC, destination: Path = DST,
                  yaml_path: Path = YAML, audit_path: Path = AUDIT,
                  force: bool = False) -> dict:
    """构建清分数据集和确定性审计；绝不写入 source。"""
    source, destination = Path(source), Path(destination)
    yaml_path, audit_path = Path(yaml_path), Path(audit_path)
    if source == destination or _inside(destination, source):
        raise ValueError("目标数据集不得位于源数据集内")
    if _inside(yaml_path, source) or _inside(audit_path, source):
        raise ValueError("YAML/审计不得写入源数据集")
    if destination.exists() and not force:
        raise FileExistsError(f"目标已存在：{destination}；确认后使用 --force")

    scan = scan_dataset(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".vcln-", dir=destination.parent))
    try:
        for split in SPLITS:
            (staging / "images" / split).mkdir(parents=True)
            (staging / "labels" / split).mkdir(parents=True)
        for row in scan["files"]:
            if row.get("action") == "remove":
                continue
            split = row["split"]
            name = row["name"]
            _link_or_copy(source / row["path"], staging / "images" / split / name)
            _link_or_copy(source / row["label"], staging / "labels" / split / f"{Path(name).stem}.txt")
        # 目标重建后再次全量扫描，门禁不能只验证构建计划。
        target_scan = scan_dataset(staging)
        if target_scan["cross_split_duplicate_groups"]:
            raise RuntimeError("清分目标仍含跨 split 重复，拒绝发布")
        if target_scan["clean_counts"] != scan["clean_counts"]:
            raise RuntimeError("清分目标计数与计划不一致")
        if destination.exists():
            shutil.rmtree(_lp(destination))
        # Windows 上刚删完的目标目录会被杀毒/索引短暂占用，os.replace
        # 偶发 WinError 5（全量 CI 第三次挂在此处）。与 state.py 的
        # _persist_event_seq / vision_assets.py 同口径：只捕 PermissionError，
        # 最多 5 次、退避 0.02/0.04/0.08/0.1/0.1（总 0.24s），耗尽抛原异常。
        delay = 0.02
        for attempt in range(5):
            try:
                os.replace(_lp(staging), _lp(destination))
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.1)
    finally:
        if staging.exists():
            shutil.rmtree(_lp(staging))

    yaml_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = yaml_path.with_name(yaml_path.name + ".tmp")
    temporary.write_text(dataset_yaml_text(), encoding="utf-8", newline="\n")
    os.replace(_lp(temporary), _lp(yaml_path))

    audit = {key: value for key, value in scan.items() if key != "files"}
    audit.update({
        "source": "datasets/vision",
        "destination": "datasets/vcln",
        "yaml": "fixtures/vision_dataset_clean.yaml",
        "yaml_sha256": sha256_file(yaml_path),
        "target_cross_split_duplicates": target_scan["cross_split_duplicate_groups"],
        "target_images_tree_sha256": target_scan["clean_images_tree_sha256"],
        "target_labels_tree_sha256": target_scan["clean_labels_tree_sha256"],
        "source_unchanged": True,
    })
    _json_write(audit_path, audit)
    return {
        "source_counts": scan["source_counts"],
        "removed_counts": scan["removed_counts"],
        "removed_label_counts": scan["removed_label_counts"],
        "clean_counts": scan["clean_counts"],
        "clean_label_counts": scan["clean_label_counts"],
        "cross_split_duplicate_groups": scan["cross_split_duplicate_groups"],
        "cross_split_combinations": scan["cross_split_combinations"],
        "within_split_duplicate_groups": scan["within_split_duplicate_groups"],
        "source_class_instances": scan["source_class_instances"],
        "clean_class_instances": scan["clean_class_instances"],
        "source_images_tree_sha256": scan["source_images_tree_sha256"],
        "source_labels_tree_sha256": scan["source_labels_tree_sha256"],
        "yaml_sha256": audit["yaml_sha256"],
        "audit": str(audit_path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="YOLO 图片字节确定性清分")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("scan", help="只扫描并输出摘要")
    build = sub.add_parser("build", help="构建 datasets/vcln、clean YAML 和审计")
    build.add_argument("--force", action="store_true", help="重建已存在的清分目标")
    args = parser.parse_args(argv)
    try:
        if args.command == "scan":
            scan = scan_dataset(SRC)
            result = {key: value for key, value in scan.items()
                      if key not in ("files", "duplicate_groups")}
        else:
            result = build_dataset(force=args.force)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"清分失败：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
