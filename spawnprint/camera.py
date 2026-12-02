from collections import deque
from contextlib import contextmanager
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from shutil import which
from tempfile import NamedTemporaryFile
from threading import Condition, Thread
from time import monotonic
from urllib.parse import quote
import json
import os
import subprocess


LAN_NETWORKS = tuple(IPv4Network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
BOUNDARY = b"spawnframe"
MAX_FRAME = 2 * 1024 * 1024
PREVIEW_FPS = 15
PREVIEW_FRAME_PERIOD = 1 / PREVIEW_FPS
PREVIEW_BUFFER_FRAMES = 4
PREVIEW_QUEUE_LIMIT = 12


def jpeg_frames(pipe):
    while line := pipe.readline(256):
        if line.strip() != b"--" + BOUNDARY:
            continue
        headers = {}
        for _ in range(6):
            line = pipe.readline(256).strip()
            if not line:
                break
            key, _, value = line.lower().partition(b":")
            headers[key] = value.strip()
        length = headers.get(b"content-length", b"")
        if not length.isdigit() or not 0 < int(length) <= MAX_FRAME:
            raise ValueError("Invalid camera frame length")
        frame = pipe.read(int(length))
        if len(frame) != int(length) or not frame.startswith(b"\xff\xd8") or not frame.endswith(b"\xff\xd9"):
            raise ValueError("Incomplete camera frame")
        yield frame


class CameraFeed:
    def __init__(self, path, ffmpeg=None):
        self.path = path
        self.ffmpeg = str(ffmpeg) if ffmpeg else which("ffmpeg")
        self.condition = Condition()
        self.config = self._read_config()
        self.process = None
        self.viewers = 0
        self.preview_viewers = 0
        self.preview_queue = deque(maxlen=PREVIEW_QUEUE_LIMIT)
        self.preview_frame = None
        self.frame = None
        self.frame_time = 0
        self.sequence = 0

    def _read_config(self):
        try:
            return self._validate(json.loads(self.path.read_text(encoding="utf-8")))
        except (FileNotFoundError, ValueError):
            return {}

    @staticmethod
    def _validate(values):
        if not isinstance(values, dict):
            raise ValueError("Enter the camera settings")
        host, username, password, quality = (values.get(field) for field in ("host", "username", "password", "quality"))
        if not isinstance(host, str):
            raise ValueError("Enter the camera's local IPv4 address")
        try:
            address = IPv4Address(host.strip())
        except ValueError:
            raise ValueError("Enter the camera's local IPv4 address") from None
        if not any(address in network for network in LAN_NETWORKS):
            raise ValueError("Use the camera's private LAN address")
        if not isinstance(username, str) or not username.strip() or len(username) > 128:
            raise ValueError("Enter the camera account username")
        if not isinstance(password, str) or not password or len(password) > 128:
            raise ValueError("Enter the camera account password")
        if quality not in ("standard", "high"):
            raise ValueError("Choose Standard or High camera quality")
        return {"host": str(address), "username": username.strip(), "password": password, "quality": quality}

    def settings(self):
        with self.condition:
            return {"ready": bool(self.ffmpeg), "configured": bool(self.config),
                    "live": self.frame is not None and monotonic() - self.frame_time < 6,
                    **{key: value for key, value in self.config.items() if key != "password"}}

    def configure(self, values):
        with self.condition:
            if (values.get("password") == "" and values.get("host") == self.config.get("host")
                    and values.get("username") == self.config.get("username")):
                values = {**values, "password": self.config.get("password")}
            config = self._validate(values)
            with NamedTemporaryFile(dir=self.path.parent, mode="w", encoding="utf-8", delete=False) as spool:
                staged = Path(spool.name)
                json.dump(config, spool)
            try:
                os.replace(staged, self.path)
            finally:
                staged.unlink(missing_ok=True)
            self.config = config
            self._stop()
            return self.settings()

    def _stop(self):
        process, self.process = self.process, None
        self.frame = None
        self.preview_frame = None
        self.preview_queue.clear()
        self.condition.notify_all()
        if process is not None:
            process.kill()

    def close(self):
        with self.condition:
            self._stop()

    def _command(self):
        user = quote(self.config["username"], safe="")
        password = quote(self.config["password"], safe="")
        stream = "stream1" if self.config["quality"] == "high" else "stream2"
        url = f"rtsp://{user}:{password}@{self.config['host']}:554/{stream}"
        # Cap JPEG size so increasing the frame rate does not saturate the
        # connection to the dashboard. The camera still supplies its main stream in High mode.
        width, quality = (960, 9) if stream == "stream1" else (640, 8)
        return [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-protocol_whitelist", "rtsp,tcp,udp,rtp", "-rtsp_transport", "tcp",
                "-timeout", "7000000", "-i", url, "-map", "0:v:0", "-an", "-sn", "-dn",
                "-vf", f"fps={PREVIEW_FPS},scale='min(iw,{width})':-2", "-c:v", "mjpeg", "-q:v", str(quality),
                "-threads", "1", "-f", "mpjpeg", "-boundary_tag", BOUNDARY.decode(), "-flush_packets", "1", "pipe:1"]

    def _pump(self, process):
        try:
            for jpeg in jpeg_frames(process.stdout):
                with self.condition:
                    if self.process is not process:
                        break
                    self.sequence += 1
                    self.frame = self.sequence, jpeg
                    self.frame_time = monotonic()
                    if self.preview_viewers:
                        # A full queue drops the oldest frame instead of accumulating delay.
                        self.preview_queue.append(self.frame)
                    self.condition.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            process.kill()
            process.stdout.close()
            process.wait()
            with self.condition:
                if self.process is process:
                    self._stop()

    def _pace_preview(self, process):
        ready_at = next_at = None
        with self.condition:
            while self.process is process:
                now = monotonic()
                if self.preview_frame is None and next_at is not None:
                    ready_at = next_at = None
                if next_at is not None and now < next_at:
                    self.condition.wait(next_at - now)
                    continue
                if not self.preview_queue:
                    # Allow one late frame before rebuilding the buffer.
                    if next_at is not None and now < next_at + PREVIEW_FRAME_PERIOD:
                        self.condition.wait(next_at + PREVIEW_FRAME_PERIOD - now)
                        continue
                    ready_at = next_at = None
                    self.condition.wait()
                    continue
                if next_at is None:
                    if ready_at is None:
                        ready_at = now + (PREVIEW_BUFFER_FRAMES - 1) * PREVIEW_FRAME_PERIOD
                    if len(self.preview_queue) < PREVIEW_BUFFER_FRAMES and now < ready_at:
                        self.condition.wait(ready_at - now)
                        continue
                self.preview_frame = self.preview_queue.popleft()
                if next_at is None or now - next_at >= PREVIEW_FRAME_PERIOD:
                    next_at = now + PREVIEW_FRAME_PERIOD
                else:
                    next_at = max(next_at + PREVIEW_FRAME_PERIOD, now + PREVIEW_FRAME_PERIOD / 2)
                self.condition.notify_all()

    @contextmanager
    def watch(self, *, preview=False):
        with self.condition:
            if not self.config:
                raise ValueError("Add the Tapo camera in Settings first")
            if not self.ffmpeg:
                raise RuntimeError("FFmpeg is unavailable on the Marlin WiFi Bridge server")
            if self.viewers >= 8:
                raise RuntimeError("There are too many camera viewers")
            if self.process is None:
                try:
                    self.process = subprocess.Popen(self._command(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                                    stdin=subprocess.DEVNULL,
                                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                except OSError:
                    raise RuntimeError("The Marlin WiFi Bridge server could not start FFmpeg") from None
                Thread(target=self._pump, args=(self.process,), daemon=True).start()
                Thread(target=self._pace_preview, args=(self.process,), daemon=True).start()
            self.viewers += 1
            self.preview_viewers += preview
            process = self.process
        try:
            yield process
        finally:
            with self.condition:
                self.viewers -= 1
                if preview:
                    self.preview_viewers -= 1
                    if not self.preview_viewers:
                        self.preview_frame = None
                        self.preview_queue.clear()
                        self.condition.notify_all()
                if self.viewers == 0:
                    self._stop()

    def is_watching(self, process):
        with self.condition:
            return self.process is process

    def wait_frame(self, process, previous=-1, timeout=12, *, preview=False):
        def current_frame():
            return self.preview_frame if preview else self.frame

        def available():
            frame = current_frame()
            return self.process is not process or (frame is not None and frame[0] != previous)

        with self.condition:
            if self.condition.wait_for(available, timeout=timeout) and self.process is process:
                return current_frame()
            return None
