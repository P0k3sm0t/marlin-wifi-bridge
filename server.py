from argparse import ArgumentParser
from email import policy
from email.parser import BytesParser
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from hmac import compare_digest
from pathlib import Path, PurePosixPath
from secrets import token_urlsafe
from urllib.parse import quote, unquote, urlsplit
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import RLock
import json
import mimetypes
import os
import re

from spawnprint.bridge import is_gcode
from spawnprint.bridge_settings import BridgeHTTP, BridgeResponseError
from spawnprint.camera import BOUNDARY, CameraFeed
from spawnprint.camera_video import CameraVideo
from spawnprint.gcode import PRINT_TIME_WINDOW, file_print_time, part_fan_at, print_time_from_comments
from spawnprint.preferences import Preferences
from spawnprint.printer import PrinterBusy, PrinterHost
from spawnprint.timelapse import Timelapse


STATIC = Path(__file__).resolve().parent / "static"
MAX_UPLOAD = 256 * 1024 * 1024
STATIC_ROUTES = {"/", "/app.js", "/settings.js", "/style.css", "/camera.js", "/timelapse.js", "/viewer.html",
                 "/viewer.js", "/camera-player.js"}
CAMERA_STREAMS = {"/api/camera/stream", "/api/camera/stream/video"}


class Files:
    def __init__(self, root):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = RLock()
        self.sd_index = self.root.parent / "sd-copies.json"
        self.esp_index = self.root.parent / "esp-print-times.json"

    def path(self, name):
        if not isinstance(name, str) or not name or "\\" in name or ":" in name:
            raise ValueError("Invalid G-code path")
        parts = PurePosixPath(name).parts
        if any(part in ("..", "/") or part.startswith(".") or any(ord(c) < 32 for c in part) for part in parts):
            raise ValueError("Invalid G-code path")
        target = self.root.joinpath(*parts).resolve()
        if self.root not in target.parents or not is_gcode(target.name):
            raise ValueError("Choose a .gcode, .gco or .g file")
        return target

    def entry(self, file):
        stat = file.stat()
        path = file.relative_to(self.root).as_posix()
        return dict(name=file.name, path=path, origin="local", type="machinecode", size=stat.st_size,
                    estimated_print_time=file_print_time(file, stat.st_size, stat.st_mtime_ns),
                    date=int(stat.st_mtime), refs={"download": "/downloads/files/local/" + quote(path),
                                                    "resource": "/api/files/local/" + quote(path)})

    def list(self):
        return [self.entry(path) for path in sorted(self.root.rglob("*"))
                if path.is_file() and not path.is_symlink() and is_gcode(path.name)]

    def save(self, name, data, *, keep_both=False):
        file = self.path(name)
        if not data:
            raise ValueError("The upload is empty")
        with self.lock:
            if keep_both:
                original = file
                index = 2
                while file.exists():
                    file = original.with_name(f"{original.stem} ({index}){original.suffix}")
                    index += 1
            elif file.exists():
                raise FileExistsError("A file with that name already exists")
            file.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=file.parent, delete=False) as spool:
                staged = Path(spool.name)
                spool.write(data)
            try:
                os.replace(staged, file)
            finally:
                staged.unlink(missing_ok=True)
        return file

    def _read_index(self, file):
        try:
            records = json.loads(file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError as error:
            raise OSError(f"{file.name} is invalid") from error
        if not isinstance(records, dict):
            raise OSError(f"{file.name} is invalid")
        return records

    def _store_index(self, file, records):
        with NamedTemporaryFile(dir=file.parent, mode="w", encoding="utf-8", delete=False) as spool:
            staged = Path(spool.name)
            json.dump(records, spool)
        try:
            os.replace(staged, file)
        finally:
            staged.unlink(missing_ok=True)

    def remember_sd(self, target, source):
        with self.lock:
            records = self._read_index(self.sd_index)
            source_info = source.stat()
            records[target.upper()] = {"path": source.relative_to(self.root).as_posix(),
                                       "size": source_info.st_size, "updated": source_info.st_mtime_ns}
            self._store_index(self.sd_index, records)

    def forget_sd(self, target):
        with self.lock:
            records = self._read_index(self.sd_index)
            if records.pop(target.upper(), None):
                self._store_index(self.sd_index, records)

    def _sd_source(self, records, name, size):
        record = records.get(name.strip("/").upper())
        if not isinstance(record, dict) or size != record.get("size"):
            return None
        try:
            source = self.path(record.get("path"))
            info = source.stat()
        except (OSError, ValueError):
            return None
        if info.st_size == size and info.st_mtime_ns == record.get("updated"):
            return source, info.st_mtime_ns
        return None

    def sd_fan(self, job):
        try:
            with self.lock:
                source = self._sd_source(self._read_index(self.sd_index), job["name"], job["size"])
            if source is not None:
                path, updated = source
                return part_fan_at(path, job["offset"], job["size"], updated)
        except OSError:
            pass
        return None

    def add_sd_downloads(self, files):
        with self.lock:
            try:
                records = self._read_index(self.sd_index)
            except OSError:
                return files
            for card_file in files:
                if source := self._sd_source(records, card_file["name"], card_file["size"]):
                    path, updated = source
                    card_file["download"] = "/downloads/files/local/" + quote(path.relative_to(self.root).as_posix())
                    card_file["estimated_print_time"] = file_print_time(path, card_file["size"], updated)
        return files

    def remember_esp_time(self, name, size, seconds):
        with self.lock:
            records = self._read_index(self.esp_index)
            records[name.casefold()] = {"size": size, "seconds": seconds}
            self._store_index(self.esp_index, records)

    def forget_esp_time(self, name):
        with self.lock:
            records = self._read_index(self.esp_index)
            if records.pop(name.casefold(), None) is not None:
                self._store_index(self.esp_index, records)

    def add_esp_file_details(self, files):
        with self.lock:
            try:
                records = self._read_index(self.esp_index)
            except OSError:
                records = {}
        unmatched = {}
        for file in files:
            name = file["name"]
            file["download"] = "/downloads/files/esp-sd/" + quote(name, safe="")
            key = name.casefold()
            record = records.get(key)
            if isinstance(record, dict) and record.get("size") == file["size"]:
                file["estimated_print_time"] = record.get("seconds")
            elif file["size"]:
                unmatched[(key, file["size"])] = file
        if unmatched:
            matches = {}
            for path in self.root.rglob("*"):
                key = path.name.casefold()
                if not is_gcode(path.name) or path.is_symlink():
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                identity = (key, stat.st_size)
                if identity in unmatched and path.is_file():
                    seconds = file_print_time(path, stat.st_size, stat.st_mtime_ns)
                    matches.setdefault(identity, set()).add(seconds)
            for key, times in matches.items():
                if len(times) == 1 and None not in times:
                    unmatched[key]["estimated_print_time"] = next(iter(times))
        return files


class Server(ThreadingHTTPServer):
    def __init__(self, address, files, printer, hostname=None, api_key=None, camera=None,
                 printer_name="Marlin printer", firmware="standard"):
        super().__init__(address, Handler)
        self.files, self.printer = files, printer
        self.printer_name = printer_name
        self.firmware = firmware
        self.camera = camera if camera is not None else CameraFeed(files.root.parent / "camera.json")
        self.camera_video = CameraVideo(self.camera)
        self.preferences = Preferences(files.root.parent / "preferences.json")
        self.printer.ack_timeout = self.preferences.read()["ack_seconds"] * 1000
        self.bridge = BridgeHTTP(printer.bridge_url, files.remember_esp_time)
        self.printer.esp_storage = self.bridge
        self.timelapse = Timelapse(files.root.parent / "timelapses", self.camera, self.preferences,
                                   printer, self.bridge.card_status)
        self.printer.on_sd_uploaded = files.remember_sd
        self.api_key = api_key
        self.session = token_urlsafe(32)
        self.camera_session = token_urlsafe(32)
        self.timelapse_session = token_urlsafe(32)
        bound = self.server_address[0]
        hosts = {hostname or bound}
        if bound == "127.0.0.1":
            hosts.update(("127.0.0.1", "localhost"))
        self.hosts = {f"{host.lower()}:{self.server_port}" for host in hosts}
        self.url = f"http://{hostname or bound}:{self.server_port}/"

    def server_close(self):
        self.timelapse.close()
        self.camera_video.close()
        self.camera.close()
        super().server_close()

    def settings(self):
        return {**self.preferences.read(), "server_url": self.url, "bridge": self.printer.bridge_url,
                "data_directory": str(self.files.root.parent), "access_key_required": self.api_key is not None,
                "max_upload_mib": MAX_UPLOAD // 1024 ** 2, "ffmpeg": bool(self.camera.ffmpeg)}


class Handler(BaseHTTPRequestHandler):
    @property
    def app(self):
        return self.server.printer

    @property
    def files(self):
        return self.server.files

    def response(self, code, body, content_type="application/json; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def json(self, value, code=200, headers=None):
        self.response(code, json.dumps(value, ensure_ascii=False).encode(), headers=headers)

    def camera_stream(self):
        camera = self.server.camera
        with camera.watch(preview=True) as process:
            frame = camera.wait_frame(process, preview=True)
            if frame is None:
                raise RuntimeError("No video from the camera. Check its address and camera account in Settings.")
            self.connection.settimeout(15)
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=" + BOUNDARY.decode())
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            try:
                while frame is not None:
                    sequence, jpeg = frame
                    self.wfile.write(b"--" + BOUNDARY + b"\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
                    frame = camera.wait_frame(process, sequence, preview=True)
            except OSError:
                pass  # A viewer can leave while a frame is being sent.

    def camera_video_stream(self):
        camera = self.server.camera_video
        with camera.watch() as process:
            start = camera.wait_segment(process)
            if start is None:
                raise RuntimeError("H.264 preview is unavailable")
            initialization, fragment = start
            self.connection.settimeout(4)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            try:
                self.wfile.write(len(initialization).to_bytes(4, "big") + initialization)
                while fragment is not None:
                    sequence, data = fragment
                    self.wfile.write(len(data).to_bytes(4, "big") + data)
                    fragment = camera.wait_segment(process, sequence)
            except OSError:
                pass

    def timelapse_video(self, identity):
        path = self.server.timelapse.video(identity)
        with path.open("rb") as video:
            size = os.fstat(video.fileno()).st_size
            start, end, code = 0, size - 1, 200
            if byte_range := self.headers.get("Range"):
                match = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", byte_range)
                if match and any(match.groups()):
                    first, last = match.groups()
                    if first:
                        start, end = int(first), min(int(last), end) if last else end
                    else:
                        start = max(0, size - int(last))
                if not match or not any(match.groups()) or not 0 <= start <= end:
                    self.response(416, b"", "video/mp4", {"Content-Range": f"bytes */{size}"})
                    return
                code = 206
            length = end - start + 1
            self.send_response(code)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            try:
                self.connection.settimeout(15)
                video.seek(start)
                while length and (block := video.read(min(65536, length))):
                    self.wfile.write(block)
                    length -= len(block)
            except OSError:
                pass

    def trusted_origin(self):
        host = self.headers.get("Host", "").lower()
        if host not in self.server.hosts:
            raise PermissionError("Open Marlin WiFi Bridge using its configured host address")
        origin = self.headers.get("Origin")
        if origin and origin.lower() != f"http://{host}":
            raise PermissionError("This request did not originate from the Marlin WiFi Bridge interface")

    def authenticated(self):
        if self.server.api_key is None:
            return True
        header = self.headers.get("X-Api-Key", "").encode()
        if compare_digest(header, self.server.api_key.encode()):
            return True
        return self.has_session("marlin_wifi_bridge", self.server.session)

    def has_session(self, name, token):
        cookie = SimpleCookie(self.headers.get("Cookie", "")).get(name)
        return cookie is not None and compare_digest(cookie.value.encode(), token.encode())

    def request_body(self):
        count = int(self.headers.get("Content-Length", "0"))
        if not 0 <= count <= MAX_UPLOAD:
            raise ValueError("Upload exceeds the 256 MB limit")
        data = self.rfile.read(count)
        if len(data) != count:
            raise ValueError("Request ended before the upload completed")
        return data

    def form(self):
        content_type = self.headers.get("Content-Type", "")
        if not content_type.startswith("multipart/form-data;"):
            raise ValueError("Expected an OctoPrint-compatible multipart upload")
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + content_type.encode("ascii") + b"\r\nMIME-Version: 1.0\r\n\r\n" + self.request_body())
        fields, file = {}, None
        for part in message.iter_parts():
            key = part.get_param("name", header="Content-Disposition")
            if key == "file" and part.get_filename():
                file = part.get_filename(), part.get_payload(decode=True)
            elif key:
                fields[key] = part.get_content().strip()
        if file is None:
            raise ValueError("Upload is missing a G-code file")
        return fields, file

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")

    def route(self, method):
        try:
            self.trusted_origin()
            path = unquote(urlsplit(self.path).path)
            public = method == "GET" and path in STATIC_ROUTES or (path, method) == ("/api/login", "POST")
            camera_view = method == "GET" and path in CAMERA_STREAMS and self.has_session(
                "spawn_camera", self.server.camera_session)
            timelapse_view = method == "GET" and path.startswith("/api/timelapse/video/") and self.has_session(
                "spawn_timelapse", self.server.timelapse_session)
            if not public and not camera_view and not timelapse_view and not self.authenticated():
                self.json({"error": "Sign in to Marlin WiFi Bridge or enter its API key in OrcaSlicer"}, 401)
                return
            if method == "GET":
                self.read(path)
            elif method == "POST":
                self.write(path)
            elif path.startswith("/api/files/local/"):
                with self.files.lock:
                    file = self.files.path(path.removeprefix("/api/files/local/"))
                    if self.app.state()["active"]:
                        raise PrinterBusy("Finish the active job before deleting print files")
                    file.unlink()
                self.response(204, b"")
            elif path.startswith("/api/timelapse/video/"):
                self.server.timelapse.delete(path.removeprefix("/api/timelapse/video/"))
                self.response(204, b"")
            else:
                raise FileNotFoundError("That page does not exist")
        except PermissionError as error:
            self.json({"error": str(error)}, 403)
        except (PrinterBusy, FileExistsError) as error:
            self.json({"error": str(error)}, 409)
        except BridgeResponseError as error:
            status = 409 if error.status == 423 else error.status if error.status in (400, 404, 409) else 502
            self.json({"error": str(error)}, status)
        except FileNotFoundError as error:
            self.json({"error": str(error)}, 404)
        except (ValueError, TypeError, KeyError) as error:
            self.json({"error": str(error)}, 400)
        except (OSError, RuntimeError) as error:
            self.json({"error": str(error)}, 502)

    def read(self, path):
        if path == "/api/version":
            # Orca accepts an API version with no OctoPrint product identifier.
            self.json({"api": "0.1", "server": "0.1.2"})
        elif path == "/api/state":
            state = self.app.state()
            if state["active"] and state["job"]["mode"] == "sd_print" and state["fan"] is None:
                if (fan := self.files.sd_fan(state["job"])) is not None:
                    state.update(fan=fan, fan_source="gcode")
            ready = self.server.bridge.card_ready(probe=state["connected"] and not state["active"] and not state["operation"])
            self.json({**state, "printer_name": self.server.printer_name,
                       "compressed_transfers": self.server.firmware == "spawn1",
                       "esp_sd_available": ready, "terminal": list(self.app.terminal),
                       "camera": self.server.camera.settings()})
        elif path == "/api/files" or path == "/api/files/local":
            self.json({"files": self.files.list()})
        elif path.startswith("/api/files/local/"):
            self.json(self.files.entry(self.files.path(path.removeprefix("/api/files/local/"))))
        elif path.startswith("/downloads/files/local/"):
            file = self.files.path(path.removeprefix("/downloads/files/local/"))
            self.response(200, file.read_bytes(), "application/octet-stream",
                          {"Content-Disposition": "attachment; filename*=UTF-8''" + quote(file.name)})
        elif path.startswith("/downloads/files/esp-sd/"):
            self.download_esp_file(path.removeprefix("/downloads/files/esp-sd/"))
        elif path == "/api/sd":
            self.json({"files": self.files.add_sd_downloads(self.app.sd_files())})
        elif path == "/api/esp-sd/files":
            self.json({"files": self.files.add_esp_file_details(self.app.esp_card_files())})
        elif path.startswith("/api/esp-sd/estimate/"):
            self.estimate_esp_file(path.removeprefix("/api/esp-sd/estimate/"))
        elif path == "/api/eeprom":
            self.json(self.app.eeprom())
        elif path == "/api/mesh":
            self.json(self.app.mesh())
        elif path == "/api/camera":
            self.json(self.server.camera.settings())
        elif path == "/api/camera/stream":
            self.camera_stream()
        elif path == "/api/camera/stream/video":
            self.camera_video_stream()
        elif path == "/api/settings":
            self.json(self.server.settings())
        elif path == "/api/esp-settings":
            self.json(self.server.bridge.settings())
        elif path == "/api/timelapse":
            self.json(self.server.timelapse.list())
        elif path.startswith("/api/timelapse/video/"):
            self.timelapse_video(path.removeprefix("/api/timelapse/video/"))
        elif path in STATIC_ROUTES:
            file = STATIC / ("index.html" if path == "/" else path[1:])
            self.response(200, file.read_bytes(), mimetypes.guess_type(file)[0] or "application/octet-stream")
        else:
            raise FileNotFoundError("That page does not exist")

    def write(self, path):
        if path == "/api/files/local":
            fields, (name, contents) = self.form()
            print_now = fields.get("print", "false").lower() in ("true", "1")
            if print_now and self.server.firmware != "spawn1":
                raise ValueError("Upload and Print requires the matching SPAWN1 firmware. Choose Upload to save a server copy.")
            folder = fields.get("path", "")
            relative = f"{folder}/{name}" if folder else name
            file = self.files.save(relative, contents, keep_both=print_now)
            record = self.files.entry(file)
            if print_now:
                self.app.start_uploaded_print(file)
            self.json({"files": {"local": record}, "file": record, "done": True}, 201,
                      headers={"Location": record["refs"]["resource"]})
            return
        if path == "/api/esp-sd/upload" and self.headers.get_content_type() == "multipart/form-data":
            _, (name, contents) = self.form()
            self.files.path(name)
            with TemporaryDirectory(prefix="spawn-esp-upload-") as staging:
                file = Path(staging) / "upload"
                file.write_bytes(contents)
                result = self.app.upload_esp_file(file, name)
            self.json(result, 201)
            return
        body = self.request_body()
        args = json.loads(body) if body else {}
        if not isinstance(args, dict):
            raise ValueError("Expected a JSON object")
        if path == "/api/login":
            key = args.get("key", "")
            if self.server.api_key and (not isinstance(key, str) or not compare_digest(key.encode(), self.server.api_key.encode())):
                self.json({"error": "Access key did not match"}, 401)
                return
            self.json({"ok": True}, headers={"Set-Cookie": f"marlin_wifi_bridge={self.server.session}; Path=/; HttpOnly; SameSite=Strict"})
            return
        elif path == "/api/connect":
            self.app.connect()
        elif path == "/api/disconnect":
            self.app.disconnect()
        elif path in ("/api/print", "/api/sd/upload"):
            if self.server.firmware != "spawn1":
                raise ValueError("Compressed transfer requires the matching SPAWN1 firmware.")
            self.app.start(self.files.path(args["path"]), "sd" if path.endswith("/upload") else "live")
        elif path == "/api/esp-sd/print":
            self.app.start_esp_print(self.files.path(args["path"]))
        elif path == "/api/esp-sd/upload":
            self.json(self.app.upload_esp_file(self.files.path(args["path"])), 201)
            return
        elif path in ("/api/esp-sd/stored/print", "/api/esp-sd/stored/copy"):
            self.app.start_esp_stored(path.rsplit("/", 1)[1], args.get("name"))
        elif path == "/api/esp-sd/stored/delete":
            name = args.get("name")
            self.app.delete_esp_file(name)
            self.save_esp_time(name)
        elif path == "/api/sd/print":
            self.app.start_sd_print(args.get("path"))
        elif path == "/api/sd/delete":
            removed = self.app.delete_sd_file(args.get("path"))
            try:
                self.files.forget_sd(removed)
            except OSError as error:
                self.app.info(f"SD file deleted, but its server copy index could not be updated: {error}")
        elif path == "/api/cancel":
            self.app.cancel()
        elif path == "/api/job/control":
            self.app.print_control(args.get("action"), args.get("prompt"))
        elif path == "/api/command":
            self.json({"lines": self.app.gcode([args["line"]])})
            return
        elif path == "/api/jog":
            axis, distance = args["axis"], args["distance"]
            if axis not in ("X", "Y", "Z") or type(distance) not in (int, float) or abs(distance) not in (0.1, 1, 10, 25):
                raise ValueError("Choose a jog direction and step from the controls")
            self.app.gcode(["G91", f"G1 {axis}{distance} F{'300' if axis == 'Z' else '1800'}", "G90"])
        elif path == "/api/extrude":
            distance = args.get("distance")
            if type(distance) not in (int, float) or abs(distance) not in (1, 5, 10):
                raise ValueError("Choose an extrusion direction and step from the controls")
            self.app.extrude(distance)
        elif path == "/api/filament":
            self.app.move_filament(args.get("action"), args.get("distance"))
        elif path == "/api/babystep":
            distance = args.get("distance")
            if type(distance) not in (int, float) or abs(distance) not in (0.01, 0.025, 0.05):
                raise ValueError("Choose a Z babystep from the controls")
            self.app.babystep(distance)
        elif path == "/api/climate":
            self.app.set_climate(args.get("kind"), args.get("value"))
        elif path == "/api/cooldown":
            self.app.cooldown()
        elif path == "/api/camera":
            config = self.server.camera.configure(args)
            self.server.camera_video.reset()
            self.json(config)
            return
        elif path == "/api/camera/session":
            self.json({"ok": True}, headers={
                "Set-Cookie": f"spawn_camera={self.server.camera_session}; Path=/api/camera/stream; HttpOnly; SameSite=Strict"
            })
            return
        elif path == "/api/settings":
            with self.app.lock:
                if "ack_seconds" in args and args["ack_seconds"] != self.app.ack_timeout // 1000 and self.app.state()["active"]:
                    raise PrinterBusy("Wait for the printer to finish before changing the UART timeout")
                values = self.server.preferences.update(args)
                self.app.ack_timeout = values["ack_seconds"] * 1000
            self.json(self.server.settings())
            return
        elif path == "/api/timelapse/session":
            self.json({"ok": True}, headers={"Set-Cookie":
                       f"spawn_timelapse={self.server.timelapse_session}; Path=/api/timelapse/video/; HttpOnly; SameSite=Strict"})
            return
        elif path == "/api/camera/test":
            with self.server.camera.watch() as process:
                if self.server.camera.wait_frame(process) is None:
                    raise RuntimeError("No video received. Check the camera address and camera account, and turn off Privacy Mode.")
        elif path == "/api/eeprom":
            self.json(self.app.eeprom(args))
            return
        elif path == "/api/mesh":
            self.json(self.app.edit_mesh(args.get("original"), args.get("mesh")))
            return
        elif path == "/api/mesh/save":
            self.json(self.app.edit_mesh(args.get("mesh"), save=True))
            return
        elif path == "/api/mesh/align":
            self.json(self.app.align_z())
            return
        elif path == "/api/mesh/probe":
            try:
                grid = self.app.mesh(probe=True)
            finally:
                if self.app.state()["connected"] and not self.app.state()["active"]:
                    self.app.gcode(["M104 S0", "M140 S0"])
            self.json(grid)
            return
        else:
            raise FileNotFoundError("That action does not exist")
        self.json({"ok": True})

    def save_esp_time(self, name, size=None, estimate=None):
        try:
            if size is None:
                self.files.forget_esp_time(name)
            else:
                self.files.remember_esp_time(name, size, estimate)
        except OSError as error:
            self.app.info(f"Could not update the ESP32 print time index: {error}")

    def estimate_esp_file(self, name):
        with self.app.read_esp_file(name, "ESP32 file details") as response:
            size = response.length
            if size is None:
                raise RuntimeError("The ESP32 did not report a file size")
            full = size <= 4 * PRINT_TIME_WINDOW
            sample = response.read(size if full else PRINT_TIME_WINDOW)
            if not full:
                sample = sample.rpartition(b"\n")[0]
            estimate = print_time_from_comments(sample, early_progress=True)
            self.save_esp_time(name, size, estimate)
        self.json({"estimated_print_time": estimate})

    def download_esp_file(self, name):
        final_block = b""
        with self.app.read_esp_file(name, "ESP32 card download") as response:
            size = response.length
            if size is None:
                raise RuntimeError("The ESP32 did not report a file size")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name, safe=""))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            head = tail = b""
            remaining = size
            try:
                while remaining:
                    block = response.read(min(PRINT_TIME_WINDOW, remaining))
                    if not block:
                        self.close_connection = True
                        return
                    remaining -= len(block)
                    head += block[:PRINT_TIME_WINDOW - len(head)]
                    tail = (tail + block)[-PRINT_TIME_WINDOW:]
                    if remaining:
                        self.wfile.write(block)
                    else:
                        final_block = block
            except (OSError, HTTPException):
                self.close_connection = True
                return
            if size > PRINT_TIME_WINDOW:
                head = head.rpartition(b"\n")[0]
                tail = tail.partition(b"\n")[2]
            estimate = print_time_from_comments(head, tail, early_progress=True)
            self.save_esp_time(name, size, estimate)
        try:
            self.wfile.write(final_block)
        except OSError:
            self.close_connection = True


def parse_configuration(argv=None):
    parser = ArgumentParser(description="Marlin WiFi Bridge host for OrcaSlicer and Marlin")
    parser.add_argument("--config", type=Path, help="Printer and host configuration JSON")
    parser.add_argument("--bridge", help="ESP32 address as socket://HOST:PORT")
    parser.add_argument("--printer-name", default="Marlin printer")
    parser.add_argument("--firmware", choices=("standard", "spawn1"), default="standard")
    parser.add_argument("--listen", default="127.0.0.1")
    parser.add_argument("--hostname", help="Optional hostname used to reach the LAN interface")
    parser.add_argument("--port", type=int, default=5055)
    parser.add_argument("--data", type=Path, default=Path.home() / "MarlinWiFiBridge")
    parser.add_argument("--key-file", type=Path, help="File containing the API key used by OrcaSlicer and the web UI")
    parser.add_argument("--ffmpeg", type=Path, help="Optional path to the FFmpeg executable for the camera")
    defaults = {"bridge", "printer_name", "firmware", "listen", "hostname", "port", "data", "key_file", "ffmpeg"}
    config_args, _ = parser.parse_known_args(argv)
    if config_args.config:
        path = config_args.config.resolve()
        try:
            values = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(values, dict) or not values.keys() <= defaults:
                raise ValueError("Expected an object containing recognized configuration fields")
            for name, value in values.items():
                if name == "port":
                    if type(value) is not int or not 1 <= value <= 65535:
                        raise ValueError("port must be an integer from 1 to 65535")
                elif not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{name} must be non-empty text")
                elif name in {"data", "key_file", "ffmpeg"}:
                    values[name] = (path.parent / Path(value).expanduser()).resolve()
            parser.set_defaults(**values)
        except (OSError, ValueError) as error:
            parser.error(f"Could not load configuration: {error}")
    args = parser.parse_args(argv)
    if args.firmware not in {"standard", "spawn1"}:
        parser.error("firmware must be standard or spawn1")
    if not args.bridge:
        parser.error("Set the ESP32 address with --bridge or --config")
    try:
        address = urlsplit(args.bridge)
        if (address.scheme != "socket" or not address.hostname or not address.port or
                address.username or address.password or address.path or address.query or address.fragment):
            raise ValueError
    except ValueError:
        parser.error("The printer address must be socket://HOST:PORT")
    if not 1 <= args.port <= 65535:
        parser.error("Port must be from 1 to 65535")
    args.printer_name = args.printer_name.strip()
    if not 1 <= len(args.printer_name) <= 80:
        parser.error("Use a printer name of 1 to 80 characters")
    if args.listen != "127.0.0.1" and args.key_file is None:
        parser.error("Set --key-file when listening on the LAN")
    key = None
    if args.key_file:
        try:
            key = args.key_file.read_text(encoding="utf-8-sig").strip()
        except OSError as error:
            parser.error(f"Could not read access key: {error}")
        if len(key) < 20:
            parser.error("Use an access key of at least 20 characters")
    return args, key


def main():
    args, key = parse_configuration()
    files = Files(args.data / "gcode")
    printer = PrinterHost(args.bridge, connection_preference=files.root.parent / "reconnect")
    bundled_ffmpeg = STATIC.parent / "tools" / "ffmpeg.exe"
    camera = CameraFeed(files.root.parent / "camera.json", args.ffmpeg or (bundled_ffmpeg if bundled_ffmpeg.is_file() else None))
    with Server((args.listen, args.port), files, printer, args.hostname, key, camera,
                printer_name=args.printer_name, firmware=args.firmware) as server:
        print(f"Marlin WiFi Bridge is ready at http://{args.hostname or args.listen}:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            printer.shutdown()


if __name__ == "__main__":
    main()
