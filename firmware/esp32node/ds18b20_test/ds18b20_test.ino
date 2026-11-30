#include <OneWire.h>
#include <DallasTemperature.h>

constexpr uint8_t PIN_DS18B20 = 7;
constexpr uint32_t READ_INTERVAL_MS = 2000;

OneWire oneWire(PIN_DS18B20);
DallasTemperature ds18b20(&oneWire);

void setup() {
  Serial.begin(115200);
  delay(200);
  ds18b20.begin();
  Serial.print("DS18B20 GPIO: ");
  Serial.println(PIN_DS18B20);
  Serial.print("Parasite power: ");
  Serial.println(ds18b20.isParasitePowerMode() ? "YES" : "NO");
}

void loop() {
  const uint8_t deviceCount = ds18b20.getDeviceCount();
  Serial.print("DS18B20 count: ");
  Serial.println(deviceCount);

  if (deviceCount == 0) {
    Serial.println("DS18B20: NO SENSOR");
  } else {
    ds18b20.requestTemperatures();
    for (uint8_t i = 0; i < deviceCount; i += 1) {
      const float temperature = ds18b20.getTempCByIndex(i);
      Serial.print("DS18B20 #");
      Serial.print(i + 1);
      Serial.print(": ");
      if (temperature == DEVICE_DISCONNECTED_C) {
        Serial.println("DISCONNECTED");
      } else {
        Serial.print(temperature, 2);
        Serial.println(" C");
      }
    }
  }

  delay(READ_INTERVAL_MS);
}
