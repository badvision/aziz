# Curtain Studio

Reverse engineering + control stack for two cheap BLE "SMART LED Curtain Lights"
(Surplife / Action, 2×2 m, 400 LEDs each, ~5 V), driven as one **40×20 display**;
field-measured ~6 ft × 6 ft per curtain (~3.6 in LED pitch).

Three deliverables:

1. **`curtainlib/`** — Python library: BLE scan/connect, the vendor wire protocol,
   frame encoding, LZ4-style compression, upload pipeline, and a full virtual
   curtain (`sim.py`) so everything can be developed and tested without hardware.
2. **`tools/`** — CLIs (`scan.py`, `send.py`) and test harnesses.
3. **`editor/`** — a web editor: pixel-grid drawing, animation generators,
   timeline, project save/load, and a *house-at-night* preview that simulates the
   LEDs glowing on a facade — plus a live bridge that pushes uploads to the real
   (or virtual) curtains over BLE.

---

## 1. How pairing works

There is no proprietary pairing. The curtain is a plain BLE GATT peripheral that
advertises under the name prefix **`IOTBT`** (e.g. `IOTBT-999825`). The vendor app
"pairs" by simply connecting to that advertisement and talking GATT:

| item | value |
|---|---|
| service | `0000ffff-0000-1000-8000-00805f9b34fb` |
| write characteristic | `0000ff01-…` (commands go here) |
| notify characteristic | `0000ff02-…` (+ CCCD `00002902-…`) |
| second service | `0000fe00-…` — OTA bootloader, unused |
| MTU | macOS/CoreBluetooth negotiates ~185; the device also accepts 512 on Linux/Windows |

On connect the app (and `CurtainDevice.connect()` here) does, in order:

1. subscribe to `ff02` notifications,
2. send a **clock-sync** payload `10 14 …` (local time encoded),
3. send the status query `ea 81 8a 8b 59`.

The device answers with status/notification frames on `ff02`.

## 2. Wire protocol

**Envelope.** Every command *payload* is turned into MTU-sized BLE writes by
`protocol.Framer`:

- single write: `01 seq 80 00 <len:u16> <len+1> 0A <payload>`
- multi-fragment: first `41 seq 00 00 <total:u16> <n+1> 0A <chunk>`, then
  `41 seq <ctl:u16 = k | 0x8000 if last> <n> <chunk>` …

(`0x0A` is the command marker; `seq` wraps 1..255. The framer emits V1 per
the app's logcat; the codeberg captures show V0 (`00`/`40`) — the device
accepts both, and `sim.py` parses either.)

**Commands** (payload after the marker):

| command | bytes |
|---|---|
| power on / off | `71 23` / `71 24` (+ legacy sum byte) |
| solid color | `e2 0b <hue8> <bri8>` (hue = deg·255/360, bri 0..255) |
| built-in effect | `e0 02 00 <id> <speed> <brightness>` (ids 1..17) |
| play uploaded animation | `e2 09 01 <speed> <brightness> 00` |
| frame upload (AC) | `e2 07 <count>`, `e2 08 <index> <800 raw bytes>`, then `e2 09` play |
| set scrolling text | `e2 04 00 00 <2×glyphs> <glyph records>` (device-native text engine) |
| text engine params | `e2 05 <mode> 00×8 <v1> <v2> <v3> <selector>` (selector 0..5) |
| paint masked LEDs | `e2 0c 90 <hue8> <bri8> <mask:50B>` (see below) |
| enter draw mode | `e0 0e 01` (then `e2 06` layer draws accumulate; `e2 0c` paint needs no draw mode) |
| clock sync | `10 14 …` |

**Paint (`e2 0c`) — the streaming primitive.** hue 0..255 (= deg·255/360),
brightness 0..255 (0 = erase), then a 50-byte mask: 1 bit per LED, MSB-first,
**column-major** (bit *i* = column *i*/20, row *i*%20; 0 = leave unchanged).
There is **no saturation channel**: red and white words map to the same
paint, so device palettes must differ in hue or brightness. Black = erase
(bri 0). Verified on device 2026-12-06 with the Samsung-monitor webcam
oracle (`tools/webcam.py`), plus single-pixel hue/bri checks on 2026-12-08.

