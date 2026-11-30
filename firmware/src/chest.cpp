#include "chest.h"

#include <Arduino.h>

#include "oled.h"

namespace {

chest::Board board;
chest::RedrawGate gate;

}  // namespace

namespace chestui {

void apply(const chest::State& s) { board.apply(s, millis()); }

void clear() { board.clear(); }

void redraw() { gate.reset(); }

void update(uint32_t now) {
  if (!oled::ready()) return;
  const chest::View v = board.view(now);
  if (!gate.due(v, now)) return;
  oled::draw(v);
  gate.drawn(v, now);
}

}  // namespace chestui
