# -*- coding: utf-8 -*-
"""Deployment regression probes; only temporary files/fake commands are used."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _shell() -> str | None:
    if os.name != "nt":
        # 部署脚本声明 #!/usr/bin/env bash，用 dash 会报 Bad substitution。
        return shutil.which("bash") or shutil.which("sh")
    git = shutil.which("git")
    if git:
        proc = subprocess.run([git, "--exec-path"], capture_output=True, text=True)
        if proc.returncode == 0:
            candidate = Path(proc.stdout.strip()).parents[2] / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    return shutil.which("bash")


SH = _shell()
pytestmark = pytest.mark.skipif(SH is None, reason="需要 Bash 运行部署脚本")


def _shell_path(path: Path) -> str:
    resolved = path.resolve()
    if os.name != "nt":
        return str(resolved)
    drive, tail = os.path.splitdrive(str(resolved))
    return f"/{drive[0].lower()}{Path(tail).as_posix()}"


def _copy_script(source: Path, dest: Path) -> None:
    dest.write_bytes((ROOT / source).read_bytes().replace(b"\r\n", b"\n"))


def _env_values(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines()
                if line and not line.startswith("#") and "=" in line)


def _run_gen_env(tmp_path: Path, existing: dict[str, str] | None = None):
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    script = deploy / "gen-env.sh"
    _copy_script(Path("deploy/gen-env.sh"), script)
    # gen-env imports the real signer through ../src；kitchen.api.__init__ 会连带
    # 导入 accounts/actions/routes 等子模块，只拷 auth.py 在独立检出下必缺模块。
    shutil.copytree(ROOT / "src" / "kitchen", tmp_path / "src" / "kitchen",
                    ignore=shutil.ignore_patterns("__pycache__"))
    env_file = deploy / ".env"
    if existing is not None:
        env_file.write_text("".join(f"{key}={value}\n" for key, value in existing.items()),
                            encoding="utf-8")
    env = os.environ.copy()
    env["PYTHON_BIN"] = Path(sys.executable).as_posix()
    proc = subprocess.run([SH, _shell_path(script), "--force"], env=env,
                          capture_output=True, timeout=30)
    assert proc.returncode == 0, (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
    return _env_values(env_file)


def test_gen_env_force_preserves_mysql_passwords(tmp_path):
    values = _run_gen_env(tmp_path, {
        "MYSQL_PASSWORD": "ExistingKitchenPassword123",
        "MYSQL_ROOT_PASSWORD": "ExistingRootPassword456",
        "KITCHEN_ADMIN_PASSWORD": "old-admin",
        "KITCHEN_API_SECRET": "old-secret",
    })
    assert values["MYSQL_PASSWORD"] == "ExistingKitchenPassword123"
    assert values["MYSQL_ROOT_PASSWORD"] == "ExistingRootPassword456"
    assert values["KITCHEN_ADMIN_PASSWORD"] != "old-admin"
    assert values["KITCHEN_API_SECRET"] != "old-secret"


def test_gen_env_force_preserves_custom_configuration(tmp_path):
    values = _run_gen_env(tmp_path, {
        "MYSQL_PASSWORD": "ExistingKitchenPassword123",
        "MYSQL_ROOT_PASSWORD": "ExistingRootPassword456",
        "KITCHEN_HTTP_PORT": "9443",
        "KITCHEN_TRUSTED_PROXIES": "127.0.0.1",
        "CUSTOM_DEPLOY_VALUE": "keep-me",
    })
    assert values["KITCHEN_HTTP_PORT"] == "9443"
    assert values["KITCHEN_TRUSTED_PROXIES"] == "127.0.0.1"
    assert values["CUSTOM_DEPLOY_VALUE"] == "keep-me"
    assert not list((tmp_path / "deploy").glob(".env.tmp.*"))


@pytest.mark.parametrize("existing", [
    None,
    {"MYSQL_PASSWORD": "KeepMe123", "MYSQL_ROOT_PASSWORD": ""},
    {"MYSQL_PASSWORD": "CHANGE_ME", "MYSQL_ROOT_PASSWORD": "CHANGE_ME"},
])
def test_gen_env_generates_missing_or_placeholder_secrets(tmp_path, existing):
    values = _run_gen_env(tmp_path, existing)
    for key in ("MYSQL_PASSWORD", "MYSQL_ROOT_PASSWORD", "KITCHEN_API_SECRET",
                "KITCHEN_ADMIN_PASSWORD"):
        assert values[key] and values[key] != "CHANGE_ME"
        if key != "MYSQL_PASSWORD" or not existing or existing[key] != "KeepMe123":
            assert len(values[key]) >= 24
    if existing and existing["MYSQL_PASSWORD"] == "KeepMe123":
        assert values["MYSQL_PASSWORD"] == "KeepMe123"


def test_aliyun_rsync_excludes_secrets_and_production_runtime():
    text = (ROOT / "deploy/aliyun-setup.sh").read_text(encoding="utf-8")
    block = text.split("rsync -a \\\n", 1)[1].split('  "$SRC"/ "$DEST"/', 1)[0]
    command = "rsync -a \\\n" + block + '  "$SRC"/ "$DEST"/\n'
    probe = 'rsync() { printf "%s\\n" "$@"; }; SRC=/local; DEST=/remote; ' + command
    proc = subprocess.run([SH, "-c", probe], capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr
    args = proc.stdout.splitlines()
    for excluded in (".env", ".env.*", "var", "backups", ".venv", "*.key", "*.pem",
                     "secrets.h", "firmware/**/secrets.h"):
        assert any(args[i] == "--exclude" and args[i + 1] == excluded
                   for i in range(len(args) - 1))
    for included in ("/runs/", "/runs/vision/", "/runs/vision/kitchen-v4-clean/",
                     "/runs/vision/kitchen-v4-clean/run_manifest.json",
                     "/runs/vision/kitchen-v4-clean/verdict.json"):
        assert any(args[i] == "--include" and args[i + 1] == included
                   for i in range(len(args) - 1))
    assert args.index("--exclude") > args.index("/runs/vision/kitchen-v4-clean/verdict.json")
    assert args[-2:] == ["/local/", "/remote/"]
    # Parse the expanded command too, catching malformed shell quoting.
    shlex.split(command.replace("\\\n", " "))


def test_aliyun_fake_rsync_never_receives_firmware_secrets(tmp_path):
    text = (ROOT / "deploy/aliyun-setup.sh").read_text(encoding="utf-8")
    block = text.split("rsync -a \\\n", 1)[1].split('  "$SRC"/ "$DEST"/', 1)[0]
    command = "rsync -a \\\n" + block + '  "$SRC"/ "$DEST"/\n'
    fake_rsync = tmp_path / "fake_rsync.py"
    fake_rsync.write_text('''import fnmatch
import json
import os
from pathlib import PurePosixPath

with open(os.environ["TEST_RSYNC_ARGS"], encoding="utf-8") as stream:
    args = stream.read().split(chr(0))[:-1]
rules = []
index = 0
while index < len(args):
    if args[index] in ("--include", "--exclude"):
        rules.append((args[index], args[index + 1]))
        index += 2
    else:
        index += 1

def matches(pattern, rel):
    anchored = pattern.startswith("/")
    pattern = pattern.lstrip("/")
    if anchored:
        if pattern.endswith("/"):
            return rel == pattern[:-1]
        return fnmatch.fnmatchcase(rel, pattern)
    return (fnmatch.fnmatchcase(rel, pattern)
            or fnmatch.fnmatchcase(PurePosixPath(rel).name, pattern))

copied = []
for rel in json.loads(os.environ["TEST_RSYNC_FILES"]):
    included = True
    for action, pattern in rules:
        if matches(pattern, rel):
            included = action == "--include"
            break
    if included:
        copied.append(rel)
with open(os.environ["TEST_RSYNC_COPIED"], "w", encoding="utf-8") as stream:
    stream.write("\\n".join(copied))
''', encoding="utf-8")
    copied_file = tmp_path / "copied.txt"
    env = os.environ.copy()
    env.update({
        "TEST_RSYNC_COPIED": str(copied_file),
        "TEST_RSYNC_FILES": json.dumps([
            "secrets.h", "firmware/esp32node/secrets.h",
            "firmware/esp32node/include/secrets.h", "firmware/secrets.h",
            "firmware/esp32node/config.h", "firmware/esp32node/secrets.h.example",
            "web/package.json", "src/kitchen/api/auth.py",
            "runs/vision/kitchen-v4-clean/run_manifest.json",
            "runs/vision/kitchen-v4-clean/verdict.json",
            "runs/vision/kitchen-v4-clean/args.yaml",
            "runs/vision/kitchen-v4-clean/results.csv",
            "runs/vision/kitchen-v4-clean/weights/best.pt",
            "runs/vision/other/secret.json",
        ]),
    })
    probe = '''rsync() { printf '%s\\0' "$@" > "$TEST_RSYNC_ARGS"; }
SRC=/local; DEST=/remote
''' + command + '''"$TEST_PYTHON" "$TEST_FAKE_RSYNC"'''
    env.update({"TEST_PYTHON": sys.executable, "TEST_FAKE_RSYNC": str(fake_rsync),
                "TEST_RSYNC_ARGS": str(tmp_path / "args.bin")})
    proc = subprocess.run([SH, "-c", probe], env=env, capture_output=True,
                          text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr
    copied = copied_file.read_text(encoding="utf-8").splitlines()
    assert copied == [
        "firmware/esp32node/config.h", "firmware/esp32node/secrets.h.example",
        "web/package.json", "src/kitchen/api/auth.py",
        "runs/vision/kitchen-v4-clean/run_manifest.json",
        "runs/vision/kitchen-v4-clean/verdict.json",
    ]


def test_delivery_audit_discovers_nested_firmware_secrets(tmp_path, monkeypatch):
    from tools import delivery_audit

    secret = tmp_path / "firmware" / "esp32node" / "kitchen_node_production" / "secrets.h"
    secret.parent.mkdir(parents=True)
    secret.write_text('const char* password = "not-a-real-secret";\n', encoding="utf-8")
    monkeypatch.setattr(delivery_audit, "ROOT", tmp_path)
    fails, warns = [], []
    delivery_audit._check_secrets(fails, warns)
    assert not fails
    assert any("esp32node/kitchen_node_production/secrets.h" in row for row in warns)

    monkeypatch.setattr(delivery_audit, "_tracked_files",
                        lambda: ["firmware/esp32node/kitchen_node_production/secrets.h"])
    fails, warns = [], []
    delivery_audit._check_secrets(fails, warns)
    assert any("凭据文件被 git 跟踪" in row for row in fails)


def test_delivery_audit_survives_gbk_console():
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "gbk"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tools/delivery_audit.py")],
        env=env, capture_output=True, timeout=60,
    )
    assert b"UnicodeEncodeError" not in proc.stderr
    assert b"Traceback" not in proc.stderr
    assert b"delivery_audit:" in proc.stdout
    assert proc.returncode in (0, 1)


def _compose_entrypoint_guard(service: str) -> str:
    text = (ROOT / "deploy/docker-compose.yml").read_text(encoding="utf-8")
    block = text.split(f"  {service}:\n", 1)[1]
    if service == "api":
        block = block.split("\n  mysql:\n", 1)[0]
    else:
        block = block.split("\n  backup:\n", 1)[0]
    match = re.search(
        r"    entrypoint:\n      - sh\n      - -c\n      - \|\n"
        r"(?P<script>(?:        .*\n)+)", block,
    )
    assert match, f"找不到 {service} 入口守卫"
    script = textwrap.dedent(match.group("script")).replace("$$", "$")
    if service == "mysql":
        script = script.replace('exec /usr/local/bin/docker-entrypoint.sh "$@"',
                                'exec "$@"')
    return script


def test_compose_rejects_change_me_prefix_but_allows_optional_empty_values():
    api_guard = _compose_entrypoint_guard("api")
    mysql_guard = _compose_entrypoint_guard("mysql")
    valid = {
        "KITCHEN_ACCOUNTS": '{"admin":"real"}',
        "KITCHEN_ADMIN_PASSWORD": "real-admin-password",
        "KITCHEN_API_SECRET": "real-api-secret",
        "MYSQL_PASSWORD": "real-db-password",
        "MYSQL_ROOT_PASSWORD": "real-root-password",
        "KITCHEN_LLM_API_KEY": "",
    }
    env = os.environ.copy()
    env.update(valid)
    proc = subprocess.run([SH, "-c", api_guard, "sh", "true"],
                          env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=10)
    assert proc.returncode == 0, proc.stderr

    for key in ("KITCHEN_ACCOUNTS", "KITCHEN_ADMIN_PASSWORD", "KITCHEN_API_SECRET",
                "MYSQL_PASSWORD"):
        bad_env = env.copy()
        bad_env[key] = "CHANGE_ME_probe"
        proc = subprocess.run([SH, "-c", api_guard, "sh", "true"],
                              env=bad_env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=10)
        assert proc.returncode != 0 and key in proc.stderr
    for key in ("MYSQL_PASSWORD", "MYSQL_ROOT_PASSWORD"):
        bad_env = env.copy()
        bad_env[key] = "CHANGE_ME_probe"
        proc = subprocess.run([SH, "-c", mysql_guard, "sh", "true"],
                              env=bad_env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=10)
        assert proc.returncode != 0 and key in proc.stderr


def _run_verify_cloud(tmp_path: Path, tables: list[str] | None = None,
                      with_password: bool = True):
    fake_curl = tmp_path / "fake_curl.py"
    fake_curl.write_text('''import json, os, sys
args = sys.argv[1:]
out = args[args.index("-o") + 1]
url = args[-1]
method = args[args.index("-X") + 1] if "-X" in args else "GET"
if url.endswith("/api/health"):
    data = {"ticks": 1}
elif url.endswith("/api/auth/login"):
    data = {"token": "probe-token"}
elif url.endswith("/api/admin/db/stats"):
    data = {"backend": "mysql", "tables": {name: 0 for name in json.loads(os.environ["FAKE_TABLES"])}}
elif url.endswith("/api/customer/menu"):
    data = {"total": 20, "dishes": [{"estimate_minutes": 12} for _ in range(20)]}
elif url.endswith("/api/batches"):
    data = {"trace_codes": [{"code": "TC-PROBE"}]}
elif "/api/customer/trace?" in url:
    data = {"dish": "探针菜", "ingredients": [{"name": "原料"}]}
elif url.endswith("/api/guest/llm-runs"):
    data = {"provider": {"mode": "rule", "model": "offline"}}
elif url.endswith("/api/events"):
    data = {"events": []}
else:
    data = {}
if url.endswith("/"):
    body = '<html><div id="app"></div><script src="/assets/index-probe.js"></script></html>'
elif url.endswith(".js"):
    body = ""
else:
    body = json.dumps({"ok": True, "data": data})
with open(out, "w", encoding="utf-8") as stream:
    stream.write(body)
write_format = args[args.index("-w") + 1] if "-w" in args else ""
if write_format == "%{http_code}":
    print("200")
else:
    print("200\\t0.01")
''', encoding="utf-8")
    env = os.environ.copy()
    env["TEST_PYTHON"] = _shell_path(Path(sys.executable))
    env["TEST_FAKE_CURL"] = _shell_path(fake_curl)
    env["FAKE_TABLES"] = json.dumps(tables or [])
    env.pop("KITCHEN_ADMIN_PASSWORD", None)
    script_args = ["http://example.test"]
    if with_password:
        script_args.extend(["-p", "probe-password"])
    probe = (
        'curl() { "$TEST_PYTHON" "$TEST_FAKE_CURL" "$@"; }; '
        'python3() { "$TEST_PYTHON" "$@"; }; '
        '. "$1" "${@:2}"'
    )
    args = [SH, "-c", probe, "verify-cloud",
            _shell_path(ROOT / "deploy/verify-cloud.sh"), *script_args]
    return subprocess.run(args, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)


def test_verify_cloud_requires_password_and_020_table(tmp_path):
    missing = _run_verify_cloud(tmp_path, with_password=False)
    assert missing.returncode != 0
    assert "未提供口令" in missing.stdout
    assert "可以对外演示" not in missing.stdout

    old = _run_verify_cloud(tmp_path, [f"t{i}" for i in range(51)])
    assert old.returncode != 0 and "migration 020" in old.stdout
    no_ai = _run_verify_cloud(tmp_path, [f"t{i}" for i in range(52)])
    assert no_ai.returncode != 0 and "ai_events=0" in no_ai.stdout
    current = _run_verify_cloud(tmp_path, [f"t{i}" for i in range(51)] + ["ai_events"])
    assert current.returncode == 0, current.stdout + current.stderr
    assert "可以对外演示" in current.stdout


def test_consistency_check_guards_current_deploy_numbers_but_not_history():
    from tools import consistency_check

    src = {"scale": {"migrations": 20, "tables": 52, "pytest_cases": 2740}}
    readme = """# 部署手册
