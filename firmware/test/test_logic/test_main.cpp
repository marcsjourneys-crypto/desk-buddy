// Unit tests for the pure logic in include/. They run on the board: pio test
#include <Arduino.h>
#include <unity.h>

#include <string.h>

#include "backoff.h"
#include "chest_view.h"
#include "dc_block.h"
#include "dsp.h"
#include "ease.h"
#include "eye_model.h"
#include "head_pose.h"
#include "link_msg.h"
#include "link_policy.h"
#include "looks.h"
#include "mic_route.h"
#include "pre_roll.h"
#include "ring_buffer.h"
#include "servo_math.h"
#include "wake_logic.h"
#include "wake_mode.h"

void setUp() {}
void tearDown() {}

void test_lerp_and_clamp() {
  TEST_ASSERT_EQUAL_FLOAT(5.0f, ease::lerp(0, 10, 0.5f));
  TEST_ASSERT_EQUAL_FLOAT(0.0f, ease::clamp01(-2));
  TEST_ASSERT_EQUAL_FLOAT(1.0f, ease::clamp01(3));
}

void test_in_out_cubic() {
  TEST_ASSERT_EQUAL_FLOAT(0.0f, ease::inOutCubic(0));
  TEST_ASSERT_EQUAL_FLOAT(0.0625f, ease::inOutCubic(0.25f));
  TEST_ASSERT_EQUAL_FLOAT(0.5f, ease::inOutCubic(0.5f));
  TEST_ASSERT_EQUAL_FLOAT(1.0f, ease::inOutCubic(1));
  TEST_ASSERT_EQUAL_FLOAT(1.0f, ease::inOutCubic(7));   // clamped
  TEST_ASSERT_EQUAL_FLOAT(0.0f, ease::inOutCubic(-1));  // clamped
}

void test_progress_survives_millis_wrap() {
  TEST_ASSERT_EQUAL_FLOAT(0.5f, ease::progress(0x00000010u, 0xFFFFFF00u, 544));
  TEST_ASSERT_EQUAL_FLOAT(1.0f, ease::progress(100, 0, 0));  // zero duration = done
}

void test_params_lerp() {
  const eye::Params p = eye::lerp(eye::presets::idle(), eye::presets::happy(), 0.5f);
  TEST_ASSERT_EQUAL_FLOAT(-0.8f, p.upper);
  TEST_ASSERT_EQUAL_FLOAT(0.2f, p.lower);
}

void test_params_lerp_tilt() {
  const eye::Params p = eye::lerp(eye::presets::idle(), eye::presets::sad(), 0.5f);
  TEST_ASSERT_EQUAL_FLOAT(0.175f, p.tilt);
  eye::Params a = eye::presets::idle();
  eye::Params b = a;
  b.tilt = 0.1f;
  TEST_ASSERT_FALSE(eye::same(a, b));
}

void test_closed_like_keeps_size_and_gaze() {
  eye::Params p = eye::presets::idle();
  p.gaze_x = 7;
  const eye::Params c = eye::closedLike(p);
  TEST_ASSERT_EQUAL_FLOAT(c.upper, c.lower);
  TEST_ASSERT_EQUAL_FLOAT(7.0f, c.gaze_x);
  TEST_ASSERT_EQUAL_FLOAT(p.radius, c.radius);
}

void test_same() {
  eye::Params a = eye::presets::idle();
  eye::Params b = a;
  TEST_ASSERT_TRUE(eye::same(a, b));
  b.upper += 0.1f;
  TEST_ASSERT_FALSE(eye::same(a, b));
}

void test_tween() {
  eye::Tween t;
  t.set(eye::presets::idle());
  t.to(eye::presets::happy(), 1000, 200);
  TEST_ASSERT_EQUAL_FLOAT(-1.0f, t.at(1000).upper);
  TEST_ASSERT_EQUAL_FLOAT(-0.8f, t.at(1100).upper);  // eased midpoint is exactly halfway
  TEST_ASSERT_EQUAL_FLOAT(-0.6f, t.at(1200).upper);
  TEST_ASSERT_TRUE(t.moving(1100));
  TEST_ASSERT_FALSE(t.moving(1200));
}

void test_tween_retarget_starts_from_current() {
  eye::Tween t;
  t.set(eye::presets::idle());
  t.to(eye::presets::happy(), 0, 200);
  t.to(eye::presets::idle(), 100, 200);  // mid-blend: starts from where it is now
  TEST_ASSERT_EQUAL_FLOAT(-0.8f, t.at(100).upper);
  TEST_ASSERT_EQUAL_FLOAT(-1.0f, t.at(300).upper);  // and ends at the new target
}

void test_tween_set_and_settle() {
  eye::Tween t;
  t.set(eye::presets::idle());
  TEST_ASSERT_FALSE(t.moving(0));
  t.to(eye::presets::happy(), 0, 200);
  t.settle(500);
  // Half a millis() wrap later the old blend must not replay.
  TEST_ASSERT_EQUAL_FLOAT(-0.6f, t.at(500 + 0x80000000u).upper);
}

void test_blinker() {
  eye::Blinker b;
  b.blinkNow(1000);
  TEST_ASSERT_EQUAL_FLOAT(0.0f, b.amount(999));
  TEST_ASSERT_EQUAL_FLOAT(0.0f, b.amount(1000));
  TEST_ASSERT_EQUAL_FLOAT(1.0f, b.amount(1090));  // fully closed halfway through
  TEST_ASSERT_EQUAL_FLOAT(0.0f, b.amount(1180));
  TEST_ASSERT_FALSE(b.finished(1100));
  TEST_ASSERT_TRUE(b.finished(1180));
  b.schedule(2000, 4000);
  TEST_ASSERT_FALSE(b.finished(5999));
  TEST_ASSERT_EQUAL_FLOAT(0.0f, b.amount(5999));
}

void test_blinker_default_is_not_blinking() {
  eye::Blinker b;
  TEST_ASSERT_EQUAL_FLOAT(0.0f, b.amount(50));
  TEST_ASSERT_TRUE(b.finished(50));
}

void test_blinker_symmetric() {
  eye::Blinker b;
  b.blinkNow(1000);
  TEST_ASSERT_EQUAL_FLOAT(b.amount(1045), b.amount(1135));
}

void test_blinker_survives_millis_wrap() {
  eye::Blinker b;
  b.blinkNow(0xFFFFFFF0u);
  TEST_ASSERT_EQUAL_FLOAT(1.0f, b.amount(0xFFFFFFF0u + 90));
}

void test_mic_to_16() {
  TEST_ASSERT_EQUAL_INT16(4, dsp::micTo16(0x00010000));
  TEST_ASSERT_EQUAL_INT16(-4, dsp::micTo16(-0x00010000));
  TEST_ASSERT_EQUAL_INT16(32767, dsp::micTo16(0x7FFFFF00));   // saturates, no wrap
  TEST_ASSERT_EQUAL_INT16(-32768, dsp::micTo16(INT32_MIN));
}

void test_to_db() {
  TEST_ASSERT_EQUAL_FLOAT(0.0f, dsp::toDb(32768));
  TEST_ASSERT_FLOAT_WITHIN(0.05f, -20.0f, dsp::toDb(3277));
  TEST_ASSERT_EQUAL_FLOAT(-96.0f, dsp::toDb(0));
}

void test_level() {
  int16_t x[100];
  for (auto& s : x) s = 16384;
  dsp::Level lv = dsp::level(x, 100);
  TEST_ASSERT_FLOAT_WITHIN(0.05f, -6.02f, lv.rms_db);
  TEST_ASSERT_FLOAT_WITHIN(0.05f, -6.02f, lv.peak_db);
  x[3] = -32768;
  TEST_ASSERT_EQUAL_FLOAT(0.0f, dsp::level(x, 100).peak_db);
  TEST_ASSERT_EQUAL_FLOAT(-96.0f, dsp::level(x, 0).rms_db);
}

void test_is_flat() {
  int16_t zeros[50] = {0};
  TEST_ASSERT_TRUE(dsp::isFlat(zeros, 50));
  zeros[10] = 300;
  TEST_ASSERT_FALSE(dsp::isFlat(zeros, 50));
  TEST_ASSERT_TRUE(dsp::isFlat(zeros, 0));
  const int16_t jitter[4] = {5, 6, 5, 6};  // hi - lo == 1 still counts as flat
  TEST_ASSERT_TRUE(dsp::isFlat(jitter, 4));
}

void test_fade_gain() {
  TEST_ASSERT_EQUAL_FLOAT(0.0f, dsp::fadeGain(0, 100, 10));
  TEST_ASSERT_EQUAL_FLOAT(0.5f, dsp::fadeGain(5, 100, 10));
  TEST_ASSERT_EQUAL_FLOAT(1.0f, dsp::fadeGain(50, 100, 10));
  TEST_ASSERT_EQUAL_FLOAT(0.5f, dsp::fadeGain(94, 100, 10));
  TEST_ASSERT_EQUAL_FLOAT(0.0f, dsp::fadeGain(99, 100, 10));
  TEST_ASSERT_EQUAL_FLOAT(1.0f, dsp::fadeGain(3, 100, 0));
}

void test_fade_gain_edges() {
  TEST_ASSERT_EQUAL_FLOAT(0.0f, dsp::fadeGain(0, 10, 10));
  TEST_ASSERT_EQUAL_FLOAT(0.0f, dsp::fadeGain(9, 10, 10));
  // Fades longer than half the sound meet in the middle, symmetrically.
  TEST_ASSERT_EQUAL_FLOAT(dsp::fadeGain(4, 10, 10), dsp::fadeGain(5, 10, 10));
  TEST_ASSERT_EQUAL_FLOAT(0.0f, dsp::fadeGain(100, 100, 10));  // past the end
  TEST_ASSERT_EQUAL_FLOAT(0.0f, dsp::fadeGain(0, 0, 10));      // empty sound
}

void test_scale_volume() {
  TEST_ASSERT_EQUAL_INT16(5000, dsp::scale(10000, 50));
  TEST_ASSERT_EQUAL_INT16(0, dsp::scale(10000, 0));
  TEST_ASSERT_EQUAL_INT16(-32768, dsp::scale(-32768, 100));
  TEST_ASSERT_EQUAL_INT16(-1, dsp::scale(-3, 50));  // truncates toward zero
}

void test_tone_continues_phase() {
  int16_t a[8], b[8], all[16];
  float p1 = 0, p2 = 0;
  dsp::tone(a, 8, 1000, 10000, p1);
  dsp::tone(b, 8, 1000, 10000, p1);
  dsp::tone(all, 16, 1000, 10000, p2);
  TEST_ASSERT_EQUAL_INT16(0, a[0]);
  TEST_ASSERT_EQUAL_INT16(all[8], b[0]);   // second block carries on seamlessly
  TEST_ASSERT_EQUAL_INT16(all[15], b[7]);
}

void test_tone_values() {
  int16_t a[16];
  float phase = 0;
  dsp::tone(a, 16, 1000, 10000, phase);  // 16 samples per cycle at 16 kHz
  TEST_ASSERT_INT16_WITHIN(2, 10000, a[4]);  // quarter cycle: the peak
  TEST_ASSERT_INT16_WITHIN(2, 0, a[8]);      // half cycle: back through zero
}

void test_servo_pulse() {
  TEST_ASSERT_EQUAL_UINT32(1500, servo::angleToPulseUs(0));
  TEST_ASSERT_EQUAL_UINT32(2500, servo::angleToPulseUs(90));
  TEST_ASSERT_EQUAL_UINT32(500, servo::angleToPulseUs(-90));
  TEST_ASSERT_EQUAL_UINT32(2500, servo::angleToPulseUs(120));  // clamped
  TEST_ASSERT_EQUAL_UINT32(1000, servo::angleToPulseUs(-45));
  TEST_ASSERT_EQUAL_UINT32(500, servo::angleToPulseUs(-120));  // clamped
  TEST_ASSERT_EQUAL_UINT32(1228, servo::pulseToDuty(1500));     // 14-bit duty at 50 Hz
  TEST_ASSERT_EQUAL_UINT32(409, servo::pulseToDuty(500));
}

void test_servo_clamp() {
  TEST_ASSERT_EQUAL_FLOAT(60.0f, servo::clampAngle(75, 60));
  TEST_ASSERT_EQUAL_FLOAT(-60.0f, servo::clampAngle(-75, 60));
  TEST_ASSERT_EQUAL_FLOAT(10.0f, servo::clampAngle(10, 60));
}

void test_servo_motion() {
  servo::Motion m;
  m.moveTo(0, 90, 1000, 90);  // 90 degrees at 90 deg/s = 1 s
  TEST_ASSERT_EQUAL_FLOAT(0.0f, m.at(1000));
  TEST_ASSERT_EQUAL_FLOAT(45.0f, m.at(1500));
  TEST_ASSERT_EQUAL_FLOAT(90.0f, m.at(2000));
  TEST_ASSERT_FALSE(m.done(1999));
  TEST_ASSERT_TRUE(m.done(2000));
  m.moveTo(90, 90, 3000, 90);  // no distance: done at once
  TEST_ASSERT_TRUE(m.done(3000));
}

void test_servo_motion_bad_speed() {
  servo::Motion m;
  m.moveTo(0, 90, 1000, 0);
  TEST_ASSERT_TRUE(m.done(1000));
  TEST_ASSERT_EQUAL_FLOAT(90.0f, m.at(1000));
  m.moveTo(0, 90, 2000, -10);
  TEST_ASSERT_TRUE(m.done(2000));
}

void test_servo_motion_reverse() {
  servo::Motion m;
  m.moveTo(90, 0, 1000, 90);
  TEST_ASSERT_EQUAL_FLOAT(45.0f, m.at(1500));
}

void test_servo_motion_across_millis_wrap() {
  servo::Motion m;
  const uint32_t start = 0xFFFFFE0Cu;  // 500 ms before millis() wraps
  m.moveTo(0, 90, start, 90);
  TEST_ASSERT_EQUAL_FLOAT(45.0f, m.at(start + 500));
  TEST_ASSERT_TRUE(m.done(start + 1000));
}

// Every preset (with the largest look offset) stays inside the 200 px sprite, stroke
// included, so fitInSprite() never has to move it. Tilt adds radius * |sin(tilt)| above
// and below (rotating can't widen a lid past its radius, so x needs nothing extra).
void test_presets_fit_sprite() {
  namespace ps = eye::presets;
  eye::Params thinkingL = ps::thinking();
  eye::Params thinkingR = ps::thinking();
  thinkingL.gaze_x = -eye::kThinkingDrift;  // the drift's extremes
  thinkingR.gaze_x = eye::kThinkingDrift;
  const eye::Params looks[] = {ps::idle(),        ps::happy(),       ps::sleep(),
                               ps::surprised(),   ps::look(-28, 0),  ps::look(28, 0),
                               ps::look(0, -28),  ps::look(0, 28),   ps::closedLine(),
                               ps::skeptical(),   ps::sad(),         ps::listening(),
                               thinkingL,         thinkingR,         ps::lookLeft(),
                               ps::lookRight(),   ps::lookUp(),      ps::lookDown(),
                               ps::small()};
  for (const auto& p : looks) {
    const float w = p.thickness / 2 + 1;
    const float t = p.radius * fabsf(sinf(p.tilt));
    TEST_ASSERT_LESS_OR_EQUAL_FLOAT(100.0f, fabsf(p.gaze_x) + p.radius + w);
    const float up = -fminf(0, fminf(p.upper, p.lower)) * p.radius + w + t - p.gaze_y;
    const float down = fmaxf(0, fmaxf(p.upper, p.lower)) * p.radius + w + t + p.gaze_y;
    TEST_ASSERT_LESS_OR_EQUAL_FLOAT(100.0f, up);
    TEST_ASSERT_LESS_OR_EQUAL_FLOAT(100.0f, down);
  }
}

// A ring blends smoothly into a crescent, and a blink shuts a crescent like a ring.
void test_crescent_blend_and_blink() {
  const eye::Params mid = eye::lerp(eye::presets::idle(), eye::presets::lookLeft(), 0.5f);
  TEST_ASSERT_EQUAL_FLOAT(0.5f, mid.fill);
  TEST_ASSERT_EQUAL_FLOAT(0.425f, mid.cut);
  TEST_ASSERT_EQUAL_FLOAT(0.225f, mid.cut_x);
  const eye::Params shut = eye::closedLike(eye::presets::lookLeft());
  TEST_ASSERT_EQUAL_FLOAT(0.0f, shut.fill);
  TEST_ASSERT_EQUAL_FLOAT(0.0f, shut.cut);
  TEST_ASSERT_FALSE(eye::same(eye::presets::lookLeft(), eye::presets::lookRight()));
}

void test_dc_block_removes_offset() {
  DcBlocker dc;
  int16_t y = 0;
  for (int i = 0; i < 2000; i++) y = dc.process(1000);
  TEST_ASSERT_LESS_THAN_INT(50, abs(y));
}

void test_dc_block_keeps_speech() {
  DcBlocker dc;
  int16_t buf[1600];  // 100 ms of a 1 kHz sine at 16 kHz
  for (size_t i = 0; i < 1600; i++) {
    buf[i] = static_cast<int16_t>(10000 * sinf(2 * PI * 1000 * i / 16000.0f));
  }
  dc.processBlock(buf, 1600);
  int peak = 0;
  for (size_t i = 800; i < 1600; i++) peak = max(peak, abs(static_cast<int>(buf[i])));
  TEST_ASSERT_GREATER_THAN_INT(9500, peak);
}

