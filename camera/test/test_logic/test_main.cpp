// Unit tests for the camera firmware's pure logic in include/. They run on the board:
//   pio test --upload-port COM11 --test-port COM11
#include <Arduino.h>
#include <unity.h>

#include <stdio.h>
#include <string.h>

#include "backoff.h"
#include "cam_frame.h"
#include "cam_msg.h"
#include "downscale.h"
#include "link_policy.h"

void setUp() {}
void tearDown() {}

// What reading the sensor's two bytes (high byte first, as esp32-camera stores RGB565)
// as a uint16_t gives on this chip.
static uint16_t asSensor(uint16_t value) {
  const uint8_t bytes[2] = {static_cast<uint8_t>(value >> 8), static_cast<uint8_t>(value & 0xFF)};
  uint16_t raw;
  memcpy(&raw, bytes, 2);
  return raw;
}

static uint16_t rgb(uint16_t r, uint16_t g, uint16_t b) {
  return static_cast<uint16_t>((r << 11) | (g << 5) | b);
}

// ---- the header ----

void test_header_bytes() {
  uint8_t out[8];
  memset(out, 0xAA, sizeof(out));
  TEST_ASSERT_EQUAL_UINT32(8, camframe::writeHeader(out, camframe::Kind::Jpeg, 0x1234, 640, 480));
  const uint8_t want[] = {0x02, 0x00, 0x34, 0x12, 0x80, 0x02, 0xE0, 0x01};
  TEST_ASSERT_EQUAL_HEX8_ARRAY(want, out, 8);
}

void test_header_presence() {
  uint8_t out[8];
  camframe::writeHeader(out, camframe::Kind::Rgb565, 0, camframe::kPresenceWidth,
                        camframe::kPresenceHeight);
  const uint8_t want[] = {0x01, 0x00, 0x00, 0x00, 0xA0, 0x00, 0x78, 0x00};
  TEST_ASSERT_EQUAL_HEX8_ARRAY(want, out, 8);
  TEST_ASSERT_EQUAL_UINT32(38400, camframe::kPresenceBytes);
  TEST_ASSERT_EQUAL_UINT32(38408, camframe::kPresenceFrameBytes);
  TEST_ASSERT_EQUAL_UINT32(65528, camframe::kMaxJpegBytes);
}

// ---- byte order ----

void test_sensor_pixel_swaps() {
  TEST_ASSERT_EQUAL_HEX16(0x3412, downscale::sensorPixel(0x1234));
  TEST_ASSERT_EQUAL_HEX16(0xF800, downscale::sensorPixel(0x00F8));
  // The bytes F8 00 (pure red, high byte first) read on this chip come back as red.
  TEST_ASSERT_EQUAL_HEX16(0xF800, downscale::sensorPixel(asSensor(0xF800)));
  TEST_ASSERT_EQUAL_HEX16(0x07E0, downscale::sensorPixel(asSensor(0x07E0)));
  TEST_ASSERT_EQUAL_HEX16(0x001F, downscale::sensorPixel(asSensor(0x001F)));
}

void test_byte_swapped_pixel_shrinks_right() {
  // One block, all 0x1234 as the sensor stores it: the output is 12 34, not 34 12.
  uint16_t src[16];
  for (auto& p : src) p = asSensor(0x1234);
  uint8_t dst[2];
  TEST_ASSERT_TRUE(downscale::rgb565Shrink4x4(src, 4, 4, dst));
  const uint8_t want[] = {0x12, 0x34};
  TEST_ASSERT_EQUAL_HEX8_ARRAY(want, dst, 2);
}

// ---- the shrink ----

static void checkFlat(uint16_t value, uint8_t hi, uint8_t lo) {
  static uint16_t src[16 * 8];  // 16x8 -> 4x2
  for (auto& p : src) p = asSensor(value);
  uint8_t dst[16];
  memset(dst, 0x55, sizeof(dst));
  TEST_ASSERT_TRUE(downscale::rgb565Shrink4x4(src, 16, 8, dst));
  for (int i = 0; i < 8; ++i) {
    TEST_ASSERT_EQUAL_HEX8(hi, dst[2 * i]);
    TEST_ASSERT_EQUAL_HEX8(lo, dst[2 * i + 1]);
  }
}

