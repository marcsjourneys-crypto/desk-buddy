#pragma once
// The chest display's timers as the server sends them in chest (docs/protocol.md), the
// local countdown between messages, and the choice of what to draw. Pure logic: no OLED
// here (that's src/oled.cpp).
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

namespace chest {

// The server's timers.CHEST_LIMITS, field for field (server/tests/test_chest_limits.py
// reads the kLimits line below, so keep it on one line).
struct Limits {
  uint32_t maxLeft;
  uint32_t label;
  uint32_t roundsMin, roundsMax;
};
constexpr Limits kLimits = {86400, 20, 2, 8};  // max left, label, rounds min/max: timers.CHEST_LIMITS

constexpr uint32_t kFlashMs = 5000;        // a flash lasts this long
constexpr uint32_t kFlashToggleMs = 250;   // the panel inverts this often while flashing
constexpr uint32_t kBlinkMs = 1000;        // a paused time blinks once a second...
constexpr uint32_t kBlinkOffMs = 400;      // ...hidden for the last 400 ms of it
constexpr uint32_t kDimAfterMs = 120000;   // no change to what's shown for this long: dim
constexpr uint32_t kMinRedrawMs = 33;      // at most about 30 redraws a second
constexpr int8_t kBarMaxPx = 124;          // the timer's bar at full length

enum class Phase { Work, Short, Long };
enum class Flash { None, Timer, Pomodoro };

struct Timer {
  bool on = false;
  uint32_t left = 0, length = 0;  // whole seconds
  char label[21] = {0};           // "" for none
};

struct Pomo {
  bool on = false;
  uint32_t left = 0;  // whole seconds
  Phase phase = Phase::Work;
  uint8_t round = 1, rounds = 4;
  bool paused = false;
};

struct State {
  Timer timer;
  Pomo pomo;
  Flash flash = Flash::None;
};

// ASCII letters, digits and spaces, at most kLimits.label of them (empty is fine).
inline bool labelOk(const char* s) {
  if (s == nullptr) return false;
  size_t n = 0;
  for (; s[n]; n++) {
    const char c = s[n];
    const bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
                    c == ' ';
    if (!ok || n >= kLimits.label) return false;
  }
  return true;
}

// "0:05", "14:59", "1:29:59". Returns the length, or 0 (and "" if cap > 0) if it doesn't
// fit in `cap` (NUL included).
inline size_t formatClock(uint32_t secs, char* out, size_t cap) {
  if (cap == 0) return 0;
  const uint32_t h = secs / 3600, m = secs / 60 % 60, s = secs % 60;
  char buf[24];
  const int n = h ? snprintf(buf, sizeof(buf), "%lu:%02lu:%02lu", (unsigned long)h,
                             (unsigned long)m, (unsigned long)s)
                  : snprintf(buf, sizeof(buf), "%lu:%02lu", (unsigned long)(secs / 60),
                             (unsigned long)s);
  if (n <= 0 || static_cast<size_t>(n) >= cap) {
    out[0] = '\0';
    return 0;
  }
  memcpy(out, buf, static_cast<size_t>(n) + 1);
  return static_cast<size_t>(n);
}

// The seconds left at `now`, given `left` at `since` (both millis()): floored at 0, and
// right across the millis() wrap.
inline uint32_t leftAt(uint32_t left, uint32_t since, uint32_t now) {
  const uint32_t gone = (now - since) / 1000;
  return gone >= left ? 0 : left - gone;
}

// What's drawn. Equal views need no redraw.
struct View {
  bool off = true;
  char big[10] = {0};
  char title[24] = {0};
  char small[32] = {0};
  int8_t barPx = -1;  // the timer's bar, 0..kBarMaxPx; -1 for none
  uint8_t dots = 0, dotsFilled = 0;  // the pomodoro's rounds
  bool bigHidden = false;  // the paused blink
  bool invert = false;     // the flash
  bool dim = false;

  bool operator==(const View& o) const {
    return off == o.off && !strcmp(big, o.big) && !strcmp(title, o.title) &&
           !strcmp(small, o.small) && barPx == o.barPx && dots == o.dots &&
           dotsFilled == o.dotsFilled && bigHidden == o.bigHidden && invert == o.invert &&
           dim == o.dim;
  }
  bool operator!=(const View& o) const { return !(*this == o); }
};

inline const char* phaseName(Phase p) {
  return p == Phase::Work ? "WORK" : p == Phase::Short ? "BREAK" : "LONG BREAK";
}

// The newest chest state, counted down locally, and what to show at a given time.
struct Board {
  // A chest message arrived at `now`.
  void apply(const State& s, uint32_t now) {
    if (flash != Flash::None && now - flashStart >= kFlashMs) flash = Flash::None;  // over
    if (!has || shownChanged(st, s)) changedAt = now;
    // A flash for a part that isn't there has nothing to show: it's no flash.
    const bool flashes = s.flash == Flash::Timer || (s.flash == Flash::Pomodoro && s.pomo.on);
    if (flashes) {
      flash = s.flash;
      flashStart = now;
      changedAt = now;
    }
    st = s;
    since = now;
    has = true;
  }