**Paint quantization (`encode_paints`, bridge / `deviceFrame`, editor).**
A half can hold 84-109 distinct TSV16 words per frame (measured on the
50-frame 3D Present), but the radio budget is ~21 paints per half per frame
(15 ms quiet each). Both sides therefore quantize identically (must stay in
sync): bucket hue (15 × 8 steps) × brightness (8 × 4 steps), keep the 20
fullest buckets, fold every other pixel into its nearest kept bucket
(toroidal hue distance, hue weighted 2×). Off is always its own first paint
so a dropped paint leaves a pixel dark, not ghosted. An exact-match 21-slot
palette was tried first and collapsed that animation to dim pastel blobs —
the fold-into-background erased 60-90 colors per frame; nearest-neighbor
folding keeps the dominant hues and the bright highlights (max fold error on
that content: ~48° hue / 12 val levels, worst case).

**Text engine (`e2 04` / `e2 05`) — the device's own scrolling-text mode.**
This is the app's "scrolling text" feature: the *device* generates the
scroll animation natively; no `E2 08` frame uploads are involved (verified
in the 2026-12-09 00:19 phone logcat session: `e2 04` + `e2 05`, zero
`E2 08`s). This is how the vendor app produces "20+ frame" text animations.
The 20-frame cap of the manual frame editor does **not** apply to this path.

`e2 04` (set text) payload:
- `e2 04 00 00 <N>` where `N = 2 × glyph count` (codeberg "foobar": `0c` =
  6 glyphs; our capture: `18` = 10 glyphs).
- then glyph records. Two app formats observed:
  - codeberg (older app): `0c <14-byte bitmap>` per glyph (fixed 14 B).
  - current app: a 20-byte header block, then `<0x64> <len> <len bytes>`
    per glyph with variable `len` (12 or 24 B observed; tail bytes not
    fully decoded).
- **Bitmap encoding (both formats):** 2 bits per pixel, 4-level
  antialiasing (00 off → 11 full), **column-major** (column 0 first),
  MSB = top row, 8 rows × W cols where W = bytes·8/16 (12 B → 6 cols,
  14 B → 7, 24 B → 12). Rendered samples read as proper AA characters
  (codeberg `foobar` decodes to F o o b a r), baseline ≈ row 5 with two
  rows of descender space (inferred from the rendered set).

`e2 05` (text engine parameters), current-app format
(`e2 05` + 13 bytes):
- `ff` = apply full settings, `02` = single-parameter update; then 8 zero
  bytes, `<v1> <v2> <v3>` (our capture held 1e 32 50 = 30/50/80, constant
  across all updates — presumably speed/brightness/scale), then a
  selector byte 0..5. Codeberg annotated the selector on the *old*
  encoding: 00 = fixed, 01 = twinkle, 03 = scroll right, 05 = scroll down
  (device-verified by that author); the value fields are not yet fully
  decoded.

**Device status / acks.** The bridge forwards raw notifications over WS as
`{"t":"notify"}`. `EA 81` reports state, not upload acceptance: in its body,
byte 6 is power (`23` on), byte 7 is mode (`74` DIY playback), and bytes 8–9
are play mode and speed. State alone cannot prove that new frames were stored.

**Stale-session failure mode.** The controller is single-central and keeps a
zombie app-layer session for seconds after a client disappears: writes then
"succeed" at the ATT level but the device ignores them (no notify, no
display). Cure: disconnect ≥3 s before reconnecting; verify a session with a
known command (`solid`) + expect a notify before streaming.

**Frame-buffer upload — these controllers are product `0x00AC`.** The
phone's captured Surplife writes use `E2 07` / `E2 08`, not the `EA 01..04`
file-upload protocol used by the different C2 controller. The frame payload
is **raw TSV16**, not RGB565 and not an LZ4 block. The ESP32 compresses frames
only while staging the timeline in its own memory, then restores their raw
bytes before BLE transmission.
The browser's `frame_ok` means the ESP32 received a frame; it is not a curtain
acknowledgement. Device timeout, write failure, or a disconnected assigned
side returns `upload_done` with `ok:false` without starting old content.

