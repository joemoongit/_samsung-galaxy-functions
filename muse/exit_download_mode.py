#!/usr/bin/env python3
"""Exit Samsung Download Mode (Odin/LOKE) and reboot, as ReiBoot does.

How it works (public protocol, as implemented by Heimdall's
``close-pc-screen`` action and by odin4; no flashing is involved):

1. Find the phone over USB: Samsung VID ``0x04E8``, a known Download Mode
   PID, and the CDC-Data interface (class ``0x0A``) with one bulk-IN and
   one bulk-OUT endpoint.
2. Handshake: write ``ODIN``, read back ``LOKE``.
3. Begin a session: a 1024-byte little-endian request box
   ``id=0x64, data=0x00, intData[0]=0x7FFFFFFF``.  If the bootloader
   reports version >= 2, follow with ``0x64/0x05`` setting a 1 MiB part
   size, exactly as Heimdall/odin4 do.
4. End the session: ``id=0x67, data=0x00``.
5. Reboot: ``id=0x67, data=0x01`` (``0x02`` reboots back into Download
   Mode).  The 8-byte reply is ``id`` echoed, or ``0xFFFFFFFF`` on
   failure, plus an ``ack`` status word.

Only ``0x64`` (session) and ``0x67`` (close/reboot) commands are ever
sent.  PIT (``0x65``) and file-flash (``0x66``) commands are not in this
program at all, so it cannot flash, erase, or modify the phone.

Caveats, copied from the reference implementations:

- Run this only while no flash is in progress, with the phone already
  in Download Mode and connected by USB.
- After a failed or malformed session the bootloader stays enumerated
  but stops answering ``ODIN`` until the phone is put back into
  Download Mode.  Re-enter Download Mode before retrying.
- ``adb``/fastboot cannot do this: neither runs in Download Mode.

Requires libusb-1.0 (already present via Homebrew on this Mac at
``/opt/homebrew/lib/libusb-1.0.dylib``; on Linux install
``libusb-1.0-0``).  No third-party Python packages are needed: USB is
reached through ``ctypes`` only.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import struct
import sys
import time
from dataclasses import dataclass

SAMSUNG_VID = 0x04E8
DOWNLOAD_PIDS = (0x6601, 0x685D, 0x68C3, 0x68EF, 0x4EEE, 0x4EEF)
NORMAL_MODE_PID = 0x6860  # MTP/Android: never Download Mode, even with CDC-Data.
CDC_DATA_CLASS = 0x0A

REQUEST_SIZE = 1024
RESPONSE_SIZE = 512  # Read at least this much: newer bootloaders reply longer.
BOOTLOADER_FAIL = 0xFFFFFFFF

CMD_SESSION = 0x64
CMD_CLOSE = 0x67
SESSION_BEGIN = 0x00
SESSION_PART_SIZE = 0x05
CLOSE_END = 0x00
CLOSE_REBOOT = 0x01
CLOSE_REBOOT_TO_DOWNLOAD = 0x02

PART_SIZE = 1_048_576

TIMEOUT_HANDSHAKE_MS = 2000
TIMEOUT_CONTROL_MS = 10_000
TIMEOUT_ZLP_MS = 100
RETRY_COUNT = 5


class ToolError(Exception):
    """User-facing failure; message is safe to print as-is."""


class NoDeviceError(ToolError):
    pass


class ProtocolError(ToolError):
    pass


class UsbError(ToolError):
    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__(message)
        self.code = code

    @property
    def is_access(self) -> bool:
        return self.code == -3  # LIBUSB_ERROR_ACCESS

    @property
    def is_no_device(self) -> bool:
        return self.code == -4  # LIBUSB_ERROR_NO_DEVICE


def build_request(cmd: int, subcmd: int, payload: bytes = b"") -> bytes:
    """One 1024-byte Odin request box, little-endian, zero-padded."""
    if len(payload) > REQUEST_SIZE - 8:
        raise ValueError("payload too large for a request box")
    box = bytearray(REQUEST_SIZE)
    struct.pack_into("<II", box, 0, cmd, subcmd)
    box[8 : 8 + len(payload)] = payload
    return bytes(box)


def parse_response(data: bytes, expected_id: int, context: str) -> int:
    """Validate an 8-byte Odin response box; return its ack word."""
    if len(data) < 8:
        raise ProtocolError(f"{context}: short reply ({len(data)} bytes)")
    resp_id, ack = struct.unpack_from("<iI", data, 0)
    if resp_id == -1:  # 0xFFFFFFFF unsigned
        raise ProtocolError(f"{context}: bootloader failure (ack={ack})")
    if resp_id != expected_id:
        raise ProtocolError(
            f"{context}: unexpected reply id 0x{resp_id & 0xFFFFFFFF:08x}, "
            f"expected 0x{expected_id:02x}"
        )
    ack_signed = struct.unpack_from("<i", data, 4)[0]
    if ack_signed < 0:
        raise ProtocolError(f"{context}: bootloader error code {ack_signed}")
    return ack


@dataclass(frozen=True)
class DeviceInfo:
    vid: int
    pid: int
    bus: int
    address: int
    interface: int
    alt_setting: int
    endpoint_in: int
    endpoint_out: int
    out_max_packet_size: int

    @property
    def is_known_download_pid(self) -> bool:
        return self.pid in DOWNLOAD_PIDS

    @property
    def is_normal_mode(self) -> bool:
        return self.pid == NORMAL_MODE_PID

    def describe(self) -> str:
        kind = (
            "Download Mode"
            if self.is_known_download_pid
            else "normal Android (not Download Mode)"
            if self.is_normal_mode
            else "Samsung device (unknown PID)"
        )
        return (
            f"{self.vid:04x}:{self.pid:04x} bus {self.bus} addr {self.address} "
            f"iface {self.interface} ep-in 0x{self.endpoint_in:02x} "
            f"ep-out 0x{self.endpoint_out:02x} [{kind}]"
        )


class OdinSession:
    """One Odin session over an already-open transport.

    The transport needs only ``write(data, timeout_ms)`` and
    ``read(size, timeout_ms) -> bytes`` plus ``reset_and_reopen()``.
    A transport's ``write`` must send a zero-length packet after a
    write whose length is a multiple of the OUT endpoint's
    ``wMaxPacketSize`` (Heimdall sends an empty transfer after every
    packet; odin4 sends a ZLP on multiples of the max packet size and
    disables ZLPs if one is not acknowledged).  The libusb transport
    below does that; the fake transport in the tests records writes
    verbatim and is exempt.
    """

    def __init__(self, transport, log=print) -> None:
        self._t = transport
        self._log = log

    def handshake(self) -> None:
        self._t.write(b"ODIN", TIMEOUT_HANDSHAKE_MS)
        reply = self._t.read(RESPONSE_SIZE, TIMEOUT_HANDSHAKE_MS)
        if len(reply) < 4 or reply[:4] != b"LOKE":
            raise ProtocolError(
                f"handshake: expected 'LOKE', got {reply[:16]!r} "
                "(is the phone in Download Mode, not booted Android?)"
            )
        self._log("Handshake successful (ODIN -> LOKE).")

    def command(
        self, cmd: int, subcmd: int, payload: bytes = b"",
        context: str = "command", allow_disconnect: bool = False,
    ) -> int:
        self._t.write(build_request(cmd, subcmd, payload), TIMEOUT_CONTROL_MS)
        try:
            reply = self._t.read(RESPONSE_SIZE, TIMEOUT_CONTROL_MS)
        except UsbError as exc:
            # The phone may reboot (and vanish from USB) as soon as the
            # reboot packet lands, before any reply can be read.
            if allow_disconnect and exc.is_no_device:
                self._log(f"{context}: device disappeared from USB; assuming it rebooted.")
                return 0
            raise
        return parse_response(reply, cmd, context)

    def begin_session(self) -> int:
        ack = self.command(
            CMD_SESSION, SESSION_BEGIN, struct.pack("<I", 0x7FFFFFFF),
            context="BeginSession",
        )
        version = (ack >> 16) & 0x7FFF
        self._log(f"Session begun; bootloader protocol version {version}.")
        if version != 0:
            self.command(
                CMD_SESSION, SESSION_PART_SIZE, struct.pack("<I", PART_SIZE),
                context="SetFilePartSize",
            )
        return version

    def end_session(self) -> None:
        self.command(CMD_CLOSE, CLOSE_END, context="EndSession")

    def reboot(self, *, to_download: bool = False) -> None:
        subcmd = CLOSE_REBOOT_TO_DOWNLOAD if to_download else CLOSE_REBOOT
        self.command(CMD_CLOSE, subcmd, context="Reboot", allow_disconnect=True)

    def exit_download_mode(self, *, reboot: bool = True, to_download: bool = False) -> None:
        """Handshake, begin/end session, then reboot (Heimdall's sequence)."""
        try:
            self.handshake()
        except (ProtocolError, UsbError):
            # Some bootloaders stay silent after a previous session left
            # them in an odd state; odin4 resets the USB device once and
            # retries the handshake, never unconditionally.
            self._log("No handshake reply; resetting USB and retrying once...")
            self._t.reset_and_reopen()
            self.handshake()

        try:
            self.begin_session()
        except (ProtocolError, UsbError) as exc:
            # odin4 sends the reboot command after the handshake alone
            # when it has no firmware to flash, so a failed BeginSession
            # need not be fatal.  Try the reboot directly.
            self._log(f"BeginSession failed ({exc}); trying the reboot command directly...")
            if reboot:
                self.reboot(to_download=to_download)
            return

        try:
            self.end_session()
        except (ProtocolError, UsbError) as exc:
            self._log(f"EndSession failed ({exc}); trying the reboot command anyway...")
        if reboot:
            self.reboot(to_download=to_download)


# ---------------------------------------------------------------------------
# libusb transport (ctypes, stdlib only)
# ---------------------------------------------------------------------------

_c_void_p = ctypes.c_void_p
_c_int = ctypes.c_int


class _DeviceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8), ("bDescriptorType", ctypes.c_uint8),
        ("bcdUSB", ctypes.c_uint16), ("bDeviceClass", ctypes.c_uint8),
        ("bDeviceSubClass", ctypes.c_uint8), ("bDeviceProtocol", ctypes.c_uint8),
        ("bMaxPacketSize0", ctypes.c_uint8), ("idVendor", ctypes.c_uint16),
        ("idProduct", ctypes.c_uint16), ("bcdDevice", ctypes.c_uint16),
        ("iManufacturer", ctypes.c_uint8), ("iProduct", ctypes.c_uint8),
        ("iSerialNumber", ctypes.c_uint8), ("bNumConfigurations", ctypes.c_uint8),
    ]


