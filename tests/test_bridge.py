"""Tests for the bridge, against stand-ins for Music Assistant, its AirPlay receivers and the Tidal program.

Run with: python3 -m unittest discover -s tests
"""

import array
import json
import os
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "tidal_connect_bridge")]

import fakes  # noqa: E402
import manager  # noqa: E402
from fakes import AP, FakeMA, FakeTidal, wait_for  # noqa: E402

fakes.use_fake_tidal(manager)
manager.AIRPLAY_RETRY_SECONDS = 0.3
manager.RETRY_SECONDS = 0.2
manager.MAINTAIN_SECONDS = 0.5
manager.CONTROL_POLL_SECONDS = 0.2
manager.RELEASE_GRACE_SECONDS = 0.5
if not os.environ.get("BRIDGE_TEST_LOG"):
    manager.log = lambda msg: None
    manager.print = lambda *a, **k: None


def unpack_alac(frame: bytes) -> bytes:
    size = (len(frame) * 8 - 26) // 32 * 4
    pad = len(frame) * 8 - 26 - size * 8
    return ((int.from_bytes(frame, "big") >> (3 + pad)) & ((1 << size * 8) - 1)).to_bytes(size, "big")


class Units(unittest.TestCase):
    def test_control_frames(self):
        frame, unframe = manager.TidalControl.frame, manager.TidalControl.unframe
        one, two = {"command": "a", "x": "ü"}, {"command": "b"}
        buf = bytearray(b"noise" + frame(one) + frame(two)[:-1])
        self.assertEqual(unframe(buf), [one])
        buf += frame(two)[-1:]
        self.assertEqual(unframe(buf), [two])
        self.assertEqual(unframe(bytearray(b"\xff\x02\x00\x01xyz" + frame(two))), [two])

    def test_mdns_names_with_umlauts(self):
        self.assertEqual(manager.unescape_avahi(r"AB12\064K\195\188che\032\124\032Dr\.\032No"), "AB12@Küche | Dr. No")

    def test_alac_frame_keeps_the_samples(self):
        pcm = array.array("h", range(-352, 352)).tobytes()
        big_endian = array.array("h", pcm)
        big_endian.byteswap()
        self.assertEqual(unpack_alac(manager.AirPlaySender.alac_frame(pcm)), big_endian.tobytes())

    def test_only_web_images_are_fetched(self):
        with tempfile.NamedTemporaryFile(suffix=".jpg") as f:
            f.write(b"\xff\xd8\xff")
            f.flush()
            self.assertIsNone(manager.fetch_image("file://" + f.name))


class BridgeTest(unittest.TestCase):
    route = "airplay"
    options: dict = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name in ("OPTIONS_FILE", "TARGETS_FILE", "CLEANUP_FILE"):
            setattr(manager, name, os.path.join(self.tmp.name, name.split("_")[0].lower() + ".json"))
        manager.RUN_DIR = os.path.join(self.tmp.name, "run")
        self.ma = FakeMA(manager)
        self.addCleanup(lambda: self.ma.close())
        self.write_options()
        self.mgr = self.new_manager()

    def write_options(self, **extra):
        manager.save_json(manager.OPTIONS_FILE, {
            "ma_url": f"http://127.0.0.1:{self.ma.port}", "ma_token": fakes.TOKEN, "audio_route": self.route,
            "stop_after": 1, **self.options, **extra})

    def new_manager(self) -> manager.Manager:
        mgr = manager.Manager()
        self.addCleanup(mgr.shutdown)
        return mgr

    def maintain(self, mgr=None):
        threading.Thread(target=(mgr or self.mgr).maintain, daemon=True).start()

    def saved(self) -> dict:
        return {t["player_id"]: t for t in manager.load_json(manager.TARGETS_FILE, [])}

    def device(self, player_id: str, mgr=None):
        t = (mgr or self.mgr).targets[player_id]
        wait_for(lambda: t.control.connected and FakeTidal(t).commands("startService"), what="the Tidal program")
        return t, FakeTidal(t)

    def restart_ma(self):
        """MA comes back on the same port with the same settings."""
        old = self.ma
        self.ma = FakeMA(manager, port=old.port)
        self.ma.players, self.ma.providers = old.players, old.providers
        if AP in old.providers:
            self.ma.sync_receivers()


