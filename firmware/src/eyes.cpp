#include "eyes.h"

#include <Arduino.h>
#define LGFX_USE_V1
#include <LovyanGFX.hpp>

#include "eye_model.h"
#include "pins.h"

namespace {

constexpr uint16_t kCyan = 0x2F3C;  // RGB565 of #2EE6E6, the expression guide's cyan
constexpr uint16_t kBlack = 0x0000;
constexpr int kSize = 240;  // panel
constexpr int kCenter = kSize / 2;
// One sprite in internal RAM (80 KB) draws both eyes in turn: drawing in PSRAM was the
// bottleneck. It covers the middle of each panel; the border is cleared once.
constexpr int kSprite = 200;
constexpr int kSpriteCenter = kSprite / 2;
constexpr int kSpriteOffset = (kSize - kSprite) / 2;
// Straight pieces per lid curve (24 looks smoother: 22 fps).
constexpr int kSegments = eye::kLidSegments;
static_assert(kSpriteCenter == eye::kSpriteCenter, "eye::lidPoint draws in this sprite");
constexpr int kRotation = 0;   // 0 = arc at the pin edge; change once the head is built

// One GC9A01 on the shared SPI2 bus. Only the left panel drives the shared reset line:
// if both did, starting the right eye would reset the already-started left eye.
// Each panel has its own Bus_SPI, and both use SPI2, which is also Arduino's default SPI
// host. So never release() one panel (it would free the bus under the other), and anything
// else that uses the global `SPI` object would end up on the eye pins.
class Panel : public lgfx::LGFX_Device {
 public:
  Panel(int cs, int rst) {
    auto b = bus_.config();
    b.spi_host = SPI2_HOST;
    b.spi_mode = 0;
    b.freq_write = 80000000;
    b.freq_read = 16000000;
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
    p.pin_cs = cs;
    p.pin_rst = rst;
    p.pin_busy = -1;
    p.panel_width = kSize;
    p.panel_height = kSize;
    p.invert = true;
    p.readable = false;
    p.bus_shared = true;
    panel_.config(p);
    setPanel(&panel_);
  }

