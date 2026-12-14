# Controller — design

Drive an Omarchy desktop from a game controller, from bed or the sofa: the
sticks are a mouse, the triggers hold layers of shortcuts, and a hint on
screen shows what each button does while a layer is held.

## 1. Goals

- Point, click, scroll, type by voice and edit text without a keyboard.
- One model that explains every button: **layers**. A layer is a set of
  button actions, switched on by holding one button. No chords to learn.
- Each button keeps a related meaning across layers (B is back, then
  Backspace, then close window), so the layout can be learnt by feel.
- Learnable on the pad itself: holding a layer key shows its map.
- Pure Python standard library and QML. Nothing to build or install.

Out of scope: per-application profiles, gyro, rumble, macros with delays.

## 2. Pieces

```
Panel.qml          bar icon + popup (Ui/Panel), reads the service
Service.qml        one per shell: runs the daemon, parses its events, IPC,
                   hosts the layer hint
ui/                popup body, rows, editor, hint overlay
lib/*.js           pure logic for the QML side, tested with node
bin/padctl         CLI: the daemon, listing, binding, diagnostics
padd/              the daemon: evdev in, virtual keyboard + pointer out
tests/             python unittest, node --test, qmllint
```

The daemon is the only reader of the pad. It speaks newline-delimited JSON
on stdout and reads commands on stdin, so the service talks to it without
pid files or signals. Every config change goes through `padctl`, which
writes the file atomically; the service then tells the daemon to reload.
Each writer (a `padctl` edit, the daemon saving the switch) reads, changes
and writes the file while holding an advisory `flock` on a lock file beside
the real file (`.config.json.lock`, next to a symlink's target), so one
never writes back what another just changed. A writer waits five seconds
for the lock at most, then fails with an error.

## 3. Buttons

Names follow the Xbox layout, which is what Linux reports for nearly every
pad: `A B X Y`, `LB RB` (bumpers), `LT RT` (triggers, analog or digital),
`BACK START GUIDE`, `L3 R3` (stick clicks), `UP DOWN LEFT RIGHT` (d-pad,
from the hat or from d-pad buttons). Sticks are `LS` and `RS` and only ever
drive the mouse. Analog triggers count as pressed past
`timing.triggerThreshold`.

Key codes come from `/usr/include/linux/input-event-codes.h`
(linux-api-headers, a dependency of glibc), parsed at start-up rather than
copied into the source.

## 4. Config

`$XDG_CONFIG_HOME/dev.reuk.controller/config.json`, shown here in full
with every default (`padctl list --json` prints this):

```json
{
  "version": 1,
  "enabled": true,
  "toggleCombo": ["GUIDE", "BACK"],
  "device": { "match": [], "grab": false },
  "timing": { "holdMs": 450, "repeatDelayMs": 350, "repeatMs": 90,
              "triggerThreshold": 0.3, "hintDelayMs": 350, "comboMs": 150 },
  "mouse": { "enabled": true, "move": "LS", "scroll": "RS",
             "speed": 1800, "curve": 2.2, "deadzone": 0.15,
             "scrollSpeed": 22, "scrollCurve": 2.0, "naturalScroll": false,
             "precision": 0.3, "rateHz": 125 },
  "haptics": { "enabled": true, "strength": 0.7, "hold": true, "modes": true,
               "failure": true, "scroll": false },
  "layers": [
    { "id": "base", "name": "Browse", "bindings": { "A": { "click": "left", "label": "Click" } } },
    { "id": "text", "name": "Text", "key": "LT", "bindings": { "B": { "keys": "BACKSPACE", "repeat": true, "label": "Backspace" } } }
  ]
}
```

The file holds only what differs from the defaults (`"version": 2`), so a
default added or changed in an update reaches every user who has not
changed that button:

```json
{
  "version": 2,
  "enabled": false,
  "mouse": { "speed": 1400 },
  "layers": [
    { "id": "text", "bindings": { "Y": { "keys": "CTRL+SHIFT+Z", "label": "Redo" }, "X": null } },
    { "id": "system", "removed": true },
    { "id": "games", "name": "Games", "key": "L3", "bindings": { "A": { "keys": "SPACE" } } }
  ]
}
```

- `timing`, `mouse`, `device`, `haptics` and `toggleCombo` fill in from
  the defaults.
- A `layers` entry whose `id` names a default layer changes it: its
  `name`, its `key`, and each binding given; `null` removes that button's
  default. `"removed": true` drops the layer. Any other id is a new layer,
  given in full, after the defaults.
- A file with `"version": 1`, or none, lists every layer and is taken as
  it is (the format 0.1 wrote). The next save rewrites it as changes, which
  mean the same: a button it leaves out is saved as `null`. A config that
  changes cannot express, such as reordered layers, is still saved in
  full. `padctl init` writes every default out, to edit by hand.
- The first layer is the base and has no `key`. Every other layer has one.
- A binding is either an action (meaning: on tap) or
  `{"tap": action, "hold": action}`.
- An action is one of `keys` (typed on the virtual keyboard, `repeat`
  optional), `exec` (shell command), `click` (`left right middle back
  forward`, held while the button is held) or `mouse` (`precision`,
  `toggle`). Each carries an optional `label`.
- Layer keys are modifiers only: they may not be bound in any layer.
- `toggleCombo` (default `["GUIDE", "BACK"]`, `[]` for none): pressed
  together, switches `enabled` and saves it. It works while switched off,
  which is the point: out of the way for a game, back after it. The combo's
  buttons do not run their own actions when it fires. The daemon saves the
  switch by setting `enabled` in the file as it is on disk, never by
  writing out its own copy, which may be older than a hand edit; a file
  that is not JSON is left alone, and the switch lasts until a restart.
  While a file that failed to load at start-up keeps the controller off
  (section 7), there is no combo, and nothing switches it on.
- `device.match`: name substrings; empty means any gamepad. A device whose
  name contains `[padd-test]` is used only when `match` names it, so the
  test suite's synthetic pads can never drive a real desktop.

## 5. Resolving presses

- The active layer is the most recently pressed layer key still held, or
  the base.
- A button resolves in the active layer, falling through to the base when
  the layer does not bind it. The resolution is fixed at press time, so a
  release (a click, a repeat) always ends what the press began.
- Tap only: fires on press. With `repeat`, again after `repeatDelayMs`,
  then every `repeatMs`.
- Hold only: fires once held `holdMs`; a shorter press does nothing.
- Tap and hold: the tap fires on a release before `holdMs`, the hold at
  `holdMs`.
- A `toggleCombo` button whose tap would fire on press waits instead, so
  the rest of the combo can join without its action running: the tap fires
  on release, or after `timing.comboMs` if the button is still down,
  whichever comes first. Back pressed before Guide sends no Escape. Only
  these buttons, and tap-and-hold ones, wait.
- `click` actions press on press and release on release; they cannot have
  a hold or repeat.
- Releasing a layer key ends the layer for later presses only.

## 6. Mouse

One stick moves, the other scrolls (hi-res wheel). Speed is
`speed * t^curve`, with `t` the travel past a radial deadzone, so a light
tilt moves a pixel at a time and full tilt crosses the screen. `precision`
scales both while precision is on.

Keys and pointer events go to the compositor through
`zwp_virtual_keyboard_manager_v1` and `zwlr_virtual_pointer_manager_v1`
(`padd/wayland.py`, the wire protocol in the standard library). They need no
device permission, so a stock install works. The virtual keyboard carries an
ordinary US keymap by name (`pc+us+inet(evdev)`), so evdev key codes go out
unchanged and media keys work. Without those protocols the daemon falls back
to `/dev/uinput` devices, where that is writable. `mouse: toggle` switches the mouse off and on at run
time (for games); `mouse.enabled` is the persisted default.

## 7. Daemon protocol

Out (one JSON object per line, all with `"event"`): `started`, `state`
(connected, device, enabled, paused, mouse, precise, rumble, layer,
configError, battery, batteryStatus), `pad` (a
button went down or up, with the resolved layer), `layer` (active layer
changed), `fire` (an action ran: button, layer, slot, label, ok),
`batteryLow` (name, level: once per discharge), `connected` (a pad was
opened: name, path, and `new`, false for one found
at start-up or found again after a reload let go of it), `disconnected`,
`reloaded`, `error`, `stopped`.

In (one JSON object per line, `"cmd"`): `reload`, `pause`, `resume`,
`mouse` (`on`, `off`, `toggle`), `rumble` (`pattern`), `state`, `quit`.

Rumble (`padd/haptics.py`): a pad whose node advertises `FF_RUMBLE` is
opened read-write, and one effect slot is uploaded on it (`EVIOCSFF`) and
rewritten for each pulse, then played by writing `EV_FF`; nothing else is
ever written to the node. The kernel ends each pulse after its length, and
the daemon's loop starts the next one when due, so it never sleeps on a
pattern. `state.rumble` says whether a connected pad can rumble. The
daemon plays its own feedback when `haptics.enabled` and the kind's switch
are on: a hold reached (`hold`), the controller, stick mouse or precision
switching (`modes`: one pulse on, two off, also when switched through the
file), an action that failed (`failure`), and a wheel notch (`scroll`).
`rumble` plays a named pattern (`tick tap double triple long buzz alert`)
or milliseconds on and off in turn, at most 20 steps, 5 s a pulse, 10 s in
all; a bad one is an `error`. It plays while switched off, but not with
`haptics.enabled` false. A newer request or feedback cuts off what is
playing unless that ranks higher (requests, then feedback, then hold
ticks); a scroll tick plays only into silence.

The battery is the pad's `power_supply` in sysfs: the one whose device
the pad's input device sits under, as xpadneo, hid-playstation,
hid-nintendo, xpad and hid-input arrange it. It is read when the pad
connects and once a minute after, and `battery` is the percentage, or
null when the driver reports none (hid-input reads 0 and Unknown until
the pad's first report, which counts as none). `batteryLow` fires when it
reads 15% or less, once, and again only after it charges or reads 20% or
more.

A config file that will not load never stops the daemon. At start-up a
file that is there but will not load (unreadable, not UTF-8, not JSON, or
not a valid config) leaves the controller switched off, with nothing
bound, the stick mouse off and no grab: the defaults could put actions on
buttons the owner rebound, or switch on a pad they switched off. It cannot
be switched on until the file loads, and the file's own `enabled` then
applies. Only nothing at the path at all is a first run, on the defaults:
a link to nowhere, a link loop, or a directory on the way that is a dead
link, a file, or cannot be searched is a file that will not load, and no
writer follows a dead link to create its target. On a reload the daemon
keeps the config it has, and once a file has loaded (or failed to), its
going away is an error too, never a return to the defaults; the switch is
not saved into a new file meanwhile. Either way the file is not
rewritten, `state.configError` says what is wrong until it loads, and the
daemon checks the file again every couple of seconds while it is broken,
so a fix applies on save. The panel shows `configError` until then.

## 8. Shell side

- **Bar icon**: controller glyph, dim without a pad, accent while the
  mouse is on, a pulse when an action fires. Its tooltip names the pad,
  with its battery when one is reported; a notice says when it runs low.
- **Popup**: a hero (pad glyph, name, status line in caps, the buttons held
  right now); the master switch, labelled with the toggle combo; the mouse
  switch; a search box focused on open that matches button
  names, labels, keys, commands and layer names; layer chips (All plus each
  layer); rows grouped by layer showing the button, its label and what it
  sends, with hold and repeat tags; the active layer and held buttons
  highlighted live. Clicking a row edits it; a delete control shows on
  hover. An editor card adds or edits a binding: press **Record** and press
  the button on the pad (holding a layer key picks that layer), choose tap
  or hold, the action kind and its value, a label, save. When the button
  and slot already hold another action, a line under the button says what
  saving replaces ("Replaces: Click"); there is no confirmation.
- **Layer hint**: while a layer key is held past `hintDelayMs` with no
  other button pressed, a card at the bottom of the screen lists that
  layer's buttons. Pressing a button first means the layer is known, so the
  card is skipped for that hold. A short notice shows
  when the mouse or precision mode is switched, and when a pad connects
  while the shell runs (one found at start-up is not news, and a
  disconnect shows nothing, as it can come in the middle of a film).
  Input passes through it.
- **IPC** target `dev.reuk.controller`: `status`, `reload`, `on`, `off`,
  `toggle`, `mouse`, `hint` (show the current layer's map).

## 9. Tests

- Python: config validation, key parsing, the resolver (layers,
  fall-through, tap/hold, repeat, clicks), mouse maths, and an end-to-end run
  of the real daemon against a synthetic uinput pad in dry-run mode.
- node: row building, search and the editor's argument building.
- qmllint over every QML file.
