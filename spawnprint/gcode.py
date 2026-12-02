from bisect import bisect_right
from functools import lru_cache
from math import isfinite
import re


COMMAND = re.compile(rb"^([GMT])\s*(\d+)", re.I)
NUMBER = re.compile(rb"([A-Z])\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))", re.I)
LAYER = re.compile(rb"^;\s*LAYER\s*:\s*(\d+)", re.I)
PART_FAN_REPORT = re.compile(r"(?:echo:\s*)?M106\s+P0\s+S(\d{1,3})", re.I)
FAN_COMMAND = re.compile(rb"^\s*M\s*(106|107)(?!\d)", re.I)
POSITION_REPORT = re.compile(
    r"^X:\s*([+-]?\d+(?:\.\d+)?)\s+Y:\s*([+-]?\d+(?:\.\d+)?)\s+Z:\s*([+-]?\d+(?:\.\d+)?)(?=\s|$)"
)
PRINT_TIME_WINDOW = 128 * 1024
PRINT_TIME_COMMENTS = (
    re.compile(rb"^[ \t]*;[ \t]*(?:model printing time[^;\r\n]*;[ \t]*)?"
               rb"(?:total estimated time|estimated total time)[ \t]*[:=][ \t]*([^;\r\n]+)", re.I | re.M),
    re.compile(rb"^[ \t]*;[ \t]*estimated printing time(?: \(normal mode\))?[ \t]*[:=][ \t]*([^;\r\n]+)", re.I | re.M),
)
TIME_UNITS = {b"d": 86400, b"h": 3600, b"m": 60, b"s": 1}


@lru_cache(maxsize=512)
def file_print_time(path, size, updated):
    try:
        with path.open("rb") as file:
            head = file.read(PRINT_TIME_WINDOW)
            tail = b""
            if size > PRINT_TIME_WINDOW:
                head = head.rpartition(b"\n")[0]
                file.seek(size - PRINT_TIME_WINDOW)
                tail = file.read(PRINT_TIME_WINDOW).partition(b"\n")[2]
    except OSError:
        return None
    return print_time_from_comments(head, tail)


def print_time_from_comments(head, tail=b"", *, early_progress=False):
    comments = head + b"\n" + tail
    for pattern in PRINT_TIME_COMMENTS:
        for text in pattern.findall(comments):
            if re.fullmatch(rb"(?:[ \t]*\d{1,7}[ \t]*[dhms])+[ \t]*", text, re.I):
                seconds = sum(int(n) * TIME_UNITS[unit] for n, unit in re.findall(rb"(\d+)\s*([dhms])", text.lower()))
                if seconds > 0:
                    return seconds
    if (cura := re.search(rb"^[ \t]*;[ \t]*TIME:[ \t]*(\d{1,9})[ \t]*\r?$", head, re.I | re.M)) and int(cura[1]) > 0:
        return int(cura[1])
    percentages = (0, 1) if early_progress else (0,)
    for code in re.findall(rb"^[ \t]*M73(?!\d)([^;\r\n]*)", head, re.I | re.M):
        args = {key.upper(): float(value) for key, value in NUMBER.findall(code)}
        minutes = args.get(b"R", 0)
        if args.get(b"P") in percentages and 0 < minutes <= 9999999:
            return round(minutes * 60) or None
    return None


def reported_part_fan(line):
    report = PART_FAN_REPORT.fullmatch(line.strip())
    if report and (pwm := int(report[1])) <= 255:
        return round(pwm * 100 / 255)
    return None


def reported_position(line):
    if report := POSITION_REPORT.match(line):
        return dict(zip("xyz", map(float, report.groups())))
    return None


@lru_cache(maxsize=8)
def _fan_changes(path, size, updated):
    offsets, speeds = [], []
    offset = 0
    with path.open("rb") as file:
        for raw in file:
            offset += len(raw)
            if match := FAN_COMMAND.match(raw):
                code = raw[match.end():].split(b";", 1)[0]
                args = {key.upper(): float(value) for key, value in NUMBER.findall(code)}
                if args.get(b"P", 0) == 0:
                    pwm = 0 if match[1] == b"107" else args.get(b"S", 255)
                    offsets.append(offset)
                    speeds.append(round(max(0, min(255, pwm)) * 100 / 255))
    return offsets, speeds


def part_fan_at(path, offset, size, updated):
    offsets, speeds = _fan_changes(path, size, updated)
    index = bisect_right(offsets, offset) - 1
    return speeds[index] if index >= 0 else None


