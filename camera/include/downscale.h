#pragma once
// Shrinks the sensor's RGB565 frame by 4 in each direction for the presence stream
// (VGA 640x480 -> 160x120). Integer only, one pass. Pure: no Arduino.
//
// Byte order: esp32-camera's RGB565 frame buffer holds each pixel big-endian (high byte
// first: RRRRRGGG GGGBBBBB). Read as uint16_t on the little-endian ESP32 the two bytes come
// out swapped, so sensorPixel() swaps them back before the channel maths. The output is
// big-endian too (high byte first), as the server's link/camera_protocol.py expects.
#include <stddef.h>
#include <stdint.h>

namespace downscale {

constexpr int kFactor = 4;
constexpr int kMaxSrcWidth = 640;  // VGA; the accumulators are sized for it

// A raw uint16_t read from the sensor's buffer -> the RGB565 value.
inline uint16_t sensorPixel(uint16_t raw) { return static_cast<uint16_t>((raw << 8) | (raw >> 8)); }

// Writes an RGB565 value as two bytes, high byte first.
inline void putBe16(uint8_t* out, uint16_t v) {
  out[0] = static_cast<uint8_t>(v >> 8);
  out[1] = static_cast<uint8_t>(v & 0xFF);
}

// `src` is w*h sensor pixels (rows from the top left); `dst` gets (w/4)*(h/4)*2 bytes.
// Each 4x4 block becomes its mean red (5-bit), green (6-bit) and blue (5-bit), rounded
// half up. False (nothing written) unless w and h are positive multiples of 4 and
// w <= kMaxSrcWidth.
inline bool rgb565Shrink4x4(const uint16_t* src, int w, int h, uint8_t* dst) {
  if (src == nullptr || dst == nullptr) return false;
  if (w <= 0 || h <= 0 || w % kFactor || h % kFactor || w > kMaxSrcWidth) return false;
  const int outW = w / kFactor;
  // One packed sum per output column: blue in bits 0-10, green 11-21, red 22-31. Sixteen
  // pixels sum to at most 496 (5-bit) or 1008 (6-bit), so the fields never carry over.
  uint32_t sums[kMaxSrcWidth / kFactor];
  for (int by = 0; by < h; by += kFactor) {
    for (int x = 0; x < outW; ++x) sums[x] = 0;
    for (int row = 0; row < kFactor; ++row) {
      const uint16_t* p = src + static_cast<size_t>(by + row) * w;
      for (int x = 0; x < outW; ++x) {
        uint32_t acc = 0;
        for (int k = 0; k < kFactor; ++k) {
          const uint32_t v = sensorPixel(*p++);
          acc += ((v >> 11) << 22) | (((v >> 5) & 0x3F) << 11) | (v & 0x1F);
        }
        sums[x] += acc;
      }
    }
    for (int x = 0; x < outW; ++x) {
      const uint32_t s = sums[x];
      const uint32_t r = ((s >> 22) + 8) >> 4;
      const uint32_t g = (((s >> 11) & 0x7FF) + 8) >> 4;
      const uint32_t b = ((s & 0x7FF) + 8) >> 4;
      putBe16(dst, static_cast<uint16_t>((r << 11) | (g << 5) | b));
      dst += 2;
    }
  }
  return true;
}

}  // namespace downscale
