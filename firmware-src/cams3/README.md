# Nous-Girl CamS3 camera firmware

**Candidate:** `cams3-nous-0.1.0` for the M5Stack Unit CamS3-5MP (U174-B / PY260), hardware revision **`0x01` only**. Owner: Filippo. This runs on the separate camera, not on the StackChan CoreS3. It has no microphone, OTA, robot credentials, image storage or production HTTP listener. No hardware was flashed or tested for this build.

## Reproduce the build on this Mac

Run from the repository root. The commands use a per-user cache and the Apple Silicon build of Arduino CLI. To reuse an existing cache, set `CAMS3_TOOLING_DIR` to its absolute path before running them. Reruns can skip downloads and installs if the pinned versions are already installed. Leave `secrets.h` absent for a credential-free compile check.

```sh
T="${CAMS3_TOOLING_DIR:-$HOME/Library/Caches/Nous-Girl/cams3-tooling}"
mkdir -p "$T"/{bin,tmp,data,downloads,user,build,cache}
export TMPDIR="$T/tmp"
export ARDUINO_DIRECTORIES_DATA="$T/data"
export ARDUINO_DIRECTORIES_DOWNLOADS="$T/downloads"
export ARDUINO_DIRECTORIES_USER="$T/user"
export ARDUINO_BUILD_CACHE_PATH="$T/cache"
export ARDUINO_BOARD_MANAGER_ADDITIONAL_URLS=https://espressif.github.io/arduino-esp32/package_esp32_index.json
CLI="$T/bin/arduino-cli"
FQBN='esp32:esp32:m5stack_unit_cams3:PSRAM=opi,CDCOnBoot=cdc,FlashSize=16M,PartitionScheme=huge_app,UploadSpeed=115200,DebugLevel=none'
curl -fsSL https://downloads.arduino.cc/arduino-cli/arduino-cli_1.3.1_macOS_ARM64.tar.gz \
  -o "$T/downloads/arduino-cli_1.3.1.tar.gz"
tar -xzf "$T/downloads/arduino-cli_1.3.1.tar.gz" -C "$T/bin" arduino-cli
"$CLI" core update-index
"$CLI" core install esp32:esp32@3.3.8
"$CLI" lib install 'WebSockets@2.7.2' 'ArduinoJson@7.4.2'
"$CLI" compile --fqbn "$FQBN" --build-path "$T/build" --warnings default firmware-src/cams3
```

The command emits an ESP32-S3 application at `$T/build/cams3.ino.bin` and companion bootloader and partition binaries. This public build has no credentials and cannot open the setup AP until you build the private version below. Keep private binaries and flash backups out of Git and out of the disposable cache.

Flash settings: **M5UnitCAMS3**, hardware USB CDC enabled on boot (115200 serial), OPI PSRAM, 16 MB flash, **Huge APP (3 MB No OTA/1 MB SPIFFS)**. The filesystem partition is unused. Wi-Fi, WiFiMulti, Preferences, WebServer, TLS and the camera driver come from Espressif's pinned core. `WebSockets` is Links2004 Arduino WebSockets. Keep Core Debug Level at None; do not turn on WebSockets debug tracing, which can print handshake headers.

## Confirm revision and flash (Alex only)

1. Disconnect the camera from the robot. On USB bench power, connect **camera Grove → Grove cable → Grove2USB-C adapter → Mac USB-C**. There is no USB-C socket on the camera. To enter download mode, **with power off**, short **G0 to GND** (P2 pins 3 and 4) with the jumper, then connect USB. Find the camera's actual `/dev/cu.usbmodem*` port, not the StackChan's.
2. Before uploading anything, know the rollback. Either have M5Burner's **Unit CamS3-5MP** factory image ready, or privately save the camera's full flash to restore its exact prior state. In download mode, set `PORT` to the camera's USB port, then use an existing private directory you control outside Git and outside the build cache:

   ```sh
   ESP="$T/data/packages/esp32/tools/esptool_py/5.2.0/esptool"
   BACKUP_DIR="/absolute/path/to/your/private/backup-directory"
   BACKUP="$BACKUP_DIR/cams3-original-$(date +%Y%m%d-%H%M%S).bin"
   (umask 077; "$ESP" --chip esp32s3 --port "$PORT" --baud 460800 \
     --before no-reset --after no-reset read-flash 0x0 0x1000000 "$BACKUP")
   wc -c "$BACKUP"    # Must report 16777216 bytes if read-flash succeeded.
   ```

   A full dump can contain credentials; keep it private. If the read fails, stop before overwriting anything. Do not force writes past a protection error.
