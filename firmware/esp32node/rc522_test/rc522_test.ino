#include <SPI.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <HX711.h>
#include "MFRC522.h"

constexpr uint8_t PIN_CS = 14;
constexpr uint8_t PIN_DC = 15;
constexpr uint8_t PIN_RST = 16;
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
constexpr uint32_t SPI_HZ = 40000000;
constexpr uint32_t MAX6675_SPI_HZ = 1000000;
constexpr uint32_t DHT11_INTERVAL_MS = 2000;
constexpr uint32_t DS18B20_INTERVAL_MS = 2000;
constexpr uint32_t HX711_INTERVAL_MS = 500;
constexpr uint32_t FLAME_A_INTERVAL_MS = 250;
constexpr uint32_t FLAME_B_INTERVAL_MS = 250;
constexpr uint32_t MQ2_INTERVAL_MS = 1000;
constexpr uint32_t MAX6675_INTERVAL_MS = 1000;
constexpr float HX711_TARE_RAW = -38307.5f;
constexpr float HX711_COUNTS_PER_GRAM = 203.55f;

constexpr uint16_t LCD_WIDTH = 240;
constexpr uint16_t LCD_HEIGHT = 320;

constexpr uint16_t RED = 0xF800;
constexpr uint16_t GREEN = 0x07E0;
constexpr uint16_t BLUE = 0x001F;
constexpr uint16_t WHITE = 0xFFFF;
constexpr uint16_t BLACK = 0x0000;
constexpr uint16_t YELLOW = 0xFFE0;
constexpr uint16_t MAGENTA = 0xF81F;

SPISettings spiSettings(SPI_HZ, MSBFIRST, SPI_MODE0);
SPISettings max6675SpiSettings(MAX6675_SPI_HZ, MSBFIRST, SPI_MODE0);
MFRC522 mfrc522(PIN_RC522_CS, PIN_RC522_RST);
OneWire oneWire(PIN_DS18B20);
DallasTemperature ds18b20(&oneWire);
HX711 hx711;

void writeCommand(uint8_t command) {
  SPI.beginTransaction(spiSettings);
  digitalWrite(PIN_CS, LOW);
  digitalWrite(PIN_DC, LOW);
  SPI.write(command);
  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();
}

void writeData(uint8_t value) {
  SPI.beginTransaction(spiSettings);
  digitalWrite(PIN_CS, LOW);
  digitalWrite(PIN_DC, HIGH);
  SPI.write(value);
  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();
}

void writeData16(uint16_t value) {
  writeData(static_cast<uint8_t>(value >> 8));
  writeData(static_cast<uint8_t>(value & 0xFF));
}

void setAddressWindow(uint16_t x0, uint16_t y0, uint16_t x1, uint16_t y1) {
  writeCommand(0x2A);
  writeData16(x0);
  writeData16(x1);
  writeCommand(0x2B);
  writeData16(y0);
  writeData16(y1);
  writeCommand(0x2C);
}

void fillRect(uint16_t x0, uint16_t y0, uint16_t width, uint16_t height,
              uint16_t color) {
  if (width == 0 || height == 0) {
    return;
  }

  setAddressWindow(x0, y0, x0 + width - 1, y0 + height - 1);

  SPI.beginTransaction(spiSettings);
  digitalWrite(PIN_CS, LOW);
  digitalWrite(PIN_DC, HIGH);

  const uint8_t highByte = static_cast<uint8_t>(color >> 8);
  const uint8_t lowByte = static_cast<uint8_t>(color & 0xFF);
  uint32_t pixelCount = static_cast<uint32_t>(width) * height;

  while (pixelCount--) {
    SPI.write(highByte);
    SPI.write(lowByte);
  }

  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();
}

