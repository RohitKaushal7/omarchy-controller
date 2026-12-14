"""Rumble: the kernel ABI, patterns, their timing, the config, and when the
daemon plays what. No pad is touched: motors are fakes, and the one real
ioctl path is checked against a mocked fcntl."""

from __future__ import annotations

import ctypes
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import ROOT  # noqa: F401
from padd import cli, haptics, linux
from padd import daemon as padd_daemon
from padd.config import Action, Config, ConfigError, load_or_off, switched_off
from padd.haptics import DETENT, FEEDBACK, FEEDBACK_RANK, HOLD, REQUESTED, Haptics, Motor, Pulse
from padd.pad import TEST_MARK
from padd.resolver import Effect


class FakeMotor:
    def __init__(self, fail: bool = False):
        self.pulses: list[tuple[float, float, int]] = []
        self.stops = 0
        self.broken = False
        self.fail = fail

    def pulse(self, strong, weak, ms):
        if self.fail:
            self.broken = True
            raise OSError(5, "Input/output error")
        self.pulses.append((round(strong, 3), round(weak, 3), ms))

    def stop(self):
        self.stops += 1


class TestABI(unittest.TestCase):
    @unittest.skipUnless(ctypes.sizeof(ctypes.c_void_p) == 8, "64-bit layout")
    def test_ff_effect_matches_the_kernel_on_64_bit(self):
        self.assertEqual(ctypes.sizeof(haptics.FFEffect), 48)
        self.assertEqual(haptics.FFEffect.replay.offset, 10)
        self.assertEqual(haptics.FFEffect.u.offset, 16)
        self.assertEqual(haptics.EVIOCSFF, 0x40304580)
        self.assertEqual(haptics.EVIOCRMFF, 0x40044581)

    def test_a_pulse_uploads_one_slot_and_plays_it(self):
        calls = []

        def ioctl(fd, request, arg):
            if request == haptics.EVIOCSFF:
                effect = haptics.FFEffect.from_buffer(arg)
                calls.append(("upload", effect.id, effect.type, effect.replay.length,
                              effect.u.rumble.strong_magnitude, effect.u.rumble.weak_magnitude))
                if effect.id < 0:
                    effect.id = 7  # the kernel picks the slot
            else:
                calls.append(("remove", arg))
            return 0

        writes = []
        with mock.patch.object(haptics.fcntl, "ioctl", ioctl), \
                mock.patch.object(haptics.os, "write", lambda fd, data: writes.append(data) or len(data)):
            motor = Motor(3)
            motor.pulse(1.0, 0.5, 45)
            motor.pulse(0.0, 1.0, 9000)
            motor.release()
        self.assertEqual(calls[0], ("upload", -1, haptics.FF_RUMBLE, 45, 0xFFFF, 0x8000))
        self.assertEqual(calls[1][:2], ("upload", 7), "the slot is reused, never a new one per pulse")
        self.assertEqual(calls[1][3], haptics.MAX_PULSE_MS)
        self.assertEqual(calls[2], ("remove", 7))
        played = [list(linux.unpack_events(w))[0] for w in writes]
        self.assertEqual(played, [(haptics.EV_FF, 7, 1), (haptics.EV_FF, 7, 1), (haptics.EV_FF, 7, 0)])

    def test_a_pad_that_refuses_is_marked_broken(self):
        def ioctl(fd, request, arg):
            raise OSError(13, "Permission denied")

        with mock.patch.object(haptics.fcntl, "ioctl", ioctl):
            motor = Motor(3)
            with self.assertRaises(OSError):
                motor.pulse(1, 1, 10)
        self.assertTrue(motor.broken)


class TestPatterns(unittest.TestCase):
    def test_named_patterns(self):
        for name in ("tick", "tap", "double", "triple", "long", "buzz", "alert"):
            self.assertTrue(haptics.parse(name), name)
        self.assertEqual(len(haptics.parse("Triple")), 3)
        self.assertEqual(haptics.parse(" alert ")[-1].off, 0, "nothing trails the last pulse")

    def test_milliseconds_on_and_off(self):
        self.assertEqual(haptics.parse("200,100,300"),
                         [Pulse(1.0, 1.0, 200, 100), Pulse(1.0, 1.0, 300, 0)])
        self.assertEqual(haptics.parse("100, 50, 0, 50, 100"),
                         [Pulse(1.0, 1.0, 100, 100), Pulse(1.0, 1.0, 100, 0)], "a 0 ms pulse is a longer gap")

    def test_bad_patterns(self):
        for spec in ("", "rumble", "-5", "1.5", "200,x", "0", "0,100",
                     ",".join(["10"] * 21), "6000", "4000,1,4000,1,4000"):
            with self.assertRaises(haptics.PatternError, msg=spec):
                haptics.parse(spec)