 private:
  lgfx::Panel_GC9A01 panel_;
  lgfx::Bus_SPI bus_;
};

Panel leftPanel(pins::kEyeCsLeft, pins::kEyeRst);
Panel rightPanel(pins::kEyeCsRight, -1);
Panel* panels[2] = {&leftPanel, &rightPanel};
LGFX_Sprite sprite(&leftPanel);  // shared; always pushed to an explicit panel

eye::Tween tweens[2];
eye::Params drawn[2];
eye::Blinker blinker;
bool ready = false;
bool dirty = true;  // force the next update() to redraw
bool autoBlink = true;
bool testMode = false;
bool drifting = false;  // the thinking look's slow left-right gaze
uint32_t driftStart = 0;

// A short animation: each step shows a look, then holds it for `ms`.
struct Step {
  const char* look;
  uint32_t ms;
};
// docs/look around.png: small rings, crescents left, crescents right, back to normal.
constexpr Step kLookAround[] = {
    {"small", 700}, {"left", 1100}, {"right", 1100}, {"small", 600}, {"idle", 0}};
// Animated shapes that aren't lids (docs/thinking.png, surprised.png, excited.png). They
// redraw every frame, so they live outside the Params model. Switching to or from one hides
// the jump behind a blink, and the shape grows in from the centre.
enum class Special : uint8_t { None, Thinking, Surprised, Excited };
Special special = Special::None;
Special pendingSpecial = Special::None;
bool switchPending = false;
uint32_t switchAt = 0;      // when pendingSpecial takes over (the middle of the blink)
uint32_t specialStart = 0;  // animation clock
uint32_t lastSpecialFrame = 0;
constexpr uint32_t kSpecialFrameMs = 33;  // ~30 fps is plenty for these
// The lids are capped at ~30 fps too, so the main loop (and the robot link) gets time
// between frames. Only drawing is skipped: tweens and blinks follow the clock regardless.
constexpr uint32_t kLidFrameMs = 33;
uint32_t lastLidFrame = 0;
uint32_t frameCount = 0;  // frames update() has drawn (see eyes::frames())
constexpr uint32_t kGrowMs = 250;

const Step* sequence = nullptr;
size_t sequenceLen = 0;
size_t sequenceStep = 0;
uint32_t stepAt = 0;  // when the next step starts

// The thinking drift's offset: starts at 0, so the look eases in without a jump.
float driftAt(uint32_t now) {
  if (!drifting) return 0;
  const float phase = static_cast<float>((now - driftStart) % eye::kThinkingPeriodMs) /
                      eye::kThinkingPeriodMs;
  return eye::kThinkingDrift * sinf(2 * PI * phase);
}

// The look as it should appear now, before any blink.
eye::Params current(int side, uint32_t now) {
  eye::Params p = tweens[side].at(now);
  p.gaze_x += driftAt(now);
  return p;
}

// One lid: a half-ellipse from the left corner to the right (eye::lidPoint), as thick
// anti-aliased segments.
void drawLid(LGFX_Sprite& s, const eye::Params& p, float bulge, uint16_t color) {
  const float w = p.thickness / 2;
  float px = 0, py = 0;
  for (int i = 0; i <= kSegments; i++) {
    float x, y;
    eye::lidPoint(p, bulge, i, &x, &y);
    if (i > 0) s.drawWedgeLine(px, py, x, y, w, w, color);
    px = x;
    py = y;
  }
}

// Moves the gaze back so the whole shape (stroke included) stays inside the sprite.
// A tilt adds up to radius * |sin(tilt)| above and below; it can't widen a lid past its
// radius, so the x limit needs nothing extra.
eye::Params fitInSprite(eye::Params p) {
  const float w = p.thickness / 2 + 1;
  const float t = p.radius * fabsf(sinf(p.tilt));
  const float maxX = fmaxf(0, kSpriteCenter - p.radius - w);
  p.gaze_x = fminf(fmaxf(p.gaze_x, -maxX), maxX);
  const float up = -fminf(0, fminf(p.upper, p.lower)) * p.radius + w + t;    // above cy
  const float down = fmaxf(0, fmaxf(p.upper, p.lower)) * p.radius + w + t;  // below cy
  p.gaze_y = fminf(fmaxf(p.gaze_y, up - kSpriteCenter), kSpriteCenter - down);
  return p;
}

// Drawing the lids is the slow part (~23 ms; a push is ~8 ms), so when both eyes look the
// same, the second one reuses what is already in the sprite.
eye::Params inSprite;
bool spriteValid = false;

// Draws one eye exactly as given: the tweens already hold each side's own numbers (the
// right eye's mirrored tilt included; see eye::rightOf).
void draw(int side, const eye::Params& params) {
  const eye::Params p = fitInSprite(params);
  if (!spriteValid || !eye::same(p, inSprite)) {
    const uint16_t color = eye::rgb565(p);
    sprite.fillScreen(kBlack);
    drawLid(sprite, p, p.upper, color);
    if (fabsf(p.lower - p.upper) > 0.02f) drawLid(sprite, p, p.lower, color);
    const float cx = kSpriteCenter + p.gaze_x;
    const float cy = kSpriteCenter + p.gaze_y;
    if (p.fill > 0.01f) {  // grow a solid disc inside the ring
      sprite.fillSmoothCircle(cx, cy, p.fill * p.radius, color);
    }
    if (p.cut > 0.01f) {  // carve the crescent: a black disc over ring and fill
      sprite.fillSmoothCircle(cx + p.cut_x * p.radius, cy + p.cut_y * p.radius,
                              p.cut * p.radius, kBlack);
    }
    inSprite = p;
    spriteValid = true;
  }
  sprite.pushSprite(panels[side], kSpriteOffset, kSpriteOffset);
}

void clearPanels() {
  for (auto* panel : panels) panel->fillScreen(kBlack);
}

// "L" and "R" inside a ring, so you can tell the eyes apart and see the panel edges.
// A one-off, so it draws straight on the panels (the ring is outside the sprite).
void drawTest() {
  const char* labels[2] = {"L", "R"};
  for (int i = 0; i < 2; i++) {
    Panel& s = *panels[i];
    s.fillScreen(kBlack);
    s.fillSmoothCircle(kCenter, kCenter, 118, kCyan);
    s.fillSmoothCircle(kCenter, kCenter, 112, kBlack);
    s.setTextColor(kCyan);
    s.setTextSize(8);
    s.drawString(labels[i], kCenter - s.textWidth(labels[i]) / 2, kCenter - s.fontHeight() / 2);
  }
}

bool apply(const char* name, uint32_t now);  // shows one look; defined below
void applySpecial(uint8_t kind, const eye::Anim& anim, uint16_t color, uint32_t now);
void applyShape(const eye::Params& left, const eye::Params& right, uint32_t ms, bool blinks,
                bool ponder, uint32_t now);

// --- Special shapes, drawn in sprite coordinates around the centre, scaled by k ---

constexpr float kC = kSpriteCenter;

// The animation showing (or about to): its settings and colour.
eye::Anim specialAnim, pendingAnim;
uint16_t specialColor = kCyan, pendingColor = kCyan;

// One turn of a `ms`-long cycle (1 = as fast as before), as a fraction 0..1. In whole
// milliseconds, as before, so it stays exact however long the animation runs. The period
// is rounded to a whole ms; the browser (eyes.js) divides exactly, and the difference (under
// half a millisecond per cycle) can't be seen.
float cycle(uint32_t t, float ms, float speed) {
  const uint32_t period = static_cast<uint32_t>(fmaxf(1, lroundf(ms / speed)));
  return static_cast<float>(t % period) / period;
}

void ring(float r, float th, uint16_t color) {
  sprite.fillSmoothCircle(kC, kC, r, color);
  sprite.fillSmoothCircle(kC, kC, r - th, kBlack);
}

// A black wedge from the centre, angle a (radians), width w, reaching past radius r.
void gap(float a, float w, float r) {
  const float reach = (r + 2) / cosf(w / 2);
  sprite.fillTriangle(kC, kC, kC + reach * cosf(a - w / 2), kC + reach * sinf(a - w / 2),
                      kC + reach * cosf(a + w / 2), kC + reach * sinf(a + w / 2), kBlack);
}

// Two rings with gaps spinning opposite ways: the swirl. detail: the outer gaps' width
// (rad); the inner gap keeps the ratio 0.7 to 0.55.
void drawThinking(uint32_t t, float k, const eye::Anim& a, uint16_t color) {
  const float phase = 2 * PI * cycle(t, 1600, a.speed);
  const float outer = 70 * k;
  ring(outer, 12 * k, color);
  gap(phase, a.detail, outer);
  gap(phase + PI, a.detail, outer);
  const float inner = 36 * k;
  ring(inner, 10 * k, color);
  gap(-1.4f * phase + 0.7f, a.detail * 0.7f / 0.55f, inner);
}

// A small ring with eight pulsing rays: the burst. detail: the rays' length (px, scaled
// with the rest by k).
void drawSurprised(uint32_t t, float k, const eye::Anim& a, uint16_t color) {
  ring(30 * k, 9 * k, color);
  const float pulse = 3 * sinf(2 * PI * cycle(t, 900, a.speed));
  for (int i = 0; i < 8; i++) {
    const float ang = i * PI / 4;
    const float r0 = 46 * k + pulse;
    const float r1 = r0 + a.detail * k;
    sprite.drawWedgeLine(kC + r0 * cosf(ang), kC + r0 * sinf(ang), kC + r1 * cosf(ang),
                         kC + r1 * sinf(ang), 3 * k, 3 * k, color);
  }
}

// A four-point sparkle (a superellipse star with concave sides) that twinkles. detail: the
// pinch (>1 bends the sides inwards; higher = thinner points).
void drawExcited(uint32_t t, float k, const eye::Anim& a, uint16_t color) {
  const float s = k * (1 + 0.07f * sinf(2 * PI * cycle(t, 700, a.speed)));
  const float rot = 0.12f * sinf(2 * PI * cycle(t, 1900, a.speed));
  const float r = 66 * s;
  constexpr int kPoints = 40;
  const float pinch = a.detail;
  auto point = [&](int i, float* x, float* y) {
    const float ang = 2 * PI * i / kPoints;
    const float c = cosf(ang), sn = sinf(ang);
    const float px = r * copysignf(powf(fabsf(c), pinch), c);
    const float py = r * copysignf(powf(fabsf(sn), pinch), sn);
    *x = kC + px * cosf(rot) - py * sinf(rot);
    *y = kC + px * sinf(rot) + py * cosf(rot);
  };
  float x0, y0;
  point(0, &x0, &y0);
  for (int i = 1; i <= kPoints; i++) {
    float x1, y1;
    point(i, &x1, &y1);
    sprite.fillTriangle(kC, kC, x0, y0, x1, y1, color);
    x0 = x1;
    y0 = y1;
  }
}

void drawSpecial(uint32_t now) {
  const uint32_t t = now - specialStart;
  const float grow = 0.2f + 0.8f * ease::inOutCubic(static_cast<float>(t) / kGrowMs);
  const float k = grow * specialAnim.size;
  sprite.fillScreen(kBlack);
  switch (special) {
    case Special::Thinking: drawThinking(t, k, specialAnim, specialColor); break;
    case Special::Surprised: drawSurprised(t, k, specialAnim, specialColor); break;
    case Special::Excited: drawExcited(t, k, specialAnim, specialColor); break;
    case Special::None: break;
  }
  spriteValid = false;  // the sprite no longer holds a lid drawing
  for (auto* panel : panels) sprite.pushSprite(panel, kSpriteOffset, kSpriteOffset);
}

// Starts a special shape: blink the lids shut, then swap at the blink's midpoint.
void startSpecial(Special kind, const eye::Anim& anim, uint16_t color, uint32_t now) {
  autoBlink = false;
  drifting = false;
  if (special == kind && !switchPending) {
    // The same animation again (new settings or colour): retune it in place, no regrow,
    // and the phase carries on.
    specialAnim = anim;
    specialColor = color;
    dirty = true;
    return;
  }
  if (special == Special::None) {
    blinker.blinkNow(now);
    switchAt = now + eye::Blinker::kMs / 2;
  } else {
    switchAt = now;  // from one special to another: just regrow
  }
  pendingSpecial = kind;
  pendingAnim = anim;
  pendingColor = color;
  switchPending = true;
}

}  // namespace

