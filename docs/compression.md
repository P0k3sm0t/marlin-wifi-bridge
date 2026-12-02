# Compressed transfers and print modes

The host preserves the compression client used by Spawn Print. The existing protocol identifier remains `SPAWN1` so a compatible installed ESP32 can still connect.

| Mode | Data and destination |
| --- | --- |
| Save to server | Stores the uploaded G-code on the Python host. No printer commands are sent. |
| Binary to SD | The host compresses the complete file with zlib DEFLATE. The ESP32 coordinates a compatible serial binary transfer to the Marlin card. The stored file contains ordinary G-code. |
| Buffered live print | The host strips comments and blank lines, then packetizes the commands into independently compressed blocks. The ESP32 decodes the blocks and feeds Marlin over UART, tracking acknowledgment progress. |
| Copy to ESP32 SD | The host writes through the custom ESP32 storage HTTP API. The file lives on the ESP32's own card. |

The binary upload streams file compression into a temporary file. Live jobs use up to 8 KiB of decoded G-code per block and retain the acknowledged offsets for progress. The host pipelines up to four units and requires a final completion response. Compression reduces the amount of data transmitted on the compressed link. Overall time still depends on the ESP32, UART, Marlin build, SD write speed and the G-code.

Stock Marlin binary transfer capability and the matching compressed protocol are separate requirements. A bridge that can relay plain G-code can still run the console and Marlin-side SD controls with standard firmware. See the [firmware compatibility table](../firmware/README.md).

The buffered mode rejects numbered or checksummed streams and commands that need interactive session handling inside the file. Use the printer SD card for files with interactive pause or filament-change commands when appropriate for your firmware. Firmware that implements compatible job controls can expose pause, resume and filament change through the workspace.
