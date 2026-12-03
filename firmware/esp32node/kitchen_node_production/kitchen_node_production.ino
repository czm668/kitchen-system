#include <SPI.h>
#include <WiFi.h>
#include <PubSubClient.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <HX711.h>
#include <MFRC522.h>
#include <Preferences.h>

#if __has_include("secrets.h")
#include "secrets.h"
#else
#error "Copy secrets.h.example to secrets.h and fill in WiFi/MQTT settings"
#endif

// MQ-2 标定完成（2026-12-03）：洁净空气基线 60s median=76 counts（0.019），
// 预热爬升已结束，证据见 02_项目代码/kitchen/var/mq2_baseline_20261203.log。
// 经用户授权置 1，gas_level 开始发布（10k/10k 分压实物口径）。
#ifndef MQ2_ENABLED
#define MQ2_ENABLED 1
#endif
#ifndef BUZZER_ENABLED
#define BUZZER_ENABLED 0
#endif
#ifndef DS18B20_FRIDGE_ROM
#define DS18B20_FRIDGE_ROM ""
#endif
#ifndef DS18B20_FREEZER_ROM
#define DS18B20_FREEZER_ROM ""
#endif
#ifndef DS18B20_SAMPLE_ROM
#define DS18B20_SAMPLE_ROM ""
#endif

constexpr uint8_t PIN_TFT_CS = 14;
constexpr uint8_t PIN_TFT_DC = 15;
constexpr uint8_t PIN_TFT_RST = 16;
constexpr uint8_t PIN_TOUCH_CS = 17;
constexpr uint8_t PIN_MOSI = 11;
constexpr uint8_t PIN_SCLK = 12;
constexpr uint8_t PIN_MISO = 13;
constexpr uint8_t PIN_RC522_CS = 21;
constexpr uint8_t PIN_RC522_RST = 47;
constexpr uint8_t PIN_MAX6675_CS = 38;
constexpr uint8_t PIN_MAX6675_CS2 = 18;
constexpr uint8_t PIN_DHT11 = 6;
constexpr uint8_t PIN_DS18B20 = 7;
constexpr uint8_t PIN_HX711_DT = 4;
constexpr uint8_t PIN_HX711_SCK = 5;
constexpr uint8_t PIN_FLAME_A = 1;
constexpr uint8_t PIN_FLAME_B = 2;
constexpr uint8_t PIN_RELAY_CH1 = 40;
constexpr uint8_t PIN_FAN_DRIVER = 41;
constexpr uint8_t PIN_RELAY_CH3 = 42;
constexpr uint8_t PIN_BUZZER = 48;
constexpr uint8_t PIN_MQ2_AO = 8;

constexpr uint32_t MAX6675_SPI_HZ = 1000000;
constexpr float MAX6675_MAX_CELSIUS = 1023.75f;
constexpr float MAX6675_MAX_STEP_CELSIUS = 20.0f;
constexpr uint8_t MAX6675_STABLE_SAMPLES = 3;
constexpr uint32_t DHT11_INTERVAL_MS = 2000;
constexpr uint32_t DS18B20_INTERVAL_MS = 2000;
constexpr uint32_t HX711_INTERVAL_MS = 100;
constexpr uint32_t FLAME_INTERVAL_MS = 250;
constexpr uint32_t MQ2_INTERVAL_MS = 1000;
constexpr uint32_t MAX6675_INTERVAL_MS = 1000;
constexpr uint32_t TELEMETRY_INTERVAL_MS = 2000;
constexpr uint32_t MQTT_RETRY_MS = 5000;
constexpr uint32_t WIFI_RETRY_MS = 10000;
constexpr uint32_t RFID_COOLDOWN_MS = 2000;
constexpr float HX711_TARE_RAW = -38279.3f;
constexpr float HX711_COUNTS_PER_GRAM = 205.563f;
// 空载置零容差带（2026-12-03 用户拍板"固件空载置零"）：空载实测漂移 -2.6~-3.0g
// （蠕变/温漂），窄幅 (-0.5,0) 吃不住，负值进网关后触发"超量程"工单（范围
// [0,30000] 不容负）。±20g 内的负值判为空载偏移归零；超出容差带的负值保留
// 上报，真硬件故障（如称重台受损大负读）不被掩盖。改 HX711_TARE_RAW 属
// 标定流程（06 文档），不在本修复内动。
constexpr float HX711_ZERO_BAND_GRAMS = 20.0f;
constexpr uint16_t QUEUE_CAPACITY = 16;
constexpr uint16_t QUEUE_CRITICAL_RESERVE = 8;
constexpr size_t QUEUE_PAYLOAD_CAPACITY = 512;
constexpr size_t QUEUE_KIND_CAPACITY = 24;
constexpr size_t ACTION_PAYLOAD_CAPACITY = 512;
constexpr uint8_t QUEUE_FORMAT_VERSION = 3;

SPISettings max6675SpiSettings(MAX6675_SPI_HZ, MSBFIRST, SPI_MODE0);
WiFiClient wifiClient;
WiFiClient uplinkClient;
PubSubClient mqtt(wifiClient);
MFRC522 mfrc522(PIN_RC522_CS, PIN_RC522_RST);
OneWire oneWire(PIN_DS18B20);
DallasTemperature ds18b20(&oneWire);
HX711 hx711;

String mqttClientId;
char telemetryTopic[96];
char eventsTopic[96];
char actionsTopic[96];

Preferences queueStore;
Preferences commandStore;
SemaphoreHandle_t queueAccessMux = xSemaphoreCreateMutex();
bool commandStoreReady = false;
char pendingAction[ACTION_PAYLOAD_CAPACITY];
volatile bool actionPending = false;
volatile bool actionExecuting = false;
volatile bool actionStaging = false;
volatile bool actionInputDropped = false;
bool actionRetryRequired = false;
volatile bool actionFaultLatched = false;
char actionDropReason[64] = "action_callback_busy_or_too_large";
portMUX_TYPE actionInputMux = portMUX_INITIALIZER_UNLOCKED;
uint16_t mq2Raw = 0;
bool mq2Valid = false;
uint16_t flameARaw = 0;
uint16_t flameBRaw = 0;
uint8_t ds18b20Count = 0;
bool ds18b20ChannelValid[3] = {false, false, false};
float ds18b20Temperatures[3] = {NAN, NAN, NAN};

float dhtTemperature = 0.0f;
float dhtHumidity = 0.0f;
bool dhtValid = false;
float max6675Ch1 = 0.0f;
float max6675Ch2 = 0.0f;
bool max6675Ch1Valid = false;
bool max6675Ch2Valid = false;
struct Max6675State {
  float last = NAN;
  float candidate = NAN;
  uint8_t candidateCount = 0;
  bool valid = false;
};
Max6675State max6675Ch1State;
Max6675State max6675Ch2State;
float weightGrams = 0.0f;
bool weightValid = false;
uint32_t lastRfidPublishMs = 0;
uint32_t lastWifiAttemptMs = 0;
uint32_t lastMqttAttemptMs = 0;

enum class ActionStageResult : uint8_t;

struct ActionCommand {
  char action[40] = "";
  char channel[24] = "";
  char deviceId[48] = "";
  bool hasSeq = false;
  uint32_t seq = 0;
};

struct CommandMeta {
  uint32_t magic = 0x4E434332u;
  uint16_t version = 3;
  uint16_t reserved = 0;
  uint32_t seq = 0;
  char payload[ACTION_PAYLOAD_CAPACITY] = "";
  uint8_t committed = 1;  // 0=pending, 1=committed, 2=safe failure, 3=unverified rollback.
  uint8_t started = 0;    // Write-ahead marker: GPIO driving may already have happened.
  uint8_t padding[2] = {0, 0};
  uint32_t crc = 0;
};

bool waitForPinLevel(uint8_t pin, uint8_t level) {
  const uint32_t start = micros();
  while (digitalRead(pin) != level) {
    if (micros() - start > 100) {
      return false;
    }
  }
  return true;
}

bool readDht11(float &temperature, float &humidity) {
  uint8_t data[5] = {0};

  pinMode(PIN_DHT11, OUTPUT);
  digitalWrite(PIN_DHT11, LOW);
  delay(18);
  digitalWrite(PIN_DHT11, HIGH);
  delayMicroseconds(30);
  pinMode(PIN_DHT11, INPUT_PULLUP);

  if (!waitForPinLevel(PIN_DHT11, LOW) ||
      !waitForPinLevel(PIN_DHT11, HIGH) ||
      !waitForPinLevel(PIN_DHT11, LOW)) {
    pinMode(PIN_DHT11, OUTPUT);
    digitalWrite(PIN_DHT11, HIGH);
    return false;
  }

  for (uint8_t bit = 0; bit < 40; bit++) {
    if (!waitForPinLevel(PIN_DHT11, HIGH)) {
      pinMode(PIN_DHT11, OUTPUT);
      digitalWrite(PIN_DHT11, HIGH);
      return false;
    }
    const uint32_t highStart = micros();
    if (!waitForPinLevel(PIN_DHT11, LOW)) {
      pinMode(PIN_DHT11, OUTPUT);
      digitalWrite(PIN_DHT11, HIGH);
      return false;
    }
    data[bit / 8] <<= 1;
    if (micros() - highStart > 45) {
      data[bit / 8] |= 0x01;
    }
  }

  pinMode(PIN_DHT11, OUTPUT);
  digitalWrite(PIN_DHT11, HIGH);
  if (data[4] != static_cast<uint8_t>(data[0] + data[1] + data[2] + data[3])) {
    return false;
  }

  humidity = data[0] + data[1] * 0.1f;
  temperature = data[2] + (data[3] & 0x7F) * 0.1f;
  if ((data[3] & 0x80) != 0) {
    temperature = -temperature;
  }
  return true;
}