  // The link went: off (the server owns the timers).
  void clear() {
    st = State();
    has = false;
    flash = Flash::None;
  }

  View view(uint32_t now) const {
    View v;
    const bool flashing = flash != Flash::None && now - flashStart < kFlashMs;
    if (!has || (!st.timer.on && !st.pomo.on && !flashing)) return v;
    v.off = false;
    const uint32_t tLeft = leftAt(st.timer.left, since, now);
    const uint32_t pLeft = st.pomo.paused ? st.pomo.left : leftAt(st.pomo.left, since, now);

    if (flashing && flash == Flash::Timer) {
      formatClock(0, v.big, sizeof(v.big));
      strcpy(v.title, "TIME'S UP");
      v.barPx = 0;
      if (st.pomo.on) pomoSmall(v, pLeft);
    } else {
      // The pomodoro is big if it's the only one, or the sooner one (running beats paused);
      // a pomodoro flash shows its new phase big.
      bool pomoBig;
      if (!st.timer.on) {
        pomoBig = true;
      } else if (!st.pomo.on) {
        pomoBig = false;
      } else if (flashing && flash == Flash::Pomodoro) {
        pomoBig = true;
      } else if (st.pomo.paused) {
        pomoBig = false;
      } else {
        pomoBig = pLeft < tLeft;
      }
      if (pomoBig && st.pomo.on) {
        formatClock(pLeft, v.big, sizeof(v.big));
        if (st.pomo.paused) {
          strcpy(v.title, "PAUSED");
          v.bigHidden = (now - since) % kBlinkMs >= kBlinkMs - kBlinkOffMs;
        } else if (st.pomo.phase == Phase::Work) {
          snprintf(v.title, sizeof(v.title), "WORK %u/%u", static_cast<unsigned>(st.pomo.round),
                   static_cast<unsigned>(st.pomo.rounds));
        } else {
          strcpy(v.title, phaseName(st.pomo.phase));
        }
        v.dots = st.pomo.rounds;
        v.dotsFilled = st.pomo.round;
        if (st.timer.on) timerSmall(v, tLeft);
      } else if (st.timer.on) {
        formatClock(tLeft, v.big, sizeof(v.big));
        strcpy(v.title, st.timer.label[0] ? st.timer.label : "TIMER");
        v.barPx = barPx(tLeft, st.timer.length);
        if (st.pomo.on) pomoSmall(v, pLeft);
      }
    }
    if (flashing) {
      v.invert = (now - flashStart) / kFlashToggleMs % 2 == 0;
    } else {
      v.dim = now - changedAt >= kDimAfterMs;
    }
    return v;
  }

 private:
  State st;
  bool has = false;
  uint32_t since = 0, changedAt = 0, flashStart = 0;
  Flash flash = Flash::None;  // the newest flash; over once kFlashMs have passed

  // The bar's width for `left` of `length`: clamped in 32 bits before the cast, so a bad
  // left > length gives a full bar, never a wrapped one; no length gives an empty bar.
  static int8_t barPx(uint32_t left, uint32_t length) {
    if (length == 0) return 0;
    const uint64_t px = static_cast<uint64_t>(kBarMaxPx) * left / length;
    return static_cast<int8_t>(px > static_cast<uint64_t>(kBarMaxPx) ? kBarMaxPx : px);
  }

  // Anything shown but the seconds (judgement call 15).
  static bool shownChanged(const State& a, const State& b) {
    if (a.timer.on != b.timer.on || a.pomo.on != b.pomo.on) return true;
    if (a.timer.on && (a.timer.length != b.timer.length || strcmp(a.timer.label, b.timer.label))) {
      return true;
    }
    return a.pomo.on && (a.pomo.phase != b.pomo.phase || a.pomo.round != b.pomo.round ||
                         a.pomo.rounds != b.pomo.rounds || a.pomo.paused != b.pomo.paused);
  }

  void timerSmall(View& v, uint32_t left) const {
    char t[10];
    formatClock(left, t, sizeof(t));
    snprintf(v.small, sizeof(v.small), "%s %s", st.timer.label[0] ? st.timer.label : "TIMER", t);
  }

  void pomoSmall(View& v, uint32_t left) const {
    char t[10];
    formatClock(left, t, sizeof(t));
    snprintf(v.small, sizeof(v.small), "%s %s",
             st.pomo.paused ? "PAUSED" : phaseName(st.pomo.phase), t);
  }
};

// When to redraw: only when the view changed since it was last drawn, and at most every
// kMinRedrawMs. The panel starts off (asleep), so an off view is due only after a reset().
struct RedrawGate {
  bool due(const View& v, uint32_t now) const {
    if (known && v == last) return false;
    return !ever || now - drawnAt >= kMinRedrawMs;
  }
  void drawn(const View& v, uint32_t now) {
    last = v;
    drawnAt = now;
    known = true;
    ever = true;
  }
  // The panel was used for something else (the `oled` test): draw the next view whatever it is.
  void reset() { known = false; }

 private:
  View last;  // off
  uint32_t drawnAt = 0;
  bool known = true;  // `last` is what the panel shows
  bool ever = false;  // drawn at least once (the rate limit counts from then)
};

}  // namespace chest