class AirPlaySettings(BridgeTest):
    def test_a_failed_read_never_drops_other_players(self):
        self.ma.add_airplay(["bath", "office"])
        self.ma.fail["config/providers/get_value"] = 1
        with self.assertRaises(RuntimeError):
            self.mgr.set_selection({"p1": "Küche"})
        self.assertEqual(self.ma.airplay_players, ["bath", "office"])
        self.assertEqual(self.ma.count("config/providers/save"), 0)
        self.mgr.set_selection({"p1": "Küche"})
        self.assertEqual(self.ma.airplay_players, ["bath", "office", "p1"])

    def test_selection_is_one_change_and_leaves_the_users_players(self):
        self.ma.add_airplay(["p3"])
        self.mgr.set_selection({"p1": "Küche", "p3": "Büro"})
        self.assertEqual(self.ma.airplay_players, ["p3", "p1"])
        self.assertEqual(self.ma.count("config/providers/save"), 1)
        self.mgr.set_selection({"p2": "Bad"})
        self.assertEqual(self.ma.airplay_players, ["p3", "p2"])  # p3 was there before us, so it stays
        self.assertEqual(self.ma.count("config/providers/save"), 2)
        self.assertEqual(list(self.saved()), ["p2"])

    def test_plugin_setup(self):
        for asks in (True, False):  # MA 2.11 and newer, MA 2.10
            with self.subTest(asks_for_players=asks):
                self.ma.providers.clear()
                self.ma.asks_for_players = asks
                with self.assertRaises(manager.AirPlayReceiverMissing):
                    self.mgr.set_selection({"p1": "Küche"})
                self.mgr.setup_airplay()
                self.assertEqual((self.ma.airplay_players, self.ma.flows), ([], {}))
                self.mgr.setup_airplay()  # nothing to do any more

    def test_plugin_that_is_not_running(self):
        self.ma.add_airplay(["p1"])
        self.ma.providers[AP]["loaded"] = False
        with self.assertRaisesRegex(RuntimeError, "isn't running"):
            self.mgr.setup_airplay()

    def test_unknown_setup_step_is_not_left_open(self):
        self.ma.do_config_flows_submit = lambda flow_id, values: {"type": "external", "step_id": "login"}
        with self.assertRaisesRegex(RuntimeError, "login"):
            self.mgr.setup_airplay()
        self.assertEqual(self.ma.flows, {})

    def test_ma_away_is_not_a_missing_plugin(self):
        self.ma.close()
        with self.assertRaises(RuntimeError) as caught:
            self.mgr.set_selection({"p1": "Küche"})
        self.assertNotIsInstance(caught.exception, manager.AirPlayReceiverMissing)

    def test_understandable_errors(self):
        self.ma.html = True
        with self.assertRaisesRegex(RuntimeError, "ma_url"):
            self.mgr.ma.players()
        self.ma.html, self.mgr.ma.token = False, "old"
        with self.assertRaisesRegex(RuntimeError, "token"):
            self.mgr.ma.players()

    def test_only_players_that_can_play(self):
        self.ma.players["l"] = FakeMA.player("l", "Lampe", type="light")
        self.ma.players["g"] = FakeMA.player("g", "Alle", type="group")
        self.assertEqual([p["player_id"] for p in self.mgr.ma.players()], ["g", "p2", "p3", "p1"])

    def test_removed_while_ma_is_away(self):
        self.ma.add_airplay(["p3"])
        self.mgr.set_selection({"p1": "Küche"})
        self.ma.close()
        self.mgr.set_selection({})
        self.assertEqual(self.saved(), {})
        self.assertEqual(self.ma.airplay_players, ["p3", "p1"])
        self.restart_ma()
        mgr = self.new_manager()  # also after the add-on itself was restarted
        mgr.restore()
        self.maintain(mgr)
        wait_for(lambda: self.ma.airplay_players == ["p3"], what="the clean-up in MA")

    def test_too_many_devices(self):
        self.ma.add_airplay([])
        with self.assertRaisesRegex(RuntimeError, "at most 10"):
            self.mgr.set_selection({f"x{i}": str(i) for i in range(11)})
        self.assertEqual(self.ma.airplay_players, [])


