# Wiring

> The pin map below must stay in sync with `firmware/include/pins.h`; change both in the same commit.

## Board

Hosyond ESP32-S3 DevKit N16R8 (16 MB flash, 8 MB octal PSRAM). It connects to the PC through the USB-C port marked **COM/UART** (CH343).

## Pin rules

- **Never use** GPIO 26–37: flash and octal PSRAM (35–37 are the octal PSRAM lines).
- **Avoid** the strapping pins 0, 3, 45 and 46, and the USB pins 19 and 20, for peripherals.
- GPIO 48 is the onboard RGB LED.

## Power

### Final build

| Rail | Source | Feeds |
|---|---|---|
| **5V rail** | 5 V 3 A USB-C charger → USB-C breakout with 5.1 kΩ resistors from CC1 and CC2 to GND (without them a USB-C charger gives no power) | Both servos, the amp's VIN, the antenna LED, and the ESP32 through its **5V pin** |
| **3V3 rail** | The ESP32's onboard regulator (3V3 pin) | Both eyes and the mic. Nothing that draws heavy current. |
| **GND** | Shared by everything | The breakout's GND, the ESP32 GND, every module's GND |

- **Bulk capacitors:** 1000 µF electrolytic, 16 V or more, with the stripe to GND.
  - C1 across the 5V rail, close to the servos.
  - C2 across the amp's VIN, close to the amp.
- **Leave the board's IN-OUT jumper open.** While it's open, the 5V pin only takes power in; USB does not come out on it. Never bridge it while the 5V rail is connected, or the rail would feed back into the PC's USB port.
- **Never power the servos from 3V3.** They can draw up to about 0.7 A each and would reset the board.

### Current bench setup (2026-11-24)

- The board runs on USB only.
- The amp's VIN is on **3V3**, because the 5V pin gives no USB power. Keep `vol` at about 70 or below, or loud peaks load the regulator.
- The servos run from an external 5 V supply with its GND joined to the ESP32's (since 2026-11-29). Keep that ground off the mic's GND pin.

## Pin map

| Part | Signal | GPIO | Status |
|---|---|---|---|
| Eyes (shared SPI2) | SCK (board label "SCL") | 12 | wired |
| | MOSI (board label "SDA") | 11 | wired |
| | DC | 10 | wired |
| | RST (shared, driven by the left panel only) | 9 | wired |
| | CS left / CS right | 13 / 14 | wired |
| | Backlight (both) | 18 | reserved |
| Chest OLED (2.42" SSD1309, SPI, on the eyes' bus) | SCL / SDA / DC (shared with the eyes) | 12 / 11 / 10 | wired |
| | CS / RES | 38 / 39 | wired (bring-up passed 2026-11-29) |
| Amp MAX98357A (I2S0 TX) | BCLK / LRC / DIN | 15 / 16 / 17 | wired |
| Mic INMP441 (I2S1 RX) | SCK / WS / SD (L/R to GND) | 4 / 5 / 6 | wired |
| Touch pad | touch channel 7 | 7 | planned |
| Backup button (internal pull-up) | — | 8 | planned |
| Servos pan / tilt | LEDC PWM, 50 Hz | 1 / 2 | wired (sweep passed 2026-11-29) |
| Antenna WS2812B | DIN | 21 | planned |
| Onboard RGB LED | — | 48 | on board |

All of these avoid:
- GPIO 26–37, used for flash and octal PSRAM;
- the strapping pins 0, 3, 45 and 46;
- the USB pins 19 and 20.

GPIO 13 is SPI2's default MISO line, but the panels never send data back, so the bus has no MISO and 13 can be a chip select.

## Per-module connections

### Eyes: 2× GC9A01 1.28" round displays

| Display pin | Left eye | Right eye |
|---|---|---|
| VCC | 3V3 | 3V3 |
| GND | GND | GND |
| SCL (really SCK) | GPIO 12 | GPIO 12 |
| SDA (really MOSI) | GPIO 11 | GPIO 11 |
| DC | GPIO 10 | GPIO 10 |
| RST | GPIO 9 | GPIO 9 |
| CS | **GPIO 13** | **GPIO 14** |
| BLK | GPIO 18 (reserved; unconnected = full brightness) | GPIO 18 (reserved) |

### Chest display: 2.42" 128×64 OLED (SSD1309)

| OLED pin | Connects to |
|---|---|
| GND | GND (not the mic's GND pin) |
| VCC | 3V3 |
| SCL (really SCK) | GPIO 12 (shared with the eyes) |
| SDA (really MOSI) | GPIO 11 (shared with the eyes) |
| RES | GPIO 39 |
| DC | GPIO 10 (shared with the eyes) |
| CS | GPIO 38 |

- The module comes set for SPI (resistors R3/R4/R5); leave them. Don't solder R18, which would tie CS to ground and make the OLED listen to the eyes' traffic.
- The firmware holds CS high from boot, so the OLED ignores the eyes. Its own bus runs at 8 MHz; the eyes keep 80 MHz.
- An OLED has no backlight: a blank panel is completely dark. The serial `oled` command lights every pixel for 2 s, then draws a test pattern.

### Speaker amp: MAX98357A and a 3 W speaker

| Amp pin | Connects to |
|---|---|
| VIN | 5V rail (final), 3V3 (bench, for now) |
| GND | GND |
| BCLK / LRC / DIN | GPIO 15 / 16 / 17 |
| SD | Tied to VIN. This switches the amp on (left channel); on this board, SD left loose keeps it off. |
| GAIN | Not connected (9 dB) |
| Speaker + / − | Speaker terminals |

### Mic: INMP441

| Mic pin | Connects to |
|---|---|
| VDD | **3V3 only** |
| GND | GND |
| SCK / WS / SD | GPIO 4 / 5 / 6 |
| L/R | GND (left channel) |

Keep the mic wires short and away from the speaker and servo wires.

**Give the mic its own power and ground** (learned 2026-11-29): run its VDD from a 3V3 pin and its GND and L/R to a GND pin that nothing else uses, with a 100 nF cap (plus 10 µF if you have one) across VDD and GND at the mic. Keep SCK/WS/SD away from the eyes' SPI wires (GPIO 9–14). When the mic shared a rail with the eyes, every eye redraw (a blink, a look change) put a burst of pulses about 55 ms apart on the mic, at up to −4 dBFS. The wake model took those bursts for speech, so the robot false-woke every 8–10 s while linked. `wake test` stayed quiet, because its eyes animate nonstop and steady noise is filtered out.

### Servos: 2× MG90S

| Servo wire | Pan | Tilt |
|---|---|---|
| Red | 5V rail | 5V rail |
| Brown | GND | GND |
| Orange (signal) | GPIO 1 | GPIO 2 |

- Pan is limited to about ±60° and tilt to about ±20° (provisional).
- Centre the horns by hand before the first power-on: the first move goes straight to centre.

### Planned

| Part | Connection |
|---|---|
| Antenna LED (WS2812B in a brass tube) | DIN ← GPIO 21 through a 330 Ω resistor; VDD → 5V rail; GND → GND. A 100 nF capacitor at the LED is optional. |
| Touch pad (copper foil on the head) | One short wire → GPIO 7 (the chip senses touch itself; no other parts). |
| Backup button | GPIO 8 ↔ GND (internal pull-up; no resistor). |
