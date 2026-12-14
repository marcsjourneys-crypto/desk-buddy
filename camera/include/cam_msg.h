#pragma once
// The camera's side of the JSON control messages (server: link/camera_protocol.py):
// parsing welcome, stream, snapshot and config, and building hello and snapshot_failed.
// Pure apart from ArduinoJson.
#include <ArduinoJson.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

namespace cammsg {

enum class Msg { Welcome, Stream, Snapshot, Config, Bad };

constexpr uint32_t kMaxId = 65535;

struct Parsed {
  Msg type = Msg::Bad;
  bool flip = false;    // welcome, config
  bool rotate = false;  // welcome, config
  bool on = false;      // stream
  uint16_t id = 0;      // snapshot (1-65535)
};

// A required JSON boolean (never a number or text).
inline bool readBool(JsonVariantConst v, bool* out) {
  if (!v.is<bool>()) return false;
  *out = v.as<bool>();
  return true;
}

// Anything but one of the four messages with every field the right type and range is Bad
// (unknown keys are ignored).
inline Parsed parseServerText(const char* text, size_t len) {
  Parsed out;
  JsonDocument doc;
  if (deserializeJson(doc, text, len) != DeserializationError::Ok) return out;
  if (!doc.is<JsonObject>()) return out;
  const char* type = doc["type"].as<const char*>();
  if (type == nullptr) return out;

  if (!strcmp(type, "welcome") || !strcmp(type, "config")) {
    if (!readBool(doc["flip"], &out.flip) || !readBool(doc["rotate"], &out.rotate)) return out;
    out.type = type[0] == 'w' ? Msg::Welcome : Msg::Config;
  } else if (!strcmp(type, "stream")) {
    if (!readBool(doc["on"], &out.on)) return out;
    out.type = Msg::Stream;
  } else if (!strcmp(type, "snapshot")) {
    JsonVariantConst v = doc["id"];
    // An integer (never a bool or a float), 1 to 65535.
    if (v.is<bool>() || !v.is<int64_t>()) return out;
    const int64_t id = v.as<int64_t>();
    if (id < 1 || id > static_cast<int64_t>(kMaxId)) return out;
    out.id = static_cast<uint16_t>(id);
    out.type = Msg::Snapshot;
  }
  return out;
}

// Writes {"type":"hello","token":...,"fw_version":...,"sensor":...} with proper escaping.
// Returns its length, or 0 if it doesn't fit in `cap` (NUL included).
inline size_t buildHello(char* out, size_t cap, const char* token, const char* fw,
                         const char* sensor) {
  JsonDocument doc;
  doc["type"] = "hello";
  doc["token"] = token;
  doc["fw_version"] = fw;
  doc["sensor"] = sensor;
  if (cap == 0 || doc.overflowed() || measureJson(doc) >= cap) {
    if (cap) out[0] = '\0';
    return 0;
  }
  return serializeJson(doc, out, cap);
}

// Writes {"type":"snapshot_failed","id":N}. Returns its length, or 0 if it doesn't fit.
inline size_t buildSnapshotFailed(char* out, size_t cap, uint16_t id) {
  JsonDocument doc;
  doc["type"] = "snapshot_failed";
  doc["id"] = id;
  if (cap == 0 || doc.overflowed() || measureJson(doc) >= cap) {
    if (cap) out[0] = '\0';
    return 0;
  }
  return serializeJson(doc, out, cap);
}

}  // namespace cammsg
