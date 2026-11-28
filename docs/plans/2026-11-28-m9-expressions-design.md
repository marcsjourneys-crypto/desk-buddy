# M9 expressions: design

Approved by the user on 2026-11-28.

## Goal

An expression library on the dashboard: tune CARL's eye looks, add new expressions that become emotion tags CARL can use, pick the look for each state, and preview it all on the page and live on the robot.

## Decisions

- **Scope:** tune the existing looks and add new ones. Each new expression is named by the user on the page, with a one-line hint for CARL, and becomes an emotion tag from the next question. There are no animation sequences beyond the three animations that exist today.
- **Two kinds of look:**
  - **shapes:** the firmware's `eye::Params`;
  - **animations:** thinking, surprised and excited. They're editable too: size, speed and one shape setting each.
- **A colour per expression**, cyan `#2EE6E6` by default.
- **Mirrored eyes:** the right eye mirrors the left, with an optional "right eye differs" set of sliders.
- **States** (idle, listening, thinking, asleep) each pick an expression from the library.
- **Preview** on the page with the firmware's maths, plus a "Show on robot" switch for the real eyes.
- **The server works out the look and sends its numbers** (approach A). The robot doesn't know expression names; the library lives only on the PC. The asleep look is the one exception: the robot keeps a copy for when there's no server.

## The library

`%LOCALAPPDATA%\desk-buddy\expressions.json`, saved atomically. A corrupt file only warns and shows a banner, and the built-in library is used instead.

**An expression** has:
- **a name**, which is also its emotion tag: 2–20 lowercase letters. The 7 built-in emotions can be tuned, but can't be removed or renamed: neutral, happy, sad, surprised, sleepy, thinking and curious.
- **a hint**: one plain line of at most 80 characters, with no braces, `<`/`>`, control or invisible characters.
- **`usable`**: whether CARL may pick it as an emotion. It's on by default.
- **a `kind`**: `shape`, `thinking`, `surprised` or `excited`.
- **the numbers:**
  - a shape has `left`, a full `Params` without colour, and optionally `right`;
  - an animation has `anim {size, speed, detail}`.
- **`color`**, as `#rrggbb`.

Every number has a fixed range, checked by the server and again by the robot. There are at most **24 expressions**, because the usable ones all go into the prompt.

**States:** `{idle, listening, thinking, asleep}`, each the name of an expression. The built-in library matches today's looks exactly:

| Name | Usable | Look today |
|---|---|---|
| neutral | yes | `idle` |
| happy | yes | `happy` |
| sad | yes | `sad` |
| surprised | yes | the surprised animation |
| sleepy | yes | `sleep` |
| thinking | yes | `skeptical` |
| curious | yes | `up` |
| listening | no | `listening` |
| pondering | no | the thinking animation |
| asleep | no | `sleep` |

The default states are idle = neutral, listening = listening, thinking = pondering and asleep = asleep.

- Deleting an expression a state uses is refused, and the message names the state.
- Reset puts one built-in expression, or the whole library, back to its default.

## Server

- **Dynamic tags.** `brain/emotion.py`'s fixed `EMOTIONS` becomes the library's usable names. The tag parser and its stream hold-back are rebuilt at the start of each question, like the prompt.
  - Any bracketed lowercase word of 2–20 letters at the start of a reply is still stripped from speech. If it isn't a usable name, it shows as neutral.
  - The prompt lists each usable tag with its hint, and says they're labels, not instructions.
  - The canned lines may use any usable expression.
- **Working out the look** (`expressions.py`) applies today's firmware rules (`looks.h`):
  - speaking shows the reply's emotion;
  - idle, listening and thinking show their state's expression;
  - no link shows asleep.
  - On every change the server sends `look {kind, color, left, right?, anim?}`, a few hundred bytes. `state` and `emotion` are still sent as before.
- **Compatibility.** New firmware sends `"looks": 1` in `hello`, and `look` and `sleep_look` go only to a robot that did. An older robot keeps its built-in looks.
- **`sleep_look {…}`** is sent after each `welcome`, and again when a saved change alters the asleep look.
- **Preview.**
  - While "Show on robot" is on and CARL is idle, page edits are sent as `look` straight away, at most 10 a second.
  - The real look comes back when the switch goes off, CARL stops being idle, the page closes or disconnects, or 60 s pass without an edit.
  - A wake or key press always wins.
- **Endpoints.** Each is a change like any other, needing our Origin and the page's token:
  - `GET/PUT /api/expressions`;
  - `POST /api/expressions/preview {look}`;
  - `POST /api/expressions/preview/stop`.
- **Applies** at the next question for tags and the prompt, and at once for the robot's looks.

## The page: an Eyes tab

- **On the left:**
  - the list of expressions, each with a live thumbnail, built-ins first;
  - **Add expression**;
  - the four state drop-downs.
- **On the right, the editor:**
  - both eyes, large and animated, blinks included;
  - name, hint and "CARL may use it";
  - kind and colour;
  - sliders with their values and ranges;
  - "Right eye differs";
  - Save, Revert, Reset to default (built-ins), Delete (your own);
  - Show on robot, greyed out with no robot connected.
- **Unsaved edits** are kept when you switch between expressions, marked with a dot.
- **`eyes.js`** ports `drawLid`, the fill and cut, and the three animations from `eyes.cpp` to a 240×240 canvas per eye. The Live tab's eye uses it too, replacing today's rough SVG copy.
- The page follows the dashboard's rules: `textContent` only, a strict CSP, and no inline handlers or styles.

## Firmware

- **`eye::Params`** gains a colour (RGB, blended like the rest). The three animations take `size`, `speed` and `detail` in place of their constants.
- **The `look` handler:**
  - a shape blends in as today;
  - switching to or from an animation hides the change behind a blink, as today;
  - every number is range-checked, and a bad message is dropped and logged once per burst.
- **The server's looks take over.** After a first `look`, the robot stops mapping state and emotion itself until the link drops. Blinks stay automatic on idle shapes.
- **`sleep_look`** is saved in NVS only when it differs, at most once a minute, and shown whenever the link is down. With no saved copy, the built-in one is used. The built-in looks stay as the fallback.
- **The servos** aren't affected.

## Errors

| Problem | What happens |
|---|---|
| Corrupt or invalid `expressions.json` | Warning and banner, built-in library used; a save replaces the file |
| A saved entry that no longer passes the checks | Skipped, marked invalid on the page |
| Deleting an expression a state uses | Refused, naming the state |
| An unknown tag from CARL | Stripped from speech, shown as neutral |
| An older robot | No `look`; built-in looks |
| A bad `look` on the robot | Dropped, logged once per burst |

## Testing

- **Server:**
  - the store: checks, atomic save, corrupt file, defaults equal to today's looks;
  - dynamic tags: parsing, hold-back, unknown tags;
  - the prompt block;
  - working out the look per state;
  - `look` and `sleep_look` sent only to a robot that announced `looks`;
  - the preview's limits and every way it ends;
  - the endpoints' checks.
- **Page:** the tab's elements, no inline handlers, every preview release.
- **Firmware** (Unity, on the board): range checks, colour blending, the animation settings and the look parsing.
- **Geometry:** one table of sample looks, with the key points the page and the firmware must both produce.
- **User check:**
  1. Tune happy; the robot matches the page.
  2. Add `smug`; CARL uses it.
  3. Change the listening look.
  4. Restart the server; the asleep look stays.
