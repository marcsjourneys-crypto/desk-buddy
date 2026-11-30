#pragma once

#include <stdint.h>

#include "chest_view.h"

// The timers on the chest display: the newest `chest` message, counted down locally, drawn
// from the main loop only (never from the WebSocket callback).
namespace chestui {

// A `chest` message arrived (from net.cpp's callback: only stores it).
void apply(const chest::State& s);

// The link went: dark.
void clear();

// The panel was used for something else (the `oled` test): draw the next view whatever it is.
void redraw();

// From loop(): draws when the view changed, at most every chest::kMinRedrawMs.
void update(uint32_t now);

}  // namespace chestui
