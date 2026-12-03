from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit
import json
import struct
import unittest
import zlib

from server import Files, Server, parse_configuration
from spawnprint.printer import PrinterHost


class Bridge(StreamRequestHandler):
    def reply(self, line):
        self.wfile.write(line.encode() + b"\n")

    def handle(self):
        first = self.rfile.read(1)
        if first == b"\0":
            fields = self.rfile.readline().decode().split()
            if fields[1] == "LIVE":
                remaining = int(fields[2])
                self.reply("SPAWN1 READY 8192")
                sent = 0
                while sent < remaining:
                    compressed, raw = struct.unpack("<HH", self.rfile.read(4))
                    data = zlib.decompress(self.rfile.read(compressed))
                    assert len(data) == raw
                    self.server.executed += data
                    sent += raw
                    self.reply(f"SPAWN1 PROGRESS {sent} 0 0")
            elif fields[1] == "SD":
                size = int(fields[3])
                self.reply("SPAWN1 READY 1024")
                packed = bytearray()
                while len(packed) < size:
                    packed.extend(self.rfile.read(min(size - len(packed), 16384)))
                    self.reply(f"SPAWN1 PROGRESS {len(packed)} 0")
                self.server.saved_sd = zlib.decompress(packed)
            self.reply("SPAWN1 DONE")
            return

        line = first + self.rfile.readline()
        while line:
            command = line.decode().strip()
            if command == "M115":
                self.reply("FIRMWARE_NAME:Marlin test controller")
            elif command == "M105":
                self.reply("ok T:26.0 /0.0 B:24.0 /0.0")
                line = self.rfile.readline()
                continue
            elif command == "M27":
                self.reply("Not SD printing")
            elif command == "M20":
                for reply in ("Begin file list", "TEST.GCO 400", "End file list"):
                    self.reply(reply)
            elif command == "M420 V":
                self.reply("Bilinear Leveling Grid:")
                self.reply("0 +0.100 -0.100")
                self.reply("1 -0.200 +0.200")
            elif command == "M503":
                self.reply(f"echo: M906 X{self.server.current_x} Y750 Z700")
                self.reply("echo: M906 T0 E750")
                self.reply("echo: M914 X86 Y86")
            elif command.startswith(("M906 X", "M906 I0 X")):
                self.server.current_x = int(command.split("X")[1])
            self.reply("ok P15 B15")
            line = self.rfile.readline()


def start(server):
    Thread(target=server.serve_forever, daemon=True).start()
    return server


class CardBridge(BaseHTTPRequestHandler):
    name = "CARD.GCO"

    def json_response(self, status, data):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/spawn-storage/status":
            if self.server.pending_climate:
                identity, kind, value = self.server.pending_climate
                self.server.pending_climate = None
                self.server.report.update(climate_id=identity, climate_applied=True)
                if kind == "F":
                    self.server.report.update(fan=value, fan_reported=False)
            self.json_response(200, self.server.report)
        elif path == "/spawn-storage/files":
            self.json_response(200, {"files": [{"name": self.name, "size": 100}]})
        else:
            self.json_response(404, {})

    def do_POST(self):
        url = urlsplit(self.path)
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        if (url.path != "/spawn-storage/file" or self.headers.get("X-Spawn-Storage") != "1"
                or query.get("name") != self.name):
            self.json_response(400, {"error": "Unexpected card request"})
            return
        if query.get("action") == "print":
            self.server.report.update(phase="printing", kind="print", name=self.name, offset=20, controls=True)
        elif query.get("action") == "climate":
            change = (int(query["id"], 16), query["kind"], int(query["value"]))
            self.server.climate_requests.append(change)
            self.server.pending_climate = change
        else:
            self.json_response(400, {"error": "Unexpected card action"})
            return
        self.json_response(202, self.server.report)


class OrcaIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.bridge = start(ThreadingTCPServer(("127.0.0.1", 0), Bridge))
        self.bridge.executed, self.bridge.saved_sd = b"", b""
        self.bridge.current_x = 750
        self.printer = PrinterHost(f"socket://127.0.0.1:{self.bridge.server_address[1]}")
        self.server = start(Server(("127.0.0.1", 0), Files(Path(self.temp.name)), self.printer,
                                   firmware="spawn1"))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.printer.shutdown()
        self.bridge.shutdown()
        self.bridge.server_close()
        self.temp.cleanup()

    def call(self, method, path, body=None, headers=None):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=6)
        try:
            client.request(method, path, body, headers or {})
            response = client.getresponse()
            data = response.read()
            self.response_headers = dict(response.getheaders())
            if response.getheader("Content-Type", "").startswith("application/json") and data:
                data = json.loads(data)
            return response.status, data
        finally:
            client.close()

    def upload(self, name, body, print_now):
        delimiter = "orca-boundary"
        data = (f"--{delimiter}\r\nContent-Disposition: form-data; name=\"print\"\r\n\r\n{print_now}\r\n"
                f"--{delimiter}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n").encode() + body + f"\r\n--{delimiter}--\r\n".encode()
        return self.call("POST", "/api/files/local", data,
                         {"Content-Type": f"multipart/form-data; boundary={delimiter}", "X-Api-Key": ""})

    def finished(self):
        until = monotonic() + 7
        while monotonic() < until:
            status = self.call("GET", "/api/state")[1]
            if not status["active"] and status["job"]:
                self.assertEqual(status["job"]["phase"], "finished", status)
                self.assertTrue(status["connected"])
                return status["job"]
            sleep(0.1)
        self.fail("Expected a completed job")

    def test_orca_device_upload_and_buffered_print(self):
        code, version = self.call("GET", "/api/version", headers={"X-Api-Key": ""})
        self.assertEqual(code, 200)
        self.assertEqual(version["api"], "0.1")
        self.assertNotIn("text", version)
        code, page = self.call("GET", "/")
        self.assertEqual(code, 200)
        self.assertTrue(all(title in page for title in (b"Marlin WiFi Bridge", b"Bed mesh", b"EEPROM", b"Terminal")))
        self.assertEqual(self.call("POST", "/api/connect")[0], 200)
        gcode = b";LAYER:0\nM73 P0 R1\n" + b"G4 P1\n" * 3000
        code, saved = self.upload("Orca cube.gcode", gcode, "true")
        self.assertEqual(code, 201)
        self.assertEqual(saved["files"]["local"]["name"], "Orca cube.gcode")
        job = self.finished()
        self.assertEqual(job["offset"], len(gcode))
        self.assertEqual(self.bridge.executed, gcode.removeprefix(b";LAYER:0\n"))
        self.assertEqual(self.upload("Orca cube.gcode", gcode, "false")[0], 409)

    def test_sd_upload_eeprom_and_mesh(self):
        self.assertEqual(self.call("POST", "/api/connect")[0], 200)
        gcode = b"; Spawn Print dry test\nG4 P1\n"
        self.assertEqual(self.upload("dry.gcode", gcode, "false")[0], 201)
        self.assertEqual(self.bridge.executed, b"")
        self.assertEqual(self.call("GET", "/api/sd")[1]["files"], [{"name": "TEST.GCO", "size": 400}])
        self.assertEqual(self.call("GET", "/api/eeprom")[1]["currents"]["E"], 750)
        updated = self.call("POST", "/api/eeprom", b'{"currents":{"X":760}}')[1]
        self.assertEqual(updated["currents"]["X"], 760)
        self.assertEqual(self.call("GET", "/api/mesh")[1]["mesh"], [[0.1, -0.1], [-0.2, 0.2]])
        self.assertEqual(self.call("POST", "/api/sd/upload", b'{"path":"dry.gcode"}')[0], 200)
        self.finished()
        self.assertEqual(self.bridge.saved_sd, gcode)

    def test_rejects_cross_site_controls(self):
        self.assertEqual(self.call("POST", "/api/connect", headers={"Origin":"http://example.com"})[0], 403)
        self.assertEqual(self.upload("../outside.gcode", b"G4 P1", "false")[0], 400)

    def test_standard_firmware_uploads_without_starting_a_compressed_job(self):
        self.server.firmware = "standard"
        self.assertEqual(self.call("POST", "/api/connect")[0], 200)
        self.assertIs(self.call("GET", "/api/state")[1]["compressed_transfers"], False)
        self.assertEqual(self.upload("dry.gcode", b"G4 P1", "true")[0], 400)
        self.assertEqual(self.upload("dry.gcode", b"G4 P1", "false")[0], 201)
        self.assertEqual(self.call("GET", "/api/sd")[0], 200)
        self.assertEqual(self.call("POST", "/api/sd/upload", b'{"path":"dry.gcode"}')[0], 400)
        self.assertEqual(self.bridge.executed, b"")

    def test_esp_card_live_statistics_and_acknowledged_fan_change(self):
        card = start(ThreadingHTTPServer(("127.0.0.1", 0), CardBridge))
        self.addCleanup(card.server_close)
        self.addCleanup(card.shutdown)
        card.report = {"phase": "idle"}
        card.pending_climate = None
        card.climate_requests = []
        self.server.bridge.host = f"127.0.0.1:{card.server_port}"

        def wait_state(matches):
            until = monotonic() + 7
            while monotonic() < until:
                status, state = self.call("GET", "/api/state")
                self.assertEqual(status, 200)
                if matches(state):
                    return state
                sleep(0.1)
            self.fail(f"Card state did not update: {state}")

        self.assertEqual(self.call("POST", "/api/connect")[0], 200)
        wait_state(lambda state: state["esp_sd_available"])
        self.assertEqual(self.call("POST", "/api/esp-sd/stored/print", json.dumps({"name": CardBridge.name}))[0], 200)
        state = wait_state(lambda state: state["job"] and state["job"]["phase"] == "running")
        self.assertFalse(state["connected"])
        self.assertFalse(state["job"]["telemetry_available"])
        self.assertIsNone(state["position"])
        card.report.update(telemetry=True, climate=True, offset=46, temperature="T:198.5 /205 B:57.0 /60",
                           temperature_age_ms=250, position="X:23.50 Y:18.25 Z:0.60 E:2.00",
                           position_age_ms=500, fan=42, fan_reported=True)
        state = wait_state(lambda state: state["job"]["offset"] == 46)
        self.assertTrue(state["job"]["climate_fresh"])
        self.assertTrue(state["job"]["climate_available"])
        self.assertEqual(state["temperatures"]["tool"], {"actual": 198.5, "target": 205.0})
        self.assertEqual(state["temperatures"]["bed"], {"actual": 57.0, "target": 60.0})
        self.assertEqual(state["position"], {"x": 23.5, "y": 18.25, "z": 0.6})
        self.assertEqual((state["fan"], state["fan_source"]), (42, "marlin"))
        self.assertEqual(self.call("POST", "/api/climate", b'{"kind":"F","value":64}')[0], 200)
        self.assertEqual([(kind, value) for _, kind, value in card.climate_requests], [("F", 64)])
        state = wait_state(lambda state: state["fan"] == 64)
        self.assertEqual(state["fan_source"], "acknowledged")
        card.report.update(interaction={"kind": "pause", "id": 1, "step": "waiting"})
        state = wait_state(lambda state: state["job"].get("interaction") is not None)
        self.assertFalse(state["job"]["climate_available"])
        self.assertTrue(state["job"]["telemetry_available"])
        self.assertEqual(self.call("POST", "/api/climate", b'{"kind":"F","value":30}')[0], 409)
        card.report.update(phase="finished")
        state = wait_state(lambda state: not state["active"])
        self.assertEqual(state["job"]["phase"], "finished")
        self.assertEqual(state["job"]["offset"], 100)

    def test_lan_api_key_and_device_tab_session(self):
        key = "test-key-used-only-in-this-simulated-bridge"
        self.server.api_key = key
        self.assertEqual(self.call("GET", "/")[0], 200)
        self.assertEqual(self.call("GET", "/api/state")[0], 401)
        self.assertEqual(self.call("GET", "/api/version", headers={"X-Api-Key": key})[0], 200)
        self.assertEqual(self.call("POST", "/api/login", json.dumps({"key": key}))[0], 200)
        cookie = self.response_headers["Set-Cookie"].split(";", 1)[0]
        self.assertEqual(self.call("GET", "/api/state", headers={"Cookie": cookie})[0], 200)


class ConfigurationTest(unittest.TestCase):
    def test_config_paths_and_command_line_override(self):
        with TemporaryDirectory() as root:
            directory = Path(root)
            config = directory / "printer.json"
            (directory / "access-key.txt").write_text("sample-key-for-this-test-only")
            config.write_text(json.dumps({
                "printer_name": "Test Marlin",
                "bridge": "socket://192.0.2.10:8888",
                "listen": "192.0.2.11",
                "data": "output",
                "key_file": "access-key.txt",
                "port": 5055
            }))
            settings, key = parse_configuration(["--config", str(config), "--port", "5056"])
            self.assertEqual(settings.printer_name, "Test Marlin")
            self.assertEqual(settings.bridge, "socket://192.0.2.10:8888")
            self.assertEqual(settings.data, directory.resolve() / "output")
            self.assertEqual(settings.port, 5056)
            self.assertEqual(key, "sample-key-for-this-test-only")
