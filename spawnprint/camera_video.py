from contextlib import contextmanager
from struct import unpack
from threading import Condition, Thread
import subprocess

from .camera import PREVIEW_FPS


MAX_BOX = 2 * 1024 * 1024
FRAGMENT_FRAMES = 3


def video_segments(pipe):
    initialization = b""
    fragment = b""
    while header := pipe.read(8):
        if len(header) != 8:
            raise ValueError("Incomplete camera video header")
        size, kind = unpack(">I4s", header)
        if not 8 <= size <= MAX_BOX:
            raise ValueError("Invalid camera video segment size")
        payload = pipe.read(size - 8)
        if len(payload) != size - 8:
            raise ValueError("Incomplete camera video segment")
        if kind == b"ftyp":
            initialization = header + payload
        elif kind == b"moov" and initialization:
            yield True, initialization + header + payload
            initialization = b""
        elif kind == b"moof":
            fragment = header + payload
        elif kind == b"mdat" and fragment:
            yield False, fragment + header + payload
            fragment = b""


class CameraVideo:
    def __init__(self, camera):
        self.camera = camera
        self.condition = Condition()
        self.process = None
        self.viewers = 0
        self.initialization = None
        self.fragment = None
        self.sequence = 0
        self.closed = False

    def _command(self):
        return [self.camera.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-f", "mjpeg", "-framerate", str(PREVIEW_FPS), "-probesize", "32", "-analyzeduration", "0",
                "-threads", "1", "-i", "pipe:0", "-an", "-c:v", "libx264", "-threads", "1",
                "-pix_fmt", "yuv420p", "-profile:v", "baseline", "-level:v", "3.1",
                "-preset", "veryfast", "-tune", "zerolatency", "-crf", "25",
                "-g", str(FRAGMENT_FRAMES), "-keyint_min", str(FRAGMENT_FRAMES), "-sc_threshold", "0",
                "-movflags", "+empty_moov+default_base_moof+frag_keyframe", "-flush_packets", "1",
                "-f", "mp4", "pipe:1"]

    def _stop(self, process):
        with self.condition:
            if self.process is process:
                self.process = self.initialization = self.fragment = None
                self.condition.notify_all()
                process.kill()

    def close(self):
        with self.condition:
            self.closed = True
            if self.process is not None:
                self._stop(self.process)

    def reset(self):
        with self.condition:
            if self.process is not None:
                self._stop(self.process)

    def _feed(self, process):
        try:
            with self.camera.watch(preview=True) as source:
                previous = -1
                while process.poll() is None:
                    frame = self.camera.wait_frame(source, previous, timeout=2, preview=True)
                    if frame is None:
                        break
                    previous, jpeg = frame
                    process.stdin.write(jpeg)
                    process.stdin.flush()
        except (OSError, ValueError, RuntimeError):
            pass
        finally:
            self._stop(process)
            try:
                process.stdin.close()
            except OSError:
                pass

    def _collect(self, process):
        try:
            for initialization, data in video_segments(process.stdout):
                with self.condition:
                    if self.process is not process:
                        break
                    if initialization:
                        self.initialization = data
                    else:
                        self.sequence += 1
                        self.fragment = self.sequence, data
                    self.condition.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            self._stop(process)
            process.stdout.close()
            process.wait()

    @contextmanager
    def watch(self):
        settings = self.camera.settings()
        if not settings["configured"] or not settings["ready"]:
            raise ValueError("Configure the printer camera and FFmpeg first")
        with self.condition:
            if self.closed or self.viewers >= 8:
                raise RuntimeError("Camera video is unavailable")
            if self.process is None:
                try:
                    process = subprocess.Popen(self._command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                               stderr=subprocess.DEVNULL,
                                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                except OSError:
                    raise RuntimeError("Could not start camera video") from None
                self.process = process
                Thread(target=self._collect, args=(process,), daemon=True).start()
                Thread(target=self._feed, args=(process,), daemon=True).start()
            process = self.process
            self.viewers += 1
        try:
            yield process
        finally:
            with self.condition:
                self.viewers -= 1
                if not self.viewers and self.process is not None:
                    self._stop(self.process)

    def wait_segment(self, process, previous=None, timeout=5):
        def available():
            return self.process is not process or (
                self.initialization is not None and self.fragment is not None and self.fragment[0] != previous
            )

        with self.condition:
            if not self.condition.wait_for(available, timeout) or self.process is not process:
                return None
            return self.fragment if previous is not None else (self.initialization, self.fragment)
