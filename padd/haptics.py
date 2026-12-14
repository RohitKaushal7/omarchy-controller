"""Rumble on the pad: short patterns through the kernel's force feedback.

A pad's driver (xpad, hid-microsoft, hid-playstation and others) takes
FF_RUMBLE effects on the pad's own event node: upload one with EVIOCSFF,
then write an EV_FF event to play it. The kernel stops each pulse after its
length, so a pattern is a list of pulses started on time from the daemon's
loop, which never sleeps on them. An uploaded effect belongs to the file
descriptor that uploaded it, and goes when it closes, so the pad's own
descriptor (opened read-write when the pad can rumble) does both. Nothing
but EV_FF is ever written to it.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
from dataclasses import dataclass

from . import linux

EV_FF = 0x15
FF_RUMBLE = 0x50
FF_MAX = 0x7F


# struct ff_effect from <linux/input.h>. The union's largest member,
# ff_periodic_effect, ends in a pointer, which sets its size and alignment.
class _Trigger(ctypes.Structure):
    _fields_ = [("button", ctypes.c_uint16), ("interval", ctypes.c_uint16)]


class _Replay(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint16), ("delay", ctypes.c_uint16)]


class _Envelope(ctypes.Structure):
    _fields_ = [("attack_length", ctypes.c_uint16), ("attack_level", ctypes.c_uint16),
                ("fade_length", ctypes.c_uint16), ("fade_level", ctypes.c_uint16)]


class _Periodic(ctypes.Structure):
    _fields_ = [("waveform", ctypes.c_uint16), ("period", ctypes.c_uint16),
                ("magnitude", ctypes.c_int16), ("offset", ctypes.c_int16),
                ("phase", ctypes.c_uint16), ("envelope", _Envelope),
                ("custom_len", ctypes.c_uint32), ("custom_data", ctypes.c_void_p)]


class _Rumble(ctypes.Structure):
    _fields_ = [("strong_magnitude", ctypes.c_uint16), ("weak_magnitude", ctypes.c_uint16)]


class _Union(ctypes.Union):
    _fields_ = [("rumble", _Rumble), ("periodic", _Periodic)]


class FFEffect(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint16), ("id", ctypes.c_int16), ("direction", ctypes.c_uint16),
                ("trigger", _Trigger), ("replay", _Replay), ("u", _Union)]


EVIOCSFF = linux._ioc(linux._WRITE, "E", 0x80, ctypes.sizeof(FFEffect))
EVIOCRMFF = linux._ioc(linux._WRITE, "E", 0x81, ctypes.sizeof(ctypes.c_int))


@dataclass(frozen=True)
class Pulse:
    """Both motors for `on` ms, then nothing for `off` ms.

    strong is the low-frequency (heavy) motor, weak the high-frequency
    (light) one, each 0 to 1 before the strength setting scales it.
    """

    strong: float
    weak: float
    on: int
    off: int = 0


def _times(pulse: Pulse, count: int, gap: int) -> list[Pulse]:
    return [Pulse(pulse.strong, pulse.weak, pulse.on, gap if i < count - 1 else 0) for i in range(count)]


# Tuned by hand on an Xbox One S pad over Bluetooth, at the default
# strength of 0.7: the light motor for 90 ms is a clear tap, 45 ms a tick,
# and anything much shorter is barely there.
_TAP = Pulse(0.0, 0.8, 90)
_TICK = Pulse(0.0, 0.8, 45)
_HEAVY = Pulse(0.7, 0.3, 60)

# What `rumble <name>` plays.
PATTERNS: dict[str, list[Pulse]] = {
    "tick": [_TICK],
    "tap": [_TAP],
    "double": _times(_TAP, 2, 100),
    "triple": _times(_TAP, 3, 100),
    "long": [Pulse(0.6, 0.6, 400)],
    "buzz": [Pulse(0.9, 0.3, 150)],
    "alert": _times(Pulse(0.7, 0.7, 180), 3, 120),
}

# What the daemon plays by itself.
FEEDBACK: dict[str, list[Pulse]] = {
    "hold": [_TAP],
    "on": [Pulse(0.7, 0.3, 90)],
    "off": _times(_HEAVY, 2, 100),
    "mouseOn": [_TAP],
    "mouseOff": _times(_TAP, 2, 100),
    "precisionOn": [_TICK],
    "precisionOff": _times(_TICK, 2, 80),
    "failure": [Pulse(0.9, 0.3, 150)],
    "detent": [Pulse(0.0, 0.5, 30)],
    # Vibration switched on: what it feels like, so it is plain that it works.
    "sample": _times(_TAP, 2, 100),
}

MAX_PULSE_MS = 5000
MAX_PATTERN_MS = 10000
MAX_STEPS = 20


class PatternError(ValueError):
    pass


def parse(spec: str) -> list[Pulse]:
    """A named pattern, or milliseconds on and off in turn: `200,100,200`."""
    text = str(spec or "").strip().lower()
    if text in PATTERNS:
        return list(PATTERNS[text])
    names = ", ".join(PATTERNS)
    parts = [p.strip() for p in text.split(",")] if text else []
    if not parts or not all(p.isdigit() for p in parts):
        raise PatternError(f"unknown rumble pattern {spec!r}: use {names}, or ms on and off like 200,100,200")
    if len(parts) > MAX_STEPS:
        raise PatternError(f"a rumble pattern has {MAX_STEPS} steps at most")
    times = [int(p) for p in parts]
    if any(t > MAX_PULSE_MS for t in times) or sum(times) > MAX_PATTERN_MS:
        raise PatternError(f"a rumble step is {MAX_PULSE_MS} ms at most, a pattern {MAX_PATTERN_MS} ms")
    pulses = []
    for index in range(0, len(times), 2):
        on = times[index]
        off = times[index + 1] if index + 1 < len(times) else 0
        if on:
            pulses.append(Pulse(1.0, 1.0, on, off))
        elif pulses:
            pulses[-1] = Pulse(pulses[-1].strong, pulses[-1].weak, pulses[-1].on, pulses[-1].off + off)
    if not pulses:
        raise PatternError("a rumble pattern needs a pulse longer than 0 ms")
    return pulses


def can_rumble(fd: int) -> bool:
    return FF_RUMBLE in linux.capabilities(fd, EV_FF, FF_MAX + 1)


def _magnitude(value: float) -> int:
    return max(0, min(0xFFFF, round(value * 0xFFFF)))


class Motor:
    """The rumble of one pad, on its read-write descriptor.

    One effect slot is uploaded on the first pulse and rewritten for each
    one after, so a pad never runs out of slots however long this runs.
    """

    def __init__(self, fd: int):
        self.fd = fd
        self.effect_id = -1
        # Set once the pad refuses: no more tries on this descriptor.
        self.broken = False

    def pulse(self, strong: float, weak: float, ms: int) -> None:
        effect = FFEffect()
        effect.type = FF_RUMBLE
        effect.id = self.effect_id
        effect.replay.length = max(1, min(MAX_PULSE_MS, int(ms)))
        effect.u.rumble.strong_magnitude = _magnitude(strong)
        effect.u.rumble.weak_magnitude = _magnitude(weak)
        buf = bytearray(effect)
        try:
            fcntl.ioctl(self.fd, EVIOCSFF, buf)
            self.effect_id = FFEffect.from_buffer(buf).id
            os.write(self.fd, linux.pack_event(EV_FF, self.effect_id, 1))
        except OSError:
            self.broken = True
            raise

    def stop(self) -> None:
        if self.effect_id < 0 or self.broken:
            return
        try:
            os.write(self.fd, linux.pack_event(EV_FF, self.effect_id, 0))
        except OSError:
            pass

    def release(self) -> None:
        """Stop and give the slot back; the descriptor stays the pad's."""
        if self.effect_id < 0:
            return
        self.stop()
        try:
            fcntl.ioctl(self.fd, EVIOCRMFF, self.effect_id)
        except OSError:
            pass
        self.effect_id = -1


