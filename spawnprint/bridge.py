"""ESP3D SPAWN1 client from the Spawn MarlinBFT integration (MIT)."""

import re
import secrets
import socket
import struct
import tempfile
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from threading import Event, Lock
from urllib.parse import urlsplit


_BLOCK = 8192
_SD_STEP = 16384
_WINDOW = 4
_GCODE_EXTENSIONS = {".gcode", ".gco", ".g"}


def is_gcode(name):
    return Path(name).suffix.lower() in _GCODE_EXTENSIONS


def sd_name(name, existing=()):
    stem = re.sub(r"[^A-Z0-9_]", "_", Path(name).stem.upper())[:8] or "UPLOAD"
    occupied = {PurePosixPath(entry.lstrip("/")).name.upper() for entry in existing}
    candidate = stem + ".GCO"
    index = 2
    while candidate in occupied:
        suffix = f"_{index}"
        candidate = stem[:8 - len(suffix)] + suffix + ".GCO"
        index += 1
    return candidate


def _deflate_file(path, output):
    raw = 0
    compressor = zlib.compressobj(level=9)
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(262144), b""):
            raw += len(block)
            output.write(compressor.compress(block))
    output.write(compressor.flush())
    return raw


def _encode_live(path, output, cancelled, record_block=None):
    total = 0
    source_offset = block_end = 0
    block = bytearray()

    def write_block():
        compressed = zlib.compress(block, 6)
        output.write(struct.pack("<HH", len(compressed), len(block)))
        output.write(compressed)
        if record_block is not None:
            record_block(total, block_end)

    with open(path, "rb") as source:
        for number, line in enumerate(source, 1):
            if cancelled():
                raise InterruptedError("Live print cancelled")
            source_offset += len(line)
            if number == 1 and line.startswith(b"\xef\xbb\xbf"):
                line = line[3:]
            line = line.split(b";", 1)[0].strip()
            if not line:
                continue
            if (len(line) > 480 or not re.fullmatch(rb"[\x20-\x7e\t]+", line)
                    or b"*" in line or re.match(rb"[Nn]\s*\d", line)):
                raise ValueError(f"Unsupported G-code format on line {number}")
            if re.match(rb"M\s*(?:0|1|23|24|25|28|29|110|112|600|997)(?!\d)", line, re.I):
                raise ValueError(f"Interactive or session control command on line {number}")
            if len(block) + len(line) + 1 > _BLOCK:
                write_block()
                block.clear()
            block.extend(line + b"\n")
            total += len(line) + 1
            block_end = source_offset
    if block:
        write_block()
    return total


@dataclass
class ClimateRequest:
    kind: str
    value: int
    identity: str = field(default_factory=lambda: secrets.token_hex(4))
    completed: Event = field(default_factory=Event)
    result: str | None = None


