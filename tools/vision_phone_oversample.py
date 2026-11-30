# -*- coding: utf-8 -*-
"""phone 类过采样数据集构建（v4 微调的数据侧准备）。

## 为什么需要它

v2/v3 两次独立微调证明：phone 只有 60 个 train 框、摊在 21164 张图里
（0.28%），类信号太弱，模型基本不输出 phone（AP50 0.0 / 0.01）。
正路是补更多真实 phone 数据，但毕设条件下无法真机实拍、公开集被代理拦截。
本工具走次优但诚实的路：**把已有的 58 张含 phone 训练图放大 N 倍**，
让 phone 在图层面的出现率从 0.28% 提到约 2.7%，再微调。这不是变出新数据，
而是把弱信号放大到微调可学的量级——成败由预声明判据裁决，不事后挑数。

## 设计原则（对齐 vision_kitchen_merge.py 的门禁模式）

1. **不碰原数据集**：   `datasets/vision/` 只读。新数据集在 `datasets/vpo/`（短名，规避 Windows
   MAX_PATH），用 NTFS 硬链接复用原图（不占空间、不改字节），
   phone 副本是独立新文件。回滚只删新目录，原数据零风险。
2. **val / test 冻结**：这三个 split 全部硬链接自原数据集，sha256 校验一致；
   test 永不参与过采样（保持 truly held-out）。
3. **HOLD 门禁**：`var/phone_oversample/HOLD` 存在时 `build` 拒绝执行，
   防止评测进行中数据集被改。
4. **审计可复现**：`var/phone_oversample/audit.json` 记录每个副本的来源、
   源 sha256、phone 框数，以及各 split 的计数。

## 用法

    python tools/vision_phone_oversample.py build --times 10
    python tools/vision_phone_oversample.py status
    python tools/vision_phone_oversample.py rollback        # 完全还原

纯函数（`find_phone_images` / `plan_oversample` / `parse_label_lines`）不依赖
第三方库，`tests/test_vision_phone_oversample.py` 直接单测；build/rollback
只用标准库，系统 Python 即可运行（不需要 torch/ultralytics）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kitchen.vision.models import CLASSES                            # noqa: E402

SRC = ROOT / "datasets" / "vcln"
#: 清分源为 datasets/vcln（test > val > train，同 split 重复保留）。
#: 目标目录刻意用短名：源单文件名已达 177 字符（绝对路径 251），
#: 目录名再长就会顶破 Windows MAX_PATH(260)。长路径前缀在 _lp() 统一处理。
DST = ROOT / "datasets" / "vpo"
STAGE = ROOT / "var" / "phone_oversample"
HOLD = STAGE / "HOLD"
AUDIT = STAGE / "audit.json"
NEW_YAML = ROOT / "fixtures" / "vision_dataset_phone_os.yaml"
PHONE_ID = CLASSES.index("phone")            # 5，不再手写魔数

__all__ = [
    "find_phone_images", "plan_oversample", "parse_label_lines",
    "scan_image_duplicates", "build", "rollback", "status",
]

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}


# ------------------------------------------------------------------ 纯函数
def parse_label_lines(text: str) -> list[list[float]]:
    """解析 YOLO 标注文本，返回每行 [cls, xc, yc, w, h]（忽略空行/注释）。

    注意：标注文件是 5 字段且 cls 在第一位；这与推理输出
    `[xc, yc, w, h, conf, cls]` 的 6 字段格式**不同**，不要混用。
    """
    rows: list[list[float]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        try:
            rows.append([float(v) for v in parts[:5]])
        except ValueError:
            continue
    return rows


def find_phone_images(labels_dir: Path, *, phone_id: int = PHONE_ID) -> dict[str, int]:
    """扫描标签目录，返回 {图片 stem: phone 框数}（只含有 phone 的图）。"""
    found: dict[str, int] = {}
    if not labels_dir.is_dir():
        return found
    for label in sorted(labels_dir.glob("*.txt")):
        rows = parse_label_lines(label.read_text(encoding="utf-8", errors="replace"))
        n = sum(1 for r in rows if len(r) >= 5 and int(r[0]) == phone_id)
        if n:
            found[label.stem] = n
    return found


def plan_oversample(phone_images: dict[str, int], times: int) -> list[tuple[str, str, int]]:
    """生成副本计划 [(新 stem, 源 stem, 源 phone 框数), ...]。

    `times` 是 phone 图放大后的总倍数；times=10 表示 58 张 → 580 张，
    即每张额外复制 times-1 份。原图已在训练集，不重复计入。
    """
    if times < 2:
        raise ValueError(f"times 必须 ≥2，收到 {times}")
    out: list[tuple[str, str, int]] = []
    for stem, boxes in sorted(phone_images.items()):
        for i in range(1, times):
            out.append((f"pos{i}_{stem}", stem, boxes))
    return out


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(_lp(path), "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_image_duplicates(dataset_root: Path) -> dict:
    """按图片字节 SHA-256 找重复；train 内部重复允许，跨 split 重复不允许。"""
    by_hash: dict[str, list[dict]] = {}
    for split in ("train", "val", "test"):
        images_dir = dataset_root / "images" / split
        if not images_dir.is_dir():
            continue
        for path in sorted(images_dir.iterdir()):
            if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            digest = _sha256(path)
            by_hash.setdefault(digest, []).append({
                "split": split,
                "name": path.name,
                "path": path.relative_to(dataset_root).as_posix(),
            })
    groups: list[dict] = []
    for digest, files in sorted(by_hash.items()):
        if len(files) < 2:
            continue
        splits = sorted({row["split"] for row in files})
        groups.append({
            "sha256": digest,
            "splits": splits,
            "cross_split": len(splits) > 1,
            "files": files,
        })
    return {
        "split_counts": {
            split: sum(row["split"] == split for rows in by_hash.values() for row in rows)
            for split in ("train", "val", "test")
        },
        "duplicate_groups": groups,
        "cross_split_duplicates": [g for g in groups if g["cross_split"]],
        "within_train_duplicates": [
            g for g in groups
            if not g["cross_split"] and g["splits"] == ["train"]
        ],
    }


def _duplicate_error(groups: list[dict]) -> str:
    details = []
    for group in groups:
        files = ", ".join(f"{row['split']}/{row['name']}" for row in group["files"])
        details.append(f"{group['sha256'][:12]}: {files}")
    return "检测到跨 split 重复图片内容，拒绝构建：" + "；".join(details)


def _write_duplicate_failure_audit(*, source: Path, duplicates: dict, error: str,
                                   target_duplicates: dict | None = None) -> None:
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": str(source.relative_to(ROOT)) if source.is_relative_to(ROOT) else str(source),
        "ok": False,
        "error": error,
        **duplicates,
    }
    if target_duplicates is not None:
        payload["target_duplicate_check"] = target_duplicates
    AUDIT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _find_image(stem: str, images_dir: Path) -> Path | None:
    for suffix in (".jpg", ".jpeg", ".png"):
        candidate = images_dir / f"{stem}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def _lp(path: Path) -> str:
    """Windows 长路径前缀：让 260 字符以上的文件名也能 link/copy。"""
    s = str(path.absolute())
    if os.name == "nt":
        if not s.startswith("\\\\"):
            s = "\\\\?\\" + s
    return s


def _link_or_copy(src: Path, dst: Path) -> str:
    """优先硬链接（不占空间），跨卷则降级为复制。返回 'link' / 'copy'。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(_lp(src), _lp(dst))
        return "link"
    except OSError:
        shutil.copy2(_lp(src), _lp(dst))
        return "copy"


