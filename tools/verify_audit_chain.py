# -*- coding: utf-8 -*-
"""校验审计 JSONL 的哈希链完整性（离线，不起服务）。

用法::

    python tools/verify_audit_chain.py                       # 默认 var/api/audit.jsonl
    python tools/verify_audit_chain.py path/to/audit.jsonl

退出码：0 链完整 / 1 发现断点 / 2 文件不存在或不可读。

**能证明**：记录内容与顺序自写入后未被改动。
**不能证明**：尾部截断（删掉最后一行）——那需要外部锚点，脚本会打印链头摘要，
拿它跟另存的锚点比对即可。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from kitchen.api.audit import verify_file  # noqa: E402

DEFAULT_PATH = ROOT / "var" / "api" / "audit.jsonl"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验审计哈希链")
    parser.add_argument("path", nargs="?", default=str(DEFAULT_PATH))
    parser.add_argument("--json", action="store_true", help="只输出 JSON")
    args = parser.parse_args(argv)

    target = Path(args.path)
    if not target.exists():
        print(f"审计文件不存在：{target}")
        return 2
    try:
        result = verify_file(target)
    except OSError as exc:
        print(f"读取失败：{exc}")
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"文件：{target}")
        print(f"已校验记录：{result['checked']}  无哈希历史行：{result['legacy_prefix']}")
        print(f"链头摘要：{result.get('head', '')}")
        if result["ok"]:
            print("结论：链完整（内容与顺序未被改动）")
        else:
            print(f"结论：链断裂 @id={result['first_break_id']} "
                  f"原因={result['reason']}")
            print("提醒：尾部截断无法由链本身发现，请比对链头摘要与外部锚点。")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
