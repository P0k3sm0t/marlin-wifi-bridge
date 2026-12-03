from collections import deque
from contextlib import contextmanager
from pathlib import Path
from secrets import token_hex
from threading import Event, RLock, Thread
from time import monotonic, sleep, time
from urllib.parse import urlsplit
from socket import create_connection, timeout as SocketTimeout
import re

from .bridge import EspTransfer, is_gcode, sd_name
from .bridge_settings import BridgeResponseError, card_filename
from .gcode import FileIndex, bed_mesh, bilinear_points, eeprom_updates, eeprom_values, mesh_edit_values, millimeter_report, reported_part_fan, reported_position, temperatures


SD_PROGRESS = re.compile(r"SD printing byte (\d+)/(\d+)")
SD_REMAINING = re.compile(r"^(?:echo:\s*)?M73\b.*?\bTime left:\s*(\d+)m;")
MARLIN_ACTIVITY = re.compile(r"^(?:echo:\s*)?busy:\s*(.+)")
MARLIN_ACTIVITY_TEXT = {"processing": "Processing a command", "paused for user": "Waiting for user",
                        "paused for input": "Waiting for printer input"}
TEMPERATURE_ACK = re.compile(r"^ok\s+(?:T\d*|B):")
SERIAL_ERRORS = ("Error:", "echo:Unknown command")
Z_ALIGNMENT_ACCURACY_MM = 0.02
MIN_EXTRUSION_TEMPERATURE = 170
CLIMATE_CONTROLS = {"H": (104, 260), "B": (140, 110), "F": (106, 100)}
ESP_CARD_PHASES = {"checking": "preparing", "printing": "running", "copying": "running",
                   "verifying": "running", "cancelling": "cancelling",
                   "finished": "finished", "failed": "failed", "cancelled": "cancelled"}


class PrinterBusy(RuntimeError):
    pass


class SdPrompt:
    def __init__(self, kind):
        self.kind = kind
        self.clear()

    def clear(self):
        self.buttons = []
        self.prompt = None
        self.reply = None

    def read(self, line):
        if line == "//action:prompt_end" or line.startswith("//action:prompt_begin "):
            self.clear()
        elif line.startswith("//action:prompt_button "):
            self.buttons.append(line.removeprefix("//action:prompt_button "))
        elif line == "//action:prompt_show":
            self.prompt = next((
                (token_hex(8), index, "H" if button == "Reheat" else "U" if index else "C")
                for index, button in enumerate(self.buttons[:2])
                if button in {"Continue", "Resume", "Reheat"}
            ), None)

    def status(self):
        step = self.prompt
        return dict(kind=self.kind, stage="waiting" if step else "working",
                    prompt=step[0] if step else None,
                    step=step[2] if step else "T" if "DisableRunout" in self.buttons else "-")

    def confirm(self, identity):
        if not self.prompt or identity != self.prompt[0]:
            raise PrinterBusy("Wait for the printer's next prompt")
        self.reply = f"M876 S{self.prompt[1]}"
        self.prompt = None

    def take_reply(self):
        result = self.reply
        self.reply = None
        return result


def _command_report(command, lines):
    if command == "M20":
        return ("Begin file list" in lines and "End file list" in lines) or any(
            line.casefold() in ("no media", "echo:no media", "echo: no media") for line in lines
        )
    if command == "M27":
        return any(line == "Not SD printing" or SD_PROGRESS.search(line) for line in lines)
    if command == "M27 C":
        return any(line.startswith("Current file:") for line in lines)
    if command == "M115":
        return any("FIRMWARE_NAME:" in line for line in lines)
    if command == "M114 R":
        return any(reported_position(line) is not None for line in lines)
    return True


class Console:
    def __init__(self, address, record):
        self.address, self.record = address, record
        self.sock = None
        self.buffer = bytearray()
        self.lock = RLock()

    def connect(self):
        with self.lock:
            if self.sock is not None:
                return
            self.sock = create_connection(self.address, timeout=4)
            self.sock.settimeout(0.35)
            self.buffer.clear()
            try:
                reply = self.command("M115", 8)
                if not any("FIRMWARE_NAME:Marlin" in line for line in reply):
                    raise RuntimeError("The ESP32 did not return Marlin firmware information")
            except Exception:
                self.close()
                raise

    def close(self):
        with self.lock:
            if self.sock is not None:
                self.sock.close()
                self.sock = None
            self.buffer.clear()

    def command(self, text, timeout=15, *, interaction=None):
        if not text.strip() or "\r" in text or "\n" in text or len(text) > 480:
            raise ValueError("Enter one G-code line at a time")
        contents = text.encode("ascii")
        command = " ".join(text.upper().split())
        reading_temperature = command == "M105" or command.startswith("M105 ")
        if command.startswith("M20 "):
            command = "M20"
        with self.lock:
            if self.sock is None:
                raise PrinterBusy("Connect to the ESP32 first")
            try:
                self.record("send", text)
                self.sock.sendall(contents + b"\n")
                lines = deque(maxlen=300) if interaction else []
                until = monotonic() + timeout
                while monotonic() < until:
                    index = self.buffer.find(b"\n")
                    if index >= 0:
                        line = self.buffer[:index].decode("ascii", errors="replace").strip()
                        del self.buffer[:index + 1]
                        if not line:
                            continue
                        lines.append(line)
                        self.record("receive", line)
                        if interaction:
                            interaction.receive(line)
                            if MARLIN_ACTIVITY.match(line) or line.startswith("//action:prompt_"):
                                until = monotonic() + timeout
                        if line == "ok" or line.startswith("ok "):
                            if TEMPERATURE_ACK.match(line):
                                if reading_temperature:
                                    return lines
                                continue
                            error = next((value for value in lines if value.startswith(SERIAL_ERRORS)), None)
                            if error:
                                raise ValueError(error)
                            # The bridge may still have the previous command's acknowledgement.
                            if not reading_temperature and _command_report(command, lines):
                                return lines
                        continue
                    if interaction and (response := interaction.reply()):
                        self.record("send", response)
                        self.sock.sendall(response.encode("ascii") + b"\n")
                    try:
                        data = self.sock.recv(8192)
                    except SocketTimeout:
                        continue
                    if not data:
                        raise ConnectionError("ESP32 console closed its connection")
                    self.buffer.extend(data)
                    if len(self.buffer) > 65536:
                        raise ConnectionError("ESP32 returned an invalid terminal response")
                raise TimeoutError(f"Marlin did not acknowledge {text}")
            except (UnicodeError, OSError):
                self.close()
                raise