class FileIndex:
    def __init__(self, path):
        self.offsets = [0]
        self.samples = [{}]
        offset = layer = comment_layers = 0
        z = height = feed = consumed = e = debt = 0.0
        relative = relative_e = False
        fan = tool = bed = 0
        eta = None
        units = 1
        with path.open("rb") as file:
            for raw in file:
                offset += len(raw)
                line = raw.strip()
                marker = LAYER.match(line)
                if marker:
                    layer = int(marker[1]) + 1
                elif line in (b";LAYER_CHANGE", b";CHANGE_LAYER"):
                    comment_layers += 1
                    layer = max(layer, comment_layers)
                code = line.split(b";", 1)[0]
                command = COMMAND.match(code)
                if not command:
                    continue
                word = command[1].upper() + command[2]
                args = {key.upper(): float(value) for key, value in NUMBER.findall(code[command.end():])}
                if word in (b"G0", b"G1", b"G2", b"G3"):
                    if b"F" in args:
                        feed = args[b"F"] * units / 60
                    if b"Z" in args:
                        z = (z if relative else 0) + args[b"Z"] * units
                    if b"E" in args:
                        after = (e if relative_e else 0) + args[b"E"] * units
                        debt -= after - e
                        e = after
                        if debt < 0:
                            consumed -= debt
                            debt = 0
                            if layer and (b"X" in args or b"Y" in args):
                                height = max(height, z)
                elif word in (b"G90", b"G91"):
                    relative = relative_e = word == b"G91"
                elif word in (b"G20", b"G21"):
                    units = 25.4 if word == b"G20" else 1
                elif word in (b"M82", b"M83"):
                    relative_e = word == b"M83"
                elif word == b"G92":
                    e, z = args.get(b"E", e / units) * units, args.get(b"Z", z / units) * units
                elif word == b"M73" and b"R" in args:
                    eta = round(max(0, args[b"R"]) * 60)
                elif word in (b"M104", b"M109"):
                    tool = args.get(b"S", args.get(b"R", tool))
                elif word in (b"M140", b"M190"):
                    bed = args.get(b"S", args.get(b"R", bed))
                elif word == b"M106" and args.get(b"P", 0) == 0:
                    fan = round(args.get(b"S", 255) * 100 / 255)
                elif word == b"M107" and args.get(b"P", 0) == 0:
                    fan = 0
                if offset - self.offsets[-1] >= 256:
                    self.offsets.append(offset)
                    self.samples.append(dict(layer=layer, height=round(z, 3), feedrate=round(feed, 1),
                                             filament=round(consumed / 1000, 4), time_left=eta,
                                             fan=fan, targets={"tool": tool, "bed": bed}))
        self.size = offset
        self.total = dict(total_layers=layer, total_height=round(height, 3), total_filament=round(consumed / 1000, 4))

    def at(self, offset):
        return {**self.samples[bisect_right(self.offsets, offset) - 1], **self.total}


def temperatures(line):
    readings = {}
    for sensor, current, target in re.findall(r"(?:^|\s)(T0?|B):\s*(-?[\d.]+)\s*/\s*(-?[\d.]+)", line):
        readings["bed" if sensor == "B" else "tool"] = {"actual": float(current), "target": float(target)}
    return readings


def bed_mesh(lines):
    rows = []
    for line in lines:
        if "Subdivided" in line:
            break
        fields = line.split()
        if len(fields) >= 3 and fields[0] == str(len(rows)) and all(re.fullmatch(r"[+-]?\d+\.\d+", part) for part in fields[1:]):
            rows.append([float(part) for part in fields[1:]])
    if not rows or any(len(row) != len(rows[0]) for row in rows):
        raise ValueError("Marlin did not return a valid bilinear bed mesh")
    return rows


def bilinear_points(lines):
    points = {}
    for line in lines:
        match = re.fullmatch(r"(?:echo:\s*)?G29\s+W\s+I(\d+)\s+J(\d+)\s+Z([+-]?\d+(?:\.\d+)?)", line.strip())
        if match:
            x, y, z = match.groups()
            points[int(x), int(y)] = float(z)
    if not points:
        return None
    width = 1 + max(x for x, _ in points)
    height = 1 + max(y for _, y in points)
    if len(points) != width * height:
        raise ValueError("Marlin returned an incomplete bilinear mesh")
    return [[points[x, y] for x in range(width)] for y in range(height)]


def millimeter_report(lines):
    return not any(re.match(r"^(?:echo:\s*)?G20(?:\s|$)", line.strip()) for line in lines)


def mesh_edit_values(grid, current):
    if not isinstance(grid, list) or len(grid) != len(current):
        raise ValueError("Reload the mesh to get the printer's current grid size")
    for row, existing in zip(grid, current):
        if not isinstance(row, list) or len(row) != len(existing):
            raise ValueError("Reload the mesh to get the printer's current grid size")
        if any(type(value) not in (int, float) or not -10 <= value <= 10 for value in row):
            raise ValueError("Each mesh height must be a number between -10 and 10 mm")
    return [[round(value, 5) for value in row] for row in grid]


