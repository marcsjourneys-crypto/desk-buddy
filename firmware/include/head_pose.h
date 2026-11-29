#pragma once
// The head's pose (the pan and tilt servos) as the server sends it in pose and sleep_pose
// (docs/protocol.md), its NVS blob, and the rule that holds a pose while the mic streams.
// Pure logic: no servos here (that's src/servos.cpp).
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#include "eye_model.h"  // eye::Range

namespace head {

// Degrees and degrees per second. The defaults are the built-in asleep droop.
struct Pose {
  float pan = 0;
  float tilt = -15;
  float speed = 90;
};

// The server's expressions.HEAD_RANGES, field for field (server/tests/test_head_ranges.py
// reads the kRanges line below, so keep it on one line).
struct Ranges {
  eye::Range pan, tilt, speed;
};
constexpr Ranges kRanges = {{-60, 60}, {-20, 20}, {20, 180}};  // pan, tilt, speed: expressions.HEAD_RANGES

inline bool inRange(const Pose& p) {
  return kRanges.pan.has(p.pan) && kRanges.tilt.has(p.tilt) && kRanges.speed.has(p.speed);
}

// A pose as bytes, for NVS: a version byte, then pan, tilt and speed (little-endian floats,
// as the chip keeps them).
constexpr uint8_t kPoseBlobVersion = 1;
constexpr size_t kPoseBlobSize = 13;

inline void packPose(const Pose& p, uint8_t* out) {
  const float f[3] = {p.pan, p.tilt, p.speed};
  out[0] = kPoseBlobVersion;
  memcpy(out + 1, f, sizeof(f));
}

// False (and `out` untouched) unless the bytes are a whole, current-version, in-range pose.
inline bool unpackPose(const uint8_t* in, size_t len, Pose* out) {
  if (len != kPoseBlobSize || in[0] != kPoseBlobVersion) return false;
  float f[3];
  memcpy(f, in + 1, sizeof(f));
  Pose p;
  p.pan = f[0];
  p.tilt = f[1];
  p.speed = f[2];
  if (!inRange(p)) return false;
  *out = p;
  return true;
}

// The head never moves while the mic streams. Hold keeps the newest pose that came while
// it did, and says when to apply it: once the mic stops, if a pose came or a move was cut
// off meanwhile. A move that had finished isn't made again.
struct Hold {
  bool has = false;  // a pose has been offered (target is set)
  Pose target;

  // A pose from the server: stored, and true if the servos may move to it now.
  bool offer(const Pose& p) {
    target = p;
    has = true;
    if (busy) {
      pending = true;
      return false;
    }
    return true;
  }

  // The mic's state changed (or didn't). `moving` is whether the servos were mid-move when
  // it started. True when `target` should be applied now.
  bool mic(bool nowBusy, bool moving) {
    if (nowBusy == busy) return false;
    busy = nowBusy;
    if (busy) {
      if (moving) pending = true;
      return false;
    }
    const bool apply = pending && has;
    pending = false;
    return apply;
  }

 private:
  bool busy = false;
  bool pending = false;  // a pose came, or a move was cut off, while busy
};

}  // namespace head
