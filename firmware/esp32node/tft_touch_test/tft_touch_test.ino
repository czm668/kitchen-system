#include <SPI.h>

constexpr uint8_t PIN_CS = 14;
constexpr uint8_t PIN_DC = 15;
constexpr uint8_t PIN_RST = 16;
constexpr uint8_t PIN_MOSI = 11;
constexpr uint8_t PIN_SCLK = 12;
constexpr uint8_t PIN_MISO = 13;
constexpr uint8_t PIN_TOUCH_CS = 17;
constexpr uint8_t PIN_TOUCH_IRQ = 45;
constexpr uint8_t PIN_RC522_CS = 21;
constexpr uint8_t PIN_MAX6675_CS = 38;
constexpr uint8_t PIN_MAX6675_CS2 = 18;
constexpr uint32_t DISPLAY_SPI_HZ = 40000000;
constexpr uint32_t TOUCH_SPI_HZ = 1000000;

constexpr uint16_t LCD_WIDTH = 240;
constexpr uint16_t LCD_HEIGHT = 320;

constexpr uint16_t RED = 0xF800;
constexpr uint16_t GREEN = 0x07E0;
constexpr uint16_t BLUE = 0x001F;
constexpr uint16_t WHITE = 0xFFFF;
constexpr uint16_t BLACK = 0x0000;
constexpr uint16_t YELLOW = 0xFFE0;
constexpr uint16_t CYAN = 0x07FF;
constexpr uint16_t MAGENTA = 0xF81F;

SPISettings displaySettings(DISPLAY_SPI_HZ, MSBFIRST, SPI_MODE0);
SPISettings touchSettings(TOUCH_SPI_HZ, MSBFIRST, SPI_MODE0);

void writeCommand(uint8_t command) {
  SPI.beginTransaction(displaySettings);
  digitalWrite(PIN_CS, LOW);
  digitalWrite(PIN_DC, LOW);
  SPI.write(command);
  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();
}

void writeData(uint8_t value) {
  SPI.beginTransaction(displaySettings);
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

  SPI.beginTransaction(displaySettings);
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

uint16_t readTouchChannel(uint8_t command) {
  SPI.beginTransaction(touchSettings);
  digitalWrite(PIN_TOUCH_CS, LOW);
  SPI.transfer(command);
  delayMicroseconds(20);
  const uint16_t result = SPI.transfer16(0x0000);
  digitalWrite(PIN_TOUCH_CS, HIGH);
  SPI.endTransaction();
  delayMicroseconds(100);
  return static_cast<uint16_t>((result >> 3) & 0x0FFF);
}

uint16_t median9(uint16_t values[9]) {
  for (uint8_t i = 1; i < 9; i++) {
    const uint16_t value = values[i];
    uint8_t j = i;
    while (j > 0 && values[j - 1] > value) {
      values[j] = values[j - 1];
      j--;
    }
    values[j] = value;
  }
  return values[4];
}

bool readTouchPoint(uint16_t &x, uint16_t &y, uint16_t &pressure,
                    uint16_t &rawXOut, uint16_t &rawYOut) {
  const bool touched = digitalRead(PIN_TOUCH_IRQ) == LOW;

  const uint16_t z1 = readTouchChannel(0xB0);
  const uint16_t z2 = readTouchChannel(0xC0);
  pressure = static_cast<uint16_t>(z1 + 4095 - z2);

  uint16_t xSamples[9];
  uint16_t ySamples[9];
  for (uint8_t sample = 0; sample < 9; sample++) {
    xSamples[sample] = readTouchChannel(0xD0);
    ySamples[sample] = readTouchChannel(0x90);
    delay(1);
  }

  const uint16_t rawX = median9(xSamples);
  const uint16_t rawY = median9(ySamples);
  rawXOut = rawX;
  rawYOut = rawY;
  if (rawX < 100 || rawX > 4050 || rawY < 100 || rawY > 4050) {
    return false;
  }

  x = static_cast<uint16_t>((LCD_WIDTH - 1) - map(rawX, 150, 3950, 0, LCD_WIDTH - 1));
  y = static_cast<uint16_t>((LCD_HEIGHT - 1) - map(rawY, 150, 3950, 0, LCD_HEIGHT - 1));
  return touched;
}

void drawGuide() {
  fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, WHITE);

  for (uint16_t x = 0; x < LCD_WIDTH; x += 60) {
    fillRect(x, 0, 1, LCD_HEIGHT, BLACK);
  }
  for (uint16_t y = 0; y < LCD_HEIGHT; y += 60) {
    fillRect(0, y, LCD_WIDTH, 1, BLACK);
  }

  fillRect(0, 0, 20, 20, RED);
  fillRect(LCD_WIDTH - 20, 0, 20, 20, GREEN);
  fillRect(0, LCD_HEIGHT - 20, 20, 20, BLUE);
  fillRect(LCD_WIDTH - 20, LCD_HEIGHT - 20, 20, 20, YELLOW);
}