**Pixels (TSV16).** One LED = 16 bits: `hue(7) << 9 | sat(4) << 5 | val(5)`.
Hue units are 3° (0..120 → 0..360°), sat 0..15, val 0..31 (0 = dark).
A 20×20 frame packs **column-major** (x outer, y inner), big-endian u16 → 800 bytes.

**Upload** (`upload.build_payloads()`, application limit 128 frames):

1. `E2 07 <N:u8>` starts an N-frame upload.
2. `E2 08 <index:u8> <800 raw bytes>` stores each frame; indices start at 1.
3. Only after both assigned curtains acknowledge all frames, send
   `E2 09 01 <speed> <brightness> 00` to start looping playback.

**Flow control:** the curtain echoes `E2 07 <N>` to accept the upload begin.
`E2 08` frames have no application-layer echo: their BLE fragments use GATT
write-with-response, with the captured app's quiet time between frames.
`EA 81` is state feedback, not an acknowledgement for a stored frame.
V0 has an eight-byte transport header; V1 has a nine-byte header. Decode the
version and validate length fields rather than scanning arbitrary bytes.
The 128-frame limit is an application staging limit, not a measured AC flash
capacity.

The ESP32 alternates A/B frame writes, then leaves a 2.55-second final settle
window matching the captured frame-to-play gap. This is a conservative storage
settle allowance, not a measured guarantee from controller firmware. It submits
both playback starts before waiting for either curtain's state response.
`up_diag`, the completion statistics, and the TFT retain the last completed
upload's frame count, minimum heap and start-command dispatch skew. Dispatch
skew is not a measurement of physical LED synchronization; each controller
still owns an independent playback clock.

Captured AC command vectors in `br.zip`'s Android logcat:
`01038000000300040AE20714` (20 frames),
`41040000032301F40AE20801…` (first fragment of a raw frame),
`01278000000600070AE209014B6400` (play at speed 75, brightness 100).
The C2 findings from other projects are useful prior art but are not this
device's upload specification.

**Two curtains = 40×20.** Master frames are split at x=20 into A/left and
B/right halves. Each half is mirrored horizontally by default; either mirror
can be disabled independently. Mirroring affects only the wire payload, not
the project or editor preview. Both curtains receive the same playback speed;
start commands are back-to-back, not hardware-clock synchronized.

## 3. Repo layout

```
curtainlib/
  protocol.py   UUIDs, framer, command builders, notification parsing
  pixels.py     TSV16 <-> RGB/HSV, frame pack/unpack, stack ops
  lz4block.py   vendor LZ4 block codec (compress/decompress)
  patterns.py   heart/rainbow/sparkle/scroll/fade generators + 5×7 font
  device.py     CurtainDevice (bleak), CurtainGroup (two-curtain sync)
  upload.py     animation -> EA payloads, 40×20 split, stats
  sim.py        VirtualCurtain + SimClient: full protocol interpreter, no BLE
esp32-bridge/
  esp32-bridge.ino  ESP32 firmware: HTTP editor (:80), WebSocket API (:81), BLE central
  protocol_c.c/.h         C port of protocol.py framer + commands (parity-tested)
  lz4block.c/.h     C port of lz4block.py (parity-tested)
  test/             host parity test + generated vectors (not flashed)
tools/
  scan.py       list IOTBT peripherals
  send.py       send --pattern heart|rainbow|... | --file img.png to a curtain
  verify.py     encoder unit checks vs known captures
  simtest.py    protocol end-to-end against the virtual curtain
  bridgetest.py editor-bridge (WebSocket) end-to-end test
  fps_ladder.py FPS-ceiling probe: alternates full frames, webcam-tallied
  webcam.py     capture + LED stats from the Samsung monitor (calibration)
  gen_parity.py regenerate esp32-bridge/test/parity_expected.h
  gallery_dump.py  APK stock-gallery GIFs -> frames + contact sheets
  firmware_select.py pick the embedded bundle (christmas/fireworks/scenes)
gallery_gifs/     extracted vendor GIFs, contact sheets, scenes_master.json
editor/
  server.py     aiohttp app: static editor + WS bridge to devices/sim/ESP32
  static/       index.html, style.css, app.js (the editor UI)
prior-*/        reference clones (ge0rg/surplife-curtain, magichome2 docs)
```

