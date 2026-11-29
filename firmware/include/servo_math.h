#pragma once
// Hobby-servo maths (MG90S): angle -> pulse -> LEDC duty, and eased moves. Pure logic.
#include <math.h>
#include <stdint.h>

#include "ease.h"

namespace servo {

constexpr uint32_t kFreqHz = 50;
constexpr uint8_t kBits = 14;
constexpr uint32_t kPeriodUs = 1000000 / kFreqHz;  // 20 ms

// Clamps to +-limit. A limit that isn't positive (or is NaN) counts as 0, and a NaN angle
// becomes 0, so nothing NaN reaches the float-to-int casts below.
inline float clampAngle(float deg, float limit) {
  if (!(limit > 0)) limit = 0;
  if (deg != deg) return 0;
  return deg > limit ? limit : (deg < -limit ? -limit : deg);
}

// -90..+90 degrees -> 500..2500 us (centre 1500).
inline uint32_t angleToPulseUs(float deg) {
  deg = clampAngle(deg, 90);
  return static_cast<uint32_t>(1500 + deg * 1000.0f / 90.0f + 0.5f);
}

inline uint32_t pulseToDuty(uint32_t us) { return us * ((1u << kBits) - 1) / kPeriodUs; }

// An eased move at a capped speed.
struct Motion {
  float from = 0;
  float to = 0;
  uint32_t start = 0;
  uint32_t duration = 0;

  void moveTo(float current, float target, uint32_t now, float degPerSec) {
    from = current;
    to = target;
    start = now;
    // A zero or negative speed means "go now" rather than dividing by it.
    duration = degPerSec > 0
                   ? static_cast<uint32_t>(fabsf(target - current) / degPerSec * 1000.0f + 0.5f)
                   : 0;
  }
  float at(uint32_t now) const {
    return ease::lerp(from, to, ease::inOutCubic(ease::progress(now, start, duration)));
  }
  bool done(uint32_t now) const { return static_cast<uint32_t>(now - start) >= duration; }
};

// Keep driving briefly after arriving, then stop the pulses (no jitter, no buzz).
constexpr uint32_t kSettleMs = 200;

// One servo's non-blocking state machine, without the hardware: the caller writes the duty
// update() hands back (0 = no pulses). The real position is unknown at power-on, so the
// first move starts from "centre" (0).
struct Axis {
  float angle = 0;  // where the last update left it
  Motion motion;
  bool driving = false;
  bool arrived = false;
  uint32_t arrivedAt = 0;
  bool resting = false;  // a stop() whose duty 0 isn't written yet

  // An eased move to `target` (clamped to +-limit) at `degPerSec` at most (0 or less: at
  // once). A target or speed that isn't finite changes nothing.
  void moveTo(float target, float limit, uint32_t now, float degPerSec) {
    if (!isfinite(target) || !isfinite(degPerSec)) return;
    motion.moveTo(angle, clampAngle(target, limit), now, degPerSec);
    arrived = false;
    driving = true;
    resting = false;
  }

  // At once, then the settle (for boot, where the real position is unknown). A target that
  // isn't finite changes nothing.
  void jumpTo(float target, float limit, uint32_t now) { moveTo(target, limit, now, 0); }

  // Stop where it is: the next update writes duty 0. Stopping at rest writes nothing.
  void stop() {
    if (!driving) return;
    driving = false;
    resting = true;
  }

  // Mid-move (the settle after arriving doesn't count).
  bool moving(uint32_t now) const { return driving && !motion.done(now); }

  // True when `*duty` must be written now; 0 means rest.
  bool update(uint32_t now, uint32_t* duty) {
    if (resting) {
      resting = false;
      *duty = 0;
      return true;
    }
    if (!driving) return false;
    angle = motion.at(now);
    if (motion.done(now)) {
      if (!arrived) {
        arrived = true;
        arrivedAt = now;
      } else if (static_cast<uint32_t>(now - arrivedAt) >= kSettleMs) {
        driving = false;
        *duty = 0;
        return true;
      }
    }
    *duty = pulseToDuty(angleToPulseUs(angle));
    return true;
  }
};

}  // namespace servo
