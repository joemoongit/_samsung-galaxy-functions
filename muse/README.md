# exit-download-mode

Exit Samsung Download Mode (Odin/LOKE) and reboot — the job ReiBoot's
"Exit Download Mode" button does — with no account, no registration,
and no flashing. For a phone whose power button is broken.

This is **not** a flash tool. It only sends the session/Reboot
commands (`0x64`/`0x67`) from the public Odin protocol documented by
Heimdall (`close-pc-screen`) and odin4. It never sends PIT (`0x65`)
or file-flash (`0x66`) commands, so it cannot flash, erase, or modify
the phone.

## How ReiBoot / this tool does it

1. Find the phone on USB: Samsung VID `04e8`, a Download Mode PID
   (`6601`, `685d`, `68c3`, `68ef`, `4eee`, `4eef`), CDC-Data
   interface with bulk IN/OUT endpoints.
2. Handshake: write `ODIN`, read `LOKE`.
3. Begin session (`0x64/0x00`, protocol catch-all `0x7fffffff`), then
   set a 1 MiB part size (`0x64/0x05`) when the bootloader reports
   version >= 2.
4. End session (`0x67/0x00`), then reboot (`0x67/0x01`; `0x67/0x02`
   reboots back into Download Mode).

`adb` cannot do this step: it does not run in Download Mode. The
hardware equivalent is holding Volume Down + Power for ~7 seconds,
which is exactly what a broken power button prevents.

## Requirements

- Python 3.10+
- libusb-1.0: `brew install libusb` on macOS,
  `sudo apt install libusb-1.0-0` on Debian/Ubuntu. No Python
  packages are needed (`ctypes` only).
- The phone already in Download Mode, connected by USB, with no
  flash in progress.

## Usage

```sh
# See what Samsung devices are visible (claims nothing, sends nothing)
python3 exit_download_mode.py --list

# Show the exact packets that would be sent (no USB traffic)
python3 exit_download_mode.py --dry-run

# Exit Download Mode and reboot into Android
python3 exit_download_mode.py

# End the session but stay in Download Mode
python3 exit_download_mode.py --no-reboot

# Reboot back into Download Mode
python3 exit_download_mode.py --reboot-to-download
```

Exit codes: `0` success, `1` no device, `2` protocol failure,
`3` USB/permission error.

## If it fails

After a failed or malformed session, the bootloader stays
enumerated but stops answering `ODIN` until it is put back into
Download Mode. Do not retry in a loop: re-enter Download Mode once
(Volume Up + Volume Down, then plug in USB; Volume Up at the warning
screen), check the cable/port, and run it once more. On Linux, a
permission error usually means sudo or a udev rule for VID `04e8`
is needed.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The tests use a fake USB transport and assert the exact byte
sequence, including the BeginSession fallback and the
device-disappears-on-reboot case. They need no phone and no libusb.