void test_shrink_flat_red_green_blue() {
  checkFlat(rgb(31, 0, 0), 0xF8, 0x00);
  checkFlat(rgb(0, 63, 0), 0x07, 0xE0);
  checkFlat(rgb(0, 0, 31), 0x00, 0x1F);
}

void test_shrink_white_and_black() {
  checkFlat(0xFFFF, 0xFF, 0xFF);
  checkFlat(0x0000, 0x00, 0x00);
}

void test_shrink_block_positions() {
  // 8x8: red top left, green top right, blue bottom left, white bottom right.
  uint16_t src[64];
  for (int y = 0; y < 8; ++y) {
    for (int x = 0; x < 8; ++x) {
      uint16_t v;
      if (y < 4) v = x < 4 ? rgb(31, 0, 0) : rgb(0, 63, 0);
      else v = x < 4 ? rgb(0, 0, 31) : 0xFFFF;
      src[y * 8 + x] = asSensor(v);
    }
  }
  uint8_t dst[8];
  TEST_ASSERT_TRUE(downscale::rgb565Shrink4x4(src, 8, 8, dst));
  const uint8_t want[] = {0xF8, 0x00, 0x07, 0xE0, 0x00, 0x1F, 0xFF, 0xFF};
  TEST_ASSERT_EQUAL_HEX8_ARRAY(want, dst, 8);
}

void test_shrink_gradient_rounding() {
  // 8x4 -> two pixels; i is the position within each 4x4 block (row-major).
  uint16_t src[32];
  for (int y = 0; y < 4; ++y) {
    for (int x = 0; x < 8; ++x) {
      const int i = y * 4 + (x % 4);
      uint16_t v;
      if (x < 4) {
        // red 0..15: mean 7.5 -> 8 (half up); green 0,4..60: mean 30; blue one 7: 0.44 -> 0
        v = rgb(i, i * 4, i == 5 ? 7 : 0);
      } else {
        // red 31 but one 0: 29.06 -> 29; green one 9: 0.56 -> 1; blue 0/31 alternating: 15.5 -> 16
        v = rgb(i == 0 ? 0 : 31, i == 3 ? 9 : 0, i % 2 ? 31 : 0);
      }
      src[y * 8 + x] = asSensor(v);
    }
  }
  uint8_t dst[4];
  TEST_ASSERT_TRUE(downscale::rgb565Shrink4x4(src, 8, 4, dst));
  // rgb(8, 30, 0) = 0x43C0; rgb(29, 1, 16) = 0xE830
  const uint8_t want[] = {0x43, 0xC0, 0xE8, 0x30};
  TEST_ASSERT_EQUAL_HEX8_ARRAY(want, dst, 4);
}

void test_shrink_refuses_bad_sizes() {
  uint16_t src[16] = {0};
  uint8_t dst[2] = {0x55, 0x55};
  TEST_ASSERT_FALSE(downscale::rgb565Shrink4x4(src, 6, 4, dst));
  TEST_ASSERT_FALSE(downscale::rgb565Shrink4x4(src, 4, 6, dst));
  TEST_ASSERT_FALSE(downscale::rgb565Shrink4x4(src, 0, 4, dst));
  TEST_ASSERT_FALSE(downscale::rgb565Shrink4x4(src, 644, 4, dst));
  TEST_ASSERT_FALSE(downscale::rgb565Shrink4x4(nullptr, 4, 4, dst));
  TEST_ASSERT_FALSE(downscale::rgb565Shrink4x4(src, 4, 4, nullptr));
  TEST_ASSERT_EQUAL_HEX8(0x55, dst[0]);  // nothing written
}

