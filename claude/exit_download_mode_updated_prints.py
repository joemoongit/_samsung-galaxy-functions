#!/usr/bin/env python3
"""
Exit Samsung download mode (Odin protocol) without flashing anything.

Sends only: handshake -> begin session -> end session -> reboot.
No flash / write commands are ever sent.

Requirements:
  pip install pyserial
  Samsung USB Driver for Mobile Phones installed (NOT Zadig/WinUSB on the phone).
  Phone sitting on the actual "Downloading..." screen, with enough battery.

Usage:
  python exit_download_mode.py --list
  python exit_download_mode.py            # auto-detect the Samsung COM port
  python exit_download_mode.py --port COM8
"""
import argparse
import struct
import sys
import time

import serial
from serial.tools import list_ports

SAMSUNG_VID = 0x04E8
PACKET_SIZE = 1024

# Control packet types (from Heimdall's source)
SESSION = 0x64      # begin session
END_SESSION = 0x67  # end session / reboot

# Sub-requests
BEGIN = 0x00
END = 0x00
REBOOT = 0x01


def control_packet(packet_type, request, *extra):
    """1024-byte zero-padded control packet of little-endian uint32s."""
    body = struct.pack("<II", packet_type, request)
    for value in extra:
        body += struct.pack("<I", value)
    return body.ljust(PACKET_SIZE, b"\x00")


def find_port():
    for p in list_ports.comports():
        if p.vid == SAMSUNG_VID:
            return p.device
    return None


def expect_reply(ser, step, packet_type):
    """Read a reply and verify it echoes the expected packet type."""
    data = ser.read(64)
    print(f"  reply: {data[:16]!r} ({len(data)} bytes)")
    if len(data) < 4:
        print(f"FAILED at '{step}': no reply from the phone.")
        return False
    got = struct.unpack("<I", data[:4])[0]
    if got != packet_type:
        print(f"FAILED at '{step}': expected packet type 0x{packet_type:02X}, "
              f"got 0x{got:02X}.")
        return False
    return True


def main():
    ap = argparse.ArgumentParser(description="Exit Samsung download mode.")
    ap.add_argument("--port", help="COM port, e.g. COM8 (auto-detected if omitted)")
    ap.add_argument("--list", action="store_true", help="list serial ports and exit")
    ap.add_argument("--no-reboot", action="store_true", help="end session only")
    args = ap.parse_args()

    if args.list:
        for p in list_ports.comports():
            vid = f"{p.vid:04X}" if p.vid else "----"
            pid = f"{p.pid:04X}" if p.pid else "----"
            print(f"{p.device}: {p.description} [VID {vid} PID {pid}]")
        return 0

    port = args.port or find_port()
    if not port:
        print("No Samsung (VID 04E8) COM port found.")
        print("Put the phone on the Downloading screen, install Samsung's USB")
        print("driver, and make sure Zadig/WinUSB is not bound to the phone.")
        return 1

    print(f"Using {port}")
    try:
        ser = serial.Serial(port, baudrate=115200, timeout=3, write_timeout=3)
    except serial.SerialException as exc:
        print(f"Could not open {port}: {exc}")
        print("Close Odin, Smart Switch, Heimdall or anything else using the port.")
        return 3

    try:
        # 1. Handshake
        print("Handshake...")
        ser.write(b"ODIN")
        reply = ser.read(8)
        print(f"  reply: {reply!r}")
        if b"LOKE" not in reply:
            print("FAILED at 'handshake': no LOKE reply. Is the phone on the "
                  "Downloading screen?")
            return 2

        # 2. Begin session
        print("Beginning session...")
        ser.write(control_packet(SESSION, BEGIN))
        if not expect_reply(ser, "begin session", SESSION):
            return 2

        # 3. End session
        print("Ending session...")
        ser.write(control_packet(END_SESSION, END))
        if not expect_reply(ser, "end session", END_SESSION):
            return 2

        if args.no_reboot:
            print("Session ended (reboot skipped).")
            return 0

        # 4. Reboot. The phone restarts and the COM port disappears, so a
        #    write/read error here means the reboot worked.
        print("Rebooting device...")
        try:
            ser.write(control_packet(END_SESSION, REBOOT))
            ser.read(64)
        except (serial.SerialException, OSError):
            pass
        time.sleep(1)
        print("Reboot sent. The phone should restart now.")
        return 0
    except (serial.SerialException, OSError) as exc:
        print(f"Serial error before the reboot step: {exc}")
        return 3
    finally:
        try:
            ser.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
