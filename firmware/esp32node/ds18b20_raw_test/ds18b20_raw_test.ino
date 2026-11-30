#include <OneWire.h>

constexpr uint8_t PIN_DS18B20 = 7;
constexpr uint32_t READ_INTERVAL_MS = 2000;
constexpr uint32_t CONVERSION_WAIT_MS = 1000;

OneWire wire(PIN_DS18B20);

void printHex(uint8_t value) {
  if (value < 16) Serial.print('0');
  Serial.print(value, HEX);
}

void printAddress(const uint8_t* address) {
  for (uint8_t i = 0; i < 8; i += 1) {
    printHex(address[i]);
    if (i < 7) Serial.print(':');
  }
}

void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.print("OneWire GPIO: ");
  Serial.println(PIN_DS18B20);
  pinMode(PIN_DS18B20, INPUT);
  Serial.print("Bus idle: ");
  Serial.println(digitalRead(PIN_DS18B20) == HIGH ? "HIGH" : "LOW");
}

void loop() {
  wire.reset_search();
  pinMode(PIN_DS18B20, INPUT);
  Serial.print("Bus idle: ");
  Serial.println(digitalRead(PIN_DS18B20) == HIGH ? "HIGH" : "LOW");
  const bool presence = wire.reset();
  Serial.print("Presence pulse: ");
  Serial.println(presence ? "YES" : "NO");

  if (!presence) {
    Serial.println("ROM count: 0");
    delay(READ_INTERVAL_MS);
    return;
  }

  uint8_t addresses[8][8];
  uint8_t deviceCount = 0;
  while (deviceCount < 8 && wire.search(addresses[deviceCount])) {
    if (OneWire::crc8(addresses[deviceCount], 7) == addresses[deviceCount][7]) {
      deviceCount += 1;
    } else {
      Serial.println("ROM CRC ERROR");
    }
  }

  for (uint8_t index = 0; index < deviceCount; index += 1) {
    const uint8_t* address = addresses[index];
    Serial.print("ROM ");
    Serial.print(index + 1);
    Serial.print(": ");
    printAddress(address);

    if (address[0] != 0x28) {
      Serial.println("  NOT DS18B20");
      continue;
    }

    if (!wire.reset()) {
      Serial.println("  NO PRESENCE BEFORE CONVERSION");
      continue;
    }

    wire.select(address);
    wire.write(0x44, false);
    delay(CONVERSION_WAIT_MS);

    if (!wire.reset()) {
      Serial.println("  NO PRESENCE AFTER CONVERSION");
      continue;
    }

    wire.select(address);
    wire.write(0xBE);
    uint8_t data[9];
    for (uint8_t i = 0; i < 9; i += 1) data[i] = wire.read();

    const bool crcOk = OneWire::crc8(data, 8) == data[8];
    const int16_t rawTemperature = (int16_t)((uint16_t)data[1] << 8 | data[0]);
    Serial.print("  DATA:");
    for (uint8_t i = 0; i < 9; i += 1) {
      Serial.print(' ');
      printHex(data[i]);
    }
    Serial.print("  CRC: ");
    Serial.println(crcOk ? "OK" : "ERROR");
    if (crcOk) {
      Serial.print("  TEMP: ");
      Serial.print(rawTemperature / 16.0f, 2);
      Serial.println(" C");
    }
  }

  Serial.print("ROM count: ");
  Serial.println(deviceCount);
  wire.reset_search();
  delay(READ_INTERVAL_MS);
}
