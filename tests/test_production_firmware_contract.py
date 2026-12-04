from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIRMWARE = ROOT / "firmware" / "esp32node" / "kitchen_node_production" / "kitchen_node_production.ino"
SMOKE = ROOT / "firmware" / "esp32node" / "wifi_mqtt_smoke" / "wifi_mqtt_smoke.ino"


def source() -> str:
    return FIRMWARE.read_text(encoding="utf-8")


def test_production_and_smoke_action_boundaries_stay_separate() -> None:
    production = source()
    smoke = SMOKE.read_text(encoding="utf-8")
    assert "mqtt.subscribe(actionsTopic, 1)" in production
    assert "void onMqttMessage" in production
    assert "mqtt.subscribe(" not in smoke
    assert "actionsTopic" not in smoke


def test_all_outputs_are_safe_before_credentials_and_network() -> None:
    production = source()
    setup = production[production.index("void setup()"):production.index("void loop()")]
    guard = setup.index("if (!configurationReady())")
    wifi = setup.index("WiFi.mode(WIFI_STA)")
    for pin, level in (
        ("PIN_RELAY_CH1", "HIGH"),
        ("PIN_FAN_DRIVER", "HIGH"),
        ("PIN_RELAY_CH3", "HIGH"),
        ("PIN_BUZZER", "LOW"),
    ):
        write = setup.index(f"digitalWrite({pin}, {level})")
        assert write < guard < wifi


def test_mqtt_template_requires_an_explicit_broker_before_network_start() -> None:
    production = source()
    smoke = SMOKE.read_text(encoding="utf-8")
    for firmware in (FIRMWARE.parent / "secrets.h.example", SMOKE.parent / "secrets.h.example"):
        assert '#define MQTT_BROKER "YOUR_MQTT_BROKER"' in firmware.read_text(encoding="utf-8")
    for firmware in (production, smoke):
        assert 'strcmp(MQTT_BROKER, "YOUR_MQTT_BROKER") != 0' in firmware
        assert "strlen(MQTT_ROOT) > 0 && strlen(DEVICE_ID) > 0" in firmware
        assert "!(hasPassword && !hasUser)" in firmware
        assert firmware.index("if (!configurationReady())") < firmware.index("WiFi.mode(WIFI_STA)")


def test_firmware_build_scripts_are_portable_and_lock_dependencies() -> None:
    for directory in (FIRMWARE.parent, SMOKE.parent):
        script = (directory / "build.ps1").read_text(encoding="utf-8")
        assert "Get-Command arduino-cli" in script
        assert "$env:ARDUINO_CLI" in script
        assert "$env:ARDUINO_CONFIG" in script
        assert "$env:ARDUINO_TMP" in script
        assert "esp32:esp32\\s+2\\.0\\.17" in script
        for name, version in (
            ("DallasTemperature", "4.0.6"),
            ("HX711", "0.6.6"),
            ("MFRC522", "1.4.12"),
            ("OneWire", "2.3.8"),
            ("PubSubClient", "2.8"),
        ):
            assert f'"{name}" = "{version}"' in script


def test_action_mapping_is_exact_and_fail_safe() -> None:
    production = source()
    expected = {
        "gas_valve_close": ("CH1", "PIN_RELAY_CH1", "HIGH"),
        "gas_valve_open": ("CH1", "PIN_RELAY_CH1", "LOW"),
        "fan_on": ("CH2", "PIN_FAN_DRIVER", "LOW"),
        "fan_off": ("CH2", "PIN_FAN_DRIVER", "HIGH"),
        "power_cut": ("CH3", "PIN_RELAY_CH3", "HIGH"),
        "power_restore": ("CH3", "PIN_RELAY_CH3", "LOW"),
        "alarm_light_on": ("GPIO_SIGNAL", "PIN_BUZZER", "HIGH"),
        "alarm_light_off": ("GPIO_SIGNAL", "PIN_BUZZER", "LOW"),
    }
    for action, (channel, pin, level) in expected.items():
        pattern = (
            rf'strcmp\(action, "{re.escape(action)}"\) == 0\s*&&\s*'
            rf'strcmp\(channel, "{re.escape(channel)}"\) == 0\)\s*\{{\s*'
            rf'pin = {re.escape(pin)}; level = {level};'
        )
        assert re.search(pattern, production), action
    assert 'strcmp(action, "voice_play")' not in production
    assert "action_or_channel_not_allowed" in production


