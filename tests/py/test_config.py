"""Config validation, editing and round trips; key parsing; mouse maths."""

import copy
import fcntl
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import ROOT  # noqa: F401
from padd import cli
from padd import config as config_mod
from padd.config import (
    Action, Config, ConfigError, editing, load, load_or_off, lock_path, save_switch,
)
from padd.keymap import BadKeys, combo
from padd.output import NOTCH, REL_WHEEL, REL_WHEEL_HI_RES, REL_X, REL_Y, Mouse, shape
from padd import linux


class TestDefaults(unittest.TestCase):
    def test_defaults_load_and_round_trip(self):
        config = Config({})
        self.assertEqual([layer.id for layer in config.layers], ["base", "text", "system"])
        self.assertEqual(set(config.layer_keys), {"LT", "RT"})
        again = Config(config.to_json())
        self.assertEqual(again.to_json(), config.to_json())

    def test_missing_file_gives_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load(Path(tmp) / "none.json")
            self.assertEqual(config.base.name, "Browse")


class TestValidation(unittest.TestCase):
    def bad(self, raw, fragment):
        with self.assertRaises(ConfigError) as caught:
            Config(raw)
        self.assertIn(fragment, str(caught.exception))

    def test_layer_key_cannot_have_an_action(self):
        self.bad(
            {"layers": [
                {"id": "base", "bindings": {"LT": {"keys": "A"}}},
                {"id": "text", "key": "LT", "bindings": {}},
            ]},
            "layer key",
        )

    def test_base_has_no_key_and_others_need_one(self):
        self.bad({"layers": [{"id": "base", "key": "LT"}]}, "base")
        self.bad({"layers": [{"id": "base"}, {"id": "text"}]}, "needs a key")

    def test_actions(self):
        layer = lambda b: {"layers": [{"id": "base", "bindings": {"A": b}}]}  # noqa: E731
        self.bad(layer({"keys": "SUPER+NOPE"}), "unknown key")
        self.bad(layer({"click": "sideways"}), "click must be")
        self.bad(layer({"keys": "A", "exec": "true"}), "exactly one")
        self.bad(layer({"exec": "true", "repeat": True}), "only keys")
        self.bad(layer({"tap": {"click": "left"}, "hold": {"keys": "A"}}), "cannot share")
        self.bad(layer({"hold": {"keys": "A", "repeat": True}}), "cannot repeat")
        self.bad({"layers": [{"id": "base", "bindings": {"Q": {"keys": "A"}}}]}, "unknown button")

    def test_toggle_combo(self):
        self.assertEqual(Config({}).toggle_combo, ["GUIDE", "BACK"])
        self.assertEqual(Config({"toggleCombo": []}).toggle_combo, [])
        self.bad({"toggleCombo": ["GUIDE"]}, "two or more")
        self.bad({"toggleCombo": ["GUIDE", "NOPE"]}, "unknown button")

    def test_mouse_and_timing(self):
        self.bad({"mouse": {"move": "RS"}}, "different sticks")
        self.bad({"mouse": {"deadzone": 2}}, "deadzone")
        self.bad({"timing": {"holdMs": "slow"}}, "holdMs")


class TestEditing(unittest.TestCase):
    def test_bind_tap_and_hold_then_unbind(self):
        config = Config({})
        config.bind("base", "X", "hold", Action("keys", "NEXTSONG", "Next"))
        binding = config.base.bindings["X"]
        self.assertEqual((binding.tap.label, binding.hold.label), ("Play / pause", "Next"))
        self.assertTrue(config.unbind("base", "X", "tap"))
        self.assertIsNone(config.base.bindings["X"].tap)
        self.assertTrue(config.unbind("base", "X", "hold"))
        self.assertNotIn("X", config.base.bindings)

    def test_bind_refuses_a_layer_key(self):
        with self.assertRaises(ConfigError):
            Config({}).bind("base", "RT", "tap", Action("keys", "A"))

    def test_save_is_loadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            config = Config({}, path)
            config.bind("text", "Y", "tap", Action("keys", "CTRL+SHIFT+Z", "Redo"))
            config.save()
            self.assertEqual(load(path).layer("text").bindings["Y"].tap.label, "Redo")