float readMax6675Celsius(uint8_t csPin, uint16_t &raw) {
  SPI.beginTransaction(max6675SpiSettings);
  digitalWrite(csPin, LOW);
  delayMicroseconds(1);

  const uint8_t highByte = SPI.transfer(0x00);
  const uint8_t lowByte = SPI.transfer(0x00);

  digitalWrite(csPin, HIGH);
  SPI.endTransaction();

  raw = (static_cast<uint16_t>(highByte) << 8) | lowByte;
  if ((raw & 0x0004) != 0) {
    return -1000.0f;
  }
  return static_cast<float>(raw >> 3) * 0.25f;
}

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

  const uint8_t checksum = data[0] + data[1] + data[2] + data[3];
  if (data[4] != checksum) {
    return false;
  }

  humidity = data[0] + data[1] * 0.1f;
  temperature = data[2] + (data[3] & 0x7F) * 0.1f;
  if ((data[3] & 0x80) != 0) {
    temperature = -temperature;
  }
  return true;
}

void initializeDisplay() {
  const uint8_t positiveGamma[] = {
      0x0F, 0x35, 0x31, 0x0B, 0x0E, 0x06, 0x49,
      0xA7, 0x33, 0x07, 0x0F, 0x03, 0x0C, 0x0A, 0x00};
  const uint8_t negativeGamma[] = {
      0x00, 0x0A, 0x0F, 0x04, 0x11, 0x08, 0x36,
      0x58, 0x4D, 0x07, 0x10, 0x0C, 0x32, 0x34, 0x0F};

  digitalWrite(PIN_RST, HIGH);
  delay(50);
  digitalWrite(PIN_RST, LOW);
  delay(100);
  digitalWrite(PIN_RST, HIGH);
  delay(150);

  writeCommand(0xCF);
  writeData(0x00);
  writeData(0xC1);
  writeData(0x30);

  writeCommand(0xED);
  writeData(0x64);
  writeData(0x03);
  writeData(0x12);
  writeData(0x81);

  writeCommand(0xE8);
  writeData(0x85);
  writeData(0x00);
  writeData(0x78);

  writeCommand(0xCB);
  writeData(0x39);
  writeData(0x2C);
  writeData(0x00);
  writeData(0x34);
  writeData(0x02);

  writeCommand(0xF7);
  writeData(0x20);

  writeCommand(0xEA);
  writeData(0x00);
  writeData(0x00);

  writeCommand(0xC0);
  writeData(0x13);
  writeCommand(0xC1);
  writeData(0x13);
  writeCommand(0xC5);
  writeData(0x22);
  writeData(0x35);
  writeCommand(0xC7);
  writeData(0xBD);

  writeCommand(0x20);
  writeCommand(0x36);
  writeData(0x08);
  writeCommand(0xB6);
  writeData(0x08);
  writeData(0x82);
  writeCommand(0x3A);
  writeData(0x55);
  writeCommand(0xF6);
  writeData(0x01);
  writeData(0x30);
  writeCommand(0xB1);
  writeData(0x00);
  writeData(0x1B);
  writeCommand(0xF2);
  writeData(0x00);
  writeCommand(0x26);
  writeData(0x01);

  writeCommand(0xE0);
  for (uint8_t value : positiveGamma) {
    writeData(value);
  }

  writeCommand(0xE1);
  for (uint8_t value : negativeGamma) {
    writeData(value);
  }

  writeCommand(0x11);
  delay(120);
  writeCommand(0x29);
}

void drawReady() {
  fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, WHITE);
  fillRect(0, 0, LCD_WIDTH, 4, BLACK);
  fillRect(0, LCD_HEIGHT - 4, LCD_WIDTH, 4, BLACK);
  fillRect(0, 0, 4, LCD_HEIGHT, BLACK);
  fillRect(LCD_WIDTH - 4, 0, 4, LCD_HEIGHT, BLACK);
  fillRect(12, 12, 24, 24, RED);
  fillRect(LCD_WIDTH - 36, 12, 24, 24, GREEN);
  fillRect(12, LCD_HEIGHT - 36, 24, 24, BLUE);
  fillRect(LCD_WIDTH - 36, LCD_HEIGHT - 36, 24, 24, YELLOW);
}

void drawCardDetected() {
  fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, GREEN);
  fillRect(0, 0, LCD_WIDTH, 4, BLACK);
  fillRect(0, LCD_HEIGHT - 4, LCD_WIDTH, 4, BLACK);
  fillRect(0, 0, 4, LCD_HEIGHT, BLACK);
  fillRect(LCD_WIDTH - 4, 0, 4, LCD_HEIGHT, BLACK);
  fillRect(LCD_WIDTH / 2 - 30, LCD_HEIGHT / 2 - 30, 60, 60, WHITE);
  fillRect(LCD_WIDTH / 2 - 20, LCD_HEIGHT / 2 - 20, 40, 40, BLUE);
}