bool readMax6675Celsius(uint8_t csPin, Max6675State &state) {
  SPI.beginTransaction(max6675SpiSettings);
  digitalWrite(csPin, LOW);
  delayMicroseconds(1);
  const uint8_t highByte = SPI.transfer(0x00);
  const uint8_t lowByte = SPI.transfer(0x00);
  digitalWrite(csPin, HIGH);
  SPI.endTransaction();

  const uint16_t raw = (static_cast<uint16_t>(highByte) << 8) | lowByte;
  const float celsius = static_cast<float>(raw >> 3) * 0.25f;
  if ((raw & 0x0004) != 0 || (raw & 0x0003) != 0 || !isfinite(celsius) ||
      celsius < 0.0f || celsius > MAX6675_MAX_CELSIUS) {
    state.valid = false;
    state.candidate = NAN;
    state.candidateCount = 0;
    return false;
  }

  if (!isfinite(state.last)) {
    if (!isfinite(state.candidate) || fabs(celsius - state.candidate) <= 1.0f) {
      state.candidate = celsius;
      state.candidateCount++;
    } else {
      state.candidate = celsius;
      state.candidateCount = 1;
    }
    if (state.candidateCount >= MAX6675_STABLE_SAMPLES) {
      state.last = celsius;
      state.valid = true;
      state.candidate = NAN;
      state.candidateCount = 0;
    }
    return state.valid;
  }

  if (fabs(celsius - state.last) <= MAX6675_MAX_STEP_CELSIUS) {
    state.last = celsius;
    state.valid = true;
    state.candidate = NAN;
    state.candidateCount = 0;
    return true;
  }

  if (!isfinite(state.candidate) || fabs(celsius - state.candidate) <= 1.0f) {
    state.candidate = celsius;
    state.candidateCount++;
  } else {
    state.candidate = celsius;
    state.candidateCount = 1;
  }
  state.valid = false;
  if (state.candidateCount >= MAX6675_STABLE_SAMPLES) {
    state.last = celsius;
    state.valid = true;
    state.candidate = NAN;
    state.candidateCount = 0;
  }
  return state.valid;
}

void appendMetric(char *buffer, size_t capacity, size_t &used, bool &first,
                  const char *name, float value) {
  if (!isfinite(value) || used >= capacity) {
    return;
  }
  const int written = snprintf(buffer + used, capacity - used, "%s\"%s\":%.3f",
                               first ? "" : ",", name, value);
  if (written > 0 && static_cast<size_t>(written) < capacity - used) {
    used += static_cast<size_t>(written);
    first = false;
  }
}

bool readWeightGrams(float &weight) {
  static double sampleSum = 0.0;
  static uint8_t sampleCount = 0;
  if (!hx711.is_ready()) {
    return false;
  }
  const float raw = hx711.read(0);
  if (hx711.getLastError() != HX711_OK || raw == 0.0f) {
    sampleSum = 0.0;
    sampleCount = 0;
    return false;
  }
  sampleSum += raw;
  sampleCount++;
  if (sampleCount < 20) {
    return false;
  }
  const float average = static_cast<float>(sampleSum / 20.0);
  sampleSum = 0.0;
  sampleCount = 0;
  weight = (average - HX711_TARE_RAW) / HX711_COUNTS_PER_GRAM;
  if (weight < 0.0f && weight > -HX711_ZERO_BAND_GRAMS) {
    // 空载偏移/漂移置零（2026-12-03 用户拍板），容差带见常量定义处
    weight = 0.0f;
  }
  return isfinite(weight);
}

// ---- 上行链路调试打印（2026-12-03）----
// 症状：开机发布 1 帧后永久静默（TCP 挂着无流量、不重连、串口无报错、队列正常入队）。
// 排查发现 connect() 的 TCP 失败路径完全静默 + 5s 限速静默重试，符合"串口无报错"。
// 本埋点覆盖状态机所有静默失败/状态变迁；定位后置 UPLINK_DEBUG 0 即编译剔除。
#ifndef UPLINK_DEBUG
#define UPLINK_DEBUG 1
#endif
#if UPLINK_DEBUG
#define ULOG(fmt, ...) \
  Serial.printf("[UPLINK][%ums] " fmt "\n", millis(), ##__VA_ARGS__)
#else
#define ULOG(fmt, ...)
#endif

class Qos1Publisher {
 public:
  explicit Qos1Publisher(WiFiClient &transport) : client(transport) {}

  bool beginPublish(const char *topic, const char *payload) {
    if (state != State::Idle || topic == nullptr || payload == nullptr) {
      ULOG("beginPublish reject: state=%u topicNull=%d payloadNull=%d",
           static_cast<unsigned>(state), topic == nullptr ? 1 : 0,
           payload == nullptr ? 1 : 0);
      return false;
    }
    const size_t topicLength = strlen(topic);
    const size_t payloadLength = strlen(payload);
    if (topicLength == 0 || topicLength >= sizeof(topicBuffer) ||
        payloadLength >= sizeof(payloadBuffer)) {
      ULOG("beginPublish reject: size topicLen=%u payloadLen=%u",
           static_cast<unsigned>(topicLength),
           static_cast<unsigned>(payloadLength));
      return false;
    }
    snprintf(topicBuffer, sizeof(topicBuffer), "%s", topic);
    snprintf(payloadBuffer, sizeof(payloadBuffer), "%s", payload);
    if (!isConnected) {
      // connect() 自身带限速日志；此处限速窗口内会静默返回 false，不打日志防刷屏
      return connect();
    }
    if (!sendPublish()) {
      disconnect();
      return false;
    }
    return true;
  }

  int poll() {
    if (state == State::Idle) return 0;
    if (static_cast<int32_t>(millis() - deadline) >= 0) {
      ULOG("TIMEOUT state=%u mid=%u -> disconnect",
           static_cast<unsigned>(state), static_cast<unsigned>(messageId));
      dbgTimeouts++;
      disconnect();
      return -1;
    }
    if (client.available() < 4) return 0;
    uint8_t packet[4];
    if (client.read(packet, sizeof(packet)) != sizeof(packet)) {
      ULOG("read short of 4 bytes state=%u", static_cast<unsigned>(state));
      disconnect();
      return -1;
    }
    if (state == State::WaitConnAck) {
      if (packet[0] != 0x20 || packet[1] != 0x02 ||
          packet[2] != 0x00 || packet[3] != 0x00) {
        ULOG("BAD CONNACK: %02X %02X %02X %02X",
             packet[0], packet[1], packet[2], packet[3]);
        disconnect();
        return -1;
      }
      isConnected = true;
      dbgConnOk++;
      if (!sendPublish()) {
        disconnect();
        return -1;
      }
      return 0;
    }
    if (packet[0] != 0x40 || packet[1] != 0x02 ||
        packet[2] != static_cast<uint8_t>(messageId >> 8) ||
        packet[3] != static_cast<uint8_t>(messageId)) {
      ULOG("BAD PUBACK: got %02X %02X %02X %02X expect mid=%u state=%u",
           packet[0], packet[1], packet[2], packet[3],
           static_cast<unsigned>(messageId), static_cast<unsigned>(state));
      disconnect();
      return -1;
    }
    state = State::Idle;
    dbgPublishOk++;
    ULOG("PUBACK ok mid=%u (frame delivered)",
         static_cast<unsigned>(messageId));
    return 1;
  }

  bool busy() const { return state != State::Idle; }
  bool connected() const { return isConnected; }

  // 调试计数器：uplinkTask 周期摘要读取，无锁容忍瞬态读
  uint32_t dbgPublishOk = 0;
  uint32_t dbgPublishSent = 0;
  uint32_t dbgConnAttempts = 0;
  uint32_t dbgConnOk = 0;
  uint32_t dbgTimeouts = 0;
  uint8_t dbgState() const { return static_cast<uint8_t>(state); }

 private:
  enum class State : uint8_t { Idle, WaitConnAck, WaitPubAck };

  WiFiClient &client;
  State state = State::Idle;
  bool isConnected = false;
  uint16_t messageId = 0;
  bool connectAttempted = false;
  uint32_t lastConnectAttemptMs = 0;
  uint32_t deadline = 0;
  char topicBuffer[128] = "";
  char payloadBuffer[QUEUE_PAYLOAD_CAPACITY + 160] = "";

  bool writeAll(const uint8_t *data, size_t length) {
    const uint32_t writeDeadline = millis() + 1000;
    size_t written = 0;
    while (written < length) {
      if (static_cast<int32_t>(millis() - writeDeadline) >= 0) {
        ULOG("writeAll TIMEOUT: %u/%u bytes",
             static_cast<unsigned>(written), static_cast<unsigned>(length));
        return false;
      }
      const size_t count = client.write(data + written, length - written);
      if (count == 0) {
        delay(1);
        continue;
      }
      written += count;
    }
    return true;
  }

  bool writeUint16(uint16_t value) {
    const uint8_t bytes[2] = {static_cast<uint8_t>(value >> 8),
                             static_cast<uint8_t>(value)};
    return writeAll(bytes, sizeof(bytes));
  }

  bool writeMqttString(const char *value) {
    const size_t length = strlen(value);
    return length <= 65535 && writeUint16(static_cast<uint16_t>(length)) &&
           writeAll(reinterpret_cast<const uint8_t *>(value), length);
  }

  bool writePacketHeader(uint8_t header, uint32_t remaining) {
    uint8_t bytes[5];
    bytes[0] = header;
    size_t used = 1;
    do {
      uint8_t digit = remaining % 128;
      remaining /= 128;
      if (remaining > 0) digit |= 0x80;
      bytes[used++] = digit;
    } while (remaining > 0 && used < sizeof(bytes));
    if (remaining > 0) return false;
    return writeAll(bytes, used);
  }

  bool sendPublish() {
    messageId = messageId == 65535 ? 1 : messageId + 1;
    const uint32_t remaining = static_cast<uint32_t>(
        strlen(topicBuffer) + strlen(payloadBuffer) + 4);
    ULOG("PUBLISH send mid=%u topic=%s remaining=%u",
         static_cast<unsigned>(messageId), topicBuffer,
         static_cast<unsigned>(remaining));
    if (!writePacketHeader(0x32, remaining) ||
        !writeMqttString(topicBuffer) || !writeUint16(messageId) ||
        !writeAll(reinterpret_cast<const uint8_t *>(payloadBuffer),
                  strlen(payloadBuffer))) {
      ULOG("PUBLISH write FAILED mid=%u", static_cast<unsigned>(messageId));
      return false;
    }
    state = State::WaitPubAck;
    deadline = millis() + 2000;
    dbgPublishSent++;
    return true;
  }

  bool connect() {
    const uint32_t now = millis();
    if (connectAttempted && now - lastConnectAttemptMs < 5000) {
      return false;
    }
    lastConnectAttemptMs = now;
    connectAttempted = true;
    dbgConnAttempts++;
    disconnect();
    const bool hasUser = strlen(MQTT_USERNAME) > 0;
    const bool hasPass = strlen(MQTT_PASSWORD) > 0;
    if (hasPass && !hasUser) {
      ULOG("connect config error: password without user");
      return false;
    }
    if (!client.connect(MQTT_BROKER, MQTT_PORT, 10000)) {
      // 旧固件此处 50ms 超时几乎必失败且完全静默——本次埋点重点验证项
      ULOG("TCP connect FAILED %s:%u -> silent retry in 5s", MQTT_BROKER,
           static_cast<unsigned>(MQTT_PORT));
      return false;
    }
    const String clientId = String(DEVICE_ID) + "-uplink";
    uint8_t flags = 0x02 | (hasUser ? 0x80 : 0) | (hasPass ? 0x40 : 0);
    const uint32_t remaining = 10 + clientId.length() + 2 +
                               (hasUser ? strlen(MQTT_USERNAME) + 2 : 0) +
                               (hasPass ? strlen(MQTT_PASSWORD) + 2 : 0);
    // keepalive=30s：遥测 ~2s 一帧足够续命；断链后 broker 才能及时清理会话
    const uint8_t variableHeader[] = {0x00, 0x04, 'M', 'Q', 'T', 'T',
                                      0x04, flags, 0x00, 0x1E};
    if (!writePacketHeader(0x10, remaining) ||
        !writeAll(variableHeader, sizeof(variableHeader)) ||
        !writeMqttString(clientId.c_str()) ||
        (hasUser && !writeMqttString(MQTT_USERNAME)) ||
        (hasPass && !writeMqttString(MQTT_PASSWORD))) {
      ULOG("CONNECT write failed");
      disconnect();
      return false;
    }
    state = State::WaitConnAck;
    deadline = millis() + 2000;
    ULOG("CONNECT sent (clean=1 keepalive=30), waiting CONNACK 2s");
    return true;
  }

  void disconnect() {
    ULOG("disconnect (state=%u tcp=%d)", static_cast<unsigned>(state),
         isConnected ? 1 : 0);
    client.stop();
    state = State::Idle;
    isConnected = false;
  }
};

Qos1Publisher uplink(uplinkClient);

struct QueueRecord {
  uint32_t seq = 0;
  bool critical = false;
  char kind[QUEUE_KIND_CAPACITY] = "";
  char payload[QUEUE_PAYLOAD_CAPACITY] = "";
};

uint32_t crc32Bytes(const uint8_t *data, size_t length) {
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0; i < length; i++) {
    crc ^= data[i];
    for (uint8_t bit = 0; bit < 8; bit++) {
      crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
    }
  }
  return ~crc;
}