class Startup(BridgeTest):
    def test_ma_starts_later(self):
        self.ma.add_airplay(["p3"])
        self.ma.close()
        manager.save_json(manager.TARGETS_FILE, [{"player_id": "p1", "name": "Küche", "slot": 0, "route": "airplay"}])
        self.mgr.restore()
        self.maintain()
        self.device("p1")  # visible in Tidal although MA isn't there yet
        wait_for(lambda: "cannot reach" in self.mgr.targets["p1"].status()["error"], what="the error")
        self.restart_ma()
        wait_for(lambda: self.ma.airplay_players == ["p3", "p1"], what="the receiver in MA")
        wait_for(lambda: self.mgr.targets["p1"].status()["error"] == "", what="the error to go")
        self.assertTrue(self.saved()["p1"]["airplay_added"])

    def test_switch_from_vban_to_airplay(self):
        self.ma.add_airplay([])
        self.ma.providers["vban6990"] = {"domain": "vban_receiver", "loaded": True, "values": {}}
        manager.save_json(manager.TARGETS_FILE, [
            {"player_id": "p1", "name": "Küche", "slot": 0, "route": "vban", "vban_id": "vban6990"}])
        self.mgr.restore()
        self.maintain()
        wait_for(lambda: self.ma.airplay_players == ["p1"] and not self.ma.vban(), what="the switch")
        self.assertIsNone(wait_for(lambda: self.saved().get("p1"))["vban_id"])

    def test_renamed_and_merged_player(self):
        self.ma.add_airplay([])
        self.mgr.set_selection({"p1": "Küche"})
        t, _ = self.device("p1")
        first = t._proc.pid
        self.ma.players["n1"] = {**self.ma.players.pop("p1"), "player_id": "n1", "legacy_ids": ["p1"],
                                 "display_name": "Kochen", "name": "Kochen"}
        self.maintain()
        wait_for(lambda: self.saved()["p1"]["name"] == "Kochen", what="the new name")
        wait_for(lambda: t._proc.pid != first and "Kochen" in t._proc.args, what="the restarted program")
        self.assertIs(self.mgr.target_of("n1"), t)
        self.assertEqual([p["enabled"] for p in self.mgr.overview()["players"] if p["name"] == "Kochen"], [True])
        self.mgr.set_selection({"n1": "Kochen"})  # what the page sends now
        self.assertEqual(list(self.mgr.targets), ["p1"])

    def test_stop_signal(self):
        self.ma.add_airplay(["p1"])
        manager.save_json(manager.TARGETS_FILE, [{"player_id": "p1", "name": "Küche", "slot": 0, "route": "airplay"}])
        env = {**os.environ, "BRIDGE_DATA": self.tmp.name, "BRIDGE_RUN": manager.RUN_DIR, "BRIDGE_WEB_PORT": "0",
               "PYTHONPATH": os.pathsep.join(sys.path[:2]), "SUPERVISOR_TOKEN": "secret",
               "BRIDGE_HA_WS": "ws://127.0.0.1:9/"}
        proc = subprocess.Popen([sys.executable, "-c", "import fakes, manager; fakes.use_fake_tidal(manager); manager.main()"],
                                env=env, stdout=subprocess.DEVNULL)
        self.addCleanup(proc.kill)
        tidal = FakeTidal(self.mgr_target("p1"))
        wait_for(lambda: tidal.commands("startService"), what="the add-on")
        child = int(subprocess.check_output(["pgrep", "-P", str(proc.pid), "-f", "fake_tidal"]).split()[0])
        with open(f"/proc/{child}/environ", encoding="utf-8") as f:
            self.assertNotIn("secret", f.read())
        tidal.play()
        wait_for(lambda: self.ma.players["p1"]["playback_state"] == "playing", what="playback")
        began = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(9), 0)
        self.assertLess(time.monotonic() - began, 6)
        self.assertEqual(self.ma.players["p1"]["playback_state"], "idle")
        self.assertFalse(os.path.exists(f"/proc/{child}"))

    def mgr_target(self, player_id):
        return manager.Target(self.mgr, player_id, "", 0, None)


