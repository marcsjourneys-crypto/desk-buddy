#pragma once
// The robot's settings (Wi-Fi, server address, token, and the wake word), typed once over
// serial and kept in NVS, so they survive reflashing and nothing secret goes into the build.
// The wake word's settings and the asleep look and pose live in their own NVS namespaces, so `forget`
// leaves them alone.
//
// Not thread-safe: the getters return static buffers that the setters overwrite, so read
// them and call the setters only from loop() (the serial commands and net:: run there).
#include <stdint.h>

#include "eye_model.h"
#include "head_pose.h"

namespace settings {

constexpr char kWifiUsage[] = "Usage: wifi <name> <password>  (use - for an open network)";

void load();

const char* ssid();   // "" when not set
const char* pass();   // "" when not set or an open network
const char* host();
const char* token();
uint16_t port();      // 0 when not set

bool complete();  // Wi-Fi, server and token are all set

// Each setter saves and returns nullptr, or returns why the value was refused or not saved.
// RAM copies change only once everything is saved.
const char* setWifi(const char* ssid, const char* pass);  // pass "" = open network
const char* setServer(const char* hostPort);  // "<host>:<port>", host [A-Za-z0-9.-]
const char* setToken(const char* token);
const char* forget();

// The wake word: on by default; the threshold in hundredths (50-99), 0 = the model's cutoff.
bool wakeOn();
uint8_t wakeThreshold();
const char* setWakeOn(bool on);
const char* setWakeThreshold(uint8_t hundredths);

// The look to show with no link (the server's sleep_look), in its own NVS namespace (`looks`,
// not wiped by `forget`). sleepLook() gives the saved one: false if none (show "sleep").
// setSleepLook() never writes NVS itself (it runs in the WebSocket callback): a look whose
// bytes differ from the saved one waits in RAM, and loop() writes it, at most once a minute
// (flash wear). Until then sleepLook() still gives the saved one.
bool sleepLook(eye::Look* out);
void setSleepLook(const eye::Look& look);
bool sleepLookPending();   // a newer look waits to be written

// The head's asleep pose (the server's sleep_pose), the same way: namespace `looks`, key
// `pose`, not wiped by `forget`, written only when the bytes differ, at most once a minute
// (its own timer). sleepPose() is false if none is saved (use head::Pose{}, the droop).
bool sleepPose(head::Pose* out);
void setSleepPose(const head::Pose& pose);
bool sleepPosePending();   // a newer pose waits to be written

void loop(uint32_t now);   // call from loop(): writes a waiting look or pose when allowed

}  // namespace settings