namespace eyes {

bool begin() {
  // Both chip selects high first, so the right panel ignores the left panel's init traffic.
  for (int cs : {pins::kEyeCsLeft, pins::kEyeCsRight}) {
    pinMode(cs, OUTPUT);
    digitalWrite(cs, HIGH);
  }
  leftPanel.init();  // left first: it owns the shared reset line
  rightPanel.init();
  for (int i = 0; i < 2; i++) {
    panels[i]->setRotation(kRotation);
    tweens[i].set(eye::presets::idle());
  }
  clearPanels();
  sprite.setPsram(false);
  sprite.setColorDepth(16);
  if (sprite.createSprite(kSprite, kSprite) == nullptr) {
    Serial.println("Eyes: no memory for the frame buffer");
    sprite.deleteSprite();
    return false;
  }
  blinker.schedule(millis(), 2000);
  ready = true;
  dirty = true;
  return true;
}

bool show(const char* name) {
  if (!ready) return false;
  const uint32_t now = millis();
  if (!strcmp(name, "lookaround")) {
    sequence = kLookAround;
    sequenceLen = sizeof(kLookAround) / sizeof(kLookAround[0]);
    sequenceStep = 0;
    stepAt = now;  // update() starts it
    return true;
  }
  sequence = nullptr;  // any other look stops a running animation
  return apply(name, now);
}

bool showLook(const eye::Look& look) {
  if (!ready) return false;
  const uint32_t now = millis();
  sequence = nullptr;
  if (look.kind == eye::kShape) {
    applyShape(look.left, eye::rightOf(look), look.ms, look.blinks, false, now);
  } else {
    applySpecial(look.kind, look.anim, eye::rgb565(look.left), now);
  }
  return true;
}

}  // namespace eyes

