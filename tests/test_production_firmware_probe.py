from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIRMWARE = ROOT / "firmware" / "esp32node" / "kitchen_node_production" / "kitchen_node_production.ino"


def _between(source: str, start: str, end: str) -> str:
    return source[source.index(start):source.index(end, source.index(start))]


def _native_probe_source() -> str:
    source = FIRMWARE.read_text(encoding="utf-8")
    constants = "\n".join(
        re.search(rf"constexpr [^;\n]*\b{name}\s*=\s*[^;]+;", source).group(0)
        for name in (
            "QUEUE_CAPACITY",
            "QUEUE_CRITICAL_RESERVE",
            "QUEUE_PAYLOAD_CAPACITY",
            "QUEUE_KIND_CAPACITY",
            "QUEUE_FORMAT_VERSION",
            "ACTION_PAYLOAD_CAPACITY",
            "MQTT_RETRY_MS",
        )
    )
    publisher = _between(source, "class Qos1Publisher", "Qos1Publisher uplink").replace(
        "Qos1Publisher", "RealQos1Publisher"
    )
    queue_record = _between(source, "struct QueueRecord", "uint32_t crc32Bytes")
    crc32 = _between(source, "uint32_t crc32Bytes", "bool saveCommandMeta")
    queue_meta = _between(source, "struct QueueMeta", "class OfflineQueue")
    command_meta = _between(source, "struct CommandMeta", "bool waitForPinLevel")
    command_store = _between(source, "bool loadCommandMeta", "struct QueueMeta")
    action_command = _between(source, "struct ActionCommand", "struct CommandMeta")
    action_parser = _between(source, "bool skipJsonSpace", "bool actionOutput")
    action_output = _between(source, "bool actionOutput", "bool queueEvent")
    action_stage = _between(source, "enum class ActionStageResult : uint8_t {", "void onMqttMessage")
    action_callback = _between(source, "void onMqttMessage", "bool configurationReady")
    configuration = _between(source, "bool configurationReady()", "bool ensureMqtt")
    action_process = _between(source, "void rejectAction", "enum class ActionStageResult : uint8_t {").replace(
        "  executePendingAction();\n  portENTER_CRITICAL(&actionInputMux);",
        "  executePendingAction();\n  probeBeforeActionCleanup();\n  portENTER_CRITICAL(&actionInputMux);",
        1,
    )
    recovery = _between(source, "void recoverPendingAction()", "void setup()")
    mqtt_connect = _between(source, "bool ensureMqtt()", "void mqttTask")
    queue = _between(source, "class OfflineQueue", "OfflineQueue offlineQueue")
    return textwrap.dedent(
        f"""
        #include <algorithm>
        #include <cstdint>
        #include <cstdio>
        #include <cstdlib>
        #include <cstring>
        #include <iostream>
        #include <map>
        #include <string>
        #include <type_traits>
        #include <vector>

        {constants}

        static uint32_t nowMs = 0;
        uint32_t millis() {{ return nowMs; }}
        void delay(uint32_t ms) {{ nowMs += ms; }}

        // 2026-12-03 固件加了 UPLINK_DEBUG 埋点（ULOG 宏）；探针环境无 Serial，
        // 且生产语义里 UPLINK_DEBUG=0 时 ULOG 整体编译剔除——这里同样给空实现，
        // 让抽出来的 Qos1Publisher 原码保持逐字节一致地可编译。
        #define ULOG(...) do {{ }} while (0)

        struct String {{
          std::string value;
          String() = default;
          String(const char *text) : value(text ? text : "") {{}}
          String(const std::string &text) : value(text) {{}}
          template <typename T, std::enable_if_t<std::is_arithmetic_v<T>, int> = 0>
          String(T number) : value(std::to_string(number)) {{}}
          size_t length() const {{ return value.size(); }}
          size_t reserve(size_t size) {{ value.reserve(size); return size; }}
          int indexOf(char needle, size_t from = 0) const {{
            const auto pos = value.find(needle, from);
            return pos == std::string::npos ? -1 : static_cast<int>(pos);
          }}
          int lastIndexOf(char needle) const {{
            const auto pos = value.rfind(needle);
            return pos == std::string::npos ? -1 : static_cast<int>(pos);
          }}
          String substring(size_t start, size_t end = std::string::npos) const {{
            if (start > value.size()) return String();
            if (end > value.size()) end = value.size();
            return String(value.substr(start, end - start));
          }}
          char operator[](size_t index) const {{ return value[index]; }}
          const char *c_str() const {{ return value.c_str(); }}
          String &operator+=(const String &other) {{ value += other.value; return *this; }}
          String &operator+=(char ch) {{ value += ch; return *this; }}
          String &operator+=(const char *other) {{ value += other; return *this; }}
          friend bool operator!=(const String &left, const char *right) {{
            return left.value != right;
          }}
          friend bool operator==(const String &left, const char *right) {{
            return left.value == right;
          }}
          friend String operator+(const char *left, const String &right) {{
            return String(std::string(left) + right.value);
          }}
          friend String operator+(const String &left, const char *right) {{
            return String(left.value + right);
          }}
        }};

        const char *WIFI_SSID = "test-wifi";
        const char *WIFI_PASSWORD = "test-password";
        const char *DEVICE_ID = "kitchen-node-01";
        const char *MQTT_BROKER = "127.0.0.1";
        uint16_t MQTT_PORT = 1883;
        const char *MQTT_USERNAME = "";
        const char *MQTT_PASSWORD = "";
        const char *MQTT_ROOT = "kitchen";
        const char *telemetryTopic = "kitchen/kitchen-node-01/telemetry";
        const char *eventsTopic = "kitchen/kitchen-node-01/events";

        struct WiFiClient {{
          std::vector<uint8_t> output;
          std::vector<uint8_t> input;
          size_t readPos = 0;
          bool connectResult = true;
          int connectCalls = 0;
          int connectTimeout = -1;
          size_t write(const uint8_t *data, size_t length) {{
            output.insert(output.end(), data, data + length);
            return length;
          }}
          int read(uint8_t *data, size_t length) {{
            const size_t count = std::min(length, input.size() - readPos);
            std::copy_n(input.begin() + static_cast<std::ptrdiff_t>(readPos), count, data);
            readPos += count;
            return static_cast<int>(count);
          }}
          int available() const {{ return static_cast<int>(input.size() - readPos); }}
          int connect(const char *, uint16_t, int32_t timeout) {{
            connectCalls++;
            connectTimeout = timeout;
            return connectResult;
          }}
          void stop() {{}}
          void feed(std::initializer_list<uint8_t> bytes) {{
            input.assign(bytes);
            readPos = 0;
          }}
        }};

        struct Serial {{
          void println(const char *) {{}}
          void printf(const char *, ...) {{}}
        }} Serial;

        {publisher}

        struct Qos1Publisher {{
          std::vector<std::string> payloads;
          bool beginPublish(const char *, const char *payload) {{
            payloads.emplace_back(payload);
            return true;
          }}
          int poll() {{ return 1; }}
          bool busy() const {{ return false; }}
        }};

        struct FakeMqtt {{
          bool connectedFlag = false;
          bool cleanSession = true;
          int subscribeQos = -1;
          int connectCalls = 0;
          std::string username;
          bool connected() const {{ return connectedFlag; }}
          bool connect(const char *, const char *user, const char *pass,
                       const char *, uint8_t, bool, const char *, bool clean) {{
            ++connectCalls;
            username = user ? user : "";
            (void)pass;
            cleanSession = clean;
            connectedFlag = true;
            return true;
          }}
          bool subscribe(const char *, int qos) {{ subscribeQos = qos; return true; }}
          void disconnect() {{ connectedFlag = false; }}
          int state() const {{ return 0; }}
        }} mqtt;
        const char *actionsTopic = "kitchen/kitchen-node-01/actions";
        uint32_t lastMqttAttemptMs = 0;
        String mqttClientId("kitchen-node-01-test");

        {queue_record}
        {crc32}
        {queue_meta}

        bool *actionPendingObserver = nullptr;
        bool observedActionPending = false;

        class Preferences {{
         public:
          std::map<std::string, std::string> values;
          bool failNextPutString = false;
          bool failNextPutBytes = false;
          int putBytesCalls = 0;
          int failPutBytesAt = 0;
          bool begin(const char *, bool) {{ return true; }}
          bool isKey(const char *key) const {{ return values.count(key) != 0; }}
          size_t getBytesLength(const char *key) const {{
            const auto it = values.find(key);
            return it == values.end() ? 0 : it->second.size();
          }}
          size_t getBytes(const char *key, void *data, size_t capacity) const {{
            const auto it = values.find(key);
            if (it == values.end()) return 0;
            const size_t count = std::min(capacity, it->second.size());
            std::memcpy(data, it->second.data(), count);
            return count;
          }}
          size_t putBytes(const char *key, const void *data, size_t length) {{
            ++putBytesCalls;
            if (std::strcmp(key, "state") == 0 && actionPendingObserver != nullptr) {{
              observedActionPending = *actionPendingObserver;
            }}
            if (failNextPutBytes || (failPutBytesAt > 0 && putBytesCalls == failPutBytesAt)) {{
              failNextPutBytes = false;
              return 0;
            }}
            values[key] = std::string(static_cast<const char *>(data), length);
            return length;
          }}
          String getString(const char *key, const char *fallback) const {{
            const auto it = values.find(key);
            return String(it == values.end() ? fallback : it->second);
          }}
          size_t putString(const char *key, const String &value) {{
            if (failNextPutString) {{ failNextPutString = false; return 0; }}
            values[key] = value.value;
            return value.length();
          }}
          bool remove(const char *key) {{ return values.erase(key) != 0; }}
          uint32_t getUInt(const char *key, uint32_t fallback) const {{
            const auto it = values.find(key);
            return it == values.end() ? fallback : static_cast<uint32_t>(std::strtoul(it->second.c_str(), nullptr, 10));
          }}
          size_t putUInt(const char *key, uint32_t value) {{
            values[key] = std::to_string(value);
            return 1;
          }}
        }};

        bool commandStoreReady = false;
        Preferences commandStore;

        {command_meta}
        bool saveCommandMeta(CommandMeta &state);
        {command_store}
        {queue}

        constexpr uint8_t PIN_RELAY_CH1 = 40;
        constexpr uint8_t PIN_FAN_DRIVER = 41;
        constexpr uint8_t PIN_RELAY_CH3 = 42;
        constexpr uint8_t PIN_BUZZER = 48;
        constexpr uint8_t HIGH = 1;
        constexpr uint8_t LOW = 0;
        constexpr uint8_t OUTPUT = 1;
        using portMUX_TYPE = int;
        void portENTER_CRITICAL(portMUX_TYPE *) {{}}
        void portEXIT_CRITICAL(portMUX_TYPE *) {{}}
        portMUX_TYPE actionInputMux = 0;
        char pendingAction[ACTION_PAYLOAD_CAPACITY] = "";
        bool actionPending = false;
        bool actionExecuting = false;
        bool actionStaging = false;
        bool actionInputDropped = false;
        bool actionRetryRequired = false;
        bool actionFaultLatched = false;
        char actionDropReason[64u] = "";
        uint8_t pinLevels[64u] = {{}};
        uint8_t forcedReadback = 0;
        uint8_t forcedSafeReadback = 0;
        bool forceReadback = false;
        bool forceSafeReadback = false;
        void pinMode(uint8_t, uint8_t) {{}}
        void digitalWrite(uint8_t pin, uint8_t level) {{ pinLevels[pin] = level; }}
        uint8_t digitalRead(uint8_t pin) {{
          if (forceReadback && forceSafeReadback && pinLevels[pin] == HIGH) {{
            return forcedSafeReadback;
          }}
          return forceReadback ? forcedReadback : pinLevels[pin];
        }}
        std::vector<std::string> eventKinds;
        std::vector<std::string> eventData;
        bool pendingVisibleDuringQueue = false;
        bool failNextQueueEvent = false;
        bool queueEvent(const char *kind, const char *data, bool) {{
          if (failNextQueueEvent) {{ failNextQueueEvent = false; return false; }}
          pendingVisibleDuringQueue = actionPending;
          eventKinds.emplace_back(kind);
          eventData.emplace_back(data);
          return true;
        }}

        void (*beforeActionCleanup)() = nullptr;
        void probeBeforeActionCleanup() {{
          if (beforeActionCleanup != nullptr) beforeActionCleanup();
        }}

        {action_command}
        {action_parser}
        {action_output}
        {action_stage}
        {action_callback}
        {configuration}
        {action_process}
        {recovery}
        {mqtt_connect}

        #define CHECK(condition) do {{ if (!(condition)) {{ std::cerr << "probe failed at line " << __LINE__ << ": " #condition << "\\n"; return 1; }} }} while (0)

        static size_t readRemaining(const std::vector<uint8_t> &bytes, size_t start, uint32_t &value) {{
          value = 0;
          uint32_t multiplier = 1;
          size_t pos = start;
          for (int i = 0; i < 4; i++) {{
            const uint8_t digit = bytes[pos++];
            value += (digit & 0x7f) * multiplier;
            if ((digit & 0x80) == 0) return pos;
            multiplier *= 128;
          }}
          return 0;
        }}

        static void append16(std::vector<uint8_t> &bytes, uint16_t value) {{
          bytes.push_back(static_cast<uint8_t>(value >> 8));
          bytes.push_back(static_cast<uint8_t>(value));
        }}

        static void appendRemaining(std::vector<uint8_t> &bytes, uint32_t value) {{
          do {{
            uint8_t digit = value % 128;
            value /= 128;
            if (value > 0) digit |= 0x80;
            bytes.push_back(digit);
          }} while (value > 0);
        }}

        static void appendMqttString(std::vector<uint8_t> &bytes, const std::string &value) {{
          append16(bytes, static_cast<uint16_t>(value.size()));
          bytes.insert(bytes.end(), value.begin(), value.end());
        }}

        static std::string readMqttString(const std::vector<uint8_t> &bytes, size_t &pos) {{
          const size_t length = (static_cast<size_t>(bytes[pos]) << 8) | bytes[pos + 1];
          pos += 2;
          std::string value(bytes.begin() + static_cast<std::ptrdiff_t>(pos),
                            bytes.begin() + static_cast<std::ptrdiff_t>(pos + length));
          pos += length;
          return value;
        }}

        static int probeQos1() {{
          WiFiClient client;
          RealQos1Publisher publisher(client);
          const std::string topic = telemetryTopic;
          const std::string payload = "{{\\\"device_id\\\":\\\"kitchen-node-01\\\",\\\"seq\\\":1,\\\"metrics\\\":{{\\\"weight_g\\\":0.000}}}}";
          CHECK(publisher.beginPublish(topic.c_str(), payload.c_str()));
          CHECK(client.connectCalls == 1);
          CHECK(client.connectTimeout == 10000);
          CHECK(publisher.busy());
          CHECK(client.output.size() > 12);
          CHECK(client.output[0u] == 0x10);
          uint32_t remaining = 0;
          const size_t fixedEnd = readRemaining(client.output, 1, remaining);
          CHECK(fixedEnd != 0);
          CHECK(client.output.size() == fixedEnd + remaining);
          CHECK(client.output[fixedEnd + 7] == 0x02);
          CHECK(remaining == 10 + 2 + std::strlen(DEVICE_ID) + 7);
          const size_t connectSize = client.output.size();
          client.feed({{0x20, 0x02, 0x00, 0x00}});
          CHECK(publisher.poll() == 0);
          CHECK(client.output.size() > connectSize);
          CHECK(client.output[connectSize] == 0x32);
          CHECK(readRemaining(client.output, connectSize + 1, remaining) != 0);
          CHECK(remaining == topic.size() + payload.size() + 4);
          size_t pos = connectSize;
          size_t encodedLengthBytes = 1;
          while (client.output[connectSize + encodedLengthBytes] & 0x80) encodedLengthBytes++;
          pos = connectSize + 1 + encodedLengthBytes;
          CHECK(readMqttString(client.output, pos) == topic);
          const uint16_t messageId = (static_cast<uint16_t>(client.output[pos]) << 8) | client.output[pos + 1];
          CHECK(messageId != 0);
          pos += 2;
          const std::string sentPayload(client.output.begin() + static_cast<std::ptrdiff_t>(pos), client.output.end());
          CHECK(sentPayload == payload);
          std::vector<uint8_t> expected{{0x32}};
          appendRemaining(expected, remaining);
          appendMqttString(expected, topic);
          append16(expected, messageId);
          expected.insert(expected.end(), payload.begin(), payload.end());
          CHECK(std::vector<uint8_t>(client.output.begin() + static_cast<std::ptrdiff_t>(connectSize), client.output.end()) == expected);
          client.feed({{0x40, 0x02, static_cast<uint8_t>(messageId >> 8), static_cast<uint8_t>(messageId ^ 1)}});
          CHECK(publisher.poll() == -1);
          CHECK(!publisher.connected());

          MQTT_USERNAME = "chef";
          MQTT_PASSWORD = "secret";
          WiFiClient authClient;
          RealQos1Publisher authPublisher(authClient);
          CHECK(authPublisher.beginPublish(topic.c_str(), payload.c_str()));
          CHECK(authClient.output[0u] == 0x10);
          const size_t authFixedEnd = readRemaining(authClient.output, 1, remaining);
          CHECK(authClient.output[authFixedEnd + 7] == 0xc2);
          CHECK(remaining == 10 + 2 + std::strlen(DEVICE_ID) + 7 + 2 + 4 + 2 + 6);
          size_t authPos = authFixedEnd + 10;
          CHECK(readMqttString(authClient.output, authPos) == std::string(DEVICE_ID) + "-uplink");
          CHECK(readMqttString(authClient.output, authPos) == "chef");
          CHECK(readMqttString(authClient.output, authPos) == "secret");

          MQTT_USERNAME = "";
          WiFiClient passwordOnlyClient;
          RealQos1Publisher passwordOnlyPublisher(passwordOnlyClient);
          CHECK(!passwordOnlyPublisher.beginPublish(topic.c_str(), payload.c_str()));
          CHECK(passwordOnlyClient.output.empty());

          MQTT_PASSWORD = "";
          WiFiClient timeoutClient;
          RealQos1Publisher timeoutPublisher(timeoutClient);
          CHECK(timeoutPublisher.beginPublish(topic.c_str(), payload.c_str()));
          nowMs += 2001;
          CHECK(timeoutPublisher.poll() == -1);

          WiFiClient blackholeClient;
          blackholeClient.connectResult = false;
          RealQos1Publisher blackholePublisher(blackholeClient);
          CHECK(!blackholePublisher.beginPublish(topic.c_str(), payload.c_str()));
          CHECK(blackholeClient.connectCalls == 1);
          CHECK(!blackholePublisher.beginPublish(topic.c_str(), payload.c_str()));
          CHECK(blackholeClient.connectCalls == 1);
          nowMs += 5000;
          CHECK(!blackholePublisher.beginPublish(topic.c_str(), payload.c_str()));
          CHECK(blackholeClient.connectCalls == 2);
          CHECK(blackholeClient.connectTimeout == 10000);
          return 0;
        }}

        static uint32_t envelopeSeq(const std::string &payload) {{
          const size_t pos = payload.find("\\\"seq\\\":");
          return static_cast<uint32_t>(std::strtoul(payload.c_str() + pos + 6, nullptr, 10));
        }}

        static int probeConfiguration() {{
          CHECK(configurationReady());
          WIFI_SSID = "YOUR_2_4G_SSID";
          CHECK(!configurationReady());
          WIFI_SSID = "test-wifi";
          WIFI_PASSWORD = "YOUR_WIFI_PASSWORD";
          CHECK(!configurationReady());
          WIFI_PASSWORD = "";
          CHECK(configurationReady());
          MQTT_BROKER = "YOUR_MQTT_BROKER";
          CHECK(!configurationReady());
          MQTT_BROKER = "";
          CHECK(!configurationReady());
          MQTT_BROKER = "127.0.0.1";
          MQTT_PORT = 0;
          CHECK(!configurationReady());
          MQTT_PORT = 1883;
          MQTT_ROOT = "";
          CHECK(!configurationReady());
          MQTT_ROOT = "kitchen";
          DEVICE_ID = "";
          CHECK(!configurationReady());
          DEVICE_ID = "kitchen-node-01";
          MQTT_USERNAME = "";
          MQTT_PASSWORD = "password-only";
          CHECK(!configurationReady());
          MQTT_USERNAME = "user";
          MQTT_PASSWORD = "";
          CHECK(configurationReady());
          MQTT_USERNAME = "";
          CHECK(configurationReady());
          return 0;
        }}

        static int probeMqttSession() {{
          nowMs = 10000;
          lastMqttAttemptMs = 0;
          MQTT_USERNAME = "";
          MQTT_PASSWORD = "";
          CHECK(ensureMqtt());
          CHECK(mqtt.connectCalls == 1);
          CHECK(!mqtt.cleanSession);
          CHECK(mqtt.subscribeQos == 1);
          CHECK(mqtt.username.empty());
          mqtt.disconnect();
          MQTT_USERNAME = "user";
          MQTT_PASSWORD = "pass";
          lastMqttAttemptMs = 0;
          nowMs += MQTT_RETRY_MS;
          CHECK(ensureMqtt());
          CHECK(mqtt.connectCalls == 2);
          CHECK(!mqtt.cleanSession);
          CHECK(mqtt.subscribeQos == 1);
          CHECK(mqtt.username == "user");
          MQTT_USERNAME = "";
          MQTT_PASSWORD = "";
          return 0;
        }}

        static int probeCommand() {{
          commandStoreReady = true;
          commandStore.values.clear();
          commandStore.putBytesCalls = 0;
          commandStore.failPutBytesAt = 0;
          CommandMeta state;
          state.seq = 42;
          snprintf(state.payload, sizeof(state.payload), "%s", "{{\\\"kind\\\":\\\"action\\\"}}");
          state.committed = 1;
          state.started = 1;
          CHECK(saveCommandMeta(state));
          CommandMeta loaded;
          CHECK(loadCommandMeta(loaded));
          CHECK(loaded.seq == 42);
          CHECK(strcmp(loaded.payload, state.payload) == 0);
          CHECK(loaded.committed == 1 && loaded.started == 1);
          std::string &stored = commandStore.values["state"];
          stored.back() ^= 0x01;
          CHECK(!loadCommandMeta(loaded));

          commandStore.values.clear();
          CommandMeta legacy;
          legacy.seq = 41;
          snprintf(legacy.payload, sizeof(legacy.payload), "%s", "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":41}}");
          legacy.committed = 0;
          legacy.started = 0;
          legacy.version = 2;
          CHECK(saveCommandMeta(legacy));
          CHECK(loadCommandMeta(loaded));
          CHECK(loaded.version == 3 && loaded.seq == 41 && !loaded.committed && loaded.started);
          CHECK(commandStore.getBytesLength("state") == sizeof(CommandMeta));
          CommandMeta migrated;
          CHECK(commandStore.getBytes("state", &migrated, sizeof(migrated)) == sizeof(migrated));
          CHECK(migrated.version == 3 && migrated.started == 1);

          commandStore.values.clear();
          char reason[64u] = "";
          const char *missingSeqPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\"}}";
          CHECK(stageAction(missingSeqPayload, reason, sizeof(reason)) == ActionStageResult::Rejected);
          CHECK(std::strcmp(reason, "invalid_payload") == 0);
          CHECK(!commandStore.isKey("state"));
          commandStore.failNextPutBytes = true;
          const char *bootPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":42}}";
          CHECK(stageAction(bootPayload, reason, sizeof(reason)) == ActionStageResult::Unavailable);
          CHECK(!commandStore.isKey("state"));
          commandStore.failNextPutBytes = false;
          CHECK(stageAction(bootPayload, reason, sizeof(reason)) == ActionStageResult::Ready);
          recoverPendingAction();
          CHECK(!actionPending && !actionFaultLatched);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 42 && loaded.committed == 2 && !loaded.started);

          const char *openPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":43}}";
          const char *conflictPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_close\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":44}}";
          CHECK(stageAction(openPayload, reason, sizeof(reason)) == ActionStageResult::Ready);
          CHECK(loadCommandMeta(loaded));
          CHECK(loaded.seq == 43 && !loaded.committed && !loaded.started);
          CHECK(strcmp(loaded.payload, openPayload) == 0);
          CHECK(stageAction(openPayload, reason, sizeof(reason)) == ActionStageResult::Ready);

          forceReadback = true;
          forcedReadback = HIGH;
          actionPendingObserver = &actionPending;
          snprintf(pendingAction, sizeof(pendingAction), "%s", openPayload);
          actionPending = true;
          eventKinds.clear();
          eventData.clear();
          processPendingAction();
          CHECK(observedActionPending);
          CHECK(pendingVisibleDuringQueue);
          CHECK(pinLevels[PIN_RELAY_CH1] == HIGH);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-rejected");
          CHECK(eventData[0u].find("gpio_readback_failed") != std::string::npos);
          CHECK(loadCommandMeta(loaded) && loaded.committed == 2);
          CHECK(stageAction(openPayload, reason, sizeof(reason)) == ActionStageResult::Rejected);
          CHECK(std::strcmp(reason, "stale_or_conflicting_command_seq") == 0);
          CHECK(stageAction(conflictPayload, reason, sizeof(reason)) == ActionStageResult::Ready);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 44 && !loaded.committed);

          forceReadback = false;
          pinLevels[PIN_RELAY_CH1] = HIGH;
          snprintf(pendingAction, sizeof(pendingAction), "%s", conflictPayload);
          actionPending = true;
          eventKinds.clear();
          eventData.clear();
          processPendingAction();
          CHECK(observedActionPending);
          CHECK(pinLevels[PIN_RELAY_CH1] == HIGH);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-ack");
          CHECK(eventData[0u].find("recovered\\\":true") != std::string::npos);
          CHECK(loadCommandMeta(loaded) && loaded.committed == 1 && loaded.seq == 44);
          CHECK(stageAction(conflictPayload, reason, sizeof(reason)) == ActionStageResult::Ready);
          const char *sameSeqConflict = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":44}}";
          CHECK(stageAction(sameSeqConflict, reason, sizeof(reason)) == ActionStageResult::Rejected);
          CHECK(std::strcmp(reason, "stale_or_conflicting_command_seq") == 0);

          const char *commitRetryPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":45}}";
          CHECK(stageAction(commitRetryPayload, reason, sizeof(reason)) == ActionStageResult::Ready);
          observedActionPending = false;
          commandStore.putBytesCalls = 0;
          commandStore.failPutBytesAt = 2;
          snprintf(pendingAction, sizeof(pendingAction), "%s", commitRetryPayload);
          actionPending = true;
          eventKinds.clear();
          eventData.clear();
          processPendingAction();
          CHECK(observedActionPending);
          CHECK(actionPending && actionRetryRequired && !actionFaultLatched);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 45 && !loaded.committed && loaded.started);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-rejected");
          CHECK(eventData[0u].find("command_commit_failed") != std::string::npos);
          eventKinds.clear();
          eventData.clear();
          processPendingAction();
          CHECK(!actionPending);
          CHECK(!actionRetryRequired);
          CHECK(!actionFaultLatched);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 45 && loaded.committed == 1);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-ack");
          CHECK(eventData[0u].find("recovered\\\":true") != std::string::npos);

          const char *ackRetryPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_close\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":46}}";
          CHECK(stageAction(ackRetryPayload, reason, sizeof(reason)) == ActionStageResult::Ready);
          snprintf(pendingAction, sizeof(pendingAction), "%s", ackRetryPayload);
          actionPending = true;
          failNextQueueEvent = true;
          eventKinds.clear();
          eventData.clear();
          processPendingAction();
          CHECK(actionPending && actionRetryRequired && !actionFaultLatched);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 46 && loaded.committed == 1);
          CHECK(eventKinds.empty());
          eventKinds.clear();
          eventData.clear();
          processPendingAction();
          CHECK(!actionPending && !actionRetryRequired && !actionFaultLatched);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-ack");
          CHECK(eventData[0u].find("duplicate\\\":true") != std::string::npos);

          const char *markerRetryPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":47}}";
          CHECK(stageAction(markerRetryPayload, reason, sizeof(reason)) == ActionStageResult::Ready);
          commandStore.putBytesCalls = 0;
          commandStore.failPutBytesAt = 1;
          pinLevels[PIN_RELAY_CH1] = HIGH;
          snprintf(pendingAction, sizeof(pendingAction), "%s", markerRetryPayload);
          actionPending = true;
          eventKinds.clear();
          eventData.clear();
          processPendingAction();
          CHECK(actionPending && actionRetryRequired && !actionFaultLatched);
          CHECK(pinLevels[PIN_RELAY_CH1] == HIGH);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 47 && !loaded.committed && !loaded.started);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-rejected");
          CHECK(eventData[0u].find("command_start_marker_failed") != std::string::npos);
          commandStore.failPutBytesAt = 0;
          eventKinds.clear();
          eventData.clear();
          processPendingAction();
          CHECK(!actionPending && !actionRetryRequired && !actionFaultLatched);
          CHECK(pinLevels[PIN_RELAY_CH1] == LOW);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 47 && loaded.committed == 1 && loaded.started);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-ack");

          const char *terminalWritePayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":48}}";
          CHECK(stageAction(terminalWritePayload, reason, sizeof(reason)) == ActionStageResult::Ready);
          commandStore.putBytesCalls = 0;
          commandStore.failPutBytesAt = 2;
          snprintf(pendingAction, sizeof(pendingAction), "%s", terminalWritePayload);
          actionPending = true;
          forceReadback = true;
          forcedReadback = HIGH;
          forceSafeReadback = false;
          eventKinds.clear();
          eventData.clear();
          processPendingAction();
          CHECK(actionPending && actionRetryRequired && actionFaultLatched);
          CHECK(pinLevels[PIN_RELAY_CH1] == HIGH);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 48 && !loaded.committed && loaded.started);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-rejected");
          CHECK(eventData[0u].find("command_failure_latch_failed") != std::string::npos);
          actionPending = false;
          actionRetryRequired = false;
          actionFaultLatched = false;
          pendingAction[0u] = '\\0';
          recoverPendingAction();
          CHECK(actionFaultLatched && !actionPending);
          CHECK(stageAction(terminalWritePayload, reason, sizeof(reason)) == ActionStageResult::Unavailable);

          commandStore.values.clear();
          commandStore.putBytesCalls = 0;
          commandStore.failPutBytesAt = 0;
          actionPending = false;
          actionRetryRequired = false;
          actionFaultLatched = false;
          forceReadback = false;
          pinLevels[PIN_RELAY_CH1] = HIGH;

          const char *rollbackWritePayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":49}}";
          CHECK(stageAction(rollbackWritePayload, reason, sizeof(reason)) == ActionStageResult::Ready);
          commandStore.putBytesCalls = 0;
          commandStore.failPutBytesAt = 2;
          snprintf(pendingAction, sizeof(pendingAction), "%s", rollbackWritePayload);
          actionPending = true;
          forceReadback = true;
          forcedReadback = HIGH;
          forceSafeReadback = true;
          forcedSafeReadback = LOW;
          eventKinds.clear();
          eventData.clear();
          processPendingAction();
          CHECK(actionPending && actionRetryRequired && actionFaultLatched);
          CHECK(pinLevels[PIN_RELAY_CH1] == HIGH);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 49 && !loaded.committed && loaded.started);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-rejected");
          CHECK(eventData[0u].find("command_failure_latch_failed") != std::string::npos);
          actionPending = false;
          actionRetryRequired = false;
          actionFaultLatched = false;
          pendingAction[0u] = '\\0';
          recoverPendingAction();
          CHECK(actionFaultLatched && !actionPending);

          commandStore.values.clear();
          commandStore.putBytesCalls = 0;
          commandStore.failPutBytesAt = 0;
          actionPending = false;
          actionRetryRequired = false;
          actionFaultLatched = false;
          pinLevels[PIN_RELAY_CH1] = HIGH;

          const char *rollbackFaultPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":50}}";
          CHECK(stageAction(rollbackFaultPayload, reason, sizeof(reason)) == ActionStageResult::Ready);
          snprintf(pendingAction, sizeof(pendingAction), "%s", rollbackFaultPayload);
          actionPending = true;
          forceReadback = true;
          forcedReadback = HIGH;
          forceSafeReadback = true;
          forcedSafeReadback = LOW;
          eventKinds.clear();
          eventData.clear();
          processPendingAction();
          CHECK(actionPending && actionRetryRequired && actionFaultLatched);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 50 && loaded.committed == 3);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-rejected");
          CHECK(eventData[0u].find("gpio_safe_rollback_failed") != std::string::npos);
          const char *afterFaultPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_close\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":51}}";
          CHECK(stageAction(afterFaultPayload, reason, sizeof(reason)) == ActionStageResult::Unavailable);
          CHECK(std::strcmp(reason, "gpio_safe_rollback_failed") == 0);
          forceReadback = false;
          forceSafeReadback = false;
          actionPendingObserver = nullptr;
          return 0;
        }}

        static int probeRecoveryMigration() {{
          commandStoreReady = true;
          commandStore.values.clear();
          commandStore.putBytesCalls = 0;
          commandStore.failPutBytesAt = 0;
          commandStore.failNextPutBytes = false;
          actionPending = false;
          actionExecuting = false;
          actionStaging = false;
          actionRetryRequired = false;
          actionFaultLatched = false;
          pendingAction[0u] = '\\0';
          char reason[64u] = "";
          const char *openPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":70}}";
          CHECK(stageAction(openPayload, reason, sizeof(reason)) == ActionStageResult::Ready);
          recoverPendingAction();
          CHECK(!actionPending && !actionFaultLatched && !actionRetryRequired);
          CHECK(pendingAction[0u] == '\\0');
          CommandMeta loaded;
          CHECK(loadCommandMeta(loaded) && loaded.seq == 70 && loaded.committed == 2 && !loaded.started);
          CHECK(stageAction(openPayload, reason, sizeof(reason)) == ActionStageResult::Rejected);
          const char *newerPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_close\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":71}}";
          CHECK(stageAction(newerPayload, reason, sizeof(reason)) == ActionStageResult::Ready);

          commandStore.values.clear();
          CommandMeta legacy;
          legacy.version = 2;
          legacy.seq = 72;
          const char *committedPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_close\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":72}}";
          snprintf(legacy.payload, sizeof(legacy.payload), "%s", committedPayload);
          legacy.committed = 1;
          legacy.started = 0;
          legacy.crc = 0;
          legacy.crc = crc32Bytes(reinterpret_cast<const uint8_t *>(&legacy), sizeof(legacy));
          CHECK(commandStore.putBytes("state", &legacy, sizeof(legacy)) == sizeof(legacy));
          CHECK(loadCommandMeta(loaded));
          CHECK(loaded.version == 3 && loaded.seq == 72 && loaded.committed == 1 && loaded.started);
          CommandMeta persisted;
          CHECK(commandStore.getBytes("state", &persisted, sizeof(persisted)) == sizeof(persisted));
          CHECK(persisted.version == 3 && persisted.started);
          actionPending = false;
          actionFaultLatched = false;
          eventKinds.clear();
          eventData.clear();
          recoverPendingAction();
          CHECK(!actionPending && !actionFaultLatched);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 72 && loaded.committed == 2);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-rejected");
          CHECK(eventData[0u].find("boot_recovery_safe_failure") != std::string::npos);
          CHECK(stageAction(committedPayload, reason, sizeof(reason)) == ActionStageResult::Rejected);
          CHECK(std::strcmp(reason, "stale_or_conflicting_command_seq") == 0);
          const char *afterLegacyPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":73}}";
          CHECK(stageAction(afterLegacyPayload, reason, sizeof(reason)) == ActionStageResult::Ready);

          commandStore.values.clear();
          CommandMeta committedState;
          committedState.version = 3;
          committedState.seq = 77;
          snprintf(committedState.payload, sizeof(committedState.payload), "%s", committedPayload);
          committedState.committed = 1;
          committedState.started = 1;
          CHECK(saveCommandMeta(committedState));
          actionPending = false;
          actionFaultLatched = false;
          commandStore.failNextPutBytes = true;
          recoverPendingAction();
          CHECK(actionFaultLatched && !actionPending);
          CHECK(loadCommandMeta(loaded) && loaded.seq == 77 && loaded.committed == 1);
          commandStore.failNextPutBytes = false;

          commandStore.values.clear();
          legacy.seq = 74;
          snprintf(legacy.payload, sizeof(legacy.payload), "%s", openPayload);
          legacy.committed = 0;
          legacy.crc = 0;
          legacy.crc = crc32Bytes(reinterpret_cast<const uint8_t *>(&legacy), sizeof(legacy));
          CHECK(commandStore.putBytes("state", &legacy, sizeof(legacy)) == sizeof(legacy));
          CHECK(loadCommandMeta(loaded));
          CHECK(loaded.version == 3 && loaded.seq == 74 && loaded.committed == 0 && loaded.started);
          actionPending = false;
          actionFaultLatched = false;
          recoverPendingAction();
          CHECK(actionFaultLatched && !actionPending);
          const char *afterUnknownPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_close\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":75}}";
          CHECK(stageAction(afterUnknownPayload, reason, sizeof(reason)) == ActionStageResult::Unavailable);

          commandStore.values.clear();
          CommandMeta invalidState;
          invalidState.version = 3;
          invalidState.seq = 78;
          snprintf(invalidState.payload, sizeof(invalidState.payload), "%s", openPayload);
          invalidState.committed = 4;
          invalidState.started = 0;
          CHECK(saveCommandMeta(invalidState));
          CHECK(!loadCommandMeta(loaded));
          actionPending = false;
          actionFaultLatched = false;
          recoverPendingAction();
          CHECK(actionFaultLatched && !actionPending);
          const char *afterInvalidPayload = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_close\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":79}}";
          CHECK(stageAction(afterInvalidPayload, reason, sizeof(reason)) == ActionStageResult::Unavailable);

          commandStore.values.clear();
          legacy.seq = 76;
          legacy.committed = 1;
          legacy.crc = 0;
          legacy.crc = crc32Bytes(reinterpret_cast<const uint8_t *>(&legacy), sizeof(legacy));
          CHECK(commandStore.putBytes("state", &legacy, sizeof(legacy)) == sizeof(legacy));
          commandStore.failNextPutBytes = true;
          CHECK(!loadCommandMeta(loaded));
          commandStore.failNextPutBytes = false;
          commandStore.values["state"].back() ^= 0x01;
          CHECK(!loadCommandMeta(loaded));
          return 0;
        }}

        static int probeActionRace() {{
          commandStoreReady = true;
          commandStore.values.clear();
          commandStore.putBytesCalls = 0;
          commandStore.failPutBytesAt = 0;
          actionPending = false;
          actionExecuting = false;
          actionStaging = false;
          actionRetryRequired = false;
          actionFaultLatched = false;
          pinLevels[PIN_RELAY_CH1] = HIGH;
          mqtt.connectedFlag = true;
          eventKinds.clear();
          eventData.clear();
          actionStaging = true;
          actionRetryRequired = true;
          processPendingAction();
          CHECK(actionStaging && actionRetryRequired && !actionExecuting && !actionPending);
          actionStaging = false;
          actionRetryRequired = false;

          commandStoreReady = false;
          char unavailablePayload[] = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":59}}";
          onMqttMessage(const_cast<char *>(actionsTopic),
                        reinterpret_cast<uint8_t *>(unavailablePayload),
                        static_cast<unsigned int>(std::strlen(unavailablePayload)));
          CHECK(!actionStaging && !actionPending && !mqtt.connectedFlag);
          commandStoreReady = true;
          mqtt.connectedFlag = true;

          static bool injected = false;
          injected = false;
          beforeActionCleanup = [] {{
            char payload[] = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":60}}";
            injected = true;
            onMqttMessage(const_cast<char *>(actionsTopic),
                          reinterpret_cast<uint8_t *>(payload),
                          static_cast<unsigned int>(std::strlen(payload)));
          }};
          processPendingAction();
          CHECK(injected);
          CHECK(!actionPending && !actionExecuting);
          CHECK(!mqtt.connectedFlag);
          CHECK(eventKinds.empty());
          CHECK(commandStore.values.empty());

          beforeActionCleanup = nullptr;
          mqtt.connectedFlag = true;
          char payload[] = "{{\\\"kind\\\":\\\"action\\\",\\\"action\\\":\\\"gas_valve_open\\\",\\\"channel\\\":\\\"CH1\\\",\\\"seq\\\":60}}";
          onMqttMessage(const_cast<char *>(actionsTopic),
                        reinterpret_cast<uint8_t *>(payload),
                        static_cast<unsigned int>(std::strlen(payload)));
          CHECK(actionPending);
          processPendingAction();
          CHECK(!actionPending && !actionExecuting);
          CHECK(pinLevels[PIN_RELAY_CH1] == LOW);
          CHECK(eventKinds.size() == 1 && eventKinds[0u] == "action-ack");
          return 0;
        }}

        static int probeQueue() {{
          Preferences storage;
          OfflineQueue queue(storage);
          CHECK(queue.begin());
          CHECK(queue.enqueue("action-ack", "{{\\\"kind\\\":\\\"action-ack\\\"}}", true));
          for (int i = 0; i < 8; i++) {{
            CHECK(queue.enqueue("telemetry", "{{\\\"kind\\\":\\\"telemetry\\\"}}", false));
          }}
          for (int i = 0; i < 8; i++) {{
            CHECK(queue.enqueue("action-ack", "{{\\\"kind\\\":\\\"action-ack\\\"}}", true));
          }}
          CHECK(queue.pending() == 16);
          CHECK(queue.enqueue("action-ack", "{{\\\"kind\\\":\\\"action-ack\\\"}}", true));
          CHECK(queue.pending() == 16);
          CHECK(!queue.halted());
          Qos1Publisher sink;
          for (int i = 0; i < 32 && queue.pending() != 0; i++) CHECK(queue.flush(sink));
          CHECK(queue.pending() == 0);
          CHECK(sink.payloads.size() == 17);
          uint32_t previous = 0;
          for (const auto &payload : sink.payloads) {{
            const uint32_t seq = envelopeSeq(payload);
            CHECK(seq > previous);
            previous = seq;
          }}
          CHECK(sink.payloads.back().find("queue-loss") != std::string::npos);
          OfflineQueue recoveredQueue(storage);
          CHECK(recoveredQueue.begin());
          CHECK(!recoveredQueue.halted());
          CHECK(recoveredQueue.pending() == 0);

          Preferences pipeStorage;
          OfflineQueue pipeQueue(pipeStorage);
          CHECK(pipeQueue.begin());
          CHECK(pipeQueue.enqueue("action-rejected", "{{\\\"action\\\":\\\"x|y\\\"}}", true));
          OfflineQueue recoveredPipeQueue(pipeStorage);
          CHECK(recoveredPipeQueue.begin());
          CHECK(!recoveredPipeQueue.halted());
          Qos1Publisher pipeSink;
          CHECK(recoveredPipeQueue.flush(pipeSink));
          CHECK(pipeSink.payloads.size() == 1);
          CHECK(pipeSink.payloads[0u].find("x|y") != std::string::npos);

          Preferences compactionStorage;
          OfflineQueue compactionQueue(compactionStorage);
          CHECK(compactionQueue.begin());
          CHECK(compactionQueue.enqueue("action-ack", "{{\\\"kind\\\":\\\"action-ack\\\"}}", true));
          for (int i = 0; i < 7; i++) {{
            CHECK(compactionQueue.enqueue("telemetry", "{{\\\"kind\\\":\\\"telemetry\\\"}}", false));
          }}
          const auto recordsBefore = compactionStorage.values;
          compactionStorage.failNextPutBytes = true;
          CHECK(!compactionQueue.enqueue("telemetry", "{{\\\"kind\\\":\\\"telemetry\\\"}}", false));
          CHECK(compactionQueue.halted());
          for (const auto &entry : recordsBefore) {{
            if (entry.first.rfind("r", 0) != 0) continue;
            CHECK(compactionStorage.values[entry.first] == entry.second);
          }}
          CHECK(compactionStorage.getUInt("halt", 0) == 1);

          Preferences writeFailureStorage;
          OfflineQueue writeFailureQueue(writeFailureStorage);
          CHECK(writeFailureQueue.begin());
          writeFailureStorage.failNextPutString = true;
          CHECK(!writeFailureQueue.enqueue("action-ack", "{{\\\"kind\\\":\\\"action-ack\\\"}}", true));
          CHECK(writeFailureQueue.pending() == 0);
          Qos1Publisher writeFailureSink;
          for (int i = 0; i < 4 && writeFailureSink.payloads.size() < 1; i++) {{
            CHECK(writeFailureQueue.flush(writeFailureSink));
          }}
          CHECK(writeFailureSink.payloads.size() == 1);
          CHECK(writeFailureSink.payloads[0u].find("lost_critical\\\":1") != std::string::npos);

          Preferences metaFailureStorage;
          OfflineQueue metaFailureQueue(metaFailureStorage);
          CHECK(metaFailureQueue.begin());
          metaFailureStorage.failNextPutBytes = true;
          CHECK(!metaFailureQueue.enqueue("action-ack", "{{\\\"kind\\\":\\\"action-ack\\\"}}", true));
          CHECK(metaFailureQueue.pending() == 0);
          Qos1Publisher metaFailureSink;
          for (int i = 0; i < 4 && metaFailureSink.payloads.size() < 1; i++) {{
            CHECK(metaFailureQueue.flush(metaFailureSink));
          }}
          CHECK(metaFailureSink.payloads.size() == 1);
          CHECK(metaFailureSink.payloads[0u].find("lost_critical\\\":1") != std::string::npos);

          Preferences corruptStorage;
          OfflineQueue corruptQueue(corruptStorage);
          CHECK(corruptQueue.begin());
          CHECK(corruptQueue.enqueue("action-ack", "{{\\\"kind\\\":\\\"action-ack\\\"}}", true));
          corruptStorage.values["r0"] = "broken-record";
          OfflineQueue recoveredCorruptQueue(corruptStorage);
          CHECK(recoveredCorruptQueue.begin());
          CHECK(recoveredCorruptQueue.halted());
          CHECK(corruptStorage.values["r0"] == "broken-record");
          OfflineQueue haltedQueue(corruptStorage);
          CHECK(haltedQueue.begin());
          CHECK(haltedQueue.halted());

          Preferences overflowStorage;
          OfflineQueue overflowQueue(overflowStorage);
          CHECK(overflowQueue.begin());
          CHECK(overflowQueue.enqueue("action-ack", "{{\\\"kind\\\":\\\"action-ack\\\"}}", true));
          const std::string overflowPrefix = "4294967296|1|action-ack|{{}}|";
          const uint32_t overflowCrc = crc32Bytes(
              reinterpret_cast<const uint8_t *>(overflowPrefix.data()), overflowPrefix.size() - 1);
          overflowStorage.values["r0"] = overflowPrefix + std::to_string(overflowCrc);
          OfflineQueue recoveredOverflowQueue(overflowStorage);
          CHECK(recoveredOverflowQueue.begin());
          CHECK(recoveredOverflowQueue.halted());
          return 0;
        }}

        int main() {{
          CHECK(probeConfiguration() == 0);
          CHECK(probeQos1() == 0);
          CHECK(probeMqttSession() == 0);
          CHECK(probeCommand() == 0);
          CHECK(probeRecoveryMigration() == 0);
          CHECK(probeActionRace() == 0);
          CHECK(probeQueue() == 0);
          std::cout << "native firmware probes passed\\n";
          return 0;
        }}
        """
    )


@pytest.mark.skipif(shutil.which("g++") is None, reason="native C++ compiler unavailable")
def test_native_mqtt_and_queue_fault_probes() -> None:
    with tempfile.TemporaryDirectory(prefix="kitchen-fw-probe-", dir=Path.home()) as temporary:
        build_dir = Path(temporary)
        source = build_dir / "firmware_probe.cpp"
        executable = build_dir / "firmware_probe.exe"
        source.write_text(_native_probe_source(), encoding="utf-8")
        environment = os.environ.copy()
        environment["TMP"] = str(build_dir)
        environment["TEMP"] = str(build_dir)
        compiled = subprocess.run(
            [shutil.which("g++"), "-std=c++17", "-Wall", "-Wextra", "-Werror", str(source), "-o", str(executable)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
        )
        assert compiled.returncode == 0, compiled.stdout + compiled.stderr
        ran = subprocess.run(
            [str(executable)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
        )
        assert ran.returncode == 0, ran.stdout + ran.stderr
        assert "native firmware probes passed" in ran.stdout