void test_shrink_vga_timing() {
  // A VGA frame in PSRAM, where esp32-camera's frame buffers live.
  const int w = 640, h = 480;
  uint16_t* src = static_cast<uint16_t*>(ps_malloc(size_t(w) * h * 2));
  uint8_t* dst = static_cast<uint8_t*>(malloc(camframe::kPresenceBytes));
  TEST_ASSERT_NOT_NULL(src);
  TEST_ASSERT_NOT_NULL(dst);
  for (int i = 0; i < w * h; ++i) src[i] = static_cast<uint16_t>(i * 2654435761u >> 16);
  uint32_t best = UINT32_MAX;
  for (int run = 0; run < 3; ++run) {
    const uint32_t t0 = micros();
    TEST_ASSERT_TRUE(downscale::rgb565Shrink4x4(src, w, h, dst));
    const uint32_t us = micros() - t0;
    if (us < best) best = us;
  }
  char msg[64];
  snprintf(msg, sizeof(msg), "VGA shrink: %lu us", static_cast<unsigned long>(best));
  TEST_MESSAGE(msg);
  free(src);
  free(dst);
  TEST_ASSERT_LESS_THAN_UINT32(100000, best);
}

// ---- messages ----

static cammsg::Parsed parse(const char* s) { return cammsg::parseServerText(s, strlen(s)); }

void test_parse_good() {
  using cammsg::Msg;
  // The exact JSON the server's builders write (json.dumps: ", " and ": ").
  cammsg::Parsed p = parse("{\"type\": \"welcome\", \"flip\": true, \"rotate\": false}");
  TEST_ASSERT_TRUE(p.type == Msg::Welcome);
  TEST_ASSERT_TRUE(p.flip);
  TEST_ASSERT_FALSE(p.rotate);
  p = parse("{\"type\": \"config\", \"flip\": false, \"rotate\": true}");
  TEST_ASSERT_TRUE(p.type == Msg::Config);
  TEST_ASSERT_FALSE(p.flip);
  TEST_ASSERT_TRUE(p.rotate);
  p = parse("{\"type\": \"stream\", \"on\": true}");
  TEST_ASSERT_TRUE(p.type == Msg::Stream);
  TEST_ASSERT_TRUE(p.on);
  p = parse("{\"type\": \"stream\", \"on\": false}");
  TEST_ASSERT_TRUE(p.type == Msg::Stream);
  TEST_ASSERT_FALSE(p.on);
  p = parse("{\"type\": \"snapshot\", \"id\": 1}");
  TEST_ASSERT_TRUE(p.type == Msg::Snapshot);
  TEST_ASSERT_EQUAL_UINT16(1, p.id);
  p = parse("{\"type\": \"snapshot\", \"id\": 65535}");
  TEST_ASSERT_TRUE(p.type == Msg::Snapshot);
  TEST_ASSERT_EQUAL_UINT16(65535, p.id);
  // Unknown keys are ignored.
  p = parse("{\"type\":\"stream\",\"on\":true,\"extra\":[1,2]}");
  TEST_ASSERT_TRUE(p.type == Msg::Stream);
}

void test_parse_bad() {
  using cammsg::Msg;
  const char* bad[] = {
      "",
      "not json",
      "[1,2]",
      "\"welcome\"",
      "{}",
      "{\"type\": 7}",
      "{\"type\": \"look\"}",
      "{\"type\": \"welcome\"}",
      "{\"type\": \"welcome\", \"flip\": true}",
      "{\"type\": \"welcome\", \"flip\": 1, \"rotate\": false}",
      "{\"type\": \"config\", \"flip\": \"yes\", \"rotate\": false}",
      "{\"type\": \"config\", \"flip\": false, \"rotate\": null}",
      "{\"type\": \"stream\"}",
      "{\"type\": \"stream\", \"on\": 1}",
      "{\"type\": \"stream\", \"on\": \"true\"}",
      "{\"type\": \"snapshot\"}",
      "{\"type\": \"snapshot\", \"id\": 0}",
      "{\"type\": \"snapshot\", \"id\": 65536}",
      "{\"type\": \"snapshot\", \"id\": -1}",
      "{\"type\": \"snapshot\", \"id\": 1.5}",
      "{\"type\": \"snapshot\", \"id\": 2.0}",
      "{\"type\": \"snapshot\", \"id\": true}",
      "{\"type\": \"snapshot\", \"id\": \"7\"}",
      "{\"type\": \"snapshot\", \"id\": 99999999999999999999}",
  };
  for (const char* s : bad) {
    TEST_ASSERT_TRUE_MESSAGE(parse(s).type == Msg::Bad, s);
  }
}