class _EndpointDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8), ("bDescriptorType", ctypes.c_uint8),
        ("bEndpointAddress", ctypes.c_uint8), ("bmAttributes", ctypes.c_uint8),
        ("wMaxPacketSize", ctypes.c_uint16), ("bInterval", ctypes.c_uint8),
        ("bRefresh", ctypes.c_uint8), ("bSynchAddress", ctypes.c_uint8),
        ("extra", _c_void_p), ("extra_length", _c_int),
    ]


class _InterfaceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8), ("bDescriptorType", ctypes.c_uint8),
        ("bInterfaceNumber", ctypes.c_uint8), ("bAlternateSetting", ctypes.c_uint8),
        ("bNumEndpoints", ctypes.c_uint8), ("bInterfaceClass", ctypes.c_uint8),
        ("bInterfaceSubClass", ctypes.c_uint8), ("bInterfaceProtocol", ctypes.c_uint8),
        ("iInterface", ctypes.c_uint8),
        ("endpoint", ctypes.POINTER(_EndpointDescriptor)),
        ("extra", _c_void_p), ("extra_length", _c_int),
    ]


class _Interface(ctypes.Structure):
    _fields_ = [
        ("altsetting", ctypes.POINTER(_InterfaceDescriptor)),
        ("num_altsetting", _c_int),
    ]


