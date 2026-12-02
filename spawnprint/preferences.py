from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
import json
import os


DEFAULTS = {"timelapse": False, "interval": 10, "fps": 24, "ack_seconds": 5}


def save_json(path, value):
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as spool:
        staged = Path(spool.name)
        json.dump(value, spool, ensure_ascii=False)
    try:
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


class Preferences:
    def __init__(self, path):
        self.path = path
        self.lock = RLock()
        self.values = DEFAULTS.copy()
        try:
            self.values = self.validate(json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass

    @staticmethod
    def validate(values):
        if not isinstance(values, dict) or values.keys() - DEFAULTS.keys():
            raise ValueError("Unknown Marlin WiFi Bridge preference")
        values = {**DEFAULTS, **values}
        if type(values["timelapse"]) is not bool:
            raise ValueError("Choose whether to record timelapses")
        for key, minimum, maximum, label in (
            ("interval", 2, 120, "Capture interval"), ("fps", 5, 60, "Playback frame rate"),
            ("ack_seconds", 2, 30, "UART acknowledgement timeout"),
        ):
            if type(values[key]) is not int or not minimum <= values[key] <= maximum:
                raise ValueError(f"{label} must be between {minimum} and {maximum}")
        return values

    def read(self):
        with self.lock:
            return self.values.copy()

    def update(self, values):
        with self.lock:
            proposed = self.validate({**self.values, **values})
            save_json(self.path, proposed)
            self.values = proposed
            return proposed.copy()
