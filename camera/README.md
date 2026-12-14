# Camera firmware

ESP32-S3-CAM firmware for CARL's face camera: PlatformIO, Arduino core 3.x (pioarduino), the bundled esp32-camera driver, links2004/WebSockets and ArduinoJson. It will link to the server's `/camera` WebSocket (`../docs/plans/2026-12-13-camera-design.md`). So far only the pure logic in `include/` is here, with its Unity tests; capture, the link and the serial menu come next (camera plan, Task 12), and this file gets the wiring, flashing and setup then.

- **Board:** `esp32-s3-devkitc1-n16r8`, USB-Serial/JTAG on its own USB (COM11 on the user's PC).
- **Constraints:** see `../CLAUDE.md`. Run `pio` from PowerShell, never Git Bash.

## Unit tests (they run on the board)

From PowerShell in `camera/`:

```
pio test --upload-port COM11 --test-port COM11
```

This replaces whatever sketch is on the board.
