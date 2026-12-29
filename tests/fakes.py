"""Stand-ins for Music Assistant and its AirPlay receivers, for tests."""

import json
import os
import re
import socket
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN = "good-token"
AP = f"ap{os.getpid()}"  # the AirPlay Receiver's instance id; the ports follow from it, so tests can run in parallel


class FakeAirPlayReceiver:
    """Takes one classic AirPlay session at a time and records what arrives."""

    def __init__(self, port: int, on_session=lambda active: None, on_flush=lambda: None) -> None:
        self.on_session = on_session
        self.on_flush = on_flush
        self.requests: list[tuple[str, dict, bytes]] = []
        self.packets: list[tuple[int, int, bytes]] = []  # sequence, RTP time, payload
        self.conns: list[socket.socket] = []
        self.udp = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]  # audio, control
        for s in self.udp:
            s.bind(("127.0.0.1", 0))
        self.server = socket.create_server(("127.0.0.1", port))
        threading.Thread(target=self._audio, daemon=True).start()
        threading.Thread(target=self._accept, daemon=True).start()

    def _audio(self) -> None:
        while True:
            try:
                data = self.udp[0].recv(4096)
            except OSError:
                return
            _, _, seq, rtp, _ = struct.unpack(">BBHII", data[:12])
            self.packets.append((seq, rtp, data[12:]))

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        active = False
        try:
            with conn.makefile("rb") as f:
                while line := f.readline():
                    method = line.split()[0].decode()
                    headers = {}
                    while (h := f.readline().strip()):
                        k, v = h.decode().split(":", 1)
                        headers[k.lower()] = v.strip()
                    body = f.read(int(headers.get("content-length", 0)))
                    self.requests.append((method, headers, body))
                    extra = ""
                    if method == "SETUP":
                        extra = (f"Transport: RTP/AVP/UDP;server_port={self.udp[0].getsockname()[1]};"
                                 f"control_port={self.udp[1].getsockname()[1]}\r\nSession: 1\r\n")
                    if method == "RECORD":
                        active = True
                        self.on_session(True)
                    conn.sendall(f"RTSP/1.0 200 OK\r\nCSeq: {headers['cseq']}\r\n{extra}\r\n".encode())
                    if method == "FLUSH":
                        self.on_flush()
                    if method == "TEARDOWN":
                        break
        except OSError:
            pass
        if active:
            self.on_session(False)

    def of(self, method: str, content_type: str = "") -> list[bytes]:
        return [b for m, h, b in self.requests if m == method and h.get("content-type", "").startswith(content_type)]

    def drop(self) -> None:
        for c in self.conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self) -> None:
        try:
            self.server.shutdown(socket.SHUT_RDWR)  # wakes up accept(), which would keep the port open
        except OSError:
            pass
        self.server.close()
        self.drop()
        for s in self.udp:
            s.close()