void test_dc_block_saturates() {
  DcBlocker dc;
  TEST_ASSERT_EQUAL_INT16(32767, dc.process(32767));
  // -32768 - 32767 + 0.995 * 32767 = about -32932 unclamped
  TEST_ASSERT_EQUAL_INT16(-32768, dc.process(-32768));
  // The state holds the clamped value: 0 + 32768 + 0.995 * -32768 = about 164
  // (an unclamped y1 of -32932 would give about 1).
  TEST_ASSERT_INT16_WITHIN(1, 164, dc.process(0));
  DcBlocker up;
  up.process(-32768);
  TEST_ASSERT_EQUAL_INT16(32767, up.process(32767));
}

void test_dc_block_reset() {
  DcBlocker dc;
  for (int i = 0; i < 10; i++) dc.process(5000);
  dc.reset();
  TEST_ASSERT_EQUAL_INT16(0, dc.process(0));
  dc.reset(1000);  // seeded with the stream's first sample: no step from its DC offset
  TEST_ASSERT_EQUAL_INT16(0, dc.process(1000));
  DcBlocker fresh;
  TEST_ASSERT_EQUAL_INT16(1000, fresh.process(1000));  // unseeded, the offset steps through
}

void test_ring_wraps() {
  int16_t store[5];
  Int16Ring r(store, 5);
  const int16_t a[] = {1, 2, 3, 4};
  int16_t out[5] = {0};
  TEST_ASSERT_EQUAL_UINT32(4, r.write(a, 4));
  TEST_ASSERT_EQUAL_UINT32(3, r.read(out, 3));
  TEST_ASSERT_EQUAL_INT16(3, out[2]);
  TEST_ASSERT_EQUAL_UINT32(4, r.write(a, 4));  // wraps round the end
  TEST_ASSERT_EQUAL_UINT32(5, r.available());
  TEST_ASSERT_EQUAL_UINT32(5, r.read(out, 5));
  const int16_t want[] = {4, 1, 2, 3, 4};
  TEST_ASSERT_EQUAL_INT16_ARRAY(want, out, 5);
  TEST_ASSERT_EQUAL_UINT32(0, r.read(out, 5));
}

void test_ring_partial_write_when_full() {
  int16_t store[4];
  Int16Ring r(store, 4);
  const int16_t a[] = {1, 2, 3, 4, 5, 6};
  TEST_ASSERT_EQUAL_UINT32(4, r.write(a, 6));
  TEST_ASSERT_EQUAL_UINT32(0, r.space());
  TEST_ASSERT_EQUAL_UINT32(0, r.write(a, 1));
}

void test_ring_drop_oldest() {
  int16_t store[4];
  Int16Ring r(store, 4);
  const int16_t a[] = {1, 2, 3, 4};
  r.write(a, 4);
  TEST_ASSERT_EQUAL_UINT32(2, r.drop(2));
  const int16_t b[] = {5, 6};
  TEST_ASSERT_EQUAL_UINT32(2, r.write(b, 2));  // across the wrap
  int16_t out[4];
  TEST_ASSERT_EQUAL_UINT32(4, r.read(out, 4));
  const int16_t want[] = {3, 4, 5, 6};
  TEST_ASSERT_EQUAL_INT16_ARRAY(want, out, 4);
  TEST_ASSERT_EQUAL_UINT32(0, r.drop(3));  // nothing left to drop
}

// Many uneven writes and reads round an odd-sized ring keep the samples in order.
void test_ring_memcpy_wrap() {
  int16_t store[7];
  Int16Ring r(store, 7);
  int16_t in[5], out[5];
  int16_t nextIn = 0, nextOut = 0;
  for (int step = 0; step < 200; step++) {
    const size_t w = 1 + step % 5;
    for (size_t i = 0; i < w; i++) in[i] = static_cast<int16_t>(nextIn + i);
    nextIn += static_cast<int16_t>(r.write(in, w));
    const size_t got = r.read(out, 1 + (step * 3) % 5);
    for (size_t i = 0; i < got; i++) TEST_ASSERT_EQUAL_INT16(nextOut++, out[i]);
    TEST_ASSERT_EQUAL_UINT32(7, r.available() + r.space());
  }
  TEST_ASSERT_GREATER_THAN_INT(100, nextOut);
}

void test_elapsed_ms() {
  TEST_ASSERT_TRUE(elapsedMs(6000, 1000, 5000));
  TEST_ASSERT_FALSE(elapsedMs(5999, 1000, 5000));
  TEST_ASSERT_TRUE(elapsedMs(0x00000010u, 0xFFFFF000u, 4000));  // across the wrap
  TEST_ASSERT_FALSE(elapsedMs(1000, 1001, 5000));  // set just after `now` was read
}

void test_link_policy_refuses_after_early_closes() {
  LinkPolicy p;
  TEST_ASSERT_FALSE(p.closedBeforeWelcome(100));
  TEST_ASSERT_FALSE(p.closedBeforeWelcome(5000));  // a slow close breaks the streak
  TEST_ASSERT_FALSE(p.closedBeforeWelcome(100));
  TEST_ASSERT_FALSE(p.closedBeforeWelcome(999));
  TEST_ASSERT_TRUE(p.closedBeforeWelcome(10));
  p.retryAfterRefusal();
  TEST_ASSERT_TRUE(p.closedBeforeWelcome(10));  // still refused: one more is enough
  p.retryAfterRefusal();
  TEST_ASSERT_TRUE(p.welcomed());
  TEST_ASSERT_FALSE(p.closedBeforeWelcome(10));  // welcome cleared the streak
}

void test_link_policy_quick_drops() {
  LinkPolicy p;
  p.linkDropped(500);
  p.linkDropped(1999);
  TEST_ASSERT_TRUE(p.welcomed());
  p.linkDropped(100);
  TEST_ASSERT_FALSE(p.welcomed());  // 3 quick drops: keep the back-off growing
  p.linkDropped(60000);
  TEST_ASSERT_TRUE(p.welcomed());
}

void test_ring_clear_and_counts() {
  int16_t store[8];
  Int16Ring r(store, 8);
  const int16_t a[] = {1, 2, 3};
  r.write(a, 3);
  TEST_ASSERT_EQUAL_UINT32(8, r.available() + r.space());
  r.clear();
  TEST_ASSERT_EQUAL_UINT32(0, r.available());
  TEST_ASSERT_EQUAL_UINT32(8, r.space());
}

void test_backoff() {
  Backoff b;
  const uint32_t want[] = {1000, 2000, 4000, 8000, 16000, 30000, 30000};
  for (uint32_t w : want) TEST_ASSERT_EQUAL_UINT32(w, b.next());
  b.reset();
  TEST_ASSERT_EQUAL_UINT32(1000, b.next());
}

linkmsg::Parsed parse(const char* s) { return linkmsg::parseServerText(s, strlen(s)); }

void test_parse_messages() {
  using linkmsg::Msg;
  TEST_ASSERT_TRUE(parse("{\"type\":\"welcome\"}").type == Msg::Welcome);
  linkmsg::Parsed p = parse("{\"type\":\"state\",\"name\":\"listening\"}");
  TEST_ASSERT_TRUE(p.type == Msg::State);
  TEST_ASSERT_EQUAL_STRING("listening", p.name);
  p = parse("{\"type\":\"emotion\",\"name\":\"happy\"}");
  TEST_ASSERT_TRUE(p.type == Msg::Emotion);
  TEST_ASSERT_EQUAL_STRING("happy", p.name);
  TEST_ASSERT_TRUE(parse("{\"type\":\"audio_start\",\"rate\":16000}").type == Msg::AudioStart);
  TEST_ASSERT_TRUE(parse("{\"type\":\"audio_end\"}").type == Msg::AudioEnd);
  TEST_ASSERT_TRUE(parse("{\"type\":\"audio_stop\"}").type == Msg::AudioStop);
}

void test_parse_truncates_long_name() {
  const linkmsg::Parsed p = parse("{\"type\":\"state\",\"name\":\"abcdefghijklmnopqrstuvwxyz\"}");
  TEST_ASSERT_TRUE(p.type == linkmsg::Msg::State);
  TEST_ASSERT_EQUAL_STRING("abcdefghijklmno", p.name);  // 15 chars + NUL
}

void test_parse_bad_and_unknown() {
  using linkmsg::Msg;
  TEST_ASSERT_TRUE(parse("not json{").type == Msg::Bad);
  TEST_ASSERT_TRUE(parse("[1,2]").type == Msg::Bad);
  TEST_ASSERT_TRUE(parse("{\"name\":\"idle\"}").type == Msg::Bad);
  TEST_ASSERT_TRUE(parse("{\"type\":\"state\"}").type == Msg::Bad);  // name missing
  TEST_ASSERT_TRUE(parse("{\"type\":\"pose\"}").type == Msg::Bad);  // a pose with no fields
  TEST_ASSERT_TRUE(parse("{\"type\":\"led\"}").type == Msg::Unknown);
  TEST_ASSERT_TRUE(parse("{\"type\":\"look\"}").type == Msg::Bad);  // a look with no fields
  // A length that cuts the JSON short makes it bad.
  TEST_ASSERT_TRUE(linkmsg::parseServerText("{\"type\":\"welcome\"}", 10).type == Msg::Bad);
  // Only the given length counts, even when the buffer carries on.
  TEST_ASSERT_TRUE(linkmsg::parseServerText("{\"type\":\"welcome\"}xx", 18).type == Msg::Welcome);
}

void test_build_hello_round_trips() {
  char out[128];
  const size_t n = linkmsg::buildHello(out, sizeof(out), "tok\"en\\x", "0.2.0");
  TEST_ASSERT_GREATER_THAN_UINT32(0, n);
  TEST_ASSERT_EQUAL_UINT32(strlen(out), n);
  TEST_ASSERT_NOT_NULL(strstr(out, "tok\\\"en\\\\x"));  // escaped
  JsonDocument doc;
  TEST_ASSERT_TRUE(deserializeJson(doc, out) == DeserializationError::Ok);
  TEST_ASSERT_EQUAL_STRING("hello", doc["type"].as<const char*>());
  TEST_ASSERT_EQUAL_STRING("tok\"en\\x", doc["token"].as<const char*>());
  TEST_ASSERT_EQUAL_STRING("0.2.0", doc["fw_version"].as<const char*>());
  TEST_ASSERT_NOT_NULL(strstr(out, "\"looks\":1"));
  TEST_ASSERT_TRUE(doc["looks"].is<int>());
  TEST_ASSERT_EQUAL_INT(1, doc["looks"].as<int>());
  TEST_ASSERT_NOT_NULL(strstr(out, "\"poses\":1"));
  TEST_ASSERT_TRUE(doc["poses"].is<int>());
  TEST_ASSERT_EQUAL_INT(1, doc["poses"].as<int>());
  TEST_ASSERT_NOT_NULL(strstr(out, "\"chest\":1"));
  TEST_ASSERT_TRUE(doc["chest"].is<int>());
  TEST_ASSERT_EQUAL_INT(1, doc["chest"].as<int>());
}

// --- Looks from the server (M9) ---

// The server's default shape, as expressions.to_json sends it.
const char kEyeDefault[] =
    "{\"upper\":-1,\"lower\":1,\"radius\":70,\"thickness\":14,\"gaze_x\":0,\"gaze_y\":0,"
    "\"tilt\":0,\"fill\":0,\"cut\":0,\"cut_x\":0,\"cut_y\":0}";

// A look message: `fields` follows {"type":..., e.g. "\"kind\":\"shape\",...".
linkmsg::Parsed parseLookMsg(const char* type, const char* fields) {
  char buf[1200];
  snprintf(buf, sizeof(buf), "{\"type\":\"%s\",%s}", type, fields);
  return parse(buf);
}

// A shape with `left` and `right` given, everything else the defaults.
linkmsg::Parsed parseShape(const char* left, const char* right = "null",
                           const char* color = "\"#2ee6e6\"", const char* ms = "250",
                           const char* blinks = "true") {
  char buf[1100];
  snprintf(buf, sizeof(buf),
           "\"kind\":\"shape\",\"color\":%s,\"ms\":%s,\"blinks\":%s,\"left\":%s,\"right\":%s",
           color, ms, blinks, left, right);
  return parseLookMsg("look", buf);
}

// The default eye with one field replaced by `value` (text, as it goes on the wire).
const char* eyeWith(const char* key, const char* value) {
  static char buf[400];
  char needle[24];
  snprintf(needle, sizeof(needle), "\"%s\":", key);
  const char* at = strstr(kEyeDefault, needle);
  TEST_ASSERT_NOT_NULL(at);
  at += strlen(needle);
  const char* end = at;
  while (*end != ',' && *end != '}') end++;
  snprintf(buf, sizeof(buf), "%.*s%s%s", static_cast<int>(at - kEyeDefault), kEyeDefault, value,
           end);
  return buf;
}

void test_in_range_edges() {
  eye::Look l;
  TEST_ASSERT_TRUE(eye::inRange(l));  // the defaults
  struct Edge {
    float eye::Params::*field;
    float lo, hi;
  };
  const Edge edges[] = {{&eye::Params::upper, -1, 1},        {&eye::Params::lower, -1, 1},
                        {&eye::Params::radius, 20, 90},      {&eye::Params::thickness, 2, 30},
                        {&eye::Params::gaze_x, -60, 60},     {&eye::Params::gaze_y, -60, 60},
                        {&eye::Params::tilt, -0.8f, 0.8f},   {&eye::Params::fill, 0, 1},
                        {&eye::Params::cut, 0, 1},           {&eye::Params::cut_x, -1, 1},
                        {&eye::Params::cut_y, -1, 1},        {&eye::Params::r, 0, 255}};
  for (const Edge& e : edges) {
    eye::Params p;
    p.*e.field = e.lo;
    TEST_ASSERT_TRUE(eye::inRange(p));
    p.*e.field = e.hi;
    TEST_ASSERT_TRUE(eye::inRange(p));
    p.*e.field = e.lo - 0.01f;
    TEST_ASSERT_FALSE(eye::inRange(p));
    p.*e.field = e.hi + 0.01f;
    TEST_ASSERT_FALSE(eye::inRange(p));
    p.*e.field = NAN;
    TEST_ASSERT_FALSE(eye::inRange(p));
    p.*e.field = INFINITY;
    TEST_ASSERT_FALSE(eye::inRange(p));
  }
  l.ms = 2000;
  TEST_ASSERT_TRUE(eye::inRange(l));
  l.ms = 2001;
  TEST_ASSERT_FALSE(eye::inRange(l));
  l.ms = 0;
  l.right.radius = 10;  // ignored while the right eye mirrors the left
  TEST_ASSERT_TRUE(eye::inRange(l));
  l.hasRight = true;
  TEST_ASSERT_FALSE(eye::inRange(l));
  // Animations: size, speed and each kind's own detail range.
  struct AnimEdge {
    uint8_t kind;
    float lo, hi;
  };
  const AnimEdge details[] = {
      {eye::kThinking, 0.2f, 1.2f}, {eye::kSurprised, 4, 30}, {eye::kExcited, 1.2f, 3.5f}};
  for (const AnimEdge& d : details) {
    eye::Look a;
    a.kind = d.kind;
    a.anim = eye::defaultAnim(d.kind);
    TEST_ASSERT_TRUE(eye::inRange(a));
    a.anim.detail = d.lo;
    TEST_ASSERT_TRUE(eye::inRange(a));
    a.anim.detail = d.hi;
    TEST_ASSERT_TRUE(eye::inRange(a));
    a.anim.detail = d.lo - 0.01f;
    TEST_ASSERT_FALSE(eye::inRange(a));
    a.anim.detail = d.hi + 0.01f;
    TEST_ASSERT_FALSE(eye::inRange(a));
    a.anim = eye::defaultAnim(d.kind);
    a.anim.size = 0.5f;
    TEST_ASSERT_TRUE(eye::inRange(a));
    a.anim.size = 1.25f;
    TEST_ASSERT_TRUE(eye::inRange(a));
    a.anim.size = 1.26f;
    TEST_ASSERT_FALSE(eye::inRange(a));
    a.anim.size = 1;
    a.anim.speed = 0.25f;
    TEST_ASSERT_TRUE(eye::inRange(a));
    a.anim.speed = 3;
    TEST_ASSERT_TRUE(eye::inRange(a));
    a.anim.speed = 0.24f;
    TEST_ASSERT_FALSE(eye::inRange(a));
    a.anim.speed = NAN;
    TEST_ASSERT_FALSE(eye::inRange(a));
  }
  eye::Look bad;
  bad.kind = eye::kLookKinds;
  TEST_ASSERT_FALSE(eye::inRange(bad));
}

