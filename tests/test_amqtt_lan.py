from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BROKER_SCRIPT = ROOT / "tools" / "demos" / "amqtt_lan.py"


def load_broker_module():
    spec = importlib.util.spec_from_file_location("amqtt_lan", BROKER_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_broker_defaults_to_loopback() -> None:
    module = load_broker_module()
    args = module.build_parser().parse_args([])
    assert args.host == "127.0.0.1"
    assert not args.allow_anonymous_lan


def test_broker_rejects_anonymous_lan_without_opt_in(monkeypatch, capsys) -> None:
    module = load_broker_module()
    monkeypatch.setattr(sys, "argv", ["amqtt_lan.py", "--host", "0.0.0.0"])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 2
    assert "--allow-anonymous-lan" in capsys.readouterr().err


def test_broker_accepts_explicit_anonymous_lan_opt_in() -> None:
    module = load_broker_module()
    args = module.build_parser().parse_args(
        ["--host", "0.0.0.0", "--allow-anonymous-lan"]
    )
    assert args.host == "0.0.0.0"
    assert args.allow_anonymous_lan