class _ConfigDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8), ("bDescriptorType", ctypes.c_uint8),
        ("wTotalLength", ctypes.c_uint16), ("bNumInterfaces", ctypes.c_uint8),
        ("bConfigurationValue", ctypes.c_uint8), ("iConfiguration", ctypes.c_uint8),
        ("bmAttributes", ctypes.c_uint8), ("bMaxPower", ctypes.c_uint8),
        ("interface", ctypes.POINTER(_Interface)),
        ("extra", _c_void_p), ("extra_length", _c_int),
    ]


_LIBUSB_ERRORS = {
    0: "success", -1: "I/O error", -2: "invalid parameter",
    -3: "access denied (permissions)", -4: "no such device",
    -5: "entity not found", -6: "resource busy", -7: "timeout",
    -8: "overflow", -9: "pipe error", -10: "interrupted",
    -11: "out of memory", -12: "not supported", -99: "other error",
}


def _load_libusb():
    names = []
    found = ctypes.util.find_library("usb-1.0")
    if found:
        names.append(found)
    names += [
        "/opt/homebrew/lib/libusb-1.0.dylib",
        "/usr/local/lib/libusb-1.0.dylib",
        "libusb-1.0.dylib", "libusb-1.0.so.0", "libusb-1.0.so",
        "libusb-1.0.dll",
    ]
    last_error = None
    for name in names:
        try:
            return ctypes.CDLL(name)
        except OSError as exc:
            last_error = exc
    raise NoDeviceError(
        "libusb-1.0 not found. Install it first, e.g. "
        "`brew install libusb` (macOS) or `sudo apt install libusb-1.0-0` "
        f"(Linux). Last error: {last_error}"
    )