void test_parse_look_good() {
  using linkmsg::Msg;
  linkmsg::Parsed m = parseShape(kEyeDefault);
  TEST_ASSERT_TRUE(m.type == Msg::Look);
  TEST_ASSERT_TRUE(m.look.kind == eye::kShape);
  TEST_ASSERT_FALSE(m.look.hasRight);
  TEST_ASSERT_EQUAL_UINT16(250, m.look.ms);
  TEST_ASSERT_TRUE(m.look.blinks);
  TEST_ASSERT_TRUE(eye::same(eye::Params{}, m.look.left));  // colour included
  TEST_ASSERT_EQUAL_HEX16(0x2F3C, eye::rgb565(m.look.left));
  // A right eye of its own, a colour in capitals, the extremes. (eyeWith's buffer is
  // shared, so the left eye is copied out first.)
  char left[400];
  strcpy(left, eyeWith("tilt", "0.8"));
  m = parseShape(left, eyeWith("radius", "20"), "\"#FF0080\"", "2000", "false");
  TEST_ASSERT_TRUE(m.type == Msg::Look);
  TEST_ASSERT_TRUE(m.look.hasRight);
  TEST_ASSERT_EQUAL_FLOAT(0.8f, m.look.left.tilt);
  TEST_ASSERT_EQUAL_FLOAT(20.0f, m.look.right.radius);
  TEST_ASSERT_EQUAL_FLOAT(0.0f, eye::rightOf(m.look).tilt);  // given: never mirrored again
  TEST_ASSERT_EQUAL_FLOAT(255.0f, m.look.left.r);
  TEST_ASSERT_EQUAL_FLOAT(0.0f, m.look.right.g);
  TEST_ASSERT_EQUAL_FLOAT(128.0f, m.look.right.b);
  TEST_ASSERT_EQUAL_UINT16(2000, m.look.ms);
  TEST_ASSERT_FALSE(m.look.blinks);
  // Mirrored: only the tilt turns.
  m = parseShape(eyeWith("tilt", "0.35"));
  TEST_ASSERT_TRUE(m.type == Msg::Look);
  TEST_ASSERT_EQUAL_FLOAT(-0.35f, eye::rightOf(m.look).tilt);
  // An animation, and the same body as sleep_look.
  m = parseLookMsg("look",
                   "\"kind\":\"surprised\",\"color\":\"#102030\","
                   "\"anim\":{\"size\":1.25,\"speed\":0.25,\"detail\":30}");
  TEST_ASSERT_TRUE(m.type == Msg::Look);
  TEST_ASSERT_TRUE(m.look.kind == eye::kSurprised);
  TEST_ASSERT_EQUAL_FLOAT(1.25f, m.look.anim.size);
  TEST_ASSERT_EQUAL_FLOAT(0.25f, m.look.anim.speed);
  TEST_ASSERT_EQUAL_FLOAT(30.0f, m.look.anim.detail);
  TEST_ASSERT_EQUAL_FLOAT(0x10, m.look.left.r);
  m = parseLookMsg("sleep_look",
                   "\"kind\":\"thinking\",\"color\":\"#2ee6e6\","
                   "\"anim\":{\"size\":1,\"speed\":1,\"detail\":0.55}");
  TEST_ASSERT_TRUE(m.type == Msg::SleepLook);
  TEST_ASSERT_TRUE(m.look.kind == eye::kThinking);
  m = parseLookMsg("look",
                   "\"kind\":\"excited\",\"color\":\"#2ee6e6\","
                   "\"anim\":{\"size\":0.5,\"speed\":3,\"detail\":3.5}");
  TEST_ASSERT_TRUE(m.type == Msg::Look);
}

void test_parse_look_missing_field() {
  using linkmsg::Msg;
  const char* const shapes[] = {
      "\"color\":\"#2ee6e6\",\"ms\":250,\"blinks\":true,\"left\":{}",  // no kind (and bad left)
      "\"kind\":\"shape\",\"ms\":250,\"blinks\":true,\"right\":null",  // no colour, no left
      "\"kind\":\"shape\",\"color\":\"#2ee6e6\",\"blinks\":true,\"right\":null",
      "\"kind\":\"thinking\",\"color\":\"#2ee6e6\"",  // no anim
      "\"kind\":\"thinking\",\"color\":\"#2ee6e6\",\"anim\":{\"size\":1,\"speed\":1}",
      "\"kind\":\"excited\",\"color\":\"#2ee6e6\",\"anim\":{\"speed\":1,\"detail\":2.2}",
  };
  for (const char* s : shapes) TEST_ASSERT_TRUE_MESSAGE(parseLookMsg("look", s).type == Msg::Bad, s);
  char buf[600];
  snprintf(buf, sizeof(buf), "\"kind\":\"shape\",\"color\":\"#2ee6e6\",\"ms\":250,\"left\":%s",
           kEyeDefault);  // no blinks
  TEST_ASSERT_TRUE(parseLookMsg("look", buf).type == Msg::Bad);
  snprintf(buf, sizeof(buf), "\"kind\":\"shape\",\"color\":\"#2ee6e6\",\"blinks\":true,\"left\":%s",
           kEyeDefault);  // no ms
  TEST_ASSERT_TRUE(parseLookMsg("look", buf).type == Msg::Bad);
  // Each of the eye's 11 fields is required, in left and in a given right.
  const char* const keys[] = {"upper", "lower", "radius", "thickness", "gaze_x", "gaze_y",
                              "tilt",  "fill",  "cut",    "cut_x",     "cut_y"};
  for (const char* k : keys) {
    char eyeBuf[400];
    char needle[24];
    snprintf(needle, sizeof(needle), "\"%s\":", k);
    const char* at = strstr(kEyeDefault, needle);
    const char* end = at;
    while (*end != ',' && *end != '}') end++;
    if (*end == ',') end++;  // drop the comma after it too
    snprintf(eyeBuf, sizeof(eyeBuf), "%.*s%s", static_cast<int>(at - kEyeDefault), kEyeDefault,
             end);
    if (eyeBuf[strlen(eyeBuf) - 2] == ',') {  // cut_y was last: no trailing comma
      eyeBuf[strlen(eyeBuf) - 2] = '}';
      eyeBuf[strlen(eyeBuf) - 1] = '\0';
    }
    TEST_ASSERT_TRUE_MESSAGE(parseShape(eyeBuf).type == Msg::Bad, k);
    TEST_ASSERT_TRUE_MESSAGE(parseShape(kEyeDefault, eyeBuf).type == Msg::Bad, k);
  }
  // A missing right counts as null, as the server's check_look allows.
  snprintf(buf, sizeof(buf),
           "\"kind\":\"shape\",\"color\":\"#2ee6e6\",\"ms\":250,\"blinks\":true,\"left\":%s",
           kEyeDefault);
  linkmsg::Parsed m = parseLookMsg("look", buf);
  TEST_ASSERT_TRUE(m.type == Msg::Look);
  TEST_ASSERT_FALSE(m.look.hasRight);
}

void test_parse_look_out_of_range() {
  using linkmsg::Msg;
  struct Bad {
    const char* key;
    const char* value;
  };
  const Bad bad[] = {{"upper", "-1.01"},  {"lower", "1.01"},  {"radius", "19.99"},
                     {"radius", "90.01"}, {"thickness", "1"}, {"thickness", "31"},
                     {"gaze_x", "-61"},   {"gaze_y", "60.5"}, {"tilt", "0.81"},
                     {"fill", "-0.01"},   {"cut", "1.01"},    {"cut_x", "-2"},
                     {"cut_y", "1.5"},    {"upper", "true"},  {"radius", "\"70\""},
                     {"fill", "null"},    {"cut", "[0]"}};
  for (const Bad& b : bad) {
    TEST_ASSERT_TRUE_MESSAGE(parseShape(eyeWith(b.key, b.value)).type == Msg::Bad, b.key);
  }
  TEST_ASSERT_TRUE(parseShape(kEyeDefault, eyeWith("radius", "91")).type == Msg::Bad);
  TEST_ASSERT_TRUE(parseShape(kEyeDefault, "\"left\"").type == Msg::Bad);  // not an object
  // ms: a whole number 0..2000.
  TEST_ASSERT_TRUE(parseShape(kEyeDefault, "null", "\"#2ee6e6\"", "2001").type == Msg::Bad);
  TEST_ASSERT_TRUE(parseShape(kEyeDefault, "null", "\"#2ee6e6\"", "-1").type == Msg::Bad);
  TEST_ASSERT_TRUE(parseShape(kEyeDefault, "null", "\"#2ee6e6\"", "250.5").type == Msg::Bad);
  TEST_ASSERT_TRUE(parseShape(kEyeDefault, "null", "\"#2ee6e6\"", "\"250\"").type == Msg::Bad);
  TEST_ASSERT_TRUE(parseShape(kEyeDefault, "null", "\"#2ee6e6\"", "0").type == Msg::Look);
  TEST_ASSERT_TRUE(parseShape(kEyeDefault, "null", "\"#2ee6e6\"", "250.0").type == Msg::Look);
  // blinks: a real bool.
  TEST_ASSERT_TRUE(
      parseShape(kEyeDefault, "null", "\"#2ee6e6\"", "250", "1").type == Msg::Bad);
  // Animations.
  const char* const anims[] = {
      "\"kind\":\"thinking\",\"color\":\"#2ee6e6\",\"anim\":{\"size\":1,\"speed\":1,\"detail\":1.21}",
      "\"kind\":\"thinking\",\"color\":\"#2ee6e6\",\"anim\":{\"size\":1,\"speed\":1,\"detail\":14}",
      "\"kind\":\"surprised\",\"color\":\"#2ee6e6\",\"anim\":{\"size\":1,\"speed\":1,\"detail\":3}",
      "\"kind\":\"excited\",\"color\":\"#2ee6e6\",\"anim\":{\"size\":1,\"speed\":1,\"detail\":3.6}",
      "\"kind\":\"excited\",\"color\":\"#2ee6e6\",\"anim\":{\"size\":0.4,\"speed\":1,\"detail\":2.2}",
      "\"kind\":\"excited\",\"color\":\"#2ee6e6\",\"anim\":{\"size\":1,\"speed\":3.1,\"detail\":2.2}",
      "\"kind\":\"excited\",\"color\":\"#2ee6e6\",\"anim\":{\"size\":1,\"speed\":false,\"detail\":2.2}",
      "\"kind\":\"excited\",\"color\":\"#2ee6e6\",\"anim\":[1,1,2.2]",
  };
  for (const char* a : anims) TEST_ASSERT_TRUE_MESSAGE(parseLookMsg("look", a).type == Msg::Bad, a);
}

void test_parse_look_bad_colour_and_kind() {
  using linkmsg::Msg;
  const char* const colours[] = {"\"2ee6e6\"",  "\"#2ee6e\"", "\"#2ee6e6f\"", "\"#2ee6eg\"",
                                 "\"#2EE6E 6\"", "\"\"",      "null",         "3073766",
                                 "\"cyan\""};
  for (const char* c : colours) {
    TEST_ASSERT_TRUE_MESSAGE(parseShape(kEyeDefault, "null", c).type == Msg::Bad, c);
  }
  const char* const kinds[] = {"\"kind\":\"sparkle\",\"color\":\"#2ee6e6\",\"anim\":{\"size\":1,\"speed\":1,\"detail\":1}",
                               "\"kind\":\"Shape\",\"color\":\"#2ee6e6\"",
                               "\"kind\":1,\"color\":\"#2ee6e6\"",
                               "\"kind\":null,\"color\":\"#2ee6e6\""};
  for (const char* k : kinds) TEST_ASSERT_TRUE_MESSAGE(parseLookMsg("look", k).type == Msg::Bad, k);
  TEST_ASSERT_TRUE(parseLookMsg("sleep_look", "\"kind\":\"sparkle\"").type == Msg::Bad);
}

void test_parse_look_nan_and_inf() {
  using linkmsg::Msg;
  // JSON has no NaN or Infinity (ArduinoJson refuses them), and a number too big for a float
  // becomes inf, which is refused.
  const char* const values[] = {"NaN", "nan", "Infinity", "-Infinity", "1e39", "-1e39", "1e400"};
  for (const char* v : values) {
    TEST_ASSERT_TRUE_MESSAGE(parseShape(eyeWith("gaze_x", v)).type == Msg::Bad, v);
    TEST_ASSERT_TRUE_MESSAGE(parseShape(kEyeDefault, "null", "\"#2ee6e6\"", v).type == Msg::Bad, v);
    char buf[200];
    snprintf(buf, sizeof(buf),
             "\"kind\":\"thinking\",\"color\":\"#2ee6e6\",\"anim\":{\"size\":1,\"speed\":%s,"
             "\"detail\":0.55}",
             v);
    TEST_ASSERT_TRUE_MESSAGE(parseLookMsg("look", buf).type == Msg::Bad, v);
  }
}

// The server keeps every look well under 1 KB (about 505 bytes at most); a 1 KB one, with
// both eyes given and long numbers, still parses here.
void test_parse_look_1kb() {
  const char eye1[] =
      "{\"upper\":-0.123456789012345,\"lower\":0.123456789012345,\"radius\":70.1234567890123,"
      "\"thickness\":14.1234567890123,\"gaze_x\":-12.1234567890123,\"gaze_y\":12.1234567890123,"
      "\"tilt\":0.312345678901234,\"fill\":0.512345678901234,\"cut\":0.412345678901234,"
      "\"cut_x\":-0.12345678901234,\"cut_y\":0.123456789012345}";
  const char format[] =
      "{\"type\":\"look\",\"kind\":\"shape\",\"color\":\"#2ee6e6\",\"ms\":2000,"
      "\"blinks\":false,\"left\":%s,\"right\":%s,\"padding\":\"%s\"}";
  char buf[1300];
  const int base = snprintf(buf, sizeof(buf), format, eye1, eye1, "");
  char padding[1100];
  const int n = base < 1024 ? 1024 - base : 0;  // exactly 1 KB with the padding
  memset(padding, 'x', n);
  padding[n] = '\0';
  snprintf(buf, sizeof(buf), format, eye1, eye1, padding);
  TEST_ASSERT_EQUAL_UINT32(1024, strlen(buf));
  const linkmsg::Parsed m = parse(buf);
  TEST_ASSERT_TRUE(m.type == linkmsg::Msg::Look);
  TEST_ASSERT_TRUE(m.look.hasRight);
  TEST_ASSERT_FLOAT_WITHIN(1e-5f, 0.312345678f, m.look.right.tilt);
}

void test_colour_lerp() {
  eye::Params a, b;
  eye::setColor(b, 0xFF, 0x00, 0x80);
  const eye::Params mid = eye::lerp(a, b, 0.5f);
  TEST_ASSERT_EQUAL_FLOAT((0x2E + 0xFF) / 2.0f, mid.r);
  TEST_ASSERT_EQUAL_FLOAT(0xE6 / 2.0f, mid.g);
  TEST_ASSERT_EQUAL_FLOAT((0xE6 + 0x80) / 2.0f, mid.b);
  TEST_ASSERT_FALSE(eye::same(a, b));  // a colour change alone redraws
  TEST_ASSERT_EQUAL_HEX16(0x2F3C, eye::rgb565(a));
  TEST_ASSERT_EQUAL_HEX16(0xF810, eye::rgb565(b));
  eye::Params white, black;
  eye::setColor(white, 255, 255, 255);
  eye::setColor(black, 0, 0, 0);
  TEST_ASSERT_EQUAL_HEX16(0xFFFF, eye::rgb565(white));
  TEST_ASSERT_EQUAL_HEX16(0x0000, eye::rgb565(black));
  // A blink keeps the colour.
  TEST_ASSERT_EQUAL_FLOAT(255.0f, eye::closedLike(b).r);
}

struct Pt {
  float x, y;
};

// Checks drawLid's 17 points (eye::lidPoint) against server/tests/fixtures/eye_geometry.json.
void checkLid(const eye::Params& p, float bulge, const Pt (&want)[17]) {
  for (int i = 0; i <= eye::kLidSegments; i++) {
    float x, y;
    eye::lidPoint(p, bulge, i, &x, &y);
    TEST_ASSERT_FLOAT_WITHIN(0.01f, want[i].x, x);
    TEST_ASSERT_FLOAT_WITHIN(0.01f, want[i].y, y);
  }
}

void test_lid_point_default() {
  const Pt upper[17] = {{30.0f, 100.0f},     {31.345f, 86.3437f},   {35.3284f, 73.2122f},
                        {41.7971f, 61.1101f},  {50.5025f, 50.5025f},  {61.1101f, 41.7971f},
                        {73.2122f, 35.3284f},  {86.3437f, 31.345f},   {100.0f, 30.0f},
                        {113.6563f, 31.345f},  {126.7878f, 35.3284f}, {138.8899f, 41.7971f},
                        {149.4975f, 50.5025f}, {158.2029f, 61.1101f}, {164.6716f, 73.2122f},
                        {168.655f, 86.3437f},  {170.0f, 100.0f}};
  const Pt lower[17] = {{30.0f, 100.0f},      {31.345f, 113.6563f},  {35.3284f, 126.7878f},
                        {41.7971f, 138.8899f},  {50.5025f, 149.4975f}, {61.1101f, 158.2029f},
                        {73.2122f, 164.6716f},  {86.3437f, 168.655f},  {100.0f, 170.0f},
                        {113.6563f, 168.655f},  {126.7878f, 164.6716f}, {138.8899f, 158.2029f},
                        {149.4975f, 149.4975f}, {158.2029f, 138.8899f}, {164.6716f, 126.7878f},
                        {168.655f, 113.6563f},  {170.0f, 100.0f}};
  const linkmsg::Parsed m = parseShape(kEyeDefault);
  TEST_ASSERT_TRUE(m.type == linkmsg::Msg::Look);
  for (const eye::Params& p : {m.look.left, eye::rightOf(m.look)}) {
    checkLid(p, p.upper, upper);
    checkLid(p, p.lower, lower);
  }
}

