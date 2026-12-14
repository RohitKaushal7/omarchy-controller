"""The Wayland sinks against a fake compositor on a private socket.

The fake answers the registry and sync, and records every request, so the
wire format is checked without touching the real session.
"""

from __future__ import annotations

import array
import errno
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

from helpers import ROOT  # noqa: F401
from padd import linux, wayland
from padd.codes import code

GLOBALS = [("wl_seat", 9), (wayland.KEYBOARD_MANAGER, 1), (wayland.POINTER_MANAGER, 2)]


def _string(text: str) -> bytes:
    raw = text.encode() + b"\0"
    return struct.pack("<I", len(raw)) + raw + b"\0" * (-len(raw) % 4)


class FakeCompositor:
    def __init__(self, path: str):
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(path)
        self.server.listen(1)
        self.requests: list[tuple[int, int, bytes]] = []
        self.fds: list[int] = []  # every descriptor received, in order
        self.registry = 0
        self.accepted = 0
        # Set: every client's requests from now on are left unread, as by a
        # compositor that has stalled. Cleared: it reads again.
        self.stall = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _send(self, conn, obj, opcode, payload=b""):
        conn.sendall(struct.pack("<II", obj, ((8 + len(payload)) << 16) | opcode) + payload)

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.accepted += 1
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        with conn:
            self._read(conn)

    def _read(self, conn):
        buffer = b""
        while True:
            while self.stall.is_set():
                time.sleep(0.01)
            fdbuf = array.array("i")
            try:
                data, ancdata, _flags, _ = conn.recvmsg(65536, socket.CMSG_SPACE(4 * 4))
            except OSError:
                return
            if not data:
                return
            for level, kind, cmsg in ancdata:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    fdbuf.frombytes(cmsg[: len(cmsg) - len(cmsg) % 4])
                    self.fds.extend(fdbuf)
            buffer += data
            while len(buffer) >= 8:
                obj, header = struct.unpack_from("<II", buffer)
                size, opcode = header >> 16, header & 0xFFFF
                if len(buffer) < size:
                    break
                body, buffer = buffer[8:size], buffer[size:]
                self.requests.append((obj, opcode, body))
                if obj == 1 and opcode == 1:  # get_registry
                    self.registry = struct.unpack("<I", body)[0]
                    for name, (interface, version) in enumerate(GLOBALS, start=1):
                        self._send(conn, self.registry, 0, struct.pack("<I", name) + _string(interface)
                                   + struct.pack("<I", version))
                elif obj == 1 and opcode == 0:  # sync
                    self._send(conn, struct.unpack("<I", body)[0], 0, struct.pack("<I", 0))

    def close(self):
        self.server.close()


class WaylandTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.env = {k: os.environ.get(k) for k in ("XDG_RUNTIME_DIR", "WAYLAND_DISPLAY")}
        os.environ["XDG_RUNTIME_DIR"] = self.dir.name
        os.environ["WAYLAND_DISPLAY"] = "fake-0"
        self.fake = FakeCompositor(os.path.join(self.dir.name, "fake-0"))

    def tearDown(self):
        self.fake.close()
        for key, value in self.env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.dir.cleanup()

    def requests_on(self, obj):
        return [(op, body) for o, op, body in self.fake.requests if o == obj]

    def test_registry_lists_both_protocols(self):
        self.assertEqual(wayland.available(), [wayland.KEYBOARD_MANAGER, wayland.POINTER_MANAGER])

    def test_keyboard_sends_keymap_keys_and_modifiers(self):
        kb = wayland.VirtualKeyboard()
        meta, space = code("KEY_LEFTMETA"), code("KEY_SPACE")
        kb.send([(linux.EV_KEY, meta, 1)])
        kb.send([(linux.EV_KEY, space, 1)])
        kb.send([(linux.EV_KEY, space, 0)])
        kb.send([(linux.EV_KEY, meta, 0)])
        kb.conn.roundtrip()
        ops = self.requests_on(kb.keyboard)
        keymap_op, keymap_body = ops[0]
        self.assertEqual(keymap_op, 0)
        fmt, size = struct.unpack("<II", keymap_body)
        self.assertEqual((fmt, size), (1, len(wayland.KEYMAP)))
        self.assertEqual(len(self.fake.fds), 1, "the keymap travels as one descriptor")
        self.assertEqual(os.pread(self.fake.fds[0], size, 0), wayland.KEYMAP)
        os.close(self.fake.fds[0])
        sent = [(op, struct.unpack("<III", body)[1:] if op == 1 else struct.unpack("<IIII", body)[0])
                for op, body in ops[1:]]
        self.assertEqual(sent, [(1, (meta, 1)), (2, 64), (1, (space, 1)), (1, (space, 0)),
                                (1, (meta, 0)), (2, 0)])
        kb.close()

    def test_pointer_motion_buttons_and_wheel(self):
        mouse = wayland.VirtualPointer()
        mouse.send([(linux.EV_REL, code("REL_X"), 3), (linux.EV_REL, code("REL_Y"), -2)])
        mouse.send([(linux.EV_KEY, code("BTN_LEFT"), 1)])
        mouse.send([(linux.EV_REL, code("REL_WHEEL_HI_RES"), 120), (linux.EV_REL, code("REL_WHEEL"), 1)])
        mouse.send([(linux.EV_REL, code("REL_HWHEEL_HI_RES"), 60)])
        mouse.conn.roundtrip()
        ops = self.requests_on(mouse.pointer)
        names = [op for op, _ in ops]
        self.assertEqual(names, [0, 4, 2, 4, 5, 7, 4, 5, 3, 4])
        _t, dx, dy = struct.unpack("<Iii", ops[0][1])
        self.assertEqual((dx, dy), (3 * 256, -2 * 256))
        self.assertEqual(struct.unpack("<III", ops[2][1])[1:], (code("BTN_LEFT"), 1))
        _t, axis, value, steps = struct.unpack("<IIii", ops[5][1])
        self.assertEqual((axis, value, steps), (0, -15 * 256, -1))  # wheel up scrolls up
        _t, axis, value = struct.unpack("<IIi", ops[8][1])
        self.assertEqual((axis, value), (1, int(7.5 * 256)))  # right is positive
        mouse.close()

    def test_every_send_after_the_handshake_is_bounded(self):
        conn = wayland.Connection()
        try:
            self.assertEqual(conn.sock.gettimeout(), wayland.SEND_S)
            conn.roundtrip()
            self.assertEqual(conn.sock.gettimeout(), wayland.SEND_S, "a read left its own bound behind")
            conn.drain()
            self.assertEqual(conn.sock.gettimeout(), wayland.SEND_S)
        finally:
            conn.close()

    def _flood(self, sink, events, limit=5.0):
        """Send until the sink fails, in a thread; (error, seconds to fail)."""
        outcome = {}

        def run():
            start = time.monotonic()
            try:
                while time.monotonic() - start < limit:
                    sink.send(events)
                outcome["error"] = None
            except wayland.WaylandError as exc:
                outcome["error"] = exc
            outcome["took"] = time.monotonic() - start

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(limit + 2)
        self.assertFalse(thread.is_alive(), "a send is still waiting on the compositor")
        return outcome["error"], outcome["took"]

    def test_a_compositor_that_stops_reading_fails_the_send_in_time(self):
        kb = wayland.VirtualKeyboard()
        space = code("KEY_SPACE")
        kb.send([(linux.EV_KEY, space, 1)])
        kb.send([(linux.EV_KEY, space, 0)])
        self.fake.stall.set()
        with mock.patch.object(wayland, "SEND_S", 0.2):
            error, _took = self._flood(kb, [(linux.EV_KEY, space, 1), (linux.EV_KEY, space, 0)])
        self.assertIsInstance(error, wayland.WaylandError, "the sends never failed")
        self.assertEqual(error.errno, errno.ETIMEDOUT)
        self.assertFalse(kb.is_open, "the broken stream is dropped, so the compositor lets go of the keys")
        self.assertTrue(kb.stalled)

    def test_while_stalled_input_fails_at_once_without_reconnecting(self):
        mouse = wayland.VirtualPointer()
        motion = [(linux.EV_REL, code("REL_X"), 1)]
        mouse.send(motion)
        self.fake.stall.set()
        with mock.patch.object(wayland, "SEND_S", 0.2):
            self._flood(mouse, motion)
        accepted = self.fake.accepted
        start = time.monotonic()
        for _ in range(200):
            with self.assertRaises(wayland.WaylandError) as caught:
                mouse.send(motion)
            self.assertEqual(caught.exception.errno, errno.EAGAIN)
        self.assertLess(time.monotonic() - start, 0.2, "each send while stalled must return at once")
        self.assertEqual(self.fake.accepted, accepted, "no reconnect before the pause is over")

    def test_it_reconnects_after_the_pause_once_the_compositor_reads_again(self):
        mouse = wayland.VirtualPointer()
        motion = [(linux.EV_REL, code("REL_X"), 1)]
        mouse.send(motion)
        self.fake.stall.set()
        with mock.patch.object(wayland, "SEND_S", 0.2), mock.patch.object(wayland, "RETRY_S", 0.3):
            self._flood(mouse, motion)
            self.fake.stall.clear()
            time.sleep(0.35)
            mouse.send(motion)
        self.assertTrue(mouse.is_open)
        self.assertFalse(mouse.stalled)
        mouse.close()

    def test_the_pause_doubles_while_the_compositor_stays_stalled(self):
        mouse = wayland.VirtualPointer()
        with mock.patch.object(wayland, "RETRY_S", 1.0), mock.patch.object(wayland, "RETRY_MAX_S", 3.0):
            for expected in (1.0, 2.0, 3.0, 3.0):
                mouse._failed(wayland.WaylandError(errno.ETIMEDOUT, "stalled"))
                self.assertEqual(mouse._backoff, expected)
            mouse._retry_at = 0.0
            mouse.send([(linux.EV_REL, code("REL_X"), 1)])
        self.assertEqual(mouse._backoff, 0.0, "a send that goes through starts the pause over")
        mouse.close()

    def test_a_refused_connection_is_retried_at_once(self):
        # A compositor that is restarting is not a stalled one.
        mouse = wayland.VirtualPointer()
        mouse._failed(wayland.WaylandError(errno.ECONNREFUSED, "refused"))
        self.assertFalse(mouse.stalled)

    def test_missing_protocol_is_reported(self):
        GLOBALS.remove((wayland.POINTER_MANAGER, 2))
        try:
            with self.assertRaises(wayland.WaylandError):
                wayland.VirtualPointer().open()
        finally:
            GLOBALS.append((wayland.POINTER_MANAGER, 2))