class TestTiming(unittest.TestCase):
    def test_a_pattern_plays_pulse_by_pulse(self):
        motor = FakeMotor()
        h = Haptics(strength=0.5)
        self.assertTrue(h.play(haptics.parse("100,50,200"), REQUESTED, 10.0, [motor]))
        self.assertEqual(motor.pulses, [(0.5, 0.5, 100)], "the first pulse starts at once")
        self.assertAlmostEqual(h.next_deadline(), 10.15)
        h.tick(10.1, [motor])
        self.assertEqual(len(motor.pulses), 1, "not before its time")
        h.tick(10.15, [motor])
        self.assertEqual(motor.pulses[-1], (0.5, 0.5, 200))
        self.assertIsNone(h.next_deadline())

    def test_ranks(self):
        motor = FakeMotor()
        h = Haptics()
        h.play(haptics.parse("alert"), REQUESTED, 0.0, [motor])
        self.assertFalse(h.play(FEEDBACK["hold"], HOLD, 0.01, [motor]), "a hold tick does not cut a request")
        self.assertFalse(h.play(FEEDBACK["detent"], DETENT, 0.01, [motor]))
        self.assertTrue(h.play(haptics.parse("tap"), REQUESTED, 0.02, [motor]), "a newer request wins")
        self.assertFalse(h.play(FEEDBACK["detent"], DETENT, 0.03, [motor]), "the tap is still running")
        self.assertTrue(h.play(FEEDBACK["detent"], DETENT, 0.2, [motor]), "free again once it ends")
        self.assertTrue(h.play(FEEDBACK["failure"], FEEDBACK_RANK, 0.201, [motor]), "feedback cuts a detent")

    def test_nothing_to_play_on(self):
        h = Haptics()
        self.assertFalse(h.play(FEEDBACK["hold"], HOLD, 0.0, []))
        broken = FakeMotor()
        broken.broken = True
        self.assertFalse(h.play(FEEDBACK["hold"], HOLD, 0.0, [broken]))

    def test_one_pad_failing_leaves_the_others(self):
        bad, good = FakeMotor(fail=True), FakeMotor()
        h = Haptics()
        h.play(haptics.parse("double"), REQUESTED, 0.0, [bad, good])
        h.tick(1.0, [bad, good])
        self.assertTrue(bad.broken)
        self.assertEqual(len(good.pulses), 2)

    def test_stop(self):
        motor = FakeMotor()
        h = Haptics()
        h.play(haptics.parse("alert"), REQUESTED, 0.0, [motor])
        h.stop([motor])
        self.assertIsNone(h.next_deadline())
        self.assertEqual(motor.stops, 1)
        self.assertTrue(h.play(FEEDBACK["detent"], DETENT, 0.0, [motor]))


class TestConfig(unittest.TestCase):
    def test_defaults(self):
        config = Config({})
        self.assertEqual(config.haptics, {"enabled": True, "strength": 0.7, "hold": True, "modes": True,
                                          "failure": True, "scroll": False})
        self.assertNotIn("haptics", config.changes(), "defaults are not written out")

    def test_changes_round_trip(self):
        config = Config({"version": 2, "haptics": {"scroll": True, "strength": 0.4}})
        self.assertEqual(config.changes()["haptics"], {"strength": 0.4, "scroll": True})
        self.assertEqual(Config(config.changes()).haptics, config.haptics)

    def test_validation(self):
        for raw in ({"haptics": []}, {"haptics": {"enabled": "false"}}, {"haptics": {"scroll": 1}},
                    {"haptics": {"strength": 0}}, {"haptics": {"strength": 2}}, {"haptics": {"strength": True}}):
            with self.assertRaises(ConfigError, msg=raw):
                Config(raw)

    def test_a_config_that_would_not_load_never_rumbles(self):
        self.assertFalse(switched_off().haptics["enabled"])

    def test_padctl_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli.main(["--config", str(path), "set", "haptics.scroll", "true"]), 0)
            self.assertEqual(json.loads(path.read_text())["haptics"], {"scroll": True})