def _link_split(split: str) -> dict:
    """把一个 split 全量硬链接到新数据集。

    源图字节已在 build 前按 SHA-256 全量扫描并拒绝跨 split 重复；这里只在
    跨卷降级为复制时抽检标签，避免 2 万+ 文件重复读盘。
    """
    src_img = SRC / "images" / split
    src_lbl = SRC / "labels" / split
    dst_img = DST / "images" / split
    dst_lbl = DST / "labels" / split
    n_img = n_lbl = n_copied = 0
    mismatches: list[str] = []
    for img in sorted(src_img.iterdir()) if src_img.is_dir() else []:
        if img.suffix.lower() not in (".jpg", ".jpeg", ".png"):
            continue
        how = _link_or_copy(img, dst_img / img.name)
        n_copied += (how == "copy")
        n_img += 1
        label = src_lbl / f"{img.stem}.txt"
        if label.is_file():
            _link_or_copy(label, dst_lbl / label.name)
            n_lbl += 1
            if _sha256(label) != _sha256(dst_lbl / label.name):
                mismatches.append(label.name)
    if mismatches:
        raise RuntimeError(f"{split} 标签复制后 SHA-256 不一致：{mismatches[:3]}")
    return {"images": n_img, "labels": n_lbl,
            "copied_instead_of_linked": n_copied, "sha256_mismatch": mismatches}