bool saveCommandMeta(CommandMeta &state);

bool loadCommandMeta(CommandMeta &state) {
  if (!commandStoreReady) return false;
  if (!commandStore.isKey("state")) return true;
  if (commandStore.getBytesLength("state") != sizeof(CommandMeta)) return false;
  CommandMeta loaded;
  if (commandStore.getBytes("state", &loaded, sizeof(loaded)) != sizeof(loaded)) {
    return false;
  }
  const uint32_t storedCrc = loaded.crc;
  loaded.crc = 0;
  if (loaded.magic != state.magic ||
      (loaded.version != state.version && loaded.version != 2) ||
      crc32Bytes(reinterpret_cast<const uint8_t *>(&loaded), sizeof(loaded)) != storedCrc) {
    return false;
  }
  if (loaded.version == 2) {
    if (loaded.committed > 1) return false;
    // v2 has no write-ahead marker, so its outcome must be treated as uncertain.
    loaded.version = state.version;
    loaded.started = 1;
    loaded.padding[0] = 0;
    loaded.padding[1] = 0;
    state = loaded;
    return saveCommandMeta(state);
  }
  if (loaded.committed > 3 || loaded.started > 1 ||
      ((loaded.committed == 1 || loaded.committed == 3) && loaded.started == 0) ||
      (loaded.committed == 0 && loaded.seq == 0)) {
    return false;
  }
  state = loaded;
  state.crc = 0;
  return true;
}

bool saveCommandMeta(CommandMeta &state) {
  state.crc = 0;
  state.crc = crc32Bytes(reinterpret_cast<const uint8_t *>(&state), sizeof(state));
  return commandStore.putBytes("state", &state, sizeof(state)) == sizeof(state);
}

struct QueueMeta {
  uint32_t magic = 0x4E425132u;
  uint16_t version = QUEUE_FORMAT_VERSION;
  uint16_t head = 0;
  uint16_t count = 0;
  uint32_t nextSeq = 1;
  uint32_t lostCritical = 0;
  uint32_t lostNoncritical = 0;
  uint8_t lossPending = 0;
  uint8_t conflict = 0;
  char lastLossReason[40] = "queue_unavailable";
  uint16_t slots[QUEUE_CAPACITY] = {};
  uint32_t crc = 0;
};

class OfflineQueue {
 public:
  explicit OfflineQueue(Preferences &storage) : store(storage) {}

  bool begin() {
    if (!store.begin("nodebq2", false)) {
      return false;
    }
    for (uint16_t slot = 0; slot < QUEUE_CAPACITY; slot++) {
      meta.slots[slot] = slot;
    }
    if (store.getUInt("halt", 0) != 0) {
      meta.conflict = 1;
      return true;
    }
    if (!store.isKey("meta")) {
      bool recordsPresent = false;
      for (uint16_t slot = 0; slot < QUEUE_CAPACITY; slot++) {
        if (store.isKey(("r" + String(slot)).c_str())) {
          recordsPresent = true;
          break;
        }
      }
      if (recordsPresent) {
        meta.conflict = 1;
        markLoss(true, "queue_metadata_missing");
        persistHalt();
        return true;
      }
      return persistMeta();
    }
    if (store.getBytesLength("meta") != sizeof(QueueMeta)) {
      meta.conflict = 1;
      markLoss(true, "queue_metadata_corrupt");
      persistHalt();
      return true;
    }
    QueueMeta loaded;
    if (store.getBytes("meta", &loaded, sizeof(loaded)) != sizeof(loaded)) {
      meta.conflict = 1;
      markLoss(true, "queue_metadata_crc");
      persistHalt();
      return true;
    }
    const uint32_t storedCrc = loaded.crc;
    loaded.crc = 0;
    if (loaded.magic != meta.magic || loaded.version != QUEUE_FORMAT_VERSION ||
        crc32Bytes(reinterpret_cast<const uint8_t *>(&loaded), sizeof(loaded)) != storedCrc) {
      meta.conflict = 1;
      markLoss(true, "queue_metadata_crc");
      persistHalt();
      return true;
    }
    meta = loaded;
    meta.crc = 0;
    if (meta.head >= QUEUE_CAPACITY || meta.count > QUEUE_CAPACITY) {
      meta.conflict = 1;
      markLoss(true, "queue_metadata_range");
      persistHalt();
      return true;
    }

    QueueRecord previous;
    bool seenSlots[QUEUE_CAPACITY] = {};
    for (uint16_t i = 0; i < meta.count; i++) {
      const uint16_t slot = meta.slots[static_cast<uint16_t>((meta.head + i) % QUEUE_CAPACITY)];
      if (slot >= QUEUE_CAPACITY || seenSlots[slot]) {
        meta.conflict = 1;
        markLoss(true, "queue_slot_conflict");
        persistHalt();
        return true;
      }
      seenSlots[slot] = true;
      QueueRecord record;
      if (!readRecord(slot, record)) {
        meta.conflict = 1;
        markLoss(true, "queue_record_corrupt");
        persistHalt();
        return true;
      }
      if (i > 0 && record.seq <= previous.seq) {
        meta.conflict = 1;
        markLoss(record.critical, "queue_seq_conflict");
        persistHalt();
        return true;
      }
      previous = record;
    }

    if (meta.count > 0 && meta.nextSeq <= previous.seq) {
      meta.nextSeq = previous.seq == UINT32_MAX ? 0 : previous.seq + 1;
      return persistMeta();
    }
    return true;
  }

