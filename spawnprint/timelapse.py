from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_hex
from shutil import disk_usage
from tempfile import TemporaryDirectory
from threading import Event, RLock, Thread
from time import monotonic
import json
import re
import subprocess

from .preferences import save_json


CLIP_ID = re.compile(r"[0-9a-f]{24}")
ACTIVE = {"preparing", "checking", "printing", "running", "cancelling", "reconnecting"}


class Timelapse:
    def __init__(self, root, camera, preferences, printer, bridge_card):
        self.root, self.camera, self.preferences = root, camera, preferences
        self.root.mkdir(parents=True, exist_ok=True)
        self.printer, self.bridge_card = printer, bridge_card
        self.lock, self.stop = RLock(), Event()
        self.active, self.encoding, self.error = None, None, None
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spawn-timelapse-render")
        self.thread = Thread(target=self._run, daemon=True, name="spawn-timelapse-capture")
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(4)

    def _publish(self, *, active=None, error=None):
        with self.lock:
            self.active, self.error = active, error

    def list(self):
        clips = []
        with self.lock:
            for path in self.root.glob("*.json"):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(record, dict) and record.get("id") == path.stem and self.video(path.stem).is_file():
                        clips.append(record)
                except (OSError, ValueError):
                    continue
            return {"recording": self.active, "rendering": self.encoding, "warning": self.error,
                    "clips": sorted(clips, key=lambda item: item.get("started", ""), reverse=True)}

    def video(self, identity):
        if not CLIP_ID.fullmatch(identity):
            raise FileNotFoundError("That recording does not exist")
        return self.root / (identity + ".mp4")

    def delete(self, identity):
        video = self.video(identity)
        with self.lock:
            video.unlink()
            video.with_suffix(".json").unlink(missing_ok=True)

    def _render(self, recording, outcome):
        identity = recording["id"]
        video = self.video(identity)
        staged = video.with_suffix(".part")
        try:
            command = [self.camera.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                       "-framerate", str(recording["fps"]), "-i", str(Path(recording["temp"].name) / "%06d.jpg"),
                       "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1",
                       "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-threads", "2",
                       "-movflags", "+faststart", "-f", "mp4", str(staged)]
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=600)
            if not staged.stat().st_size:
                raise OSError("Empty MP4")
            record = {key: recording[key] for key in ("id", "name", "mode", "started", "frames", "fps")}
            record.update(outcome=outcome, bytes=staged.stat().st_size)
            with self.lock:
                staged.replace(video)
                try:
                    save_json(video.with_suffix(".json"), record)
                except OSError:
                    video.unlink(missing_ok=True)
                    raise
        except (OSError, subprocess.SubprocessError):
            with self.lock:
                self.error = "FFmpeg could not save the timelapse"
        finally:
            try:
                staged.unlink(missing_ok=True)
                recording["temp"].cleanup()
            finally:
                with self.lock:
                    self.encoding = None

    def _complete(self, recording, outcome):
        recording["view"].close()
        self._publish()
        if recording["temp"] is None:
            self._publish(error="No camera frames were captured during the print")
            return
        if recording["frames"] < 2:
            recording["temp"].cleanup()
            self._publish(error="The print ended before enough frames were captured")
            return
        with self.lock:
            if self.encoding is None:
                self.encoding = recording["name"]
                self.worker.submit(self._render, recording, outcome)
                return
        recording["temp"].cleanup()
        self._publish(error="FFmpeg was still rendering the previous timelapse")

    def _capture(self, recording):
        try:
            if recording["process"] is None:
                recording["process"] = recording["view"].enter_context(self.camera.watch())
            frame = self.camera.wait_frame(recording["process"], recording["sequence"], timeout=1)
            if frame is None:
                if not self.camera.is_watching(recording["process"]):
                    recording["view"].close()
                    recording["process"] = None
                raise RuntimeError("Waiting for the Tapo camera")
            if disk_usage(self.root).free < 256 * 1024 ** 2:
                raise OSError("Timelapse storage has less than 256 MiB free")
            sequence, jpeg = frame
            number = recording["frames"] + 1
            if recording["temp"] is None:
                recording["temp"] = TemporaryDirectory(prefix=".capture-", dir=self.root)
            (Path(recording["temp"].name) / f"{number:06d}.jpg").write_bytes(jpeg)
            recording.update(frames=number, sequence=sequence)
            self._publish(active={"name": recording["name"], "frames": number})
            return True
        except (ValueError, RuntimeError, OSError) as error:
            self._publish(active={"name": recording["name"], "frames": recording["frames"]}, error=str(error))
            return False

    def _run(self):
        recording = None
        card, probe_after, card_seen = None, 0, 0
        try:
            while not self.stop.wait(1):
                config = self.preferences.read()
                if not config["timelapse"] and not recording:
                    continue
                state = self.printer.state()
                job = state["job"]
                recording_host_job = job and recording and job.get("id") == recording["job_id"]
                if not recording_host_job and (not job or job.get("mode") not in {"live", "sd_print", "esp_card"}
                                               or not state["active"]):
                    host_job = job
                    if not state["active"] and (not recording or recording["mode"] == "esp_card"):
                        now = monotonic()
                        if now >= probe_after:
                            bridge_status = self.bridge_card()
                            if bridge_status:
                                card, card_seen = bridge_status, now
                            probe_after = now + (3 if bridge_status or recording else 15)
                        job = card if now - card_seen <= 30 and card else host_job
                job_id = job.get("id") if job else None
                phase = job.get("phase") if job else None
                if recording and (not config["timelapse"] or job_id != recording["job_id"] or phase not in ACTIVE):
                    outcome = phase if job_id == recording["job_id"] and phase not in ACTIVE else "stopped"
                    self._complete(recording, outcome)
                    recording = None
                if not recording and config["timelapse"] and job_id and phase in {"printing", "running"}:
                    recording = {"job_id": job_id, "id": token_hex(12), "name": job["name"], "mode": job["mode"],
                                 "started": datetime.now(timezone.utc).isoformat(), "frames": 0, "fps": config["fps"],
                                 "interval": config["interval"], "next": 0, "sequence": -1, "process": None,
                                 "view": ExitStack(), "temp": None}
                if recording and phase in {"printing", "running"} and monotonic() >= recording["next"]:
                    captured = self._capture(recording)
                    recording["next"] = monotonic() + (recording["interval"] if captured else 2)
        finally:
            if recording:
                self._complete(recording, "stopped")
            self.worker.shutdown(wait=False)
