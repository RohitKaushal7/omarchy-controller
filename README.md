# Controller

Use your [Omarchy](https://omarchy.org) desktop from a game controller, from
bed or the sofa. The sticks are a mouse and a scroll wheel. Hold a trigger and
the buttons change job: the left trigger edits text, the right one handles
windows, tabs and volume. While you hold it, a card on screen shows what every
button now does.

![Controller: the Text layer's card, shown while LT is held, beside the panel's search finding Volume up and Volume down](preview.png)

Works with any pad Linux recognises: Xbox, PlayStation, 8BitDo, generic USB
or Bluetooth. Pure Python standard library and QML, so there is nothing to
build.

## The idea

A keyboard has a hundred keys and a pad has about fifteen, so the pad needs
modes. Most controller mappers make you learn chords, combos that live only in
your memory. This plugin uses two ideas:

- **Layers you hold, not chords you remember.** With no trigger held you are
  in *Browse*: point, click, scroll, go back, play and pause. Hold **LT** for
  *Text*, or **RT** for *System*. A layer is active only while its trigger is
  down, so you can never get stuck in the wrong mode.
- **One meaning per button.** Each button keeps a related job in every layer,
  so the layout can be learnt by feel: **B** goes back, then deletes, then
  closes; **LB / RB** step between workspaces, clipboard and tabs; the
  **d-pad** moves the cursor, by word, and between windows.

Then three things make it easy to learn:

- Hold a trigger for a moment and **a card shows that layer's map**, laid out
  as the pad is held. Press a button straight away and it stays out of the way.
- Tap **Guide** (the Xbox button) for the same card, for the layer you are in.
- A button a layer leaves alone **falls through** to its Browse job, so
  clicking and scrolling still work while a trigger is held.

## Cheatsheet

![Cheatsheet: the Browse, Text and System layers side by side, and the sticks, Guide, the on/off combo and fall-through below](docs/cheatsheet.png)

| Button | Browse | Hold LT: Text | Hold RT: System |
|---|---|---|---|
| **A** | Click, hold to drag | Enter | Video fullscreen (`F`) |
| **B** | Back | Backspace, repeats | Close window, on a hold |
| **X** | Play / pause | Delete word, repeats | Next track |
| **Y** | Dictation (`omarchy-dictation`) | Undo | Screenshot |
| **D-pad ↑ ↓** | Arrows, repeat | Start / end of line | Volume, repeats |
| **D-pad ← →** | Arrows, repeat (seek a video) | Word left / right | Focus window left / right |
| **LB / RB** | Previous / next workspace; hold to take the window along | Copy / paste | Previous / next tab |
| **Start** | Omarchy menu | Select all | Window fullscreen |
| **Back** | Escape | Tab | Former workspace; hold to lock |

| | |
|---|---|
| **Left stick** | Move the pointer: a light tilt moves a pixel at a time, full tilt crosses the screen |
| **Right stick** | Scroll, up, down and sideways |
| **L3 / R3** | Precision mode (slower pointer) / right click |
| **Guide** | Tap: show the current layer's card. Hold: mouse off and on, for games |
| **Guide + Back** | Switch the whole controller off and on, even while it is off |

Holding **RB** moves the focused window to a new, empty workspace and takes
you there; holding **LB** carries it back to the previous one. To open
something on a workspace of its own, open it as usual and hold RB. One app
per workspace, made fullscreen with RT + Start, reads well from across the
room, and LB / RB flip between them like channels.

Everything here can be changed in the panel or the config.

## Install

```bash
omarchy plugin add https://github.com/RohitKaushal7/omarchy-controller.git --enable
```

A controller icon appears in the bar, and the pad works. There is no setup
step and nothing needs root:

- **Reading the pad**: the seat gives the logged-in user access to game
  controllers.
- **Keys and the pointer** go to Hyprland through its virtual keyboard and
  virtual pointer protocols, the ones `wtype` and `wlrctl` use, so no device
  permission is involved.
- Python 3 and `linux-api-headers` (key codes are read from
  `/usr/include/linux/input-event-codes.h`) ship with Omarchy.

Outside a Wayland session the plugin falls back to `/dev/uinput`, if your
user can write to it. `padctl doctor` checks all of it and says which route
is in use. `padctl` is `bin/padctl` in the plugin
folder.

Wired, Bluetooth and the Xbox wireless adapter all work:

- **USB**: the kernel's `xpad` driver, nothing to set up.
- **Bluetooth**: Xbox pads on their original firmware number their buttons
  in a row, so Back and Start would read as the bumpers. The plugin spots
  that layout and maps it back; `padctl devices` says "Bluetooth layout fix".
- **Wireless adapter (dongle)**: needs the out-of-tree
  [`xone`](https://github.com/dlundqvist/xone) driver; without it the pad
  does not appear at all.

Optional: Y in Browse runs `omarchy-dictation toggle`, Omarchy's own
dictation command, so it records with whichever backend you picked in
*Setup > Defaults > Dictation* (voxtype, superwhisper, ...). With none
picked it does nothing; pick one there, or rebind Y in the panel. A config
saved by 0.1 holds its old `voxtype record toggle` default, and is read as
the new one.

## The panel

The bar icon's tooltip names the pad and, when its driver reports one, its
battery. A notice on screen says when a pad connects, and when its battery
runs low. Click the icon for the panel.

- **Controller**: the master switch, with the pad shortcut that does the same
  (Guide + Back). Middle-click the bar icon for the same thing.
- **Stick mouse**: the sticks as a mouse, on or off. Right-click the bar icon,
  or hold Guide.
- **Bindings**: start typing to search every binding by button (`rb`,
  `bumper`, `up`), action (`volume`, `copy`), keys (`super+w`) or layer
  (`text`). The tabs pick a layer, and holding a trigger while the panel is
  open shows that layer. A row lights while its button is held and flashes
  when its action runs.

Click a row to edit it, or **+** to add one. A new binding starts by
listening: press the button on the pad, holding a trigger first to put it in
that layer. Then choose:

- **When**: on a tap or on a hold. One button can have both, like Back in
  System: tap for the former workspace, hold to lock.
- **Does**: keys to send (`SUPER+RETURN`), a shell command, a mouse click, or
  a mouse action (on / off, precision).

## Config

Everything lives in `~/.config/dev.reuk.controller/config.json`. The panel
and `padctl` edit it, it can be edited by hand, and changes apply on save.
The file keeps only what you changed, with `null` for a default binding you
removed, so new defaults from an update still arrive. If the file is there
but will not load when the shell starts (a symlink to nowhere counts, as
does anything at the path that is not a regular file, such as a pipe), the
controller stays off, with nothing bound, and the panel says why; it switches back on, as the file
says, once the file is fixed and saved. Switches such as `enabled` take only
`true` or `false`; any other value is a file that will not load.
[The design](docs/specs/2026-10-06-controller-design.md) has the full format
and the rules for layers, taps, holds and repeats.

```bash
padctl list                       # every layer and binding
padctl bind text Y --keys CTRL+SHIFT+Z --label Redo
padctl bind base BACK --hold --keys SUPER+CTRL+L --label Lock
padctl unbind text Y
padctl set mouse.speed 1400       # pixels a second at full tilt
padctl set mouse.curve 2.5        # higher is finer near the centre
padctl set timing.holdMs 400
padctl set toggleCombo '["GUIDE", "START"]'
padctl monitor                    # print buttons as you press them
```

| Setting | Default | |
|---|---|---|
| `mouse.speed` | 1800 | pixels a second at full tilt |
| `mouse.curve` | 2.2 | response curve; 1 is linear |
| `mouse.deadzone` | 0.15 | stick travel ignored around the centre |
| `mouse.scrollSpeed` | 22 | wheel notches a second at full tilt |
| `mouse.precision` | 0.3 | speed while precision mode is on |
| `mouse.naturalScroll` | false | |
| `timing.holdMs` | 450 | how long a hold takes |
| `timing.hintDelayMs` | 350 | how long a trigger is held before its card shows |
| `toggleCombo` | Guide + Back | the on / off combo; `[]` for none |
| `timing.comboMs` | 150 | how long a combo button (Back) waits for the rest of the combo before its tap fires; it fires sooner if let go |
| `device.match` | any pad | name substrings, to pick one pad of several |
| `device.grab` | false | hide the pad from other apps while this runs |
| `haptics.enabled` | true | rumble at all (the panel's Vibration switch) |
| `haptics.strength` | 0.7 | 0.05 to 1 |
| `haptics.hold` | true | a tick when a hold is reached, before you let go |
| `haptics.modes` | true | one pulse when the controller, the stick mouse or precision turns on, two when it turns off |
| `haptics.failure` | true | a buzz when an action fails, such as a click while the stick mouse is off |
| `haptics.scroll` | false | a faint tick per wheel notch while the stick scrolls |

## Vibration

On a pad whose driver supports rumble (Xbox, PlayStation and most
others), the plugin gives the feedback above. Anything else can ask for a
pattern:

```bash
omarchy-shell dev.reuk.controller rumble alert       # tick tap double triple long buzz alert
omarchy-shell dev.reuk.controller rumble 300,150,300 # ms on and off in turn
```

It answers `ok`, or why it cannot (no pad, a pad without rumble,
vibration switched off). A request plays even while the controller is
switched off for a game, so a script, a reminder or an agent can reach you
on the couch.

## IPC

```bash
omarchy-shell dev.reuk.controller status   # JSON
omarchy-shell dev.reuk.controller toggle   # the master switch
omarchy-shell dev.reuk.controller mouse    # the stick mouse
omarchy-shell dev.reuk.controller hint     # the current layer's card
omarchy-shell dev.reuk.controller rumble alert   # see Vibration
omarchy-shell dev.reuk.controller reload
```

## What it touches

It reads the controller's `/dev/input` node (opened read-write on a pad
that can rumble, to send it rumble effects; nothing else is written to
it), and creates a virtual keyboard
and a virtual pointer through the compositor, which go away when the shell
stops. It writes only its own config file, and the empty
`.config.json.lock` beside it that keeps two saves from crossing, and
changes no Hyprland or Omarchy setting. Games still see the controller unless `device.grab` is on; switch
the plugin off with Guide + Back while you play.

If the compositor stops reading input, the plugin waits half a second at
most, then drops its virtual devices, which lets go of any key or button
they held. Input is dropped until it reconnects, 2 s later and then at
growing gaps of up to 30 s while the compositor stays stuck. Switching off
and pausing keep working in the meantime.

## Development

```bash
tests/run.sh          # daemon, panel logic, qmllint
tools/graphics.py     # rebuild preview.png and docs/cheatsheet.png
```

One test drives the real daemon with a synthetic uinput pad, and is skipped
where `/dev/uinput` is not writable. The pad's name carries a marker that a
running daemon ignores, so the suite can never type into your desktop. The
Wayland output is tested against a fake compositor on a private socket.

## Remove

```bash
omarchy plugin disable dev.reuk.controller
omarchy plugin remove dev.reuk.controller
rm -rf ~/.config/dev.reuk.controller
```

## License

[MIT](LICENSE)