void drawTouchPoint(uint16_t x, uint16_t y) {
  drawGuide();
  fillRect(x - 5, y - 5, 11, 11, RED);
  fillRect(x - 12, y, 25, 1, BLUE);
  fillRect(x, y - 12, 1, 25, BLUE);
  fillRect(LCD_WIDTH / 2 - 1, 0, 3, LCD_HEIGHT, CYAN);
  fillRect(0, LCD_HEIGHT / 2 - 1, LCD_WIDTH, 3, CYAN);
}

void setup() {
  Serial.begin(115200);
  Serial.println("Touch test start");
  pinMode(PIN_CS, OUTPUT);
  digitalWrite(PIN_CS, HIGH);
  pinMode(PIN_DC, OUTPUT);
  digitalWrite(PIN_DC, HIGH);
  pinMode(PIN_RST, OUTPUT);
  digitalWrite(PIN_RST, HIGH);
  pinMode(PIN_TOUCH_CS, OUTPUT);
  digitalWrite(PIN_TOUCH_CS, HIGH);
  pinMode(PIN_TOUCH_IRQ, INPUT_PULLUP);
  pinMode(PIN_RC522_CS, OUTPUT);
  digitalWrite(PIN_RC522_CS, HIGH);
  pinMode(PIN_MAX6675_CS, OUTPUT);
  digitalWrite(PIN_MAX6675_CS, HIGH);
  pinMode(PIN_MAX6675_CS2, OUTPUT);
  digitalWrite(PIN_MAX6675_CS2, HIGH);

  SPI.begin(PIN_SCLK, PIN_MISO, PIN_MOSI, PIN_CS);
  initializeDisplay();
  drawGuide();
}

void loop() {
  static bool hasLastPoint = false;
  static uint16_t lastX = 0;
  static uint16_t lastY = 0;
  static uint16_t candidateRawX = 0;
  static uint16_t candidateRawY = 0;
  static uint8_t stableCount = 0;
  uint16_t x = 0;
  uint16_t y = 0;
  uint16_t pressure = 0;
  uint16_t rawX = 0;
  uint16_t rawY = 0;
  static uint32_t lastDebugPrint = 0;

  const bool touched = readTouchPoint(x, y, pressure, rawX, rawY);
  if (millis() - lastDebugPrint >= 200) {
    lastDebugPrint = millis();
    Serial.print("Raw X: ");
    Serial.print(rawX);
    Serial.print(" Raw Y: ");
    Serial.print(rawY);
    Serial.print(" -> Touch x: ");
    Serial.print(x);
    Serial.print(" y: ");
    Serial.print(y);
    Serial.print(" pressure: ");
    Serial.print(pressure);
    Serial.print(" touched: ");
    Serial.println(touched ? "YES" : "NO");
  }

  if (touched) {
    const int candidateDeltaX = static_cast<int>(rawX) - static_cast<int>(candidateRawX);
    const int candidateDeltaY = static_cast<int>(rawY) - static_cast<int>(candidateRawY);
    if (stableCount == 0 || candidateDeltaX * candidateDeltaX + candidateDeltaY * candidateDeltaY > 160000) {
      candidateRawX = rawX;
      candidateRawY = rawY;
      stableCount = 1;
    } else {
      stableCount++;
    }

    if (stableCount >= 2) {
      const int deltaX = static_cast<int>(x) - static_cast<int>(lastX);
      const int deltaY = static_cast<int>(y) - static_cast<int>(lastY);
      if (!hasLastPoint || deltaX * deltaX + deltaY * deltaY >= 36) {
        drawTouchPoint(x, y);
        lastX = x;
        lastY = y;
        hasLastPoint = true;
      }
    }
    delay(20);
  } else {
    stableCount = 0;
    hasLastPoint = false;
  }
}