void test_build_hello() {
  char out[160];
  const size_t n = cammsg::buildHello(out, sizeof(out), "tok\"en", "0.1.0-cam", "GC2145");
  TEST_ASSERT_EQUAL_STRING(
      "{\"type\":\"hello\",\"token\":\"tok\\\"en\",\"fw_version\":\"0.1.0-cam\",\"sensor\":\"GC2145\"}",
      out);
  TEST_ASSERT_EQUAL_UINT32(strlen(out), n);
  char tiny[10];
  TEST_ASSERT_EQUAL_UINT32(0, cammsg::buildHello(tiny, sizeof(tiny), "t", "f", "s"));
  TEST_ASSERT_EQUAL_STRING("", tiny);
}

void test_build_snapshot_failed() {
  char out[64];
  const size_t n = cammsg::buildSnapshotFailed(out, sizeof(out), 65535);
  TEST_ASSERT_EQUAL_STRING("{\"type\":\"snapshot_failed\",\"id\":65535}", out);
  TEST_ASSERT_EQUAL_UINT32(strlen(out), n);
  char tiny[8];
  TEST_ASSERT_EQUAL_UINT32(0, cammsg::buildSnapshotFailed(tiny, sizeof(tiny), 1));
}

// ---- the link's retry rules ----

void test_backoff() {
  Backoff b;
  const uint32_t want[] = {1000, 2000, 4000, 8000, 16000, 30000, 30000};
  for (uint32_t w : want) TEST_ASSERT_EQUAL_UINT32(w, b.next());
  b.reset();
  TEST_ASSERT_EQUAL_UINT32(1000, b.next());
}

void test_link_policy_refuses_after_early_closes() {
  LinkPolicy p;
  TEST_ASSERT_FALSE(p.closedBeforeWelcome(200));
  TEST_ASSERT_FALSE(p.closedBeforeWelcome(300));
  TEST_ASSERT_TRUE(p.closedBeforeWelcome(100));
  p.reset();
  TEST_ASSERT_FALSE(p.closedBeforeWelcome(200));
  TEST_ASSERT_FALSE(p.closedBeforeWelcome(5000));  // an ordinary failure resets the count
  TEST_ASSERT_FALSE(p.closedBeforeWelcome(200));
  p.retryAfterRefusal();
  TEST_ASSERT_TRUE(p.closedBeforeWelcome(200));
}

void test_link_policy_quick_drops() {
  LinkPolicy p;
  for (int i = 0; i < LinkPolicy::kMaxQuickDrops; ++i) {
    TEST_ASSERT_TRUE(p.welcomed());
    p.linkDropped(500);
  }
  TEST_ASSERT_FALSE(p.welcomed());  // too many quick drops: keep the back-off
  p.linkDropped(60000);
  TEST_ASSERT_TRUE(p.welcomed());
}

void test_elapsed_ms() {
  TEST_ASSERT_TRUE(elapsedMs(2000, 1000, 1000));
  TEST_ASSERT_FALSE(elapsedMs(1999, 1000, 1000));
  TEST_ASSERT_TRUE(elapsedMs(0x00000100u, 0xFFFFFF00u, 0x200));  // across the wrap
  TEST_ASSERT_FALSE(elapsedMs(1000, 2000, 0));  // `since` after `now`
}

void setup() {
  delay(2000);  // let the serial port settle
  UNITY_BEGIN();
  RUN_TEST(test_header_bytes);
  RUN_TEST(test_header_presence);
  RUN_TEST(test_sensor_pixel_swaps);
  RUN_TEST(test_byte_swapped_pixel_shrinks_right);
  RUN_TEST(test_shrink_flat_red_green_blue);
  RUN_TEST(test_shrink_white_and_black);
  RUN_TEST(test_shrink_block_positions);
  RUN_TEST(test_shrink_gradient_rounding);
  RUN_TEST(test_shrink_refuses_bad_sizes);
  RUN_TEST(test_shrink_vga_timing);
  RUN_TEST(test_parse_good);
  RUN_TEST(test_parse_bad);
  RUN_TEST(test_build_hello);
  RUN_TEST(test_build_snapshot_failed);
  RUN_TEST(test_backoff);
  RUN_TEST(test_link_policy_refuses_after_early_closes);
  RUN_TEST(test_link_policy_quick_drops);
  RUN_TEST(test_elapsed_ms);
  UNITY_END();
}

void loop() {}
