# Head poses: design

Approved by the user on 2026-11-29.

## Goal

CARL's head (the pan and tilt servos) takes a pose for each state, tuned on the dashboard and previewed live on the robot. The head never moves while the mic is listening.

## Decisions

- **Scope:** a pose per state, tuned on the dashboard. Emotion gestures and idle glances are left for later.
- **Listening holds still.** There is no listening pose: the head stays where it is while the mic streams (a wake, the key, a follow-up window), and moves to the thinking pose once the question ends. The MG90S motors are loud right next to the mic.
- **A pose per state**, not per expression: idle, thinking, speaking and asleep.
- **The server works out the pose and sends its numbers**, like the eyes' looks (M9, approach A). The robot keeps a copy of the asleep pose for when there's no server.

## The poses

Each has a **pan** (−60 to 60°), a **tilt** (−20 to 20°) and a **speed** (20–180°/s, default 90). They're saved in `%LOCALAPPDATA%\desk-buddy\expressions.json` as `head {idle, thinking, speaking, asleep}`, next to the states, and checked by the same store. A file without `head` gets the defaults.

| State | Default | Idea |
|---|---|---|
| idle | pan 0, tilt 0 | facing forward |
| thinking | pan 10, tilt 8 | a small "hmm" tilt |
| speaking | pan 0, tilt 5 | facing you, chin up a little |
| asleep | pan 0, tilt −15 | drooped (no link, or CARL stopped) |

## Server

- **Working out the pose:** idle, thinking and speaking each send their state's pose; listening sends nothing; no link means asleep.
- **Messages:**
  - `pose {pan, tilt, speed}` on every state change that has a pose;
  - `sleep_pose {pan, tilt, speed}` after each `welcome`, and again when a save changes the asleep pose.
  - Both go only to a robot whose hello says `"poses": 1` (a real int ≥ 1, like `looks`). The welcome order becomes `welcome`, `wake_config`, `sleep_look`, `sleep_pose`, `look`, `pose`, `state`.
- **Preview ("Move on robot")** uses the eye preview's rules: only while CARL is idle, at most 10 a second, and it ends (the real pose comes back) when the switch goes off, CARL leaves idle, the page closes or hides, the event socket closes, the robot goes, or 60 s pass without an edit. A wake or key press always wins.
- **Endpoints:** the head poses go in the library's `PUT /api/expressions` (same version check); `POST /api/expressions/pose-preview {pose}` and `/pose-preview/stop`. Each change needs our Origin and the page's token.

## The page

A **Head** section on the Eyes tab: three sliders (with number boxes and ranges) for each of the four states, **Save**, **Revert** and **Reset to default**, and **Move on robot** (greyed out unless a robot that takes poses is connected). It follows the dashboard's rules: `textContent` only, strict CSP, no inline handlers or styles.

## Firmware

- The hello says `"poses": 1`.
- **`pose`:** every number range-checked against the same ranges; a bad message is dropped and logged once per burst. A good one starts an eased move of both servos at its speed, with no pulses once they arrive (as today).
- **Never moves while the mic streams.** A pose that arrives while listening is held (the newest wins) and applied when the mic stops.
- **`sleep_pose`** is saved in NVS (namespace `looks`, not wiped by `forget`) only when it differs, at most once a minute, like `sleep_look`. On link loss the robot moves to it; at boot it goes straight there (the real position is unknown). With no saved copy, the built-in droop (pan 0, tilt −15).
- Older servers never send `pose`, so the head stays still.

## Errors

| Problem | What happens |
|---|---|
| A bad `head` in `expressions.json` | Warning and banner; default poses used; a save replaces them |
| A bad `pose` on the robot | Dropped, logged once per burst |
| A pose while the mic streams | Held; applied when listening ends |
| An older robot | No `pose`; the head stays put |
| No saved asleep pose | The built-in droop |
| A refused preview (not idle, no robot) | 409; the switch turns off and shows why |

## Testing

- **Server:** pose checks and defaults; the pose per state (listening sends nothing); `pose` and `sleep_pose` only to a robot that announced poses; the preview's limits and every way it ends; the endpoints' checks.
- **Page:** the Head section's elements, no inline handlers.
- **Firmware** (Unity, on the board): parsing and range checks; holding a pose while the mic streams, then applying it; the saved or built-in asleep pose.
- **User check:**
  1. Say "Hey CARL" and ask something: still while you talk, the thinking tilt, facing you while speaking.
  2. On the Eyes tab, drag the thinking pose with **Move on robot** on: the head follows. Save.
  3. Stop CARL: the head droops. Start it again: it comes back up.
  4. No false wakes from the servos moving (the Live tab).