  bool enqueue(const char *kind, const char *payload, bool critical) {
    if (meta.conflict || kind == nullptr || payload == nullptr) {
      return false;
    }
    if (strlen(kind) >= QUEUE_KIND_CAPACITY ||
        strlen(payload) >= QUEUE_PAYLOAD_CAPACITY) {
      markLoss(critical, "record_too_large");
      persistLossOrHalt();
      return false;
    }
    if (meta.nextSeq == 0) {
      markLoss(critical, "sequence_exhausted");
      persistLossOrHalt();
      return false;
    }

    const uint16_t normalLimit = QUEUE_CAPACITY - QUEUE_CRITICAL_RESERVE;
    if (meta.count == QUEUE_CAPACITY ||
        (!critical && meta.count >= normalLimit)) {
      if (!dropOldestNoncritical()) {
        markLoss(critical, critical ? "critical_capacity_full"
                                   : "critical_reserve_full");
        persistLossOrHalt();
        return false;
      }
    }

    QueueRecord record;
    record.seq = meta.nextSeq;
    record.critical = critical;
    snprintf(record.kind, sizeof(record.kind), "%s", kind);
    snprintf(record.payload, sizeof(record.payload), "%s", payload);

    const QueueMeta before = meta;
    const uint16_t slot = freeSlot();
    const uint16_t logicalSlot = static_cast<uint16_t>((meta.head + meta.count) % QUEUE_CAPACITY);
    if (!writeRecord(slot, record)) {
      markLoss(critical, "record_write_failed");
      persistLossOrHalt();
      return false;
    }
    meta.slots[logicalSlot] = slot;
    meta.nextSeq = meta.nextSeq == UINT32_MAX ? 0 : meta.nextSeq + 1;
    meta.count++;
    if (!persistMeta()) {
      meta = before;
      markLoss(critical, "queue_meta_commit_failed");
      const bool lossSaved = persistMeta();
      store.remove(("r" + String(slot)).c_str());
      if (!lossSaved) {
        meta.conflict = 1;
        persistHalt();
      }
      return false;
    }
    return true;
  }

  bool flush(Qos1Publisher &client) {
    if (meta.conflict) {
      // 顺带修隐患：halt 时原来每 10ms 刷一行，节流到 5s 一行
      static uint32_t lastHaltLogMs = 0;
      const uint32_t nowMs = millis();
      if (nowMs - lastHaltLogMs >= 5000) {
        lastHaltLogMs = nowMs;
        Serial.println("Queue halted: sequence conflict or corrupt record");
      }
      return false;
    }
    if (client.busy()) {
      const int result = client.poll();
      if (result < 0) return false;
      if (result == 0) return true;
      if (!popHead()) return false;
      reportPendingLoss();
      return true;
    }
    if (meta.count == 0) {
      reportPendingLoss();
      return true;
    }
    QueueRecord record;
    if (!readRecord(logicalIndex(0), record) || record.seq == 0) {
      meta.conflict = 1;
      markLoss(true, "queue_read_failed");
      persistHalt();
      return false;
    }
    char envelope[QUEUE_PAYLOAD_CAPACITY + 160];
    // 注意：record.payload 本身是自闭合 JSON（以 }} 结尾），去掉首字符 '{'
    // 后拼进来已完整闭合，格式串结尾不能再补 '}'——2026-12-03 真机联调
    // 定位：多出的 '}' 使整帧 JSON 非法，网关 transport 静默丢弃（PUBACK
    // 正常但看板零入库）。证据 var/uplink_debug_20261203.log。
    const int written = snprintf(
        envelope, sizeof(envelope),
        "{\"device_id\":\"%s\",\"seq\":%u,%s",
        DEVICE_ID, record.seq, record.payload + 1);
    if (written <= 0 || static_cast<size_t>(written) >= sizeof(envelope)) {
      meta.conflict = 1;
      markLoss(record.critical, "queue_envelope_too_large");
      persistHalt();
      return false;
    }
    if (!client.beginPublish(
            strcmp(record.kind, "telemetry") == 0 ? telemetryTopic : eventsTopic,
            envelope)) {
      return false;
    }
    const int result = client.poll();
    if (result < 0) return false;
    if (result == 1 && !popHead()) return false;
    if (result == 1) reportPendingLoss();
    return true;
  }

  uint16_t pending() const { return meta.count; }
  bool halted() const { return meta.conflict != 0; }

 private:
  Preferences &store;
  QueueMeta meta;

  uint16_t logicalIndex(uint16_t offset) const {
    return meta.slots[static_cast<uint16_t>((meta.head + offset) % QUEUE_CAPACITY)];
  }

  uint16_t freeSlot() const {
    bool used[QUEUE_CAPACITY] = {};
    for (uint16_t i = 0; i < meta.count; i++) {
      used[logicalIndex(i)] = true;
    }
    for (uint16_t slot = 0; slot < QUEUE_CAPACITY; slot++) {
      if (!used[slot]) return slot;
    }
    return QUEUE_CAPACITY;
  }

  bool persistMeta() {
    meta.crc = 0;
    meta.crc = crc32Bytes(reinterpret_cast<const uint8_t *>(&meta), sizeof(meta));
    return store.putBytes("meta", &meta, sizeof(meta)) == sizeof(meta);
  }

  bool persistLossOrHalt() {
    if (persistMeta()) return true;
    meta.conflict = 1;
    persistHalt();
    return false;
  }

  bool persistHalt() {
    return store.putUInt("halt", 1) > 0;
  }

  String encodeRecord(const QueueRecord &record) const {
    String line;
    line.reserve(strlen(record.kind) + strlen(record.payload) + 48);
    line += String(record.seq);
    line += '|';
    line += record.critical ? '1' : '0';
    line += '|';
    line += record.kind;
    line += '|';
    line += record.payload;
    line += '|';
    const uint32_t recordCrc = crc32Bytes(
        reinterpret_cast<const uint8_t *>(line.c_str()), line.length() - 1);
    line += String(recordCrc);
    return line;
  }

  bool writeRecord(uint16_t slot, const QueueRecord &record) {
    String key = "r" + String(slot);
    return store.putString(key.c_str(), encodeRecord(record)) > 0;
  }

  bool parseU32(const char *text, uint32_t &output) const {
    if (text == nullptr || *text == '\0') return false;
    uint32_t value = 0;
    for (const char *cursor = text; *cursor != '\0'; cursor++) {
      if (*cursor < '0' || *cursor > '9') return false;
      const uint8_t digit = static_cast<uint8_t>(*cursor - '0');
      if (value > (UINT32_MAX - digit) / 10) return false;
      value = value * 10 + digit;
    }
    output = value;
    return true;
  }

  bool readRecord(uint16_t slot, QueueRecord &record) {
    String key = "r" + String(slot);
    String line = store.getString(key.c_str(), "");
    const int first = line.indexOf('|');
    const int second = first < 0 ? -1 : line.indexOf('|', first + 1);
    const int third = second < 0 ? -1 : line.indexOf('|', second + 1);
    const int fourth = line.lastIndexOf('|');
    if (first <= 0 || second != first + 2 || third <= second + 1 || fourth <= third + 1) {
      return false;
    }
    const String sequenceText = line.substring(0, first);
    const String crcText = line.substring(fourth + 1);
    uint32_t seq = 0;
    uint32_t storedCrc = 0;
    if (!parseU32(sequenceText.c_str(), seq) ||
        !parseU32(crcText.c_str(), storedCrc) || seq == 0) {
      return false;
    }
    const uint32_t actualCrc = crc32Bytes(
        reinterpret_cast<const uint8_t *>(line.substring(0, fourth).c_str()), fourth);
    if (storedCrc != actualCrc) return false;
    const String critical = line.substring(first + 1, second);
    const String kind = line.substring(second + 1, third);
    const String payload = line.substring(third + 1, fourth);
    if ((critical != "0" && critical != "1") ||
        kind.length() >= sizeof(record.kind) ||
        payload.length() >= sizeof(record.payload) || payload[0] != '{') {
      return false;
    }
    record.seq = seq;
    record.critical = critical == "1";
    snprintf(record.kind, sizeof(record.kind), "%s", kind.c_str());
    snprintf(record.payload, sizeof(record.payload), "%s", payload.c_str());
    return true;
  }

  bool popHead() {
    const QueueMeta before = meta;
    const uint16_t oldSlot = logicalIndex(0);
    for (uint16_t i = 1; i < meta.count; i++) {
      meta.slots[static_cast<uint16_t>((meta.head + i - 1) % QUEUE_CAPACITY)] = logicalIndex(i);
    }
    meta.count--;
    if (!persistMeta()) {
      meta = before;
      return false;
    }
    if (!store.remove(("r" + String(oldSlot)).c_str())) {
      Serial.println("Queue delivered but stale slot cleanup failed");
    }
    return true;
  }