def test_ack_is_queued_only_after_apply_and_gpio_readback() -> None:
    production = source()
    process = production[production.index("void processPendingAction()"):production.index("enum class ActionStageResult : uint8_t {")]
    assert process.index("digitalWrite(pin, level)") < process.index("digitalRead(pin) != level")
    assert process.index("gpio_readback_failed") < process.index('queueEvent("action-ack"')
    assert process.index('queueEvent("action-ack"') < process.index("Action applied:")


def test_command_sequence_rejects_same_seq_different_content() -> None:
    production = source()
    process = production[production.index("void processPendingAction()"):production.index("enum class ActionStageResult : uint8_t {")]
    assert "command.seq <= commandState.seq" in process
    assert "commandState.committed == 1 &&" in process
    assert "state.committed == 1 && command.seq == state.seq" in production
    assert "strcmp(commandState.payload, payload) == 0" in process
    assert "stale_or_conflicting_command_seq" in process
    assert "saveCommandMeta(commandState)" in process
    assert "payloadHash" not in production


def test_command_pending_commit_is_atomic_and_never_false_acks() -> None:
    production = source()
    process = production[production.index("void processPendingAction()"):production.index("enum class ActionStageResult : uint8_t {")]
    prepare = process.index('rejectAction("command_prepare_failed"')
    write = process.index("digitalWrite(pin, level)")
    readback = process.index("digitalRead(pin) != level")
    commit = process.index('rejectAction("command_commit_failed"')
    ack = process.index('queueEvent("action-ack"')
    assert prepare < write < readback < commit < ack
    assert process.index('rejectAction("command_start_marker_failed"') < write
    assert "commandState.started = 0" in process
    assert "commandState.started = 1" in process
    assert "commandState.committed = 0" in process
    assert "commandState.committed = 1" in process
    assert "previous_command_unresolved" in process
    assert 'commandStore.putUInt("seq"' not in process
    assert 'commandStore.putUInt("hash"' not in process
    assert "dedup_persisted" not in process
    assert "char payload[ACTION_PAYLOAD_CAPACITY] = \"\"" in production
    assert "uint16_t version = 3" in production
    command_store = production[production.index("bool loadCommandMeta"):production.index("struct QueueMeta")]
    assert "const uint32_t storedCrc = loaded.crc" in command_store
    assert "crc32Bytes(reinterpret_cast<const uint8_t *>(&loaded), sizeof(loaded)) != storedCrc" in command_store


def test_queue_is_persistent_ordered_and_removes_after_puback() -> None:
    production = source()
    queue = production[production.index("class OfflineQueue"):production.index("OfflineQueue offlineQueue")]
    flush = queue[queue.index("bool flush("):queue.index("uint16_t pending()")]
    assert "#include <Preferences.h>" in production
    assert 'store.begin("nodebq2", false)' in queue
    assert "meta.nextSeq = meta.nextSeq == UINT32_MAX ? 0 : meta.nextSeq + 1" in queue
    assert "logicalIndex(0)" in flush
    assert "client.beginPublish(" in flush
    assert "client.poll()" in flush
    assert flush.index("client.poll()") < flush.index("popHead()")
    assert "result == 1 && !popHead()" in flush
    assert 'store.putBytes("meta", &meta, sizeof(meta))' in queue
    assert "record.seq <= previous.seq" in queue
    assert "queue_seq_conflict" in queue


def test_qos1_uplink_waits_for_matching_puback_without_retain() -> None:
    production = source()
    publisher = production[production.index("class Qos1Publisher"):production.index("Qos1Publisher uplink")]
    flush = production[production.index("bool flush(Qos1Publisher"):production.index("uint16_t pending()")]
    assert "writePacketHeader(0x32, remaining)" in publisher
    assert "int poll()" in publisher
    assert "if (client.available() < 4) return 0" in publisher
    assert "packet[0] != 0x20" in publisher
    assert "packet[0] != 0x40" in publisher
    assert "packet[2] != static_cast<uint8_t>(messageId >> 8)" in publisher
    assert "packet[3] != static_cast<uint8_t>(messageId)" in publisher
    assert "WiFiClient uplinkClient" in production
    # 2026-12-03 真机破案：50ms TCP 超时几乎必失败且静默重试，改为 10s；
    # keepalive 0 -> 30s（断链后 broker 才能及时清理会话）。真机证据
    # var/uplink_final_20261203.log（connTry=1 / sent=177 / ackOk=177）。
    assert "client.connect(MQTT_BROKER, MQTT_PORT, 10000)" in production
    assert "0x00, 0x1E" in publisher
    assert "connectAttempted && now - lastConnectAttemptMs < 5000" in production
    assert "offlineQueue.flush(uplink)" in production
    assert "void uplinkTask(void *)" in production
    assert 'xTaskCreatePinnedToCore(uplinkTask, "uplink", 8192, nullptr, 1, nullptr, 0)' in production
    assert "xSemaphoreTake(queueAccessMux, 0)" in production
    assert "enqueueOffline(\"telemetry\", payload, false)" in production
    assert "envelope, 1)" not in flush


