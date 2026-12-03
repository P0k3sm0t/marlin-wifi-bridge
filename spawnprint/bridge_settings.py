from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from secrets import token_hex
from threading import Lock, Thread
from time import monotonic, sleep
from urllib.parse import quote, urlencode, urlsplit
import json
import re

from .bridge import is_gcode
from .gcode import file_print_time


STORAGE_PREFIX = "/spawn-storage"
STORAGE_HEADERS = {"X-Spawn-Storage": "1"}


class BridgeResponseError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class BridgeHTTP:
    def __init__(self, address, record_card_time=None):
        self.host = urlsplit(address).hostname
        self.card_job = None
        self._probe_lock = Lock()
        self._storage_lock = Lock()
        self._climate_lock = Lock()
        self._next_probe = 0
        self._probing = False
        self._card_ready = False
        self._record_card_time = record_card_time

    def read(self, path):
        connection = HTTPConnection(self.host, timeout=2)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            if response.status != 200:
                raise OSError(f"ESP3D returned HTTP {response.status}")
            payload = response.read(65537)
            if len(payload) > 65536:
                raise OSError("ESP3D response exceeds the settings limit")
            data = json.loads(payload)
            if not isinstance(data, dict):
                raise ValueError("Invalid JSON response")
            return data
        except (OSError, HTTPException, ValueError) as error:
            raise RuntimeError("Could not read the ESP3D web interface") from error
        finally:
            connection.close()

    def settings(self):
        result = self.read("/command?cmd=" + quote("[ESP400]json"))
        if result.get("status") != "ok" or not isinstance(result.get("data"), list):
            raise RuntimeError("ESP3D did not expose its settings")
        settings = []
        for row in result["data"]:
            if not isinstance(row, dict):
                continue
            group, label, value = (row.get(key) for key in ("F", "H", "V"))
            if not all(isinstance(entry, str) for entry in (group, label, value)):
                continue
            if any(word in label.lower() for word in ("password", "pwd", "secret", "token")) or group.startswith("service/notification"):
                continue
            for option in row.get("O") or []:
                if isinstance(option, dict):
                    value = next((name for name, code in option.items() if code == value), value)
            settings.append({"group": group, "name": label, "value": value})
        return {"bridge_url": f"http://{self.host}/", "settings": settings}

    def card_ready(self, *, probe=False):
        with self._probe_lock:
            if probe and not self._probing and monotonic() >= self._next_probe:
                self._probing = True
                Thread(target=self._probe_card, daemon=True).start()
            return self._card_ready

    def _probe_card(self):
        ready = False
        try:
            with self._storage_lock:
                connection = HTTPConnection(self.host, timeout=4)
                try:
                    connection.request("GET", STORAGE_PREFIX + "/files?rescan=1")
                    # A successful JSON listing means the reader mounted. The listing itself is not needed here.
                    with connection.getresponse() as response:
                        ready = response.status == 200 and response.getheader("Content-Type", "").startswith("application/json")
                        if response.status == 423:
                            ready = self.card_ready()
                        if ready:
                            while response.read(16384):
                                pass
                finally:
                    connection.close()
        except (OSError, HTTPException):
            ready = False
        finally:
            with self._probe_lock:
                self._card_ready = ready
                self._probing = False
                self._next_probe = monotonic() + 8

    @staticmethod
    def _storage_response(connection, status, limit=8192):
        with connection.getresponse() as response:
            payload = response.read(limit + 1)
            try:
                data = json.loads(payload) if len(payload) <= limit else None
            except ValueError:
                data = None
            if response.status != status:
                message = data.get("error") if isinstance(data, dict) else None
                raise BridgeResponseError(message or f"ESP32 card request returned HTTP {response.status}", response.status)
            if not isinstance(data, dict):
                raise RuntimeError("The ESP32 returned an invalid card response")
            return data

    def check_card(self):
        try:
            self.card_files(rescan=True)
        except BridgeResponseError as error:
            if error.status in (404, 503):
                return False
            raise
        with self._probe_lock:
            self._card_ready = True
            self._next_probe = monotonic() + 8
        return True

    def card_files(self, *, rescan=False):
        connection = HTTPConnection(self.host, timeout=5)
        try:
            with self._storage_lock:
                connection.request("GET", STORAGE_PREFIX + ("/files?rescan=1" if rescan else "/files"))
                listing = self._storage_response(connection, 200, limit=1024 * 1024)
        except BridgeResponseError as error:
            if error.status in (404, 503):
                with self._probe_lock:
                    self._card_ready = False
            raise
        except (OSError, HTTPException) as error:
            raise RuntimeError("Could not list files on the ESP32 card") from error
        finally:
            connection.close()
        if not isinstance(listing.get("files"), list):
            raise RuntimeError("The ESP32 returned an invalid card file list")
        return sorted(
            ({"name": file["name"], "size": file["size"]} for file in listing["files"]
             if isinstance(file, dict) and isinstance(file.get("name"), str) and is_gcode(file["name"])
             and type(file.get("size")) is int and file["size"] >= 0),
            key=lambda file: file["name"].casefold()
        )

    def upload_card_file(self, path, name, size, progress=None):
        boundary = token_hex(16)
        first = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                 'Content-Type: application/octet-stream\r\n\r\n').encode("ascii")
        last = f"\r\n--{boundary}--\r\n".encode("ascii")
        connection = HTTPConnection(self.host, timeout=25)
        try:
            with self._storage_lock, path.open("rb") as file:
                connection.putrequest("POST", f"{STORAGE_PREFIX}/upload?bytes={size}")
                for key, value in STORAGE_HEADERS.items():
                    connection.putheader(key, value)
                connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
                connection.putheader("Content-Length", str(len(first) + size + len(last)))
                connection.endheaders(first)
                sent = 0
                while sent < size:
                    block = file.read(min(65536, size - sent))
                    if not block:
                        raise OSError("The server G-code file changed during transfer")
                    connection.send(block)
                    sent += len(block)
                    if progress is not None:
                        progress(sent)
                connection.send(last)
                self._storage_response(connection, 201)
        except BridgeResponseError:
            raise
        except (OSError, HTTPException) as error:
            raise RuntimeError("Could not complete the upload to the ESP32 card") from error
        finally:
            connection.close()
        if self._record_card_time is not None:
            try:
                updated = path.stat().st_mtime_ns
                self._record_card_time(name, size, file_print_time(path, size, updated))
            except OSError:
                pass

    @contextmanager
    def open_card_file(self, name):
        connection = HTTPConnection(self.host, timeout=15)
        try:
            with self._storage_lock:
                connection.request("GET", STORAGE_PREFIX + "/file?" + urlencode({"name": name}))
                with connection.getresponse() as response:
                    if response.status != 200:
                        raise BridgeResponseError("Could not open the file on the ESP32 card", response.status)
                    yield response
        except BridgeResponseError:
            raise
        except (OSError, HTTPException) as error:
            raise RuntimeError("Could not read the file on the ESP32 card") from error
        finally:
            connection.close()

    def delete_card_file(self, name):
        connection = HTTPConnection(self.host, timeout=5)
        try:
            with self._storage_lock:
                query = urlencode({"action": "delete", "name": name})
                connection.request("POST", STORAGE_PREFIX + "/file?" + query, headers=STORAGE_HEADERS)
                self._storage_response(connection, 200)
        except BridgeResponseError:
            raise
        except (OSError, HTTPException) as error:
            raise RuntimeError("Could not delete the file on the ESP32 card") from error
        finally:
            connection.close()

    def card_action(self, action, name, *, kind=None, prompt=None, climate=None):
        if action == "cancel":
            job = self.storage_job()
            if (job.get("name") != name or job.get("kind") != kind
                    or job.get("phase") not in {"checking", "printing", "copying"}):
                raise BridgeResponseError("That ESP32 card job is no longer cancellable")
        request = {"action": action, "name": name}
        if prompt is not None:
            request["prompt"] = prompt
        if climate is not None:
            control, value, identity = climate
            request.update(kind=control, value=value, id=f"{identity:08x}")
        query = urlencode(request)
        connection = HTTPConnection(self.host, timeout=4)
        try:
            connection.request("POST", STORAGE_PREFIX + "/file?" + query, headers=STORAGE_HEADERS)
            return self._storage_response(connection, 202)
        except (OSError, HTTPException) as error:
            raise RuntimeError("Could not confirm the ESP32 card request") from error
        finally:
            connection.close()

    def set_card_climate(self, name, kind, value):
        with self._climate_lock:
            identity = int(token_hex(4), 16) or 1
            report = self.card_action("climate", name, climate=(kind, value, identity))
            deadline = monotonic() + 11
            while True:
                if report.get("name") == name and report.get("climate_id") == identity:
                    if report.get("climate_applied") is True:
                        return
                    raise RuntimeError("Marlin did not apply the heater or fan change")
                if report.get("name") != name or report.get("phase") != "printing":
                    raise RuntimeError("The ESP32 card print ended before confirming the setting")
                if monotonic() >= deadline:
                    raise RuntimeError("The ESP32 did not confirm the heater or fan change")
                sleep(0.35)
                report = self.storage_job()

    def storage_job(self):
        return self.read(STORAGE_PREFIX + "/status")

    def card_status(self):
        try:
            job = self.storage_job()
        except RuntimeError:
            return None
        if job.get("kind") != "print" or not job.get("name") or not job.get("phase"):
            self.card_job = None
            return {"id": None}
        # The ESP32 storage build exposes a single job slot and no job ID.
        # Assign a fresh ID when a new file or checking phase occupies that slot.
        before = self.card_job
        same = before and job["name"] == before["name"] and (
            job["phase"] != "checking" or before["phase"] == "checking") and (
            before["phase"] not in {"finished", "failed", "cancelled"} or job["phase"] == before["phase"])
        self.card_job = {"id": before["id"] if same else "card-" + token_hex(8),
                         "name": job["name"], "phase": job["phase"], "mode": "esp_card"}
        return self.card_job


def card_filename(path, *, unique=True):
    path = Path(path)
    if not unique:
        stem = re.sub(r"[^A-Za-z0-9_.()+ -]", "_", path.stem).lstrip(" .")[:110].rstrip(" .") or "print"
        return stem + path.suffix
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", path.stem).strip("_")[:85] or "print"
    return f"{stem}-{token_hex(4)}.gcode"