## 4. Usage

```sh
python3 -m venv .venv && .venv/bin/pip install bleak aiohttp

# find curtains (must be powered; not connected to the vendor app)
.venv/bin/python tools/scan.py

# one curtain, built-in pattern
.venv/bin/python tools/send.py --address AA:BB:CC:DD:EE:FF --pattern heart

# both curtains as one 40x20 screen, from an image or pattern
.venv/bin/python tools/send.py --address A1 --address2 B2 --file photo.png

# web editor (add --sim to use virtual curtains, no Bluetooth needed)
.venv/bin/python editor/server.py --sim
# open http://127.0.0.1:8420

# final-state architecture: editor drives the ESP32 bridge over wifi; the
# Mac's radio is out of the loop entirely
.venv/bin/python editor/server.py --bridge ws://192.168.4.228:81/
```

Editor features: pen/eraser/fill/line/rect/picker with undo-redo, swatch
palette, generators (heart, rainbow ×2, sparkle, scroll, fades, pulse) applied
in *append*, *overlap* (black = transparent) or *overlap + extend* mode (the
existing loop repeats with a cyclic-aware smoothstep dissolve at the wrap),
a font marquee (browser fonts rasterized to per-LED coverage with antialias,
kerning, offset, wave, and a star-wars word-per-step vertical crawl), frame
timeline with thumbnails and onion
skin, 1–30 fps playback, project save/load (JSON), **House · night** preview
that renders the LEDs glowing on a house facade with light spill, and a device
panel: scan, connect (or Sim A/B), Upload & Play with progress, built-in
effects, power, speed/brightness. Shortcuts: `space` play, `[` `]` frames,
`p e f l r i` tools, `ctrl+z` / `ctrl+shift+z` undo/redo.

## 5. ESP32 bridge (headless host)

The curtains are BLE-only, so *something* on the LAN needs a Bluetooth radio.
`esp32-bridge/` is firmware for any ESP32 (WiFi+BLE) that impersonates
`editor/server.py`'s WebSocket protocol, owning both GATT sessions next to the
curtains: the editor UI then runs anywhere and just points at it.

- **Protocol parity:** `protocol_c.c` / `lz4block.c` are byte-for-byte ports of
  `protocol.py`'s framer and `lz4block.py`. `test/test_parity.c` replays
  vectors generated from the Python implementation:
  ```sh
  .venv/bin/python tools/gen_parity.py
  cc -O2 -Wall -Wextra -Iesp32-bridge -o /tmp/parity esp32-bridge/test/test_parity.c \
     esp32-bridge/protocol_c.c esp32-bridge/lz4block.c && /tmp/parity
  ```
