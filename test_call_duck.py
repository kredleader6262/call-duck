"""Offline regression tests. No service, real mixer writes or HTTP requests."""
import asyncio
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import call_duck as c
import call_duck_overlay as overlay
import call_duck_share as share
import call_duck_spotify as spotify
import call_duck_viz as viz


def finished(result):
    future = Future()
    future.set_result(result)
    return future


class Service(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "state.json"
        self.actions = []
        self.levels = {}
        self.t = 0
        self.clock = NS(monotonic=lambda: self.t, time=lambda: self.t + 100, sleep=self.sleep)
        self.writer = Mock(set=self.write, lagging=lambda **kw: None)
        self.media = Mock(submit=self.submit, err=None)
        self.reload_settings = c.reload_settings
        self.enterContext(patch.multiple(
            c, call=c.Call(), ducks={}, detector=c.Detector(), writer=self.writer,
            time=self.clock, save_state=c.save_state, STATE_PATH=self.state, audio=self,
            media=self.media, sharer=None, mic=NS(poll=lambda now: self.users(now)),
            reload_settings=Mock(), reload_apps=Mock(), publish=Mock(), poll_commands=Mock(),
            settings=dict(share.SERVICE_DEFAULTS, amount=.75, targets="media"),
            stop_requested=lambda: self.stopping))
        self.stopping = False
        self.users = lambda t: {("exe", "linkus.exe")} if t < 6 else set()
        self.ids = lambda t: ["s"]
        self.fail = False

    @property
    def latest(self):
        if self.fail:
            return 0, [], "simulated outage"
        app = c.apps.by_exe("spotify.exe")
        return self.t + .001, [c.Sess("dev", "spotify.exe", "spotify.exe", app, "media", sid,
                                      1, .1, self.levels.get(sid, 1), object()) for sid in self.ids(self.t)], None

    def submit(self, action, arg):
        self.actions.append((self.t, action))
        if action == "pause":
            return finished([x for x in ("Spotify", "MSEdge") if c.spec_matches(arg, x)])
        return finished(arg)

    def write(self, sid, ctl, level, name, verify):
        self.levels[sid] = level
        return finished(True) if verify else None

    def sleep(self, delay):
        self.t = round(self.t + delay, 3)
        if self.t > self.end:
            raise StopIteration

    def simulate(self, end=13):
        self.end = end
        with self.assertRaises(StopIteration):
            c.run_loop(0)

    def test_volume_after_missing_scan(self):
        self.ids = lambda t: [] if t == 2.75 else ["s"]
        self.simulate()
        self.assertEqual(self.levels["s"], 1)
        self.assertFalse(c.ducks)

    def test_overlapping_calls(self):
        self.users = lambda t: {("exe", name) for name, start, end in
                                [("linkus.exe", 0, 4), ("zoom.exe", 3, 6)] if start <= t < end}
        self.simulate()
        starts = [args.args[1] for args in c.publish.call_args_list]
        self.assertNotIn("restoring", starts[:36])
        self.assertEqual(self.levels["s"], 1)

    def test_back_to_back_calls(self):
        self.users = lambda t: {("exe", "linkus.exe")} if t < 2 or 5.5 <= t < 8 else set()
        self.simulate(16)
        self.assertEqual(self.levels["s"], 1)

    def test_failed_final_write_and_readback(self):
        vol = Mock()
        ctl = Mock(QueryInterface=Mock(return_value=vol))
        writer = c.VolumeWriter()
        vol.SetMasterVolume.side_effect = OSError("failed")
        self.assertFalse(writer.set("s", ctl, 1, "test", True).result(2))
        vol.SetMasterVolume.side_effect = None
        vol.GetMasterVolume.return_value = .25
        self.assertFalse(writer.set("s", ctl, 1, "test", True).result(2))
        d = c.Duck("s", "test", 1, .25, ctl, restoring=True, receipt=finished(False))
        c.ducks["s"] = d
        c.step_fades(0)
        c.save_state()
        self.assertIn("s", json.loads(self.state.read_text())["ducks"])
        c.step_fades(1)
        c.step_fades(2)
        self.assertFalse(c.ducks)

    def test_session_returns_after_call(self):
        self.ids = lambda t: [] if 3 <= t < 10 else ["s"]
        self.simulate(14)
        self.assertEqual(self.levels["s"], 1)

    def test_pause_recovery(self):
        c.call = c.Call(active=True, mode="pause", paused={"Spotify"})
        c.save_state()
        c.call = c.Call()
        c.load_state()
        self.simulate()
        self.assertEqual(c.call.mode, "pause")
        self.assertFalse(self.levels)
        self.assertEqual([t for t, a in self.actions if a == "play"], [9])

    def test_mic_gap(self):
        self.users = lambda t: {("exe", "msedge.exe")} if t < 3 or 4 <= t < 6 else set()
        self.simulate()
        self.assertEqual(self.actions, [(.75, "pause"), (9, "play")])

    def test_new_player_during_full_mute(self):
        c.settings["amount"] = 1
        self.ids = lambda t: ["s"] if t < 4 else ["s", "new"]
        self.simulate()
        self.assertEqual([t for t, a in self.actions if a == "play"], [9])

    def test_partial_resume(self):
        c.call.paused = {"a", "b"}
        c.call.pending = finished(["a"])
        c.call.pending_set = frozenset(c.call.paused)
        c.call.pending_kind = "play"
        c.media_reconcile(None)
        self.assertEqual(c.call.paused, {"b"})
        self.t = 3
        c.media_reconcile(None)
        c.media_reconcile(None)
        self.assertFalse(c.call.paused)

    def test_watchdog_ignores_only_stuck_source(self):
        stuck = {("exe", "linkus.exe")}
        c.detector.update(0, [], stuck)
        active = c.detector.update(c.MAX_CALL_S + 1, [], stuck | {("exe", "zoom.exe")})
        self.assertEqual(list(active), ["Zoom"])
        self.assertFalse(c.detector.update(c.MAX_CALL_S + 6, [], stuck))
        c.detector.update(c.MAX_CALL_S + 7, [], set())
        self.assertTrue(c.detector.update(c.MAX_CALL_S + 8, [], stuck))

    def test_stop_with_no_audio(self):
        self.stopping = self.fail = True
        c.ducks["s"] = c.Duck("s", "test", 1, .25)
        self.end = 8
        c.run_loop(0)
        self.assertLess(self.t, 7)
        self.assertIn("s", c.ducks)

    def test_normal_ducking_and_release(self):
        self.simulate()
        self.assertEqual(self.levels["s"], 1)
        self.assertTrue(any(args.args[1] == "ducked" for args in c.publish.call_args_list))
        self.assertEqual(c.publish.call_args.args[1], "idle")

    def test_corrupt_files(self):
        self.state.write_text("[]")
        with patch.object(c, "SETTINGS_PATH", self.state), patch.object(c, "settings_err", None):
            self.reload_settings()
            self.assertTrue(c.settings_err)
            self.assertEqual(c.settings["amount"], .75)
        c.load_state()
        with self.assertRaises(ValueError):
            share.service_settings([])
        self.state.write_text('{"apps":5}')
        self.assertTrue(share.load_cfg(self.state)[1])
        self.assertIsInstance(overlay.load_json(self.state, overlay.DEFAULTS), dict)


class Integrations(unittest.TestCase):
    def test_browser_sessions(self):
        rows = [(dict(aumid="Edge", title=name, artist="", status=status), AsyncMock())
                for name, status in [("first", "playing"), ("other", "paused")]]
        keys = asyncio.run(c.playback(rows, "pause", ("only", ("edge",))))
        rows[0][0]["status"] = "paused"
        asyncio.run(c.playback(rows, "play", keys))
        rows[0][1].try_play_async.assert_awaited_once()
        rows[1][1].try_play_async.assert_not_awaited()
        self.assertFalse(asyncio.run(c.playback([rows[0], rows[0]], "play", keys)))

    def test_match(self):
        self.assertFalse(spotify.same_track("Home", "Ann", "Homecoming", ["Joanne"]))
        self.assertFalse(spotify.same_track("Home", "", "Home", ["Ann"]))
        self.assertFalse(spotify.same_track("Home", "Ann", "Home", ["Joanne"]))
        self.assertTrue(spotify.same_track("Home - 2020 Remaster", "Ann", "Home", ["Ann"]))

    def test_unlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            linker = spotify.SpotifyLinker(tmp)
            linker._mtime = 1
            linker._cache[("t", "a")] = {"url": "old"}
            self.assertFalse(linker.status()["linked"])
            self.assertFalse(linker._cache)

    def test_meta_before_first_frame(self):
        if viz.np is None:
            self.skipTest("optional numpy missing")
        analyzer = viz.Analyzer(lambda: None)
        kick = threading.Event()
        analyzer.subscribe = Mock()
        def wait(seq, timeout):
            if seq >= 0:
                kick.set()
                return None
            analyzer.meta = {"bands": 32}
            analyzer._emit({"live": True})
            return analyzer._frame
        analyzer.wait = wait
        owner = Mock(viz=analyzer, cfg={"viz": True, "token": "test"})
        owner.viz_open.return_value = kick
        owner._srv = Mock(owner=owner)
        handler = Mock(client_address=("localhost", 0), server=owner._srv, wfile=io.BytesIO())
        share._Handler._stream_viz(handler, "test")
        data = handler.wfile.getvalue()
        self.assertLess(data.index(b"event: meta"), data.index(b'"live":true'))

    def test_wheel_then_menu(self):
        o = overlay.Overlay.__new__(overlay.Overlay)
        o.svc_cfg, o.svc, o.msg = dict(overlay.SVC_DEFAULTS), Mock(busy=None), None
        o.root, o._save_job, o.render = Mock(), None, Mock()
        for key in ("v_amount", "v_vis", "v_share", "v_mode", "v_targets", "menu", "svc_menu", "amount_index"):
            setattr(o, key, Mock())
        with tempfile.TemporaryDirectory() as tmp, patch.object(overlay, "SVC_SETTINGS", Path(tmp) / "s.json"):
            o.on_wheel(NS(delta=120))
            intended = o.svc_cfg["amount"]
            o.refresh_menu()
            self.assertEqual(o.svc_cfg["amount"], intended)

    def test_reject_obsolete_option(self):
        app = Path(c.__file__)
        result = subprocess.run([sys.executable, "-B", str(app), "--bench-quick"],
                                capture_output=True, timeout=10)
        self.assertIn(b"Unknown option", result.stderr)
