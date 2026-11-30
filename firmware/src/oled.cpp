#include "oled.h"

#include <Arduino.h>
#define LGFX_USE_V1
#include <LovyanGFX.hpp>

#include "eyes.h"
#include "pins.h"

namespace {

// Same SPI2 host and pins as the eyes, with its own Bus_SPI (LovyanGFX sets each bus's
// clock per transaction, so the OLED's slower clock never slows the eyes). The SSD1309
// takes the SSD1306's commands; its charge-pump command is simply ignored.
class Chest : public lgfx::LGFX_Device {
 public:
  Chest() {
    auto b = bus_.config();
    b.spi_host = SPI2_HOST;
    b.spi_mode = 0;
    b.freq_write = 8000000;  // the SSD1309 is rated to about 10 MHz
    b.freq_read = 4000000;
    b.spi_3wire = true;
    b.use_lock = true;
    b.dma_channel = SPI_DMA_CH_AUTO;
    b.pin_sclk = pins::kEyeSck;
    b.pin_mosi = pins::kEyeMosi;
    b.pin_miso = -1;
    b.pin_dc = pins::kEyeDc;
    bus_.config(b);
    panel_.setBus(&bus_);
    auto p = panel_.config();
    p.pin_cs = pins::kOledCs;
    p.pin_rst = pins::kOledRst;
    p.pin_busy = -1;
    p.panel_width = 128;
    p.panel_height = 64;
    p.readable = false;
    p.bus_shared = true;
    panel_.config(p);
    setPanel(&panel_);
  }

  void comPins(uint8_t v) { panel_.setComPins(v); }

 private:
  lgfx::Panel_SSD1306 panel_;
  lgfx::Bus_SPI bus_;
};

Chest chest;
bool started = false;

}  // namespace

namespace oled {

void quiet() {
  pinMode(pins::kOledCs, OUTPUT);
  digitalWrite(pins::kOledCs, HIGH);
}

bool begin() {
  if (started) return true;
  started = chest.init();
  if (started) {
    chest.comPins(0x12);  // 128x64 panels use the alternative COM pin layout
    chest.setBrightness(128);
    chest.clear();
    chest.display();
  }
  return started;
}

void test(bool (*stop)()) {
  if (!begin()) {
    Serial.println("OLED: not started");
    return;
  }
  // First every pixel on (0xA5 ignores the display memory), so wiring and power can be
  // checked apart from the drawing; then back to the memory (0xA4).
  Serial.println("OLED: every pixel on for 2 s (display on 0xAF, all on 0xA5)");
  chest.startWrite();
  chest.writeCommand(0xAF);
  chest.writeCommand(0xA5);
  chest.endWrite();
  for (const uint32_t t0 = millis(); millis() - t0 < 2000;) {
    eyes::update(millis());
    delay(1);
  }
  chest.startWrite();
  chest.writeCommand(0xA4);
  chest.endWrite();
  Serial.println("OLED test for 5 s: a border, \"CARL-42\" and a moving bar (press any letter to stop)");
  const uint32_t start = millis();
  uint32_t frames = 0;
  while (millis() - start < 5000 && !stop()) {
    const uint32_t now = millis();
    chest.startWrite();
    chest.fillScreen(TFT_BLACK);
    chest.drawRect(0, 0, 128, 64, TFT_WHITE);
    chest.setTextColor(TFT_WHITE);
    chest.setTextSize(2);
    chest.setCursor(22, 10);
    chest.print("CARL-42");
    chest.setTextSize(1);
    chest.setCursor(22, 32);
    chest.printf("test %lu s", static_cast<unsigned long>((now - start) / 1000));
    const int x = 4 + static_cast<int>(((now - start) / 20) % 100);
    chest.fillRect(x, 48, 20, 8, TFT_WHITE);
    chest.endWrite();
    chest.display();  // a mono OLED draws into a RAM copy; this sends it to the panel
    frames++;
    eyes::update(now);  // the eyes keep animating, to show the shared bus copes
    delay(1);
  }
  Serial.printf("OLED test done: %lu frames. Did both eyes stay clean?\n",
                static_cast<unsigned long>(frames));
}

}  // namespace oled
