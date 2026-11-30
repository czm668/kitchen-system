from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIRMWARE = ROOT / "firmware" / "esp32node" / "wifi_mqtt_smoke" / "wifi_mqtt_smoke.ino"


def firmware_source() -> str:
    return FIRMWARE.read_text(encoding="utf-8")


def test_hx711_timeout_cannot_become_valid_weight() -> None:
    source = firmware_source()
    assert "hx711.getLastError() != HX711_OK || raw == 0.0f" in source
    assert source.index("hx711.getLastError()") < source.index("weight = (raw - HX711_TARE_RAW)")
    assert "weightValid = readWeightGrams(weightGrams);" in source


def test_placeholder_credentials_stop_before_network_start() -> None:
    source = firmware_source()
    setup = source[source.index("void setup()"):]
    guard = setup.index("if (!configurationReady())")
    wifi_start = setup.index("WiFi.mode(WIFI_STA)")
    assert guard < wifi_start
    assert 'strcmp(MQTT_BROKER, "YOUR_MQTT_BROKER") != 0' in source
    assert "Configuration missing: fill secrets.h before upload" in source


def test_smoke_firmware_never_executes_downlink_actions() -> None:
    source = firmware_source()
    assert "mqtt.subscribe(" not in source
    assert "topic_actions" not in source


def test_rfid_event_does_not_claim_authentication_success() -> None:
    source = firmware_source()
    assert '\\"result\\":\\"unknown\\"' in source
    assert '\\"result\\":\\"pass\\"' not in source


def test_actuator_safe_state_is_set_before_configuration_guard() -> None:
    source = firmware_source()
    setup = source[source.index("void setup()"):]
    guard = setup.index("if (!configurationReady())")
    for pin in ("PIN_RELAY_CH1", "PIN_FAN_DRIVER", "PIN_RELAY_CH3"):
        safe_write = setup.index(f"digitalWrite({pin}, HIGH)")
        assert safe_write < guard


def test_max6675_ch2_uses_gpio18_and_rejects_bad_frames() -> None:
    source = firmware_source()
    assert "PIN_MAX6675_CS2 = 18" in source
    assert "(raw & 0x0004) != 0" in source
    assert "(raw & 0x0003) != 0" in source
    assert "MAX6675_MAX_CELSIUS" in source
    assert "MAX6675_STABLE_SAMPLES" in source
    assert "readMax6675Celsius(PIN_MAX6675_CS2, max6675Ch2State)" in source
