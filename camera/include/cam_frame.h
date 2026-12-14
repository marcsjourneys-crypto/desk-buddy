#pragma once
// The binary frame header the camera sends (server: link/camera_protocol.py HEADER,
// struct "<BBHHH"): kind u8, reserved u8 (0), then id, width and height as little-endian
// u16. Pure: no Arduino.
#include <stddef.h>
#include <stdint.h>

namespace camframe {

enum class Kind : uint8_t { Rgb565 = 1, Jpeg = 2 };

constexpr size_t kHeaderBytes = 8;
// The server's WebSocket frame limit (server.py MAX_FRAME_BYTES).
constexpr size_t kFrameLimit = 64 * 1024;
constexpr size_t kMaxJpegBytes = kFrameLimit - kHeaderBytes;  // 65528
constexpr uint16_t kMaxJpegSide = 2048;
constexpr uint16_t kMaxId = 65535;

// A presence frame: 160x120 RGB565, two bytes a pixel, big-endian, id 0.
constexpr uint16_t kPresenceWidth = 160;
constexpr uint16_t kPresenceHeight = 120;
constexpr size_t kPresenceBytes = size_t(kPresenceWidth) * kPresenceHeight * 2;  // 38400
constexpr size_t kPresenceFrameBytes = kHeaderBytes + kPresenceBytes;            // 38408

inline void putLe16(uint8_t* out, uint16_t v) {
  out[0] = static_cast<uint8_t>(v & 0xFF);
  out[1] = static_cast<uint8_t>(v >> 8);
}

// Writes the 8-byte header at `out`; returns kHeaderBytes.
inline size_t writeHeader(uint8_t* out, Kind kind, uint16_t id, uint16_t w, uint16_t h) {
  out[0] = static_cast<uint8_t>(kind);
  out[1] = 0;  // reserved
  putLe16(out + 2, id);
  putLe16(out + 4, w);
  putLe16(out + 6, h);
  return kHeaderBytes;
}

}  // namespace camframe
