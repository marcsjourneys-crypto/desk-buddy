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

Chest panel;  // not `chest`: that's the namespace in chest_view.h
bool started = false;
// What the panel was last told, so draw() sends a command only when it changes.
bool asleep = false;
int contrast = -1;  // -1: unknown
int inverted = -1;

constexpr uint8_t kBright = 128;
constexpr uint8_t kDim = 16;
constexpr int kBarX = 2, kBarY = 58, kBarH = 4;
constexpr int kDotR = 3, kDotGap = 12;

void setSleep(bool on) {
  if (on == asleep) return;
  if (on) {
    panel.sleep();
  } else {
    panel.wakeup();
  }
  asleep = on;
}

// After the test pattern: blank, normal, full contrast, and asleep.
void rest() {
  panel.invertDisplay(false);
  panel.setBrightness(kBright);
  panel.clear();
  panel.display();
  panel.sleep();
  asleep = true;
  contrast = kBright;
  inverted = 0;
}

}  // namespace

namespace oled {

void quiet() {
  pinMode(pins::kOledCs, OUTPUT);
  digitalWrite(pins::kOledCs, HIGH);
}

bool begin() {
  if (started) return true;
  started = panel.init();
  if (started) {
    panel.comPins(0x12);  // 128x64 panels use the alternative COM pin layout
    rest();               // dark until a timer runs
  }
  return started;
}

bool ready() { return started; }

void draw(const chest::View& v) {
  if (!started) return;
  if (v.off) {
    setSleep(true);
    return;
  }
  const int want = v.dim ? kDim : kBright;
  if (want != contrast) {
    panel.setBrightness(static_cast<uint8_t>(want));  // Panel_SSD1306 sends 0x81 (contrast)
    contrast = want;
  }
  if (static_cast<int>(v.invert) != inverted) {
    panel.invertDisplay(v.invert);
    inverted = v.invert;
  }
  panel.startWrite();
  panel.fillScreen(TFT_BLACK);
  panel.setTextColor(TFT_WHITE, TFT_BLACK);
  panel.setTextDatum(lgfx::textdatum::top_center);
  panel.setTextSize(1);
  if (v.small[0]) panel.drawString(v.small, 64, 0);
  if (v.title[0]) panel.drawString(v.title, 64, 12);
  if (!v.bigHidden && v.big[0]) {
    panel.setTextSize(3);
    const bool wide = panel.textWidth(v.big) > 128;  // "10:00:00" and up
    if (wide) panel.setTextSize(2);
    panel.drawString(v.big, 64, wide ? 28 : 24);
  }
  if (v.barPx >= 0) {
    panel.drawRect(kBarX, kBarY, chest::kBarMaxPx, kBarH, TFT_WHITE);
    if (v.barPx > 0) panel.fillRect(kBarX, kBarY, v.barPx, kBarH, TFT_WHITE);
  } else if (v.dots > 0) {
    const int x0 = 64 - (v.dots - 1) * kDotGap / 2;
    for (int i = 0; i < v.dots; i++) {
      const int x = x0 + i * kDotGap;
      if (i < v.dotsFilled) {
        panel.fillCircle(x, kBarY, kDotR, TFT_WHITE);
      } else {
        panel.drawCircle(x, kBarY, kDotR, TFT_WHITE);
      }
    }
  }
  panel.endWrite();
  panel.display();  // a mono OLED draws into a RAM copy; this sends it to the panel
  setSleep(false);  // after the frame is in, so waking never shows a stale one
}

void test(bool (*stop)()) {
  if (!begin()) {
    Serial.println("OLED: not started");
    return;
  }
  panel.invertDisplay(false);
  panel.setBrightness(kBright);
  asleep = false;  // the test turns the display on itself (0xAF)
  // First every pixel on (0xA5 ignores the display memory), so wiring and power can be
  // checked apart from the drawing; then back to the memory (0xA4).
  Serial.println("OLED: every pixel on for 2 s (display on 0xAF, all on 0xA5)");
  panel.startWrite();
  panel.writeCommand(0xAF);
  panel.writeCommand(0xA5);
  panel.endWrite();
  for (const uint32_t t0 = millis(); millis() - t0 < 2000;) {
    eyes::update(millis());
    delay(1);
  }
  panel.startWrite();
  panel.writeCommand(0xA4);
  panel.endWrite();
  Serial.println("OLED test for 5 s: a border, \"CARL-42\" and a moving bar (press any letter to stop)");
  const uint32_t start = millis();
  uint32_t frames = 0;
  while (millis() - start < 5000 && !stop()) {
    const uint32_t now = millis();
    panel.startWrite();
    panel.fillScreen(TFT_BLACK);
    panel.drawRect(0, 0, 128, 64, TFT_WHITE);
    panel.setTextColor(TFT_WHITE);
    panel.setTextSize(2);
    panel.setCursor(22, 10);
    panel.print("CARL-42");
    panel.setTextSize(1);
    panel.setCursor(22, 32);
    panel.printf("test %lu s", static_cast<unsigned long>((now - start) / 1000));
    const int x = 4 + static_cast<int>(((now - start) / 20) % 100);
    panel.fillRect(x, 48, 20, 8, TFT_WHITE);
    panel.endWrite();
    panel.display();  // a mono OLED draws into a RAM copy; this sends it to the panel
    frames++;
    eyes::update(now);  // the eyes keep animating, to show the shared bus copes
    delay(1);
  }
  Serial.printf("OLED test done: %lu frames. Did both eyes stay clean?\n",
                static_cast<unsigned long>(frames));
  rest();  // dark again; the chest redraws whatever it shows next (chestui::redraw)
}

}  // namespace oled