void drawCardUnreadable() {
  fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, YELLOW);
  fillRect(0, 0, LCD_WIDTH, 4, BLACK);
  fillRect(0, LCD_HEIGHT - 4, LCD_WIDTH, 4, BLACK);
  fillRect(0, 0, 4, LCD_HEIGHT, BLACK);
  fillRect(LCD_WIDTH - 4, 0, 4, LCD_HEIGHT, BLACK);
}

void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println("Setup: start");
  analogReadResolution(12);
  analogSetPinAttenuation(PIN_FLAME_A, ADC_11db);
  analogSetPinAttenuation(PIN_FLAME_B, ADC_11db);
  analogSetPinAttenuation(PIN_MQ2_AO, ADC_11db);
  pinMode(PIN_RELAY_CH1, OUTPUT);
  digitalWrite(PIN_RELAY_CH1, HIGH);
  pinMode(PIN_FAN_DRIVER, OUTPUT);
  digitalWrite(PIN_FAN_DRIVER, HIGH);  // 低电平转动，上电先停止
  pinMode(PIN_RELAY_CH3, OUTPUT);
  digitalWrite(PIN_RELAY_CH3, HIGH);
  Serial.println("Setup: DS18B20 begin");
  ds18b20.begin();
  Serial.println("Setup: DS18B20 done");

  pinMode(PIN_CS, OUTPUT);
  digitalWrite(PIN_CS, HIGH);
  pinMode(PIN_DC, OUTPUT);
  digitalWrite(PIN_DC, HIGH);
  pinMode(PIN_RST, OUTPUT);
  digitalWrite(PIN_RST, HIGH);
  pinMode(PIN_RC522_CS, OUTPUT);
  digitalWrite(PIN_RC522_CS, HIGH);
  pinMode(PIN_RC522_RST, OUTPUT);
  digitalWrite(PIN_RC522_RST, HIGH);
  pinMode(PIN_MAX6675_CS, OUTPUT);
  digitalWrite(PIN_MAX6675_CS, HIGH);
  pinMode(PIN_MAX6675_CS2, OUTPUT);
  digitalWrite(PIN_MAX6675_CS2, HIGH);
  pinMode(PIN_TOUCH_CS, OUTPUT);
  digitalWrite(PIN_TOUCH_CS, HIGH);
  pinMode(PIN_DHT11, OUTPUT);
  digitalWrite(PIN_DHT11, HIGH);
  Serial.println("Setup: HX711 begin");
  hx711.begin(PIN_HX711_DT, PIN_HX711_SCK);
  Serial.println("Setup: HX711 done");

  Serial.println("Setup: SPI begin");
  SPI.begin(PIN_SCLK, PIN_MISO, PIN_MOSI, PIN_CS);
  Serial.println("Setup: TFT init");
  initializeDisplay();
  Serial.println("Setup: TFT init done");

  digitalWrite(PIN_RC522_RST, LOW);
  delay(2);
  digitalWrite(PIN_RC522_RST, HIGH);
  delay(50);
  mfrc522.PCD_Init();
  mfrc522.PCD_SetAntennaGain(MFRC522::RxGain_max);

  const uint8_t version = mfrc522.PCD_ReadRegister(MFRC522::VersionReg);
  Serial.print("RC522 version: 0x");
  Serial.println(version, HEX);

  for (uint8_t i = 0; i < 10; i++) {
    Serial.print("version sample ");
    Serial.print(i + 1);
    Serial.print(": 0x");
    Serial.println(mfrc522.PCD_ReadRegister(MFRC522::VersionReg), HEX);
    delay(100);
  }

  if (version == 0x00 || version == 0xFF) {
    fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, RED);
    while (true) {
      delay(1000);
    }
  }

  drawReady();

  Serial.println("Relay CH3: OFF (IN3 HIGH)");
  delay(1000);
  digitalWrite(PIN_RELAY_CH3, LOW);
  Serial.println("Relay CH3: ON (IN3 LOW)");
  delay(1000);
  digitalWrite(PIN_RELAY_CH3, HIGH);
  Serial.println("Relay CH3: OFF (IN3 HIGH)");
}