class Playing(BridgeTest):
    def setUp(self):
        super().setUp()
        self.ma.add_airplay([])
        self.mgr.set_selection({"p1": "Küche"})
        self.t, self.tidal = self.device("p1")

    @property
    def receiver(self):
        return self.ma.receivers["p1"]

    def playing(self, **song):
        self.tidal.play(**song)
        wait_for(lambda: self.ma.players["p1"]["playback_state"] == "playing" and self.receiver.packets, what="playback")

    def test_sound_arrives_complete(self):
        self.playing(hz=441)
        wait_for(lambda: len(self.receiver.packets) > 400, what="3 seconds of sound")
        packets = list(self.receiver.packets)
        for (seq, rtp, _), (seq2, rtp2, _) in zip(packets, packets[1:]):
            self.assertEqual(((seq2 - seq) & 0xFFFF, rtp2 - rtp), (1, 352))
        samples = array.array("h", b"".join(unpack_alac(p) for _, _, p in packets))
        samples.byteswap()
        left = samples[0::2]
        start = next(i for i, v in enumerate(left) if v) - 1  # the tone begins with a zero
        self.assertAlmostEqual(start / 44100, manager.AIRPLAY_START_SILENCE_SECONDS, delta=0.02)
        period = left[start:start + 100]
        self.assertGreater(max(period), 9000)
        whole = (len(left) - start) // 100
        self.assertEqual(sum(left[start + i * 100:start + i * 100 + 100] != period for i in range(whole)), 0)

    def test_song_info_length_and_position(self):
        self.playing(title="Lied", artist="Wir", album="Platte", duration=200_000)
        info = wait_for(lambda: self.receiver.of("SET_PARAMETER", "application/x-dmap"), what="song info")[-1]
        for tag, value in ((b"minm", "Lied"), (b"asar", "Wir"), (b"asal", "Platte")):
            self.assertIn(manager.dmap_tag(tag.decode(), value.encode()), info)
        self.assertIn(b"astm" + struct.pack(">II", 4, 200_000), info)

        def position():
            text = self.receiver.of("SET_PARAMETER", "text/parameters")[-1].decode()
            start, now, end = map(int, text.split(": ")[1].split("/"))
            return (now - start) / 44100, (end - start) / 44100
        self.assertLess(position()[0], 1)
        self.assertAlmostEqual(position()[1], 200, places=2)
        self.tidal.tell(command="notifyPlayerStatusChanged", playerState="PLAYING", progress=60_000)  # skipped ahead
        wait_for(lambda: abs(position()[0] - 58.5) < 1, what="the new position")

    def test_volume_both_ways(self):
        self.playing()
        wait_for(lambda: self.tidal.commands("setVolumeMute"), what="MA's volume")
        self.assertEqual(self.tidal.commands("setVolumeMute")[0]["volume"], {"level": 0.3, "mute": False})
        self.tidal.tell(command="setVolumeMute", volume={"level": 0.55, "mute": False})
        wait_for(lambda: self.ma.players["p1"]["volume_level"] == 55, what="Tidal's volume")
        self.assertEqual(self.ma.count("players/cmd/group_volume"), 0)

    def test_volume_of_a_group(self):
        self.ma.players["p1"].update(group_members=["p1", "p2"], group_volume=70)
        self.playing()
        wait_for(lambda: self.tidal.commands("setVolumeMute"), what="the group's volume")
        self.assertEqual(self.tidal.commands("setVolumeMute")[0]["volume"]["level"], 0.7)
        self.tidal.tell(command="setVolumeMute", volume={"level": 0.2, "mute": True})
        wait_for(lambda: self.ma.players["p1"]["group_volume_muted"], what="the group to mute")
        self.assertEqual(self.ma.players["p1"]["group_volume"], 20)
        self.assertEqual(self.ma.players["p1"]["volume_level"], 30)

    def test_volume_of_only_the_leader(self):
        self.mgr.options["group_volume"] = False
        self.ma.players["p1"].update(group_members=["p1", "p2"], group_volume=70)
        self.playing()
        wait_for(lambda: self.tidal.commands("setVolumeMute"), what="the player's own volume")
        self.assertEqual(self.tidal.commands("setVolumeMute")[0]["volume"]["level"], 0.3)
        self.tidal.tell(command="setVolumeMute", volume={"level": 0.2, "mute": True})
        wait_for(lambda: self.ma.players["p1"]["volume_muted"], what="the player to mute")
        self.assertEqual(self.ma.players["p1"]["volume_level"], 20)
        self.assertFalse(self.ma.players["p1"]["group_volume_muted"])
        self.assertEqual(self.ma.count("players/cmd/group_volume"), 0)

    def test_player_without_volume(self):
        self.ma.players["p1"].update(volume_control="none", volume_level=None, group_volume=0)
        self.playing()
        time.sleep(0.8)
        self.assertEqual(self.tidal.commands("setVolumeMute"), [])

    def test_silence_stops_the_player(self):
        self.playing()
        self.tidal.pause()
        self.tidal.tell(command="notifyPlayerStatusChanged", playerState="IDLE")  # the app let go of the device
        wait_for(lambda: self.ma.players["p1"]["playback_state"] == "idle", what="the stop")
        wait_for(lambda: self.t.state == "ready")
        self.assertTrue(self.receiver.of("TEARDOWN"))

    def test_pause_and_go_on(self):
        self.playing(hz=441)
        time.sleep(0.5)
        self.tidal.pause()
        wait_for(lambda: self.ma.players["p1"]["playback_state"] == "paused", what="the pause in MA")
        self.assertEqual(self.t.status()["state"], "paused")
        count, last = len(self.receiver.packets), self.receiver.packets[-1]
        music = [any(unpack_alac(p)) for _, _, p in self.receiver.packets]
        self.assertGreater(len(music) - music[::-1].index(True), 0)
        self.assertGreater(music[::-1].index(True) * 352 / 44100, 1.2)  # the music got through before the flush
        time.sleep(1.5)  # longer than stop_after
        self.assertEqual(len(self.receiver.packets), count)
        self.assertEqual(self.t.state, "paused")
        self.tidal._do(do="resume")
        wait_for(lambda: len(self.receiver.packets) > count + 20, what="more music")
        seq, rtp, _ = self.receiver.packets[count]
        self.assertEqual(seq, (last[0] + 1) & 0xFFFF)
        self.assertAlmostEqual((rtp - last[1]) / 44100, 1.6, delta=0.8)  # the clock went on
        self.assertEqual((self.t.state, len(self.receiver.of("ANNOUNCE"))), ("playing", 1))

    def test_pause_with_an_older_ma(self):
        self.ma.knows_pause = False
        self.t._stop.wait = lambda seconds, wait=self.t._stop.wait: wait(min(seconds, 0.3))
        self.playing()
        self.tidal.pause()
        wait_for(lambda: self.ma.players["p1"]["playback_state"] == "idle", what="the stop")

    def test_new_settings_while_playing(self):
        """Changing the selection restarts MA's receivers: Tidal must play on."""
        self.playing()
        manager.AIRPLAY_RETRY_SECONDS, before = 2, manager.AIRPLAY_RETRY_SECONDS
        self.addCleanup(setattr, manager, "AIRPLAY_RETRY_SECONDS", before)
        time.sleep(0.6)  # past RELEASE_GRACE_SECONDS
        self.ma.receivers["p1"].close()  # gone for longer than two polls
        self.ma.players["p1"].update(playback_state="idle", active_source="p1")
        time.sleep(1)
        self.ma.sync_receivers()
        wait_for(lambda: self.ma.players["p1"]["playback_state"] == "playing", what="the new session")
        self.assertEqual(self.tidal.commands("pause"), [])

    def test_other_music_is_not_stopped(self):
        self.playing()
        self.tidal.pause()
        self.ma.players["p1"].update(playback_state="playing", active_source="radio")
        self.t.control.connected = False  # as with tidal_controls off: nobody notices the change
        wait_for(lambda: self.t.state == "ready", what="the end of the pause")
        time.sleep(0.3)
        self.assertEqual(self.ma.players["p1"]["playback_state"], "playing")

    def test_switch_to_a_group_with_this_speaker(self):
        self.playing()
        self.tidal.pause()  # the app moved on to the group "p9", which p1 is part of
        self.ma.players["p1"].update(playback_state="playing", active_source=f"{AP}://audio_source/p9")
        wait_for(lambda: self.t.state == "ready", what="the end of the pause")
        time.sleep(0.3)
        self.assertEqual(self.ma.players["p1"]["playback_state"], "playing")

    def test_receiver_restart_while_playing(self):
        self.playing()
        self.ma.sync_receivers()
        wait_for(lambda: len(self.receiver.packets) > 50, what="sound after the restart")
        self.assertEqual(self.t.state, "playing")

    def test_program_crash(self):
        first = self.t._proc.pid
        self.tidal.crash()
        self.t._stop.wait = lambda seconds, wait=self.t._stop.wait: wait(min(seconds, 0.3))
        wait_for(lambda: self.t._proc.pid != first and self.t.control.connected, 15, what="the restart")
        wait_for(lambda: self.tidal.commands("startService"), what="the new program")
        self.playing()

    def test_unknown_message_does_no_harm(self):
        self.tidal.tell(command="notifyMediaChanged", mediaInfo={"metadata": {"title": "x", "artists": 5, "images": 7}})
        self.tidal.tell(command="setVolumeMute", volume=[1])
        self.playing()

    def test_buttons(self):
        press = self.t.control.on_ha_button
        self.assertFalse(press("media_play"))  # Tidal was never used here
        self.playing()
        self.assertTrue(press("media_next_track"))
        wait_for(lambda: self.tidal.commands("next"))
        self.assertTrue(press("media_pause"))
        wait_for(lambda: self.t.control.tidal_state == "PAUSED")
        wait_for(lambda: self.t.state == "paused", what="the pause")
        time.sleep(1.2)  # longer than stop_after
        self.assertEqual(self.t.state, "paused")  # held, so that play can resume it
        self.assertTrue(press("media_play"))
        wait_for(lambda: self.t.control.tidal_state == "PLAYING")

    def ma_presses(self, button: str, token: str | None = None) -> int:
        """Send a button the way MA's AirPlay Receiver does, and return the HTTP status."""
        if not self.mgr.remote.server:
            self.mgr.remote.serve("127.0.0.1")
        session = [h for m, h, _ in self.receiver.requests if m == "SETUP"][-1]
        self.assertEqual(session["dacp-id"], self.mgr.remote.dacp_id)
        port = self.mgr.remote.server.server_address[1]
        req = urllib.request.Request(f"http://127.0.0.1:{port}/ctrl-int/1/{button}",
                                     headers={"Active-Remote": token or session["active-remote"]})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status
        except urllib.error.HTTPError as err:
            with err:
                return err.code

    def test_buttons_passed_on_by_ma(self):
        self.playing()
        for button, command in (("nextitem", "next"), ("previtem", "previous")):
            self.assertEqual(self.ma_presses(button), 204)
            wait_for(lambda: self.tidal.commands(command), what=command)
        self.assertEqual(self.ma_presses("pause"), 204)
        wait_for(lambda: self.t.state == "paused", what="the pause")
        time.sleep(1.2)  # longer than stop_after
        self.assertEqual(self.t.state, "paused")
        self.assertEqual(self.ma_presses("playpause"), 204)
        wait_for(lambda: self.t.control.tidal_state == "PLAYING", what="Tidal to go on")
        self.assertEqual([len(self.tidal.commands(c)) for c in ("next", "previous", "pause", "play")], [1, 1, 1, 1])

    def test_play_from_ma_after_a_pause_in_the_app(self):
        self.playing()
        self.tidal.pause()
        wait_for(lambda: self.t.state == "paused", what="the pause")
        self.assertEqual(self.ma_presses("play"), 204)
        wait_for(lambda: self.tidal.commands("play"))

    def test_a_press_that_arrives_from_both_sides_counts_once(self):
        self.playing()
        press = self.t.control.on_ha_button
        self.assertTrue(press("media_next_track"))
        self.assertEqual(self.ma_presses("nextitem"), 204)
        self.assertEqual(self.ma_presses("previtem"), 204)
        self.assertTrue(press("media_previous_track"))
        wait_for(lambda: self.tidal.commands("next") and self.tidal.commands("previous"))
        # twice quickly means twice
        for _ in range(2):
            self.assertTrue(press("media_next_track"))
        for _ in range(2):
            self.assertEqual(self.ma_presses("nextitem"), 204)
        time.sleep(0.3)
        self.assertEqual((len(self.tidal.commands("next")), len(self.tidal.commands("previous"))), (3, 1))

    def test_play_pause_from_both_sides_does_not_undo_itself(self):
        self.playing()
        self.assertEqual(self.ma_presses("pause"), 204)
        wait_for(lambda: self.t.control.tidal_state == "PAUSED")
        self.assertTrue(self.t.control.on_ha_button("media_play_pause"))  # the same press, seen a moment later
        self.t.control.presses.clear()
        self.assertTrue(self.t.control.on_ha_button("media_play_pause"))
        wait_for(lambda: self.t.control.tidal_state == "PLAYING")
        self.assertEqual(self.ma_presses("pause"), 204)  # MA still took it for playing
        time.sleep(0.3)
        self.assertEqual([len(self.tidal.commands(c)) for c in ("pause", "play")], [1, 1])

    def test_two_presses_on_a_speaker_count_twice(self):
        self.playing()
        self.ma_presses("nextitem")
        self.ma_presses("nextitem")
        wait_for(lambda: len(self.tidal.commands("next")) == 2, what="both")

    def test_ma_buttons_need_an_open_session(self):
        self.playing()
        self.assertEqual(self.ma_presses("nextitem", token="1"), 403)
        self.assertEqual(self.ma_presses("shutdown"), 404)
        self.tidal.pause()
        self.t.control.on_ha_button("media_stop")
        wait_for(lambda: self.t.state == "ready", what="the stream to end")
        self.assertEqual(self.ma_presses("nextitem"), 403)
        self.assertEqual(self.tidal.commands("next"), [])

    def test_stop_button_ends_the_connection(self):
        press = self.t.control.on_ha_button
        self.assertFalse(press("media_stop"))  # Tidal was never used here
        self.playing()
        self.assertTrue(press("media_stop"))
        wait_for(lambda: self.tidal.commands("revokeResources"))
        self.assertEqual(len(self.tidal.commands("pause")), 1)
        wait_for(lambda: self.t.control.tidal_state == "IDLE")
        wait_for(lambda: self.t.state == "ready", what="the stream to end")
        self.assertFalse(press("media_play"))  # nothing to resume
        self.assertFalse(press("media_stop"))
        self.playing()  # the app can connect again

    def test_stop_button_during_a_pause(self):
        self.playing()
        self.assertTrue(self.t.control.on_ha_button("media_pause"))
        wait_for(lambda: self.t.state == "paused", what="the pause")
        self.assertTrue(self.t.control.on_ha_button("media_stop"))
        wait_for(lambda: self.tidal.commands("revokeResources"))
        self.assertEqual(len(self.tidal.commands("pause")), 1)  # not paused a second time
        wait_for(lambda: self.t.state == "ready", what="the stream to end")

    def test_stop_button_for_other_music(self):
        self.playing()
        self.assertTrue(self.t.control.on_ha_button("media_pause"))
        wait_for(lambda: self.t.control.tidal_state == "PAUSED")
        self.ma.players["p1"].update(playback_state="playing", active_source="radio")
        self.assertFalse(self.t.control.on_ha_button("media_stop"))
        self.assertEqual(self.tidal.commands("revokeResources"), [])

    def test_buttons_for_other_music(self):
        self.playing()
        self.assertTrue(self.t.control.on_ha_button("media_pause"))
        wait_for(lambda: self.t.control.tidal_state == "PAUSED")
        self.ma.players["p1"].update(playback_state="playing", active_source="radio")
        self.assertFalse(self.t.control.on_ha_button("media_play_pause"))  # before the bridge noticed by itself
        wait_for(lambda: self.t.released, what="the bridge to notice")
        self.assertFalse(self.t.control.on_ha_button("media_play_pause"))
        self.assertEqual(self.tidal.commands("play"), [])

    def test_buttons_right_after_boot(self):
        real = manager.time
        try:  # time.monotonic() starts at 0 when the machine boots
            manager.time = type("T", (), {"monotonic": staticmethod(lambda: 100.0), "sleep": real.sleep, "time": real.time,
                                          "time_ns": real.time_ns})
            self.assertFalse(self.t.control.on_ha_button("media_play"))
        finally:
            manager.time = real