namespace {

bool apply(const char* name, uint32_t now) {
  if (!strcmp(name, "blink")) {
    blinker.blinkNow(now);
    return true;
  }
  if (!strcmp(name, "test")) {
    drawTest();
    testMode = true;
    return true;
  }
  if (!strcmp(name, "thinking") || !strcmp(name, "surprised") || !strcmp(name, "excited")) {
    const uint8_t kind = !strcmp(name, "thinking")    ? eye::kThinking
                         : !strcmp(name, "surprised") ? eye::kSurprised
                                                      : eye::kExcited;
    applySpecial(kind, eye::defaultAnim(kind), kCyan, now);
    return true;
  }
  namespace ps = eye::presets;
  eye::Params left, right;
  uint32_t ms = 250;
  bool blinks = true;
  if (!strcmp(name, "idle")) {
    left = right = ps::idle();
  } else if (!strcmp(name, "happy")) {
    left = right = ps::happy();
  } else if (!strcmp(name, "sleep")) {
    left = right = ps::sleep();
    ms = 600;
    blinks = false;
  } else if (!strcmp(name, "left")) {  // as you look at the robot; crescents
    left = right = ps::lookLeft();
    ms = 300;
    blinks = false;
  } else if (!strcmp(name, "right")) {
    left = right = ps::lookRight();
    ms = 300;
    blinks = false;
  } else if (!strcmp(name, "up")) {
    left = right = ps::lookUp();
    ms = 300;
    blinks = false;
  } else if (!strcmp(name, "down")) {
    left = right = ps::lookDown();
    ms = 300;
    blinks = false;
  } else if (!strcmp(name, "small")) {
    left = right = ps::small();
    ms = 300;
  } else if (!strcmp(name, "wink")) {
    left = ps::happy();
    right = ps::closedLine();
    ms = 180;
    blinks = false;  // a blink would reopen the winking eye
  } else if (!strcmp(name, "skeptical")) {
    left = right = ps::skeptical();
    ms = 400;
  } else if (!strcmp(name, "sad")) {
    left = right = ps::sad();
    ms = 500;
  } else if (!strcmp(name, "listening")) {
    left = right = ps::listening();
    ms = 150;
  } else if (!strcmp(name, "ponder")) {  // looking up with a slow left-right drift
    left = right = ps::thinking();
    ms = 400;
  } else {
    return false;
  }
  // Panel 0 is the eye on your left as you face the robot, so a positive tilt droops its
  // left (outer) corner; the other eye turns the other way to droop its right corner.
  // If the head is ever built with the panels swapped, flip this (and eye::rightOf).
  right.tilt = -right.tilt;
  applyShape(left, right, ms, blinks, !strcmp(name, "ponder"), now);
  return true;
}

void applySpecial(uint8_t kind, const eye::Anim& anim, uint16_t color, uint32_t now) {
  if (testMode) clearPanels();
  testMode = false;
  startSpecial(kind == eye::kThinking    ? Special::Thinking
               : kind == eye::kSurprised ? Special::Surprised
                                         : Special::Excited,
               anim, color, now);
}

// Blends to a shape: `left` and `right` are each eye's own numbers (right already mirrored).
void applyShape(const eye::Params& left, const eye::Params& right, uint32_t ms, bool blinks,
                bool ponder, uint32_t now) {
  if (testMode) clearPanels();  // the test ring is outside the sprite
  testMode = false;
  bool reopening = false;
  if (special != Special::None || switchPending) {
    // Leaving a special shape: lids appear mid-blink (shut) and open into the new look.
    special = Special::None;
    switchPending = false;
    blinker.blinkNow(now - eye::Blinker::kMs / 2);
    tweens[0].set(left);  // no blend from the old lids
    tweens[1].set(right);
    reopening = true;
  }
  if (drifting) {  // carry on from where the drift is, so leaving it doesn't jump
    for (int i = 0; i < 2; i++) tweens[i].set(current(i, now));
  }
  drifting = ponder;
  driftStart = now;
  autoBlink = blinks;
  // A fresh schedule: after a long sleep, the old one could be stale enough to wrap.
  // (Not while reopening from a special shape: that would cancel the opening blink; update()
  // schedules the next one once it's over.)
  if (blinks && !reopening) blinker.schedule(now, 3000 + esp_random() % 3000);
  dirty = true;
  tweens[0].to(left, now, ms);
  tweens[1].to(right, now, ms);
}

// Advances a running animation (show("lookaround")) when its current step is over.
void stepSequence(uint32_t now) {
  if (sequence == nullptr || static_cast<int32_t>(now - stepAt) < 0) return;
  const Step& step = sequence[sequenceStep];
  apply(step.look, now);
  stepAt = now + step.ms;
  if (++sequenceStep >= sequenceLen) sequence = nullptr;
}

}  // namespace