# Who may cut whom off: a pattern plays out unless one of the same or a
# higher rank asks to play.
DETENT, HOLD, FEEDBACK_RANK, REQUESTED = 0, 1, 2, 3


class Haptics:
    """Plays patterns on every pad that can rumble, timed by the daemon.

    play() starts a pattern at once, tick() starts each next pulse when it
    is due, and next_deadline() tells the daemon's select() when that is.
    """

    def __init__(self, strength: float = 1.0):
        self.strength = strength
        self._steps: list[Pulse] = []
        self._at: float | None = None
        self._rank = -1
        self._busy_until = 0.0

    @property
    def playing(self) -> bool:
        return self._at is not None

    def next_deadline(self) -> float | None:
        return self._at

    def play(self, pulses: list[Pulse], rank: int, now: float, motors) -> bool:
        """Start `pulses` now, unless a higher-ranked pattern is playing.

        A detent plays only when nothing does, so scrolling never chops up
        a pattern. False when nothing could take it.
        """
        busy = self._at is not None or now < self._busy_until
        if busy and rank < self._rank:
            return False
        if busy and rank == DETENT:
            return False
        motors = [m for m in motors if not m.broken]
        if not motors or not pulses:
            return False
        self._steps = list(pulses)
        self._rank = rank
        self._at = now
        self.tick(now, motors)
        return True

    def tick(self, now: float, motors) -> None:
        while self._at is not None and now >= self._at:
            if not self._steps:
                self._at = None
                break
            pulse = self._steps.pop(0)
            for motor in motors:
                if motor.broken:
                    continue
                try:
                    motor.pulse(pulse.strong * self.strength, pulse.weak * self.strength, pulse.on)
                except OSError:
                    pass  # this pad cannot rumble after all; the rest still can
            self._busy_until = now + pulse.on / 1000
            self._at = (now + (pulse.on + pulse.off) / 1000) if self._steps else None
            if self._at is None:
                break

    def stop(self, motors) -> None:
        self._steps = []
        self._at = None
        self._busy_until = 0.0
        self._rank = -1
        for motor in motors:
            motor.stop()
