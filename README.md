# Marlin WiFi Bridge

Run a Marlin 3D printer over your local network using an ESP32 UART bridge and a Python host. Upload G-code from a browser or OrcaSlicer, monitor the printer, and run jobs from the printer's SD card. Matching custom firmware adds compressed transfers, buffered live printing, and a separate ESP32 SD-card workflow.

[Download the v0.1.2 host](https://github.com/P0k3sm0t/marlin-wifi-bridge/releases/tag/v0.1.2) · [Wiring and SD setup](docs/hardware-and-firmware.md) · [Firmware and printer configuration](firmware/README.md)

```text
OrcaSlicer or browser  ->  Python host  ->  ESP32 over Wi-Fi  ->  Marlin over UART
                                            |                        |
                                      optional ESP32 SD         printer SD
```

## Choose a setup

| Feature | Firmware or hardware needed |
| --- | --- |
| Upload to the host, read status and use the terminal | A Marlin controller and ESP3D with transparent TCP-to-UART enabled |
| List and print existing files on the printer SD card | Marlin with SD support and an accessible card |
| Compressed upload to printer SD and buffered live printing | A matching custom ESP32 build implementing the `SPAWN1` protocol. Printer SD upload also needs a Marlin build with the matching binary-transfer decoder |
| Upload, list, download, delete or print from an ESP32 card | Separate SPI/SDIO reader and a custom ESP32 build exposing the storage API |

For the included SKR 3 H723 and classic ESP32 pair, use the custom firmware and `config/printer.spawn1.example.json`. For other printers, start with the correct Marlin configuration for your hardware. Standard ESP3D supports the serial console and printer-side SD operations. The [firmware guide](firmware/README.md) explains how to retain your printer settings and enable the compatible transfer features.

## Quick start

1. Follow the [wiring, SD and firmware guide](docs/hardware-and-firmware.md). Confirm that Marlin replies to `M115` and `M105` from the ESP3D interface before connecting the host.
2. Install Python 3.11 or later. Copy `config/printer.example.json` to `config/printer.json`. Change `printer_name` and substitute the ESP32's IP address and TCP port for the example in `bridge`. Reserve the ESP32 address in your router if possible.
3. From the repository root, run:

   ```sh
   python server.py --config config/printer.json
   ```

   On Windows, use `py -3` in place of `python` if needed. Host files go in the configured data folder. Paths in the JSON are relative to the configuration file.
4. Open [the local dashboard](http://127.0.0.1:5055/) and select **Connect**. Check the reported firmware and ambient temperatures in **Terminal**. Release any other print host that owns the same serial connection.
5. In **Files**, select **Save to server** for your first upload. For an initial SD test, put a file containing only `G4 P1000` on the printer's card, check that it appears in **Printer SD**, then start it from the printer or the dashboard. This only waits for one second.

## Connect OrcaSlicer from another computer

1. Generate a new access key. Run this once from the repository root and keep the file in your local configuration folder:

   ```sh
   python -c "from pathlib import Path; from secrets import token_urlsafe; Path('config/access-key.txt').open('x').write(token_urlsafe(32))"
   ```

2. In `config/printer.json`, set `listen` to the host computer's LAN IP and add `"key_file": "access-key.txt"`. Restart the host. If your firewall blocks access, allow the selected port from your local subnet. Keep the host and ESP32 on a trusted LAN.
3. Add an OrcaSlicer physical printer using the **OctoPrint** host type. Enter `http://YOUR-HOST-IP:5055` as **Hostname or IP**, the same address with a trailing slash as **Device UI URL**, and the key as **API Key**. **Test** should connect to the host.

**Upload** saves the G-code on the host. With the custom SPAWN1 firmware and an idle printer, **Upload and Print** saves a server copy, uploads the G-code to the ESP32's microSD card, and starts the print after the upload succeeds. If the ESP32 reports that its card is unavailable, the host uses the Marlin printer SD card and starts printing after the binary transfer completes. That fallback requires the compatible Marlin firmware and a writable printer SD card. Check that the build plate is clear before choosing **Upload and Print**.

The host LAN address goes into OrcaSlicer. The ESP32 LAN address goes into `bridge` in the host configuration. The API key belongs to the Python host.

## Printing and settings

- **Printer SD** uses the card read by Marlin. Copy a file from a computer or use **Binary to SD** with the matching firmware pair. Use **Print from SD** to start a deliberate print.
- **ESP32 SD** uses a reader connected to the ESP32. The compatible storage firmware can write the file to this card and stream its commands over UART when you choose **Print**. With the v0.1.1 host and ESP32 build, the dashboard shows live hotend and bed temperatures, XYZ position, part fan speed, and print progress during that job.
- **Live print** compresses batches of G-code for the ESP32, which controls the serial flow to Marlin. Read the [compression guide](docs/compression.md) for requirements and transfer differences.
- **Settings** includes ESP3D settings display, Marlin EEPROM reads and writes, and bilinear mesh controls. Keep your own board configuration, heater protections and motion limits. Use Z align only on a configured multi-Z printer with a supported probe and Marlin `G34`.
- **Camera** and **Timelapse** optionally use FFmpeg from your PATH or `--ffmpeg`. Enter a trusted local camera's address and credentials in **Settings**. Keep the resulting data directory private.

## Test the host

```sh
python -m unittest discover -s tests -v
```

The tests run against a local simulator. They exercise OrcaSlicer-style API access, uploads, DEFLATE payloads, the serial console, and settings reads without connecting to a printer. Check [hardware setup](docs/hardware-and-firmware.md) before flashing or running a physical print.

The host grew out of Spawn Print. See [third-party notices](THIRD_PARTY.md) for ESP3D, Marlin and related projects.
