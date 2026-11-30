# Timers and the chest display: design

Approved by the user on 2026-11-29.

## Goal

Countdown timers and a pomodoro by voice ("Hey CARL, set a timer for 15 minutes", "start a pomodoro"), shown on the chest OLED, with a chime and one spoken line when time is up.

## Decisions

- **Scope:** one countdown timer and one pomodoro, which can run at the same time. Not included: several named timers, an idle chest screen, and the dashboard.
- **Time's up:** a chime, then one line from CARL, and the chest flashes. It's said once and needs no answer.
- **The pomodoro moves on by itself:** work 25, break 5, then work again, with a 15-minute long break after every 4th round, until it's stopped.
- **The server keeps the time; the robot only draws it.**
- **Nothing is saved:** a server restart clears the timers.

## Voice: two tools

Both are plain tools in `tools/registry.py` with strict schemas. Timers can't change anything on the computer, so they aren't computer-control actions: they're outside `ActionGuard`, need no spoken "yes", and are offered with `COMPUTER_CONTROL` off.

**`timer(action, minutes?, label?)`**
- **`action`** is `set`, `check` or `cancel`.
- **`minutes`** is a number above 0 and up to 1440 (24 h). Claude converts "an hour and a half" itself. Seconds are kept, so "90 seconds" is 1.5.
- **`label`** is optional: 1–20 letters, digits and spaces, such as "pasta".
- **Set** replaces a running timer, and the result says so ("Replaced the 10-minute tea timer").
- **Check** gives the time left, or "No timer is running."
- **Cancel** gives "Cancelled." or "No timer was running."

**`pomodoro(action, work?, short_break?, long_break?, rounds?)`**
- **`action`** is `start`, `pause`, `resume`, `skip`, `stop` or `check`.
- **The lengths** are in minutes, and only for that session:

  | Setting | Range | Default |
  |---|---|---|
  | `work` | 1–120 | 25 |
  | `short_break` | 1–60 | 5 |
  | `long_break` | 1–60 | 15 |
  | `rounds` (before the long break) | 2–8 | 4 |
- **Start** while one runs restarts it.
- **Check** gives the phase, the round and the time left.
- **Results** are short plain text for CARL to say in his own words.
- **Prompt rules:**
  - call the tools only when the user asks;
  - never claim a timer is set unless the result says so;
  - give times in plain speech ("fourteen minutes left").

## Server: `timers.py`

- **One `Timers` object, on the event loop,** with a clock that can be swapped for tests. It holds the timer `{label, ends_at, length}` and the pomodoro `{phase: work|short|long, round, ends_at, paused_left, lengths}`.
- **Tools run on the tool thread,** and each call is posted to the loop.
- **When a timer or phase ends,** an alert is queued: a chime, then one line.
  - Example lines: "Your 15-minute pasta timer is done." / "Break time: 5 minutes." / "Long break: 15 minutes." / "Back to work: round 3 of 4."
  - The next pomodoro phase starts at once; the alert only reports it.
- **Alerts wait while CARL is busy** (listening, thinking or speaking), for up to 60 s, and then play anyway at the next idle moment.
  - An alert never cuts off a reply, a key press or a wake.
  - A key press stops an alert, like any canned line.
- **The chime:** a short two-tone sound (about 0.6 s), made once in numpy at 16 kHz and played through the same player as speech. So it plays on the robot's speaker, or on the PC with no robot.
- **The lines are canned:** spoken with the current voice, never remembered, emotion `happy`.
- **The chest state** is worked out from the timer and the pomodoro and sent as `chest {…}`:
  - on every change (set, cancel, a phase change, pause, resume, an alert flash);
  - every 30 s, to correct drift;
  - after the welcome.
  - It goes only to a robot whose hello says `"chest": 1`, a real int ≥ 1, like `looks` and `poses`.
- **The Live tab** shows timer actions as action lines (`timer set 15 min`, `pomodoro start`). There's no other dashboard part.

## The `chest` message

```json
{"type": "chest",
 "timer": {"left": 899, "label": "pasta"} | null,
 "pomodoro": {"left": 1499, "phase": "work|short|long", "round": 2, "rounds": 4, "paused": false} | null,
 "flash": "timer|pomodoro" | null}
```

- `left` is whole seconds, 0–86400.
- `label` is ≤ 20 characters, or empty.
- `flash` asks for about 5 s of flashing on the robot, which then shows the rest of the message.
- `{"timer": null, "pomodoro": null}` turns the screen off.

## Firmware

- The hello says `"chest": 1`.
- **`parseChest`** range-checks every field. A bad message is dropped and logged once.
- **The robot counts down locally** from its own `millis()` between messages, and stops at 0.
- **The screen:**

  | Running | Shows |
  |---|---|
  | Nothing | off (dark; no burn-in) |
  | A timer | big `14:59`, its label or "TIMER" above, a bar emptying along the bottom |
  | A pomodoro | big `24:59`, "WORK 2/4", "BREAK" or "LONG BREAK" above, round dots |
  | Both | the soonest big, the other small on a top line (`tea 3:12`) |
  | Paused | the time blinks slowly, with "PAUSED" above |
  | `flash` | about 5 s of flashing, then the rest |

  - Over an hour it shows `1:29:59`.
  - It dims after 2 minutes on the same phase.
- **Redrawing:** only when the shown text changes (about once a second) or while flashing, at most about 30 a second, from the main loop. The OLED's bus runs at 8 MHz; the eyes' stays at 80 MHz.
- **On link loss** the screen turns off: the server owns the timers.
- The serial `oled` test stays.

## Errors

| Problem | What happens |
|---|---|
| A length out of range, or not understood | The tool refuses; CARL asks again in his own words |
| Check or cancel with nothing running | "No timer is running." / "No pomodoro is running." |
| No robot | The chime and speech on the PC; no chest |
| The robot reconnects | The current `chest` state is sent after the welcome |
| A bad `chest` message on the robot | Dropped, logged once |
| An alert while CARL is busy | Waits up to 60 s, then plays at the next idle moment |
| A server restart | Timers are gone; nothing is saved |

## Testing

- **Server** (fake clock):
  - set, replace, check and cancel;
  - the pomodoro's phases, the long break, pause, resume, skip and stop;
  - alerts waiting while CARL is busy, and a key press stopping one;
  - the tools' checks;
  - `chest` only to a robot that announced it, after the welcome, and every 30 s.
- **Firmware** (Unity, on the board):
  - `parseChest`;
  - the time formatting (`m:ss`, `h:mm:ss`);
  - the local countdown;
  - choosing what to show in each case.
- **User check:**
  1. Ask for a 1-minute timer: it shows on the chest, then the chime and CARL's line.
  2. Ask how long is left, then set one and cancel it.
  3. Start a pomodoro with 1-minute work and 1-minute breaks: it moves from work to break to work by itself; pause, resume and skip work.
  4. Run both at once: the chest shows both.