  bool dropOldestNoncritical() {
    const QueueMeta before = meta;
    if (meta.count == 0) return false;
    uint16_t victim = meta.count;
    QueueRecord record;
    for (uint16_t i = 0; i < meta.count; i++) {
      if (!readRecord(logicalIndex(i), record)) {
        meta.conflict = 1;
        markLoss(true, "queue_read_failed");
        persistHalt();
        return false;
      }
      if (!record.critical && victim == meta.count) {
        victim = i;
      }
    }
    if (victim == meta.count) return false;
    const uint16_t victimSlot = logicalIndex(victim);
    for (uint16_t i = victim + 1; i < meta.count; i++) {
      meta.slots[static_cast<uint16_t>((meta.head + i - 1) % QUEUE_CAPACITY)] = logicalIndex(i);
    }
    meta.count--;
    if (meta.lostNoncritical != UINT32_MAX) meta.lostNoncritical++;
    meta.lossPending = 1;
    snprintf(meta.lastLossReason, sizeof(meta.lastLossReason), "noncritical_evicted");
    if (!persistMeta()) {
      meta = before;
      meta.conflict = 1;
      persistHalt();
      return false;
    }
    store.remove(("r" + String(victimSlot)).c_str());
    return true;
  }

  void markLoss(bool critical, const char *reason) {
    if (critical) {
      if (meta.lostCritical != UINT32_MAX) meta.lostCritical++;
    } else if (meta.lostNoncritical != UINT32_MAX) {
      meta.lostNoncritical++;
    }
    meta.lossPending = 1;
    snprintf(meta.lastLossReason, sizeof(meta.lastLossReason), "%s", reason);
  }

  void reportPendingLoss() {
    if (!meta.lossPending || meta.conflict || meta.count >= QUEUE_CAPACITY) {
      return;
    }
    char payload[QUEUE_PAYLOAD_CAPACITY];
    snprintf(payload, sizeof(payload),
             "{\"ts\":%.3f,\"kind\":\"queue-loss\",\"data\":{"
             "\"lost_critical\":%u,\"lost_noncritical\":%u,"
             "\"lossy\":true,\"reason\":\"%s\"}}",
             millis() / 1000.0f, meta.lostCritical, meta.lostNoncritical,
             meta.lastLossReason);
    const bool lossPending = meta.lossPending != 0;
    meta.lossPending = 0;
    if (!enqueue("queue-loss", payload, true)) {
      meta.lossPending = lossPending ? 1 : 0;
    }
  }
};

OfflineQueue offlineQueue(queueStore);

bool enqueueOffline(const char *kind, const char *payload, bool critical) {
  if (xSemaphoreTake(queueAccessMux, 0) != pdTRUE) {
    return false;
  }
  const bool queued = offlineQueue.enqueue(kind, payload, critical);
  xSemaphoreGive(queueAccessMux);
  return queued;
}

bool flushOfflineQueue() {
  if (xSemaphoreTake(queueAccessMux, portMAX_DELAY) != pdTRUE) {
    return false;
  }
  const bool flushed = offlineQueue.flush(uplink);
  xSemaphoreGive(queueAccessMux);
  return flushed;
}

bool ensureWifi(bool force = false) {
  if (WiFi.status() == WL_CONNECTED) {
    return true;
  }
  const uint32_t now = millis();
  if (!force && now - lastWifiAttemptMs < WIFI_RETRY_MS) {
    return false;
  }
  lastWifiAttemptMs = now;
  Serial.printf("WiFi connecting to %s\n", WIFI_SSID);
  WiFi.disconnect();
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  return WiFi.status() == WL_CONNECTED;
}

bool skipJsonSpace(const char *&cursor) {
  while (*cursor == ' ' || *cursor == '\t' || *cursor == '\r' || *cursor == '\n') {
    cursor++;
  }
  return true;
}

bool parseJsonString(const char *&cursor, char *output, size_t capacity) {
  if (*cursor != '"' || capacity == 0) {
    return false;
  }
  cursor++;
  size_t used = 0;
  while (*cursor != '\0') {
    unsigned char value = static_cast<unsigned char>(*cursor++);
    if (value == '"') {
      output[used] = '\0';
      return true;
    }
    if (value < 0x20) {
      return false;
    }
    if (value == '\\') {
      const char escaped = *cursor++;
      switch (escaped) {
        case '"': value = '"'; break;
        case '\\': value = '\\'; break;
        case '/': value = '/'; break;
        case 'b': value = '\b'; break;
        case 'f': value = '\f'; break;
        case 'n': value = '\n'; break;
        case 'r': value = '\r'; break;
        case 't': value = '\t'; break;
        case 'u': {
          uint16_t code = 0;
          for (uint8_t i = 0; i < 4; i++) {
            const char digit = *cursor++;
            code <<= 4;
            if (digit >= '0' && digit <= '9') code |= digit - '0';
            else if (digit >= 'a' && digit <= 'f') code |= digit - 'a' + 10;
            else if (digit >= 'A' && digit <= 'F') code |= digit - 'A' + 10;
            else return false;
          }
          if (code == 0) {
            return false;
          }
          value = code <= 0x7F ? static_cast<unsigned char>(code) : '?';
          break;
        }
        default: return false;
      }
    }
    if (used + 1 >= capacity) {
      return false;
    }
    output[used++] = static_cast<char>(value);
  }
  return false;
}

bool parseActionPayload(const char *payload, ActionCommand &command) {
  const char *cursor = payload;
  skipJsonSpace(cursor);
  if (*cursor++ != '{') {
    return false;
  }
  uint8_t seen = 0;
  bool afterComma = false;
  while (true) {
    skipJsonSpace(cursor);
    if (*cursor == '}') {
      if (afterComma) {
        return false;
      }
      cursor++;
      break;
    }
    afterComma = false;
    char key[32];
    if (!parseJsonString(cursor, key, sizeof(key))) {
      return false;
    }
    skipJsonSpace(cursor);
    if (*cursor++ != ':') {
      return false;
    }
    skipJsonSpace(cursor);
    if (strcmp(key, "seq") == 0) {
      if ((seen & 0x20) != 0 || *cursor < '1' || *cursor > '9') {
        return false;
      }
      uint32_t value = 0;
      while (*cursor >= '0' && *cursor <= '9') {
        const uint8_t digit = *cursor++ - '0';
        if (value > (UINT32_MAX - digit) / 10) {
          return false;
        }
        value = value * 10 + digit;
      }
      if (value == 0) {
        return false;
      }
      command.seq = value;
      command.hasSeq = true;
      seen |= 0x20;
    } else {
      char value[128];
      if (!parseJsonString(cursor, value, sizeof(value))) {
        return false;
      }
      if (strcmp(key, "kind") == 0 && (seen & 0x01) == 0) {
        if (strcmp(value, "action") != 0) return false;
        seen |= 0x01;
      } else if (strcmp(key, "action") == 0 && (seen & 0x02) == 0) {
        snprintf(command.action, sizeof(command.action), "%s", value);
        seen |= 0x02;
      } else if (strcmp(key, "channel") == 0 && (seen & 0x04) == 0) {
        snprintf(command.channel, sizeof(command.channel), "%s", value);
        seen |= 0x04;
      } else if (strcmp(key, "device_id") == 0 && (seen & 0x08) == 0) {
        snprintf(command.deviceId, sizeof(command.deviceId), "%s", value);
        seen |= 0x08;
      } else if (strcmp(key, "label") == 0 && (seen & 0x10) == 0) {
        seen |= 0x10;
      } else if (strcmp(key, "state") == 0 && (seen & 0x40) == 0) {
        seen |= 0x40;
      } else {
        return false;
      }
    }
    skipJsonSpace(cursor);
    if (*cursor == ',') {
      cursor++;
      afterComma = true;
      continue;
    }
    if (*cursor == '}') {
      cursor++;
      break;
    }
    return false;
  }
  skipJsonSpace(cursor);
  return *cursor == '\0' && (seen & 0x27) == 0x27 &&
         (command.deviceId[0] == '\0' || strcmp(command.deviceId, DEVICE_ID) == 0);
}

bool actionOutput(const char *action, const char *channel, uint8_t &pin,
                  uint8_t &level) {
  if (strcmp(action, "gas_valve_close") == 0 && strcmp(channel, "CH1") == 0) {
    pin = PIN_RELAY_CH1; level = HIGH;
  } else if (strcmp(action, "gas_valve_open") == 0 && strcmp(channel, "CH1") == 0) {
    pin = PIN_RELAY_CH1; level = LOW;
  } else if (strcmp(action, "fan_on") == 0 && strcmp(channel, "CH2") == 0) {
    pin = PIN_FAN_DRIVER; level = LOW;
  } else if (strcmp(action, "fan_off") == 0 && strcmp(channel, "CH2") == 0) {
    pin = PIN_FAN_DRIVER; level = HIGH;
  } else if (strcmp(action, "power_cut") == 0 && strcmp(channel, "CH3") == 0) {
    pin = PIN_RELAY_CH3; level = HIGH;
  } else if (strcmp(action, "power_restore") == 0 && strcmp(channel, "CH3") == 0) {
    pin = PIN_RELAY_CH3; level = LOW;
#if BUZZER_ENABLED
  } else if (strcmp(action, "alarm_light_on") == 0 &&
             strcmp(channel, "GPIO_SIGNAL") == 0) {
    pin = PIN_BUZZER; level = HIGH;
  } else if (strcmp(action, "alarm_light_off") == 0 &&
             strcmp(channel, "GPIO_SIGNAL") == 0) {
    pin = PIN_BUZZER; level = LOW;
#endif
  } else {
    return false;
  }
  return true;
}