class Vban(BridgeTest):
    route = "vban"

    def test_receivers_are_created_and_removed(self):
        self.mgr.set_selection({"p1": "Küche", "p2": "Bad"})
        self.assertEqual(self.ma.vban(), ["vban6990", "vban6991"])
        self.assertEqual(self.ma.providers["vban6990"]["values"]["sender_host"], "127.0.0.1")
        self.mgr.set_selection({"p2": "Bad"})
        self.assertEqual(self.ma.vban(), ["vban6991"])

    def test_receivers_that_are_still_loading_are_not_created_again(self):
        self.mgr.set_selection({"p1": "Küche"})
        self.ma.providers["vban6990"]["loaded"] = False
        mgr = self.new_manager()
        self.mgr.shutdown()
        mgr.restore()
        self.maintain(mgr)
        wait_for(lambda: not mgr.targets["p1"].setup_pending)
        self.assertEqual(self.ma.vban(), ["vban6990"])

    def test_deleted_receiver_is_created_again(self):
        self.mgr.set_selection({"p1": "Küche"})
        self.ma.providers.clear()
        mgr = self.new_manager()
        self.mgr.shutdown()
        mgr.restore()
        self.maintain(mgr)
        wait_for(lambda: self.ma.vban() == ["vban6990"], what="the receiver")

    def test_second_receiver_fails(self):
        real = self.ma.do_config_flows_submit

        def submit(flow_id, values):
            if values["bind_port"] == 6991:
                return {"type": "form", "step_id": "user", "errors": {"bind_port": "in use"}}
            return real(flow_id, values)
        self.ma.do_config_flows_submit = submit
        with self.assertRaisesRegex(RuntimeError, "in use"):
            self.mgr.set_selection({"p1": "Küche", "p2": "Bad"})
        self.assertEqual((self.ma.vban(), list(self.saved())), (["vban6990"], ["p1"]))
        self.assertEqual(self.ma.flows, {})

    def test_playing(self):
        self.mgr.set_selection({"p1": "Küche"})
        _, tidal = self.device("p1")
        tidal.play()
        wait_for(lambda: self.ma.players["p1"]["active_source"] == "vban6990", what="playback")
        tidal.pause()
        wait_for(lambda: self.ma.players["p1"]["playback_state"] == "idle", what="the stop")