namespace eyes {

void update(uint32_t now) {
  if (!ready || testMode) return;
  stepSequence(now);
  if (switchPending && static_cast<int32_t>(now - switchAt) >= 0) {
    special = pendingSpecial;
    specialAnim = pendingAnim;
    specialColor = pendingColor;
    switchPending = false;
    specialStart = now;
    dirty = true;
  }
  if (special != Special::None) {
    if (dirty || now - lastSpecialFrame >= kSpecialFrameMs) {
      drawSpecial(now);
      frameCount++;
      lastSpecialFrame = now;
      dirty = false;
    }
    return;
  }
  if (autoBlink && blinker.finished(now)) blinker.schedule(now, 3000 + esp_random() % 3000);
  if (!dirty && static_cast<int32_t>(now - lastLidFrame) < static_cast<int32_t>(kLidFrameMs)) {
    return;
  }
  const float b = blinker.amount(now);
  bool drewAny = false;
  for (int i = 0; i < 2; i++) {
    tweens[i].settle(now);
    eye::Params p = current(i, now);
    if (b > 0) p = eye::lerp(p, eye::closedLike(p), b);
    if (!dirty && eye::same(p, drawn[i])) continue;
    draw(i, p);
    drawn[i] = p;
    lastLidFrame = now;
    drewAny = true;
  }
  if (drewAny) frameCount++;
  dirty = false;
}

uint32_t frames() { return frameCount; }

float measureFps(uint32_t ms) {
  if (!ready || ms == 0) return 0;
  if (testMode) {  // leave test mode, or the screen would stay frozen on the last frame
    testMode = false;
    clearPanels();
  }
  const uint32_t start = millis();
  uint32_t frames = 0;
  while (millis() - start < ms) {
    for (int i = 0; i < 2; i++) {
      eye::Params p = tweens[i].at(millis());
      p.gaze_x = 15 * sinf(frames * 0.2f);  // keep it moving so every frame is real work
      draw(i, p);
    }
    frames++;
  }
  dirty = true;
  return frames * 1000.0f / (millis() - start);
}

}  // namespace eyes