- **Build/flash** (deps: `NimBLE-Arduino`, `ArduinoJson`, `WebSockets`):
  ```sh
  .venv/bin/python tools/gen_web.py     # bundle editor/static -> web_assets.h
  .venv/bin/python tools/scene_pack.py  # scenes.json -> scenes_data.h (after scene changes)
  arduino-cli compile --fqbn esp32:esp32:esp32s3:CDCOnBoot=cdc esp32-bridge
  arduino-cli upload -p /dev/cu.usbmodemXXXX --fqbn esp32:esp32:esp32s3:CDCOnBoot=cdc esp32-bridge
  ```
  Set `WIFI_SSID` / `WIFI_PASS` at the top of the sketch first. The board's
  bootloader caps the chip at 4 MB (esptool's flash ID says 8 MB but the
  8 MB partition tables boot-loop: "exceeds flash chip size 0x400000"), so
  the app partition is `huge_app` (3 MB app0; the sketch is ~2.2 MB / 69%).
  The table is pinned by `esp32-bridge/partitions.csv` (sketch-folder copy —
  the last prebuild hook wins, so it overrides the FQBN's table).
  `CDCOnBoot=cdc` routes `Serial` to the USB-Serial-JTAG port so boot logs
  and panic backtraces land on `/dev/cu.usbmodem*` (crash forensics).
  Note: arduino-cli rejects multi-option FQBNs (`...:A=x:B=y`), and
  `--build-property` cannot beat boards.txt defaults, so this machine's
  platform install has `esp32s3.upload.maximum_size` raised from 1310720 to
  3145728 in `boards.txt` — otherwise the size check rejects the 2.2 MB
  app. Re-apply after an `arduino-cli core update` if the build suddenly
  fails with "text section exceeds available space".
- **Use:** the ESP32 self-hosts the editor — open `http://<esp32-ip>/`
  (HTTP :80 serves the bundled UI, protocol WS lives on :81 and app.js picks
  it up automatically). Serving the UI from a laptop instead still works:
  `http://<host>:8420/?bridge=ws://<esp32-ip>:81/` or `server.py --bridge`.
- **Scope of v1:** WebSocket API + BLE central. The LoRa is unused; the TFT
  carries the live status readout (scan results, link state, anim fps, upload
  progress). Uploads stream frame-by-frame over the WS protocol (lz4 halves
  held in RAM, ≤100 KB total) because a whole timeline as one JSON message
  would not fit a non-PSRAM heap. The default live path is device-driven
  `anim_*` paint streaming: the ESP32 loops the timeline over BLE as `e2 0c`
  commands with a 15 ms quiet gap between paints (the controller drops paints
  fired back-to-back), so the display runs without per-frame PC traffic.
  The two curtain halves are painted *interleaved* (L[0], R[0], L[1], R[1]…)
  so each link's quiet windows overlap — half the frame time and no A/B
  skew. Writes are paced, not fire-and-forget: `writeValue` returns busy when
  the NimBLE host queue outruns the radio's connection events, so `send_payload`
  retries (10 × 10 ms) instead of dropping — measured 85% paint loss otherwise.
  Live-paint fps is bounded by the curtain's BLE connection interval
  (~0.5-1 fps for full-color 40×20 frames); device-driven playback (upload
  route or factory patterns) is the fast path, up to ~21 frames at 15-30 fps.
  Frame transfer (`upload_frame` / `anim_frame`) is stop-and-wait: each ~2.2 KiB
  message is answered with `{"t":"frame_ok","i":…}` and the editor sends the
  next only after the ack (3 retries). Back-to-back floods corrupt or drop
  payloads on the bridge's WS RX even though the same flood from Python is
  clean, so the editor never floods.
- **Factory patterns:** the controller's 17 built-in animations are selected
  with `E0 02 00 <id 1..17> <speed> <bri>`; the editor has an independent
  pattern picker per side (A/B selects, "Apply patterns" sends one effect
  message per slot) — the vendor app cannot pick different patterns per side
  comfortably. Applying a pattern stops an active `anim_*` stream so the
  factory animation takes over.
- **Vendor gallery scenes:** the APK ships every gallery pattern as a 20×20
  LED preview animation (`flutter_component_library/assets/images/animation*/
  animation_NN_FFFFF.png`, groups 01–84; single curtain = 400 LED = 20×20).
  `tools/scene_dump.py` extracts all 83 groups into `editor/scenes.json`;
  `tools/scene_pack.py` LZ4-compresses the frames (1.9 MB → 433 KB) into
  `scenes.idx`/`scenes.bin`, which the bridge serves from PROGMEM at
  `/scenes.idx` + `/scenes.bin` (browser decodes the LZ4 blocks in JS), and
  `server.py` serves the same pair from disk. The editor's "A scene"/"B scene"
  selects compose any two groups onto the two halves of the 40×20 timeline
  (shorter loops to the longer); it then plays/streams/uploads like any
  animation. Group names shown where readable off the previews (4 heart, 10
  christmas tree, 16 pumpkin, …); the rest are numbered until identified.
  Each side's widget shows the selected group (animated thumbnail + name) with
  Select/Clear buttons; Select opens a modal picker with Levenshtein fuzzy
  search over id, name and category, organised into the vendor gallery's
  directory categories. Clearing a side loads that half black.
  Opened from the header's **Gallery** button; the modal also carries
  frames/interp/per-side speed and a live composite preview of the result.
  Categories come from content-matching the bundle frames against the
  gallery dirs (the APK's built-in gid numbering differs from the catalog's);
  APK built-ins not present in the dirs land in a "Vendor" section.
- **Link recovery:** each link keeps its wanted address across involuntary
  drops and `link_ensure` reconnects it on demand (`recovered left/right`);
  explicit disconnect clears it. `anim_begin` also tears down zombie anim
  tasks (the WS can die mid-stream) before resetting, instead of stacking a
  second task on the BLE link. For manual/Python reconnects the stale-session
  cure still applies: ≥3 s quiet before reconnecting, then verify with a known
  command before streaming.

## 6. Verification status

- `tools/verify.py` — pixel/framer/compression checks against captured vendor
  bytes (round-trips + known samples).
- `tools/simtest.py` — full protocol against `VirtualCurtain`: solid, paint,
  draw layers, `EA 01..04` upload + play.
- `tools/bridgetest.py` — the editor's WebSocket protocol (connect, upload with
  progress, status, effects, power, disconnect) against two virtual curtains.
  Needs `editor/server.py --sim` **without** `--bridge`: a bridge-relaying
  server answers `status` from the ESP32 and the sim assertions fail.
