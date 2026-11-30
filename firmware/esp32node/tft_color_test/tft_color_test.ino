#include <SPI.h>

constexpr uint8_t PIN_CS = 14;
constexpr uint8_t PIN_DC = 15;
constexpr uint8_t PIN_RST = 16;
constexpr uint8_t PIN_MOSI = 11;
constexpr uint8_t PIN_SCLK = 12;
constexpr uint8_t PIN_MISO = 13;
constexpr uint32_t SPI_HZ = 40000000;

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

SPISettings spiSettings(SPI_HZ, MSBFIRST, SPI_MODE0);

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

void setup() {
  pinMode(PIN_CS, OUTPUT);
  digitalWrite(PIN_CS, HIGH);
  pinMode(PIN_DC, OUTPUT);
  digitalWrite(PIN_DC, HIGH);
  pinMode(PIN_RST, OUTPUT);
  digitalWrite(PIN_RST, HIGH);

  SPI.begin(PIN_SCLK, PIN_MISO, PIN_MOSI, PIN_CS);
  initializeDisplay();
}

void loop() {
  fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, RED);
  delay(700);
  fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, GREEN);
  delay(700);
  fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, BLUE);
  delay(700);
  fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, WHITE);
  delay(700);
  fillRect(0, 0, LCD_WIDTH, LCD_HEIGHT, BLACK);
  delay(700);

  fillRect(0, 0, 120, 160, RED);
  fillRect(120, 0, 120, 160, GREEN);
  fillRect(0, 160, 120, 160, BLUE);
  fillRect(120, 160, 120, 160, YELLOW);
  delay(700);

  fillRect(0, 0, 120, 160, CYAN);
  fillRect(120, 0, 120, 160, MAGENTA);
  fillRect(0, 160, 120, 160, YELLOW);
  fillRect(120, 160, 120, 160, WHITE);
  delay(700);
}