class EspTransfer:
    def __init__(self, port, timeout_ms, logger, cancel_event=None, on_position=None, on_climate=None,
                 on_report=None, on_job_control=None):
        address = urlsplit(port)
        if address.scheme != "socket" or not address.hostname or not address.port:
            raise ValueError("ESP32 transfer requires the printer's socket:// connection")
        self.address = (address.hostname, address.port)
        self.timeout_ms = timeout_ms
        self.logger = logger
        self.cancel_event = cancel_event
        self.cancel_key = secrets.token_hex(16) if cancel_event is not None else None
        self.socket = None
        self.response = bytearray()
        self.on_position = on_position
        self.on_climate = on_climate
        self.on_report = on_report
        self.on_job_control = on_job_control
        self.climate_supported = False
        self.telemetry_supported = False
        self.job_controls_supported = False
        self.interactive = False
        self.climate_lock = Lock()
        self.climate_pending = None

    def set_climate(self, kind, value):
        change = ClimateRequest(kind, value)
        with self.climate_lock:
            if not self.climate_supported or self.socket is None or self._cancelled():
                raise RuntimeError("The ESP32 has not opened live temperature and fan controls")
            if self.climate_pending is not None:
                raise RuntimeError("Wait for the previous temperature or fan change")
            self.climate_pending = change
        try:
            with socket.create_connection(self.address, timeout=1.5) as control:
                control.sendall(f"SPAWN1 CLIMATE {self.cancel_key} {change.identity} {kind} {value}\n".encode("ascii"))
                with control.makefile("rb") as reply:
                    if reply.readline(64).strip() != b"SPAWN1 QUEUED":
                        raise RuntimeError("The ESP32 did not accept the setting")
            if not change.completed.wait(13):
                raise RuntimeError("Marlin did not confirm the change. Check the current target before retrying.")
            if change.result == "EXPIRED":
                raise RuntimeError("The setting expired while Marlin was busy with a print command")
            if change.result != "APPLIED":
                raise RuntimeError("The print ended before Marlin confirmed the setting")
        finally:
            with self.climate_lock:
                self.climate_pending = None

    def _event_line(self, line):
        if line == b"SPAWN_CAP CLIMATE1" and self.cancel_key:
            self.climate_supported = True
        elif line == b"SPAWN_CAP TELEMETRY1":
            self.telemetry_supported = True
        elif line == b"SPAWN_CAP JOB1":
            self.job_controls_supported = True
        elif self.on_job_control and line.startswith(b"SPAWN_JOB "):
            fields = line.decode("ascii", errors="replace").split()
            if (len(fields) == 5 and fields[1] in {"queued", "working", "waiting", "done"}
                    and fields[2] in {"P", "C"} and fields[3].isdigit() and len(fields[3]) <= 10
                    and fields[4] in {"-", "H", "C", "U", "T"}):
                _, stage, kind, prompt, step = fields
                self.interactive = stage in {"working", "waiting"}
                self.on_job_control(None if stage == "done" else dict(
                    stage=stage, kind="pause" if kind == "P" else "color", prompt=int(prompt), step=step))
        elif self.on_report and line.startswith(b"SPAWN_MARLIN "):
            self.on_report(line.removeprefix(b"SPAWN_MARLIN ").decode("ascii", errors="replace"))
        elif self.on_climate and line.startswith(b"SPAWN_TEMP "):
            self.on_climate("temperature", line[11:].decode("ascii", errors="replace"))
        elif self.on_climate and line.startswith(b"SPAWN_FAN "):
            pwm = line[10:]
            if len(pwm) <= 3 and pwm.isdigit() and int(pwm) <= 100:
                self.on_climate("fan", int(pwm))
        elif line.startswith(b"SPAWN_CLIMATE "):
            fields = line.split()
            if len(fields) != 5 or fields[2] not in (b"APPLIED", b"EXPIRED"):
                return
            with self.climate_lock:
                change = self.climate_pending
                if change and fields[1] == change.identity.encode() and fields[3:] == [change.kind.encode(), str(change.value).encode()]:
                    change.result = fields[2].decode()
                    change.completed.set()

    def print_control(self, action, prompt=0):
        if not self.job_controls_supported or self.socket is None or self._cancelled():
            raise RuntimeError("The ESP32 has not opened print controls")
        command = {"pause": "P", "color": "C", "start": "S"}[action]
        with socket.create_connection(self.address, timeout=2) as control:
            control.sendall(f"SPAWN1 JOB {self.cancel_key} {command} {prompt}\n".encode("ascii"))
            with control.makefile("rb") as reply:
                if reply.readline(64).strip() != b"SPAWN1 QUEUED":
                    raise RuntimeError("That action is unavailable at the current printer step")

    def cancel(self):
        sock = self.socket
        if sock is not None:
            try:
                with socket.create_connection(self.address, timeout=1.5) as control:
                    control.sendall(f"SPAWN1 CANCEL {self.cancel_key}\n".encode("ascii"))
                    with control.makefile("rb") as reply:
                        if reply.readline(80).strip() == b"SPAWN1 BUSY":
                            raise RuntimeError("Finish the printer prompt before cancelling")
            except OSError:
                pass
        self.cancel_event.set()
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _cancelled(self):
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _line(self, timeout):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            if self._cancelled():
                raise InterruptedError("Live print cancelled")
            index = self.response.find(b"\n")
            if index >= 0:
                line = bytes(self.response[:index]).strip()
                del self.response[:index + 1]
                if not line.startswith(b"SPAWN1 "):
                    if self.cancel_key:
                        self._event_line(line)
                        if self.interactive and line.startswith((b"SPAWN_JOB ", b"SPAWN_MARLIN echo:busy:")):
                            until = max(until, time.monotonic() + 45)
                    continue  # Out-of-band events and ordinary ESP3D welcome text.
                line = line[7:].decode("ascii", errors="replace")
                if line.startswith("ERROR "):
                    raise IOError(line[6:])
                return line
            try:
                data = self.socket.recv(512)
            except socket.timeout:
                continue
            if not data:
                raise IOError("ESP32 closed its socket before confirming completion")
            self.response.extend(data)
            if len(self.response) > 4096:
                raise IOError("ESP32 returned an oversized transfer response")
        raise TimeoutError("Timed out waiting for the ESP32 transfer response")

    def _progress(self, sent, total, elapsed, ratio, detail):
        speed = sent / max(elapsed, 0.001) / 1024
        eta = max(0, round((total - sent) * elapsed / sent))
        minutes, seconds = divmod(eta, 60)
        speed_text = f"{speed:.2f}KiB/s"
        if ratio is not None:
            speed_text += f" [{speed * ratio:.2f}KiB/s decoded]"
        self.logger.info(f"PROGRESS: {100 * sent / total:.2f}% {speed_text} {detail} ETA {minutes}:{seconds:02d}")

    def run(self, path, remote_name=None):
        live = remote_name is None
        with tempfile.TemporaryFile() as spool:
            positions = {}
            raw = (_encode_live(path, spool, self._cancelled, positions.__setitem__ if self.on_position else None)
                   if live else _deflate_file(path, spool))
            packed = spool.tell()
            if not 0 < raw < 2**32 or not 0 < packed < 2**32:
                raise ValueError("Source G-code is empty or exceeds the transfer size limit")
            spool.seek(0)
            if self._cancelled():
                raise InterruptedError("Live print cancelled")
            mode = f"LIVE {raw} {self.cancel_key}" if live else f"SD {remote_name} {packed} {raw}"
            self.logger.info(f"ESP32 {'live stream' if live else 'SD upload'}: {raw:,} bytes → {packed:,} bytes using DEFLATE")
            with socket.create_connection(self.address, timeout=5) as sock:
                self.socket = sock
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    sock.settimeout(1)
                    sock.sendall(f"\0SPAWN1 {mode} {self.timeout_ms}\n".encode("ascii"))
                    self._exchange(spool, packed, raw, live, positions)
                finally:
                    with self.climate_lock:
                        self.socket = None
                        self.climate_supported = False
                        self.telemetry_supported = False
                        self.job_controls_supported = self.interactive = False
                        if self.climate_pending:
                            self.climate_pending.completed.set()

    def _exchange(self, spool, packed, raw, live, positions):
        ready = "READY 8192" if live else "READY 1024"
        if self._line(45) != ready:
            raise IOError("ESP32 did not negotiate the expected transfer mode")
        total = raw if live else packed
        pending = []
        queued = 0
        report = 0
        started = time.monotonic()
        while queued < total or pending:
            while queued < total and len(pending) < _WINDOW:
                if self._cancelled():
                    raise InterruptedError("Live print cancelled")
                if live:
                    header = spool.read(4)
                    size, count = struct.unpack("<HH", header)
                    block = header + spool.read(size)
                else:
                    block = spool.read(_SD_STEP)
                    count = len(block)
                self.socket.settimeout(1800 if live else 35)
                self.socket.sendall(block)
                self.socket.settimeout(1)
                queued += count
                pending.append(queued)
            response = self._line(1800 if live else 45).split()
            if len(response) != (4 if live else 3) or response[0] != "PROGRESS":
                raise IOError("ESP32 did not confirm the buffered data")
            sent = int(response[1])
            if sent != pending.pop(0):
                raise IOError("ESP32 reported an unexpected transfer byte count")
            if live and self.on_position:
                self.on_position(positions[sent], int(response[2]), int(response[3]))
            if sent == total or sent - report >= max(total // 100, _SD_STEP):
                detail = (f"Wi-Fi waits ≥100ms: {response[2]} ({response[3]}ms)"
                          if live else f"UART retries: {response[2]}")
                self._progress(sent, total, time.monotonic() - started, None if live else raw / packed, detail)
                report = sent
        if self._line(900 if live else 45) != "DONE":
            raise IOError("ESP32 did not confirm completion")
