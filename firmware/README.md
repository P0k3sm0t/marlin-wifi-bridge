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

This source package contains the host and its existing compression client. The corresponding custom ESP32 and Marlin firmware source is needed before distributing the custom firmware builds here. If you already have that matching firmware pair installed, the host uses its existing `SPAWN1` handshake. Standard ESP3D can provide transparent serial communication while the custom builds are being prepared for release.

The original ESP32 OTA application image was built for a classic ESP32-D0WD rev 3.0 with 4 MB flash, Arduino ESP32 3.0.4, two 1.25 MiB OTA slots and UART2 at 500000 baud. Treat those as reference details for that build. The application-only image requires its matching bootloader and partition table. A blank ESP32 requires the full USB installation layout for the exact release.

The ESP32 card functions additionally require firmware exposing the host's storage API and a wired, supported reader. See [the compression guide](../docs/compression.md) for compatibility by operating mode.