// "sad": upper -0.55, lower 0.55, gaze_y 12, tilt 0.35 (fitInSprite leaves it where it is).
void test_lid_point_sad_with_tilt() {
  const Pt leftUpper[17] = {
      {34.2439f, 136.0028f}, {32.9319f, 128.486f},  {34.1973f, 120.3357f}, {37.9914f, 111.865f},
      {44.1685f, 103.3995f}, {52.4912f, 95.2645f},  {62.6396f, 87.7726f},  {74.2237f, 81.2118f},
      {86.7984f, 75.8342f},  {99.8805f, 71.8463f},  {112.9671f, 69.4016f}, {125.5554f, 68.5939f},
      {137.1617f, 69.4543f}, {147.3398f, 71.9497f}, {155.6987f, 75.9842f}, {161.9171f, 81.4028f},
      {165.7561f, 87.9972f}};
  const Pt leftLower[17] = {
      {34.2439f, 136.0028f}, {38.0829f, 142.5972f},  {44.3013f, 148.0158f}, {52.6602f, 152.0503f},
      {62.8383f, 154.5457f}, {74.4446f, 155.4061f},  {87.0329f, 154.5984f}, {100.1195f, 152.1537f},
      {113.2016f, 148.1658f}, {125.7763f, 142.7882f}, {137.3604f, 136.2274f}, {147.5088f, 128.7355f},
      {155.8315f, 120.6005f}, {162.0086f, 112.135f}, {165.8027f, 103.6643f}, {167.0681f, 95.514f},
      {165.7561f, 87.9972f}};
  const Pt rightUpper[17] = {
      {34.2439f, 87.9972f},  {38.0829f, 81.4028f},  {44.3013f, 75.9842f},  {52.6602f, 71.9497f},
      {62.8383f, 69.4543f},  {74.4446f, 68.5939f},  {87.0329f, 69.4016f},  {100.1195f, 71.8463f},
      {113.2016f, 75.8342f}, {125.7763f, 81.2118f}, {137.3604f, 87.7726f}, {147.5088f, 95.2645f},
      {155.8315f, 103.3995f}, {162.0086f, 111.865f}, {165.8027f, 120.3357f}, {167.0681f, 128.486f},
      {165.7561f, 136.0028f}};
  const Pt rightLower[17] = {
      {34.2439f, 87.9972f},  {32.9319f, 95.514f},   {34.1973f, 103.6643f}, {37.9914f, 112.135f},
      {44.1685f, 120.6005f}, {52.4912f, 128.7355f}, {62.6396f, 136.2274f}, {74.2237f, 142.7882f},
      {86.7984f, 148.1658f}, {99.8805f, 152.1537f}, {112.9671f, 154.5984f}, {125.5554f, 155.4061f},
      {137.1617f, 154.5457f}, {147.3398f, 152.0503f}, {155.6987f, 148.0158f}, {161.9171f, 142.5972f},
      {165.7561f, 136.0028f}};
  const linkmsg::Parsed m = parseShape(
      "{\"upper\":-0.55,\"lower\":0.55,\"radius\":70,\"thickness\":14,\"gaze_x\":0,"
      "\"gaze_y\":12,\"tilt\":0.35,\"fill\":0,\"cut\":0,\"cut_x\":0,\"cut_y\":0}");
  TEST_ASSERT_TRUE(m.type == linkmsg::Msg::Look);
  TEST_ASSERT_TRUE(eye::same(eye::presets::sad(), m.look.left));  // the firmware's own sad
  checkLid(m.look.left, m.look.left.upper, leftUpper);
  checkLid(m.look.left, m.look.left.lower, leftLower);
  const eye::Params right = eye::rightOf(m.look);  // mirrored: tilt -0.35
  checkLid(right, right.upper, rightUpper);
  checkLid(right, right.lower, rightLower);
}

void test_look_blob_round_trips() {
  char left[400];
  strcpy(left, eyeWith("cut_x", "0.45"));
  linkmsg::Parsed m = parseShape(left, eyeWith("gaze_y", "-20"), "\"#123456\"", "600", "false");
  TEST_ASSERT_TRUE(m.type == linkmsg::Msg::Look);
  uint8_t bytes[eye::kLookBlobSize];
  eye::packLook(m.look, bytes);
  eye::Look back;
  TEST_ASSERT_TRUE(eye::unpackLook(bytes, sizeof(bytes), &back));
  TEST_ASSERT_TRUE(back.kind == eye::kShape);
  TEST_ASSERT_TRUE(back.hasRight);
  TEST_ASSERT_FALSE(back.blinks);
  TEST_ASSERT_EQUAL_UINT16(600, back.ms);
  TEST_ASSERT_TRUE(eye::same(m.look.left, back.left));
  TEST_ASSERT_TRUE(eye::same(m.look.right, back.right));
  m = parseLookMsg("sleep_look",
                   "\"kind\":\"excited\",\"color\":\"#ff0000\","
                   "\"anim\":{\"size\":0.75,\"speed\":2,\"detail\":3}");
  eye::packLook(m.look, bytes);
  TEST_ASSERT_TRUE(eye::unpackLook(bytes, sizeof(bytes), &back));
  TEST_ASSERT_TRUE(back.kind == eye::kExcited);
  TEST_ASSERT_EQUAL_FLOAT(0.75f, back.anim.size);
  TEST_ASSERT_EQUAL_FLOAT(2.0f, back.anim.speed);
  TEST_ASSERT_EQUAL_FLOAT(3.0f, back.anim.detail);
  TEST_ASSERT_EQUAL_FLOAT(255.0f, back.left.r);
  // A different version, a short blob, a bad kind or an out-of-range number: refused.
  eye::Look untouched;
  untouched.ms = 123;
  back = untouched;
  bytes[0] = eye::kLookBlobVersion + 1;
  TEST_ASSERT_FALSE(eye::unpackLook(bytes, sizeof(bytes), &back));
  bytes[0] = eye::kLookBlobVersion;
  TEST_ASSERT_FALSE(eye::unpackLook(bytes, sizeof(bytes) - 1, &back));
  bytes[1] = eye::kLookKinds;
  TEST_ASSERT_FALSE(eye::unpackLook(bytes, sizeof(bytes), &back));
  bytes[1] = eye::kExcited;
  const float tooBig = 9;  // the excited detail is at most 3.5
  memcpy(bytes + eye::kLookBlobSize - 4, &tooBig, 4);
  TEST_ASSERT_FALSE(eye::unpackLook(bytes, sizeof(bytes), &back));
  TEST_ASSERT_EQUAL_UINT16(123, back.ms);
}

void test_build_hello_too_small() {
  char out[10];
  TEST_ASSERT_EQUAL_UINT32(0, linkmsg::buildHello(out, sizeof(out), "abcdefghijklmnop", "1"));
}

// --- Head poses from the server ---

head::Pose poseOf(float pan, float tilt, float speed) {
  head::Pose p;
  p.pan = pan;
  p.tilt = tilt;
  p.speed = speed;
  return p;
}

void test_pose_defaults_and_in_range_edges() {
  const head::Pose droop;
  TEST_ASSERT_EQUAL_FLOAT(0.0f, droop.pan);
  TEST_ASSERT_EQUAL_FLOAT(-15.0f, droop.tilt);
  TEST_ASSERT_EQUAL_FLOAT(90.0f, droop.speed);
  TEST_ASSERT_TRUE(head::inRange(droop));
  // Each field's edges are in; just past them is out (the server's expressions.HEAD_RANGES).
  TEST_ASSERT_TRUE(head::inRange(poseOf(-60, 0, 90)));
  TEST_ASSERT_TRUE(head::inRange(poseOf(60, 0, 90)));
  TEST_ASSERT_FALSE(head::inRange(poseOf(-60.01f, 0, 90)));
  TEST_ASSERT_FALSE(head::inRange(poseOf(60.01f, 0, 90)));
  TEST_ASSERT_TRUE(head::inRange(poseOf(0, -20, 90)));
  TEST_ASSERT_TRUE(head::inRange(poseOf(0, 20, 90)));
  TEST_ASSERT_FALSE(head::inRange(poseOf(0, -20.01f, 90)));
  TEST_ASSERT_FALSE(head::inRange(poseOf(0, 20.01f, 90)));
  TEST_ASSERT_TRUE(head::inRange(poseOf(0, 0, 20)));
  TEST_ASSERT_TRUE(head::inRange(poseOf(0, 0, 180)));
  TEST_ASSERT_FALSE(head::inRange(poseOf(0, 0, 19.99f)));
  TEST_ASSERT_FALSE(head::inRange(poseOf(0, 0, 180.01f)));
  TEST_ASSERT_FALSE(head::inRange(poseOf(0, 0, 0)));
  const float bad[] = {NAN, INFINITY, -INFINITY};
  for (float v : bad) {
    TEST_ASSERT_FALSE(head::inRange(poseOf(v, 0, 90)));
    TEST_ASSERT_FALSE(head::inRange(poseOf(0, v, 90)));
    TEST_ASSERT_FALSE(head::inRange(poseOf(0, 0, v)));
  }
}

// A pose message: `fields` follows {"type":..., e.g. "\"pan\":0,...".
linkmsg::Parsed parsePoseMsg(const char* type, const char* fields) {
  char buf[200];
  snprintf(buf, sizeof(buf), "{\"type\":\"%s\",%s}", type, fields);
  return parse(buf);
}

void test_parse_pose_good() {
  using linkmsg::Msg;
  linkmsg::Parsed m = parsePoseMsg("pose", "\"pan\":10,\"tilt\":8,\"speed\":90");
  TEST_ASSERT_TRUE(m.type == Msg::Pose);
  TEST_ASSERT_EQUAL_FLOAT(10.0f, m.pose.pan);
  TEST_ASSERT_EQUAL_FLOAT(8.0f, m.pose.tilt);
  TEST_ASSERT_EQUAL_FLOAT(90.0f, m.pose.speed);
  // Floats, the edges, and keys it doesn't use are ignored.
  m = parsePoseMsg("pose", "\"pan\":-60,\"tilt\":-12.5,\"speed\":180.0,\"extra\":\"x\"");
  TEST_ASSERT_TRUE(m.type == Msg::Pose);
  TEST_ASSERT_EQUAL_FLOAT(-60.0f, m.pose.pan);
  TEST_ASSERT_EQUAL_FLOAT(-12.5f, m.pose.tilt);
  TEST_ASSERT_EQUAL_FLOAT(180.0f, m.pose.speed);
  m = parsePoseMsg("sleep_pose", "\"pan\":0,\"tilt\":-15,\"speed\":20");
  TEST_ASSERT_TRUE(m.type == Msg::SleepPose);
  TEST_ASSERT_EQUAL_FLOAT(-15.0f, m.pose.tilt);
  TEST_ASSERT_EQUAL_FLOAT(20.0f, m.pose.speed);
}

void test_parse_pose_missing_field() {
  using linkmsg::Msg;
  const char* const bodies[] = {
      "\"tilt\":0,\"speed\":90", "\"pan\":0,\"speed\":90", "\"pan\":0,\"tilt\":0",
      "\"x\":1",
  };
  for (const char* b : bodies) {
    TEST_ASSERT_TRUE_MESSAGE(parsePoseMsg("pose", b).type == Msg::Bad, b);
    TEST_ASSERT_TRUE_MESSAGE(parsePoseMsg("sleep_pose", b).type == Msg::Bad, b);
  }
}

void test_parse_pose_out_of_range_and_bad_types() {
  using linkmsg::Msg;
  const char* const bodies[] = {
      "\"pan\":-61,\"tilt\":0,\"speed\":90",   "\"pan\":61,\"tilt\":0,\"speed\":90",
      "\"pan\":0,\"tilt\":-21,\"speed\":90",   "\"pan\":0,\"tilt\":21,\"speed\":90",
      "\"pan\":0,\"tilt\":0,\"speed\":19",     "\"pan\":0,\"tilt\":0,\"speed\":181",
      "\"pan\":true,\"tilt\":0,\"speed\":90",  "\"pan\":0,\"tilt\":\"0\",\"speed\":90",
      "\"pan\":0,\"tilt\":0,\"speed\":null",   "\"pan\":[0],\"tilt\":0,\"speed\":90",
      "\"pan\":1e999,\"tilt\":0,\"speed\":90", "\"pan\":0,\"tilt\":-1e999,\"speed\":90",
      "\"pan\":0,\"tilt\":0,\"speed\":1e39",   "\"pan\":NaN,\"tilt\":0,\"speed\":90",
      "\"pan\":0,\"tilt\":Infinity,\"speed\":90",
  };
  for (const char* b : bodies) {
    TEST_ASSERT_TRUE_MESSAGE(parsePoseMsg("pose", b).type == Msg::Bad, b);
    TEST_ASSERT_TRUE_MESSAGE(parsePoseMsg("sleep_pose", b).type == Msg::Bad, b);
  }
  // A bad pose leaves the parsed pose at its default.
  linkmsg::Parsed m = parsePoseMsg("pose", "\"pan\":61,\"tilt\":0,\"speed\":90");
  TEST_ASSERT_EQUAL_FLOAT(0.0f, m.pose.pan);
  TEST_ASSERT_EQUAL_FLOAT(-15.0f, m.pose.tilt);
}

void test_pose_blob_round_trips() {
  TEST_ASSERT_EQUAL_UINT32(13, head::kPoseBlobSize);
  uint8_t bytes[head::kPoseBlobSize];
  head::packPose(poseOf(-42.5f, 17.25f, 33), bytes);
  TEST_ASSERT_EQUAL_UINT8(head::kPoseBlobVersion, bytes[0]);
  head::Pose back = poseOf(1, 2, 30);
  TEST_ASSERT_TRUE(head::unpackPose(bytes, sizeof(bytes), &back));
  TEST_ASSERT_EQUAL_FLOAT(-42.5f, back.pan);
  TEST_ASSERT_EQUAL_FLOAT(17.25f, back.tilt);
  TEST_ASSERT_EQUAL_FLOAT(33.0f, back.speed);
  // A different version, a wrong size or an out-of-range number: refused, `out` untouched.
  const head::Pose untouched = poseOf(1, 2, 30);
  back = untouched;
  bytes[0] = head::kPoseBlobVersion + 1;
  TEST_ASSERT_FALSE(head::unpackPose(bytes, sizeof(bytes), &back));
  bytes[0] = head::kPoseBlobVersion;
  TEST_ASSERT_FALSE(head::unpackPose(bytes, sizeof(bytes) - 1, &back));
  TEST_ASSERT_FALSE(head::unpackPose(bytes, sizeof(bytes) + 1, &back));
  const float tooFar = 61;  // pan is at most 60
  memcpy(bytes + 1, &tooFar, 4);
  TEST_ASSERT_FALSE(head::unpackPose(bytes, sizeof(bytes), &back));
  const float nan = NAN;
  memcpy(bytes + 1, &nan, 4);
  TEST_ASSERT_FALSE(head::unpackPose(bytes, sizeof(bytes), &back));
  TEST_ASSERT_EQUAL_FLOAT(1.0f, back.pan);
  TEST_ASSERT_EQUAL_FLOAT(2.0f, back.tilt);
  TEST_ASSERT_EQUAL_FLOAT(30.0f, back.speed);
}

void test_hold_moves_at_once_when_not_busy() {
  head::Hold h;
  TEST_ASSERT_FALSE(h.has);
  TEST_ASSERT_TRUE(h.offer(poseOf(10, 8, 90)));
  TEST_ASSERT_TRUE(h.has);
  TEST_ASSERT_EQUAL_FLOAT(10.0f, h.target.pan);
  // The mic stops without having been busy: nothing to apply.
  TEST_ASSERT_FALSE(h.mic(false, false));
}

void test_hold_keeps_the_newest_while_busy() {
  head::Hold h;
  TEST_ASSERT_FALSE(h.mic(true, false));  // the mic starts streaming, nothing moving
  TEST_ASSERT_FALSE(h.offer(poseOf(10, 8, 90)));
  TEST_ASSERT_FALSE(h.offer(poseOf(-20, 5, 60)));  // the newest wins
  TEST_ASSERT_FALSE(h.mic(true, false));           // busy -> busy: no change
  TEST_ASSERT_TRUE(h.mic(false, false));           // the mic stops: apply it
  TEST_ASSERT_EQUAL_FLOAT(-20.0f, h.target.pan);
  TEST_ASSERT_EQUAL_FLOAT(5.0f, h.target.tilt);
  TEST_ASSERT_EQUAL_FLOAT(60.0f, h.target.speed);
  TEST_ASSERT_FALSE(h.mic(false, false));  // only once
  TEST_ASSERT_TRUE(h.offer(poseOf(0, 0, 90)));  // not busy again: moves at once
}

void test_hold_reapplies_a_move_cut_off() {
  head::Hold h;
  TEST_ASSERT_TRUE(h.offer(poseOf(30, 0, 90)));
  TEST_ASSERT_FALSE(h.mic(true, true));  // the mic starts mid-move: the servos freeze
  TEST_ASSERT_FALSE(h.mic(true, false));
  TEST_ASSERT_TRUE(h.mic(false, false));  // stopped: finish the move
  TEST_ASSERT_EQUAL_FLOAT(30.0f, h.target.pan);
  TEST_ASSERT_FALSE(h.mic(false, false));
}

void test_hold_skips_a_finished_move() {
  head::Hold h;
  TEST_ASSERT_TRUE(h.offer(poseOf(30, 0, 90)));
  TEST_ASSERT_FALSE(h.mic(true, false));  // the move had finished
  TEST_ASSERT_FALSE(h.mic(false, false));
  // And with no pose ever offered, a cut-off "move" has nothing to apply.
  head::Hold empty;
  TEST_ASSERT_FALSE(empty.mic(true, true));
  TEST_ASSERT_FALSE(empty.mic(false, false));
}