def test_uplink_task_stack_covers_flush_peak_usage() -> None:
    """flush() 在 uplink 任务栈上同时存在 QueueRecord 与 envelope 各 512+160 字节，
    另有 readRecord() 内多个 String 临时量与 snprintf 开销。真机实测：栈 4096 字时
    Core 0 'Stack canary watchpoint triggered (uplink)' 周期性崩溃重启（120s 内 12 次）。
    本断言是红绿回归：旧栈值必失败，并覆盖 flush 栈预算的构成要素。"""
    production = source()
    flush = production[production.index("bool flush(Qos1Publisher"):production.index("uint16_t pending()")]
    assert "QueueRecord record;" in flush
    assert "readRecord(logicalIndex(0), record)" in flush
    assert re.search(r"char envelope\[QUEUE_PAYLOAD_CAPACITY\s*\+\s*160\]", flush)
    match = re.search(r'xTaskCreatePinnedToCore\(uplinkTask,\s*"uplink",\s*(\d+),', production)
    assert match, "uplink task creation not found"
    assert int(match.group(1)) >= 8192, (
        f"uplink task stack {match.group(1)} words is below the flush() peak budget; "
        "this value caused Core 0 stack-canary crashes on real hardware")


def test_qos1_publish_puts_packet_identifier_before_raw_payload() -> None:
    production = source()
    publisher = production[production.index("class Qos1Publisher"):production.index("Qos1Publisher uplink")]
    start = publisher.index("const uint32_t remaining = static_cast<uint32_t>(")
    end = publisher.index("return false;", start)
    packet = publisher[start:end]
    assert "strlen(topicBuffer) + strlen(payloadBuffer) + 4" in packet
    assert packet.index("writeMqttString(topicBuffer)") < packet.index("writeUint16(messageId)")
    assert packet.index("writeUint16(messageId)") < packet.index("writeAll(reinterpret_cast<const uint8_t *>(payloadBuffer)")
    assert "writeUint16(payloadLength)" not in publisher


def test_qos1_connect_counts_credential_length_prefixes() -> None:
    production = source()
    publisher = production[production.index("class Qos1Publisher"):production.index("Qos1Publisher uplink")]
    connect = publisher[publisher.index("bool connect()"):]
    # 拒绝路径现走 ULOG 埋点块（语义不变：有密码无用户必须拒绝）
    assert "if (hasPass && !hasUser)" in connect
    assert "if (!client.connect(MQTT_BROKER, MQTT_PORT, 10000))" in connect
    assert "(hasUser ? strlen(MQTT_USERNAME) + 2 : 0)" in connect
    assert "(hasPass ? strlen(MQTT_PASSWORD) + 2 : 0)" in connect


def test_queue_envelope_keeps_gateway_fields_at_top_level() -> None:
    production = source()
    # 2026-12-03 真机破案：payload+1 自闭合，格式串结尾多一个 '}' 使整帧
    # JSON 非法、被网关 transport 静默丢弃（PUBACK 正常但看板零入库）。
    # 契约反向钉死：正确格式必须在，带毒变体不得回来。
    assert '"{\\"device_id\\":\\"%s\\",\\"seq\\":%u,%s"' in production
    assert '\\"seq\\":%u,%s}"' not in production
    assert '"payload":%s' not in production
    assert 'enqueueOffline("telemetry", payload, false)' in production


