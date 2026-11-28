#pragma once
// One eye as a few numbers, so looks can blend smoothly and M9's browser editor can store
// them. Pure logic: no drawing here (that's src/eyes.cpp).
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#include "ease.h"

namespace eye {

// Each lid is a half-ellipse from the left corner to the right corner:
// -1 = bulges fully up, 0 = flat, +1 = bulges fully down.
// upper -1 / lower +1 is an open ring; equal values draw one curve (happy arc, sleepy
// curve, closed line).
struct Params {
  float upper = -1;
  float lower = 1;
  float radius = 70;     // px
  float thickness = 14;  // stroke width, px
  float gaze_x = 0;      // px offset from the centre
  float gaze_y = 0;
  // Rotates both lids about the eye's centre, in radians; positive droops the outer
  // corner. The drawing mirrors it for the second eye.
  float tilt = 0;
  // Crescent looks (docs/looking.png). fill: 0 = outline ring, 1 = solid disc. cut: radius
  // of a black disc cut out of the eye, as a fraction of radius (0 = none); cut_x/cut_y:
  // where that disc sits, as fractions of radius from the eye's centre. Not mirrored.
  float fill = 0;
  float cut = 0;
  float cut_x = 0;
  float cut_y = 0;
  // The colour, 0-255 per channel (#2EE6E6 by default), so a look's colour blends with its
  // shape. rgb565() turns it into the panel's colour.
  float r = 0x2E;
  float g = 0xE6;
  float b = 0xE6;
};

inline Params lerp(const Params& a, const Params& b, float t) {
  Params p;
  p.upper = ease::lerp(a.upper, b.upper, t);
  p.lower = ease::lerp(a.lower, b.lower, t);
  p.radius = ease::lerp(a.radius, b.radius, t);
  p.thickness = ease::lerp(a.thickness, b.thickness, t);
  p.gaze_x = ease::lerp(a.gaze_x, b.gaze_x, t);
  p.gaze_y = ease::lerp(a.gaze_y, b.gaze_y, t);
  p.tilt = ease::lerp(a.tilt, b.tilt, t);
  p.fill = ease::lerp(a.fill, b.fill, t);
  p.cut = ease::lerp(a.cut, b.cut, t);
  p.cut_x = ease::lerp(a.cut_x, b.cut_x, t);
  p.cut_y = ease::lerp(a.cut_y, b.cut_y, t);
  p.r = ease::lerp(a.r, b.r, t);
  p.g = ease::lerp(a.g, b.g, t);
  p.b = ease::lerp(a.b, b.b, t);
  return p;
}

// Close enough that redrawing would look the same.
inline bool same(const Params& a, const Params& b) {
  auto near = [](float x, float y) { return fabsf(x - y) < 0.01f; };
  return near(a.upper, b.upper) && near(a.lower, b.lower) && near(a.radius, b.radius) &&
         near(a.thickness, b.thickness) && near(a.gaze_x, b.gaze_x) &&
         near(a.gaze_y, b.gaze_y) && near(a.tilt, b.tilt) && near(a.fill, b.fill) &&
         near(a.cut, b.cut) && near(a.cut_x, b.cut_x) && near(a.cut_y, b.cut_y) &&
         near(a.r, b.r) && near(a.g, b.g) && near(a.b, b.b);
}

// The panel's 16-bit colour (RGB565, as LovyanGFX's color565()); the default is 0x2F3C.
inline uint16_t rgb565(const Params& p) {
  auto ch = [](float v) -> uint32_t {
    if (!(v >= 0)) return 0;  // NaN too
    if (v >= 255) return 255;
    return static_cast<uint32_t>(lroundf(v));
  };
  return static_cast<uint16_t>(((ch(p.r) >> 3) << 11) | ((ch(p.g) >> 2) << 5) | (ch(p.b) >> 3));
}

inline void setColor(Params& p, uint8_t r, uint8_t g, uint8_t b) {
  p.r = r;
  p.g = g;
  p.b = b;
}

// The lids are drawn into a 200 px sprite (src/eyes.cpp), as kLidSegments straight pieces.
constexpr float kSpriteCenter = 100;
constexpr int kLidSegments = 16;

// Point i (0 = the left corner, kLidSegments = the right) of one lid: a half-ellipse that
// bulges by `bulge` (the lid's upper or lower), turned by p.tilt about the eye's centre
// (anticlockwise on screen for a positive tilt, so the left corner goes down). For an eye
// that has already been fitted into the sprite; src/eyes.cpp drawLid joins the points.
inline void lidPoint(const Params& p, float bulge, int i, float* x, float* y) {
  constexpr double kPi = 3.1415926535897932384626433832795;  // Arduino's PI
  const float cx = kSpriteCenter + p.gaze_x;
  const float cy = kSpriteCenter + p.gaze_y;
  const float c = cosf(p.tilt);
  const float sn = sinf(p.tilt);
  const float th = kPi * (1 - static_cast<float>(i) / kLidSegments);  // left corner -> right
  const float dx = p.radius * cosf(th);
  const float dy = bulge * p.radius * sinf(th);  // screen y grows downwards
  *x = cx + dx * c + dy * sn;
  *y = cy - dx * sn + dy * c;
}

// --- Looks from the server (docs/protocol.md, Looks) ---

enum LookKind : uint8_t { kShape = 0, kThinking, kSurprised, kExcited, kLookKinds };

// The three animations' settings: size scales them, speed divides their periods, and
// detail is the thinking gap (rad), the surprised ray length (px) or the excited pinch.
struct Anim {
  float size = 1;
  float speed = 1;
  float detail = 0;
};

// Each animation's detail as the firmware has always drawn it.
constexpr float kThinkingDetail = 0.55f;
constexpr float kSurprisedDetail = 14;
constexpr float kExcitedDetail = 2.2f;

inline Anim defaultAnim(uint8_t kind) {
  Anim a;
  a.detail = kind == kThinking ? kThinkingDetail
             : kind == kSurprised ? kSurprisedDetail
                                  : kExcitedDetail;
  return a;
}

// A shape (left, right unless it mirrors left, ms, blinks) or an animation (anim). The
// look's colour is in left's (and right's) r, g, b.
struct Look {
  uint8_t kind = kShape;
  Params left, right;
  bool hasRight = false;  // false: the right eye is left with its tilt negated
  Anim anim;
  uint16_t ms = 250;
  bool blinks = true;
};

// The right eye of a shape: as given, or left mirrored (only the tilt turns the other way,
// so both eyes still look, and their crescents open, the same way).
inline Params rightOf(const Look& l) {
  if (l.hasRight) return l.right;
  Params p = l.left;
  p.tilt = -p.tilt;
  return p;
}

struct Range {
  float lo, hi;
  bool has(float v) const { return isfinite(v) && v >= lo && v <= hi; }
};

// The server's expressions.RANGES, field for field.
struct Ranges {
  Range lid, radius, thickness, gaze, tilt, unit, cutPos, ms, size, speed;
  Range thinking, surprised, excited;  // detail, per animation
};
constexpr Ranges kRanges = {
    {-1, 1},        // upper, lower
    {20, 90},       // radius
    {2, 30},        // thickness
    {-60, 60},      // gaze_x, gaze_y
    {-0.8f, 0.8f},  // tilt
    {0, 1},         // fill, cut
    {-1, 1},        // cut_x, cut_y
    {0, 2000},      // ms (a whole number)
    {0.5f, 1.25f},  // anim.size
    {0.25f, 3},     // anim.speed
    {0.2f, 1.2f},   // thinking detail: the outer gap, rad (the inner is detail * 0.7/0.55)
    {4, 30},        // surprised detail: ray length, px
    {1.2f, 3.5f},   // excited detail: pinch
};

inline bool inRange(const Params& p) {
  const Ranges& k = kRanges;
  const Range colour{0, 255};
  return k.lid.has(p.upper) && k.lid.has(p.lower) && k.radius.has(p.radius) &&
         k.thickness.has(p.thickness) && k.gaze.has(p.gaze_x) && k.gaze.has(p.gaze_y) &&
         k.tilt.has(p.tilt) && k.unit.has(p.fill) && k.unit.has(p.cut) &&
         k.cutPos.has(p.cut_x) && k.cutPos.has(p.cut_y) && colour.has(p.r) &&
         colour.has(p.g) && colour.has(p.b);
}

inline bool inRange(const Look& l) {
  const Ranges& k = kRanges;
  if (l.kind == kShape) {
    return k.ms.has(l.ms) && inRange(l.left) && (!l.hasRight || inRange(l.right));
  }
  const Range* detail = l.kind == kThinking    ? &k.thinking
                        : l.kind == kSurprised ? &k.surprised
                        : l.kind == kExcited   ? &k.excited
                                               : nullptr;
  return detail != nullptr && k.size.has(l.anim.size) && k.speed.has(l.anim.speed) &&
         detail->has(l.anim.detail) && inRange(l.left);  // left holds the colour
}

// A look as bytes, for NVS: a version byte, kind, blinks, hasRight, ms, the colour, then
// both eyes' 11 numbers and the animation's 3 (little-endian floats, as the chip keeps them).
constexpr uint8_t kLookBlobVersion = 1;
constexpr size_t kLookFloats = 11 * 2 + 3;
constexpr size_t kLookBlobSize = 9 + kLookFloats * 4;

inline void packLook(const Look& l, uint8_t* out) {
  const Params right = l.hasRight ? l.right : Params{};
  const float f[kLookFloats] = {
      l.left.upper, l.left.lower, l.left.radius, l.left.thickness, l.left.gaze_x,
      l.left.gaze_y, l.left.tilt, l.left.fill, l.left.cut, l.left.cut_x, l.left.cut_y,
      right.upper, right.lower, right.radius, right.thickness, right.gaze_x,
      right.gaze_y, right.tilt, right.fill, right.cut, right.cut_x, right.cut_y,
      l.anim.size, l.anim.speed, l.anim.detail};
  auto ch = [](float v) -> uint8_t {
    return v >= 255 ? 255 : v >= 0 ? static_cast<uint8_t>(lroundf(v)) : 0;
  };
  out[0] = kLookBlobVersion;
  out[1] = l.kind;
  out[2] = l.blinks ? 1 : 0;
  out[3] = l.hasRight ? 1 : 0;
  out[4] = static_cast<uint8_t>(l.ms & 0xFF);
  out[5] = static_cast<uint8_t>(l.ms >> 8);
  out[6] = ch(l.left.r);
  out[7] = ch(l.left.g);
  out[8] = ch(l.left.b);
  memcpy(out + 9, f, sizeof(f));
}

// False (and `out` untouched) unless the bytes are a whole, current-version, in-range look.
inline bool unpackLook(const uint8_t* in, size_t len, Look* out) {
  if (len != kLookBlobSize || in[0] != kLookBlobVersion || in[1] >= kLookKinds ||
      in[2] > 1 || in[3] > 1) {
    return false;
  }
  float f[kLookFloats];
  memcpy(f, in + 9, sizeof(f));
  Look l;
  l.kind = in[1];
  l.blinks = in[2] == 1;
  l.hasRight = in[3] == 1;
  l.ms = static_cast<uint16_t>(in[4] | (in[5] << 8));
  Params* sides[2] = {&l.left, &l.right};
  for (int e = 0; e < 2; e++) {
    Params& p = *sides[e];
    const float* v = f + 11 * e;
    p.upper = v[0];
    p.lower = v[1];
    p.radius = v[2];
    p.thickness = v[3];
    p.gaze_x = v[4];
    p.gaze_y = v[5];
    p.tilt = v[6];
    p.fill = v[7];
    p.cut = v[8];
    p.cut_x = v[9];
    p.cut_y = v[10];
    setColor(p, in[6], in[7], in[8]);
  }
  if (!l.hasRight) {
    l.right = Params{};
    setColor(l.right, in[6], in[7], in[8]);
  }
  l.anim.size = f[22];
  l.anim.speed = f[23];
  l.anim.detail = f[24];
  if (!inRange(l)) return false;
  *out = l;
  return true;
}

// The thinking look drifts its gaze left and right by this much (px), once per period.
constexpr float kThinkingDrift = 14;
constexpr uint32_t kThinkingPeriodMs = 3000;

// The same eye with both lids shut into a gentle downward curve (the bottom of a blink).
inline Params closedLike(Params p) {
  p.upper = 0.3f;
  p.lower = 0.3f;
  p.fill = 0;  // a crescent blinks shut like a ring
  p.cut = 0;
  return p;
}

namespace presets {
inline Params idle() { return Params{}; }
inline Params happy() {
  Params p;
  p.upper = -0.6f;
  p.lower = -0.6f;
  p.gaze_y = 20;  // the arc sits above the centre; nudge it down
  return p;
}
inline Params sleep() {
  Params p;
  p.upper = 0.35f;
  p.lower = 0.35f;
  return p;
}
inline Params surprised() {
  Params p;
  p.radius = 84;
  p.thickness = 12;
  return p;
}
// Slightly smaller eyes so the gaze has room to move inside the 200 px sprite.
inline Params look(float x, float y) {
  Params p;
  p.radius = 62;
  p.gaze_x = x;
  p.gaze_y = y;
  return p;
}
// A filled crescent looking toward (x, y) px (docs/looking.png): a solid disc with a black
// disc cut out at (cut_x, cut_y) radii from its centre.
inline Params crescent(float x, float y, float cut_x, float cut_y) {
  Params p = look(x, y);
  p.fill = 1;
  p.cut = 0.85f;
  p.cut_x = cut_x;
  p.cut_y = cut_y;
  return p;
}
// Crescents lean toward the gaze with the hollow facing the middle (left/right), or sit
// high/low with the hollow facing up (up/down), as in docs/looking.png.
inline Params lookLeft() { return crescent(-28, 0, 0.45f, -0.1f); }
inline Params lookRight() { return crescent(28, 0, -0.45f, -0.1f); }
inline Params lookUp() { return crescent(0, -28, 0, -0.45f); }
inline Params lookDown() { return crescent(0, 28, 0, -0.45f); }
// Small rings: the start of "look around" (docs/look around.png).
inline Params small() {
  Params p;
  p.radius = 38;
  p.thickness = 12;
  return p;
}
inline Params closedLine() {
  Params p;
  p.upper = 0.08f;
  p.lower = 0.08f;
  return p;
}
inline Params skeptical() {  // flattened top lid
  Params p;
  p.upper = -0.15f;
  p.lower = 0.85f;
  p.gaze_y = -10;
  return p;
}
inline Params sad() {  // a narrowed eye with drooping outer corners
  Params p;
  p.upper = -0.55f;
  p.lower = 0.55f;
  p.tilt = 0.35f;
  p.gaze_y = 12;
  return p;
}
inline Params listening() { return surprised(); }  // wide and attentive
// Looking up; src/eyes.cpp adds the slow left-right drift (kThinkingDrift).
inline Params thinking() { return look(0, -24); }
}  // namespace presets

// Blends from whatever is showing to a target over `duration` ms, eased.
class Tween {
 public:
  void set(const Params& p) {
    from_ = to_ = p;
    duration_ = 0;
  }
  void to(const Params& target, uint32_t now, uint32_t duration) {
    from_ = at(now);
    to_ = target;
    start_ = now;
    duration_ = duration;
  }
  Params at(uint32_t now) const {
    return lerp(from_, to_, ease::inOutCubic(ease::progress(now, start_, duration_)));
  }
  bool moving(uint32_t now) const {
    return duration_ > 0 && static_cast<uint32_t>(now - start_) < duration_;
  }
  // Once the blend is over, hold the target for good. Without this, the last transition
  // would replay when millis() comes round again (~49.7 days later).
  void settle(uint32_t now) {
    if (duration_ > 0 && static_cast<uint32_t>(now - start_) >= duration_) {
      from_ = to_;
      duration_ = 0;
    }
  }

 private:
  Params from_, to_;
  uint32_t start_ = 0;
  uint32_t duration_ = 0;
};

// One blink at a time: amount() is 0 when open and rises to 1 (closed) and back over kMs.
class Blinker {
 public:
  static constexpr uint32_t kMs = 180;

  void schedule(uint32_t now, uint32_t delay) {
    next_ = now + delay;
    armed_ = true;
  }
  void blinkNow(uint32_t now) {
    next_ = now;
    armed_ = true;
  }

  float amount(uint32_t now) const {
    if (!armed_) return 0;
    const int32_t dt = static_cast<int32_t>(now - next_);
    if (dt < 0 || dt >= static_cast<int32_t>(kMs)) return 0;
    const float t = static_cast<float>(dt) / kMs;
    return t < 0.5f ? ease::inOutCubic(t * 2) : ease::inOutCubic((1 - t) * 2);
  }
  // True once the current blink is over (time to schedule the next one).
  bool finished(uint32_t now) const {
    if (!armed_) return true;
    return static_cast<int32_t>(now - next_) >= static_cast<int32_t>(kMs);
  }

 private:
  uint32_t next_ = 0;
  bool armed_ = false;  // no blink until schedule() or blinkNow()
};

}  // namespace eye