- Editor UI exercised in a real browser: drawing, generators, marquee, playback,
  upload through the bridge, house preview.
- **Verified on real hardware 2026-12-06** (two curtains on the dev bench):
  scan/pairing, clock+query handshake, solid colors, built-in effects, and
  `e2 0c` paint streaming — colors checked against the Samsung-monitor webcam
  oracle (`tools/webcam.py`), and the stale-session failure mode + the ESP32
  auto-recovery cure confirmed on-device.
- **Self-hosted editor verified 2026-12-06:** page served by the ESP32 itself
  (`http://<esp32>/`, assets regenerated by `tools/gen_web.py` into
  `web_assets.h`), bridge connects on `:81`, scan/connect/log/status all work
  through it. Transfers use stop-and-wait bridge receipts, transaction ownership,
  cancellation on connection loss, and explicit completion success/failure.
- **AC upload verified with a short animation:** the captured `E2 07` / `E2 08`
  raw-HSV path displays the user's first 19 unchanged `3D Present` frames correctly.
  The complete 50-frame file transfers without BLE errors but displays garbled
  output. Its actual controller storage limit remains unmeasured; a successful
  GATT transfer and playback state must not be reported as verified rendering.
  The pixel representation was cross-checked by decoding the original app
  capture: column-major HSV produces recognizable art, RGB565 does not.
- **The C2 `EA 01..04` upload protocol does not apply to these AC controllers.**
  Earlier claims that `E2 07/08` were absent from the vendor capture were wrong.
- **Manual capacity comparison:** compare unchanged prefixes of the supplied
  Present project at 19, 20 and 21 frames before retesting all 50. Keep speed,
  brightness and orientation identical. Record physical appearance separately
  from the transfer report at `/diag`; the precise frame cap remains unknown.
  Phone cloud-gallery captures also use `E2 07` / `E2 08` (observed counts 10
  and 18). The native extended E210/E211/E217 builders exist, but required
  AC routing/header values are not sufficiently resolved for safe transmission.

## 7. Prior art