void test_axis_eased_move_and_settle() {
  servo::Axis a;
  uint32_t duty = 123;
  TEST_ASSERT_FALSE(a.update(1000, &duty));  // nothing to write before a move
  TEST_ASSERT_EQUAL_UINT32(123, duty);
  TEST_ASSERT_FALSE(a.moving(1000));
  a.moveTo(45, 60, 1000, 90);  // 45 degrees at 90 deg/s = 500 ms
  TEST_ASSERT_TRUE(a.moving(1000));
  TEST_ASSERT_TRUE(a.update(1250, &duty));
  TEST_ASSERT_EQUAL_FLOAT(22.5f, a.angle);
  TEST_ASSERT_EQUAL_UINT32(servo::pulseToDuty(servo::angleToPulseUs(22.5f)), duty);
  TEST_ASSERT_TRUE(a.update(1500, &duty));  // arrived: still driving for the settle
  TEST_ASSERT_EQUAL_FLOAT(45.0f, a.angle);
  TEST_ASSERT_EQUAL_UINT32(servo::pulseToDuty(servo::angleToPulseUs(45)), duty);
  TEST_ASSERT_FALSE(a.moving(1500));
  TEST_ASSERT_TRUE(a.update(1699, &duty));
  TEST_ASSERT_NOT_EQUAL(0, duty);
  TEST_ASSERT_TRUE(a.update(1700, &duty));  // 200 ms after arriving: rest
  TEST_ASSERT_EQUAL_UINT32(0, duty);
  TEST_ASSERT_FALSE(a.update(1800, &duty));  // and then nothing more to write
  TEST_ASSERT_EQUAL_FLOAT(45.0f, a.angle);
}

void test_axis_stop_keeps_angle() {
  servo::Axis a;
  uint32_t duty = 0;
  a.moveTo(-40, 60, 0, 80);  // 500 ms
  TEST_ASSERT_TRUE(a.update(250, &duty));
  TEST_ASSERT_EQUAL_FLOAT(-20.0f, a.angle);
  a.stop();
  TEST_ASSERT_FALSE(a.moving(260));
  TEST_ASSERT_TRUE(a.update(260, &duty));  // the stop is written: no pulses
  TEST_ASSERT_EQUAL_UINT32(0, duty);
  TEST_ASSERT_EQUAL_FLOAT(-20.0f, a.angle);  // where the last update left it
  TEST_ASSERT_FALSE(a.update(300, &duty));
  a.stop();  // stopping at rest writes nothing
  TEST_ASSERT_FALSE(a.update(310, &duty));
  // A new move starts from there.
  a.moveTo(20, 60, 1000, 80);  // 40 degrees at 80 deg/s = 500 ms
  TEST_ASSERT_TRUE(a.update(1000, &duty));
  TEST_ASSERT_EQUAL_FLOAT(-20.0f, a.angle);
  TEST_ASSERT_TRUE(a.update(1250, &duty));
  TEST_ASSERT_EQUAL_FLOAT(0.0f, a.angle);
}

void test_axis_jump_and_limit() {
  servo::Axis a;
  uint32_t duty = 0;
  a.jumpTo(-15, 20, 5000);
  TEST_ASSERT_FALSE(a.moving(5000));
  TEST_ASSERT_TRUE(a.update(5000, &duty));
  TEST_ASSERT_EQUAL_FLOAT(-15.0f, a.angle);
  TEST_ASSERT_EQUAL_UINT32(servo::pulseToDuty(servo::angleToPulseUs(-15)), duty);
  TEST_ASSERT_TRUE(a.update(5200, &duty));  // the settle still applies
  TEST_ASSERT_EQUAL_UINT32(0, duty);
  // Targets past the limit are clamped, both ways.
  a.jumpTo(75, 60, 6000);
  a.update(6000, &duty);
  TEST_ASSERT_EQUAL_FLOAT(60.0f, a.angle);
  a.moveTo(-90, 60, 7000, 180);
  a.update(8000, &duty);
  TEST_ASSERT_EQUAL_FLOAT(-60.0f, a.angle);
}

void test_axis_across_millis_wrap() {
  servo::Axis a;
  uint32_t duty = 0;
  const uint32_t start = 0xFFFFFE0Cu;  // 500 ms before millis() wraps
  a.moveTo(90, 90, start, 90);         // clamped to 90: 1 s
  TEST_ASSERT_TRUE(a.update(start + 500, &duty));
  TEST_ASSERT_EQUAL_FLOAT(45.0f, a.angle);
  TEST_ASSERT_TRUE(a.moving(start + 999));
  TEST_ASSERT_TRUE(a.update(start + 1000, &duty));
  TEST_ASSERT_FALSE(a.moving(start + 1000));
  TEST_ASSERT_TRUE(a.update(start + 1199, &duty));
  TEST_ASSERT_NOT_EQUAL(0, duty);
  TEST_ASSERT_TRUE(a.update(start + 1200, &duty));
  TEST_ASSERT_EQUAL_UINT32(0, duty);
}

void test_pose_blob_refuses_tilt_speed_and_inf() {
  head::Pose back = poseOf(1, 2, 30);
  const float cases[][3] = {
      {0, 21, 90},  {0, -21, 90},       {0, 0, 19},  {0, 0, 181},  // tilt, speed out of range
      {INFINITY, 0, 90}, {-INFINITY, 0, 90}, {0, INFINITY, 90}, {0, -INFINITY, 90},
      {0, 0, INFINITY},  {0, 0, -INFINITY}, {0, NAN, 90},  {0, 0, NAN},
  };
  for (const auto& c : cases) {
    uint8_t bytes[head::kPoseBlobSize];
    bytes[0] = head::kPoseBlobVersion;
    memcpy(bytes + 1, c, sizeof(c));
    TEST_ASSERT_FALSE(head::unpackPose(bytes, sizeof(bytes), &back));
  }
  TEST_ASSERT_EQUAL_FLOAT(1.0f, back.pan);
  TEST_ASSERT_EQUAL_FLOAT(2.0f, back.tilt);
  TEST_ASSERT_EQUAL_FLOAT(30.0f, back.speed);
}

void test_axis_stop_during_settle() {
  servo::Axis a;
  uint32_t duty = 0;
  a.moveTo(10, 60, 0, 100);  // 100 ms
  TEST_ASSERT_TRUE(a.update(100, &duty));  // arrived: the settle begins
  TEST_ASSERT_TRUE(a.update(150, &duty));
  TEST_ASSERT_NOT_EQUAL(0, duty);
  a.stop();  // within the 200 ms settle
  TEST_ASSERT_FALSE(a.moving(160));
  TEST_ASSERT_TRUE(a.update(160, &duty));
  TEST_ASSERT_EQUAL_UINT32(0, duty);
  TEST_ASSERT_EQUAL_FLOAT(10.0f, a.angle);
  TEST_ASSERT_FALSE(a.update(300, &duty));  // nothing more, not even the settle's end
  TEST_ASSERT_FALSE(a.update(400, &duty));
}

void test_axis_refuses_non_finite() {
  servo::Axis a;
  uint32_t duty = 0;
  a.moveTo(NAN, 60, 0, 90);
  a.moveTo(INFINITY, 60, 0, 90);
  a.moveTo(10, 60, 0, NAN);
  a.moveTo(10, 60, 0, INFINITY);
  a.jumpTo(NAN, 60, 0);
  a.jumpTo(-INFINITY, 60, 0);
  TEST_ASSERT_FALSE(a.moving(0));
  TEST_ASSERT_FALSE(a.update(10, &duty));  // nothing started
  TEST_ASSERT_EQUAL_FLOAT(0.0f, a.angle);
  // Mid-move, a bad target leaves the move as it was.
  a.moveTo(40, 60, 0, 80);  // 500 ms
  a.moveTo(NAN, 60, 100, 80);
  a.moveTo(20, 60, 100, NAN);
  TEST_ASSERT_TRUE(a.update(500, &duty));
  TEST_ASSERT_EQUAL_FLOAT(40.0f, a.angle);
  // clampAngle: a negative or NaN limit counts as 0, and a NaN angle becomes 0.
  TEST_ASSERT_EQUAL_FLOAT(0.0f, servo::clampAngle(10, -5));
  TEST_ASSERT_EQUAL_FLOAT(0.0f, servo::clampAngle(-10, -5));
  TEST_ASSERT_EQUAL_FLOAT(0.0f, servo::clampAngle(10, NAN));
  TEST_ASSERT_EQUAL_FLOAT(0.0f, servo::clampAngle(NAN, 60));
  TEST_ASSERT_EQUAL_FLOAT(60.0f, servo::clampAngle(INFINITY, 60));
  TEST_ASSERT_EQUAL_FLOAT(-60.0f, servo::clampAngle(-INFINITY, 60));
  TEST_ASSERT_EQUAL_UINT32(1500, servo::angleToPulseUs(NAN));
}

void test_look_for_emotion() {
  TEST_ASSERT_EQUAL_STRING("idle", lookForEmotion("neutral"));
  TEST_ASSERT_EQUAL_STRING("happy", lookForEmotion("happy"));
  TEST_ASSERT_EQUAL_STRING("sad", lookForEmotion("sad"));
  TEST_ASSERT_EQUAL_STRING("surprised", lookForEmotion("surprised"));
  TEST_ASSERT_EQUAL_STRING("sleep", lookForEmotion("sleepy"));
  TEST_ASSERT_EQUAL_STRING("skeptical", lookForEmotion("thinking"));
  TEST_ASSERT_EQUAL_STRING("up", lookForEmotion("curious"));
  TEST_ASSERT_EQUAL_STRING("idle", lookForEmotion("grumpy"));
  TEST_ASSERT_EQUAL_STRING("idle", lookForEmotion(nullptr));
}

void test_look_for_state() {
  TEST_ASSERT_EQUAL_STRING("idle", lookForState("idle", "happy"));
  TEST_ASSERT_EQUAL_STRING("listening", lookForState("listening", "happy"));
  TEST_ASSERT_EQUAL_STRING("thinking", lookForState("thinking", "happy"));
  TEST_ASSERT_EQUAL_STRING("happy", lookForState("speaking", "happy"));
  TEST_ASSERT_EQUAL_STRING("sad", lookForState("speaking", "sad"));
  TEST_ASSERT_EQUAL_STRING("sleep", lookForState("sleeping", "happy"));
  TEST_ASSERT_EQUAL_STRING("sleep", lookForState("", "happy"));
  TEST_ASSERT_EQUAL_STRING("sleep", lookForState(nullptr, nullptr));
}

void test_wake_window_mean() {
  wake::SlidingWindow w(4);
  TEST_ASSERT_EQUAL_FLOAT(0.25f, w.push(1.0f));  // missing values count as 0
  TEST_ASSERT_EQUAL_FLOAT(0.5f, w.push(1.0f));
  TEST_ASSERT_EQUAL_FLOAT(0.75f, w.push(1.0f));
  TEST_ASSERT_EQUAL_FLOAT(1.0f, w.push(1.0f));
  TEST_ASSERT_EQUAL_FLOAT(0.75f, w.push(0.0f));  // the oldest 1.0 drops out
  TEST_ASSERT_EQUAL_FLOAT(0.5f, w.push(0.0f));
  w.reset();
  TEST_ASSERT_EQUAL_FLOAT(0.0f, w.mean());
}

void test_wake_window_clamps() {
  wake::SlidingWindow w(2);
  TEST_ASSERT_EQUAL_FLOAT(0.5f, w.push(7.0f));    // clamped to 1
  TEST_ASSERT_EQUAL_FLOAT(0.5f, w.push(-3.0f));   // clamped to 0
  wake::SlidingWindow big(1000);
  TEST_ASSERT_EQUAL_UINT32(wake::kMaxWindow, big.size());
  wake::SlidingWindow none(0);
  TEST_ASSERT_EQUAL_UINT32(1, none.size());
  TEST_ASSERT_EQUAL_FLOAT(0.9f, none.push(0.9f));
}

void test_wake_detector_cutoff() {
  wake::Detector d(0.9f, 3);
  TEST_ASSERT_FALSE(d.step(1.0f, 100));  // mean 0.33
  TEST_ASSERT_FALSE(d.step(1.0f, 110));  // mean 0.67
  TEST_ASSERT_TRUE(d.step(1.0f, 120));   // mean 1.0
  TEST_ASSERT_EQUAL_FLOAT(1.0f, d.detectedScore());
  wake::Detector low(0.9f, 2);
  TEST_ASSERT_FALSE(low.step(0.85f, 0));
  TEST_ASSERT_FALSE(low.step(0.85f, 10));  // under the cutoff
}

void test_wake_detector_cooldown() {
  wake::Detector d(0.5f, 1, 2000);
  TEST_ASSERT_TRUE(d.step(1.0f, 1000));
  TEST_ASSERT_TRUE(d.cooling(1000));
  TEST_ASSERT_FALSE(d.step(1.0f, 1500));
  TEST_ASSERT_FALSE(d.step(1.0f, 2999));
  TEST_ASSERT_EQUAL_FLOAT(1.0f, d.score());  // the score stays live while cooling
  TEST_ASSERT_TRUE(d.step(1.0f, 3000));
}

void test_wake_detector_hold_off() {
  wake::Detector d(0.75f, 2, 2000);
  TEST_ASSERT_FALSE(d.step(1.0f, 0));  // mean 0.5
  d.holdOff(10);  // a state change: the window starts afresh, no trigger for 2 s
  TEST_ASSERT_FALSE(d.step(1.0f, 20));
  TEST_ASSERT_FALSE(d.step(1.0f, 2009));
  TEST_ASSERT_TRUE(d.step(1.0f, 2010));
}

void test_wake_detector_survives_millis_wrap() {
  wake::Detector d(0.5f, 1, 2000);
  TEST_ASSERT_TRUE(d.step(1.0f, 0xFFFFFF00u));
  TEST_ASSERT_FALSE(d.step(1.0f, 0x00000100u));  // 512 ms later, across the wrap
  TEST_ASSERT_TRUE(d.step(1.0f, 0x00000800u));   // 2304 ms later
}

void test_wake_quantize_feature() {
  // A typical microWakeWord input: scale 0.1015625 (26/256), zero point -128.
  TEST_ASSERT_EQUAL_INT8(-128, wake::quantizeFeature(0, 0.1015625f, -128));
  TEST_ASSERT_EQUAL_INT8(-28, wake::quantizeFeature(260, 0.1015625f, -128));  // 10.16 -> 100
  TEST_ASSERT_EQUAL_INT8(127, wake::quantizeFeature(5000, 0.1015625f, -128));  // saturates
  TEST_ASSERT_EQUAL_INT8(5, wake::quantizeFeature(26, 0.2f, 0));  // 1.015625/0.2 = 5.08
  TEST_ASSERT_EQUAL_INT8(-128, wake::quantizeFeature(100, 0.0f, -300));  // broken scale
}

void test_wake_dequantize() {
  TEST_ASSERT_EQUAL_FLOAT(0.5f, wake::dequantize(128, 1.0f / 256, 0));
  TEST_ASSERT_EQUAL_FLOAT(0.5f, wake::dequantize(0, 1.0f / 256, -128));
  TEST_ASSERT_EQUAL_FLOAT(0.0f, wake::dequantize(-200, 1.0f / 256, 0));  // clamped
  TEST_ASSERT_EQUAL_FLOAT(1.0f, wake::dequantize(300, 1.0f / 256, 0));
}


// --- Wake mode (W2): the pre-roll ring, the gate, the threshold, the messages.

// Frames of 2 samples, each filled with its own number, so a pop shows which one it was.
void pushFrame(FrameRing& r, int16_t v, bool* overwrote = nullptr) {
  const int16_t f[2] = {v, v};
  r.push(f, overwrote);
}

int16_t popFrame(FrameRing& r) {
  int16_t f[2] = {-1, -1};
  if (!r.pop(f)) return -1;
  TEST_ASSERT_EQUAL_INT16(f[0], f[1]);
  return f[0];
}

void test_pre_roll_order_and_seq() {
  int16_t store[3 * 2];
  FrameRing r(store, 3, 2);
  int16_t f[2] = {7, 7};
  TEST_ASSERT_EQUAL_UINT32(0, r.push(f));
  TEST_ASSERT_EQUAL_UINT32(1, r.push(f));
  TEST_ASSERT_EQUAL_UINT32(2u, r.count());
  TEST_ASSERT_EQUAL_UINT32(0, r.oldestSeq());
  TEST_ASSERT_EQUAL_UINT32(2, r.nextSeq());
  TEST_ASSERT_EQUAL_INT16(7, popFrame(r));
  TEST_ASSERT_EQUAL_UINT32(1, r.oldestSeq());
  TEST_ASSERT_EQUAL_INT16(7, popFrame(r));
  TEST_ASSERT_EQUAL_INT16(-1, popFrame(r));  // empty
}

void test_pre_roll_overwrites_oldest() {
  int16_t store[3 * 2];
  FrameRing r(store, 3, 2);
  bool lost = true;
  for (int16_t v = 10; v < 13; v++) {
    pushFrame(r, v, &lost);
    TEST_ASSERT_FALSE(lost);
  }
  pushFrame(r, 13, &lost);  // full: 10 goes
  TEST_ASSERT_TRUE(lost);
  pushFrame(r, 14, &lost);  // and 11
  TEST_ASSERT_TRUE(lost);
  TEST_ASSERT_EQUAL_UINT32(3u, r.count());
  TEST_ASSERT_EQUAL_UINT32(2, r.oldestSeq());  // frames 2, 3, 4 = values 12, 13, 14
  TEST_ASSERT_EQUAL_INT16(12, popFrame(r));
  TEST_ASSERT_EQUAL_INT16(13, popFrame(r));
  TEST_ASSERT_EQUAL_INT16(14, popFrame(r));
  TEST_ASSERT_EQUAL_INT16(-1, popFrame(r));
}