bool queueEvent(const char *kind, const char *data, bool critical) {
  char payload[QUEUE_PAYLOAD_CAPACITY];
  const int written = snprintf(payload, sizeof(payload),
                               "{\"ts\":%.3f,\"kind\":\"%s\",\"data\":%s}",
                               millis() / 1000.0f, kind, data);
  return written > 0 && static_cast<size_t>(written) < sizeof(payload) &&
         enqueueOffline(kind, payload, critical);
}

bool romMatchesHex(const DeviceAddress &address, const char *hex) {
  if (strlen(hex) != 16) {
    return false;
  }
  for (uint8_t i = 0; i < 8; i++) {
    char pair[3] = {hex[i * 2], hex[i * 2 + 1], '\0'};
    char *end = nullptr;
    const unsigned long value = strtoul(pair, &end, 16);
    if (end == nullptr || *end != '\0' || value != address[i]) {
      return false;
    }
  }
  return true;
}

void romToHex(const DeviceAddress &address, char *output, size_t capacity) {
  size_t used = 0;
  for (uint8_t i = 0; i < 8 && used + 2 < capacity; i++) {
    used += snprintf(output + used, capacity - used, "%02X", address[i]);
  }
  output[used] = '\0';
}

void rejectAction(const char *reason, const char *action = "") {
  char data[256];
  snprintf(data, sizeof(data), "{\"reason\":\"%s\",\"action\":\"%s\"}",
           reason, action);
  const bool queued = queueEvent("action-rejected", data, false);
  Serial.printf("Action rejected: %s%s\n", reason,
               queued ? "" : "; rejection event queue failed");
}

void executePendingAction();

void processPendingAction() {
  portENTER_CRITICAL(&actionInputMux);
  if (actionStaging) {
    portEXIT_CRITICAL(&actionInputMux);
    return;
  }
  actionExecuting = true;
  portEXIT_CRITICAL(&actionInputMux);
  executePendingAction();
  portENTER_CRITICAL(&actionInputMux);
  if (!actionRetryRequired && !actionFaultLatched) {
    actionPending = false;
  }
  actionExecuting = false;
  portEXIT_CRITICAL(&actionInputMux);
}

void executePendingAction() {
  actionRetryRequired = false;
  if (actionFaultLatched) {
    actionRetryRequired = true;
    return;
  }
  char payload[ACTION_PAYLOAD_CAPACITY] = "";
  char dropReason[64] = "";
  portENTER_CRITICAL(&actionInputMux);
  const bool inputDropped = actionInputDropped;
  const bool hasPending = actionPending;
  if (inputDropped) snprintf(dropReason, sizeof(dropReason), "%s", actionDropReason);
  if (hasPending) snprintf(payload, sizeof(payload), "%s", pendingAction);
  actionInputDropped = false;
  portEXIT_CRITICAL(&actionInputMux);
  if (inputDropped) {
    rejectAction(dropReason);
  }
  if (!hasPending) {
    return;
  }

  ActionCommand command;
  if (!parseActionPayload(payload, command)) {
    rejectAction("invalid_payload");
    return;
  }
  uint8_t pin = 0;
  uint8_t level = 0;
  if (!actionOutput(command.action, command.channel, pin, level)) {
    rejectAction("action_or_channel_not_allowed", command.action);
    return;
  }

  bool duplicate = false;
  bool recovered = false;
  CommandMeta commandState;
  if (command.hasSeq) {
    if (!loadCommandMeta(commandState)) {
      actionRetryRequired = true;
      rejectAction("command_store_unavailable_or_corrupt", command.action);
      return;
    }
    if (commandState.committed == 3) {
      actionFaultLatched = true;
      actionRetryRequired = true;
      rejectAction("gpio_safe_rollback_failed", command.action);
      return;
    }
    if (commandState.seq != 0 && commandState.committed == 0) {
      if (command.seq != commandState.seq ||
          strcmp(commandState.payload, payload) != 0) {
        actionRetryRequired = true;
        rejectAction("previous_command_unresolved", command.action);
        return;
      }
      recovered = true;
    } else if (command.seq <= commandState.seq) {
      if (commandState.committed == 1 &&
          command.seq == commandState.seq &&
          strcmp(commandState.payload, payload) == 0) {
        duplicate = true;
      } else {
        rejectAction("stale_or_conflicting_command_seq", command.action);
        return;
      }
    } else {
      commandState.seq = command.seq;
      snprintf(commandState.payload, sizeof(commandState.payload), "%s", payload);
      commandState.committed = 0;
      commandState.started = 0;
      if (!saveCommandMeta(commandState)) {
        actionRetryRequired = true;
        rejectAction("command_prepare_failed", command.action);
        return;
      }
    }
  }

  if (!duplicate) {
    if (command.hasSeq && !commandState.started) {
      commandState.started = 1;
      if (!saveCommandMeta(commandState)) {
        actionRetryRequired = true;
        rejectAction("command_start_marker_failed", command.action);
        return;
      }
    }
    pinMode(pin, OUTPUT);
    digitalWrite(pin, level);
    delay(2);
    if (digitalRead(pin) != level) {
      const uint8_t safeLevel = pin == PIN_BUZZER ? LOW : HIGH;
      digitalWrite(pin, safeLevel);
      delay(2);
      const bool safeLevelVerified = digitalRead(pin) == safeLevel;
      if (!safeLevelVerified) {
        actionFaultLatched = true;
      }
      if (command.hasSeq) {
        commandState.committed = safeLevelVerified ? 2 : 3;
        if (!saveCommandMeta(commandState)) {
          actionFaultLatched = true;
          actionRetryRequired = true;
          rejectAction("command_failure_latch_failed", command.action);
          return;
        }
      }
      rejectAction(safeLevelVerified ? "gpio_readback_failed"
                                     : "gpio_safe_rollback_failed",
                   command.action);
      if (!safeLevelVerified) {
        actionRetryRequired = true;
      }
      return;
    }
    if (command.hasSeq) {
      commandState.committed = 1;
      if (!saveCommandMeta(commandState)) {
        actionRetryRequired = true;
        rejectAction("command_commit_failed", command.action);
        return;
      }
    }
  }

  char data[256];
  snprintf(data, sizeof(data),
           "{\"action\":\"%s\",\"channel\":\"%s\",\"ack\":true%s%s}",
           command.action, command.channel,
           duplicate ? ",\"duplicate\":true" : "",
           recovered ? ",\"recovered\":true" : "");
  const bool ackQueued = queueEvent("action-ack", data, true);
  if (!ackQueued) {
    actionRetryRequired = true;
  }
  Serial.printf("Action applied: %s %s%s%s%s\n", command.action, command.channel,
                duplicate ? " (duplicate)" : "",
                recovered ? " (recovered pending)" : "",
                ackQueued ? "" : "; ACK queue failed, retry same seq");
}

enum class ActionStageResult : uint8_t { Ready, Rejected, Unavailable };

ActionStageResult stageAction(const char *payload, char *reason, size_t capacity) {
  ActionCommand command;
  if (!parseActionPayload(payload, command)) {
    snprintf(reason, capacity, "invalid_payload");
    return ActionStageResult::Rejected;
  }
  uint8_t pin = 0;
  uint8_t level = 0;
  if (!actionOutput(command.action, command.channel, pin, level)) {
    snprintf(reason, capacity, "action_or_channel_not_allowed");
    return ActionStageResult::Rejected;
  }
  CommandMeta state;
  if (!loadCommandMeta(state)) {
    snprintf(reason, capacity, "command_store_unavailable_or_corrupt");
    return ActionStageResult::Unavailable;
  }
  if (actionFaultLatched || state.committed == 3) {
    snprintf(reason, capacity, "gpio_safe_rollback_failed");
    return ActionStageResult::Unavailable;
  }
  if (state.seq != 0 && state.committed == 0) {
    if (command.seq != state.seq || strcmp(state.payload, payload) != 0) {
      snprintf(reason, capacity, "previous_command_unresolved");
      return ActionStageResult::Unavailable;
    }
    return ActionStageResult::Ready;
  }
  if (command.seq <= state.seq) {
    if (state.committed == 1 && command.seq == state.seq &&
        strcmp(state.payload, payload) == 0) {
      return ActionStageResult::Ready;
    }
    snprintf(reason, capacity, "stale_or_conflicting_command_seq");
    return ActionStageResult::Rejected;
  }
  state.seq = command.seq;
  snprintf(state.payload, sizeof(state.payload), "%s", payload);
  state.committed = 0;
  state.started = 0;
  if (!saveCommandMeta(state)) {
    snprintf(reason, capacity, "command_prepare_failed");
    return ActionStageResult::Unavailable;
  }
  return ActionStageResult::Ready;
}