class TestSavedChanges(unittest.TestCase):
    """save() writes what differs from the defaults, so new defaults arrive."""

    def saved(self, config):
        with tempfile.TemporaryDirectory() as tmp:
            config.path = Path(tmp) / "c.json"
            config.save()
            return json.loads(config.path.read_text())

    def test_untouched_config_saves_only_the_switch(self):
        self.assertEqual(self.saved(Config({})), {"version": 2, "enabled": True})

    def test_a_new_default_reaches_a_saved_config(self):
        config = Config({})
        config.enabled = False
        config.bind("text", "Y", "tap", Action("keys", "CTRL+SHIFT+Z", "Redo"))
        saved = self.saved(config)
        self.assertEqual(saved["layers"], [
            {"id": "text", "bindings": {"Y": {"keys": "CTRL+SHIFT+Z", "label": "Redo"}}},
        ])
        # An update changes a default this user never touched.
        from padd import config as module
        layers = copy.deepcopy(module.DEFAULT_LAYERS)
        layers[0]["bindings"]["X"] = {"keys": "NEXTSONG", "label": "New default"}
        with mock.patch.object(module, "DEFAULT_LAYERS", layers):
            again = Config(saved)
        self.assertEqual(again.base.bindings["X"].tap.label, "New default")
        self.assertEqual(again.layer("text").bindings["Y"].tap.label, "Redo")
        self.assertFalse(again.enabled)

    def test_a_deleted_default_stays_deleted(self):
        config = Config({})
        config.unbind("base", "Y")
        config.unbind("system", "BACK", "hold")
        saved = self.saved(config)
        base, system = saved["layers"]
        self.assertEqual(base, {"id": "base", "bindings": {"Y": None}})
        self.assertEqual(system["bindings"]["BACK"], {"keys": "SUPER+CTRL+TAB", "label": "Former workspace"})
        again = Config(saved)
        self.assertNotIn("Y", again.base.bindings)
        self.assertIsNone(again.layer("system").bindings["BACK"].hold)
        self.assertEqual(again.to_json(), config.to_json())

    def test_settings_save_only_what_changed(self):
        config = Config({"mouse": {"speed": 1400}, "timing": {"holdMs": 400}, "toggleCombo": []})
        saved = self.saved(config)
        self.assertEqual(saved["mouse"], {"speed": 1400})
        self.assertEqual(saved["timing"], {"holdMs": 400})
        self.assertEqual(saved["toggleCombo"], [])
        self.assertNotIn("device", saved)
        self.assertEqual(Config(saved).to_json(), config.to_json())

    def test_a_full_version_1_file_loads_as_it_is(self):
        # As 0.1 wrote it: every layer in full, a binding deleted by the user.
        full = Config({}).to_json()
        del full["layers"][1]["bindings"]["Y"]
        full["layers"].append({"id": "games", "name": "Games", "key": "L3",
                               "bindings": {"A": {"keys": "SPACE"}}})
        full["layers"][0]["bindings"].pop("L3")
        config = Config(full)
        self.assertNotIn("Y", config.layer("text").bindings)
        self.assertEqual(config.layer("games").key, "L3")
        # Saved again it becomes changes, and means the same.
        saved = self.saved(config)
        self.assertEqual(saved["version"], 2)
        self.assertEqual(Config(saved).to_json(), config.to_json())
        self.assertIn({"id": "text", "bindings": {"Y": None}}, saved["layers"])

    def test_version_1_dictation_follows_omarchy(self):
        # 0.1 wrote its voxtype default into every file; it is read as the
        # default it was, so Y follows the backend picked in Omarchy.
        full = Config({}).to_json()
        full["version"] = 1
        full["layers"][0]["bindings"]["Y"] = {"exec": "voxtype record toggle", "label": "Dictation"}
        config = Config(full)
        self.assertEqual(config.to_json()["layers"][0]["bindings"]["Y"]["exec"], "omarchy-dictation toggle")
        # Saved again, the swapped default is no change at all.
        self.assertNotIn("layers", self.saved(config))
        # Wherever it sits, a hold slot included.
        full["layers"][2]["bindings"]["B"] = {"tap": {"keys": "A"}, "hold": {"exec": "voxtype record toggle"}}
        self.assertEqual(Config(full).to_json()["layers"][2]["bindings"]["B"]["hold"]["exec"], "omarchy-dictation toggle")
        # Version 2 holds only choices, so a voxtype binding there stays.
        own = Config({"version": 2, "layers": [{"id": "base", "bindings": {"Y": {"exec": "voxtype record toggle"}}}]})
        self.assertEqual(own.to_json()["layers"][0]["bindings"]["Y"]["exec"], "voxtype record toggle")

    def test_a_layer_removed_or_reordered(self):
        full = Config({}).to_json()
        del full["layers"][2]
        saved = self.saved(Config(full))
        self.assertIn({"id": "system", "removed": True}, saved["layers"])
        self.assertEqual([l.id for l in Config(saved).layers], ["base", "text"])
        # Not expressible as changes: written in full, still exact.
        full = Config({}).to_json()
        full["layers"][1:] = reversed(full["layers"][1:])
        config = Config(full)
        saved = self.saved(config)
        self.assertEqual(saved["version"], 1)
        self.assertEqual(Config(saved).to_json(), config.to_json())

    def test_versions(self):
        self.assertEqual(Config({"version": 2, "layers": [{"id": "base", "name": "Home"}]}).base.name, "Home")
        with self.assertRaises(ConfigError):
            Config({"version": 3})
        # A version 2 change still has to make a valid config.
        with self.assertRaises(ConfigError):
            Config({"version": 2, "layers": [{"id": "base", "bindings": {"LT": {"keys": "A"}}}]})