def test_critical_records_survive_normal_overflow_and_loss_is_reported() -> None:
    production = source()
    queue = production[production.index("class OfflineQueue"):production.index("OfflineQueue offlineQueue")]
    assert "QUEUE_CAPACITY = 16" in production
    assert "QUEUE_CRITICAL_RESERVE = 8" in production
    assert "QUEUE_PAYLOAD_CAPACITY = 512" in production
    assert "QUEUE_FORMAT_VERSION = 3" in production
    assert "const uint16_t normalLimit = QUEUE_CAPACITY - QUEUE_CRITICAL_RESERVE" in queue
    assert "if (!record.critical && victim == meta.count)" in queue
    assert "victim = i" in queue
    drop = queue[queue.index("bool dropOldestNoncritical()"):queue.index("void markLoss(")]
    assert "writeRecord(" not in drop
    assert "meta.slots[static_cast<uint16_t>((meta.head + i - 1) % QUEUE_CAPACITY)] = logicalIndex(i)" in drop
    assert "critical_capacity_full" in queue
    assert "lostCritical" in queue and "lostNoncritical" in queue
    assert r'\"lost_critical\":%u' in queue
    assert r'\"lost_noncritical\":%u' in queue
    assert r'\"lossy\":true' in queue
    assert 'queueEvent("action-ack", data, true)' in production


def test_queue_uses_bounded_crc_records_and_never_clears_corruption() -> None:
    production = source()
    queue = production[production.index("class OfflineQueue"):production.index("OfflineQueue offlineQueue")]
    assert 'store.begin("nodebq2", false)' in queue
    assert 'store.getBytesLength("meta") != sizeof(QueueMeta)' in queue
    assert "const uint32_t storedCrc = loaded.crc" in queue
    assert "crc32Bytes(reinterpret_cast<const uint8_t *>(&loaded), sizeof(loaded)) != storedCrc" in queue
    assert "queue_record_corrupt" in queue
    assert "queue_seq_conflict" in queue
    assert 'store.getUInt("halt", 0) != 0' in queue
    assert "offlineQueue.halted()" in production
    assert "store.clear()" not in queue
    assert "records[QUEUE_CAPACITY]" not in production
    assert "kept[QUEUE_CAPACITY]" not in production
    assert "record.seq <= previous.seq" in queue
    assert "line.length() - 1" in queue
    assert "second != first + 2" in queue
    assert "const String sequenceText = line.substring(0, first)" in queue
    assert "const String crcText = line.substring(fourth + 1)" in queue
    assert "bool parseU32(const char *text, uint32_t &output) const" in queue
    assert "value > (UINT32_MAX - digit) / 10" in queue
    assert "strtoul(sequenceText" not in queue
    assert "popHead()" in queue


def test_pending_loss_report_is_restored_when_enqueue_fails() -> None:
    production = source()
    queue = production[production.index("class OfflineQueue"):production.index("OfflineQueue offlineQueue")]
    report = queue[queue.index("void reportPendingLoss()"):]
    assert "const bool lossPending = meta.lossPending != 0" in report
    assert 'if (!enqueue("queue-loss", payload, true))' in report
    assert "meta.lossPending = lossPending ? 1 : 0" in report
    assert report.index("meta.lossPending = lossPending ? 1 : 0") < report.rindex("}")


def test_action_callback_rejects_embedded_nul_and_parser_rejects_leading_zero() -> None:
    production = source()
    callback = production[production.index("void onMqttMessage"):production.index("bool ensureMqtt")]
    parser = production[production.index("bool parseActionPayload"):production.index("bool actionOutput")]
    assert "memchr(payload, '\\0', length) != nullptr" in callback
    assert "invalid_payload" in callback
    assert "*cursor < '1' || *cursor > '9'" in parser
    assert "enum class ActionStageResult : uint8_t;" in production


