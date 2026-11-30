#include <SPI.h>
#include <MFRC522.h>

constexpr uint8_t PIN_RC522_CS = 21;
constexpr uint8_t PIN_RC522_RST = 47;
constexpr uint8_t PIN_SPI_SCK = 12;
constexpr uint8_t PIN_SPI_MISO = 13;
constexpr uint8_t PIN_SPI_MOSI = 11;
constexpr uint8_t PIN_TFT_CS = 14;
constexpr uint8_t PIN_TOUCH_CS = 17;
constexpr uint8_t PIN_MAX6675_CS1 = 38;
constexpr uint8_t PIN_MAX6675_CS2 = 18;

MFRC522 mfrc522(PIN_RC522_CS, PIN_RC522_RST);

void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println("RC522-only setup start");

  pinMode(PIN_RC522_CS, OUTPUT);
  digitalWrite(PIN_RC522_CS, HIGH);
  pinMode(PIN_RC522_RST, OUTPUT);
  digitalWrite(PIN_RC522_RST, HIGH);
  pinMode(PIN_TFT_CS, OUTPUT);
  digitalWrite(PIN_TFT_CS, HIGH);
  pinMode(PIN_TOUCH_CS, OUTPUT);
  digitalWrite(PIN_TOUCH_CS, HIGH);
  pinMode(PIN_MAX6675_CS1, OUTPUT);
  digitalWrite(PIN_MAX6675_CS1, HIGH);
  pinMode(PIN_MAX6675_CS2, OUTPUT);
  digitalWrite(PIN_MAX6675_CS2, HIGH);
  Serial.println("All SPI chip selects set HIGH");

  SPI.begin(PIN_SPI_SCK, PIN_SPI_MISO, PIN_SPI_MOSI, PIN_RC522_CS);
  Serial.println("SPI started");

  digitalWrite(PIN_RC522_RST, LOW);
  delay(2);
  digitalWrite(PIN_RC522_RST, HIGH);
  delay(50);
  mfrc522.PCD_Init();
  Serial.println("PCD_Init done");

  for (uint8_t i = 0; i < 10; i += 1) {
    const byte version = mfrc522.PCD_ReadRegister(MFRC522::VersionReg);
    Serial.print("version sample ");
    Serial.print(i + 1);
    Serial.print(": 0x");
    Serial.println(version, HEX);
    delay(100);
  }
}

void loop() {
  const byte version = mfrc522.PCD_ReadRegister(MFRC522::VersionReg);
  Serial.print("RC522 version: 0x");
  Serial.println(version, HEX);

  if (mfrc522.PICC_IsNewCardPresent() && mfrc522.PICC_ReadCardSerial()) {
    Serial.print("CARD UID:");
    for (byte i = 0; i < mfrc522.uid.size; i += 1) {
      Serial.print(' ');
      Serial.print(mfrc522.uid.uidByte[i], HEX);
    }
    Serial.println();
    mfrc522.PICC_HaltA();
  }

  delay(1000);
}
