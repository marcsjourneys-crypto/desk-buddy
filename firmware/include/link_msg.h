#pragma once
// The robot's side of the JSON control messages (docs/protocol.md): parsing what the
// server sends and building hello and wake. Pure apart from ArduinoJson.
#include <ArduinoJson.h>
#include <math.h>
#include <stddef.h>
#include <string.h>

#include "chest_view.h"
#include "eye_model.h"
#include "head_pose.h"

namespace linkmsg {

enum class Msg {
  Welcome, State, Emotion, AudioStart, AudioEnd, AudioStop, WakeConfig, Look, SleepLook,
  Pose, SleepPose, Chest, Unknown, Bad
};

// wake_config's threshold range (the same as wake_mode.h's; kept here so this stays standalone).
constexpr float kWakeThresholdMin = 0.5f;
constexpr float kWakeThresholdMax = 0.99f;

struct Parsed {
  Msg type = Msg::Bad;
  char name[16] = {0};  // state or emotion name, truncated to fit
  // wake_config: each field is optional; a present one must be valid or the message is Bad.
  bool hasEnabled = false;
  bool enabled = false;
  bool hasThreshold = false;
  float threshold = 0;
  eye::Look look;  // look and sleep_look
  head::Pose pose;  // pose and sleep_pose
  chest::State chest;  // chest
};

// A number from the server: a JSON number (never a bool or text) that's finite.
inline bool readNumber(JsonVariantConst v, float* out) {
  if (!v.is<float>()) return false;
  const float f = v.as<float>();
  if (!isfinite(f)) return false;
  *out = f;
  return true;
}

// One eye's 11 numbers, each required and in range.
inline bool parseParams(JsonVariantConst v, eye::Params* out) {
  if (!v.is<JsonObjectConst>()) return false;
  eye::Params p;
  struct Field {
    const char* key;
    float* dst;
  };
  const Field fields[] = {{"upper", &p.upper},   {"lower", &p.lower},   {"radius", &p.radius},
                          {"thickness", &p.thickness}, {"gaze_x", &p.gaze_x},
                          {"gaze_y", &p.gaze_y}, {"tilt", &p.tilt},     {"fill", &p.fill},
                          {"cut", &p.cut},       {"cut_x", &p.cut_x},   {"cut_y", &p.cut_y}};
  for (const Field& f : fields) {
    if (!readNumber(v[f.key], f.dst)) return false;
  }
  if (!eye::inRange(p)) return false;
  *out = p;
  return true;
}

// "#rrggbb" (either case).
inline bool parseColor(JsonVariantConst v, uint8_t rgb[3]) {
  if (!v.is<const char*>()) return false;
  const char* s = v.as<const char*>();
  if (s == nullptr || strlen(s) != 7 || s[0] != '#') return false;
  for (int i = 0; i < 3; i++) {
    int byte = 0;
    for (int j = 0; j < 2; j++) {
      const char c = s[1 + 2 * i + j];
      int d;
      if (c >= '0' && c <= '9') {
        d = c - '0';
      } else if (c >= 'a' && c <= 'f') {
        d = c - 'a' + 10;
      } else if (c >= 'A' && c <= 'F') {
        d = c - 'A' + 10;
      } else {
        return false;
      }
      byte = byte * 16 + d;
    }
    rgb[i] = static_cast<uint8_t>(byte);
  }
  return true;
}

// The body of look and sleep_look (docs/protocol.md, Looks), checked as the server's
// expressions.check_look does: every field there, every number a finite JSON number in its
// range, ms a whole number, a known kind. `right` may be null (or left out, as the server
// allows): the right eye then mirrors the left. Keys it doesn't use are ignored. False
// (and `out` untouched) if anything is wrong.
inline bool parseLook(JsonDocument& doc, eye::Look& out) {
  const char* kind = doc["kind"].as<const char*>();
  if (kind == nullptr) return false;
  eye::Look l;
  if (!strcmp(kind, "shape")) {
    l.kind = eye::kShape;
  } else if (!strcmp(kind, "thinking")) {
    l.kind = eye::kThinking;
  } else if (!strcmp(kind, "surprised")) {
    l.kind = eye::kSurprised;
  } else if (!strcmp(kind, "excited")) {
    l.kind = eye::kExcited;
  } else {
    return false;
  }
  uint8_t rgb[3];
  if (!parseColor(doc["color"], rgb)) return false;
  if (l.kind == eye::kShape) {
    float ms = 0;
    if (!readNumber(doc["ms"], &ms) || floorf(ms) != ms || !eye::kRanges.ms.has(ms)) {
      return false;
    }
    l.ms = static_cast<uint16_t>(ms);
    JsonVariantConst blinks = doc["blinks"];
    if (!blinks.is<bool>()) return false;
    l.blinks = blinks.as<bool>();
    if (!parseParams(doc["left"], &l.left)) return false;
    JsonVariantConst right = doc["right"];
    l.hasRight = !right.isNull();
    if (l.hasRight && !parseParams(right, &l.right)) return false;
  } else {
    JsonVariantConst anim = doc["anim"];
    if (!anim.is<JsonObjectConst>()) return false;
    if (!readNumber(anim["size"], &l.anim.size) || !readNumber(anim["speed"], &l.anim.speed) ||
        !readNumber(anim["detail"], &l.anim.detail)) {
      return false;
    }
  }
  eye::setColor(l.left, rgb[0], rgb[1], rgb[2]);
  eye::setColor(l.right, rgb[0], rgb[1], rgb[2]);
  if (!eye::inRange(l)) return false;
  out = l;
  return true;
}

// The body of pose and sleep_pose (docs/protocol.md, Poses), checked as the server's
// expressions.check_pose does: pan, tilt and speed each required, a finite JSON number in its
// range (head::kRanges). Keys it doesn't use are ignored. False (and `out` untouched) if
// anything is wrong.
inline bool parsePose(JsonDocument& doc, head::Pose& out) {
  head::Pose p;
  if (!readNumber(doc["pan"], &p.pan) || !readNumber(doc["tilt"], &p.tilt) ||
      !readNumber(doc["speed"], &p.speed) || !head::inRange(p)) {
    return false;
  }
  out = p;
  return true;
}

// A whole number from the server in lo..hi: a JSON integer (never a float, a bool or text).
inline bool readUint(JsonVariantConst v, uint32_t lo, uint32_t hi, uint32_t* out) {
  if (v.is<bool>() || !v.is<long>()) return false;
  const long n = v.as<long>();
  if (n < 0 || static_cast<unsigned long>(n) < lo || static_cast<unsigned long>(n) > hi) {
    return false;
  }
  *out = static_cast<uint32_t>(n);
  return true;
}

// chest's timer: left, length and label each required; left <= length.
inline bool parseChestTimer(JsonVariantConst v, chest::Timer* out) {
  if (!v.is<JsonObjectConst>()) return false;
  chest::Timer t;
  if (!readUint(v["left"], 0, chest::kLimits.maxLeft, &t.left) ||
      !readUint(v["length"], 1, chest::kLimits.maxLeft, &t.length) || t.left > t.length) {
    return false;
  }
  JsonVariantConst label = v["label"];
  if (!label.is<const char*>()) return false;
  const char* s = label.as<const char*>();
  if (!chest::labelOk(s)) return false;
  strncpy(t.label, s, sizeof(t.label) - 1);
  t.on = true;
  *out = t;
  return true;
}

// chest's pomodoro: left, phase, round, rounds and paused each required; round 1..rounds.
inline bool parseChestPomo(JsonVariantConst v, chest::Pomo* out) {
  if (!v.is<JsonObjectConst>()) return false;
  chest::Pomo p;
  uint32_t round = 0, rounds = 0;
  if (!readUint(v["left"], 0, chest::kLimits.maxLeft, &p.left) ||
      !readUint(v["rounds"], chest::kLimits.roundsMin, chest::kLimits.roundsMax, &rounds) ||
      !readUint(v["round"], 1, rounds, &round)) {
    return false;
  }
  const char* phase = v["phase"].as<const char*>();
  if (phase == nullptr) return false;
  if (!strcmp(phase, "work")) {
    p.phase = chest::Phase::Work;
  } else if (!strcmp(phase, "short")) {
    p.phase = chest::Phase::Short;
  } else if (!strcmp(phase, "long")) {
    p.phase = chest::Phase::Long;
  } else {
    return false;
  }
  JsonVariantConst paused = v["paused"];
  if (!paused.is<bool>()) return false;
  p.paused = paused.as<bool>();
  p.round = static_cast<uint8_t>(round);
  p.rounds = static_cast<uint8_t>(rounds);
  p.on = true;
  *out = p;
  return true;
}

// The body of chest (docs/protocol.md, Chest), checked as the server's timers.ChestState
// builds it: timer and pomodoro each missing or null (off) or an object with every field
// in range; flash missing, null, "timer" or "pomodoro". Keys it doesn't use are ignored.
// False (and `out` untouched) if anything is wrong.
inline bool parseChest(JsonDocument& doc, chest::State& out) {
  chest::State s;
  JsonVariantConst timer = doc["timer"];
  if (!timer.isNull() && !parseChestTimer(timer, &s.timer)) return false;
  JsonVariantConst pomo = doc["pomodoro"];
  if (!pomo.isNull() && !parseChestPomo(pomo, &s.pomo)) return false;
  JsonVariantConst flash = doc["flash"];
  if (!flash.isNull()) {
    const char* f = flash.as<const char*>();
    if (f == nullptr) return false;
    if (!strcmp(f, "timer")) {
      s.flash = chest::Flash::Timer;
    } else if (!strcmp(f, "pomodoro")) {
      s.flash = chest::Flash::Pomodoro;
    } else {
      return false;
    }
  }
  out = s;
  return true;
}

// {"type": "wake_config", "enabled": true, "threshold": 0.97}: enabled a bool, threshold a
// number from 0.5 to 0.99.
inline void parseWakeConfig(JsonDocument& doc, Parsed& out) {
  JsonVariant enabled = doc["enabled"];
  JsonVariant threshold = doc["threshold"];
  if (!enabled.isNull()) {
    if (!enabled.is<bool>()) return;
    out.hasEnabled = true;
    out.enabled = enabled.as<bool>();
  }
  if (!threshold.isNull()) {
    if (!threshold.is<float>()) return;
    const float t = threshold.as<float>();
    if (!(t >= kWakeThresholdMin - 1e-4f && t <= kWakeThresholdMax + 1e-4f)) return;
    out.hasThreshold = true;
    out.threshold = t;
  }
  out.type = Msg::WakeConfig;
}

inline Parsed parseServerText(const char* text, size_t len) {
  Parsed out;
  JsonDocument doc;
  if (deserializeJson(doc, text, len) != DeserializationError::Ok) return out;
  if (!doc.is<JsonObject>()) return out;
  const char* type = doc["type"].as<const char*>();
  if (type == nullptr) return out;

  if (!strcmp(type, "state") || !strcmp(type, "emotion")) {
    const char* name = doc["name"].as<const char*>();
    if (name == nullptr) return out;  // a bad field: Bad
    strncpy(out.name, name, sizeof(out.name) - 1);
    out.name[sizeof(out.name) - 1] = '\0';
    out.type = type[0] == 's' ? Msg::State : Msg::Emotion;
  } else if (!strcmp(type, "welcome")) {
    out.type = Msg::Welcome;
  } else if (!strcmp(type, "audio_start")) {
    out.type = Msg::AudioStart;
  } else if (!strcmp(type, "audio_end")) {
    out.type = Msg::AudioEnd;
  } else if (!strcmp(type, "audio_stop")) {
    out.type = Msg::AudioStop;
  } else if (!strcmp(type, "wake_config")) {
    parseWakeConfig(doc, out);  // Bad unless every field present is valid
  } else if (!strcmp(type, "look") || !strcmp(type, "sleep_look")) {
    if (parseLook(doc, out.look)) out.type = type[0] == 'l' ? Msg::Look : Msg::SleepLook;
  } else if (!strcmp(type, "pose") || !strcmp(type, "sleep_pose")) {
    if (parsePose(doc, out.pose)) out.type = type[0] == 'p' ? Msg::Pose : Msg::SleepPose;
  } else if (!strcmp(type, "chest")) {
    if (parseChest(doc, out.chest)) out.type = Msg::Chest;
  } else {
    out.type = Msg::Unknown;
  }
  return out;
}

// Writes {"type":"hello","token":...,"fw_version":...,"looks":1,"poses":1,"chest":1} with
// proper escaping ("looks": 1 says this firmware takes look and sleep_look, "poses": 1 pose
// and sleep_pose, "chest": 1 chest).
// Returns its length, or 0 if it doesn't fit in `cap` (NUL included).
inline size_t buildHello(char* out, size_t cap, const char* token, const char* fw) {
  JsonDocument doc;
  doc["type"] = "hello";
  doc["token"] = token;
  doc["fw_version"] = fw;
  doc["looks"] = 1;
  doc["poses"] = 1;
  doc["chest"] = 1;
  if (cap == 0 || doc.overflowed() || measureJson(doc) >= cap) {
    if (cap) out[0] = '\0';
    return 0;
  }
  return serializeJson(doc, out, cap);
}

// Writes {"type":"wake","score":0.99}: the score clamped to 0..1 and rounded to 2 decimals.
// Returns its length, or 0 if it doesn't fit in `cap` (NUL included).
inline size_t buildWake(char* out, size_t cap, float score) {
  if (!(score >= 0)) score = 0;  // NaN too
  if (score > 1) score = 1;
  JsonDocument doc;
  doc["type"] = "wake";
  doc["score"] = round(static_cast<double>(score) * 100) / 100;
  if (cap == 0 || doc.overflowed() || measureJson(doc) >= cap) {
    if (cap) out[0] = '\0';
    return 0;
  }
  return serializeJson(doc, out, cap);
}

}  // namespace linkmsg