void loop() {
  static uint8_t lastScreenState = 255;

  const uint32_t now = millis();
  static uint32_t lastFlameARead = now - FLAME_A_INTERVAL_MS;
  if (now - lastFlameARead >= FLAME_A_INTERVAL_MS) {
    lastFlameARead = now;
    const uint32_t flameRaw = analogRead(PIN_FLAME_A);
    Serial.print("Flame A raw: ");
    Serial.print(flameRaw);
    Serial.print(" (");
    Serial.print(flameRaw * 3300.0f / 4095.0f, 0);
    Serial.println(" mV)");
  }

  static uint32_t lastFlameBRead = now - FLAME_B_INTERVAL_MS;
  if (now - lastFlameBRead >= FLAME_B_INTERVAL_MS) {
    lastFlameBRead = now;
    const uint32_t flameRaw = analogRead(PIN_FLAME_B);
    Serial.print("Flame B raw: ");
    Serial.print(flameRaw);
    Serial.print(" (");
    Serial.print(flameRaw * 3300.0f / 4095.0f, 0);
    Serial.println(" mV)");
  }

  static uint32_t lastMq2Read = now - MQ2_INTERVAL_MS;
  if (now - lastMq2Read >= MQ2_INTERVAL_MS) {
    lastMq2Read = now;
    const uint32_t mq2Raw = analogRead(PIN_MQ2_AO);
    Serial.print("MQ-2 raw: ");
    Serial.print(mq2Raw);
    Serial.print(" (");
    Serial.print(mq2Raw * 3300.0f / 4095.0f, 0);
    Serial.println(" mV)");
  }

  static uint32_t lastMax6675Read = now - MAX6675_INTERVAL_MS;
  if (now - lastMax6675Read >= MAX6675_INTERVAL_MS) {
    lastMax6675Read = now;
    uint16_t raw1 = 0;
    uint16_t raw2 = 0;
    const float temperature1 = readMax6675Celsius(PIN_MAX6675_CS, raw1);
    const float temperature2 = readMax6675Celsius(PIN_MAX6675_CS2, raw2);

    Serial.print("MAX6675 CH1 raw: 0x");
    Serial.print(raw1, HEX);
    Serial.print(" temperature: ");
    if (temperature1 <= -1000.0f) {
      Serial.println("FAULT");
    } else {
      Serial.print(temperature1, 2);
      Serial.println(" C");
    }

    Serial.print("MAX6675 CH2 raw: 0x");
    Serial.print(raw2, HEX);
    Serial.print(" temperature: ");
    if (temperature2 <= -1000.0f) {
      Serial.println("FAULT");
    } else {
      Serial.print(temperature2, 2);
      Serial.println(" C");
    }
  }

  static uint32_t lastDht11Read = now - DHT11_INTERVAL_MS;
  if (now - lastDht11Read >= DHT11_INTERVAL_MS) {
    lastDht11Read = now;
    float dhtTemperature = 0.0f;
    float dhtHumidity = 0.0f;
    if (readDht11(dhtTemperature, dhtHumidity)) {
      Serial.print("DHT11: ");
      Serial.print(dhtTemperature, 1);
      Serial.print(" C / ");
      Serial.print(dhtHumidity, 1);
      Serial.println(" %");
    } else {
      Serial.println("DHT11: ERROR");
    }
  }

  static uint32_t lastDs18b20Read = now - DS18B20_INTERVAL_MS;
  if (now - lastDs18b20Read >= DS18B20_INTERVAL_MS) {
    lastDs18b20Read = now;
    const uint8_t deviceCount = ds18b20.getDeviceCount();
    Serial.print("DS18B20 count: ");
    Serial.println(deviceCount);
    if (deviceCount == 0) {
      Serial.println("DS18B20: NO SENSOR");
    } else {
      ds18b20.requestTemperatures();
      for (uint8_t i = 0; i < deviceCount; i++) {
        const float temperature = ds18b20.getTempCByIndex(i);
        if (temperature == DEVICE_DISCONNECTED_C) {
          Serial.print("DS18B20 #");
          Serial.print(i + 1);
          Serial.println(": DISCONNECTED");
        } else {
          Serial.print("DS18B20 #");
          Serial.print(i + 1);
          Serial.print(": ");
          Serial.print(temperature, 2);
          Serial.println(" C");
        }
      }
    }
  }

  static uint32_t lastHx711Read = now - HX711_INTERVAL_MS;
  if (now - lastHx711Read >= HX711_INTERVAL_MS) {
    lastHx711Read = now;
    Serial.print("HX711 ready: ");
    Serial.println(hx711.is_ready() ? "YES" : "NO");
    if (hx711.is_ready()) {
      const float raw = hx711.read_average(20);
      Serial.print("HX711 raw avg: ");
      Serial.println(raw);
      Serial.print("HX711 weight: ");
      Serial.print((raw - HX711_TARE_RAW) / HX711_COUNTS_PER_GRAM, 2);
      Serial.println(" g");
    }
  }

  byte response[18] = {0};
  byte responseSize = sizeof(response);
    byte validBits = 7;
    byte command = MFRC522::PICC_CMD_REQA;

    mfrc522.PCD_ClearRegisterBitMask(MFRC522::CollReg, 0x80);
    const MFRC522::StatusCode status =
        mfrc522.PCD_TransceiveData(&command, 1, response, &responseSize, &validBits);

    Serial.print("REQA status: 0x");
    Serial.println(status, HEX);
    Serial.print("bytes: ");
    Serial.print(responseSize);
    Serial.print(" validBits: ");
    Serial.println(validBits);
    Serial.print("data:");
    for (uint8_t i = 0; i < responseSize && i < sizeof(response); i++) {
      Serial.print(" 0x");
      Serial.print(response[i], HEX);
    }
    Serial.println();
    const bool validAtqa =
        status == MFRC522::STATUS_OK && responseSize == 2 && validBits == 0;
    Serial.print("ATQA result: ");
    if (validAtqa) {
      Serial.println("VALID");
    } else if (responseSize == 0 && validBits == 0) {
      Serial.println("NO DATA");
    } else {
      Serial.println("INCOMPLETE");
    }
    Serial.print("ErrorReg: 0x");
    Serial.println(mfrc522.PCD_ReadRegister(MFRC522::ErrorReg), HEX);
    Serial.print("ComIrqReg: 0x");
    Serial.println(mfrc522.PCD_ReadRegister(MFRC522::ComIrqReg), HEX);
    Serial.print("FIFOLevel: 0x");
    Serial.println(mfrc522.PCD_ReadRegister(MFRC522::FIFOLevelReg), HEX);
    Serial.print("ControlReg: 0x");
    Serial.println(mfrc522.PCD_ReadRegister(MFRC522::ControlReg), HEX);
    Serial.println();

    uint8_t screenState = 0;
    if (validAtqa) {
      if (mfrc522.PICC_Select(&mfrc522.uid) == MFRC522::STATUS_OK) {
        drawCardDetected();
        Serial.print("UID:");
        for (byte i = 0; i < mfrc522.uid.size; i++) {
          Serial.print(" 0x");
          Serial.print(mfrc522.uid.uidByte[i], HEX);
        }
        Serial.println();
        mfrc522.PICC_HaltA();
        screenState = 1;
      } else {
        screenState = 2;
      }
    } else if (status == MFRC522::STATUS_TIMEOUT ||
               (status == MFRC522::STATUS_OK && responseSize == 0 && validBits == 0)) {
      screenState = 0;
    } else if (status == MFRC522::STATUS_ERROR) {
      screenState = 3;
    } else if (status == MFRC522::STATUS_COLLISION ||
               (status == MFRC522::STATUS_OK &&
                (responseSize != 0 || validBits != 0))) {
      screenState = 4;
    } else {
      screenState = 5;
    }

    if (screenState != lastScreenState) {
      switch (screenState) {
        case 0: drawReady(); break;
        case 1: drawCardDetected(); break;
        case 2: drawCardUnreadable(); break;
        case 3: fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, RED); break;
        case 4: fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, YELLOW); break;
        default: fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, MAGENTA); break;
      }
      lastScreenState = screenState;
    }

  delay(250);
}
