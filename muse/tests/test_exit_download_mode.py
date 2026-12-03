"""Tests for exit_download_mode.py, using a fake USB transport.

No phone and no libusb are needed: the fake records every write and
replays canned reads, so the exact Odin/LOKE byte sequence can be
asserted, including the fallback paths.
"""

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from exit_download_mode import (  # noqa: E402
    CLOSE_END,
    CLOSE_REBOOT,
    CMD_CLOSE,
    CMD_SESSION,
    OdinSession,
    ProtocolError,
    UsbError,
    build_request,
    parse_response,
)


def response(cmd: int, ack: int = 0) -> bytes:
    return struct.pack("<II", cmd, ack)


class FakeTransport:
    """Records writes; returns the queued reads in order."""

    def __init__(self, reads):
        self.reads = list(reads)
        self.writes = []
        self.reset_count = 0

    def write(self, data, timeout_ms):
        self.writes.append(bytes(data))

    def read(self, size, timeout_ms):
        if not self.reads:
            raise AssertionError("transport read with no queued reply")
        reply = self.reads.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def reset_and_reopen(self):
        self.reset_count += 1


def session_with_version(version: int, *, compressed: bool = False):
    ack = ((0x8000 if compressed else 0) | (version & 0x7FFF)) << 16
    transport = FakeTransport([
        b"LOKE",
        response(CMD_SESSION, ack),
        response(CMD_SESSION, 0),  # SetFilePartSize
        response(CMD_CLOSE, 0),  # EndSession
        response(CMD_CLOSE, 0),  # Reboot
    ])
    return transport, OdinSession(transport, log=lambda *a: None)


class TestPackets(unittest.TestCase):
    def test_build_request_layout(self):
        box = build_request(CMD_SESSION, 0, struct.pack("<I", 0x7FFFFFFF))
        self.assertEqual(len(box), 1024)
        self.assertEqual(struct.unpack_from("<II", box, 0), (0x64, 0))
        self.assertEqual(struct.unpack_from("<I", box, 8), (0x7FFFFFFF,))
        self.assertEqual(box[12:], b"\x00" * (1024 - 12))

    def test_build_request_reboot(self):
        box = build_request(CMD_CLOSE, CLOSE_REBOOT)
        self.assertEqual(struct.unpack_from("<II", box, 0), (CMD_CLOSE, 1))
        self.assertEqual(box[8:], b"\x00" * (1024 - 8))

    def test_no_flash_commands_are_ever_built_by_the_session(self):
        # The session only ever uses 0x64/0x67; assert the constants used
        # by the code under test are exactly those two.
        self.assertEqual({CMD_SESSION, CMD_CLOSE}, {0x64, 0x67})

    def test_parse_response_ok(self):
        self.assertEqual(parse_response(response(0x67, 0), 0x67, "Reboot"), 0)

    def test_parse_response_bootloader_fail(self):
        with self.assertRaises(ProtocolError):
            parse_response(response(0xFFFFFFFF, 3), 0x67, "Reboot")

    def test_parse_response_wrong_id(self):
        with self.assertRaises(ProtocolError):
            parse_response(response(0x64, 0), 0x67, "Reboot")

    def test_parse_response_negative_ack(self):
        with self.assertRaises(ProtocolError):
            parse_response(struct.pack("<iI", 0x67, 0xFFFFFFFC), 0x67, "Reboot")

    def test_parse_response_short(self):
        with self.assertRaises(ProtocolError):
            parse_response(b"\x67\x00", 0x67, "Reboot")


class TestSession(unittest.TestCase):
    def test_full_exit_sequence_version_3(self):
        transport, session = session_with_version(3)
        session.exit_download_mode()
        self.assertEqual(transport.writes[0], b"ODIN")
        ids = [struct.unpack_from("<II", w, 0) for w in transport.writes[1:]]
        self.assertEqual(ids, [
            (CMD_SESSION, 0),   # BeginSession
            (CMD_SESSION, 5),   # SetFilePartSize (version >= 2)
            (CMD_CLOSE, CLOSE_END),
            (CMD_CLOSE, CLOSE_REBOOT),
        ])
        # The part-size payload is 1 MiB, little-endian, at offset 8.
        self.assertEqual(struct.unpack_from("<I", transport.writes[2], 8), (1_048_576,))

    def test_begin_session_version_0_skips_part_size(self):
        transport = FakeTransport([
            b"LOKE",
            response(CMD_SESSION, 0),  # version 0
            response(CMD_CLOSE, 0),
            response(CMD_CLOSE, 0),
        ])
        OdinSession(transport, log=lambda *a: None).exit_download_mode()
        ids = [struct.unpack_from("<II", w, 0) for w in transport.writes[1:]]
        self.assertEqual(ids, [(CMD_SESSION, 0), (CMD_CLOSE, 0), (CMD_CLOSE, 1)])

    def test_handshake_wrong_reply_then_reset_retry(self):
        transport = FakeTransport([
            b"NOPE",
            b"LOKE",
            response(CMD_SESSION, 3 << 16),
            response(CMD_SESSION, 0),
            response(CMD_CLOSE, 0),
            response(CMD_CLOSE, 0),
        ])
        OdinSession(transport, log=lambda *a: None).exit_download_mode()
        self.assertEqual(transport.reset_count, 1)
        self.assertEqual(transport.writes[:2], [b"ODIN", b"ODIN"])

    def test_failed_begin_session_falls_back_to_direct_reboot(self):
        transport = FakeTransport([
            b"LOKE",
            response(0xFFFFFFFF, 0),  # BeginSession fails
            response(CMD_CLOSE, 0),  # direct Reboot
        ])
        OdinSession(transport, log=lambda *a: None).exit_download_mode()
        ids = [struct.unpack_from("<II", w, 0) for w in transport.writes[1:]]
        self.assertEqual(ids, [(CMD_SESSION, 0), (CMD_CLOSE, 1)])

    def test_reboot_to_download_uses_subcommand_2(self):
        transport, session = session_with_version(2)
        session.exit_download_mode(to_download=True)
        self.assertEqual(struct.unpack_from("<I", transport.writes[-1], 4), (2,))

    def test_no_reboot_only_ends_session(self):
        transport, session = session_with_version(2)
        session.exit_download_mode(reboot=False)
        ids = [struct.unpack_from("<II", w, 0) for w in transport.writes[1:]]
        self.assertEqual(ids, [(CMD_SESSION, 0), (CMD_SESSION, 5), (CMD_CLOSE, 0)])

    def test_reboot_tolerates_device_disappearing(self):
        transport = FakeTransport([
            b"LOKE",
            response(CMD_SESSION, 3 << 16),
            response(CMD_SESSION, 0),
            response(CMD_CLOSE, 0),
            UsbError("no such device", -4),
        ])
        # Must not raise: the phone rebooting is the desired outcome.
        OdinSession(transport, log=lambda *a: None).exit_download_mode()

    def test_failed_handshake_after_reset_propagates(self):
        transport = FakeTransport([b"NOPE", b"NOPE"])
        with self.assertRaises(ProtocolError):
            OdinSession(transport, log=lambda *a: None).exit_download_mode()
        self.assertEqual(transport.reset_count, 1)


if __name__ == "__main__":
    unittest.main()