class Page(BridgeTest):
    def setUp(self):
        super().setUp()
        self.web = ThreadingHTTPServer(("127.0.0.1", 0), manager.make_handler(self.mgr))
        threading.Thread(target=self.web.serve_forever, daemon=True).start()
        self.addCleanup(self.web.server_close)
        self.addCleanup(self.web.shutdown)

    def request(self, path: str, data=None):
        url = f"http://127.0.0.1:{self.web.server_address[1]}{path}"
        body = None if data is None else json.dumps(data).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, body), timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()

    def test_select_with_plugin_setup(self):
        choice = {"players": [{"player_id": "p1", "name": "Küche"}]}
        code, body = self.request("/api/selection", choice)
        self.assertEqual((code, json.loads(body)["need_airplay"]), (409, True))
        self.assertEqual(self.request("/api/setup_airplay", {})[0], 200)
        self.assertEqual(self.request("/api/selection", choice)[0], 200)
        self.assertEqual(self.ma.airplay_players, ["p1"])
        players = {p["player_id"]: p for p in json.loads(self.request("/api/players")[1])["players"]}
        self.assertEqual((players["p1"]["enabled"], players["p2"]["enabled"]), (True, False))
        self.assertIn(b"<title>Tidal Connect</title>", self.request("/")[1])

    def test_overview_of_several_devices(self):
        self.ma.add_airplay([])
        self.mgr.set_selection({"p1": "Küche", "p2": "Bad"})
        del self.ma.players["p2"]
        data = json.loads(self.request("/api/players")[1])
        self.assertEqual({p["player_id"]: (p["enabled"], p["available"]) for p in data["players"]},
                         {"p1": (True, True), "p2": (True, False), "p3": (False, True)})
        self.assertEqual(len({p["port"] for p in data["players"] if p["enabled"]}), 2)

    def test_bad_requests(self):
        self.assertEqual(self.request("/api/selection", {})[0], 400)
        self.assertEqual(self.request("/api/nothing", {})[0], 404)


del BridgeTest  # only a base class

if __name__ == "__main__":
    unittest.main()