class FakeMA:
    """The parts of Music Assistant's API that the bridge uses, with the same quirks."""

    def __init__(self, manager, asks_for_players: bool = True, port: int = 0) -> None:
        self.manager = manager  # the module under test, for its port rule
        self.asks_for_players = asks_for_players  # MA 2.11+: the AirPlay Receiver setup shows a form
        self.players = {}
        for pid, name in (("p1", "Küche"), ("p2", "Bad"), ("p3", "Büro")):
            self.players[pid] = self.player(pid, name)
        self.providers: dict[str, dict] = {}  # instance_id -> {domain, loaded, values}
        self.flows: dict[str, str] = {}
        self.calls: list[tuple[str, dict]] = []
        self.fail: dict[str, int] = {}  # command -> how many times to answer with an error
        self.receivers: dict[str, FakeAirPlayReceiver] = {}
        self.html = False
        self.knows_pause = True  # MA 2.11 and newer
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                status, body = fake.answer(self.headers.get("Authorization"), msg)
                data = b"<html>hello</html>" if fake.html else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @staticmethod
    def player(pid: str, name: str, **extra) -> dict:
        return {"player_id": pid, "name": name, "display_name": name, "type": "player", "provider": "test",
                "available": True, "enabled": True, "playback_state": "idle", "active_source": pid,
                "volume_level": 30, "group_volume": 30, "volume_muted": False, "group_volume_muted": False,
                "volume_control": "native", "group_members": [], "legacy_ids": [], **extra}

    # -- helpers for tests
    def count(self, command: str) -> int:
        return sum(c == command for c, _ in self.calls)

    def add_airplay(self, players: list[str]) -> None:
        self.providers[AP] = {"domain": "airplay_receiver", "loaded": True, "values": {"connected_players": players}}
        self.sync_receivers()

    @property
    def airplay_players(self) -> list[str]:
        return self.providers[AP]["values"]["connected_players"]

    def vban(self) -> list[str]:
        return sorted(i for i, p in self.providers.items() if p["domain"] == "vban_receiver")

    def sync_receivers(self) -> None:
        """Like MA: one receiver per connected player; every settings change restarts them."""
        for r in self.receivers.values():
            r.close()
        self.receivers = {}
        time.sleep(0.05)
        for pid, port in self.manager.airplay_receiver_ports(AP, self.airplay_players).items():
            self.receivers[pid] = FakeAirPlayReceiver(
                port, lambda active, pid=pid: self.on_session(pid, active), lambda pid=pid: self.on_flush(pid))

    def on_session(self, pid: str, active: bool) -> None:
        p = self.players.get(pid)
        if p and active:
            p.update(playback_state="playing", active_source=f"{AP}://audio_source/{pid}")
        elif p and p["active_source"] == f"{AP}://audio_source/{pid}":
            p.update(playback_state="idle", active_source=pid)

    def on_flush(self, pid: str) -> None:
        if self.knows_pause:
            self.players[pid].update(playback_state="paused")

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        for r in self.receivers.values():
            r.close()

    # -- API
    def answer(self, auth: str | None, msg: dict) -> tuple[int, object]:
        command, args = msg["command"], msg["args"]
        self.calls.append((command, args))
        if auth != f"Bearer {TOKEN}":
            return 401, {"error_code": 20, "details": "Authentication is required."}
        if self.fail.get(command, 0) > 0:
            self.fail[command] -= 1
            return 500, {"error_code": 999, "details": "Internal server error"}
        name = "do_" + re.sub(r"\W", "_", command)
        if not hasattr(self, name):
            return 400, {"error_code": 12, "details": "Invalid or unsupported command."}
        try:
            return 200, getattr(self, name)(**args)
        except KeyError:
            return 500, {"error_code": 999, "details": "Internal server error"}

    def do_players_all(self):
        return list(self.players.values())

    def do_players_get(self, player_id):
        return self.players.get(player_id)

    def do_players_cmd_stop(self, player_id):
        self.players[player_id].update(playback_state="idle", active_source=player_id)

    def do_players_cmd_volume_set(self, player_id, volume_level):
        self.players[player_id].update(volume_level=volume_level, group_volume=volume_level)

    def do_players_cmd_group_volume(self, player_id, volume_level):
        self.players[player_id].update(group_volume=volume_level)

    def do_players_cmd_volume_mute(self, player_id, muted):
        self.players[player_id].update(volume_muted=muted)

    def do_players_cmd_group_volume_mute(self, player_id, muted):
        self.players[player_id].update(group_volume_muted=muted)

    def do_players_cmd_select_source(self, player_id, source):
        self.players[player_id].update(playback_state="playing", active_source=source)

    def do_player_queues_play_media(self, queue_id, media):
        self.players[queue_id].update(playback_state="playing", active_source=media)

    def do_providers(self):
        return [{"instance_id": i, "domain": p["domain"]} for i, p in self.providers.items() if p["loaded"]]

    def do_config_providers(self, provider_domain):
        return [{"instance_id": i, "domain": p["domain"], "enabled": True}
                for i, p in self.providers.items() if p["domain"] == provider_domain]

    def do_config_providers_get_value(self, instance_id, key):
        return self.providers[instance_id]["values"][key]

    def do_config_providers_save(self, provider_domain, instance_id, values):
        self.providers[instance_id]["values"].update(values)
        self.sync_receivers()
        return {}

    def do_config_providers_remove(self, instance_id):
        del self.providers[instance_id]

    def do_config_providers_setup(self, provider_domain):
        if provider_domain == "airplay_receiver":
            if AP in self.providers:
                return {"type": "abort", "reason": "already_configured"}
            if not self.asks_for_players:
                self.add_airplay([])
                return {"type": "finish", "result": {"instance_id": AP}}
        flow = f"flow{len(self.flows)}"
        self.flows[flow] = provider_domain
        keys = {"airplay_receiver": ["connected_players"],
                "vban_receiver": ["bind_port", "vban_stream_name", "sender_host", "audio_format", "sample_rate",
                                  "audio_channels", "bind_ip"]}[provider_domain]
        return {"type": "form", "flow_id": flow, "step_id": "form", "entries": [{"key": k} for k in keys]}

    def do_config_flows_submit(self, flow_id, values):
        domain = self.flows.pop(flow_id)
        if domain == "airplay_receiver":
            self.add_airplay(values["connected_players"])
            return {"type": "finish", "result": {"instance_id": AP}}
        instance = f"vban{values['bind_port']}"
        while instance in self.providers:
            instance += "x"
        self.providers[instance] = {"domain": domain, "loaded": True, "values": values}
        return {"type": "finish", "result": {"instance_id": instance}}

    def do_config_flows_abort(self, flow_id):
        self.flows.pop(flow_id)


class FakeTidal:
    """Test side of fake_tidal.py: tell one device's "Tidal program" what to do."""

    def __init__(self, target) -> None:
        self.path = os.path.join(target.home, "fake.sock")

    def _do(self, **req):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5)
            s.connect(self.path)
            with s.makefile("rw") as f:
                f.write(json.dumps(req) + "\n")
                f.flush()
                return json.loads(f.readline() or "null")

    def play(self, **song):
        return self._do(do="play", **song)

    def pause(self):
        return self._do(do="pause")

    def tell(self, **msg):
        return self._do(do="send", msg=msg)

    def crash(self):
        return self._do(do="crash")

    def commands(self, name: str = "") -> list[dict]:
        return [m for m in self._do(do="log") if not name or m["command"] == name]


def use_fake_tidal(manager) -> None:
    """Make the bridge start fake_tidal.py instead of the real program."""
    real = manager.Target._command

    def command(self) -> list[str]:
        cmd = real(self)
        return [sys.executable, os.path.join(HERE, "fake_tidal.py"), *cmd[cmd.index("--tc-certificate-path"):]]

    manager.Target._command = command
    manager.APPDIR = HERE


def wait_for(check, seconds: float = 8.0, what: str = ""):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if result := check():
                return result
        except (OSError, KeyError, IndexError):
            pass
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what or check}")