class SilentCompositorTest(unittest.TestCase):
    """A compositor that has stopped answering, or accepting."""

    def test_the_handshake_gives_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "silent-0")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(1)  # connects, never accepted, never answered
            outcome = {}

            def connect():
                try:
                    wayland.Connection().close()
                    outcome["error"] = None
                except wayland.WaylandError as exc:
                    outcome["error"] = exc

            env = {"XDG_RUNTIME_DIR": tmp, "WAYLAND_DISPLAY": path}
            try:
                with mock.patch.dict(os.environ, env), mock.patch.object(wayland, "ROUNDTRIP_S", 0.3):
                    start = time.monotonic()
                    # In a thread, so a handshake that hangs fails the test
                    # instead of hanging the suite.
                    thread = threading.Thread(target=connect, daemon=True)
                    thread.start()
                    thread.join(5)
                    took = time.monotonic() - start
                self.assertFalse(thread.is_alive(), "the handshake is still waiting")
                self.assertIsInstance(outcome["error"], wayland.WaylandError)
                self.assertEqual(outcome["error"].errno, errno.ETIMEDOUT)
                self.assertLess(took, 2)
            finally:
                server.close()

    def test_a_full_queue_of_new_clients_fails_the_connect(self):
        # A compositor that stopped accepting: its listen queue is full, so
        # a blocking connect would wait for it for good.
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "wedged-0")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(0)
            queued = []
            try:
                while True:
                    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    client.setblocking(False)
                    queued.append(client)
                    try:
                        client.connect(path)
                    except BlockingIOError:
                        break  # full
                    self.assertLess(len(queued), 64, "the queue never filled")
                outcome = {}

                def connect():
                    try:
                        wayland.Connection().close()
                        outcome["error"] = None
                    except wayland.WaylandError as exc:
                        outcome["error"] = exc

                env = {"XDG_RUNTIME_DIR": tmp, "WAYLAND_DISPLAY": path}
                with mock.patch.dict(os.environ, env), mock.patch.object(wayland, "ROUNDTRIP_S", 0.3):
                    start = time.monotonic()
                    thread = threading.Thread(target=connect, daemon=True)
                    thread.start()
                    thread.join(5)
                    took = time.monotonic() - start
                self.assertFalse(thread.is_alive(), "the connect is still waiting")
                self.assertIsInstance(outcome["error"], wayland.WaylandError)
                self.assertLess(took, 2)
            finally:
                for client in queued:
                    client.close()
                server.close()


if __name__ == "__main__":
    unittest.main()