void test_pre_roll_keep_from() {
  int16_t store[5 * 2];
  FrameRing r(store, 5, 2);
  for (int16_t v = 0; v < 7; v++) pushFrame(r, v);  // holds 2..6 (seq = value)
  r.keepFrom(1);                                    // older than what's there: no change
  TEST_ASSERT_EQUAL_UINT32(5u, r.count());
  r.keepFrom(4);  // a detection while frame 3 was processed: keep 4 on
  TEST_ASSERT_EQUAL_UINT32(3u, r.count());
  TEST_ASSERT_EQUAL_UINT32(4, r.oldestSeq());
  pushFrame(r, 7);  // the reader carries on behind them
  TEST_ASSERT_EQUAL_INT16(4, popFrame(r));
  TEST_ASSERT_EQUAL_INT16(5, popFrame(r));
  TEST_ASSERT_EQUAL_INT16(6, popFrame(r));
  TEST_ASSERT_EQUAL_INT16(7, popFrame(r));
  for (int16_t v = 8; v < 11; v++) pushFrame(r, v);
  r.keepFrom(50);  // from the future: everything goes
  TEST_ASSERT_EQUAL_UINT32(0u, r.count());
  TEST_ASSERT_EQUAL_UINT32(11, r.nextSeq());
}

void test_pre_roll_clear_keeps_numbering() {
  int16_t store[4 * 2];
  FrameRing r(store, 4, 2);
  for (int16_t v = 0; v < 3; v++) pushFrame(r, v);
  r.clear();
  TEST_ASSERT_EQUAL_UINT32(0u, r.count());
  TEST_ASSERT_EQUAL_UINT32(3, r.oldestSeq());
  int16_t f[2] = {9, 9};
  TEST_ASSERT_EQUAL_UINT32(3, r.push(f));
  TEST_ASSERT_EQUAL_INT16(9, popFrame(r));
}

void test_pre_roll_seq_wraps() {
  int16_t store[4 * 2];
  FrameRing r(store, 4, 2, 0xFFFFFFFEu);
  for (int16_t v = 0; v < 4; v++) pushFrame(r, v);  // seq FFFFFFFE, FFFFFFFF, 0, 1
  TEST_ASSERT_EQUAL_UINT32(0xFFFFFFFEu, r.oldestSeq());
  r.keepFrom(0);  // across the wrap: drops the two before it
  TEST_ASSERT_EQUAL_UINT32(2u, r.count());
  TEST_ASSERT_EQUAL_INT16(2, popFrame(r));
  r.keepFrom(0xFFFFFFFFu);  // now in the past: no change
  TEST_ASSERT_EQUAL_UINT32(1u, r.count());
  TEST_ASSERT_EQUAL_INT16(3, popFrame(r));
}

void test_wake_gate_mic_by_state() {
  using wake::Mic;
  using wake::Server;
  wake::Gate g;
  g.setEnabled(true);
  TEST_ASSERT_TRUE(g.mic() == Mic::Off);  // no link
  g.onLink(true, 1000);
  TEST_ASSERT_TRUE(g.mic() == Mic::Off);  // no state yet
  g.onState(Server::Idle, 1000);
  TEST_ASSERT_TRUE(g.mic() == Mic::Wake);
  g.onState(Server::Listening, 2000);
  TEST_ASSERT_TRUE(g.mic() == Mic::Stream);
  g.onState(Server::Other, 3000);  // thinking, speaking
  TEST_ASSERT_TRUE(g.mic() == Mic::Off);
  g.onState(Server::Idle, 4000);
  g.setEnabled(false);
  TEST_ASSERT_TRUE(g.mic() == Mic::Off);
  g.onState(Server::Listening, 5000);  // push-to-talk works with the wake word off
  TEST_ASSERT_TRUE(g.mic() == Mic::Stream);
  g.onLink(false, 6000);
  TEST_ASSERT_TRUE(g.mic() == Mic::Off);
}

void test_wake_gate_hold_off_after_state_change() {
  wake::Gate g;
  g.setEnabled(true);
  g.onLink(true, 0);
  g.onState(wake::Server::Idle, 10000);
  TEST_ASSERT_FALSE(g.accepts(10000));
  TEST_ASSERT_FALSE(g.onDetection(11999));  // ignored: 1999 ms after the change
  TEST_ASSERT_TRUE(g.mic() == wake::Mic::Wake);
  TEST_ASSERT_TRUE(g.accepts(12000));
  g.onState(wake::Server::Idle, 12500);  // a repeated state counts as a change too
  TEST_ASSERT_FALSE(g.accepts(14000));
  TEST_ASSERT_TRUE(g.onDetection(14500));
  TEST_ASSERT_TRUE(g.pending());
  TEST_ASSERT_TRUE(g.mic() == wake::Mic::Hold);
  TEST_ASSERT_FALSE(g.onDetection(14600));  // not twice
}

void test_wake_gate_not_while_busy() {
  wake::Gate g;
  g.setEnabled(true);
  g.onLink(true, 0);
  g.onState(wake::Server::Other, 0);
  TEST_ASSERT_FALSE(g.onDetection(60000));  // thinking/speaking: never
  g.onState(wake::Server::Listening, 60000);
  TEST_ASSERT_FALSE(g.onDetection(90000));
  g.setEnabled(false);
  g.onState(wake::Server::Idle, 90000);
  TEST_ASSERT_FALSE(g.onDetection(99000));  // off
}

void test_wake_gate_answer() {
  using wake::Answer;
  wake::Gate g;
  g.setEnabled(true);
  g.onLink(true, 0);
  g.onState(wake::Server::Idle, 0);
  TEST_ASSERT_TRUE(g.onDetection(5000));
  TEST_ASSERT_TRUE(g.onState(wake::Server::Listening, 5300) == Answer::Listening);
  TEST_ASSERT_FALSE(g.pending());
  TEST_ASSERT_TRUE(g.mic() == wake::Mic::Stream);
  TEST_ASSERT_TRUE(g.onState(wake::Server::Other, 9000) == Answer::None);  // nothing pending
  g.onState(wake::Server::Idle, 20000);
  TEST_ASSERT_TRUE(g.onDetection(25000));
  // The server was busy and ignored it: any other state ends the wait.
  TEST_ASSERT_TRUE(g.onState(wake::Server::Idle, 25100) == Answer::Other);
  TEST_ASSERT_TRUE(g.mic() == wake::Mic::Wake);
  TEST_ASSERT_FALSE(g.accepts(26000));  // and a fresh hold-off
}

void test_wake_gate_expires() {
  wake::Gate g;
  g.setEnabled(true);
  g.onLink(true, 0);
  g.onState(wake::Server::Idle, 0);
  TEST_ASSERT_TRUE(g.onDetection(3000));
  TEST_ASSERT_FALSE(g.expire(4999));
  TEST_ASSERT_TRUE(g.mic() == wake::Mic::Hold);
  TEST_ASSERT_TRUE(g.expire(5000));
  TEST_ASSERT_FALSE(g.expire(5001));  // once
  TEST_ASSERT_TRUE(g.mic() == wake::Mic::Wake);
  TEST_ASSERT_FALSE(g.accepts(6999));  // hold-off from the expiry
  TEST_ASSERT_TRUE(g.accepts(7000));
}

void test_wake_gate_link_drop_clears_pending() {
  wake::Gate g;
  g.setEnabled(true);
  g.onLink(true, 0);
  g.onState(wake::Server::Idle, 0);
  TEST_ASSERT_TRUE(g.onDetection(3000));
  g.onLink(false, 3100);
  TEST_ASSERT_FALSE(g.pending());
  TEST_ASSERT_FALSE(g.expire(9000));
  g.onLink(true, 9000);
  TEST_ASSERT_TRUE(g.mic() == wake::Mic::Off);  // until the server says idle
}

void test_wake_gate_survives_millis_wrap() {
  wake::Gate g;
  g.setEnabled(true);
  g.onLink(true, 0xFFFFF000u);
  g.onState(wake::Server::Idle, 0xFFFFFF00u);
  TEST_ASSERT_FALSE(g.accepts(0x00000100u));  // 512 ms later
  TEST_ASSERT_TRUE(g.onDetection(0x00000800u));  // 2304 ms later
  TEST_ASSERT_FALSE(g.expire(0x00000800u + 1999));
  TEST_ASSERT_TRUE(g.expire(0x00000800u + 2000));
}

void test_wake_server_from_name() {
  TEST_ASSERT_TRUE(wake::serverFromName("idle") == wake::Server::Idle);
  TEST_ASSERT_TRUE(wake::serverFromName("listening") == wake::Server::Listening);
  TEST_ASSERT_TRUE(wake::serverFromName("thinking") == wake::Server::Other);
  TEST_ASSERT_TRUE(wake::serverFromName("sleeping") == wake::Server::Other);
  TEST_ASSERT_TRUE(wake::serverFromName(nullptr) == wake::Server::None);
}

void test_wake_parse_threshold() {
  uint8_t h = 0;
  TEST_ASSERT_TRUE(wake::parseThreshold("0.97", &h));
  TEST_ASSERT_EQUAL_UINT8(97, h);
  TEST_ASSERT_TRUE(wake::parseThreshold(".5", &h));
  TEST_ASSERT_EQUAL_UINT8(50, h);
  TEST_ASSERT_TRUE(wake::parseThreshold("0.99", &h));
  TEST_ASSERT_EQUAL_UINT8(99, h);
  TEST_ASSERT_TRUE(wake::parseThreshold("0.904", &h));  // rounded
  TEST_ASSERT_EQUAL_UINT8(90, h);
  h = 0;
  const char* bad[] = {"", "0.49", "1", "1.0", "0.995", "-0.9", "+0.9", "0.9x", "x", "nan",
                       "0.9.1", "9e-1", " 0.9", "."};
  for (const char* b : bad) {
    TEST_ASSERT_FALSE_MESSAGE(wake::parseThreshold(b, &h), b);
  }
  TEST_ASSERT_FALSE(wake::parseThreshold(nullptr, &h));
  TEST_ASSERT_EQUAL_UINT8(0, h);  // untouched on failure
  TEST_ASSERT_TRUE(wake::validThreshold(0.5f));
  TEST_ASSERT_TRUE(wake::validThreshold(0.99f));
  TEST_ASSERT_FALSE(wake::validThreshold(0.4f));
  TEST_ASSERT_FALSE(wake::validThreshold(NAN));
}

void test_parse_wake_config() {
  using linkmsg::Msg;
  linkmsg::Parsed m = parse("{\"type\":\"wake_config\",\"enabled\":true,\"threshold\":0.97}");
  TEST_ASSERT_TRUE(m.type == Msg::WakeConfig);
  TEST_ASSERT_TRUE(m.hasEnabled && m.enabled);
  TEST_ASSERT_TRUE(m.hasThreshold);
  TEST_ASSERT_FLOAT_WITHIN(1e-6f, 0.97f, m.threshold);
  m = parse("{\"type\":\"wake_config\",\"enabled\":false}");
  TEST_ASSERT_TRUE(m.type == Msg::WakeConfig);
  TEST_ASSERT_TRUE(m.hasEnabled && !m.enabled);
  TEST_ASSERT_FALSE(m.hasThreshold);
  m = parse("{\"type\":\"wake_config\",\"threshold\":0.5}");
  TEST_ASSERT_TRUE(m.type == Msg::WakeConfig);
  TEST_ASSERT_FALSE(m.hasEnabled);
  TEST_ASSERT_TRUE(m.hasThreshold);
  TEST_ASSERT_TRUE(parse("{\"type\":\"wake_config\",\"enabled\":\"yes\"}").type == Msg::Bad);
  TEST_ASSERT_TRUE(parse("{\"type\":\"wake_config\",\"enabled\":1}").type == Msg::Bad);
  TEST_ASSERT_TRUE(parse("{\"type\":\"wake_config\",\"threshold\":\"0.9\"}").type == Msg::Bad);
  TEST_ASSERT_TRUE(parse("{\"type\":\"wake_config\",\"threshold\":1.5}").type == Msg::Bad);
  TEST_ASSERT_TRUE(parse("{\"type\":\"wake_config\",\"threshold\":0.2}").type == Msg::Bad);
  TEST_ASSERT_TRUE(
      parse("{\"type\":\"wake_config\",\"enabled\":true,\"threshold\":2}").type == Msg::Bad);
}

void test_build_wake() {
  char out[48];
  const size_t n = linkmsg::buildWake(out, sizeof(out), 0.98765f);
  TEST_ASSERT_GREATER_THAN_UINT32(0, n);
  TEST_ASSERT_EQUAL_UINT32(strlen(out), n);
  JsonDocument doc;
  TEST_ASSERT_TRUE(deserializeJson(doc, out) == DeserializationError::Ok);
  TEST_ASSERT_EQUAL_STRING("wake", doc["type"].as<const char*>());
  TEST_ASSERT_FLOAT_WITHIN(1e-6f, 0.99f, doc["score"].as<float>());
  linkmsg::buildWake(out, sizeof(out), 1.7f);  // clamped
  deserializeJson(doc, out);
  TEST_ASSERT_FLOAT_WITHIN(1e-6f, 1.0f, doc["score"].as<float>());
  linkmsg::buildWake(out, sizeof(out), NAN);
  deserializeJson(doc, out);
  TEST_ASSERT_FLOAT_WITHIN(1e-6f, 0.0f, doc["score"].as<float>());
  TEST_ASSERT_EQUAL_UINT32(0, linkmsg::buildWake(out, 8, 0.5f));  // too small
  TEST_ASSERT_EQUAL_STRING("", out);
}

void test_mic_route_by_mode() {
  using microute::Dest;
  using microute::Mode;
  bool backlog = false;
  TEST_ASSERT_TRUE(microute::route(Mode::Off, true, 5, backlog) == Dest::Drop);
  TEST_ASSERT_TRUE(microute::route(Mode::Wake, true, 5, backlog) == Dest::History);
  TEST_ASSERT_TRUE(microute::route(Mode::Hold, true, 5, backlog) == Dest::Keep);
  TEST_ASSERT_TRUE(microute::route(Mode::Stream, true, 5, backlog) == Dest::Queue);  // no backlog
  // Without a pre-roll (no PSRAM): Wake and Hold have nowhere to keep audio.
  TEST_ASSERT_TRUE(microute::route(Mode::Wake, false, 0, backlog) == Dest::Drop);
  TEST_ASSERT_TRUE(microute::route(Mode::Hold, false, 0, backlog) == Dest::Drop);
  TEST_ASSERT_TRUE(microute::feedsEngine(Mode::Wake));
  TEST_ASSERT_FALSE(microute::feedsEngine(Mode::Hold));
  TEST_ASSERT_FALSE(microute::feedsEngine(Mode::Stream));
  TEST_ASSERT_FALSE(microute::feedsEngine(Mode::Off));
  TEST_ASSERT_TRUE(microute::mayPop(Mode::Stream));
  TEST_ASSERT_FALSE(microute::mayPop(Mode::Off));
  TEST_ASSERT_FALSE(microute::mayPop(Mode::Wake));
  TEST_ASSERT_FALSE(microute::mayPop(Mode::Hold));
}

void test_mic_route_backlog_drains_once() {
  using microute::Dest;
  using microute::Mode;
  bool backlog = true;
  // Kept audio waiting: live frames go behind it in the ring.
  TEST_ASSERT_TRUE(microute::route(Mode::Stream, true, 3, backlog) == Dest::Keep);
  TEST_ASSERT_TRUE(backlog);
  // Drained: to the queue, and the backlog is over for good.
  TEST_ASSERT_TRUE(microute::route(Mode::Stream, true, 0, backlog) == Dest::Queue);
  TEST_ASSERT_FALSE(backlog);
  TEST_ASSERT_TRUE(microute::route(Mode::Stream, true, 2, backlog) == Dest::Queue);
  backlog = true;
  TEST_ASSERT_TRUE(microute::route(Mode::Stream, false, 0, backlog) == Dest::Queue);  // no ring
  TEST_ASSERT_FALSE(backlog);
}

void test_mic_mode_change() {
  using microute::Mode;
  microute::Change c = microute::onModeChange(Mode::Hold, Mode::Stream);  // an answered wake
  TEST_ASSERT_TRUE(c.backlog);
  TEST_ASSERT_FALSE(c.clearRing);
  TEST_ASSERT_TRUE(c.resetQueue);
  c = microute::onModeChange(Mode::Wake, Mode::Stream);  // the PC key from idle
  TEST_ASSERT_FALSE(c.backlog);
  TEST_ASSERT_TRUE(c.clearRing);  // wake history is never sent
  TEST_ASSERT_TRUE(c.resetQueue);
  c = microute::onModeChange(Mode::Off, Mode::Stream);
  TEST_ASSERT_FALSE(c.backlog);
  TEST_ASSERT_TRUE(c.clearRing);
  c = microute::onModeChange(Mode::Stream, Mode::Off);  // listening ended
  TEST_ASSERT_FALSE(c.backlog);
  TEST_ASSERT_TRUE(c.resetQueue);  // no late frames
  c = microute::onModeChange(Mode::Wake, Mode::Hold);  // a detection: keep the ring
  TEST_ASSERT_FALSE(c.backlog);
  TEST_ASSERT_FALSE(c.clearRing);
  TEST_ASSERT_FALSE(c.resetQueue);
  c = microute::onModeChange(Mode::Hold, Mode::Wake);  // unanswered
  TEST_ASSERT_FALSE(c.backlog);
  TEST_ASSERT_FALSE(c.resetQueue);
}