void onMqttMessage(char *topic, uint8_t *payload, unsigned int length) {
  if (strcmp(topic, actionsTopic) != 0) {
    return;
  }
  if (actionFaultLatched) {
    mqtt.disconnect();
    return;
  }
  portENTER_CRITICAL(&actionInputMux);
  if (memchr(payload, '\0', length) != nullptr) {
    snprintf(actionDropReason, sizeof(actionDropReason), "invalid_payload");
    actionInputDropped = true;
    portEXIT_CRITICAL(&actionInputMux);
    return;
  }
  if (length >= sizeof(pendingAction)) {
    snprintf(actionDropReason, sizeof(actionDropReason), "action_payload_too_large");
    actionInputDropped = true;
    portEXIT_CRITICAL(&actionInputMux);
    return;
  }
  if (actionPending || actionExecuting || actionStaging) {
    portEXIT_CRITICAL(&actionInputMux);
    mqtt.disconnect();
    return;
  }
  actionStaging = true;
  portEXIT_CRITICAL(&actionInputMux);

  char stagedAction[ACTION_PAYLOAD_CAPACITY] = "";
  memcpy(stagedAction, payload, length);
  stagedAction[length] = '\0';
  char reason[64] = "";
  const ActionStageResult staged = stageAction(stagedAction, reason, sizeof(reason));
  if (staged == ActionStageResult::Unavailable) {
    portENTER_CRITICAL(&actionInputMux);
    actionStaging = false;
    portEXIT_CRITICAL(&actionInputMux);
    mqtt.disconnect();
    return;
  }
  portENTER_CRITICAL(&actionInputMux);
  actionStaging = false;
  if (staged == ActionStageResult::Rejected) {
    snprintf(actionDropReason, sizeof(actionDropReason), "%s", reason);
    actionInputDropped = true;
  } else {
    snprintf(pendingAction, sizeof(pendingAction), "%s", stagedAction);
    actionPending = true;
  }
  portEXIT_CRITICAL(&actionInputMux);
}

bool configurationReady() {
  const bool hasUser = strlen(MQTT_USERNAME) > 0;
  const bool hasPassword = strlen(MQTT_PASSWORD) > 0;
  return strlen(WIFI_SSID) > 0 &&
         strcmp(WIFI_SSID, "YOUR_2_4G_SSID") != 0 &&
         strcmp(WIFI_PASSWORD, "YOUR_WIFI_PASSWORD") != 0 &&
         strlen(MQTT_BROKER) > 0 &&
         strcmp(MQTT_BROKER, "YOUR_MQTT_BROKER") != 0 &&
         MQTT_PORT != 0 && strlen(MQTT_ROOT) > 0 && strlen(DEVICE_ID) > 0 &&
         !(hasPassword && !hasUser);
}

bool ensureMqtt() {
  if (mqtt.connected()) {
    return true;
  }
  const uint32_t now = millis();
  if (now - lastMqttAttemptMs < MQTT_RETRY_MS) {
    return false;
  }
  lastMqttAttemptMs = now;

  const bool hasAuth = strlen(MQTT_USERNAME) > 0;
  // Persistent session keeps QoS 1 downlink queued across busy disconnects.
  const bool connected = hasAuth
      ? mqtt.connect(mqttClientId.c_str(), MQTT_USERNAME, MQTT_PASSWORD,
                     nullptr, 0, false, nullptr, false)
      : mqtt.connect(mqttClientId.c_str(), nullptr, nullptr,
                     nullptr, 0, false, nullptr, false);
  if (connected) {
    if (!mqtt.subscribe(actionsTopic, 1)) {
      Serial.println("MQTT action subscribe failed");
      mqtt.disconnect();
      return false;
    }
    Serial.printf("MQTT connected: %s:%u client=%s\n", MQTT_BROKER, MQTT_PORT,
                  mqttClientId.c_str());
  } else {
    Serial.printf("MQTT connect failed, state=%d\n", mqtt.state());
  }
  return connected;
}

void mqttTask(void *) {
  for (;;) {
    if (WiFi.status() == WL_CONNECTED) {
      ensureMqtt();
    }
    mqtt.loop();
    delay(10);
  }
}

void uplinkTask(void *) {
  uint32_t lastSummaryMs = 0;
  for (;;) {
    if (WiFi.status() == WL_CONNECTED) {
      flushOfflineQueue();
    }
#if UPLINK_DEBUG
    // 15s 心跳摘要：静默期也能看到状态机卡在哪
    const uint32_t nowMs = millis();
    if (nowMs - lastSummaryMs >= 15000) {
      lastSummaryMs = nowMs;
      Serial.printf(
          "[UPLINK][%ums] summary: state=%u tcp=%d queue=%u halted=%d "
          "sent=%u ackOk=%u connTry=%u connOk=%u timeout=%u\n",
          nowMs, uplink.dbgState(), uplink.connected() ? 1 : 0,
          offlineQueue.pending(), offlineQueue.halted() ? 1 : 0,
          uplink.dbgPublishSent, uplink.dbgPublishOk,
          uplink.dbgConnAttempts, uplink.dbgConnOk, uplink.dbgTimeouts);
    }
#endif
    delay(10);
  }
}

void publishTelemetry() {
  char payload[768];
  size_t used = snprintf(payload, sizeof(payload),
                         "{\"ts\":%.3f,\"metrics\":{", millis() / 1000.0f);
  bool first = true;
  if (dhtValid) {
    appendMetric(payload, sizeof(payload), used, first, "t", dhtTemperature);
    appendMetric(payload, sizeof(payload), used, first, "h", dhtHumidity);
  }
  if (mq2Valid) {
    appendMetric(payload, sizeof(payload), used, first, "gas_level",
                 mq2Raw / 4095.0f);
  }
  if (max6675Ch1Valid) {
    appendMetric(payload, sizeof(payload), used, first, "hood_temp", max6675Ch1);
  }
  if (max6675Ch2Valid) {
    appendMetric(payload, sizeof(payload), used, first, "sterilize_temp", max6675Ch2);
  }
  if (ds18b20ChannelValid[0]) {
    appendMetric(payload, sizeof(payload), used, first, "fridge_temp",
                 ds18b20Temperatures[0]);
  }
  if (ds18b20ChannelValid[1]) {
    appendMetric(payload, sizeof(payload), used, first, "freezer_temp",
                 ds18b20Temperatures[1]);
  }
  if (ds18b20ChannelValid[2]) {
    appendMetric(payload, sizeof(payload), used, first, "sample_temp",
                 ds18b20Temperatures[2]);
  }
  if (weightValid) {
    appendMetric(payload, sizeof(payload), used, first, "weight_g", weightGrams);
  }
  if (first || used + 2 >= sizeof(payload)) {
    Serial.println("Telemetry skipped: no valid metrics");
    return;
  }
  payload[used++] = '}';
  payload[used++] = '}';
  payload[used] = '\0';

  if (enqueueOffline("telemetry", payload, false)) {
    Serial.print("Telemetry queued: ");
    Serial.println(payload);
  } else {
    Serial.println("Telemetry queue failed");
  }
}

void uidToHex(const MFRC522::Uid &uid, char *output, size_t capacity) {
  size_t used = 0;
  for (byte i = 0; i < uid.size && used + 2 < capacity; i++) {
    used += snprintf(output + used, capacity - used, "%02X", uid.uidByte[i]);
  }
  output[used] = '\0';
}

void pollRfid() {
  const uint32_t now = millis();
  if (now - lastRfidPublishMs < RFID_COOLDOWN_MS ||
      !mfrc522.PICC_IsNewCardPresent() || !mfrc522.PICC_ReadCardSerial()) {
    return;
  }

  char uid[33];
  uidToHex(mfrc522.uid, uid, sizeof(uid));
  char data[192];
  snprintf(data, sizeof(data), "{\"card_uid\":\"%s\",\"result\":\"unknown\"}", uid);
  if (queueEvent("rfid", data, false)) {
    Serial.printf("RFID event queued: %s\n", uid);
    lastRfidPublishMs = now;
  } else {
    Serial.println("RFID event queue failed");
  }
  mfrc522.PICC_HaltA();
}

void recoverPendingAction() {
  CommandMeta recoveredCommand;
  if (!loadCommandMeta(recoveredCommand)) {
    actionPending = false;
    actionFaultLatched = true;
    Serial.println("Action fault latched: previous command state could not be recovered");
    return;
  }
  if (recoveredCommand.seq == 0) {
    return;
  }
  if (recoveredCommand.committed == 3 ||
      (recoveredCommand.committed == 0 && recoveredCommand.started != 0)) {
    actionFaultLatched = true;
    Serial.println("Action fault latched: previous drive outcome is unresolved");
  } else if (recoveredCommand.committed == 0 || recoveredCommand.committed == 1) {
    actionPending = false;
    if (recoveredCommand.committed == 1 || recoveredCommand.started == 0) {
      recoveredCommand.committed = 2;
      if (saveCommandMeta(recoveredCommand)) {
        Serial.printf("Action safely rejected after boot seq=%u\n", recoveredCommand.seq);
        rejectAction("boot_recovery_safe_failure");
      } else {
        actionFaultLatched = true;
        Serial.println("Action fault latched: boot recovery state could not be persisted");
      }
    } else {
      snprintf(pendingAction, sizeof(pendingAction), "%s", recoveredCommand.payload);
      actionPending = true;
      Serial.printf("Recovering pending action seq=%u\n", recoveredCommand.seq);
    }
  } else if (recoveredCommand.committed != 2) {
    actionPending = false;
    actionFaultLatched = true;
    Serial.println("Action fault latched: previous command state is invalid");
  }
}