class LibUsbTransport:
    """Real USB transport.  Use as a context manager."""

    def __init__(self, vid: int | None = None, pid: int | None = None,
                 lib=None) -> None:
        self._vid_filter = vid
        self._pid_filter = pid
        self._lib = lib if lib is not None else _load_libusb()
        self._ctx = _c_void_p()
        self._handle: _c_void_p | None = None
        self._device_list = None
        self._device = None
        self._info: DeviceInfo | None = None
        self._detached_kernel_driver = False
        self._supports_zlp = True
        self._setup_prototypes()
        rc = self._lib.libusb_init(ctypes.byref(self._ctx))
        if rc != 0:
            raise UsbError(f"libusb_init failed: {_LIBUSB_ERRORS.get(rc, rc)}", rc)

    def _setup_prototypes(self) -> None:
        lib = self._lib
        lib.libusb_init.argtypes = [ctypes.POINTER(_c_void_p)]
        lib.libusb_init.restype = _c_int
        lib.libusb_exit.argtypes = [_c_void_p]
        lib.libusb_exit.restype = None
        lib.libusb_get_device_list.argtypes = [_c_void_p, ctypes.POINTER(_c_void_p)]
        lib.libusb_get_device_list.restype = ctypes.c_ssize_t
        lib.libusb_free_device_list.argtypes = [_c_void_p, _c_int]
        lib.libusb_free_device_list.restype = None
        lib.libusb_get_device_descriptor.argtypes = [_c_void_p, ctypes.POINTER(_DeviceDescriptor)]
        lib.libusb_get_device_descriptor.restype = _c_int
        lib.libusb_get_bus_number.argtypes = [_c_void_p]
        lib.libusb_get_bus_number.restype = ctypes.c_uint8
        lib.libusb_get_device_address.argtypes = [_c_void_p]
        lib.libusb_get_device_address.restype = ctypes.c_uint8
        lib.libusb_get_active_config_descriptor.argtypes = [_c_void_p, ctypes.POINTER(_c_void_p)]
        lib.libusb_get_active_config_descriptor.restype = _c_int
        lib.libusb_get_config_descriptor.argtypes = [_c_void_p, ctypes.c_uint8, ctypes.POINTER(_c_void_p)]
        lib.libusb_get_config_descriptor.restype = _c_int
        lib.libusb_free_config_descriptor.argtypes = [_c_void_p]
        lib.libusb_free_config_descriptor.restype = None
        lib.libusb_open.argtypes = [_c_void_p, ctypes.POINTER(_c_void_p)]
        lib.libusb_open.restype = _c_int
        lib.libusb_close.argtypes = [_c_void_p]
        lib.libusb_close.restype = None
        for name in ("libusb_kernel_driver_active", "libusb_detach_kernel_driver",
                     "libusb_attach_kernel_driver", "libusb_claim_interface",
                     "libusb_release_interface", "libusb_clear_halt"):
            fn = getattr(lib, name)
            fn.argtypes = [_c_void_p, _c_int]
            fn.restype = _c_int
        lib.libusb_set_interface_alt_setting.argtypes = [_c_void_p, _c_int, _c_int]
        lib.libusb_set_interface_alt_setting.restype = _c_int
        lib.libusb_bulk_transfer.argtypes = [
            _c_void_p, ctypes.c_uint8, _c_void_p, _c_int,
            ctypes.POINTER(_c_int), ctypes.c_uint,
        ]
        lib.libusb_bulk_transfer.restype = _c_int
        lib.libusb_reset_device.argtypes = [_c_void_p]
        lib.libusb_reset_device.restype = _c_int

    # -- enumeration ----------------------------------------------------

    def _best_interface(self, device) -> DeviceInfo | None:
        config = _c_void_p()
        rc = self._lib.libusb_get_active_config_descriptor(device, ctypes.byref(config))
        if rc != 0 or not config:
            config = _c_void_p()
            rc = self._lib.libusb_get_config_descriptor(device, 0, ctypes.byref(config))
        if rc != 0 or not config:
            return None
        try:
            desc = _DeviceDescriptor()
            if self._lib.libusb_get_device_descriptor(device, ctypes.byref(desc)) != 0:
                return None
            cfg = ctypes.cast(config, ctypes.POINTER(_ConfigDescriptor)).contents
            best: DeviceInfo | None = None
            best_score = -1
            for i in range(cfg.bNumInterfaces):
                iface = cfg.interface[i]
                for j in range(iface.num_altsetting):
                    alt = iface.altsetting[j]
                    ep_in = ep_out = 0
                    out_mps = 0
                    bulk = 0
                    for k in range(alt.bNumEndpoints):
                        ep = alt.endpoint[k]
                        if (ep.bmAttributes & 0x03) != 0x02:  # bulk only
                            continue
                        bulk += 1
                        if ep.bEndpointAddress & 0x80:
                            ep_in = ep.bEndpointAddress
                        else:
                            ep_out = ep.bEndpointAddress
                            out_mps = ep.wMaxPacketSize
                    if not ep_in or not ep_out:
                        continue
                    score = 50 + (10 if bulk == 2 else 0)
                    if alt.bInterfaceClass == CDC_DATA_CLASS and alt.bNumEndpoints == 2:
                        score += 100
                    if score > best_score:
                        best_score = score
                        best = DeviceInfo(
                            vid=desc.idVendor, pid=desc.idProduct,
                            bus=self._lib.libusb_get_bus_number(device),
                            address=self._lib.libusb_get_device_address(device),
                            interface=alt.bInterfaceNumber, alt_setting=alt.bAlternateSetting,
                            endpoint_in=ep_in, endpoint_out=ep_out,
                            out_max_packet_size=out_mps or 512,
                        )
            return best
        finally:
            self._lib.libusb_free_config_descriptor(config)

    def _enumerate_devices(self):
        lst = _c_void_p()
        count = self._lib.libusb_get_device_list(self._ctx, ctypes.byref(lst))
        if count < 0:
            raise UsbError(f"failed to list USB devices: {_LIBUSB_ERRORS.get(count, count)}", int(count))
        devices = ctypes.cast(lst, ctypes.POINTER(_c_void_p))
        return lst, [devices[i] for i in range(count)]

    def list_devices(self) -> list[DeviceInfo]:
        lst, devices = self._enumerate_devices()
        try:
            found = []
            for dev in devices:
                desc = _DeviceDescriptor()
                if self._lib.libusb_get_device_descriptor(dev, ctypes.byref(desc)) != 0:
                    continue
                if desc.idVendor != SAMSUNG_VID:
                    continue
                info = self._best_interface(dev)
                if info is not None:
                    found.append(info)
            return found
        finally:
            self._lib.libusb_free_device_list(lst, 1)

    def _matches(self, info: DeviceInfo) -> bool:
        if self._vid_filter is not None and info.vid != self._vid_filter:
            return False
        if self._pid_filter is not None and info.pid != self._pid_filter:
            return False
        if info.is_normal_mode:
            return False
        # A known Download PID wins outright; an unknown Samsung PID is
        # accepted only if it exposes the CDC-Data bulk interface, which
        # _best_interface already required (scored highest for it).
        return True

    def find_device(self) -> DeviceInfo:
        candidates = [d for d in self.list_devices() if self._matches(d)]
        if not candidates:
            raise NoDeviceError(
                "No Samsung device in Download Mode found. Put the phone "
                "in Download Mode, connect it by USB, and try again. "
                "(A booted phone shows up as normal Android, not here.)"
            )
        # Prefer a known Download Mode PID over an unknown-PID fallback.
        candidates.sort(key=lambda d: (not d.is_known_download_pid, d.bus, d.address))
        return candidates[0]

    # -- open / close -----------------------------------------------------

    def open(self, info: DeviceInfo | None = None) -> DeviceInfo:
        info = info or self.find_device()
        lst, devices = self._enumerate_devices()
        target = None
        for dev in devices:
            if (self._lib.libusb_get_bus_number(dev) == info.bus
                    and self._lib.libusb_get_device_address(dev) == info.address):
                target = dev
                break
        if target is None:
            self._lib.libusb_free_device_list(lst, 1)
            raise NoDeviceError("The selected device disappeared; reconnect it and retry.")
        self._device_list = lst
        self._device = target
        handle = _c_void_p()
        rc = self._lib.libusb_open(target, ctypes.byref(handle))
        if rc != 0 or not handle:
            raise UsbError(f"failed to open USB device: {_LIBUSB_ERRORS.get(rc, rc)}", rc)
        self._handle = handle
        self._info = info
        rc = self._lib.libusb_kernel_driver_active(handle, info.interface)
        if rc == 1:
            rc = self._lib.libusb_detach_kernel_driver(handle, info.interface)
            if rc != 0:
                self.close()
                raise UsbError(f"failed to detach kernel driver: {_LIBUSB_ERRORS.get(rc, rc)}", rc)
            self._detached_kernel_driver = True
        elif rc < 0 and rc != -12:  # -12 = NOT_SUPPORTED (macOS/Windows)
            self.close()
            raise UsbError(f"failed to check kernel driver: {_LIBUSB_ERRORS.get(rc, rc)}", rc)
        rc = self._lib.libusb_claim_interface(handle, info.interface)
        if rc != 0:
            self.close()
            raise UsbError(f"failed to claim interface: {_LIBUSB_ERRORS.get(rc, rc)}", rc)
        if info.alt_setting > 0:
            # Claiming already selects alt setting 0; old bootloaders may
            # reject an explicit SET_INTERFACE for it, so only switch
            # when a non-default setting was chosen (odin4).
            rc = self._lib.libusb_set_interface_alt_setting(
                handle, info.interface, info.alt_setting)
            if rc != 0:
                print(f"Warning: could not set alt setting ({rc}); continuing.", file=sys.stderr)
        return info

    def _close_handle(self) -> None:
        if self._handle is not None and self._info is not None:
            self._lib.libusb_release_interface(self._handle, self._info.interface)
            if self._detached_kernel_driver:
                self._lib.libusb_attach_kernel_driver(self._handle, self._info.interface)
                self._detached_kernel_driver = False
            self._lib.libusb_close(self._handle)
        self._handle = None
        self._info = None
        if self._device_list is not None:
            self._lib.libusb_free_device_list(self._device_list, 1)
            self._device_list = None
        self._device = None

    def close(self) -> None:
        self._close_handle()
        if self._ctx:
            self._lib.libusb_exit(self._ctx)
            self._ctx = _c_void_p()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    # -- bulk transfers ---------------------------------------------------

    def _bulk(self, endpoint: int, data: bytes | None, size: int, timeout_ms: int) -> int:
        actual = _c_int(0)
        buf = ctypes.create_string_buffer(data, size) if data is not None else None
        ptr = ctypes.cast(buf, _c_void_p) if buf is not None else None
        rc = self._lib.libusb_bulk_transfer(
            self._handle, endpoint, ptr, size, ctypes.byref(actual), timeout_ms)
        return rc, actual.value

    def write(self, data: bytes, timeout_ms: int) -> None:
        if self._handle is None or self._info is None:
            raise UsbError("USB device is not open")
        offset = 0
        last_rc = 0
        for attempt in range(RETRY_COUNT):
            while offset < len(data):
                rc, actual = self._bulk(
                    self._info.endpoint_out, data[offset:], len(data) - offset, timeout_ms)
                if actual > 0:
                    offset += actual
                last_rc = rc
                if rc != 0:
                    if rc == -4:
                        raise UsbError("device disappeared during write", rc)
                    if rc == -9:
                        self._lib.libusb_clear_halt(self._handle, self._info.endpoint_out)
                    break
                if actual <= 0:
                    break
            if offset == len(data):
                break
            if attempt < RETRY_COUNT - 1:
                time.sleep(min(0.1 * (2 ** attempt), 1.5))
        if offset != len(data):
            raise UsbError(
                f"bulk write failed after {RETRY_COUNT} attempts "
                f"({_LIBUSB_ERRORS.get(last_rc, last_rc)}), wrote {offset}/{len(data)} bytes",
                last_rc,
            )
        # Zero-length packet terminating a transfer that is an exact
        # multiple of the endpoint max packet size.
        if (self._supports_zlp and self._info.out_max_packet_size
                and len(data) % self._info.out_max_packet_size == 0):
            rc, _ = self._bulk(self._info.endpoint_out, None, 0, TIMEOUT_ZLP_MS)
            if rc != 0:
                self._supports_zlp = False  # e.g. Galaxy S5: never acks it.

    def read(self, size: int, timeout_ms: int) -> bytes:
        if self._handle is None or self._info is None:
            raise UsbError("USB device is not open")
        last_rc = 0
        for attempt in range(RETRY_COUNT):
            rc, actual, buf = self._bulk_read(size, timeout_ms)
            if rc == 0:
                return bytes(buf[:actual])
            last_rc = rc
            if rc == -4:
                raise UsbError("device disappeared during read", rc)
            if rc == -9:
                self._lib.libusb_clear_halt(self._handle, self._info.endpoint_in)
            if attempt < RETRY_COUNT - 1:
                time.sleep(min(0.1 * (2 ** attempt), 1.5))
        raise UsbError(
            f"bulk read failed after {RETRY_COUNT} attempts "
            f"({_LIBUSB_ERRORS.get(last_rc, last_rc)})", last_rc)

    def _bulk_read(self, size: int, timeout_ms: int):
        buf = ctypes.create_string_buffer(size)
        actual = _c_int(0)
        rc = self._lib.libusb_bulk_transfer(
            self._handle, self._info.endpoint_in, buf, size,
            ctypes.byref(actual), timeout_ms)
        return rc, actual.value, buf.raw

    def reset_and_reopen(self) -> None:
        if self._handle is None:
            raise UsbError("USB device is not open")
        self._lib.libusb_release_interface(self._handle, self._info.interface)
        rc = self._lib.libusb_reset_device(self._handle)
        if rc != 0 and rc != -4:
            print(f"Warning: USB reset failed ({rc}); continuing.", file=sys.stderr)
        if self._detached_kernel_driver:
            self._lib.libusb_attach_kernel_driver(self._handle, self._info.interface)
            self._detached_kernel_driver = False
        self._lib.libusb_close(self._handle)
        self._handle = None
        self._info = None
        if self._device_list is not None:
            self._lib.libusb_free_device_list(self._device_list, 1)
            self._device_list = None
        self._device = None
        # The device may re-enumerate at a new address; rescan for it.
        for _ in range(6):
            try:
                self.open()
                return
            except NoDeviceError:
                time.sleep(0.5)
        raise NoDeviceError("Device did not reappear after USB reset.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _hex_int(text: str) -> int:
    return int(text, 16)


def _dry_run() -> None:
    print("Dry run: no USB traffic.  Packets this tool would send:")
    print(f"  handshake: {b'ODIN'!r}  -> expect {b'LOKE'!r}")
    for label, cmd, sub, payload in [
        ("BeginSession", CMD_SESSION, SESSION_BEGIN, struct.pack("<I", 0x7FFFFFFF)),
        ("SetFilePartSize", CMD_SESSION, SESSION_PART_SIZE, struct.pack("<I", PART_SIZE)),
        ("EndSession", CMD_CLOSE, CLOSE_END, b""),
        ("Reboot", CMD_CLOSE, CLOSE_REBOOT, b""),
    ]:
        box = build_request(cmd, sub, payload)
        print(f"  {label}: id=0x{cmd:02x} data=0x{sub:02x} "
              f"first 16 bytes={box[:16].hex()} len={len(box)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Exit Samsung Download Mode and reboot (Odin/LOKE protocol, no flashing).")
    parser.add_argument("--list", action="store_true",
                        help="list Samsung USB devices and exit (no USB claim, no commands)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the packets that would be sent and exit (no USB)")
    parser.add_argument("--no-reboot", action="store_true",
                        help="end the session but stay in Download Mode")
    parser.add_argument("--reboot-to-download", action="store_true",
                        help="reboot back into Download Mode instead of Android")
    parser.add_argument("--vid", type=_hex_int, default=None, help="USB vendor ID, hex (default 04e8)")
    parser.add_argument("--pid", type=_hex_int, default=None, help="USB product ID, hex")
    parser.add_argument("--verbose", action="store_true", help="extra output")
    args = parser.parse_args(argv)

    if args.dry_run:
        _dry_run()
        return 0

    try:
        with LibUsbTransport(vid=args.vid, pid=args.pid) as transport:
            if args.list:
                devices = transport.list_devices()
                if not devices:
                    print("No Samsung USB device found.")
                    return 1
                for dev in devices:
                    print(dev.describe())
                return 0
            info = transport.open()
            print(f"Found: {info.describe()}")
            session = OdinSession(transport)
            session.exit_download_mode(
                reboot=not args.no_reboot, to_download=args.reboot_to_download)
    except NoDeviceError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except UsbError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        if exc.is_access:
            print("Hint: on Linux, run with sudo or install a udev rule for "
                  "Samsung devices (VID 04e8); on macOS, check that no other "
                  "tool has the phone open.", file=sys.stderr)
        return 3
    except ProtocolError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        print("Hint: the phone may now ignore further ODIN handshakes until "
              "it is put back into Download Mode. Re-enter Download Mode "
              "and retry; do not retry in a loop.", file=sys.stderr)
        return 2

    print("Done. The phone should now leave Download Mode and reboot.")
    print("If it re-enters Download Mode, it was probably rebooted with "
          "the Download Mode key combination held, or the session was "
          "retried after a failure; re-enter Download Mode once and retry.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