# Prefixes include the selector when Marlin reports multiple records for a command.
EEPROM_FIELDS = {
    "steps": ("M92", "XYZE"), "max_speed": ("M203", "XYZE"), "acceleration": ("M201", "XYZE"),
    "motion_acceleration": ("M204", "PRT"), "advanced_motion": ("M205", "BSTXYZEJ"),
    "home_offset": ("M206", "XYZ"), "z_offset": ("M851", "XYZ"),
    "leveling_fade": ("M420", "Z"), "probe_speed": ("M401", "S"),
    "alignment_1": ("M422 S1", "XY"), "alignment_2": ("M422 S2", "XY"),
    "currents": ("M906", "XYZE"), "current_secondary": ("M906 I1", "XYZ"), "sensitivity": ("M914", "XY"),
    "fixed_motion": ("M493", "SHD"), "shaping_x": ("M493 X", "CAIQF"),
    "shaping_y": ("M493 Y", "CAIQF"), "shaping_e": ("M493 E", "CAIQ"),
    "linear_advance": ("M900", "K"), "preheat_pla": ("M145 S0", "HBF"), "preheat_petg": ("M145 S1", "HBF"),
    "bed_pid": ("M304", "PID"), "hotend_mpc": ("M306 E0", "PCRAFH"), "idle_timeout": ("M86", "SBET"),
    "filament_moves": ("M603", "LU"), "filament_runout": ("M412", "SD"), "volumetric": ("M200", "SD"),
}

_REPORT = re.compile(r"^(?:echo:\s*)?(M\d+)\s+([^;\r\n]+)")
_PARAMETER = re.compile(r"([A-Z])\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))")
_BOOLEAN_SETTINGS = {"probe_speed": "S", "fixed_motion": "SH", "filament_runout": "S", "volumetric": "S"}

def eeprom_values(lines):
    reports = []
    for line in lines:
        match = _REPORT.match(line.strip())
        if match:
            arguments = match[2].split()
            parameters = {key: float(value) for key, value in _PARAMETER.findall(match[2])}
            reports.append((match[1], arguments, parameters))
    result = {}
    for group, (prefix, allowed) in EEPROM_FIELDS.items():
        command, _, selector = prefix.partition(" ")
        values = {}
        for reported, arguments, params in reports:
            if command != reported or (selector and selector not in arguments):
                continue
            if group == "currents" and (params.get("I", 0) != 0 or params.get("T", 0) != 0):
                continue
            if group == "fixed_motion" and any(axis in arguments for axis in ("X", "Y", "Z", "E")):
                continue
            if group in ("steps", "max_speed", "acceleration", "linear_advance", "volumetric", "filament_moves") and params.get("T", 0) != 0:
                continue
            values.update({key: params[key] for key in allowed if key in params})
        if values:
            result[group] = values
    return result


def eeprom_updates(groups, current):
    if not isinstance(groups, dict):
        raise ValueError("Expected EEPROM groups and fields")
    commands = []
    for group, axes in groups.items():
        if group not in current or not isinstance(axes, dict):
            raise ValueError("This printer did not report that EEPROM group")
        command, _ = EEPROM_FIELDS[group]
        axes = dict(axes)
        if group == "volumetric" and "D" in axes and "S" not in axes:
            axes["S"] = current[group]["S"]
        args = []
        for axis, value in axes.items():
            if axis not in current[group] or type(value) not in (int, float) or not isfinite(value) or abs(value) >= 10**9:
                raise ValueError("Use finite numbers for fields reported by Marlin")
            if axis in _BOOLEAN_SETTINGS.get(group, "") and value not in (0, 1):
                raise ValueError("Switches must be set to 0 or 1")
            if group in ("currents", "current_secondary", "sensitivity") and int(value) != value:
                raise ValueError("Motor currents and sensorless sensitivity use whole numbers")
            if group in ("currents", "current_secondary") and not 1 <= value <= 65535:
                raise ValueError("Motor current must be a positive whole number")
            if group == "hotend_mpc" and axis in "PCR" and value <= 0:
                raise ValueError("Heater power, block capacity and sensor responsiveness must be positive")
            if group.startswith("shaping_") and ((axis == "C" and value not in range(9)) or (axis == "I" and not 0 <= value < 1)):
                raise ValueError("Choose a valid shaper type and a damping ratio from 0 to less than 1")
            if group == "currents" and axis == "E":
                commands.append(f"M906 T0 E{int(value)}")
                continue
            formatted = f"{value:.8f}".rstrip("0").rstrip(".")
            args.append(f"{axis}{formatted}")
        if args:
            if group == "currents":
                command += " I0"
            commands.append(command + " " + " ".join(args))
    return commands
