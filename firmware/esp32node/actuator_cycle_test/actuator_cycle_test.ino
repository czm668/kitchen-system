constexpr uint8_t PIN_RELAY_CH1 = 40;
constexpr uint8_t PIN_FAN = 41;
constexpr uint8_t PIN_RELAY_CH3 = 42;

void setup() {
  Serial.begin(115200);
  pinMode(PIN_RELAY_CH1, OUTPUT);
  pinMode(PIN_FAN, OUTPUT);
  pinMode(PIN_RELAY_CH3, OUTPUT);
  digitalWrite(PIN_RELAY_CH1, HIGH);
  digitalWrite(PIN_FAN, HIGH);
  digitalWrite(PIN_RELAY_CH3, HIGH);
  delay(2000);
  Serial.println("actuator cycle test start");
}

void step(const char *label, uint8_t pin, uint8_t level, uint32_t ms) {
  digitalWrite(pin, level);
  Serial.print(label);
  Serial.println(level == LOW ? " LOW" : " HIGH");
  delay(ms);
}

void loop() {
  static uint32_t n = 0;
  Serial.print("=== cycle ");
  Serial.print(++n);
  Serial.println(" ===");
  step("fan (GPIO41)", PIN_FAN, LOW, 3000);
  step("fan (GPIO41)", PIN_FAN, HIGH, 3000);
  step("ch1 (GPIO40)", PIN_RELAY_CH1, LOW, 1000);
  step("ch1 (GPIO40)", PIN_RELAY_CH1, HIGH, 500);
  step("ch3 (GPIO42)", PIN_RELAY_CH3, LOW, 1000);
  step("ch3 (GPIO42)", PIN_RELAY_CH3, HIGH, 2000);
}
