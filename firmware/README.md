# ESP32 and Marlin firmware

## Standard firmware setup

Use the official ESP3D firmware matched to your ESP32 board for transparent TCP-to-UART operation. Select the matching ESP3D WebUI. Use Marlin built with the verified configuration for your printer. Follow the [complete wiring and setup instructions](../docs/hardware-and-firmware.md).

### Reference ESP32-WROOM build

This reference is for a classic 4 MB ESP32 development board whose GPIO16 and GPIO17 are available. The included patch sets UART2 RX to GPIO16, TX to GPIO17, and the firmware target to Marlin. It uses ESP3D's default 115200 baud and TCP port 23 on a fresh installation. Set the socket port in `printer.json` to match the ESP3D setting, or change the ESP3D service port to 8888.

From the parent folder of this repository, clone the upstream release, check the commit, apply the patch, and build with PlatformIO:

```sh
git clone --branch v3.0.2 --depth 1 https://github.com/luc-github/ESP3D.git
cd ESP3D
git rev-parse HEAD
git apply --unidiff-zero ../marlin-wifi-bridge/firmware/esp3d-3.0.2-uart2.patch
pio run -e esp32dev
```

The upstream commit is `83baa7ddeea4cbd59a9e8c7ff25347042573a8a5`. For a fresh board, disconnect printer power and the printer UART, connect the ESP32 by USB, and run `pio run -e esp32dev -t upload --upload-port YOUR_PORT` after confirming the port. PlatformIO provides the bootloader and partition layout for the selected board. Install the matching ESP3D WebUI by following upstream setup. The application binary by itself is for a device already using the same board and layout.

- [ESP3D source](https://github.com/luc-github/ESP3D)
- [ESP3D firmware releases](https://github.com/luc-github/ESP3D/releases)
- [ESP3D WebUI](https://github.com/luc-github/ESP3D-WEBUI)
- [Marlin source and releases](https://github.com/MarlinFirmware/Marlin)
- [Marlin configurations](https://github.com/MarlinFirmware/Configurations)

## Custom compression and ESP32 storage

The [v0.1.1 firmware downloads](https://github.com/P0k3sm0t/marlin-wifi-bridge/releases/tag/v0.1.1) include the matching custom ESP3D 3.1.3 and Marlin builds, their corresponding source, and SHA-256 checksums. Use `firmware: "spawn1"` in the host's printer configuration to enable the compressed transfer controls.

Update the host and ESP32 firmware together for live statistics and heater and fan controls during an ESP32 card print. The Marlin image and ESP32 partition layout are the same as in v0.1.0. Apply the OTA update while the printer and transfers are idle.

The [v0.1.2 host](https://github.com/P0k3sm0t/marlin-wifi-bridge/releases/tag/v0.1.2) routes OrcaSlicer's **Upload and Print** through ESP32 microSD using the firmware from v0.1.1.

### ESP32 USB install and OTA update

The custom ESP32 build targets a **classic ESP32-D0WD 4 MB** board with GPIO16/GPIO17 available. It uses Arduino ESP32 3.0.4, two 1.25 MiB OTA slots, UART2 at 500000 baud, and TCP port 8888 by default.

- **Fresh USB install**. Power off the printer and disconnect its UART before connecting the ESP32 to USB. Use [esptool](https://docs.espressif.com/projects/esptool/en/latest/esp32/) with the merged `esp32-spawn1-4mb-usb.bin` at offset `0x0`. Confirm the board and serial port. The merged image installs the bootloader, partition table, OTA data and application.

  ```sh
  python -m esptool --chip esp32 --port YOUR_PORT write_flash 0x0 esp32-spawn1-4mb-usb.bin
  ```

- **Existing matching installation**. Upload `esp3d-spawn1-ota.bin` through ESP3D's firmware updater only when its `spawn_4mb.csv` layout already matches. Keep the printer and its transfers idle. Wait for the ESP32 to restart before reconnecting.
- **Web UI**. Install the Marlin package from [ESP3D Web UI v3.1.0](https://github.com/luc-github/ESP3D-WEBUI/releases/tag/v3.1.0). Upload `index.html.gz` to the ESP32 flash filesystem root from the maintenance page (`/?forcefallback=yes`). Set your own Wi-Fi settings. The storage page is embedded in the custom firmware and is available at `/spawn-storage` with the optional SPI card connected.

To build the custom firmware yourself, extract `esp3d-spawn1-source.zip` and run `pio run -e esp32dev` in its source root. The source contains `spawn_4mb.csv`, the custom transfer and storage code, and the embedded storage page generator. Use the [pinout and SD guide](../docs/hardware-and-firmware.md) to verify your hardware before flashing. The raw TCP socket and ESP32 card API belong on a trusted LAN.

### Marlin on the included SKR 3 H723 printer

The included Marlin image and configuration are for the **Spawn I3 reference printer with a BTT SKR 3 V3.0 STM32H723VGT6 mainboard**, dual Z with a BLTouch probe, TMC2209 drivers, and a 195 × 200 × 185 mm configured print envelope. The build uses `STM32H723VG_btt`, application address `0x08020000`, and the TFT/LCD card slot for printing. It keeps Marlin thermal protection enabled.

1. Compare your board, MCU, wiring, probe, heaters, sensors, drivers and mechanics with the reference. Back up your currently working firmware, configuration and EEPROM report.
2. For a matching reference machine, copy `marlin-skr3-h723-spawn-i3.bin` to the root of a FAT32 microSD as `firmware.bin`. Use the **mainboard's** update slot with the printer powered off. Power it on and check for `FIRMWARE.CUR` after the update. The separate TFT card is the reference printer's G-code storage.
3. Confirm `M115` and room-temperature readings. Validate saved EEPROM values before using motion or heaters. Recheck probe and endstop behavior, home with the bed clear, calibrate Z offset, and measure a fresh mesh as appropriate. A firmware update does not replace printer calibration.

### Build a configuration for a different Marlin printer

Extract `marlin-spawn1-source.zip`. It contains the custom Marlin source and complete reference `Marlin/Configuration.h` and `Marlin/Configuration_adv.h`. Start from a working configuration for your exact hardware. Port its machine-specific settings into the supplied source and check the config version before compiling. The reference setup uses `SERIAL_PORT 1` for the TFT and `SERIAL_PORT_2 3` for the ESP. Use the UART assigned to your actual header. The ESP and Marlin must agree on baud rate.

Keep `SDSUPPORT`, the correct `SDCARD_CONNECTION`, and the binary transfer options enabled for the compressed SD feature. The custom reference enables `BINARY_FILE_TRANSFER`, `BINARY_FILE_TRANSFER_DEFLATE`, and uses 1024-byte transfer packets with DEFLATE and Heatshrink 14/4 support. Those options are implemented in the supplied custom source. Select the documented PlatformIO environment for your board. Build the reference with `pio run -e STM32H723VG_btt`. Follow the actual board's flash procedure and verify it using the [hardware and SD guide](../docs/hardware-and-firmware.md).