# ------------------------------------------------------------------ 命令
def build(*, times: int = 10, force: bool = False) -> dict:
    """构建过采样数据集。HOLD 存在时拒绝；已存在时需 --force（先 rollback）。"""
    if HOLD.exists() and not force:
        raise RuntimeError(f"HOLD 门禁存在，拒绝 build：{HOLD}（确认后删除或加 --force）")
    if not SRC.is_dir():
        raise RuntimeError(f"源数据集不存在：{SRC}")
    duplicates = scan_image_duplicates(SRC)
    if duplicates["cross_split_duplicates"]:
        error = _duplicate_error(duplicates["cross_split_duplicates"])
        _write_duplicate_failure_audit(source=SRC, duplicates=duplicates, error=error)
        raise RuntimeError(error)
    # --force 只能重建干净目标，绝不能绕过目标污染检查。
    if DST.is_dir():
        target_duplicates = scan_image_duplicates(DST)
        if target_duplicates["cross_split_duplicates"]:
            error = _duplicate_error(target_duplicates["cross_split_duplicates"])
            _write_duplicate_failure_audit(
                source=SRC, duplicates=duplicates, error=error,
                target_duplicates=target_duplicates,
            )
            raise RuntimeError("目标数据集已被污染，拒绝覆盖或重建：" + error)
    phone = find_phone_images(SRC / "labels" / "train")
    if not (30 <= len(phone) <= 200):
        raise RuntimeError(f"源 train phone 图数量异常（{len(phone)}），拒绝 build，人工核对")
    if DST.exists() and not force:
        raise RuntimeError(f"目标数据集已存在：{DST}（先 rollback 或加 --force）")

    if DST.exists():
        shutil.rmtree(DST)

    plan = plan_oversample(phone, times)
    copies: list[dict] = []
    for new_stem, src_stem, boxes in plan:
        src_img = _find_image(src_stem, SRC / "images" / "train")
        src_lbl = SRC / "labels" / "train" / f"{src_stem}.txt"
        if src_img is None or not src_lbl.is_file():
            raise RuntimeError(f"phone 源图/标注缺失：{src_stem}")
        dst_img = DST / "images" / "train" / f"{new_stem}{src_img.suffix}"
        dst_lbl = DST / "labels" / "train" / f"{new_stem}.txt"
        # 副本必须是独立文件，不能硬链接（否则改标注会影响原图）
        dst_img.parent.mkdir(parents=True, exist_ok=True)
        dst_lbl.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_lp(src_img), _lp(dst_img))
        shutil.copy2(_lp(src_lbl), _lp(dst_lbl))
        copies.append({
            "new_stem": new_stem, "source_stem": src_stem,
            "source_sha256": _sha256(src_img), "phone_boxes": boxes,
        })

    splits = {name: _link_split(name) for name in ("train", "val", "test")}
    # train split 的 _link_split 已经把原图全量链接进来，副本在上面单独写入
    train_total = splits["train"]["images"] + len(copies)

    # 构建后再扫实际目标，防止复制/链接过程中的污染或门禁被绕过。
    target_duplicates = scan_image_duplicates(DST)
    if target_duplicates["cross_split_duplicates"]:
        error = _duplicate_error(target_duplicates["cross_split_duplicates"])
        _write_duplicate_failure_audit(
            source=SRC, duplicates=duplicates, error=error,
            target_duplicates=target_duplicates,
        )
        raise RuntimeError("构建后目标校验失败：" + error)

    # 生成新 yaml：names 顺序必须与 CLASSES 一致（复用 vision_train.py 的校验口径）
    names_block = "\n".join(f"  {i}: {name}" for i, name in enumerate(CLASSES))
    NEW_YAML.write_text(
        "# 由 tools/vision_phone_oversample.py 生成，勿手改。\n"
        "# phone 过采样数据集：train 含 phone 图放大 %d 倍，val/test 与清分源逐文件一致。\n"
        "path: datasets/vpo\n"
        "train: images/train\n"
        "val: images/val\n"
        "test: images/test\n\n"
        "names:\n%s\n" % (times, names_block),
        encoding="utf-8",
        newline="\n",
    )

    audit = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": str(SRC.relative_to(ROOT)),
        "destination": str(DST.relative_to(ROOT)),
        "yaml": str(NEW_YAML.relative_to(ROOT)),
        "times": times,
        "phone_id": PHONE_ID,
        "source_phone_images": len(phone),
        "source_phone_boxes": sum(phone.values()),
        "copies": copies,
        "splits": splits,
        "duplicate_check": {
            "ok": True,
            "algorithm": "sha256",
            "source_cross_split_duplicates": duplicates["cross_split_duplicates"],
            "target_cross_split_duplicates": target_duplicates["cross_split_duplicates"],
            "cross_split_duplicates": [],
        },
        "target_duplicate_groups": target_duplicates["duplicate_groups"],
        "duplicate_groups": duplicates["duplicate_groups"],
        "train_images_total": train_total,
        "train_phone_images_total": len(phone) * times,
        "train_phone_ratio": round(len(phone) * times / train_total, 5),
    }
    STAGE.mkdir(parents=True, exist_ok=True)
    AUDIT.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "times": times, "copies": len(copies), "train_images_total": train_total,
        "train_phone_images_total": len(phone) * times,
        "train_phone_ratio": audit["train_phone_ratio"],
        "val": splits["val"], "test": splits["test"], "audit": str(AUDIT.relative_to(ROOT)),
    }


