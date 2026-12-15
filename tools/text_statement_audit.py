# -*- coding: utf-8 -*-
"""陈述级穷举审计（数量级版）：把「文本里的硬事实是否仍为真」从抽样变成全库逐条核验。

对 53 份 agent-facing 文档里每一条可机器验证的陈述做确定性判定：
  - 反引号内的文件路径引用 -> 文件是否存在
  - GPIO 数字 -> 是否在 `pins.py` 可执行分配表（仅 docs/02）
  - `python tools/xxx.py` 命令 -> 脚本是否存在
输出「覆盖点 / 命中 / 断链 / 不计(本地归档通配)」账本；--check 时断链或命令缺失即 FAIL。

与 ablation_probe.py 的分工：
  ablation 回答「哪些文本值得占上下文」（成本/可发现性，抽样任务）；
  本脚本回答「文本里的硬事实是否仍为真」（穷举引用/引脚/命令，确定性）。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent      # 02_项目代码/kitchen
REPO = ROOT.parent.parent                          # kitchen-system 仓库根
DOCS = ROOT / "docs"
DOC3 = REPO / "03_设计文档"
L0 = REPO / "00_当前状态.md"
sys.path.insert(0, str(ROOT / "src"))

INLINE = re.compile(r"`([^`\n]+)`")
FILE_REF = re.compile(
    r"^([\w./\-]+\.(?:py|json|md|sql|ya?ml|sh|ps1|js|vue|css|html|jsonl|woff2|ino|db|pt))$")
CMD = re.compile(r"\bpython\s+((?:tools|04_生成脚本)/[\w./\-]+\.py)")
GPIO = re.compile(r"GPIO\s?(\d{1,2})")
LOCAL_PREF = ("05_系统记录/", "毕设项目/", "99_归档/", ".local/", "04_生成脚本/", "var/", "proj/", "../")
HAN = re.compile(r"[\u4e00-\u9fff]")
#: 精确拼接候选 + 片段路径（如 `hal/pins.py`）的后缀搜索根
BASE_DIRS = [Path(""), Path("src/kitchen"), Path("scenarios"), Path("fixtures"),
             Path("web"), Path("web/src"), Path("miniapp"), Path("firmware"),
             Path("migrations"), Path("tests"), Path("deploy"), Path("tools"), Path("docs")]
SEARCH_ROOTS = [Path("src"), Path("fixtures"), Path("web"), Path("miniapp"), Path("scenarios"),
                Path("migrations"), Path("tests"), Path("deploy"), Path("tools"),
                Path("firmware"), Path("docs")]
#: 运行时产物 / 训练证据 / 一次性备份：随运行生成或被清理，不作为「文档失效」判据
RUNTIME = re.compile(
    r"(\.jsonl$|^runs/|/runs/|^ai_burden_baseline\.json$|^\d\d_[^/]+\.json$|^meta\.json$|theme\.legacy\.css$)")


def _docs() -> list[Path]:
    out = [L0]
    out += sorted(DOCS.glob("*.md"))
    out += sorted(DOC3.glob("*.md"))
    return [p for p in out if p.is_file()]


def _resolve(ref: str, doc: Path) -> str:
    """判定引用意图是否存在：精确拼接优先，其次按片段路径后缀搜索。"""
    if "*" in ref or "<" in ref or ">" in ref:
        return "wildcard"
    if HAN.search(ref) or any(ref.startswith(p) for p in LOCAL_PREF):
        return "local"          # 中文名/本地资料/归档：不在提交仓库解析
    if RUNTIME.search(ref):
        return "local"          # 运行时产物/训练证据：随运行生成，不算文档失效
    bases = [REPO] + [ROOT / b for b in BASE_DIRS] + [DOC3, doc.parent]
    for base in bases:
        try:
            if (base / ref).resolve().is_file():
                return "hit"
        except OSError:
            pass
    # 片段路径（如 `gateway.py` / `hal/pins.py`）：在受限源码根下按后缀搜索
    for rel in SEARCH_ROOTS:
        root = ROOT / rel
        if not root.is_dir():
            continue
        try:
            if any(root.rglob(ref)):
                return "hit"
        except OSError:
            pass
    return "broken"


def audit() -> dict:
    refs = hits = broken = local = wild = 0
    broken_list: list[str] = []
    cmds = cmd_missing = 0
    cmd_missing_list: list[str] = []
    for doc in _docs():
        text = doc.read_text(encoding="utf-8", errors="replace")
        for ih in INLINE.finditer(text):
            m = FILE_REF.match(ih.group(1).strip())
            if not m:
                continue
            refs += 1
            cls = _resolve(m.group(1), doc)
            if cls == "broken" and any(
                    k in text[ih.end():ih.end() + 24]
                    for k in ("已移除", "已删除", "已归档", "已废弃", "临时脚本")):
                cls = "local"        # 文档已显式标注「已移除」→ 历史引用，不算活跃失效
            if cls == "hit":
                hits += 1
            elif cls == "broken":
                broken += 1
                broken_list.append(f"{doc.relative_to(REPO)}: `{m.group(1)}`")
            elif cls == "local":
                local += 1
            else:
                wild += 1
        for m in CMD.finditer(text):
            cmds += 1
            if not (ROOT / m.group(1)).is_file():
                cmd_missing += 1
                cmd_missing_list.append(f"{doc.relative_to(REPO)}: {m.group(1)}")

    gpio_total = gpio_absent = 0
    gpio_lines: list[str] = []
    pin_file = DOCS / "02_硬件清单与GPIO分配.md"
    gpios: set[int] = set()
    try:
        from kitchen.hal import pins
        gpios = {u.gpio for u in pins.PIN_PLAN}
    except Exception as exc:  # noqa: BLE001 - 审计工具，载入失败要显式告知
        print(f"  [warn] 无法载入 pins：{exc}", file=sys.stderr)
    if pin_file.is_file() and gpios:
        for i, line in enumerate(pin_file.read_text(encoding="utf-8").splitlines(), 1):
            for g in GPIO.findall(line):
                gpio_total += 1
                if int(g) not in gpios:
                    gpio_absent += 1
                    gpio_lines.append(f"{pin_file.name}:{i} GPIO{g}")

    return {
        "refs": refs, "hits": hits, "broken": broken, "local": local, "wildcard": wild,
        "broken_list": broken_list, "cmds": cmds, "cmd_missing": cmd_missing,
        "cmd_missing_list": cmd_missing_list,
        "gpio_total": gpio_total, "gpio_absent": gpio_absent, "gpio_lines": gpio_lines,
    }


def main() -> int:
    r = audit()
    total = r["refs"] + r["cmds"] + r["gpio_total"]
    decidable = r["hits"] + r["broken"] + r["cmds"] + r["gpio_total"]
    print("# 陈述级穷举审计账本\n")
    print(f"- 路径引用（出现）：{r['refs']} ｜ 命中 {r['hits']} / 断链 {r['broken']} / "
          f"本地归档 {r['local']} / 通配 {r['wildcard']}")
    print(f"- 命令引用：{r['cmds']} ｜ 缺失脚本 {r['cmd_missing']}")
    print(f"- GPIO（仅 docs/02）：{r['gpio_total']} ｜ 不在 pins.py 集合 {r['gpio_absent']}")
    print(f"- **覆盖核验点合计：{total}**（确定性可判定 {decidable}）")

    if r["broken_list"]:
        print("\n## 断链（路径引用指向不存在的文件）")
        for x in r["broken_list"][:60]:
            print(" -", x)
        if len(r["broken_list"]) > 60:
            print(f" ... 共 {len(r['broken_list'])} 条")
    if r["cmd_missing_list"]:
        print("\n## 命令缺失")
        for x in r["cmd_missing_list"][:30]:
            print(" -", x)
    if r["gpio_lines"]:
        print("\n## GPIO 不在 pins.py（需人工确认是否历史/说明语境）")
        for x in r["gpio_lines"][:30]:
            print(" -", x)

    if "--check" in sys.argv:
        bad = r["broken"] + r["cmd_missing"]
        print(f"\ntext_statement_audit: {'FAIL' if bad else 'OK'}（断链 {r['broken']} / 缺命令 {r['cmd_missing']}）")
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())