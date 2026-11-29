#pragma once
// Pan/tilt MG90S servos: eased, speed-limited moves without blocking; no pulses once a servo
// arrives. The limits are head::kRanges (the server's expressions.HEAD_RANGES).
#include <stdint.h>

#include "head_pose.h"

namespace servos {

bool begin();  // attaches both PWM channels once; false if LEDC refused
bool ready();  // true once begin() succeeded

// An eased move of both axes at pose.speed. Does nothing while frozen or before begin().
void moveTo(const head::Pose& pose);
// Straight there, then the settle: for boot, where the real position is unknown.
void jumpTo(const head::Pose& pose);
// On: both axes stop at once (no pulses) and moves are refused until it's off again. Off
// moves nothing by itself. Returns whether either axis was mid-move just before.
bool freeze(bool on);
bool moving();  // either axis mid-move (the settle after arriving doesn't count)
// Call from loop(): writes the duties the moves need, never while frozen.
void update(uint32_t now);

// Blocking demo: pan centre/left/right/centre, then tilt. Calls stop() every few ms and
// returns early if it says true. Returns true only if the whole sweep ran.
bool sweep(bool (*stop)());

}  // namespace servos