def rollback() -> dict:
    """完全还原：删新数据集、新 yaml、审计。原数据集不受影响。"""
    removed: list[str] = []
    for target in (DST, NEW_YAML, AUDIT):
        if target.is_dir():
            shutil.rmtree(target); removed.append(str(target.relative_to(ROOT)))
        elif target.is_file():
            target.unlink(); removed.append(str(target.relative_to(ROOT)))
    return {"removed": removed, "source_intact": SRC.is_dir()}


def status() -> str:
    lines = [f"源数据集: {SRC} ({'存在' if SRC.is_dir() else '缺失'})",
             f"目标数据集: {DST} ({'存在' if DST.is_dir() else '不存在'})",
             f"门禁 HOLD: {'存在（build 被阻断）' if HOLD.exists() else '无'}",
             f"新 yaml: {NEW_YAML} ({'存在' if NEW_YAML.is_file() else '不存在'})"]
    if AUDIT.is_file():
        a = json.loads(AUDIT.read_text(encoding="utf-8"))
        lines += [f"过采样倍数: {a['times']}×",
                  f"源 phone 图: {a['source_phone_images']} 张 / {a['source_phone_boxes']} 框",
                  f"副本: {len(a['copies'])} 份",
                  f"train 图片总数: {a['train_images_total']}",
                  f"train phone 图: {a['train_phone_images_total']}（占比 {a['train_phone_ratio']:.2%}）",
                  f"val/test 校验不一致: {len(a['splits']['val']['sha256_mismatch'])} / "
                  f"{len(a['splits']['test']['sha256_mismatch'])}"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="phone 过采样数据集构建")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="构建过采样数据集")
    b.add_argument("--times", type=int, default=10, help="phone 图放大倍数（默认 10）")
    b.add_argument("--force", action="store_true", help="忽略 HOLD 且重建已存在的数据集")
    sub.add_parser("rollback", help="删除新数据集，完全还原")
    sub.add_parser("status", help="查看当前状态")
    args = ap.parse_args(argv)

    if args.cmd == "build":
        try:
            print(json.dumps(build(times=args.times, force=args.force),
                             ensure_ascii=False, indent=2))
        except (RuntimeError, ValueError) as exc:
            print(f"✗ {exc}"); return 1
    elif args.cmd == "rollback":
        print(json.dumps(rollback(), ensure_ascii=False, indent=2))
    else:
        print(status())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
