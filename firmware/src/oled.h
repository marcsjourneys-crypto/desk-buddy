#pragma once

// The chest display: a 2.42" 128x64 OLED (SSD1309, driven as an SSD1306) on the eyes'
// shared SPI2 bus, with its own chip select and reset. Bring-up only for now.
namespace oled {

// Holds the chip select high (deselected) so the OLED ignores the eyes' traffic. Call
// early in setup(), before the eyes start.
void quiet();

// Starts the panel. True if LovyanGFX accepted it (there is no read-back, so a missing or
// miswired panel still "starts": look at it).
bool begin();

// `oled`: a 5 s test pattern (border, text, a moving bar) while the eyes keep animating.
// Stops early if `stop()` returns true.
void test(bool (*stop)());

}  // namespace oled