class TestSwitchSave(unittest.TestCase):
    """The toggle combo writes only `enabled`, over the file as it is now."""

    def test_keeps_an_edit_the_daemon_has_not_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            # Valid JSON, but not a valid config: the reload failed.
            edit = {"version": 2, "enabled": True, "mouse": {"speed": "fast"}}
            path.write_text(json.dumps(edit))
            save_switch(path, False)
            self.assertEqual(json.loads(path.read_text()), {**edit, "enabled": False})

    def test_leaves_a_broken_file_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            path.write_text('{"enabled": true,, }')
            with self.assertRaises(ConfigError):
                save_switch(path, False)
            self.assertEqual(path.read_text(), '{"enabled": true,, }')
            left = sorted(p.name for p in Path(tmp).iterdir())
            self.assertEqual(left, [".c.json.lock", "c.json"], "temp file left")

    def test_no_file_yet(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "c.json"
            save_switch(path, False)
            self.assertFalse(load(path).enabled)


class TestEditLock(unittest.TestCase):
    """Writers take turns: each reads, changes and writes under one lock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "c.json"
        self.path.write_text(json.dumps({"version": 2, "enabled": True}))

    def test_an_edit_never_undoes_the_switch(self):
        # A padctl edit has read the file (switch on) when the toggle combo
        # saves the switch off. Unlocked, the edit then wrote "on" back.
        loaded, go = threading.Event(), threading.Event()
        real_config = cli._config

        def slow_config(args):
            config = real_config(args)
            loaded.set()
            go.wait(5)
            return config

        results = {}

        def edit():
            with mock.patch.object(cli, "_config", slow_config), mock.patch("builtins.print"):
                results["edit"] = cli.main(["--config", str(self.path), "bind", "text", "Y",
                                            "--keys", "CTRL+SHIFT+Z", "--label", "Redo"])

        editor = threading.Thread(target=edit)
        editor.start()
        self.assertTrue(loaded.wait(5))
        switch = threading.Thread(target=lambda: save_switch(self.path, False))
        switch.start()
        time.sleep(0.3)
        self.assertTrue(switch.is_alive(), "the switch was saved in the middle of an edit")
        go.set()
        editor.join(10)
        switch.join(10)
        self.assertEqual(results["edit"], 0)
        config = load(self.path)
        self.assertFalse(config.enabled, "the edit undid the switch")
        self.assertEqual(config.layer("text").bindings["Y"].tap.label, "Redo", "the edit was lost")

    def test_padctl_waits_for_the_lock(self):
        lock = os.open(lock_path(self.path), os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            proc = subprocess.Popen(
                [str(ROOT / "bin" / "padctl"), "--config", str(self.path), "set", "mouse.speed", "900"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            time.sleep(0.5)
            self.assertIsNone(proc.poll(), "padctl wrote while the lock was held")
            during = self.path.read_text()
        finally:
            os.close(lock)
        _, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(json.loads(during), {"version": 2, "enabled": True})
        self.assertEqual(load(self.path).mouse["speed"], 900)

    def test_a_held_lock_is_waited_for_only_so_long(self):
        lock = os.open(lock_path(self.path), os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            start = time.monotonic()
            with mock.patch.object(config_mod, "LOCK_WAIT_S", 0.2):
                with self.assertRaises(ConfigError) as caught:
                    save_switch(self.path, False)
            self.assertLess(time.monotonic() - start, 2)
            self.assertIn("being saved by something else", str(caught.exception))
            self.assertTrue(json.loads(self.path.read_text())["enabled"], "written without the lock")
        finally:
            os.close(lock)

    def test_held_again_by_the_same_writer(self):
        with editing(self.path, wait=0.2):
            save_switch(self.path, False)  # would time out if not reentrant
            Config({}, self.path).save()
        self.assertTrue(load(self.path).enabled)

    def test_the_lock_sits_beside_a_symlinked_config_target(self):
        real = Path(self.tmp.name) / "dotfiles" / "config.json"
        real.parent.mkdir()
        real.write_text("{}")
        link = Path(self.tmp.name) / "link.json"
        link.symlink_to(real)
        self.assertEqual(lock_path(link), real.parent / ".config.json.lock")


class TestBrokenFile(unittest.TestCase):
    """A file that is there but will not load starts the controller off."""

    def assertOff(self, config):
        self.assertFalse(config.enabled, "switched on")
        self.assertTrue(config.stand_in)
        self.assertEqual([layer.bindings for layer in config.layers], [{}], "something is bound")
        self.assertFalse(config.mouse["enabled"], "the stick mouse is on")
        self.assertFalse(config.device["grab"])
        self.assertEqual(config.toggle_combo, [], "the combo could switch it on")

    def test_off_with_nothing_bound_and_the_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            # It says on, but a file that does not load cannot be believed.
            path.write_text('{"enabled": true, "timing": {"holdMs": "slow"}}')
            config, error = load_or_off(path)
            self.assertIn("holdMs", error)
            self.assertOff(config)
            self.assertEqual(config.path, path)
            for text in ("not json", '{"enabled": false,, }', '["a list"]'):
                path.write_text(text)
                config, error = load_or_off(path)
                self.assertTrue(error, text)
                self.assertOff(config)

    def test_a_missing_file_is_a_first_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, error = load_or_off(Path(tmp) / "none.json")
            self.assertEqual(error, "")
            self.assertTrue(config.enabled)
            self.assertFalse(config.stand_in)
            self.assertEqual(config.base.name, "Browse")
            self.assertTrue(config.base.bindings)

    def test_unreadable_files_are_config_errors_not_crashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            path.write_bytes(b"\xff\xfe{")  # not UTF-8
            config, error = load_or_off(path)
            self.assertIn("not UTF-8", error)
            self.assertOff(config)
            path.unlink()
            path.mkdir()  # a directory where the file should be
            config, error = load_or_off(path)
            self.assertIn("cannot be read", error)
            self.assertOff(config)
            path.rmdir()
            path.write_text("[" * 100000)  # nests past the JSON parser's limit
            config, error = load_or_off(path)
            self.assertTrue(error)
            self.assertOff(config)


class TestNotAConfigFile(unittest.TestCase):
    """Only a regular file is read, and only true or false is a switch."""

    def assertOff(self, config):
        TestBrokenFile.assertOff(self, config)

    def run_with_deadline(self, fn, *args):
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault("value", fn(*args)), daemon=True)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive(), "blocked on the path")
        return result["value"]

    def test_a_fifo_does_not_block_start_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            os.mkfifo(path)
            config, error = self.run_with_deadline(load_or_off, path)
            self.assertIn("not a regular file", error)
            self.assertOff(config)

    def test_a_fifo_behind_a_link_does_not_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mkfifo(Path(tmp) / "pipe")
            path = Path(tmp) / "c.json"
            path.symlink_to(Path(tmp) / "pipe")
            config, error = self.run_with_deadline(load_or_off, path)
            self.assertIn("not a regular file", error)
            self.assertOff(config)

    def test_the_switch_does_not_block_on_a_fifo(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            os.mkfifo(path)

            def flip():
                try:
                    save_switch(path, False)
                except ConfigError as exc:
                    return str(exc)
                return ""

            self.assertIn("not a regular file", self.run_with_deadline(flip))

    def test_a_device_is_not_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            path.symlink_to("/dev/zero")
            config, error = self.run_with_deadline(load_or_off, path)
            self.assertIn("not a regular file", error)
            self.assertOff(config)

    def test_an_oversized_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            path.write_text('{"enabled": true, "x": "' + "a" * config_mod.MAX_CONFIG_BYTES + '"}')
            config, error = load_or_off(path)
            self.assertIn("larger than", error)
            self.assertOff(config)

    def test_enabled_must_be_true_or_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            for value in ("false", "true", "no", 0, 1, None, [], {}):
                path.write_text(json.dumps({"version": 2, "enabled": value}))
                config, error = load_or_off(path)
                self.assertIn("enabled must be true or false", error, repr(value))
                self.assertOff(config)
            for value in (True, False):
                path.write_text(json.dumps({"version": 2, "enabled": value}))
                config, error = load_or_off(path)
                self.assertEqual(error, "")
                self.assertIs(config.enabled, value)

    def test_other_switches_must_be_true_or_false(self):
        for raw, where in (
            ({"mouse": {"enabled": "false"}}, "mouse.enabled"),
            ({"mouse": {"naturalScroll": "no"}}, "mouse.naturalScroll"),
            ({"device": {"grab": "false"}}, "device.grab"),
            ({"layers": [{"id": "base", "bindings": {"A": {"keys": "A", "repeat": "no"}}}]}, ".repeat"),
        ):
            with self.assertRaises(ConfigError) as caught:
                Config({"version": 2, **raw})
            self.assertIn(where, str(caught.exception))
            self.assertIn("true or false", str(caught.exception))


class TestNothingThereVersusBroken(unittest.TestCase):
    """Only nothing at the path is a first run; a broken way to it is not."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def assertBroken(self, path, *, gone=()):
        with self.assertRaises(ConfigError):
            load(path)
        config, error = load_or_off(path)
        self.assertTrue(error)
        self.assertFalse(config.enabled, "started on the defaults")
        self.assertTrue(config.stand_in)
        # Nor may a writer follow it, creating what it points at.
        with self.assertRaises(ConfigError):
            save_switch(path, False)
        with self.assertRaises(ConfigError):
            Config({}, path).save()
        with mock.patch("sys.stderr"), mock.patch("builtins.print"):
            self.assertEqual(cli.main(["--config", str(path), "init"]), 1)
            self.assertEqual(cli.main(["--config", str(path), "set", "mouse.speed", "900"]), 1)
        for made in gone:
            self.assertFalse(os.path.lexists(made), f"{made} was created")

    def test_a_link_to_nowhere(self):
        link = self.dir / "config.json"
        target = self.dir / "dotfiles" / "moved" / "config.json"
        link.symlink_to(target)
        self.assertBroken(link, gone=[target.parent.parent])
        self.assertIn("a link to", load_or_off(link)[1])
        self.assertTrue(link.is_symlink())

    def test_a_link_loop(self):
        a, b = self.dir / "a.json", self.dir / "b.json"
        a.symlink_to(b)
        b.symlink_to(a)
        self.assertBroken(a)

    def test_a_directory_on_the_way_that_is_a_link_to_nowhere(self):
        conf = self.dir / "dev.reuk.controller"
        target = self.dir / "dotfiles" / "dev.reuk.controller"
        conf.symlink_to(target)
        self.assertBroken(conf / "config.json", gone=[target.parent])

    def test_a_file_on_the_way(self):
        (self.dir / "plain").write_text("")
        self.assertBroken(self.dir / "plain" / "config.json")

    @unittest.skipIf(os.geteuid() == 0, "root searches any directory")
    def test_a_directory_that_cannot_be_searched(self):
        locked = self.dir / "locked"
        locked.mkdir()
        (locked / "config.json").write_text(json.dumps({"version": 2, "enabled": False}))
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        self.assertBroken(locked / "config.json")

    def test_nothing_there_is_a_first_run(self):
        path = self.dir / "new" / "dir" / "config.json"
        config = load(path)
        self.assertTrue(config.enabled)
        self.assertFalse(config.from_file)
        save_switch(path, False)  # makes the directories, for a first run only
        self.assertTrue(load(path).from_file)

    def test_gone_after_a_file_is_an_error_when_asked(self):
        path = self.dir / "config.json"
        with self.assertRaises(ConfigError) as caught:
            load(path, missing_ok=False)
        self.assertIn("not there any more", str(caught.exception))
        with self.assertRaises(ConfigError):
            save_switch(path, False, create=False)
        self.assertFalse(os.path.lexists(path))


class TestSymlinkedConfig(unittest.TestCase):
    def test_saving_writes_through_the_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "dotfiles" / "config.json"
            real.parent.mkdir()
            real.write_text(json.dumps({"version": 2, "enabled": True}))
            link = Path(tmp) / "config.json"
            link.symlink_to(real)
            save_switch(link, False)
            self.assertTrue(link.is_symlink(), "the link was replaced by a file")
            self.assertFalse(json.loads(real.read_text())["enabled"])


class TestKeys(unittest.TestCase):
    def test_names_and_aliases(self):
        self.assertEqual(combo("SUPER+RETURN"), combo("leftmeta+enter"))
        self.assertEqual(len(combo("CTRL+SHIFT+TAB")), 3)
        self.assertEqual(combo("XF86AudioPlay"), combo("PLAYPAUSE"))

    def test_unknown(self):
        with self.assertRaises(BadKeys):
            combo("SUPER+BANANA")


class TestQuirks(unittest.TestCase):
    def test_bluetooth_xbox_pad_with_ordered_codes_is_remapped(self):
        from padd.codes import code
        from padd.pad import BUS_BLUETOOTH, KEY_BUTTONS, MICROSOFT, ORDERED_XBOX, keymap_for

        # What an Xbox Wireless Controller (045e:02e0) advertises over Bluetooth.
        ordered = {code(n) for n in ("BTN_SOUTH", "BTN_EAST", "BTN_C", "BTN_NORTH", "BTN_WEST",
                                     "BTN_Z", "BTN_TL", "BTN_TR", "BTN_TL2", "BTN_TR2", "KEY_MENU")}
        keymap = keymap_for(BUS_BLUETOOTH, MICROSOFT, ordered)
        self.assertIs(keymap, ORDERED_XBOX)
        for name, button in (("BTN_C", "X"), ("BTN_NORTH", "Y"), ("BTN_WEST", "LB"), ("BTN_Z", "RB"),
                             ("BTN_TL", "BACK"), ("BTN_TR", "START"), ("BTN_TL2", "L3"),
                             ("BTN_TR2", "R3"), ("KEY_MENU", "GUIDE")):
            self.assertEqual(keymap[code(name)], button)
        self.assertEqual(len(set(ORDERED_XBOX.values())), len(ORDERED_XBOX), "a button twice")

        # Wired (xpad) and adapter (xone) pads advertise BTN_SELECT/START/MODE:
        # standard map, as for any pad that is not Microsoft's.
        xpad = {code(n) for n in ("BTN_SOUTH", "BTN_EAST", "BTN_NORTH", "BTN_WEST", "BTN_TL",
                                  "BTN_TR", "BTN_SELECT", "BTN_START", "BTN_MODE",
                                  "BTN_THUMBL", "BTN_THUMBR")}
        self.assertIs(keymap_for(0x03, MICROSOFT, xpad), KEY_BUTTONS)
        self.assertIs(keymap_for(BUS_BLUETOOTH, MICROSOFT, xpad), KEY_BUTTONS)
        self.assertIs(keymap_for(0x03, MICROSOFT, ordered), KEY_BUTTONS)
        self.assertIs(keymap_for(BUS_BLUETOOTH, 0x2DC8, ordered), KEY_BUTTONS)


class TestKeyboard(unittest.TestCase):
    def test_modifiers_go_down_first_and_come_up_last(self):
        from padd.codes import code
        from padd.output import Keyboard

        kb = Keyboard(dry_run=True, record=True)
        kb.tap("SUPER+SPACE")
        meta, space = code("KEY_LEFTMETA"), code("KEY_SPACE")
        self.assertEqual(kb.sent, [
            [(linux.EV_KEY, meta, 1)], [(linux.EV_KEY, space, 1)],
            [(linux.EV_KEY, space, 0)], [(linux.EV_KEY, meta, 0)],
        ])

    def test_plain_keys_and_bare_modifiers(self):
        from padd.codes import code
        from padd.output import Keyboard

        kb = Keyboard(dry_run=True, record=True)
        kb.tap("F")
        kb.tap("SHIFT")
        f, shift = code("KEY_F"), code("KEY_LEFTSHIFT")
        self.assertEqual(kb.sent, [[(linux.EV_KEY, f, 1)], [(linux.EV_KEY, f, 0)],
                                   [(linux.EV_KEY, shift, 1)], [(linux.EV_KEY, shift, 0)]])


class Stick:
    def __init__(self, **sticks):
        self.sticks = sticks

    def stick(self, name):
        return self.sticks.get(name, (0.0, 0.0))


def drive(mouse, pads, seconds):
    now, end = 10.0, 10.0 + seconds
    while now < end:
        due = mouse.next_deadline(now, pads)
        if due is None:
            return
        now = max(now, due)
        mouse.tick(now, pads)
        now += 1e-4


def total(mouse, axis):
    return sum(v for report in mouse.sent for t, c, v in report if t == linux.EV_REL and c == axis)


class TestMouse(unittest.TestCase):
    def mouse(self, **settings):
        return Mouse({**Config({}).mouse, **settings}, dry_run=True, record=True)

    def test_shape(self):
        self.assertEqual(shape(0.1, 0.0, 1000, 0.15, 2), (0.0, 0.0))
        self.assertEqual(shape(1.0, 0.0, 1000, 0.15, 2), (1000.0, 0.0))
        x, y = shape(0.7071, 0.7071, 1000, 0.15, 2)
        self.assertAlmostEqual((x * x + y * y) ** 0.5, 1000, delta=1)

    def test_full_tilt_speed(self):
        mouse = self.mouse(speed=1000)
        drive(mouse, [Stick(LS=(1.0, 0.0))], 1.0)
        self.assertAlmostEqual(total(mouse, REL_X), 1000, delta=20)
        self.assertEqual(total(mouse, REL_Y), 0)

    def test_precision(self):
        mouse = self.mouse(speed=1000, precision=0.25)
        mouse.precise = True
        drive(mouse, [Stick(LS=(0.0, -1.0))], 1.0)
        self.assertAlmostEqual(total(mouse, REL_Y), -250, delta=10)

    def test_scroll_up_and_legacy_notches(self):
        mouse = self.mouse(scrollSpeed=10, scrollCurve=1.0)
        drive(mouse, [Stick(RS=(0.0, -1.0))], 1.0)
        hi_res = total(mouse, REL_WHEEL_HI_RES)
        self.assertAlmostEqual(hi_res, 10 * NOTCH, delta=30)
        self.assertEqual(total(mouse, REL_WHEEL), hi_res // NOTCH)

    def test_resting_and_off(self):
        mouse = self.mouse()
        self.assertIsNone(mouse.next_deadline(0, [Stick(LS=(0.1, 0.1))]))
        mouse.on = False
        self.assertIsNone(mouse.next_deadline(0, [Stick(LS=(1.0, 0.0))]))

    def test_buttons_do_not_double_up(self):
        mouse = self.mouse()
        mouse.button("left", True)
        mouse.button("left", True)
        mouse.release_all()
        self.assertEqual([v for r in mouse.sent for _, _, v in r], [1, 0])


if __name__ == "__main__":
    unittest.main()
