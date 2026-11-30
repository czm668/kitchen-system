#include <HX711.h>

constexpr uint8_t PIN_HX711_DT = 4;
constexpr uint8_t PIN_HX711_SCK = 5;
constexpr uint8_t PIN_RELAY_CH1 = 40;
constexpr uint8_t PIN_FAN_DRIVER = 41;
constexpr uint8_t PIN_RELAY_CH3 = 42;
constexpr uint8_t PIN_TFT_CS = 14;
constexpr uint8_t PIN_TOUCH_CS = 17;
constexpr uint8_t PIN_RC522_CS = 21;
constexpr uint8_t PIN_MAX6675_CS = 38;
constexpr uint8_t PIN_MAX6675_CS2 = 18;

// 已应用的空载零点（来自 hx711_tare 真机诊断）
constexpr float TARE_RAW = -38121.8f;
// 由操作者提供并放置在托盘上的已知载荷质量（克）
constexpr float KNOWN_GRAMS = 59.0f;
// 冒烟固件当前使用的旧标定系数，仅用于输出误差对照
constexpr float OLD_COUNTS_PER_GRAM = 203.55f;

constexpr uint8_t GROUPS = 10;
constexpr uint8_t SAMPLES_PER_GROUP = 20;
constexpr float MAX_ACCEPTED_RANGE = 100.0f;

HX711 hx711;

void setActuatorsSafe() {
  pinMode(PIN_RELAY_CH1, OUTPUT);
  digitalWrite(PIN_RELAY_CH1, HIGH);
  pinMode(PIN_FAN_DRIVER, OUTPUT);
  digitalWrite(PIN_FAN_DRIVER, HIGH);
  pinMode(PIN_RELAY_CH3, OUTPUT);
  digitalWrite(PIN_RELAY_CH3, HIGH);
}

void holdSharedSpiChipSelectsHigh() {
  pinMode(PIN_TFT_CS, OUTPUT);
  digitalWrite(PIN_TFT_CS, HIGH);
  pinMode(PIN_TOUCH_CS, OUTPUT);
  digitalWrite(PIN_TOUCH_CS, HIGH);
  pinMode(PIN_RC522_CS, OUTPUT);
  digitalWrite(PIN_RC522_CS, HIGH);
  pinMode(PIN_MAX6675_CS, OUTPUT);
  digitalWrite(PIN_MAX6675_CS, HIGH);
  pinMode(PIN_MAX6675_CS2, OUTPUT);
  digitalWrite(PIN_MAX6675_CS2, HIGH);
}

bool readGroup(float &average) {
  if (!hx711.wait_ready_timeout(2000, 10)) {
    Serial.println("HX711_READY=FAIL");
    return false;
  }
  average = hx711.read_average(SAMPLES_PER_GROUP);
  if (hx711.getLastError() != HX711_OK || average == 0.0f || !isfinite(average)) {
    Serial.println("HX711_READ=FAIL");
    return false;
  }
  return true;
}

void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println("HX711_LOAD_CAL_START");
  Serial.printf("KNOWN_GRAMS=%.2f\n", KNOWN_GRAMS);
  Serial.printf("TARE_RAW=%.1f\n", TARE_RAW);
  Serial.printf("OLD_COUNTS_PER_GRAM=%.2f\n", OLD_COUNTS_PER_GRAM);

  setActuatorsSafe();
  holdSharedSpiChipSelectsHigh();
  hx711.begin(PIN_HX711_DT, PIN_HX711_SCK);

  Serial.printf("PLACE_KNOWN_LOAD_IN_10_SECONDS (%.2f g)\n", KNOWN_GRAMS);
  for (uint8_t remaining = 10; remaining > 0; remaining--) {
    Serial.printf("countdown=%us\n", remaining);
    delay(1000);
  }

  // 丢弃前 10 组，避开放载后的机械/ADC 稳定过程
  for (uint8_t i = 0; i < 10; i++) {
    float discarded;
    if (!readGroup(discarded)) {
      return;
    }
  }

  float sum = 0.0f;
  uint16_t samples = 0;
  float minimum = 0.0f;
  float maximum = 0.0f;
  bool initialized = false;

  for (uint8_t group = 1; group <= GROUPS; group++) {
    float average;
    if (!readGroup(average)) {
      return;
    }
    sum += average;
    samples += SAMPLES_PER_GROUP;
    if (!initialized) {
      minimum = maximum = average;
      initialized = true;
    } else {
      minimum = min(minimum, average);
      maximum = max(maximum, average);
    }
    Serial.printf("GROUP=%02u AVERAGE=%.2f\n", group, average);
  }

  const float loaded = sum / GROUPS;
  const float range = maximum - minimum;
  const float delta = loaded - TARE_RAW;
  const float countsPerGram = delta / KNOWN_GRAMS;
  const float oldGrams = delta / OLD_COUNTS_PER_GRAM;
  const float oldError = oldGrams - KNOWN_GRAMS;
  const bool stable = samples == GROUPS * SAMPLES_PER_GROUP && range <= MAX_ACCEPTED_RANGE;

  Serial.printf("SAMPLES=%u\n", samples);
  Serial.printf("MINIMUM=%.2f\n", minimum);
  Serial.printf("MAXIMUM=%.2f\n", maximum);
  Serial.printf("RANGE=%.2f\n", range);
  Serial.printf("LOADED_RAW_AVERAGE=%.2f\n", loaded);
  Serial.printf("DELTA_COUNTS=%.2f\n", delta);
  Serial.printf("NEW_COUNTS_PER_GRAM=%.3f\n", countsPerGram);
  Serial.printf("OLD_READING_GRAMS=%.3f\n", oldGrams);
  Serial.printf("OLD_ERROR_GRAMS=%.3f\n", oldError);
  Serial.println(stable ? "LOAD_STABILITY=PASS" : "LOAD_STABILITY=FAIL");
  Serial.println("HX711_LOAD_CAL_DONE");
}

void loop() {
  delay(1000);
}