void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println("Kitchen node production start");

  analogReadResolution(12);
  analogSetPinAttenuation(PIN_FLAME_A, ADC_11db);
  analogSetPinAttenuation(PIN_FLAME_B, ADC_11db);
  analogSetPinAttenuation(PIN_MQ2_AO, ADC_11db);

  pinMode(PIN_RELAY_CH1, OUTPUT);
  digitalWrite(PIN_RELAY_CH1, HIGH);
  pinMode(PIN_FAN_DRIVER, OUTPUT);
  digitalWrite(PIN_FAN_DRIVER, HIGH);
  pinMode(PIN_RELAY_CH3, OUTPUT);
  digitalWrite(PIN_RELAY_CH3, HIGH);
#if BUZZER_ENABLED
  pinMode(PIN_BUZZER, OUTPUT);
  digitalWrite(PIN_BUZZER, LOW);
#endif

  if (!configurationReady()) {
    Serial.println("Configuration missing: fill secrets.h before upload");
    while (true) {
      delay(1000);
    }
  }

  if (queueAccessMux == nullptr || !offlineQueue.begin() || offlineQueue.halted()) {
    Serial.println("Persistent queue unavailable or halted; outputs remain safe");
    while (true) {
      delay(1000);
    }
  }
  commandStoreReady = commandStore.begin("nodebc2", false);
  if (!commandStoreReady) {
    Serial.println("Command dedup store unavailable; sequenced actions rejected");
  } else {
    recoverPendingAction();
  }

  pinMode(PIN_TFT_CS, OUTPUT);
  digitalWrite(PIN_TFT_CS, HIGH);
  pinMode(PIN_TFT_DC, OUTPUT);
  digitalWrite(PIN_TFT_DC, HIGH);
  pinMode(PIN_TFT_RST, OUTPUT);
  digitalWrite(PIN_TFT_RST, HIGH);
  pinMode(PIN_TOUCH_CS, OUTPUT);
  digitalWrite(PIN_TOUCH_CS, HIGH);
  pinMode(PIN_RC522_CS, OUTPUT);
  digitalWrite(PIN_RC522_CS, HIGH);
  pinMode(PIN_RC522_RST, OUTPUT);
  digitalWrite(PIN_RC522_RST, HIGH);
  pinMode(PIN_MAX6675_CS, OUTPUT);
  digitalWrite(PIN_MAX6675_CS, HIGH);
  pinMode(PIN_MAX6675_CS2, OUTPUT);
  digitalWrite(PIN_MAX6675_CS2, HIGH);

  ds18b20.begin();
  ds18b20.setWaitForConversion(false);
  hx711.begin(PIN_HX711_DT, PIN_HX711_SCK);
  SPI.begin(PIN_SCLK, PIN_MISO, PIN_MOSI, PIN_TFT_CS);

  digitalWrite(PIN_RC522_RST, LOW);
  delay(2);
  digitalWrite(PIN_RC522_RST, HIGH);
  delay(50);
  mfrc522.PCD_Init();
  Serial.print("RC522 version: 0x");
  Serial.println(mfrc522.PCD_ReadRegister(MFRC522::VersionReg), HEX);

  snprintf(telemetryTopic, sizeof(telemetryTopic), "%s/%s/telemetry", MQTT_ROOT,
           DEVICE_ID);
  snprintf(eventsTopic, sizeof(eventsTopic), "%s/%s/events", MQTT_ROOT, DEVICE_ID);
  snprintf(actionsTopic, sizeof(actionsTopic), "%s/%s/actions", MQTT_ROOT, DEVICE_ID);

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  ensureWifi(true);
  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("WiFi connected: ");
    Serial.println(WiFi.localIP());
  }

  uint8_t mac[6];
  WiFi.macAddress(mac);
  char suffix[7];
  snprintf(suffix, sizeof(suffix), "%02X%02X%02X", mac[3], mac[4], mac[5]);
  mqttClientId = String(DEVICE_ID) + "-" + suffix;
  mqtt.setServer(MQTT_BROKER, MQTT_PORT);
  mqtt.setCallback(onMqttMessage);
  mqtt.setBufferSize(1024);
  mqtt.setKeepAlive(30);
  mqtt.setSocketTimeout(10);
  if (xTaskCreatePinnedToCore(mqttTask, "mqtt", 8192, nullptr, 1, nullptr, 1) != pdPASS ||
      xTaskCreatePinnedToCore(uplinkTask, "uplink", 8192, nullptr, 1, nullptr, 0) != pdPASS) {
    Serial.println("Network task creation failed; outputs remain safe");
    while (true) {
      delay(1000);
    }
  }
}

void loop() {
  ensureWifi();
  processPendingAction();

  const uint32_t now = millis();

  static uint32_t lastFlameRead = now - FLAME_INTERVAL_MS;
  if (now - lastFlameRead >= FLAME_INTERVAL_MS) {
    lastFlameRead = now;
    flameARaw = analogRead(PIN_FLAME_A);
    flameBRaw = analogRead(PIN_FLAME_B);
    Serial.printf("Flame A=%u B=%u\n", flameARaw, flameBRaw);
  }

  static uint32_t lastMq2Read = now - MQ2_INTERVAL_MS;
  if (now - lastMq2Read >= MQ2_INTERVAL_MS) {
    lastMq2Read = now;
    mq2Raw = analogRead(PIN_MQ2_AO);
    mq2Valid = MQ2_ENABLED != 0;
    Serial.printf("MQ-2 raw=%u telemetry=%s\n", mq2Raw,
                  mq2Valid ? "enabled" : "disabled");
  }

  static uint32_t lastMax6675Read = now - MAX6675_INTERVAL_MS;
  if (now - lastMax6675Read >= MAX6675_INTERVAL_MS) {
    lastMax6675Read = now;
    max6675Ch1Valid = readMax6675Celsius(PIN_MAX6675_CS, max6675Ch1State);
    max6675Ch2Valid = readMax6675Celsius(PIN_MAX6675_CS2, max6675Ch2State);
    if (max6675Ch1Valid) {
      max6675Ch1 = max6675Ch1State.last;
    }
    if (max6675Ch2Valid) {
      max6675Ch2 = max6675Ch2State.last;
    }
    Serial.printf("MAX6675 CH1=%.2f(%s) CH2=%.2f(%s)\n", max6675Ch1,
                  max6675Ch1Valid ? "OK" : "INVALID", max6675Ch2,
                  max6675Ch2Valid ? "OK" : "INVALID");
  }

  static uint32_t lastDht11Read = now - DHT11_INTERVAL_MS;
  if (now - lastDht11Read >= DHT11_INTERVAL_MS) {
    lastDht11Read = now;
    dhtValid = readDht11(dhtTemperature, dhtHumidity);
    Serial.printf("DHT11 valid=%s t=%.1f h=%.1f\n", dhtValid ? "YES" : "NO",
                  dhtTemperature, dhtHumidity);
  }

  static uint32_t lastDs18b20Read = now - DS18B20_INTERVAL_MS;
  static uint32_t ds18b20RequestMs = 0;
  static bool ds18b20Pending = false;
  if (!ds18b20Pending && now - lastDs18b20Read >= DS18B20_INTERVAL_MS) {
    ds18b20.requestTemperatures();
    ds18b20RequestMs = millis();
    ds18b20Pending = true;
  }
  if (ds18b20Pending && millis() - ds18b20RequestMs >= 750) {
    ds18b20Pending = false;
    lastDs18b20Read = millis();
    ds18b20Count = ds18b20.getDeviceCount();
    for (uint8_t channel = 0; channel < 3; channel++) {
      ds18b20ChannelValid[channel] = false;
      ds18b20Temperatures[channel] = NAN;
    }
    Serial.printf("DS18B20 count=%u", ds18b20Count);
    const char *configuredRoms[3] = {
        DS18B20_FRIDGE_ROM, DS18B20_FREEZER_ROM, DS18B20_SAMPLE_ROM};
    for (uint8_t i = 0; i < ds18b20Count; i++) {
      DeviceAddress address;
      if (!ds18b20.getAddress(address, i)) {
        continue;
      }
      const float value = ds18b20.getTempCByIndex(i);
      char rom[17];
      romToHex(address, rom, sizeof(rom));
      Serial.printf(" #%u=%s/%.2f", i + 1, rom, value);
      if (!isfinite(value) || value < -55.0f || value > 125.0f) {
        continue;
      }
      for (uint8_t channel = 0; channel < 3; channel++) {
        if (romMatchesHex(address, configuredRoms[channel])) {
          ds18b20Temperatures[channel] = value;
          ds18b20ChannelValid[channel] = true;
        }
      }
    }
    Serial.println();
  }

  static uint32_t lastHx711Read = now - HX711_INTERVAL_MS;
  if (now - lastHx711Read >= HX711_INTERVAL_MS) {
    // read_average(20) blocks ~2 s at 10 Hz; stamp after the read so the next
    // attempt is not issued immediately while DOUT is still high.
    weightValid = readWeightGrams(weightGrams);
    lastHx711Read = millis();
    Serial.printf("HX711 valid=%s weight=%.2f\n", weightValid ? "YES" : "NO",
                  weightGrams);
  }

  pollRfid();

  static uint32_t lastTelemetryPublish = now - TELEMETRY_INTERVAL_MS;
  if (now - lastTelemetryPublish >= TELEMETRY_INTERVAL_MS) {
    lastTelemetryPublish = now;
    publishTelemetry();
  }

  delay(10);
}