void test_mic_keep_from_lead() {
  TEST_ASSERT_EQUAL_UINT32(100 + 1 - microute::kWakeLeadFrames, microute::keepFromSeq(100));
  TEST_ASSERT_EQUAL_UINT32(0xFFFFFFF6u, microute::keepFromSeq(4));  // 5 - 15, wrapped
  // With the ring: a detection while frame 40 was processed keeps 26 on (15 before 41).
  int16_t store[50 * 2];
  FrameRing r(store, 50, 2);
  for (int16_t v = 0; v < 45; v++) pushFrame(r, v);
  r.keepFrom(microute::keepFromSeq(40));
  TEST_ASSERT_EQUAL_UINT32(26, r.oldestSeq());
  TEST_ASSERT_EQUAL_UINT32(19u, r.count());
  // Right after a start, fewer frames than the lead: all are kept.
  FrameRing r2(store, 50, 2);
  for (int16_t v = 0; v < 5; v++) pushFrame(r2, v);
  r2.keepFrom(microute::keepFromSeq(3));
  TEST_ASSERT_EQUAL_UINT32(5u, r2.count());
}

// --- The chest display (timers) ---

void test_chest_format_clock() {
  char out[10];
  const struct {
    uint32_t secs;
    const char* text;
  } cases[] = {{0, "0:00"},         {5, "0:05"},        {899, "14:59"},
               {3599, "59:59"},     {3600, "1:00:00"},  {5399, "1:29:59"},
               {86400, "24:00:00"}};
  for (const auto& c : cases) {
    TEST_ASSERT_EQUAL_UINT32(strlen(c.text), chest::formatClock(c.secs, out, sizeof(out)));
    TEST_ASSERT_EQUAL_STRING(c.text, out);
  }
  // Too small (the NUL must fit): 0, and an empty string.
  TEST_ASSERT_EQUAL_UINT32(0, chest::formatClock(899, out, 5));
  TEST_ASSERT_EQUAL_STRING("", out);
  TEST_ASSERT_EQUAL_UINT32(0, chest::formatClock(3600, out, 7));
  TEST_ASSERT_EQUAL_UINT32(4, chest::formatClock(5, out, 5));  // "0:05" just fits
  TEST_ASSERT_EQUAL_UINT32(0, chest::formatClock(5, out, 0));
}

void test_chest_left_at() {
  TEST_ASSERT_EQUAL_UINT32(60, chest::leftAt(60, 1000, 1000));
  TEST_ASSERT_EQUAL_UINT32(60, chest::leftAt(60, 1000, 1999));
  TEST_ASSERT_EQUAL_UINT32(59, chest::leftAt(60, 1000, 2000));
  TEST_ASSERT_EQUAL_UINT32(0, chest::leftAt(60, 1000, 61000));
  TEST_ASSERT_EQUAL_UINT32(0, chest::leftAt(60, 1000, 500000));  // past zero
  TEST_ASSERT_EQUAL_UINT32(0, chest::leftAt(0, 1000, 1000));
  // Across the millis() wrap: 1000 ms before it, then 2000 ms after.
  TEST_ASSERT_EQUAL_UINT32(57, chest::leftAt(60, 0xFFFFFC18u, 2000));
}

void test_chest_label_ok() {
  TEST_ASSERT_TRUE(chest::labelOk(""));
  TEST_ASSERT_TRUE(chest::labelOk("pasta"));
  TEST_ASSERT_TRUE(chest::labelOk("Tea 2 go"));
  TEST_ASSERT_TRUE(chest::labelOk("abcdefghijklmnopqrst"));    // 20
  TEST_ASSERT_FALSE(chest::labelOk("abcdefghijklmnopqrstu"));  // 21
  TEST_ASSERT_FALSE(chest::labelOk("a<b"));
  TEST_ASSERT_FALSE(chest::labelOk("caf\xc3\xa9"));
  TEST_ASSERT_FALSE(chest::labelOk("tab\there"));
  TEST_ASSERT_FALSE(chest::labelOk(nullptr));
}

const char kChestTimer[] = "{\"left\":899,\"length\":900,\"label\":\"pasta\"}";
const char kChestPomo[] =
    "{\"left\":1499,\"phase\":\"work\",\"round\":2,\"rounds\":4,\"paused\":false}";

// A chest message with the given parts ("null" for none, nullptr to leave a key out).
linkmsg::Parsed parseChestMsg(const char* timer, const char* pomo, const char* flash) {
  char buf[400];
  int n = snprintf(buf, sizeof(buf), "{\"type\":\"chest\"");
  if (timer) n += snprintf(buf + n, sizeof(buf) - n, ",\"timer\":%s", timer);
  if (pomo) n += snprintf(buf + n, sizeof(buf) - n, ",\"pomodoro\":%s", pomo);
  if (flash) n += snprintf(buf + n, sizeof(buf) - n, ",\"flash\":%s", flash);
  snprintf(buf + n, sizeof(buf) - n, "}");
  return parse(buf);
}

void test_parse_chest_good() {
  using linkmsg::Msg;
  linkmsg::Parsed m = parseChestMsg(kChestTimer, kChestPomo, "null");
  TEST_ASSERT_TRUE(m.type == Msg::Chest);
  TEST_ASSERT_TRUE(m.chest.timer.on);
  TEST_ASSERT_EQUAL_UINT32(899, m.chest.timer.left);
  TEST_ASSERT_EQUAL_UINT32(900, m.chest.timer.length);
  TEST_ASSERT_EQUAL_STRING("pasta", m.chest.timer.label);
  TEST_ASSERT_TRUE(m.chest.pomo.on);
  TEST_ASSERT_EQUAL_UINT32(1499, m.chest.pomo.left);
  TEST_ASSERT_TRUE(m.chest.pomo.phase == chest::Phase::Work);
  TEST_ASSERT_EQUAL_UINT8(2, m.chest.pomo.round);
  TEST_ASSERT_EQUAL_UINT8(4, m.chest.pomo.rounds);
  TEST_ASSERT_FALSE(m.chest.pomo.paused);
  TEST_ASSERT_TRUE(m.chest.flash == chest::Flash::None);
  // The edges, the other phases and flashes, an empty label, and keys it doesn't use.
  m = parseChestMsg("{\"left\":86400,\"length\":86400,\"label\":\"\",\"x\":1}",
                    "{\"left\":0,\"phase\":\"short\",\"round\":8,\"rounds\":8,\"paused\":true}",
                    "\"timer\"");
  TEST_ASSERT_TRUE(m.type == Msg::Chest);
  TEST_ASSERT_EQUAL_UINT32(86400, m.chest.timer.left);
  TEST_ASSERT_EQUAL_STRING("", m.chest.timer.label);
  TEST_ASSERT_TRUE(m.chest.pomo.phase == chest::Phase::Short);
  TEST_ASSERT_TRUE(m.chest.pomo.paused);
  TEST_ASSERT_TRUE(m.chest.flash == chest::Flash::Timer);
  m = parseChestMsg("{\"left\":0,\"length\":1,\"label\":\"a\"}",
                    "{\"left\":9,\"phase\":\"long\",\"round\":1,\"rounds\":2,\"paused\":false}",
                    "\"pomodoro\"");
  TEST_ASSERT_TRUE(m.type == Msg::Chest);
  TEST_ASSERT_TRUE(m.chest.pomo.phase == chest::Phase::Long);
  TEST_ASSERT_TRUE(m.chest.flash == chest::Flash::Pomodoro);
}

void test_parse_chest_off_and_missing_parts() {
  using linkmsg::Msg;
  linkmsg::Parsed m = parseChestMsg("null", "null", "null");
  TEST_ASSERT_TRUE(m.type == Msg::Chest);
  TEST_ASSERT_FALSE(m.chest.timer.on);
  TEST_ASSERT_FALSE(m.chest.pomo.on);
  m = parseChestMsg(nullptr, nullptr, nullptr);  // all left out
  TEST_ASSERT_TRUE(m.type == Msg::Chest);
  TEST_ASSERT_FALSE(m.chest.timer.on);
  TEST_ASSERT_FALSE(m.chest.pomo.on);
  TEST_ASSERT_TRUE(m.chest.flash == chest::Flash::None);
  m = parseChestMsg(kChestTimer, nullptr, nullptr);
  TEST_ASSERT_TRUE(m.type == Msg::Chest);
  TEST_ASSERT_TRUE(m.chest.timer.on);
  TEST_ASSERT_FALSE(m.chest.pomo.on);
  m = parseChestMsg(nullptr, kChestPomo, nullptr);
  TEST_ASSERT_TRUE(m.type == Msg::Chest);
  TEST_ASSERT_FALSE(m.chest.timer.on);
  TEST_ASSERT_TRUE(m.chest.pomo.on);
}

void test_parse_chest_bad_timer() {
  using linkmsg::Msg;
  const char* const timers[] = {
      // A field missing.
      "{\"length\":900,\"label\":\"pasta\"}", "{\"left\":899,\"label\":\"pasta\"}",
      "{\"left\":899,\"length\":900}",
      // Out of range, or left past length.
      "{\"left\":-1,\"length\":900,\"label\":\"\"}", "{\"left\":86401,\"length\":86401,\"label\":\"\"}",
      "{\"left\":0,\"length\":0,\"label\":\"\"}", "{\"left\":901,\"length\":900,\"label\":\"\"}",
      "{\"left\":5000000000,\"length\":900,\"label\":\"\"}",
      // A float, a bool, a string, null.
      "{\"left\":1.5,\"length\":900,\"label\":\"\"}", "{\"left\":true,\"length\":900,\"label\":\"\"}",
      "{\"left\":\"1\",\"length\":900,\"label\":\"\"}", "{\"left\":1,\"length\":null,\"label\":\"\"}",
      "{\"left\":1,\"length\":900.0,\"label\":\"\"}", "{\"left\":1,\"length\":900,\"label\":5}",
      "{\"left\":1,\"length\":900,\"label\":true}",
      // A label too long or with a bad character.
      "{\"left\":1,\"length\":900,\"label\":\"abcdefghijklmnopqrstu\"}",
      "{\"left\":1,\"length\":900,\"label\":\"<b>\"}",
      "{\"left\":1,\"length\":900,\"label\":\"caf\\u00e9\"}",
      // Not an object.
      "5", "\"pasta\"", "[1]", "true",
  };
  for (const char* t : timers) {
    TEST_ASSERT_TRUE_MESSAGE(parseChestMsg(t, "null", "null").type == Msg::Bad, t);
  }
}

void test_parse_chest_bad_pomodoro_and_flash() {
  using linkmsg::Msg;
  const char* const pomos[] = {
      // A field missing.
      "{\"phase\":\"work\",\"round\":2,\"rounds\":4,\"paused\":false}",
      "{\"left\":1,\"round\":2,\"rounds\":4,\"paused\":false}",
      "{\"left\":1,\"phase\":\"work\",\"rounds\":4,\"paused\":false}",
      "{\"left\":1,\"phase\":\"work\",\"round\":2,\"paused\":false}",
      "{\"left\":1,\"phase\":\"work\",\"round\":2,\"rounds\":4}",
      // Out of range.
      "{\"left\":86401,\"phase\":\"work\",\"round\":2,\"rounds\":4,\"paused\":false}",
      "{\"left\":-1,\"phase\":\"work\",\"round\":2,\"rounds\":4,\"paused\":false}",
      "{\"left\":1,\"phase\":\"work\",\"round\":0,\"rounds\":4,\"paused\":false}",
      "{\"left\":1,\"phase\":\"work\",\"round\":5,\"rounds\":4,\"paused\":false}",
      "{\"left\":1,\"phase\":\"work\",\"round\":1,\"rounds\":1,\"paused\":false}",
      "{\"left\":1,\"phase\":\"work\",\"round\":1,\"rounds\":9,\"paused\":false}",
      // A bad phase.
      "{\"left\":1,\"phase\":\"nap\",\"round\":2,\"rounds\":4,\"paused\":false}",
      "{\"left\":1,\"phase\":\"Work\",\"round\":2,\"rounds\":4,\"paused\":false}",
      "{\"left\":1,\"phase\":1,\"round\":2,\"rounds\":4,\"paused\":false}",
      // A float, a bool, a string.
      "{\"left\":1.5,\"phase\":\"work\",\"round\":2,\"rounds\":4,\"paused\":false}",
      "{\"left\":1,\"phase\":\"work\",\"round\":true,\"rounds\":4,\"paused\":false}",
      "{\"left\":1,\"phase\":\"work\",\"round\":2,\"rounds\":\"4\",\"paused\":false}",
      "{\"left\":1,\"phase\":\"work\",\"round\":2,\"rounds\":4,\"paused\":0}",
      "{\"left\":1,\"phase\":\"work\",\"round\":2,\"rounds\":4,\"paused\":\"no\"}",
      // Not an object.
      "1", "[]", "false",
  };
  for (const char* p : pomos) {
    TEST_ASSERT_TRUE_MESSAGE(parseChestMsg("null", p, "null").type == Msg::Bad, p);
  }
  const char* const flashes[] = {"\"both\"", "\"Timer\"", "\"\"", "1", "true", "{}", "[]"};
  for (const char* f : flashes) {
    TEST_ASSERT_TRUE_MESSAGE(parseChestMsg("null", "null", f).type == Msg::Bad, f);
  }
  // A bad part leaves the parsed state off.
  const linkmsg::Parsed m = parseChestMsg(kChestTimer, "5", "null");
  TEST_ASSERT_FALSE(m.chest.timer.on);
}

void test_build_hello_has_chest() {
  char out[160];
  TEST_ASSERT_GREATER_THAN_UINT32(0, linkmsg::buildHello(out, sizeof(out), "t", "1"));
  TEST_ASSERT_NOT_NULL(strstr(out, "\"chest\":1"));
}

// Board helpers.
chest::State timerState(uint32_t left, uint32_t length, const char* label) {
  chest::State s;
  s.timer.on = true;
  s.timer.left = left;
  s.timer.length = length;
  strncpy(s.timer.label, label, sizeof(s.timer.label) - 1);
  return s;
}

chest::State pomoState(uint32_t left, chest::Phase phase, uint8_t round, uint8_t rounds,
                       bool paused) {
  chest::State s;
  s.pomo.on = true;
  s.pomo.left = left;
  s.pomo.phase = phase;
  s.pomo.round = round;
  s.pomo.rounds = rounds;
  s.pomo.paused = paused;
  return s;
}

void test_board_off() {
  chest::Board b;
  TEST_ASSERT_TRUE(b.view(0).off);
  b.apply(chest::State(), 1000);
  TEST_ASSERT_TRUE(b.view(1000).off);
  b.apply(timerState(60, 60, ""), 2000);
  TEST_ASSERT_FALSE(b.view(2000).off);
  b.clear();
  TEST_ASSERT_TRUE(b.view(2000).off);
  TEST_ASSERT_TRUE(b.view(2000) == chest::View());
}

void test_board_timer_only() {
  chest::Board b;
  b.apply(timerState(900, 900, "pasta"), 5000);
  chest::View v = b.view(5000);
  TEST_ASSERT_FALSE(v.off);
  TEST_ASSERT_EQUAL_STRING("15:00", v.big);
  TEST_ASSERT_EQUAL_STRING("pasta", v.title);
  TEST_ASSERT_EQUAL_STRING("", v.small);
  TEST_ASSERT_EQUAL_INT8(124, v.barPx);
  TEST_ASSERT_EQUAL_UINT8(0, v.dots);
  TEST_ASSERT_FALSE(v.invert);
  TEST_ASSERT_FALSE(v.bigHidden);
  TEST_ASSERT_FALSE(v.dim);
  TEST_ASSERT_EQUAL_STRING("15:00", b.view(5999).big);
  TEST_ASSERT_EQUAL_STRING("14:59", b.view(6000).big);
  v = b.view(5000 + 450000);
  TEST_ASSERT_EQUAL_STRING("7:30", v.big);
  TEST_ASSERT_EQUAL_INT8(62, v.barPx);  // half
  v = b.view(5000 + 900000);
  TEST_ASSERT_EQUAL_STRING("0:00", v.big);
  TEST_ASSERT_EQUAL_INT8(0, v.barPx);
  TEST_ASSERT_EQUAL_STRING("0:00", b.view(5000 + 2000000).big);  // stops at 0
  // No label: "TIMER".
  b.apply(timerState(30, 60, ""), 10);
  v = b.view(10);
  TEST_ASSERT_EQUAL_STRING("TIMER", v.title);
  TEST_ASSERT_EQUAL_STRING("0:30", v.big);
  TEST_ASSERT_EQUAL_INT8(62, v.barPx);
}

void test_board_pomodoro_only() {
  chest::Board b;
  b.apply(pomoState(1499, chest::Phase::Work, 2, 4, false), 0);
  chest::View v = b.view(0);
  TEST_ASSERT_EQUAL_STRING("24:59", v.big);
  TEST_ASSERT_EQUAL_STRING("WORK 2/4", v.title);
  TEST_ASSERT_EQUAL_INT8(-1, v.barPx);
  TEST_ASSERT_EQUAL_UINT8(4, v.dots);
  TEST_ASSERT_EQUAL_UINT8(2, v.dotsFilled);
  TEST_ASSERT_EQUAL_STRING("24:58", b.view(1000).big);
  b.apply(pomoState(300, chest::Phase::Short, 2, 4, false), 0);
  TEST_ASSERT_EQUAL_STRING("BREAK", b.view(0).title);
  b.apply(pomoState(900, chest::Phase::Long, 4, 6, false), 0);
  v = b.view(0);
  TEST_ASSERT_EQUAL_STRING("LONG BREAK", v.title);
  TEST_ASSERT_EQUAL_STRING("15:00", v.big);
  TEST_ASSERT_EQUAL_UINT8(6, v.dots);
  TEST_ASSERT_EQUAL_UINT8(4, v.dotsFilled);
}

