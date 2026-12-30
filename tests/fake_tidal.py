#!/usr/bin/env python3
"""Stand-in for the Tidal Connect program, for tests.

Speaks the same control socket protocol and writes audio to the same pipe as the real one
(the pipe is taken from $HOME/.asoundrc, as ALSA does). Playback is driven through a small
JSON-lines socket in $HOME/fake.sock:

  {"do": "play", "hz": 1000, "title": "...", "artist": "...", "album": "...", "image": "http://...", "duration": 200}
  {"do": "pause"}          stop the audio, report PAUSED
  {"do": "resume"}         go on, report PLAYING
  {"do": "send", "msg": {...}}   send any message to the speaker controller
  {"do": "log"}            returns every command received from the bridge so far
  {"do": "crash"}          exit with code 3
"""

import array
import json
import math
import os
import re
import socket
import struct
import sys
import threading
import time

RATE = 44100
home = os.environ["HOME"]
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
control_path = args.get("--controller-unix-socket-path")
with open(os.path.join(home, ".asoundrc"), encoding="ascii") as f:
    fifo = re.search(r'file "([^"]+)"', f.read()).group(1)

received: list[dict] = []
playing = threading.Event()
tone = {"pcm": b""}
controller: list[socket.socket] = []


def make_tone(hz: float) -> bytes:
    samples = array.array("h")
    for i in range(RATE):  # whole periods in one second, so it loops without a click
        value = int(9830 * math.sin(2 * math.pi * hz * i / RATE))
        samples.append(value)
        samples.append(value)
    return samples.tobytes()


def tell(msg: dict) -> None:
    body = json.dumps(msg).encode()
    for conn in list(controller):
        try:
            conn.sendall(b"\xff\x02" + struct.pack(">H", len(body)) + body + b"\xff\x03")
        except OSError:
            controller.remove(conn)


def state(name: str) -> None:
    tell({"command": "notifyPlayerStatusChanged", "playerState": name})


def audio() -> None:
    # like ALSA's "file" plugin on a "null" device: writes as fast as the pipe takes it
    with open(fifo, "wb", buffering=0) as pipe:
        while True:
            playing.wait()
            pcm, pos = tone["pcm"], 0
            while playing.is_set() and tone["pcm"] is pcm:
                pos += pipe.write(pcm[pos:pos + 8192])
                pos %= len(pcm)


def play(req: dict) -> None:
    tell({"command": "requestResources"})
    if req.get("title"):
        tell({"command": "notifyMediaChanged", "mediaInfo": {"metadata": {
            "title": req["title"], "artists": [{"name": req.get("artist", "")}],
            "albumTitle": req.get("album", ""), "duration": req.get("duration"),
            "images": {"medium": {"url": req.get("image")}} if req.get("image") else {}}}})
    tone["pcm"] = make_tone(float(req.get("hz", 1000)))
    playing.set()
    state("PLAYING")


def pause() -> None:
    playing.clear()
    state("PAUSED")


def on_command(msg: dict) -> None:
    received.append({**msg, "at": time.time()})
    if msg.get("command") == "pause":
        pause()
    elif msg.get("command") == "revokeResources":
        playing.clear()
        tone["pcm"] = b""  # the session is over: a "play" does nothing until the app connects again
        tell({"command": "notifySessionState", "state": "IDLE"})
        state("IDLE")
    elif msg.get("command") == "play" and tone["pcm"]:
        playing.set()
        state("PLAYING")


def serve_controller(conn: socket.socket) -> None:
    buf = b""
    while chunk := conn.recv(65536):
        buf += chunk
        while len(buf) >= 6 and len(buf) >= 6 + (size := struct.unpack(">H", buf[2:4])[0]):
            body, buf = buf[4:4 + size], buf[6 + size:]
            on_command(json.loads(body))


def listen(path: str, handler) -> None:
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    if os.path.exists(path):
        os.remove(path)
    server.bind(path)
    server.listen()

    def loop() -> None:
        while True:
            conn, _ = server.accept()
            threading.Thread(target=handler, args=(conn,), daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()


def on_controller(conn: socket.socket) -> None:
    controller.append(conn)
    serve_controller(conn)


def on_test(conn: socket.socket) -> None:
    with conn, conn.makefile("rw") as f:
        for line in f:
            req = json.loads(line)
            reply: object = True
            if req["do"] == "play":
                play(req)
            elif req["do"] == "pause":
                pause()
            elif req["do"] == "resume":
                on_command({"command": "play"})
            elif req["do"] == "send":
                tell(req["msg"])
            elif req["do"] == "log":
                reply = received
            elif req["do"] == "crash":
                os._exit(3)
            f.write(json.dumps(reply) + "\n")
            f.flush()


threading.Thread(target=audio, daemon=True).start()
listen(os.path.join(home, "fake.sock"), on_test)
if control_path:
    listen(control_path, on_controller)
time.sleep(float(os.environ.get("FAKE_TIDAL_START_DELAY", "0.2")))
print("STARTED TidalConnect services", flush=True)
print("name=" + args.get("--friendly-name", ""), flush=True)
while True:
    time.sleep(3600)
