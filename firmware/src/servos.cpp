#include "servos.h"

#include <Arduino.h>

#include "pins.h"
#include "servo_math.h"

namespace {

constexpr float kSweepSpeed = 90;  // deg/s, the serial `servo` sweep
// The pose's sign convention (pan: the server's; tilt: positive is chin up). If a servo is
// mounted the other way round, flip its sign here, never in the data.
constexpr float kPanSign = 1;
constexpr float kTiltSign = 1;

// One servo: the pure servo::Axis state machine plus its LEDC pin. The PWM channel is
// attached once in begin() and never detached; at rest the duty is 0, so no pulses are sent
// (no jitter, no buzz). LEDC applies a duty change at the period boundary, so stopping never
// cuts a pulse short.
struct Servo {
  Servo(int pin, float limit) : pin(pin), limit(limit) {}

  int pin;
  float limit;
  servo::Axis axis;

  bool begin() {
    if (!ledcAttach(pin, servo::kFreqHz, servo::kBits)) return false;
    ledcWrite(pin, 0);
    return true;
  }

  void write(uint32_t now) {
    uint32_t duty = 0;
    if (axis.update(now, &duty)) ledcWrite(pin, duty);
  }

  // Stop now and write the duty 0 at once.
  void rest(uint32_t now) {
    axis.stop();
    write(now);
  }
};

Servo pan(pins::kServoPan, head::kRanges.pan.hi);
Servo tilt(pins::kServoTilt, head::kRanges.tilt.hi);
bool started = false;
bool frozen = false;

bool run(Servo& s, float target, bool (*stop)()) {
  if (!started) return false;
  s.axis.moveTo(target, s.limit, millis(), kSweepSpeed);
  while (s.axis.driving) {
    s.write(millis());
    if (stop()) {
      s.rest(millis());
      return false;
    }
    delay(5);
  }
  return true;
}

}  // namespace

namespace servos {

bool begin() {
  started = pan.begin() && tilt.begin();
  return started;
}

bool ready() { return started; }

void moveTo(const head::Pose& pose) {
  if (!started || frozen) return;
  const uint32_t now = millis();
  pan.axis.moveTo(kPanSign * pose.pan, pan.limit, now, pose.speed);
  tilt.axis.moveTo(kTiltSign * pose.tilt, tilt.limit, now, pose.speed);
}

void jumpTo(const head::Pose& pose) {
  if (!started || frozen) return;
  const uint32_t now = millis();
  pan.axis.jumpTo(kPanSign * pose.pan, pan.limit, now);
  tilt.axis.jumpTo(kTiltSign * pose.tilt, tilt.limit, now);
  update(now);  // the pulses start now, not on the next pass
}

bool freeze(bool on) {
  const uint32_t now = millis();
  const bool wasMoving = pan.axis.moving(now) || tilt.axis.moving(now);
  if (on && started) {
    pan.rest(now);
    tilt.rest(now);
  }
  frozen = on;
  return wasMoving;
}

bool moving() {
  const uint32_t now = millis();
  return pan.axis.moving(now) || tilt.axis.moving(now);
}

void update(uint32_t now) {
  if (!started || frozen) return;
  pan.write(now);
  tilt.write(now);
}

bool sweep(bool (*stop)()) {
  const float panSteps[] = {0, -45, 45, 0};
  const float tiltSteps[] = {0, -15, 15, 0};
  if (started) {  // one axis at a time: stop any move loop() was making
    pan.rest(millis());
    tilt.rest(millis());
  }
  for (float a : panSteps) {
    if (!run(pan, a, stop)) return false;
  }
  for (float a : tiltSteps) {
    if (!run(tilt, a, stop)) return false;
  }
  return true;
}

}  // namespace servos
