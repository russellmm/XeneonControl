# Protocol and evidence

The hardware is USB VID `1b1c`, PID `0d05`; Corsair's device manifest identifies the model as 32UHD144, enumerator `MccsUsb`, SoC `Nt68500`.

Windows uses the existing WinUSB driver through `CreateFileW` and `WinUsb_ControlTransfer`. Linux uses `libusb_control_transfer` on endpoint zero; it does not claim, detach, or replace kernel interface drivers. Both backends use the same packet implementation and setting allowlist.

OUT requests use `bmRequestType=0x40`, `bRequest=0xB2`, `wValue=0`, `wIndex=0`. Read reply requests use `bmRequestType=0xC0`, `bRequest=0xA3`, `wValue=0`, `wIndex=0x006F`, length 12.

| Operation | Packet before checksum |
|---|---|
| Standard feature read | `6E 51 82 01 <code>` |
| Corsair feature read | `6E 51 83 01 FE <code>` |
| Standard feature write | `6E 51 84 03 <code> 00 <value>` |
| Corsair feature write | `6E 51 84 03 E0 <code> <value>` |

Append the XOR of all preceding bytes. Standard replies have 11 meaningful bytes, vendor replies 12; validate header `6E`, length, response opcode `02`, status `00`, requested feature, and whole-message XOR `50`. The current value is the byte preceding the checksum. Reads wait 60 ms after request; transactions are paced, with longer delays for mode changes and Adaptive Sync. Values are bytes, bounded by the setting definitions. These commands do not touch firmware/ISP functions.

## Static analysis sources

The official catalog is [Corsair package metadata](https://www3.corsair.com/software/CUE_V5/public/modules/windows/packages/cuepkg-metadata.json). Inspected packages:

- `dev-xeneon-32uhd144_5.38.1_win32-release-amd64.cuepkg`: device manifest in Qt RCC; confirms model, USB identity, and supported feature names.
- `mccs-proto_5.52.93_win32-release-amd64.cuepkg`: `MccsProtocols.dll`; transport request/reply routines, frame builder/parser, feature dispatch, and value conversions.
- `core_5.52.93_win32-release-amd64.cuepkg`: Qt command and controller enum metadata used to resolve labels to numeric values.

Native DLL addresses relative to image base `0x180000000`: frame builder RVA `0x260F0`, reply parser `0x26410`, USB read `0x27930`, USB write `0x27BB0`, setting dispatch `0x1E5E0`. No third-party code from those DLLs is linked into or distributed with this utility.

Analysis used ordinary resource parsing and disassembly tools. REA readiness was checked, but its native analysis engines were unavailable; no claim here is based on a REA decompilation. The local research folder preserves the detailed resource and mapping records; it is excluded from release archives.

Reference: [Corsair 32UHD144 manual](https://www.corsair.com/us/en/explorer/gamer/monitors/corsair-xeneon-32uhd144-32-inch-ips-uhd-3840-x2160-144hz-refresh-rate-hdr600-gaming-monitor/). The UI exposes only documented or statically mapped settings, and distinguishes preset-controlled values from selectable modes.

## Runtime evidence and limits

Windows reads returned all 25 allowlisted features. The photo's AdobeRGB/33 matched vendor preset `8` and standard brightness `33`. A reversible brightness test read back `34`, restored `33` in a `finally` block, and confirmed every reported setting matched the baseline. Remaining writes are statically mapped and checked by readback when the user applies them; they were not exercised automatically. Tests on Ubuntu WSL cover framing, validation, GUI rendering, libusb loading, and missing USB-device handling; USB passthrough was absent, so Linux hardware operation had not been verified at that time; see the November 20, 2026 validation below.

## Firmware version (read-only, version 1.2.2)

Corsair's `GetFirmwareVersions` dispatch at VA `0x18001E864` constructs vendor feature `C7 FE 00`, reads it via `0x18001C660`, and builds version major 0 / minor equal to the returned byte (version constructor call at `0x18001E8C5`). This is an ordinary feature read; no firmware update or ISP operation is involved. The utility formats it like the OSD, e.g. `0.08`. C7 is not a writable setting or profile field.

On October 15, 2026 the actual monitor returned `6E 89 02 00 FE C7 01 00 50 00 08 D5`, checksum XOR 50, for request `6E 51 83 01 FE C7 84`: firmware **0.08**. Evidence: `research/firmware-version-read.json`. Static analysis used the existing pefile/Capstone scripts, not a REA engine. A version-read failure is reported separately and does not disable working controls.

## Linux hardware validation — November 20, 2026

Ubuntu 26.10 / Python 3.14.8 opened the physical monitor as a normal desktop user after the device-specific udev rule was installed. All 25 controls and firmware 0.08 read successfully. Brightness 33 → 34 → 33 and a write of the existing input source back to itself were readback-verified; all 25 settings matched the baseline afterward. The real GUI's Input page had an enabled source selector and Apply button. Evidence is retained locally in `research/linux-diagnostic.json` and `research/linux-hardware-verification.json`.

Initial HDMI-only queries returned twelve zero bytes. DisplayPort was connected during the investigation, and a USB control-device reset/reopen was performed before successful reads. Those changes were not isolated, so this proves operation with DisplayPort plus USB connected, not an HDMI-only fix or that reset alone resolved the initial failure.

The Linux backend now offers a single control-device reset/reopen per connection. The protocol layer invokes it only after three all-zero replies to a read, then retries up to three times. Other malformed replies, unsupported features, and ordinary access errors do not trigger this reset. It targets only USB 1b1c:0d05, not hub 1b1c:0d04; it does not issue display-setting, firmware, or register writes. Fault injection of three empty replies exercised a real reset/reopen and a successful subsequent brightness read (`research/linux-recovery-verification.json`).

## Standby stale-reply behavior and Windows HDMI-only validation — December 18, 2026

While the monitor is in hardware standby / deep sleep (amber LED), USB `1b1c:0d05` stays enumerated on Windows and accepts `0x40 / 0xB2` OUT transfers, but the NT68500 scaler does not service MCCS commands. Reading `0xC0 / 0xA3` before sending any new command returned the previously buffered 12-byte vendor reply `6E 89 02 00 FE C7 01 00 50 00 08 D5` (firmware `0.08`), and subsequent reads for `0x60`, `0x8F`, `0xD6`, and `0x10` returned that exact same stale buffer. Writing `0x60 = 0x11` while still in amber standby cleared the reply buffer to twelve zero bytes, but the scaler did not wake until physically power-cycled.

Version `1.2.5` detects repeated identical valid MCCS frames for a different feature (including cross-type 11-byte vs. 12-byte replies) as `StaleReplyError`, fails fast during full reads when zero settings respond, and skips the firmware read when all controls failed so a cached `FE C7` buffer cannot report a false connection.

Across a physical power cycle with **DisplayPort disconnected and only HDMI 1 + USB connected**, USB `1b1c:0d05` disconnected (`WinError 22`) and re-enumerated ~7.3 s later. About 1.2 s after re-enumeration, the scaler answered `0x60` with `0x0F` (DisplayPort), accepted allowlisted write `0x60 = 0x11` (HDMI 1), and read back `0x11` verified. Subsequent full read-only diagnostics on Windows with **HDMI 1 only + USB** read firmware `0.08` and all 25 controls with zero errors, confirming HDMI-only Windows USB operation once the monitor is awake on HDMI. The new power-on input watcher (`watch_input_on_wake`) automates this allowlisted `0x60` switch across a power cycle.