class PrinterHost:
    def __init__(self, bridge_url, minimum_job_timeout=5000, connection_preference=None):
        address = urlsplit(bridge_url)
        if address.scheme != "socket" or not address.hostname or not address.port:
            raise ValueError("The printer address must be socket://HOST:PORT")
        self.bridge_url, self.ack_timeout = bridge_url, minimum_job_timeout
        self.terminal = deque(maxlen=450)
        self.lock = RLock()
        self.console = Console((address.hostname, address.port), self.record)
        self.connection_preference = connection_preference
        self.reconnect = connection_preference is not None and connection_preference.is_file()
        self.job = None
        self.operation = None
        self.on_sd_uploaded = None
        self.esp_storage = None
        self.transfer = None
        self.cancel_event = None
        self.sd_prompt = None
        self.readings = {}
        self.read_at = None
        self.position = None
        self.fan = None
        self.fan_source = None
        self.message = None
        self.worker = None
        self.stopped = Event()
        Thread(target=self._poll, daemon=True).start()

    def record(self, direction, line):
        self.terminal.append({"at": time(), "direction": direction, "line": str(line)})
        if direction != "receive":
            return
        if values := temperatures(line):
            self.readings = {**self.readings, **values}
            self.read_at = time()
        if (fan := reported_part_fan(line)) is not None:
            self.fan = fan
            self.fan_source = "marlin"
        if (position := reported_position(line)) is not None:
            self.position = (monotonic(), position)
        if self.job and self.job["mode"] == "sd_print" and self._active():
            if "Done printing file" in line:
                self.job["file_done"] = True
            if progress := SD_PROGRESS.search(line):
                self.job.update(offset=int(progress[1]), size=int(progress[2]))
            if remaining := SD_REMAINING.search(line):
                self.job["_marlin_remaining"] = (60 * int(remaining[1]), monotonic())

    def info(self, line):
        self.record("host", line)
        if self.job is None or self.job["mode"] != "sd":
            return
        if progress := re.match(r"PROGRESS: ([\d.]+)% (\S+).* ETA (\d+):(\d+)$", line):
            with self.lock:
                self.job.update(phase="running", offset=round(self.job["size"] * float(progress[1]) / 100),
                                transfer_rate=progress[2], time_left=int(progress[3]) * 60 + int(progress[4]))

    def _active(self):
        return self.job is not None and self.job["phase"] in ("preparing", "running", "cancelling", "reconnecting")

    def _idle(self):
        if self._active():
            raise PrinterBusy("A job owns the ESP32 connection")
        if self.operation:
            raise PrinterBusy(f"Wait for {self.operation} to finish")
        if self.console.sock is None:
            raise PrinterBusy("Connect to the ESP32 first")
        if not any("Not SD printing" in line for line in self.console.command("M27")):
            raise PrinterBusy("Marlin has an active SD job")

    @contextmanager
    def _maintenance(self, name):
        with self.lock:
            self._idle()
            self.operation = name
        try:
            yield
        finally:
            with self.lock:
                self.operation = None

    def connect(self):
        with self.lock:
            if self._active():
                raise PrinterBusy("A job owns the ESP32 connection")
            if self.operation:
                raise PrinterBusy(f"Wait for {self.operation} to finish")
            self.console.connect()
            self.console.command("M105")
            if self.connection_preference is not None:
                self.connection_preference.touch()
            self.reconnect = True
            self.message = None

    def disconnect(self):
        with self.lock:
            if self._active():
                raise PrinterBusy("Finish or cancel the current job before disconnecting")
            if self.operation:
                raise PrinterBusy(f"Wait for {self.operation} to finish")
            if self.connection_preference is not None:
                self.connection_preference.unlink(missing_ok=True)
            self.reconnect = False
            self.console.close()
            self.position = None
            self.fan = self.fan_source = None

    def state(self):
        with self.lock:
            job = dict(self.job) if self.job is not None else None
            if job is not None:
                job["elapsed"] = round(monotonic() - job.pop("started")) if self._active() else job.get("elapsed", 0)
                job.pop("_print_progress_sample", None)
                marlin_remaining = job.pop("_marlin_remaining", None)
                if job["mode"] in ("sd_print", "esp_card"):
                    if job["phase"] == "finished":
                        job.update(time_left=0, time_left_source=None)
                    elif job["phase"] != "running":
                        job.update(time_left=None, time_left_source=None)
                    elif marlin_remaining:
                        seconds, measured = marlin_remaining
                        remaining = seconds - round(monotonic() - measured)
                        if remaining > 0 and monotonic() - measured < 120:
                            job.update(time_left=remaining, time_left_source="marlin")
                if job["mode"] == "sd_print":
                    job["print_controls"] = job["phase"] == "running" and self.console.sock is not None
                    job["climate_available"] = job["print_controls"] and self.sd_prompt is None
                    if self.sd_prompt:
                        job["interaction"] = self.sd_prompt.status()
                elif job["mode"] == "esp_card":
                    job["climate_available"] = (job["phase"] == "running" and
                                                not job.get("interaction") and job.get("climate_available") is True)
                    job["climate_fresh"] = time() - job.pop("climate_time", 0) < 10
                elif job["mode"] == "live":
                    job["climate_available"] = (job["phase"] in ("preparing", "running") and
                                                self.transfer is not None and self.transfer.climate_supported)
                    job["climate_fresh"] = time() - job.get("climate_time", 0) < 10
                    job["telemetry_available"] = self.transfer is not None and self.transfer.telemetry_supported
                    job["print_controls"] = (job["phase"] in ("preparing", "running") and
                                             self.transfer is not None and self.transfer.job_controls_supported)
                    if job.get("interaction"):
                        job["climate_available"] = False
                    activity = job.pop("_marlin_activity", None)
                    if activity and job["telemetry_available"] and monotonic() - activity[0] < 8:
                        job["marlin_activity"] = activity[1]
            sd_print = job is not None and job["mode"] == "sd_print" and self._active()
            fan = None if sd_print and self.fan_source is None else self.fan
            connected = self.console.sock is not None
            position = self.position
            position_available = connected or (job is not None and job.get("telemetry_available"))
            visible_position = position[1] if position_available and position and monotonic() - position[0] < 12 else None
            return {"connected": connected, "bridge": self.bridge_url, "job": job, "position": visible_position,
                    "temperatures": dict(self.readings), "temperature_time": self.read_at,
                    "fan": fan, "fan_source": self.fan_source if fan is not None else None,
                    "message": self.message, "active": self._active(), "operation": self.operation,
                    "z_alignment_target": Z_ALIGNMENT_ACCURACY_MM}

    def _poll(self):
        while not self.stopped.wait(3):
            with self.lock:
                if self.operation or self.sd_prompt or (self._active() and self.job["mode"] != "sd_print") or (self.console.sock is None and not self.reconnect):
                    continue
                try:
                    if self.console.sock is None:
                        self.fan = self.fan_source = None
                        self.position = None
                        self.console.connect()
                    self.console.command("M105", 9 if self._active() else 5)
                    self._poll_sd_print()
                    if self.position is None or monotonic() - self.position[0] >= 5:
                        self.console.command("M114 R", 5)
                    self.message = None
                except (OSError, RuntimeError, ValueError) as error:
                    self.message = str(error)

    def gcode(self, lines):
        with self.lock:
            self._idle()
            result = []
            for line in lines:
                reply = self.console.command(line, 250 if re.match(r"(?:G28|G29|G34|M109|M190)\b", line, re.I) else 20)
                result.extend(reply)
                if re.match(r"^\s*M10[67]\b", line, re.I):
                    command = line.split(";", 1)[0]
                    fan_index = re.search(r"\bP\s*(\d+)", command, re.I)
                    if (fan_index is None or fan_index[1] == "0") and all(reported_part_fan(item) is None for item in reply):
                        speed = re.search(r"\bS\s*(\d+)", command, re.I)
                        self.fan = 0 if re.match(r"^\s*M107\b", command, re.I) else round(min(255, int(speed[1]) if speed else 255) * 100 / 255)
                        self.fan_source = None
            return result

    def _hotend_temperature(self):
        for line in self.console.command("M105"):
            if tool := temperatures(line).get("tool"):
                return tool
        raise ValueError("Marlin did not report the hotend temperature")

    def set_climate(self, kind, value):
        if not isinstance(kind, str) or kind not in CLIMATE_CONTROLS:
            raise ValueError("Choose the hotend, bed or part fan")
        command, limit = CLIMATE_CONTROLS[kind]
        if type(value) is not int or not 0 <= value <= limit:
            raise ValueError(f"Enter a whole number from 0 to {limit}")
        target = (value * 255 + 50) // 100 if kind == "F" else value
        with self.lock:
            if not self._active():
                self.gcode([f"M{command} S{target}"])
                return
            if self.job["mode"] == "sd_print" and self.job["phase"] == "running" and not self.operation:
                if self.sd_prompt:
                    raise PrinterBusy("Finish the printer prompt before changing heater or fan settings")
                reply = self.console.command(f"M{command} S{target}")
                if kind == "F" and all(reported_part_fan(item) is None for item in reply):
                    self.fan, self.fan_source = value, "acknowledged"
                return
            if (self.job["mode"] == "esp_card" and self.job["phase"] == "running"
                    and self.job.get("climate_available") and not self.job.get("interaction")):
                card_name = self.job["card_name"]
            elif (self.job["mode"] == "live" and self.job["phase"] in ("preparing", "running") and
                    self.transfer is not None and self.transfer.climate_supported):
                card_name = None
                transfer = self.transfer
            else:
                raise PrinterBusy("Live heater and fan controls are unavailable for this job")
        if card_name is not None:
            self.esp_storage.set_card_climate(card_name, kind, value)
        else:
            transfer.set_climate(kind, value)

    def cooldown(self):
        with self.lock:
            if not self._active():
                self.gcode(["M104 S0", "M140 S0", "M107"])
                return
        for kind in CLIMATE_CONTROLS:
            self.set_climate(kind, 0)

    def _receive_live_climate(self, kind, value):
        with self.lock:
            if kind == "fan":
                if self.job.get("fan_live_source") != "marlin":
                    self.job["fan_live"] = value
                return
            try:
                measurements = temperatures(value)
            except ValueError:
                return
            if "tool" in measurements and "bed" in measurements:
                self.readings = {**self.readings, **measurements}
                self.read_at = time()
                self.job["climate_time"] = self.read_at

    def _receive_live_report(self, line):
        with self.lock:
            self.record("receive", line)
            if (fan := reported_part_fan(line)) is not None:
                self.job.update(fan_live=fan, fan_live_source="marlin")
            elif activity := MARLIN_ACTIVITY.fullmatch(line):
                reason = activity[1]
                self.job["_marlin_activity"] = (monotonic(), MARLIN_ACTIVITY_TEXT.get(reason, reason.capitalize()))
            elif line.startswith(SERIAL_ERRORS):
                self.job["_marlin_activity"] = (monotonic(), line.removeprefix("echo:").strip())

    def _receive_live_control(self, interaction):
        with self.lock:
            self.job["interaction"] = interaction

    def _receive_card_report(self, report):
        self.job.update(print_controls=report.get("controls") is True, interaction=report.get("interaction"),
                        climate_available=report.get("climate") is True, telemetry_available=report.get("telemetry") is True)
        reply, age = report.get("temperature"), report.get("temperature_age_ms")
        if isinstance(reply, str) and type(age) is int and 0 <= age < 10000:
            try:
                measurements = temperatures(reply)
            except ValueError:
                measurements = {}
            if {"tool", "bed"} <= measurements.keys():
                self.readings.update(measurements)
                self.read_at = time() - age / 1000
                self.job["climate_time"] = self.read_at
        reply, age = report.get("position"), report.get("position_age_ms")
        if isinstance(reply, str) and type(age) is int and 0 <= age < 12000:
            if position := reported_position(reply):
                self.position = (monotonic() - age / 1000, position)
        fan = report.get("fan")
        if type(fan) is int and 0 <= fan <= 100:
            self.fan = fan
            self.fan_source = "marlin" if report.get("fan_reported") is True else "acknowledged"

    def print_control(self, action, prompt=None):
        if action not in ("pause", "color", "start"):
            raise ValueError("Choose Pause, Color Change, or Start")
        if action == "start" and type(prompt) not in (int, str):
            raise ValueError("Choose Start at an active printer prompt")
        with self.lock:
            if not self._active() or self.job["phase"] not in {"preparing", "running"}:
                raise PrinterBusy("Start a print first")
            if self.job["mode"] == "sd_print" and self.console.sock is not None:
                if action == "start" and self.sd_prompt:
                    self.sd_prompt.confirm(prompt)
                    return
                if self.sd_prompt or action == "start":
                    raise PrinterBusy("Wait for the printer's next prompt")
                if not any(SD_PROGRESS.search(line) for line in self.console.command("M27", 5)):
                    raise PrinterBusy("Marlin no longer has an active printer SD job")
                self.job.pop("control_error", None)
                self.sd_prompt = SdPrompt(action)
                self.worker = Thread(target=self._sd_print_interaction, args=(self.sd_prompt,), daemon=True)
                self.worker.start()
                return
            interaction = self.job.get("interaction")
            if action == "start" and (not interaction or interaction["stage"] != "waiting" or prompt != interaction["prompt"]):
                raise PrinterBusy("Wait for the printer's next prompt")
            if action != "start" and interaction:
                raise PrinterBusy("Finish the current printer prompt first")
            if self.job["mode"] == "esp_card" and self.job.get("print_controls"):
                report = self.esp_storage.card_action(action, self.job["card_name"],
                                                    prompt=prompt if action == "start" else None)
                self._receive_card_report(report)
                return
            if self.job["mode"] != "live" or not self.transfer or not self.transfer.job_controls_supported:
                raise PrinterBusy("Print controls are unavailable for this job")
            transfer = self.transfer
        transfer.print_control(action, prompt if action == "start" else 0)

    def _sd_print_interaction(self, prompt):
        host = self

        class InteractionIO:
            def receive(self, line):
                with host.lock:
                    prompt.read(line)

            def reply(self):
                with host.lock:
                    if host.stopped.is_set():
                        raise InterruptedError("Marlin WiFi Bridge stopped during a printer prompt")
                    return prompt.take_reply()

        try:
            self.console.command("M25 P1" if prompt.kind == "pause" else "M600", 30, interaction=InteractionIO())
        except (OSError, ValueError, RuntimeError) as error:
            self.record("host", str(error))
            with self.lock:
                self.job["control_error"] = str(error)
        finally:
            with self.lock:
                self.sd_prompt = None
                self.job.pop("_print_progress_sample", None)

    def extrude(self, distance):
        with self.lock:
            self._idle()
            if self._hotend_temperature()["actual"] < MIN_EXTRUSION_TEMPERATURE:
                raise ValueError("Heat the hotend to at least 170 °C before moving filament")
            self.console.command("M400")
            for line in self.console.command("M114"):
                position = re.match(r"^X:.*?\bE:\s*(-?\d+(?:\.\d+)?)", line)
                if position:
                    break
            else:
                raise ValueError("Marlin did not report an extruder position")
            # E0 makes the same G1 work in both extrusion modes. Restore the logical E coordinate afterward.
            self.console.command("G92 E0")
            try:
                self.console.command(f"G1 E{distance} F120")
            finally:
                if self.console.sock is not None:
                    self.console.command("M400")
                    self.console.command(f"G92 E{position[1]}")

    def move_filament(self, action, distance):
        if action not in ("load", "unload"):
            raise ValueError("Choose Load or Unload")
        if distance is not None and (type(distance) not in (int, float) or not 0.1 <= distance <= 1500):
            raise ValueError("Enter a filament distance between 0.1 and 1500 mm")
        with self._maintenance(f"filament {action}"):
            tool = self._hotend_temperature()
            if min(tool["actual"], tool["target"]) < MIN_EXTRUSION_TEMPERATURE or abs(tool["target"] - tool["actual"]) >= 3:
                raise ValueError("Set the hotend to your filament’s loading temperature (at least 170 °C) and wait for it to stabilize")
            command, parameter = ("M701", "L") if action == "load" else ("M702", "U")
            if distance is not None:
                if not millimeter_report(self.console.command("M503")):
                    raise ValueError("Set Marlin to millimeters with G21 before entering a filament distance")
                command += f" {parameter}{distance:.2f}".rstrip("0").rstrip(".")
            lines = self.console.command(f"{command} T0 Z0", 360)
            if any("Hotend too cold" in line for line in lines):
                raise ValueError("Marlin reported that the hotend was too cold")
            self.console.command("M400")

    def align_z(self):
        with self._maintenance("Z alignment"):
            lines = self.console.command(f"G34 T{Z_ALIGNMENT_ACCURACY_MM}", 250)
            if any("G34 aborted" in line or "Probing Failed" in line for line in lines):
                raise ValueError("Marlin aborted Z alignment. Check the terminal for the probe response.")
            for line in lines:
                if match := re.fullmatch(r"(?:echo:\s*)?Accuracy:\s*(\d+(?:\.\d+)?)", line):
                    return {"measured": float(match[1]), "target_reached": any("Target accuracy achieved" in entry for entry in lines)}
            raise ValueError("Marlin did not report the Z alignment result. Check the terminal.")

    def babystep(self, distance):
        with self.lock:
            if self.operation:
                raise PrinterBusy(f"Wait for {self.operation} to finish")
            if self.sd_prompt:
                raise PrinterBusy("Finish the printer prompt before babystepping")
            if self._active() and self.job["mode"] != "sd_print":
                raise PrinterBusy("Use the printer screen to babystep while the ESP32 owns this transfer")
            self.console.command(f"M290 Z{distance:.3f} P0")

    def eeprom(self, update=None):
        with self.lock:
            values = eeprom_values(self.gcode(["M503"]))
            if update is None:
                return values
            commands = eeprom_updates(update, values)
            if commands:
                return eeprom_values(self.gcode(commands + ["M503"]))
            return values

    def _mesh_report(self):
        report = self.console.command("M503")
        if not millimeter_report(report):
            raise ValueError("The mesh editor uses millimeters. Set Marlin to metric units with G21 and read again.")
        return bilinear_points(report)

    def mesh(self, probe=False):
        with self.lock:
            if probe:
                self.gcode(["G28", "G29"])
            else:
                self._idle()
            points = self._mesh_report()
            if points is not None:
                return {"mesh": points, "editable": True}
            return {"mesh": bed_mesh(self.console.command("M420 V")), "editable": False}

    def edit_mesh(self, expected, proposed=None, *, save=False):
        with self.lock:
            self._idle()
            current = self._mesh_report()
            if current is None:
                raise ValueError("Read a valid bilinear mesh before making changes")
            if mesh_edit_values(expected, current) != current:
                raise PrinterBusy("The printer mesh changed. Read it again before applying or saving edits.")
            if save:
                if not any("Settings Stored" in line for line in self.console.command("M500", 25)):
                    raise ValueError("Marlin did not confirm saving the mesh to EEPROM")
                return {"mesh": current, "editable": True}

            target = mesh_edit_values(proposed, current)
            changes = [(x, y) for y, row in enumerate(target) for x, value in enumerate(row)
                       if value != current[y][x]]
            attempted = []
            try:
                for x, y in changes:
                    attempted.append((x, y))
                    self.console.command(f"M421 I{x} J{y} Z{target[y][x]:.5f}")
                if changes and self._mesh_report() != target:
                    raise ValueError("Marlin did not return the requested mesh values")
            except (OSError, RuntimeError, ValueError) as error:
                try:
                    self.console.connect()
                    self._idle()
                    for x, y in attempted:
                        self.console.command(f"M421 I{x} J{y} Z{current[y][x]:.5f}")
                    if self._mesh_report() != current:
                        raise ValueError("Mesh rollback did not verify")
                except (OSError, RuntimeError, ValueError) as rollback_error:
                    raise PrinterBusy("Mesh update failed and the previous points could not be verified. Read the mesh before saving.") from rollback_error
                raise ValueError(f"Mesh update failed. The previous points were restored. {error}") from error
            return {"mesh": target, "editable": True}

    def _sd_files(self):
        lines = self.console.command("M20")
        if any("no media" in line.lower() for line in lines):
            self.console.command("M21")
            lines = self.console.command("M20")
        if "Begin file list" not in lines or "End file list" not in lines:
            raise ValueError("Marlin could not list the printer SD card")
        files = []
        active = False
        for line in lines:
            if line == "Begin file list":
                active = True
            elif line == "End file list":
                break
            elif active:
                name, sep, size = line.rpartition(" ")
                files.append({"name": name if sep and size.isdigit() else line,
                              "size": int(size) if sep and size.isdigit() else None})
        return files

    def sd_files(self):
        with self.lock:
            self._idle()
            return self._sd_files()

    def _find_sd_file(self, path):
        if not isinstance(path, str) or not re.fullmatch(r"/?(?:[A-Za-z0-9_!#$%&'()@^~+.,={}-]+/)*[A-Za-z0-9_!#$%&'()@^~+.,={}-]+", path):
            raise ValueError("Choose a file listed on the printer SD card")
        path = path.strip("/")
        if any(part in (".", "..") for part in path.split("/")) or not is_gcode(path):
            raise ValueError("Choose a G-code file on the printer SD card")
        for file in self._sd_files():
            if file["name"].strip("/").upper() == path.upper():
                return file
        raise FileNotFoundError("That file is no longer on the printer SD card")

    def start_sd_print(self, path):
        with self.lock:
            self._idle()
            self._start_sd_print(path)

    def _start_sd_print(self, path, job_id=None):
        file = self._find_sd_file(path)
        actual = file["name"].strip("/")
        if not any("File selected" in line for line in self.console.command(f"M23 /{actual}")):
            raise ValueError("Marlin could not select that SD file")
        previous = self.job
        self.job = dict(id=job_id or token_hex(8), name=actual, mode="sd_print", phase="running",
                        size=file["size"] or 0, offset=0, started=monotonic(), error=None)
        try:
            self.console.command("M24")
        except (OSError, RuntimeError, ValueError):
            self.job = previous
            raise

    def delete_sd_file(self, path):
        with self.lock:
            self._idle()
            actual = self._find_sd_file(path)["name"].strip("/")
            if not any("File deleted:" in line for line in self.console.command(f"M30 /{actual}")):
                raise ValueError("Marlin did not confirm deleting the SD file")
            return actual

    def _poll_sd_print(self):
        lines = self.console.command("M27", 5)
        progress = next((match for line in reversed(lines) if (match := SD_PROGRESS.search(line))), None)
        tracked = self._active() and self.job["mode"] == "sd_print"
        if progress:
            offset, size = map(int, progress.groups())
            if not tracked:
                name = next((line.split("Current file:", 1)[1].strip() for line in self.console.command("M27 C", 5)
                             if "Current file:" in line), "") or "Printer SD job"
                self.job = dict(id=token_hex(8), name=name, mode="sd_print", phase="running", started=monotonic(), error=None)
            self._observe_print_progress(offset, size)
        elif tracked and any("Not SD printing" in line for line in lines):
            job = self.job
            phase = "cancelled" if job["phase"] == "cancelling" else "stopped"
            if phase != "cancelled" and (job.get("file_done") or (job["size"] > 0 and job["offset"] >= job["size"])):
                phase = "finished"
                job["offset"] = job["size"]
            job.update(phase=phase, elapsed=round(monotonic() - job["started"]))

    def _observe_print_progress(self, offset, size):
        job = self.job
        job.update(offset=offset, size=size)
        sampled = job.get("_print_progress_sample")
        now = monotonic()
        if sampled is None or size != sampled[1] or offset < sampled[3]:
            job["_print_progress_sample"] = (offset, size, now, offset)
            job.update(time_left=None, time_left_source=None)
            if sampled is not None:
                job.pop("_marlin_remaining", None)
            return
        first, _, started, previous = sampled
        if offset == previous:
            return
        job["_print_progress_sample"] = (first, size, started, offset)
        if now - started >= 15 and size > offset > first:
            seconds = round((size - offset) * (now - started) / (offset - first))
            job.update(time_left=max(1, seconds), time_left_source="progress")
        elif offset >= size:
            job.update(time_left=None, time_left_source=None)

    def start(self, path, mode):
        path = Path(path)
        if mode not in ("live", "sd") or not is_gcode(path.name) or not path.stat().st_size:
            raise ValueError("Choose a nonempty G-code file")
        with self.lock:
            self._idle()
            self._start_file_transfer(path, mode)

    def _start_file_transfer(self, path, mode, *, print_after_upload=False):
        target = sd_name(path.name, (file["name"] for file in self._sd_files())) if mode == "sd" else None
        self.job = dict(id=token_hex(8), name=path.name, mode=mode, phase="preparing", size=path.stat().st_size,
                        offset=0, started=monotonic(), wifi_waits=0, wifi_wait_ms=0, error=None, sd_name=target)
        self.cancel_event = Event() if mode == "live" else None
        self.message = None
        self.worker = Thread(target=self._send_file, args=(path, mode, target, print_after_upload), daemon=True)
        self.worker.start()

    def start_uploaded_print(self, path):
        with self.lock:
            self._idle()
            if self.esp_storage is not None and self.esp_storage.check_card():
                self._start_esp_job("print", card_filename(path), path.stat().st_size, path)
            else:
                self._start_file_transfer(path, "sd", print_after_upload=True)

    def start_esp_print(self, path):
        with self.lock:
            self._idle()
            self._start_esp_job("print", card_filename(path), path.stat().st_size, path)

    def upload_esp_file(self, path, filename=None):
        filename = filename if filename is not None else path.name
        size = path.stat().st_size
        if not is_gcode(filename) or not 0 < size <= 256 * 1024 ** 2:
            raise ValueError("Choose a nonempty G-code file up to 256 MiB")
        with self._maintenance("ESP32 card upload"):
            storage = self.esp_storage
            if storage is None or not storage.card_ready():
                raise PrinterBusy("The ESP32 card is unavailable")
            name = card_filename(filename, unique=False)
            try:
                storage.upload_card_file(path, name, size)
            except BridgeResponseError as error:
                if error.status == 409:
                    raise FileExistsError(str(error)) from error
                if error.status == 423:
                    raise PrinterBusy(str(error)) from error
                raise
        return {"name": name, "size": size}

    def esp_card_files(self):
        return self._available_esp_storage().card_files()

    def _available_esp_storage(self):
        if self.esp_storage is None or not self.esp_storage.card_ready():
            raise PrinterBusy("The ESP32 card is unavailable")
        return self.esp_storage

    def delete_esp_file(self, name):
        self._validate_esp_name(name)
        with self._maintenance("ESP32 card deletion"):
            self._available_esp_storage().delete_card_file(name)

    @contextmanager
    def read_esp_file(self, name, operation):
        self._validate_esp_name(name)
        with self._maintenance(operation):
            with self._available_esp_storage().open_card_file(name) as response:
                yield response

    @staticmethod
    def _validate_esp_name(name):
        if (not isinstance(name, str) or not is_gcode(name) or name.startswith((".", " "))
                or len(name.encode("utf-8")) > 120
                or any(ch in '"\\/?:<>|*' or ord(ch) < 32 or ord(ch) == 127 for ch in name)):
            raise ValueError("Choose a G-code file on the ESP32 card")

    def start_esp_stored(self, action, name):
        if action not in ("print", "copy") or not isinstance(name, str):
            raise ValueError("Choose a G-code file on the ESP32 card")
        with self.lock:
            self._idle()
            file = next((entry for entry in self.esp_card_files() if entry["name"] == name), None)
            if file is None:
                raise FileNotFoundError("That G-code file is no longer on the ESP32 card")
            self._start_esp_job(action, file["name"], file["size"])

    def _start_esp_job(self, action, name, size, path=None):
        if not 0 < size <= 256 * 1024 ** 2:
            raise ValueError("Choose a nonempty G-code file up to 256 MiB")
        if not self.esp_storage or not self.esp_storage.card_ready():
            raise PrinterBusy("The ESP32 card is unavailable")
        self.job = dict(id=token_hex(8), name=path.name if path else name,
                        mode="esp_copy" if action == "copy" else "esp_card", phase="preparing",
                        card_phase="uploading" if path else "starting", card_name=name, size=size, offset=0,
                        started=monotonic(), error=None)
        self.cancel_event = None
        self.message = None
        self.worker = Thread(target=self._send_card_file, args=(action, path, name, size), daemon=True)
        self.worker.start()

    def _send_card_file(self, action, path, name, size):
        storage = self.esp_storage

        def progress(offset):
            with self.lock:
                self.job["offset"] = offset

        try:
            if path is not None:
                storage.upload_card_file(path, name, size, progress)
            if self.stopped.is_set():
                return
            previous = storage.storage_job()
            if previous.get("phase") in {"checking", "printing", "copying", "verifying", "cancelling"}:
                raise PrinterBusy("The ESP32 is already running a card job")
            with self.lock:
                self.console.close()
                self.fan = self.fan_source = None
                self.position = None
                self.job.update(card_phase="starting", offset=0)
            confirming_until = None
            try:
                report = storage.card_action(action, name)
            except BridgeResponseError:
                raise
            except RuntimeError:
                # A lost HTTP response can leave a running job. Never submit it again automatically.
                report = None
                confirming_until = monotonic() + 10
            while not self.stopped.is_set():
                if report is not None:
                    if confirming_until is not None and report == previous:
                        if monotonic() >= confirming_until:
                            raise RuntimeError("The ESP32 did not confirm a new card job")
                        report = None
                if report is not None:
                    confirming_until = None
                    phase = ESP_CARD_PHASES.get(report.get("phase"))
                    if report.get("kind") != action or report.get("name") != name or phase is None:
                        raise RuntimeError("The ESP32 no longer reports this card job")
                    with self.lock:
                        if self.job["phase"] != "cancelling" or phase not in {"preparing", "running"}:
                            offset = report.get("offset", 0)
                            self.job.update(phase=phase, card_phase=report["phase"],
                                            offset=size if phase == "finished" else offset, error=report.get("error") or None)
                            if action == "copy":
                                self.job.update(sd_name=report.get("target") or None, retries=report.get("retries", 0))
                            elif phase == "running":
                                self._receive_card_report(report)
                                self._observe_print_progress(offset, size)
                            else:
                                self.job.update(print_controls=False, interaction=None,
                                                climate_available=False, telemetry_available=False)
                        self.message = None
                        if not self._active():
                            self.job["elapsed"] = round(monotonic() - self.job["started"])
                            return
                if self.stopped.wait(2):
                    return
                try:
                    report = storage.storage_job()
                except RuntimeError:
                    report = None
                    with self.lock:
                        self.message = "Waiting for ESP32 card status"
        except (OSError, ValueError, RuntimeError) as error:
            with self.lock:
                self.job.update(phase="failed", error=str(error),
                                elapsed=round(monotonic() - self.job["started"]))

    def _send_file(self, path, mode, target, print_after_upload):
        problem = None
        cancelled = False
        uploaded = False
        try:
            index = FileIndex(path) if mode == "live" else None
            with self.lock:
                self.console.close()
                self.fan_source = None
                self.position = None
            sleep(0.25)

            def on_position(offset, waits, wait_ms):
                with self.lock:
                    if self.job["phase"] != "cancelling":
                        self.job["phase"] = "running"
                    self.job.update(index.at(offset), offset=offset, wifi_waits=waits, wifi_wait_ms=wait_ms)

            transfer = EspTransfer(self.bridge_url, self.ack_timeout, self, self.cancel_event,
                                   on_position=on_position if mode == "live" else None,
                                   on_climate=self._receive_live_climate if mode == "live" else None,
                                   on_report=self._receive_live_report if mode == "live" else None,
                                   on_job_control=self._receive_live_control if mode == "live" else None)
            with self.lock:
                self.transfer = transfer
            transfer.run(path, target)
            uploaded = True
            if target and self.on_sd_uploaded is not None:
                try:
                    self.on_sd_uploaded(target, path)
                except OSError as error:
                    self.info(f"SD upload completed, but the server copy could not be indexed: {error}")
        except (OSError, ValueError, RuntimeError) as error:
            cancelled = self.cancel_event is not None and self.cancel_event.is_set()
            if not cancelled:
                problem = str(error)
                self.info(problem)
        finally:
            with self.lock:
                self.transfer = None
                self.job["phase"] = "reconnecting"
                self.job.pop("interaction", None)
                self.position = None
            sleep(0.3)
            reconnect_error = None
            try:
                self.console.connect()
                self.console.command("M105")
            except (OSError, ValueError, RuntimeError) as error:
                reconnect_error = f"Reconnect failed: {error}"
                self.message = reconnect_error
            self._complete_transfer(mode, target, print_after_upload and uploaded, problem, cancelled, reconnect_error)

    def _complete_transfer(self, mode, target, print_after_upload, problem, cancelled, reconnect_error):
        with self.lock:
            job = self.job
            if print_after_upload and not (cancelled or problem):
                try:
                    if reconnect_error:
                        raise RuntimeError(reconnect_error)
                    if self.stopped.is_set():
                        raise RuntimeError("Marlin WiFi Bridge stopped before starting the SD print")
                    if not any("Not SD printing" in line for line in self.console.command("M27")):
                        raise PrinterBusy("Marlin already has an active SD print")
                    self._start_sd_print(target, job_id=job["id"])
                except (OSError, ValueError, RuntimeError) as error:
                    problem = f"Uploaded to printer SD, but could not start printing: {error}"
                else:
                    return
            job.update(phase="cancelled" if cancelled else "failed" if problem else "finished",
                       elapsed=round(monotonic() - job["started"]), error=problem)
            if not (cancelled or problem):
                job["offset"] = job["size"]
            if mode == "live":
                self.fan = job.get("fan_live", job.get("fan")) if not (cancelled or problem) else None

    def cancel(self):
        with self.lock:
            if self._active() and self.job["mode"] in {"esp_card", "esp_copy"}:
                if self.job["card_phase"] not in {"checking", "printing", "copying"}:
                    raise PrinterBusy("The ESP32 card job is not ready to cancel")
                if (self.job.get("interaction") or {}).get("stage") in {"working", "waiting"}:
                    raise PrinterBusy("Finish the printer prompt before cancelling")
                kind = "copy" if self.job["mode"] == "esp_copy" else "print"
                self.esp_storage.card_action("cancel", self.job["card_name"], kind=kind)
                self.job.update(phase="cancelling", card_phase="cancelling")
                return
            if self._active() and self.job["mode"] == "sd_print":
                if self.sd_prompt:
                    raise PrinterBusy("Finish the printer prompt before cancelling")
                if self.job["phase"] != "running":
                    raise PrinterBusy("The SD print is already stopping")
                self.console.command("M524")
                self.job["phase"] = "cancelling"
                return
            if not self._active() or self.cancel_event is None or self.job["phase"] not in ("preparing", "running"):
                raise PrinterBusy("There is no buffered live print to cancel")
            if (self.job.get("interaction") or {}).get("stage") in {"working", "waiting"}:
                raise PrinterBusy("Finish the printer prompt before cancelling")
            previous_phase = self.job["phase"]
            self.job["phase"] = "cancelling"
            transfer = self.transfer
            if transfer is None:
                self.cancel_event.set()
                return
        try:
            transfer.cancel()
        except RuntimeError:
            with self.lock:
                if self.job["phase"] == "cancelling":
                    self.job["phase"] = previous_phase
            raise

    def shutdown(self):
        self.stopped.set()
        if self._active() and self.cancel_event is not None:
            try:
                self.cancel()
            except PrinterBusy:
                pass
        if self.worker is not None and self.worker.is_alive():
            self.worker.join(8)
        self.console.close()