void test_board_both() {
  chest::Board b;
  chest::State s = timerState(192, 300, "tea");
  s.pomo = pomoState(720, chest::Phase::Work, 1, 4, false).pomo;
  b.apply(s, 0);
  chest::View v = b.view(0);
  TEST_ASSERT_EQUAL_STRING("3:12", v.big);  // the timer is sooner
  TEST_ASSERT_EQUAL_STRING("tea", v.title);
  TEST_ASSERT_EQUAL_STRING("WORK 12:00", v.small);
  TEST_ASSERT_EQUAL_INT8(124 * 192 / 300, v.barPx);
  TEST_ASSERT_EQUAL_UINT8(0, v.dots);
  // The order changes: the pomodoro is big now, the timer small.
  s.timer.left = 900;
  s.timer.length = 900;
  s.timer.label[0] = '\0';
  s.pomo.left = 192;
  s.pomo.phase = chest::Phase::Short;
  b.apply(s, 0);
  v = b.view(0);
  TEST_ASSERT_EQUAL_STRING("3:12", v.big);
  TEST_ASSERT_EQUAL_STRING("BREAK", v.title);
  TEST_ASSERT_EQUAL_STRING("TIMER 15:00", v.small);
  TEST_ASSERT_EQUAL_INT8(-1, v.barPx);
  TEST_ASSERT_EQUAL_UINT8(4, v.dots);
  // A running timer beats a paused pomodoro, even one that's sooner.
  s.pomo.paused = true;
  s.pomo.phase = chest::Phase::Work;
  b.apply(s, 0);
  v = b.view(0);
  TEST_ASSERT_EQUAL_STRING("15:00", v.big);
  TEST_ASSERT_EQUAL_STRING("TIMER", v.title);
  TEST_ASSERT_EQUAL_STRING("PAUSED 3:12", v.small);
  TEST_ASSERT_EQUAL_STRING("PAUSED 3:12", b.view(5000).small);  // paused: no countdown
  TEST_ASSERT_FALSE(b.view(700).bigHidden);  // only a paused big blinks
}

void test_board_paused_blinks() {
  chest::Board b;
  b.apply(pomoState(600, chest::Phase::Work, 1, 4, true), 1000);
  chest::View v = b.view(1000);
  TEST_ASSERT_EQUAL_STRING("PAUSED", v.title);
  TEST_ASSERT_EQUAL_STRING("10:00", v.big);
  TEST_ASSERT_FALSE(v.bigHidden);
  TEST_ASSERT_FALSE(b.view(1599).bigHidden);
  TEST_ASSERT_TRUE(b.view(1600).bigHidden);  // the last 400 ms of each second
  TEST_ASSERT_TRUE(b.view(1999).bigHidden);
  TEST_ASSERT_FALSE(b.view(2000).bigHidden);
  TEST_ASSERT_EQUAL_STRING("10:00", b.view(60000).big);  // no countdown while paused
}

void test_board_flash() {
  chest::Board b;
  // Time's up on the timer: the timer is gone and the flash screen shows.
  chest::State s;
  s.flash = chest::Flash::Timer;
  b.apply(s, 1000);
  chest::View v = b.view(1000);
  TEST_ASSERT_FALSE(v.off);
  TEST_ASSERT_TRUE(v.invert);
  TEST_ASSERT_EQUAL_STRING("0:00", v.big);
  TEST_ASSERT_EQUAL_STRING("TIME'S UP", v.title);
  TEST_ASSERT_FALSE(v.dim);
  TEST_ASSERT_TRUE(b.view(1249).invert);
  TEST_ASSERT_FALSE(b.view(1250).invert);
  TEST_ASSERT_TRUE(b.view(1500).invert);
  TEST_ASSERT_FALSE(b.view(5999).off);
  TEST_ASSERT_TRUE(b.view(6000).off);  // 5 s on, then the rest (nothing)
  // A later message without a flash doesn't cut one short.
  b.apply(s, 10000);
  s.flash = chest::Flash::None;
  b.apply(s, 11000);
  TEST_ASSERT_FALSE(b.view(11000).off);
  TEST_ASSERT_TRUE(b.view(15000).off);
  // A pomodoro flash shows the new phase.
  s = pomoState(300, chest::Phase::Short, 1, 4, false);
  s.flash = chest::Flash::Pomodoro;
  b.apply(s, 20000);
  v = b.view(20000);
  TEST_ASSERT_TRUE(v.invert);
  TEST_ASSERT_EQUAL_STRING("BREAK", v.title);
  TEST_ASSERT_EQUAL_STRING("5:00", v.big);
  v = b.view(25000);
  TEST_ASSERT_FALSE(v.invert);
  TEST_ASSERT_EQUAL_STRING("BREAK", v.title);
  TEST_ASSERT_EQUAL_STRING("4:55", v.big);
  // clear() ends a flash.
  b.apply(s, 30000);
  b.clear();
  TEST_ASSERT_TRUE(b.view(30000).off);
}

void test_board_dims() {
  chest::Board b;
  b.apply(pomoState(1500, chest::Phase::Work, 1, 4, false), 0);
  TEST_ASSERT_FALSE(b.view(119999).dim);
  TEST_ASSERT_TRUE(b.view(120000).dim);
  // A resend with only `left` changed doesn't undim.
  b.apply(pomoState(1380, chest::Phase::Work, 1, 4, false), 120000);
  TEST_ASSERT_TRUE(b.view(120000).dim);
  // A phase change does.
  b.apply(pomoState(300, chest::Phase::Short, 1, 4, false), 130000);
  TEST_ASSERT_FALSE(b.view(130000).dim);
  TEST_ASSERT_TRUE(b.view(250000).dim);
  // So does a pause, and a timer appearing.
  b.apply(pomoState(180, chest::Phase::Short, 1, 4, true), 260000);
  TEST_ASSERT_FALSE(b.view(260000).dim);
  chest::State s = pomoState(180, chest::Phase::Short, 1, 4, true);
  s.timer = timerState(60, 60, "x").timer;
  b.apply(s, 500000);
  TEST_ASSERT_FALSE(b.view(500000).dim);
  // And across the millis() wrap.
  b.apply(pomoState(600, chest::Phase::Work, 2, 4, false), 0xFFFFFF00u);
  TEST_ASSERT_FALSE(b.view(1000).dim);
  TEST_ASSERT_TRUE(b.view(0xFFFFFF00u + 120000u).dim);
}

void test_board_bar_clamps() {
  chest::Board b;
  b.apply(timerState(1800, 900, ""), 0);  // parseChest refuses this; the board copes anyway
  TEST_ASSERT_EQUAL_INT8(chest::kBarMaxPx, b.view(0).barPx);
  b.apply(timerState(86400, 1, ""), 0);
  TEST_ASSERT_EQUAL_INT8(chest::kBarMaxPx, b.view(0).barPx);
  b.apply(timerState(10, 0, ""), 0);  // no length: an empty bar
  TEST_ASSERT_EQUAL_INT8(0, b.view(0).barPx);
}

void test_board_pomodoro_flash_without_pomodoro() {
  chest::Board b;
  chest::State s;
  s.flash = chest::Flash::Pomodoro;  // nothing to show: no flash
  b.apply(s, 1000);
  TEST_ASSERT_TRUE(b.view(1000).off);
  // With a timer running, the timer shows as usual, not inverted.
  s = timerState(60, 60, "tea");
  s.flash = chest::Flash::Pomodoro;
  b.apply(s, 2000);
  const chest::View v = b.view(2000);
  TEST_ASSERT_FALSE(v.off);
  TEST_ASSERT_FALSE(v.invert);
  TEST_ASSERT_EQUAL_STRING("tea", v.title);
  TEST_ASSERT_EQUAL_STRING("1:00", v.big);
}

void test_redraw_gate() {
  chest::RedrawGate g;
  chest::View off;
  TEST_ASSERT_FALSE(g.due(off, 0));  // the panel starts off: nothing to draw
  chest::Board b;
  b.apply(timerState(60, 60, ""), 0);
  chest::View v = b.view(0);
  TEST_ASSERT_TRUE(g.due(v, 0));
  g.drawn(v, 0);
  TEST_ASSERT_FALSE(g.due(v, 500));  // unchanged
  const chest::View later = b.view(1000);
  TEST_ASSERT_TRUE(g.due(later, 1000));
  g.drawn(later, 1000);
  // A change inside kMinRedrawMs waits for it.
  const chest::View flash = b.view(1000);
  chest::View inverted = flash;
  inverted.invert = true;
  TEST_ASSERT_FALSE(g.due(inverted, 1000 + chest::kMinRedrawMs - 1));
  TEST_ASSERT_TRUE(g.due(inverted, 1000 + chest::kMinRedrawMs));
  // Across the millis() wrap.
  g.drawn(v, 0xFFFFFFF0u);
  TEST_ASSERT_FALSE(g.due(later, 0xFFFFFFF0u + chest::kMinRedrawMs - 1));
  TEST_ASSERT_TRUE(g.due(later, 0xFFFFFFF0u + chest::kMinRedrawMs));
  // Off after on is a change too, and reset() forgets what was drawn.
  TEST_ASSERT_TRUE(g.due(off, 0xFFFFFFF0u + 1000));
  g.drawn(off, 0xFFFFFFF0u + 1000);
  TEST_ASSERT_FALSE(g.due(off, 0xFFFFFFF0u + 2000));
  g.reset();
  TEST_ASSERT_TRUE(g.due(off, 0xFFFFFFF0u + 2000));
}

void test_chest_limits() {
  TEST_ASSERT_EQUAL_UINT32(86400, chest::kLimits.maxLeft);
  TEST_ASSERT_EQUAL_UINT32(20, chest::kLimits.label);
  TEST_ASSERT_EQUAL_UINT32(2, chest::kLimits.roundsMin);
  TEST_ASSERT_EQUAL_UINT32(8, chest::kLimits.roundsMax);
  TEST_ASSERT_EQUAL_UINT32(chest::kLimits.label + 1, sizeof(chest::Timer().label));
}

void setup() {
  delay(2000);  // let the serial port settle
  UNITY_BEGIN();
  RUN_TEST(test_lerp_and_clamp);
  RUN_TEST(test_in_out_cubic);
  RUN_TEST(test_progress_survives_millis_wrap);
  RUN_TEST(test_params_lerp);
  RUN_TEST(test_params_lerp_tilt);
  RUN_TEST(test_closed_like_keeps_size_and_gaze);
  RUN_TEST(test_same);
  RUN_TEST(test_tween);
  RUN_TEST(test_tween_retarget_starts_from_current);
  RUN_TEST(test_tween_set_and_settle);
  RUN_TEST(test_blinker);
  RUN_TEST(test_presets_fit_sprite);
  RUN_TEST(test_crescent_blend_and_blink);
  RUN_TEST(test_blinker_default_is_not_blinking);
  RUN_TEST(test_blinker_symmetric);
  RUN_TEST(test_blinker_survives_millis_wrap);
  RUN_TEST(test_mic_to_16);
  RUN_TEST(test_to_db);
  RUN_TEST(test_level);
  RUN_TEST(test_is_flat);
  RUN_TEST(test_fade_gain);
  RUN_TEST(test_fade_gain_edges);
  RUN_TEST(test_scale_volume);
  RUN_TEST(test_tone_continues_phase);
  RUN_TEST(test_tone_values);
  RUN_TEST(test_servo_pulse);
  RUN_TEST(test_servo_clamp);
  RUN_TEST(test_servo_motion);
  RUN_TEST(test_servo_motion_bad_speed);
  RUN_TEST(test_servo_motion_reverse);
  RUN_TEST(test_servo_motion_across_millis_wrap);
  RUN_TEST(test_dc_block_removes_offset);
  RUN_TEST(test_dc_block_keeps_speech);
  RUN_TEST(test_dc_block_saturates);
  RUN_TEST(test_dc_block_reset);
  RUN_TEST(test_ring_wraps);
  RUN_TEST(test_ring_partial_write_when_full);
  RUN_TEST(test_ring_drop_oldest);
  RUN_TEST(test_ring_memcpy_wrap);
  RUN_TEST(test_elapsed_ms);
  RUN_TEST(test_link_policy_refuses_after_early_closes);
  RUN_TEST(test_link_policy_quick_drops);
  RUN_TEST(test_ring_clear_and_counts);
  RUN_TEST(test_backoff);
  RUN_TEST(test_parse_messages);
  RUN_TEST(test_parse_truncates_long_name);
  RUN_TEST(test_parse_bad_and_unknown);
  RUN_TEST(test_build_hello_round_trips);
  RUN_TEST(test_build_hello_too_small);
  RUN_TEST(test_in_range_edges);
  RUN_TEST(test_parse_look_good);
  RUN_TEST(test_parse_look_missing_field);
  RUN_TEST(test_parse_look_out_of_range);
  RUN_TEST(test_parse_look_bad_colour_and_kind);
  RUN_TEST(test_parse_look_nan_and_inf);
  RUN_TEST(test_parse_look_1kb);
  RUN_TEST(test_colour_lerp);
  RUN_TEST(test_lid_point_default);
  RUN_TEST(test_lid_point_sad_with_tilt);
  RUN_TEST(test_look_blob_round_trips);
  RUN_TEST(test_pose_defaults_and_in_range_edges);
  RUN_TEST(test_parse_pose_good);
  RUN_TEST(test_parse_pose_missing_field);
  RUN_TEST(test_parse_pose_out_of_range_and_bad_types);
  RUN_TEST(test_pose_blob_round_trips);
  RUN_TEST(test_hold_moves_at_once_when_not_busy);
  RUN_TEST(test_hold_keeps_the_newest_while_busy);
  RUN_TEST(test_hold_reapplies_a_move_cut_off);
  RUN_TEST(test_hold_skips_a_finished_move);
  RUN_TEST(test_axis_eased_move_and_settle);
  RUN_TEST(test_axis_stop_keeps_angle);
  RUN_TEST(test_axis_jump_and_limit);
  RUN_TEST(test_axis_across_millis_wrap);
  RUN_TEST(test_pose_blob_refuses_tilt_speed_and_inf);
  RUN_TEST(test_axis_stop_during_settle);
  RUN_TEST(test_axis_refuses_non_finite);
  RUN_TEST(test_look_for_emotion);
  RUN_TEST(test_look_for_state);
  RUN_TEST(test_wake_window_mean);
  RUN_TEST(test_wake_window_clamps);
  RUN_TEST(test_wake_detector_cutoff);
  RUN_TEST(test_wake_detector_cooldown);
  RUN_TEST(test_wake_detector_hold_off);
  RUN_TEST(test_wake_detector_survives_millis_wrap);
  RUN_TEST(test_wake_quantize_feature);
  RUN_TEST(test_wake_dequantize);
  RUN_TEST(test_pre_roll_order_and_seq);
  RUN_TEST(test_pre_roll_overwrites_oldest);
  RUN_TEST(test_pre_roll_keep_from);
  RUN_TEST(test_pre_roll_clear_keeps_numbering);
  RUN_TEST(test_pre_roll_seq_wraps);
  RUN_TEST(test_wake_gate_mic_by_state);
  RUN_TEST(test_wake_gate_hold_off_after_state_change);
  RUN_TEST(test_wake_gate_not_while_busy);
  RUN_TEST(test_wake_gate_answer);
  RUN_TEST(test_wake_gate_expires);
  RUN_TEST(test_wake_gate_link_drop_clears_pending);
  RUN_TEST(test_wake_gate_survives_millis_wrap);
  RUN_TEST(test_wake_server_from_name);
  RUN_TEST(test_wake_parse_threshold);
  RUN_TEST(test_parse_wake_config);
  RUN_TEST(test_build_wake);
  RUN_TEST(test_mic_route_by_mode);
  RUN_TEST(test_mic_route_backlog_drains_once);
  RUN_TEST(test_mic_mode_change);
  RUN_TEST(test_mic_keep_from_lead);
  RUN_TEST(test_chest_format_clock);
  RUN_TEST(test_chest_left_at);
  RUN_TEST(test_chest_label_ok);
  RUN_TEST(test_parse_chest_good);
  RUN_TEST(test_parse_chest_off_and_missing_parts);
  RUN_TEST(test_parse_chest_bad_timer);
  RUN_TEST(test_parse_chest_bad_pomodoro_and_flash);
  RUN_TEST(test_build_hello_has_chest);
  RUN_TEST(test_board_off);
  RUN_TEST(test_board_timer_only);
  RUN_TEST(test_board_pomodoro_only);
  RUN_TEST(test_board_both);
  RUN_TEST(test_board_paused_blinks);
  RUN_TEST(test_board_flash);
  RUN_TEST(test_board_dims);
  RUN_TEST(test_board_bar_clamps);
  RUN_TEST(test_board_pomodoro_flash_without_pomodoro);
  RUN_TEST(test_redraw_gate);
  RUN_TEST(test_chest_limits);
  UNITY_END();
}

void loop() {}
