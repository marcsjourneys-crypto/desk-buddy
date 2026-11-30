#pragma once

#include "chest_view.h"

// The chest display: a 2.42" 128x64 OLED (SSD1309, driven as an SSD1306) on the eyes'
// shared SPI2 bus, with its own chip select and reset. It shows the timers (src/chest.cpp).
namespace oled {

// Holds the chip select high (deselected) so the OLED ignores the eyes' traffic. Call
// early in setup(), before the eyes start.
void quiet();

// Starts the panel and leaves it dark (asleep). True if LovyanGFX accepted it (there is no
// read-back, so a missing or miswired panel still "starts": look at it).
bool begin();

// begin() succeeded; draw() does nothing otherwise.
bool ready();

// Draws one view: off puts the panel to sleep; otherwise contrast (dim), invert, then the
// small line, the title, the big time and the bar or the round dots, sent with display().
void draw(const chest::View& v);

// `oled`: a 5 s test pattern (border, text, a moving bar) while the eyes keep animating.
// Stops early if `stop()` returns true. Leaves the panel dark.
void test(bool (*stop)());

}  // namespace oled
