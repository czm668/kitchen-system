#include <SPI.h>
#include <WiFi.h>
#include <PubSubClient.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <HX711.h>
#include <MFRC522.h>

#if __has_include("secrets.h")
#include "secrets.h"
#else
#error "Copy secrets.h.example to secrets.h and fill in WiFi/MQTT settings"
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
constexpr uint8_t PIN_MQ2_AO = 8;

constexpr uint32_t MAX6675_SPI_HZ = 1000000;
constexpr float MAX6675_MAX_CELSIUS = 1023.75f;
constexpr float MAX6675_MAX_STEP_CELSIUS = 20.0f;
constexpr uint8_t MAX6675_STABLE_SAMPLES = 3;
constexpr uint32_t DHT11_INTERVAL_MS = 2000;
constexpr uint32_t DS18B20_INTERVAL_MS = 2000;
constexpr uint32_t HX711_INTERVAL_MS = 500;
constexpr uint32_t FLAME_INTERVAL_MS = 250;
constexpr uint32_t MQ2_INTERVAL_MS = 1000;
constexpr uint32_t MAX6675_INTERVAL_MS = 1000;
constexpr uint32_t TELEMETRY_INTERVAL_MS = 2000;
constexpr uint32_t MQTT_RETRY_MS = 5000;
constexpr uint32_t WIFI_RETRY_MS = 10000;
constexpr uint32_t RFID_COOLDOWN_MS = 2000;
constexpr float HX711_TARE_RAW = -38279.3f;
constexpr float HX711_COUNTS_PER_GRAM = 205.563f;

SPISettings max6675SpiSettings(MAX6675_SPI_HZ, MSBFIRST, SPI_MODE0);
WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);
MFRC522 mfrc522(PIN_RC522_CS, PIN_RC522_RST);
OneWire oneWire(PIN_DS18B20);
DallasTemperature ds18b20(&oneWire);
HX711 hx711;

String mqttClientId;
char telemetryTopic[96];
char eventsTopic[96];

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
  if (!hx711.is_ready()) {
    return false;
  }
  const float raw = hx711.read_average(20);
  if (hx711.getLastError() != HX711_OK || raw == 0.0f) {
    return false;
  }
  weight = (raw - HX711_TARE_RAW) / HX711_COUNTS_PER_GRAM;
  if (weight > -0.5f && weight < 0.0f) {
    weight = 0.0f;
  }
  return isfinite(weight);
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
  const bool connected = hasAuth
      ? mqtt.connect(mqttClientId.c_str(), MQTT_USERNAME, MQTT_PASSWORD)
      : mqtt.connect(mqttClientId.c_str());
  if (connected) {
    Serial.printf("MQTT connected: %s:%u client=%s\n", MQTT_BROKER, MQTT_PORT,
                  mqttClientId.c_str());
  } else {
    Serial.printf("MQTT connect failed, state=%d\n", mqtt.state());
  }
  return connected;
}

void publishTelemetry() {
  if (!mqtt.connected()) {
    return;
  }

  char payload[768];
  size_t used = snprintf(payload, sizeof(payload),
                         "{\"device_id\":\"%s\",\"ts\":%.3f,\"metrics\":{",
                         DEVICE_ID, millis() / 1000.0f);
  bool first = true;
  if (dhtValid) {
    appendMetric(payload, sizeof(payload), used, first, "t", dhtTemperature);
    appendMetric(payload, sizeof(payload), used, first, "h", dhtHumidity);
  }
  if (max6675Ch1Valid) {
    appendMetric(payload, sizeof(payload), used, first, "hood_temp", max6675Ch1);
  }
  if (max6675Ch2Valid) {
    appendMetric(payload, sizeof(payload), used, first, "sterilize_temp", max6675Ch2);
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

  // 2026-12-03 拆雷：第三参原传 1 = retained=true，broker 上会残留 retained
  // 毒丸；amqtt 0.12 对每个新连接无条件推 retained（无需订阅），曾导致
  // 生产固件 Qos1Publisher"1 帧后永久静默"死循环（var/uplink_debug_20261203.log）。
  // PubSubClient 第三参是 retained 不是 QoS，冒烟不需要 retain，直接去参。
  if (mqtt.publish(telemetryTopic, payload)) {
    Serial.print("Telemetry: ");
    Serial.println(payload);
  } else {
    Serial.println("Telemetry publish failed");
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
  char payload[256];
  snprintf(payload, sizeof(payload),
           "{\"kind\":\"rfid\",\"data\":{\"card_uid\":\"%s\",\"result\":\"unknown\"}}",
           uid);
  if (mqtt.connected() && mqtt.publish(eventsTopic, payload)) {
    Serial.printf("RFID event: %s\n", uid);
    lastRfidPublishMs = now;
  }
  mfrc522.PICC_HaltA();
}

void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println("WiFi MQTT smoke start");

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

  if (!configurationReady()) {
    Serial.println("Configuration missing: fill secrets.h before upload");
    while (true) {
      delay(1000);
    }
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
  mqtt.setBufferSize(1024);
  mqtt.setKeepAlive(30);
  mqtt.setSocketTimeout(10);
}

void loop() {
  ensureWifi();
  if (WiFi.status() == WL_CONNECTED) {
    ensureMqtt();
  }
  mqtt.loop();

  const uint32_t now = millis();

  static uint32_t lastFlameRead = now - FLAME_INTERVAL_MS;
  if (now - lastFlameRead >= FLAME_INTERVAL_MS) {
    lastFlameRead = now;
    Serial.printf("Flame A=%u B=%u\n", analogRead(PIN_FLAME_A),
                  analogRead(PIN_FLAME_B));
  }

  static uint32_t lastMq2Read = now - MQ2_INTERVAL_MS;
  if (now - lastMq2Read >= MQ2_INTERVAL_MS) {
    lastMq2Read = now;
    Serial.printf("MQ-2 raw=%u\n", analogRead(PIN_MQ2_AO));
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
  if (now - lastDs18b20Read >= DS18B20_INTERVAL_MS) {
    lastDs18b20Read = now;
    const uint8_t count = ds18b20.getDeviceCount();
    ds18b20.requestTemperatures();
    Serial.printf("DS18B20 count=%u", count);
    for (uint8_t i = 0; i < count; i++) {
      Serial.printf(" #%u=%.2f", i + 1, ds18b20.getTempCByIndex(i));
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
