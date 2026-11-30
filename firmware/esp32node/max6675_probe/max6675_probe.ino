#include <SPI.h>

constexpr uint8_t PIN_SCK = 12;
constexpr uint8_t PIN_MISO = 13;
constexpr uint8_t PIN_MOSI = 11;
constexpr uint8_t PIN_TFT_CS = 14;
constexpr uint8_t PIN_TOUCH_CS = 17;
constexpr uint8_t PIN_RC522_CS = 21;
constexpr uint8_t PIN_MAX6675_CS = 38;
constexpr uint8_t PIN_MAX6675_CS2 = 18;

SPISettings max6675SpiSettings(100000, MSBFIRST, SPI_MODE0);

uint16_t readMax6675Raw(uint8_t csPin) {
  SPI.beginTransaction(max6675SpiSettings);
  digitalWrite(csPin, LOW);
  delayMicroseconds(1);
  const uint16_t raw = SPI.transfer16(0x0000);
  digitalWrite(csPin, HIGH);
  delayMicroseconds(10);
  SPI.endTransaction();
  return raw;
}

void printReading(const char *name, uint16_t raw) {
  const bool fault = (raw & 0x0004) != 0;
  const float celsius = static_cast<float>(raw >> 3) * 0.25f;
  Serial.printf("%s raw=0x%04X fault=%u temp=%.2f\n", name, raw,
                fault ? 1U : 0U, celsius);
}

void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println("MAX6675 raw probe start");

  for (uint8_t pin : {PIN_TFT_CS, PIN_TOUCH_CS, PIN_RC522_CS,
                      PIN_MAX6675_CS, PIN_MAX6675_CS2}) {
    pinMode(pin, OUTPUT);
    digitalWrite(pin, HIGH);
  }
  SPI.begin(PIN_SCK, PIN_MISO, PIN_MOSI, PIN_TFT_CS);
}

void loop() {
  static uint32_t count = 0;
  const uint16_t ch1 = readMax6675Raw(PIN_MAX6675_CS);
  const uint16_t ch2a = readMax6675Raw(PIN_MAX6675_CS2);
  const uint16_t ch2b = readMax6675Raw(PIN_MAX6675_CS2);
  const uint16_t ch1b = readMax6675Raw(PIN_MAX6675_CS);

  Serial.printf("SAMPLE=%lu\n", ++count);
  printReading("CH1", ch1);
  printReading("CH2_A", ch2a);
  printReading("CH2_B", ch2b);
  printReading("CH1_B", ch1b);
  delay(250);
}
