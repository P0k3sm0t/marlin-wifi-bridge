# Hardware, wiring and SD setup

## 1. Identify the hardware

- A Marlin printer mainboard with an unused documented hardware UART.
- An ESP32 board that ESP3D supports. Identify the exact ESP32 variant and flash size before choosing a build environment. The original compressed bridge used a classic ESP32-D0WD rev 3.0 with 4 MB flash.
- A suitable regulated power supply for the ESP32. An ESP32 development board can usually be powered by its USB connector during setup. Check your board's documentation.
- The printer's dedicated SD reader and a card it already accepts. A separate ESP32-compatible reader is needed only for the optional **ESP32 SD** feature.

## 2. Wire the ESP32 to the printer UART

Power down both devices first. Use the mainboard pinout for the exact board and revision. Find the header's TX, RX and ground, and use the UART number assigned to that header in the Marlin board definition. TFT and Wi-Fi headers can be different UARTs even on the same board.

| Printer controller | ESP32 |
| --- | --- |
| UART TX | RX GPIO selected in ESP3D |
| UART RX | TX GPIO selected in ESP3D |
| Ground | Ground |

Use 3.3 V UART signals at the ESP32. If the controller UART signals use a higher voltage, use an appropriate level shifter. A header's supply pin voltage does not identify the UART logic voltage. During initial setup, power the ESP32 over USB and connect just TX, RX and ground to the printer. Follow the ESP32 board's power limits before replacing USB power with a printer supply. [Espressif UART documentation](https://docs.espressif.com/projects/esptool/en/latest/esp32/esptool/serial-connection.html)

For example, a supported classic ESP32-WROOM development board can assign UART2 RX to GPIO16 and TX to GPIO17 when those pins are available and configured explicitly in ESP3D. Some boards reserve these pins for PSRAM or other peripherals. Use the actual ESP firmware's pin settings. On the controller end, follow the matching manufacturer reference. [Example SKR 3 board documentation](https://github.com/bigtreetech/SKR-3)

### Included SKR 3 H723 setup

The included custom pair uses UART3 on the SKR 3 V3.0 Wi-Fi header and UART2 on the ESP32. On the SKR 3 header, BTT labels the pins from the perspective of the ESP module. Connect PD8, labeled **ESP-RX**, to ESP32 GPIO16. Connect PD9, labeled **ESP-TX**, to GPIO17. Connect the grounds. The TFT retains its separate UART1. Both printer links use 500000 baud in the reference configuration. [SKR 3 pinout](https://github.com/bigtreetech/SKR-3)

## 3. Configure Marlin for your printer

Build from the original working configuration or a configuration matching your exact printer, MCU and mainboard. Back up `Configuration.h`, `Configuration_adv.h`, a working firmware image, and your current `M503` output first. Preserve the board environment, axis directions, endstops, steps, thermistors, heater limits, probe and motor-driver settings.

| Setting | What to check |
| --- | --- |
| `MOTHERBOARD` and PlatformIO environment | Match the controller and its MCU. Similar board names can have different bootloaders and environments. |
| `SERIAL_PORT`, `SERIAL_PORT_2`, or `SERIAL_PORT_3` | Enable the physical UART you wired. Keep your established USB/TFT configuration if it uses a different UART. |
| `BAUDRATE` or the matching per-port rate | Use the same rate in ESP3D and Marlin. Begin at 115200 for an ordinary console setup. The original compressed bridge used 500000 on its configured UART. |
| `SDSUPPORT` and `SDCARD_CONNECTION` | Enable Marlin's SD support and select the onboard or external reader actually attached to the mainboard. Keep the reader writable for transfers. |
| `BINARY_FILE_TRANSFER` | Enable only if building a firmware intended for Marlin binary SD writes. Standard `M28 B1` capability alone does not establish compatibility with the custom compressed transfer. |
| EEPROM, probing and `G34` | Keep the features specified by your hardware. Use EEPROM, bed mesh and dual-Z controls only for features enabled and validated on your printer. |

Build with the documented PlatformIO environment for your board, then flash using the board manufacturer's method. A controller that flashes from SD commonly requires a specific filename, card format and slot. Confirm the filename, success indication and rollback steps in the controller manual. Verify LCD and controls, room-temperature sensor readings, endstop directions, and thermal protection before using remote motion or heaters. [Marlin configurations](https://github.com/MarlinFirmware/Configurations) · [Marlin serial options](https://marlinfw.org/docs/setting/serial.html) · [Marlin SD options](https://marlinfw.org/docs/features/media_printing.html)

## 4. Install and configure ESP3D

1. Choose the [firmware path](../firmware/README.md) for your hardware and desired features. Connect the ESP32 to your computer by USB with a data cable. Select the board and its serial device in the flash tool. Disconnect the printer UART while using a programmer if the two devices share the programming UART.
2. For standard ESP3D, follow the upstream installation guide. Select Marlin, use the correct ESP32 build environment, explicitly match the RX/TX GPIO and baud rate to your wiring, and enable the TCP/serial socket service. The project example uses port 8888. Install the matched ESP3D WebUI as directed by the upstream release.
   A fresh reference ESP3D build defaults to TCP port 23. Set `bridge` in the host configuration to match the actual ESP3D socket port.
3. Join the ESP32 setup access point and enter your local Wi-Fi details. Open the address assigned by your router, check the UART speed and socket port, and set the device's authentication options as supported by your firmware. Keep the raw serial socket and ESP32 web server on a trusted LAN.
4. In the ESP3D console, send `M115` and then `M105`. Look for a Marlin firmware report and plausible temperatures. Resolve UART or baud problems before connecting Marlin WiFi Bridge. [ESP3D installation and configuration](https://www.esp3d.io/) · [ESP3D firmware source and releases](https://github.com/luc-github/ESP3D/releases)

## 5. Prepare the cards

**Printer card.** Insert a writable card compatible with the Marlin mainboard or display configured as its reader. FAT32 is a common starting point for modern printer cards. Check your board's documentation and back up any existing files before formatting. Use a simple filename such as `WAIT.GCO` for the initial no-motion test. `M20` should list the file. The host's binary upload generates a unique 8.3 filename.

**Optional ESP32 card.** Connect a reader supported by the exact ESP32 firmware build. For an SPI reader, match the firmware's configured SCK, MOSI, MISO and CS pins to the module. Connect ground and use the supply and signal voltages documented for that module. For SDIO, follow the board's SDIO pinout and pull-up requirements. Use a reader and pins separate from the printer's card. Never wire both controllers to drive an ordinary breakout simultaneously. Mount the card and check a file listing before uploading. The dashboard shows this card only when the compatible storage endpoint responds.

The included custom firmware assigns **GPIO27 to CS**, **GPIO18 to SCK**, **GPIO23 to MOSI**, and **GPIO19 to MISO**. Use common ground and 3.3 V SPI signals. Only connect a 5 V supply to a reader rated for 5 V input with 3.3 V-compatible SPI. Otherwise use the supply specified by the reader.

![ESP32 SPI microSD wiring for the included custom firmware](esp32-microsd-wiring.png)

## 6. Troubleshoot

| Symptom | Check |
| --- | --- |
| ESP3D web page works but the host cannot connect | Verify the bridge TCP port, firewall, socket service, and whether another host owns the UART. |
| Connected but no `M115` reply | Check crossed TX/RX, common ground, logic level, and both devices' baud and UART selection. |
| OrcaSlicer refuses the host | Test the Python host address and port, then check the key and the selected host type. |
| Printer card list is empty | Check the card format, insertion, selected Marlin SD connection, and `M20`. |
| Compressed transfer fails to negotiate | Verify the exact ESP32 and Marlin firmware pair. Use a direct SD copy while checking compatibility. |
| ESP32 card tab is unavailable | Verify the reader, card, and the firmware's storage API support. Printer SD uses a different card. |