3. Use [M5Stack's hardware version check sketch](https://docs.m5stack.com/en/arduino/m5unitcams3_5mp/program) on the **camera**, monitor at 115200, and note the printed result. It reads SCCB address `0x1f`, register `0x0200` on SDA GPIO17 / SCL GPIO41. With the same board settings, compile/upload that separate sketch first, then remove the jumper and power-cycle. **Proceed only if it prints `0x01`.** `0xFF` requires a *separate* isolated Arduino data tree under `cams3-tooling`, Espressif core **3.1.0**, and [M5's camera archive](https://m5stack-doc.oss-cn-shenzhen.aliyuncs.com/1050/libespressif__esp32-camera.zip) in place of `libespressif__esp32-camera.a` at `packages/esp32/tools/esp32-arduino-libs/idf-release_v5.3-083aad99-v2/esp32s3/lib/` within that tree. Back up the stock `.a` there first. Do not modify this `0x01` toolchain or assume this sketch compiles against `3.1.0` unchanged. Stop on any other revision or an unreadable result.
4. In a local editor, copy `firmware-src/cams3/secrets.h.example` to `firmware-src/cams3/secrets.h`. Set only `CAM_SETUP_PASSWORD` to a unique randomly generated 16–63 character ASCII passphrase. Use a different passphrase than your Wi-Fi password. Leave host and camera key macros blank if setting them in the portal. The file is ignored; the AP passphrase will still be embedded in the private flash binary. Do not post the file or share build artifacts that contain it. In a shell with `umask 077`, set `PRIVATE_BUILD` to a new private build directory outside Git and outside the cache. Re-run the compile command, replacing `--build-path "$T/build"` with `--build-path "$PRIVATE_BUILD"`.
5. Power off, short G0 to GND again and reconnect USB. Set `PORT` to the newly enumerated camera port. To upload the private build, run this from the worktree root in the same configured shell. It writes bootloader, partition table and application, not a whole-flash erase:

   ```sh
   "$CLI" upload --fqbn "$FQBN" --port "$PORT" --input-dir "$PRIVATE_BUILD" firmware-src/cams3
   ```

   Remove the jumper and power-cycle. Open USB serial at 115200. Expect the version, lowercase station MAC (the `Device-Id` for `hg_cam.devices`), PSRAM size and setup state. The next checks are on the physical camera; this build does not prove them.

## Set up Wi-Fi and the camera link

- Join the WPA2 `NousCam-Setup` network with the private AP passphrase, then open `http://192.168.4.1/` directly. There is no captive redirect; the page uses HTTP inside the password-protected setup network. Join only your own camera's AP. The camera shuts down its station interface and WSS while this listener is active.
- Select a Wi-Fi slot 1–5 and enter its SSID and passphrase. Enter the approved WSS **DNS hostname only**, without `wss://`, port, path or query, and the separate **camera** key. Use a randomly generated base64url key. Saving replaces the selected slot, retains other slots, and reboots. Reopen setup to add the hotspot in another slot. For iPhone hotspot, enable **Maximize Compatibility** and keep the hotspot settings screen open for first association. Use `p` in the USB serial monitor to reopen setup when Wi-Fi is working and to rotate the camera key. Leave both server fields blank when only adding Wi-Fi. No saved values are prefilled.
- Without configured Wi-Fi, setup starts at boot. After an unsuccessful normal boot connection attempt (about 20 s), or after about 3 minutes without Wi-Fi after a connection, the camera also opens setup. The portal closes after five minutes if unused. An unconfigured build without `CAM_SETUP_PASSWORD` does not open an AP. Settings persist in NVS, which is not encrypted in this build. Physical flash access is not protected.
- The client connects outbound over port 443 to `/hg/cam/v1/ws` only. TLS verifies DNS identity, the certificate chain and time; SNTP must get the clock before the first connection. Trusted roots are GTS Root R1–R4 and ISRG Root X1, from Google Trust Services and Let's Encrypt. If the approved host presents another chain, fix the trust configuration rather than disabling verification. The camera key travels only in the TLS-protected Authorization header. No key is in the path or query. Modem sleep is `WIFI_PS_MIN_MODEM`.

## Bench checks before integration

- Start with **VGA**, also the hub's provisional default. The pinned driver's MEGA_CCM settings cover **QVGA, VGA, HD and UXGA**; all are still provisional on the U174-B until tested. `SVGA` and `XGA` are recognized protocol tokens but return `unsupported_size`: the driver has no native setting for either. Default quality is 12 (protocol range 0–63) and default still discard is 2 (range 0–5). Photos and stream frames over 1,500,000 bytes are rejected. Verify JPEG geometry, focus, first-frame latency, and which quality values produce sensible results on the bench.
- Blue GPIO14: one second solid at boot; fast blink while joining Wi-Fi; double blink in the portal; slow blink while linking over WSS; a brief heartbeat every ten seconds when connected and idle; solid throughout capture or streaming; triple blink on camera or WebSocket errors. The driver is off when idle. Confirm the timing and LED behavior on hardware.
- Streams accept 1–5 fps as a ceiling, not a guaranteed sensor rate. A local monotonic 30 s deadline stops new frame acquisition or writes regardless of server behavior. Expired acquisitions are discarded. A driver read or TLS write already in progress can finish returning after the cutoff; a partial JPEG closes the socket instead of corrupting the next reply. `stream_stop` and link loss stop the stream when observed. No acknowledgement is required for start or stop.
- Verify station failover between home Wi-Fi and the hotspot. Measure on USB power first, with modem sleep on. For a comparison build only, add `#define CAM_BENCH_DISABLE_MODEM_SLEEP 1` to your ignored local `secrets.h`, use a separate private output directory and flash that build. Restore the build without the override afterward. Do not infer the CoreS3 Grove port can supply capture and Wi-Fi current. Only try Grove power separately if authorized, without attaching both power sources and while watching for either board resetting.

## Rollback

Unplug the camera; the server's original robot-camera fallback does not require the CamS3. To restore the camera, use the same download-mode wiring and M5Burner's **Unit CamS3-5MP** factory image (not Unit CamS3 / OV2640). Alternatively, after checking the backup is for this exact unit, use the same configured `ESP`, `PORT` and `BACKUP` to restore the full private image:

```sh
"$ESP" --chip esp32s3 --port "$PORT" --baud 460800 --before no-reset --after no-reset \
  write-flash --flash-size keep --flash-mode keep --flash-freq keep 0x0 "$BACKUP"
```

Remove the jumper and power-cycle after restore. Factory restoration may bring back M5's factory services; keep the device off trusted networks until deliberately reconfigured. Do not flash the robot, change its camera settings or alter the live server as part of this firmware procedure.
