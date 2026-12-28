# -*- coding: utf-8 -*-
"""备份侧车故障注入：只跑临时目录与假命令，不连数据库或生产卷。"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _find_shell() -> str | None:
    if os.name != "nt":
        return shutil.which("sh") or shutil.which("bash")
    # Windows 的 bash.exe 常是无发行版的 WSL 启动器，优先 Git 自带 Bash。
    git = shutil.which("git")
    if git:
        proc = subprocess.run([git, "--exec-path"], capture_output=True, text=True)
        if proc.returncode == 0:
            candidate = Path(proc.stdout.strip()).parents[2] / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    return shutil.which("bash")


SH = _find_shell()
pytestmark = pytest.mark.skipif(SH is None, reason="需要 POSIX shell 运行真实备份脚本")


def _shell_path(path: Path) -> str:
    """Windows 下把临时目录交给 Git Bash；Linux 原样返回。"""
    resolved = path.resolve()
    if os.name != "nt":
        return str(resolved)
    drive, tail = os.path.splitdrive(str(resolved))
    return f"/{drive[0].lower()}{Path(tail).as_posix()}"


def _fake_command(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
    # POSIX 下无执行位就落到 PATH 后续的真实命令，假命令调用记录会静默丢失。
    path.chmod(0o755)


def _seed_old_backups(dest: Path) -> tuple[Path, Path]:
    paths = (dest / "mysql_20000101.sql.gz", dest / "api_var_20000101.tar.gz")
    for path in paths:
        path.write_bytes(b"old")
        old = time.time() - 40 * 86400
        os.utime(path, (old, old))
    return paths


def _run_sidecar(tmp_path: Path, *, fail: str = "", loops: int = 1, old: bool = False,
                 capacity_kb: int = 10 * 1024 * 1024, free_kb: int | None = None,
                 dest_usage_kb: int | None = None, old_file_kb: int | None = None,
                 day: str = "20261122", hour: str = "02", marker_blocked: bool = False):
    dest = tmp_path / "dest"
    source = tmp_path / "source"
    work = tmp_path / "work"
    state = tmp_path / "state"
    bin_dir = tmp_path / "bin"
    for directory in (dest, source / "var", work, state, bin_dir):
        directory.mkdir(parents=True, exist_ok=True)
    if old:
        _seed_old_backups(dest)
    if marker_blocked:
        (dest / ".last_backup_attempt").mkdir()

    _fake_command(bin_dir, "date", '''echo call >> "$TEST_STATE/date.calls"
case "$1" in
  +%H) echo "$TEST_HOUR" ;;
  +%Y%m%d) echo "$TEST_DAY" ;;
  -Iseconds) echo 2026-11-22T02:00:00+08:00 ;;
esac
''')
    dump_action = "exit 1" if fail == "mysqldump" else "echo 'CREATE TABLE probe (id INT);'"
    _fake_command(bin_dir, "mysqldump", f'''echo attempt >> "$TEST_STATE/mysqldump.calls"
{dump_action}
''')
    tar_action = "exit 1" if fail == "tar" else 'printf archive > "$2"'
    _fake_command(bin_dir, "tar", f'''echo attempt >> "$TEST_STATE/tar.calls"
{tar_action}
''')
    _fake_command(bin_dir, "mysql", '''echo "$*" >> "$TEST_STATE/mysql.calls"
echo 0
''')
    _fake_command(bin_dir, "find", '''echo "$*" >> "$TEST_STATE/find.calls"
/usr/bin/find "$@"
''')
    available_kb = capacity_kb if free_kb is None else free_kb
    _fake_command(bin_dir, "df", f'''echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
echo "probe {capacity_kb} 0 {available_kb} 0% /dest"
''')
    _fake_command(bin_dir, "du", f'''if [ "$1" = "-sk" ] && [ "$2" = "$KITCHEN_BACKUP_DEST_DIR" ] && [ -n "${{TEST_DEST_KB:-}}" ]; then
    echo "$TEST_DEST_KB $2"
elif [ "$1" = "-sk" ] && [ -n "${{TEST_OLD_KB:-}}" ]; then
    case "$2" in *20000101*) echo "$TEST_OLD_KB $2" ;; *) /usr/bin/du "$@" ;; esac
else
    /usr/bin/du "$@"
fi
''')
    _fake_command(bin_dir, "sleep", "exit 0\n")

    env = os.environ.copy()
    env.update({
        "PATH": f"{_shell_path(bin_dir)}{os.pathsep}{env['PATH']}",
        "MYSQL_PASSWORD": "test-only-not-a-real-password",
        "TEST_STATE": _shell_path(state),
        "KITCHEN_BACKUP_DEST_DIR": _shell_path(dest),
        "KITCHEN_BACKUP_SOURCE_DIR": _shell_path(source),
        "KITCHEN_BACKUP_WORK_DIR": _shell_path(work),
        "TEST_DEST_KB": str(dest_usage_kb or ""),
        "TEST_OLD_KB": str(old_file_kb or ""),
        "TEST_DAY": day,
        "TEST_HOUR": hour,
    })
    # 仓库在 Windows 可检出 CRLF；临时转 LF，避免 \r 进入 shell 参数。
    script = tmp_path / "backup-sidecar.sh"
    prefix = f'PATH="{_shell_path(bin_dir)}:/usr/bin:/bin"\nexport PATH\n'
    script.write_bytes(prefix.encode() + (ROOT / "deploy/backup-sidecar.sh").read_bytes().replace(b"\r\n", b"\n"))
    proc = subprocess.run(
        [SH, _shell_path(script)], cwd=ROOT, env=env,
        input=f"TEST_LOOPS={loops}\nTEST_SLEEP=0\n".encode(),
        capture_output=True, text=False, timeout=15,
    )
    assert proc.returncode == 0, (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
    assert len(_calls(state, "date")) >= loops, (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
    proc.stdout = proc.stdout.decode("utf-8", errors="replace")
    proc.stderr = proc.stderr.decode("utf-8", errors="replace")
    return dest, state, proc


def _calls(state: Path, command: str) -> list[str]:
    path = state / f"{command}.calls"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.mark.parametrize("failed_command", ["mysqldump", "tar"])
def test_任一备份失败都保留旧包且本小时冷却重启后仍不重试(tmp_path: Path, failed_command: str):
    dest, state, proc = _run_sidecar(tmp_path, fail=failed_command, loops=2, old=True)
    for path in (dest / "mysql_20000101.sql.gz", dest / "api_var_20000101.tar.gz"):
        assert path.read_bytes() == b"old"
    assert len(_calls(state, failed_command)) == 1
    assert len(_calls(state, "mysqldump")) == 1
    assert len(_calls(state, "tar")) == 1
    assert not _calls(state, "mysql")
    assert not _calls(state, "find")
    assert not (dest / ".last_backup").exists()
    assert (dest / ".last_backup_attempt").read_text(encoding="utf-8").strip() == "2026112202"
    assert proc.stderr.count("ALERT: backup INCOMPLETE") == 1

    # 模拟侧车进程重启：小时标记必须阻止同一小时内再次完整备份。
    _dest, state, _ = _run_sidecar(tmp_path, fail=failed_command, loops=3, old=True)
    assert len(_calls(state, failed_command)) == 1
    assert len(_calls(state, "mysqldump")) == 1
    assert len(_calls(state, "tar")) == 1
    assert not (dest / ".last_backup").exists()

    # 03 点不属于备份窗口，不能借“小时变化”补跑。
    _dest, state, _ = _run_sidecar(tmp_path, fail=failed_command, hour="03", old=True)
    assert len(_calls(state, "mysqldump")) == 1
    assert len(_calls(state, "tar")) == 1


@pytest.mark.parametrize("failed_command", ["mysqldump", "tar"])
def test_备份失败次日可重试且成功才写完成标记(tmp_path, failed_command):
    dest, state, _ = _run_sidecar(tmp_path, fail=failed_command, loops=2, old=True)
    assert not (dest / ".last_backup").exists()

    _dest, state, proc = _run_sidecar(tmp_path, loops=2, old=True, day="20261123")
    assert len(_calls(state, "mysqldump")) == 2
    assert len(_calls(state, "tar")) == 2
    assert len(_calls(state, "mysql")) == 2
    assert (dest / ".last_backup").read_text(encoding="utf-8").strip() == "20261123"
    assert "ALERT:" not in proc.stderr
    for path in (dest / "mysql_20000101.sql.gz", dest / "api_var_20000101.tar.gz"):
        assert not path.exists()


def test_双备份成功才轮转清理并写完成标记(tmp_path: Path):
    dest, state, proc = _run_sidecar(tmp_path, old=True)
    assert not (dest / "mysql_20000101.sql.gz").exists()
    assert not (dest / "api_var_20000101.tar.gz").exists()
    assert (dest / ".last_backup").read_text(encoding="utf-8").strip() == "20261122"
    assert (dest / "mysql_20261122.sql.gz").is_file()
    assert (dest / "api_var_20261122.tar.gz").is_file()
    assert len(_calls(state, "mysql")) == 2
    assert sum("-delete" in call for call in _calls(state, "find")) == 2
    assert "backup INCOMPLETE" not in proc.stderr


def test_容量不足时备份前跳过且本小时冷却次日可恢复(tmp_path: Path):
    # 总容量 1 MiB，低于 100 MiB 安全余量：不得先写新包再发现空间不足。
    dest, state, proc = _run_sidecar(
        tmp_path, old=True, loops=2, capacity_kb=1024,
    )
    for path in (dest / "mysql_20000101.sql.gz", dest / "api_var_20000101.tar.gz"):
        assert path.read_bytes() == b"old"
    assert not (dest / "mysql_20261122.sql.gz").exists()
    assert not (dest / "api_var_20261122.tar.gz").exists()
    assert not any("-delete" in call for call in _calls(state, "find"))
    assert not _calls(state, "mysql")
    assert not (dest / ".last_backup").exists()
    assert (dest / ".last_backup_attempt").read_text(encoding="utf-8").strip() == "2026112202"
    assert not _calls(state, "mysqldump")
    assert not _calls(state, "tar")
    assert proc.stderr.count("ALERT: backup SKIPPED") == 1

    # 重启并恢复容量后，同一小时仍不重复；次日才做下一次完整备份。
    _dest, state, _ = _run_sidecar(tmp_path, old=True, capacity_kb=1024)
    assert not _calls(state, "mysqldump")
    assert not _calls(state, "tar")
    _dest, state, proc = _run_sidecar(tmp_path, old=True, day="20261123")
    assert len(_calls(state, "mysqldump")) == 1
    assert len(_calls(state, "tar")) == 1
    assert len(_calls(state, "mysql")) == 2
    assert (dest / ".last_backup").read_text(encoding="utf-8").strip() == "20261123"
    assert "ALERT:" not in proc.stderr


def test_冷却标记无法写入时跳过完整备份且不反复执行(tmp_path: Path):
    dest, state, proc = _run_sidecar(
        tmp_path, loops=3, marker_blocked=True,
    )
    assert not _calls(state, "mysqldump")
    assert not _calls(state, "tar")
    assert not (dest / ".last_backup").exists()
    assert proc.stderr.count("cannot record backup cooldown") == 3
    assert "backup skipped" in proc.stderr


def test_容量估算不得把新包和保留包当作可回收空间(tmp_path: Path):
    # 总容量 1 GiB、剩余 100 MiB；连本次源卷与 dump 余量都放不下，不得开始备份。
    dest, state, proc = _run_sidecar(
        tmp_path, old=True, capacity_kb=1024 * 1024, free_kb=100 * 1024,
        dest_usage_kb=500 * 1024, old_file_kb=1024,
    )
    for path in (dest / "mysql_20000101.sql.gz", dest / "api_var_20000101.tar.gz"):
        assert path.read_bytes() == b"old"
    assert not (dest / "mysql_20261122.sql.gz").exists()
    assert not (dest / "api_var_20261122.tar.gz").exists()
    assert not _calls(state, "mysqldump")
    assert not _calls(state, "tar")
    assert not any("-delete" in call for call in _calls(state, "find"))
    assert not (dest / ".last_backup").exists()
    assert proc.stderr.count("backup SKIPPED") == 1


def test_同日完成标记阻止重复备份与清理(tmp_path: Path):
    dest, state, _ = _run_sidecar(tmp_path)
    first_counts = {name: len(_calls(state, name))
                    for name in ("mysqldump", "tar", "mysql", "find")}
    assert first_counts == {"mysqldump": 1, "tar": 1, "mysql": 2, "find": 3}

    _dest, state, _ = _run_sidecar(tmp_path, loops=2)
    for name, count in first_counts.items():
        assert len(_calls(state, name)) == count
    assert (dest / ".last_backup").read_text(encoding="utf-8").strip() == "20261122"