> 当前数字统一为 **20 份迁移 / 52 表**。
> A17 的 17 份迁移 / 50 表是阶段历史快照，不代表当前。
### 5.9 首次上线（阶段历史快照）
19 份迁移 / 51 表
### 5.10 后续记录
当前 pytest 规模为 2634 项
运行时写库当前覆盖 27 张表
"""
    compose = "# migrations/001-019\n# 19 份迁移 / 51 表\n"
    issues = consistency_check.check_deploy_vs_source(src, readme, compose)
    assert any("pytest" in row and "2634" in row for row in issues)
    assert any("docker-compose.yml" in row and "迁移" in row for row in issues)
    assert any("docker-compose.yml" in row and "表" in row for row in issues)
    assert not any("deploy/README.md:5" in row for row in issues)
    assert not any("表：写 27" in row for row in issues)

    fixed_readme, fixed_compose = consistency_check.apply_fix_deploy(readme, compose, src)
    assert "当前 pytest 规模为 2740 项" in fixed_readme
    assert "19 份迁移 / 51 表" in fixed_readme
    assert "运行时写库当前覆盖 27 张表" in fixed_readme
    assert "migrations/001-020" in fixed_compose
    assert "20 份迁移 / 52 表" in fixed_compose
    assert consistency_check.check_deploy_vs_source(src, fixed_readme, fixed_compose) == []