class TestDaemonFeedback(unittest.TestCase):
    """In process, with a fake motor standing in for the pad's."""

    def make(self, haptics_settings=None, keyboard_fails=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.json"
        raw = {"version": 2, "device": {"match": [TEST_MARK]}}
        if haptics_settings:
            raw["haptics"] = haptics_settings
        self.path.write_text(json.dumps(raw))
        config, problem = load_or_off(self.path)
        self.out = io.StringIO()
        with mock.patch.object(padd_daemon, "backend", return_value="wayland"):
            daemon = padd_daemon.Daemon(config, out=self.out, config_error=problem)

        class Sink:
            def open(self):
                pass

            def send(self, events):
                if keyboard_fails:
                    raise OSError(110, "the compositor stopped reading input")

            def close(self):
                pass

        daemon.keyboard.device = Sink()
        daemon.mouse.device = Sink()
        daemon.keyboard.tap = mock.Mock(side_effect=OSError(110, "stalled") if keyboard_fails else None)
        self.motor = FakeMotor()
        daemon._motors = lambda: [self.motor]
        return daemon

    def errors(self):
        return [json.loads(line)["message"] for line in self.out.getvalue().splitlines()
                if json.loads(line)["event"] == "error"]

    def strengths(self, pattern):
        return [(round(p.strong * 0.7, 3), round(p.weak * 0.7, 3), p.on) for p in pattern]

    def test_a_hold_reached_ticks(self):
        daemon = self.make()
        action = Action.parse({"keys": "SUPER+W"}, "test")
        daemon._apply([Effect("fire", action, "B", "base", "hold", "hold")])
        self.assertEqual(self.motor.pulses, self.strengths(FEEDBACK["hold"]))

    def test_a_tap_does_not(self):
        daemon = self.make()
        action = Action.parse({"keys": "SUPER+W"}, "test")
        daemon._apply([Effect("fire", action, "B", "base", "tap", "press")])
        self.assertEqual(self.motor.pulses, [])

    def test_a_failed_action_buzzes(self):
        daemon = self.make(keyboard_fails=True)
        action = Action.parse({"keys": "SUPER+W"}, "test")
        daemon._apply([Effect("fire", action, "B", "base", "hold", "hold")])
        self.assertEqual(self.motor.pulses, self.strengths(FEEDBACK["failure"]), "the buzz, not the hold tick")

    def test_switching_and_mouse_modes(self):
        daemon = self.make()
        daemon.set_enabled(False)
        self.assertEqual(self.motor.pulses[0], self.strengths(FEEDBACK["off"])[0])
        daemon.haptics.stop([])
        self.motor.pulses.clear()
        daemon.set_mouse(False)
        daemon.haptics.stop([])
        daemon.set_mouse(False)
        self.assertEqual(self.motor.pulses, self.strengths(FEEDBACK["mouseOff"])[:1], "only on a change")

    def test_switched_from_the_panel_through_the_file(self):
        daemon = self.make()
        self.path.write_text(json.dumps({"version": 2, "enabled": False, "device": {"match": [TEST_MARK]}}))
        daemon._reload_config()
        self.assertEqual(self.motor.pulses[:1], self.strengths(FEEDBACK["off"])[:1])

    def test_switching_vibration_on_plays_a_sample(self):
        daemon = self.make({"enabled": False})
        self.path.write_text(json.dumps({"version": 2, "device": {"match": [TEST_MARK]}}))
        daemon._reload_config()
        self.assertEqual(self.motor.pulses, self.strengths(FEEDBACK["sample"])[:1])
        daemon.haptics.stop([])
        self.motor.pulses.clear()
        self.path.write_text(json.dumps({"version": 2, "device": {"match": [TEST_MARK]},
                                         "mouse": {"speed": 900}}))
        daemon._reload_config()
        self.assertEqual(self.motor.pulses, [], "only when it turns on, not on every reload")

    def test_each_kind_can_be_turned_off(self):
        daemon = self.make({"hold": False, "modes": False, "failure": False})
        action = Action.parse({"keys": "SUPER+W"}, "test")
        daemon._apply([Effect("fire", action, "B", "base", "hold", "hold")])
        daemon.set_mouse(False)
        daemon.set_enabled(False)
        self.assertEqual(self.motor.pulses, [])

    def test_rumble_command(self):
        daemon = self.make()
        daemon.command(json.dumps({"cmd": "rumble", "pattern": "200,100,200"}))
        self.assertEqual(self.motor.pulses, [(0.7, 0.7, 200)])
        daemon.command(json.dumps({"cmd": "rumble", "pattern": "boom"}))
        self.assertIn("unknown rumble pattern", self.errors()[-1])

    def test_rumble_while_switched_off_still_plays(self):
        daemon = self.make()
        daemon.set_enabled(False)
        daemon.haptics.stop([])
        self.motor.pulses.clear()
        daemon.rumble("tap")
        self.assertEqual(len(self.motor.pulses), 1)

    def test_vibration_off_means_nothing_plays(self):
        daemon = self.make({"enabled": False})
        daemon.rumble("alert")
        daemon.set_enabled(False)
        self.assertEqual(self.motor.pulses, [])

    def test_state_says_whether_a_pad_can_rumble(self):
        daemon = self.make()
        daemon.state()
        state = [json.loads(line) for line in self.out.getvalue().splitlines()][-1]
        self.assertIs(state["rumble"], True)


class TestScrollDetents(unittest.TestCase):
    def test_mouse_tick_counts_whole_notches(self):
        from test_config import Stick
        from padd.output import Mouse

        mouse = Mouse({**Config({}).mouse, "scrollSpeed": 10, "scrollCurve": 1.0}, dry_run=True, record=True)
        pads = [Stick(RS=(0.0, -1.0))]
        now, notches = 10.0, 0
        while now < 11.0:
            due = mouse.next_deadline(now, pads)
            now = max(now, due)
            notches += mouse.tick(now, pads)
            now += 1e-4
        self.assertAlmostEqual(notches, 10, delta=1)
        still = Mouse({**Config({}).mouse}, dry_run=True, record=True)
        self.assertEqual(still.tick(10.0, [Stick(LS=(1.0, 0.0))]), 0, "pointer motion is no notch")


if __name__ == "__main__":
    unittest.main()