def test_command_is_persisted_before_puback_and_boot_recovery_never_drives() -> None:
    production = source()
    stage = production[production.index("enum class ActionStageResult : uint8_t {"):production.index("void onMqttMessage")]
    callback = production[production.index("void onMqttMessage"):production.index("bool ensureMqtt")]
    setup = production[production.index("void setup()"):production.index("void loop()")]
    newer = stage.index("state.seq = command.seq")
    assert stage.index("saveCommandMeta(state)", newer) < stage.index("return ActionStageResult::Ready", newer)
    assert callback.index("stageAction(stagedAction") < callback.index("actionPending = true")
    assert callback.count("mqtt.disconnect()") >= 2
    recovery = production[production.index("void recoverPendingAction()"):production.index("void setup()")]
    assert "loadCommandMeta(recoveredCommand)" in recovery
    assert "recoveredCommand.committed == 0 && recoveredCommand.started != 0" in recovery
    assert "recoveredCommand.committed == 0 || recoveredCommand.committed == 1" in recovery
    assert "recoveredCommand.committed == 1 || recoveredCommand.started == 0" in recovery
    assert "recoveredCommand.committed = 2" in recovery
    assert 'rejectAction("boot_recovery_safe_failure")' in recovery
    assert "actionPending = false" in recovery
    assert "recoveredCommand.committed == 3" in recovery
    assert "recoveredCommand.committed != 2" in recovery
    assert "previous command state is invalid" in recovery
    assert "previous command state could not be recovered" in recovery
    assert "actionFaultLatched = true" in recovery
    assert "actionPending = true" in recovery
    assert callback.index("if (actionFaultLatched)") < callback.index("stageAction(stagedAction")
    fault = callback[callback.index("if (actionFaultLatched)"):callback.index("stageAction(stagedAction")]
    assert "mqtt.disconnect()" in fault
    assert setup.index("recoverPendingAction()") < setup.index("xTaskCreatePinnedToCore(mqttTask")


def test_command_meta_v2_migrates_conservatively_with_crc_and_persistence() -> None:
    production = source()
    loader = production[production.index("bool loadCommandMeta"):production.index("bool saveCommandMeta(CommandMeta &state) {")]
    assert "loaded.version == 2" in loader
    assert "loaded.committed > 1" in loader
    assert "loaded.started = 1" in loader
    assert "return saveCommandMeta(state)" in loader


def test_downlink_uses_persistent_mqtt_session_for_qos1_redelivery() -> None:
    production = source()
    ensure = production[production.index("bool ensureMqtt()"):production.index("void mqttTask")]
    assert ensure.count("nullptr, 0, false, nullptr, false") == 2
    assert "mqtt.subscribe(actionsTopic, 1)" in ensure


def test_gpio_readback_failure_rolls_back_to_safe_level_without_ack() -> None:
    production = source()
    process = production[production.index("void processPendingAction()"):production.index("enum class ActionStageResult : uint8_t {")]
    failure = process[process.index("if (digitalRead(pin) != level)"):process.index('queueEvent("action-ack"')]
    assert "const uint8_t safeLevel = pin == PIN_BUZZER ? LOW : HIGH" in failure
    assert failure.index("digitalWrite(pin, safeLevel)") < failure.index("gpio_safe_rollback_failed")
    assert "commandState.committed = safeLevelVerified ? 2 : 3" in failure
    assert "if (!safeLevelVerified)" in failure
    assert "actionFaultLatched = true" in failure
    assert failure.index("saveCommandMeta(commandState)") < failure.index("rejectAction(safeLevelVerified")
    terminal_failure = failure[failure.index("if (!saveCommandMeta(commandState)"):failure.index("rejectAction(safeLevelVerified")]
    assert "actionFaultLatched = true" in terminal_failure
    assert "actionRetryRequired = true" in terminal_failure
    assert "command_failure_latch_failed" in failure
    assert 'queueEvent("action-ack"' not in failure


def test_action_stays_busy_until_execution_and_persistence_finish() -> None:
    production = source()
    wrapper = production[production.index("void processPendingAction()"):production.index("void executePendingAction() {")]
    executor = production[production.index("void executePendingAction() {"):production.index("enum class ActionStageResult : uint8_t {")]
    assert wrapper.index("if (actionStaging)") < wrapper.index("actionExecuting = true")
    assert wrapper.index("actionExecuting = true") < wrapper.index("executePendingAction()")
    assert wrapper.index("executePendingAction()") < wrapper.index("actionPending = false")
    assert wrapper.index("actionPending = false") < wrapper.index("actionExecuting = false")
    assert "!actionRetryRequired && !actionFaultLatched" in wrapper
    callback = production[production.index("void onMqttMessage"):production.index("bool ensureMqtt")]
    assert "if (actionPending || actionExecuting || actionStaging)" in callback
    assert callback.index("actionStaging = true") < callback.index("stageAction(stagedAction")
    assert callback.index("actionStaging = false") < callback.index("actionPending = true")
    assert "actionPending = false" not in executor
    assert "commandState.committed == 0" in executor
    assert "state.committed == 0" in production
    commit_failure = executor[executor.index("commandState.committed = 1;"):executor.index('rejectAction("command_commit_failed"')]
    assert commit_failure.count("actionRetryRequired = true") == 1
    assert "if (!ackQueued)" in executor
    assert executor[executor.index("if (!ackQueued)"):].count("actionRetryRequired = true") == 1


