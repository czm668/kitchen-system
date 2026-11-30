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

constexpr float COUNTS_PER_GRAM = 203.55f;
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
  Serial.println("HX711_TARE_START");

  setActuatorsSafe();
  holdSharedSpiChipSelectsHigh();
  hx711.begin(PIN_HX711_DT, PIN_HX711_SCK);

  Serial.println("CLEAR_SCALE_IN_10_SECONDS");
  for (uint8_t remaining = 10; remaining > 0; remaining--) {
    Serial.printf("countdown=%us\n", remaining);
    delay(1000);
  }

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

  const float tare = sum / GROUPS;
  const float range = maximum - minimum;
  Serial.printf("SAMPLES=%u\n", samples);
  Serial.printf("MINIMUM=%.2f\n", minimum);
  Serial.printf("MAXIMUM=%.2f\n", maximum);
  Serial.printf("RANGE=%.2f\n", range);
  Serial.printf("RANGE_GRAMS=%.2f\n", range / COUNTS_PER_GRAM);
  Serial.printf("NEW_TARE_RAW=%.1f\n", tare);
  if (samples == GROUPS * SAMPLES_PER_GROUP && range <= MAX_ACCEPTED_RANGE) {
    Serial.println("TARE_STABILITY=PASS");
  } else {
    Serial.println("TARE_STABILITY=FAIL");
  }
  Serial.println("HX711_TARE_DONE");
}

void loop() {
  delay(1000);
}