- [ge0rg/surplife-curtain](https://codeberg.org/ge0rg/surplife-curtain) — same
  product; GATT profile, envelope framing, effect-command captures
  (`surplife-curtain/`, `prior-curtain-led-ha/`).
- [8none1/lednetwf_ble](https://github.com/8none1/lednetwf_ble) — HA
  integration for the Zengge/IOTBT family. Its `ai_instructions/iotbt_variant_findings.md`
  decoded an HCI capture of the Surplife app driving the curtain class
  (product id `0x00C2` = 194, a different controller product) and documents
  shared commands: `71 23/24` power, `E2 0B <hue> <v>` colour, `E0 02 00 <id 1..17>
  <speed> <bri>` effects. Also: byte 8 of the `EA 81` state packet echoes the
  running effect id. Their effect names are generic ("Effect N") — nobody has
  published the vendor's id→name catalog; the names live only in the app's
  Dart UI.
- [NathanBland/ha-surplife-ble](https://github.com/NathanBland/ha-surplife-ble) —
  HA integration whose curtain code (Olliver Schinagl) is **hardware-verified
  on an IOTBT437** (2026-10-17): `core/curtain_c2.py` carries the `EA 01..04`
  upload byte-for-byte as implemented here, the 128-frame/102400 B device cap,
  the per-step ack flow control, TSV16 pixel packing, column-major indexing
  and the `E2 09` play modes (0/1 loop, ≥2 hold frame 1). Their NOTICE credits
  the upstream work. `prior-curtain-led-ha`'s "RLE" claim for `ea` uploads is
  contradicted by this verified LZ4 implementation.
- [marcelrv gist](https://gist.github.com/marcelrv/36f9d2c66a273289211cc5fa73b00018) —
  init sequence (time sync `10`, handshake `EA 81 8A 8B 59`), effect/music
  mode byte layout, and the `E0 15/13/0E` channel-calibration protocol.
- [rabidpaperclip/magichome2-ble](https://github.com/rabidpaperclip/magichome2-ble)
  (`prior-magichome2-ble/`) — same app package but the *deck-light* variant:
  a different command set (palette-based `E1 01`, ids up to 0x21) plus a
  device-hue calibration table; not our wire format.
- NathStudio/protocole-ble-rideaux-led, YaShr00m/zengge-spi-symphony-ble —
  other Zengge-family BLE protocols (LED ridaux, SPI symphony); no overlap
  with the curtain command set.
- **Controller SoC identified (2026-12-09):** the teardown CPU (`C07EBC
  XOB575`, 16-pin) is a **Sunshine Silicon (光明谷) C07E-family** BLE SoC; the
  documented sibling `C07EDP` (sunsili.com / eefocus) is RISC-V 120 MHz,
  256 KB internal flash, BLE 5.4, built-in mic amp + Sigma-Delta ADC, HW
  IR TX/RX, WS2812 driver — matching every feature of the controller box
  (BLE + mic for audio-sync + IR remote). Datasheet:
  <http://www.sunsili.com/doc_21.html>. The vendor notes "program
  encryption" support — if enabled on our board, a raw flash dump is
  useless, which may be why nobody has published one.
- **No ROM dump of the C07EBC controller exists publicly** (searched
  2026-12-09: GitHub/codeberg/GitLab, WLED issues + discourse, vendor sites,
  CN sources). All public RE of this product family is protocol-level.
  New repos found: `borucsan/surplife-curtain` (HA integration, HCI capture,
  fw `06.24.66`), `Consoleable/Curtain-remote` (single-page HTML remote),
  `Sp0Q1/action-smart-led-curtain-2wire` + `hahavideoproductions-dev/...`
  (2-wire LED protocol of the *sibling* Action curtain, board KR-026-R1 —
  different hardware, not the C07E controller).
- **App device registry (2026-12-09):** the APK bundles an LMDB
  device-registry — `packages/briturn_core/assets/zg_device_db/data.mdb`
  (v43, 2026-02-03, 11,831 entries) — mapping product id → feature set.
  The **curtain family** (0xAC, 0xAD, 0xC2, 0x61, 0x6F..0x75, 0x7B,
  0x88..0x8A, 0xC7, 0xE6, 0xEA..0xEC, type `curtainLightE2`) exposes the
  modes: `animationEffect, colorful, musicMic, photoGallery` (0xC2:
  `photoGalleryV2`), `power, settings, splicing, timing, word` — **no
  carousel**. The `carousel` mode (plus `single_speed_carousel` and
  `gallery_speed` properties — a multi-scene rotating gallery with one
  speed for the whole rotation) exists only in the sibling strip/floor-lamp
  families (0x53, 0x56, 0x65-0x6B, 0x6E, 0x76..0x7A, 0x85, 0xAA, 0xAB,
  0xAE..0xB8, 0xBC, 0xDC, 0xE3). Other curtain-specific flags:
  `curtain_photo_flash_new`, `curtain_christmas_tree`,
  `curtainSize_20*20` (11 sizes), `scene_data_v2/v3`,
  `scene_direction`, `text_setting_data`/`text_execute_data`. `splicing`
  is the one unexplored curtain mode (no capture decodes it; the app may
  not expose it for our product in this build — no splicing route
  appeared in the logcat).
- **No evidence of multi-slot/playlist storage anywhere.** `E2 07 <count>`
  carries no slot/index field in any capture (codeberg, marcelrv, borucsan,
  our logcat), and `E2 09` plays a single buffer. The C2 variant's
  `EA 01..04` path has an index byte but it is a fixed `01` in all captures
  (128-frame single-buffer cap per NathanBland's verified `curtain_c2.py`).
  The remote's "next sequence" cycles the 17 ROM-resident factory patterns,
  not user content.

## 8. Vendor stock gallery extraction

The APK bundles the whole pattern catalog as animated GIF previews, one
directory per supported curtain size
(`magichome2_control_page/assets/images/animation_*`). The same pattern id
is rendered at every size: `animation_16_16` is the full 335-pattern
catalog, `animation_standard_20_20` (232) and `animation_40_20` (259) are
the native-size renders for our hardware, `animationcx` (30) is a seasonal
pack, and ids 260-335 exist only in the 16x16 set.

`tools/gallery_dump.py` converts every GIF to 800-byte row-major RGB565 BE
frames (GIF transparency = black/off), round-trip verified bit-exact, and
writes:

- `gallery_gifs/<set>/` — the raw GIFs
- `gallery_gifs/sheet_<S|W|X|C|P>.png` — contact sheets, middle frame, gid
  labelled (a black tile means that pattern's *middle* frame is off, e.g.
  blink patterns; the frames exist in the data)
- `gallery_gifs/scenes_master.json` — the full 939-group catalog:
  `S###` standard 20x20, `W###`/`X###` left/right half of the 40x20 wide
  set (A/B-side pair), `C###` seasonal, `P###` 16x16-only ids upscaled

The user-organized category folders (`Christmas/`, `Fireworks/`, `Scenes/`,
…) under `gallery_gifs/animation_standard_20_20/` are the selection source.
The curated base bundle (118 groups after the by-eye audit that dropped
dupes and mislabeled art) ships first; `tools/pack_catalog.py` then walks the
whole 20x20 catalog (262 groups) and adds every group whose art is not already
present: signature prefilter + best frame-set diff <= 12 for dedupe, a
deny-list of user-audited deletions, GIF transparency mapped to off-black, and
frames packed as RGB565 (800 B/frame — the firmware lz4 blocks only decode at
that size; RGB24 frames produced undecodable blocks). Result: 255 groups,
1.74 MB of lz4, all groups verified decodable by the in-browser decoder.
The firmware now uses a custom partition table (`partitions.csv`: app0
0x3E0000 = 3.875 MB, repurposing the unused SPIFFS region; compile with
`PartitionScheme=custom`): sketch 3,143,261 B = 81% of the slot. The picker
collapses/expands category sections (persisted, search overrides). The 40x20
wide set (W/X gids) stays out of the bundle for now.
## Repository layout and provenance

This repo holds only work we produced: `curtainlib/` (protocol, pixel/color
model), `editor/` (browser editor, self-hosted from the ESP32),
`esp32-bridge/` (Heltec HTIT-Tracker firmware: BLE bridge + TFT stats +
web UI), `tools/` (extraction, packing, bundle gen, calibration),
`capture_video/` (webcam color calibration).

Included so the project builds 100% without the vendor APK: the converted
20x20 gallery art (`gallery_gifs/animation_standard_20_20/`, 262 GIFs) and
the curated bundle source (`editor/scenes.json`, 255 groups). Still out:
the APKs and decompiled app sources (`apk/`, `apk_surp/`, `reflutter*/`),
the 16x16 and 40x20 sets, the catalog dump (`scenes_master.json`), and
generated artifacts (`scenes.bin`, `scenes.idx`, `scenes_data.h`, sheets) —
`tools/scene_pack.py` + `tools/pack_catalog.py` rebuild them from what is
committed. Prior-art protocol research (live in separate repos, e.g.
`surplife-curtain` on codeberg) is not vendored here.

Firmware WiFi credentials live in `esp32-bridge/wifi.local.h` (gitignored):
create it with `WIFI_SSID` / `WIFI_PASS` defines before flashing.