def test_queue_commits_record_before_metadata_and_reports_write_failures() -> None:
    production = source()
    queue = production[production.index("class OfflineQueue"):production.index("OfflineQueue offlineQueue")]
    enqueue = queue[queue.index("bool enqueue("):queue.index("bool flush(")]
    commit = enqueue[enqueue.index("const QueueMeta before = meta"):]
    assert commit.index("writeRecord(slot, record)") < commit.index("meta.nextSeq =")
    assert commit.index("meta.count++") < commit.index("persistMeta()")
    assert "record_write_failed" in enqueue
    assert "queue_meta_commit_failed" in enqueue
    assert "persistLossOrHalt()" in enqueue
    assert 'store.remove(("r" + String(slot)).c_str())' in enqueue


def test_action_ack_queue_failure_is_not_silent() -> None:
    production = source()
    process = production[production.index("void processPendingAction()"):production.index("enum class ActionStageResult : uint8_t {")]
    assert 'const bool ackQueued = queueEvent("action-ack", data, true)' in process
    assert 'ackQueued ? "" : "; ACK queue failed, retry same seq"' in process


def test_uplink_and_sensor_sampling_do_not_block_for_multi_second_batches() -> None:
    production = source()
    publisher = production[production.index("class Qos1Publisher"):production.index("Qos1Publisher uplink")]
    flush = production[production.index("bool flush(Qos1Publisher"):production.index("uint16_t pending()")]
    assert "bool busy() const" in publisher
    assert "waitForPacket" not in publisher
    assert "while (meta.count > 0" not in flush
    assert "hx711.read(0)" in production
    assert "hx711.read_average" not in production
    assert "sampleCount < 20" in production
    assert "ds18b20.setWaitForConversion(false)" in production
    assert "ds18b20Pending" in production
    assert "millis() - ds18b20RequestMs >= 750" in production
    assert "xTaskCreatePinnedToCore(mqttTask" in production
    assert "portMUX_TYPE actionInputMux" in production
    loop = production[production.index("void loop()"):]
    assert "ensureMqtt()" not in loop
    assert "mqtt.loop()" not in loop
    assert "offlineQueue.flush" not in loop


def test_rfid_never_claims_pass_and_uses_offline_queue() -> None:
    production = source()
    assert r'\"result\":\"unknown\"' in production
    assert r'\"result\":\"pass\"' not in production
    assert 'queueEvent("rfid", data, false)' in production


def test_verified_sensor_fixes_are_preserved() -> None:
    production = source()
    assert "PIN_MAX6675_CS2 = 18" in production
    assert "(raw & 0x0004) != 0" in production
    assert "(raw & 0x0003) != 0" in production
    assert "HX711_TARE_RAW = -38279.3f" in production
    assert "HX711_COUNTS_PER_GRAM = 205.563f" in production
    # 2026-12-03 用户拍板"固件空载置零"：±20g 容差带内负值归零（实测空载
    # 漂移 -2.6~-3.0g）；带外负值保留上报不掩盖真故障。weight_g=0.0 已入库。
    assert "HX711_ZERO_BAND_GRAMS = 20.0f" in production
    assert "hx711.getLastError() != HX711_OK || raw == 0.0f" in production


def test_unverified_sensors_and_gpio48_are_disabled_by_default() -> None:
    production = source()
    example = (FIRMWARE.parent / "secrets.h.example").read_text(encoding="utf-8")
    # MQ-2 已于 2026-12-03 完成 60s 基线标定（median=76）并真机发布验证
    # （gas_level=0.011 稳定入库），出厂码置 1；secrets.h.example 作为
    # 新设备模板仍默认 0，待各自标定后再开。
    assert "#define MQ2_ENABLED 1" in production
    assert "#define BUZZER_ENABLED 0" in production
    assert "#define MQ2_ENABLED 0" in example
    assert "#define BUZZER_ENABLED 0" in example
    assert "mq2Valid = MQ2_ENABLED != 0" in production
    assert "#if BUZZER_ENABLED" in production
    assert "DS18B20_FRIDGE_ROM" in production
    assert "romMatchesHex(address, configuredRoms[channel])" in production
    assert "ds18b20Temperatures[i] = value" not in production
