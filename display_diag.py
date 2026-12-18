"""Windows display connection diagnostics, wake helper, and keep-awake guard.

Uses only native Windows user-mode APIs (user32, kernel32, powrprof) via ctypes.
No administrator privileges, no firmware writes, no third-party dependencies.
On non-Windows platforms all helpers return harmless empty/unsupported results.
"""
import ctypes as C
import sys

TECH_NAMES = {
    0: "VGA/Other",
    4: "DVI",
    5: "HDMI",
    10: "DisplayPort",
    11: "DisplayPort (Embedded)",
}

INPUT_TO_TECH = {
    0x0F: "DisplayPort",
    0x10: "USB-C",
    0x11: "HDMI",
    0x12: "HDMI",
}


class _GUID(C.Structure):
    _fields_ = [
        ("Data1", C.c_uint32),
        ("Data2", C.c_uint16),
        ("Data3", C.c_uint16),
        ("Data4", C.c_ubyte * 8),
    ]


def _guid(d1, d2, d3, d4_bytes):
    return _GUID(d1, d2, d3, (C.c_ubyte * 8)(*d4_bytes))


# Power setting GUIDs (no subprocess needed).
_SUB_VIDEO = _guid(0x7516B95F, 0xF776, 0x4464, (0x8C, 0x53, 0x06, 0x16, 0x7F, 0x40, 0xCC, 0x99))
_VIDEOIDLE = _guid(0x3C0BC021, 0xC8A8, 0x4E07, (0xA9, 0x73, 0x6B, 0x14, 0xCB, 0xCB, 0x2B, 0x7E))
_SUB_USB = _guid(0x2A737441, 0x1930, 0x4402, (0x8D, 0x77, 0xB2, 0xBE, 0xBB, 0xA3, 0x08, 0xA3))
_USB_SUSPEND = _guid(0x48E6B7A6, 0x50F5, 0x4782, (0xA5, 0xD4, 0x53, 0xBB, 0x8F, 0x07, 0xE2, 0x26))


def _read_windows_power_settings():
    """Read AC display sleep timeout and USB selective suspend via powrprof.dll."""
    if sys.platform != "win32":
        return {"display_timeout_ac_sec": None, "usb_selective_suspend_ac": None}
    try:
        powr = C.WinDLL("powrprof", use_last_error=True)
        kernel = C.WinDLL("kernel32", use_last_error=True)
        powr.PowerGetActiveScheme.argtypes = [C.c_void_p, C.POINTER(C.POINTER(_GUID))]
        powr.PowerGetActiveScheme.restype = C.c_uint32
        powr.PowerReadACValueIndex.argtypes = [
            C.c_void_p, C.POINTER(_GUID), C.POINTER(_GUID), C.POINTER(_GUID), C.POINTER(C.c_uint32)
        ]
        powr.PowerReadACValueIndex.restype = C.c_uint32
        kernel.LocalFree.argtypes = [C.c_void_p]
        kernel.LocalFree.restype = C.c_void_p

        scheme_ptr = C.POINTER(_GUID)()
        if powr.PowerGetActiveScheme(None, C.byref(scheme_ptr)) != 0 or not scheme_ptr:
            return {"display_timeout_ac_sec": None, "usb_selective_suspend_ac": None}
        try:
            timeout = C.c_uint32()
            t_ok = powr.PowerReadACValueIndex(
                None, scheme_ptr, C.byref(_SUB_VIDEO), C.byref(_VIDEOIDLE), C.byref(timeout)
            ) == 0
            usb_susp = C.c_uint32()
            u_ok = powr.PowerReadACValueIndex(
                None, scheme_ptr, C.byref(_SUB_USB), C.byref(_USB_SUSPEND), C.byref(usb_susp)
            ) == 0
            return {
                "display_timeout_ac_sec": int(timeout.value) if t_ok else None,
                "usb_selective_suspend_ac": bool(usb_susp.value) if u_ok else None,
            }
        finally:
            kernel.LocalFree(scheme_ptr)
    except OSError:
        return {"display_timeout_ac_sec": None, "usb_selective_suspend_ac": None}


def _ccd_structs():
    class LUID(C.Structure):
        _fields_ = [("LowPart", C.c_uint32), ("HighPart", C.c_int32)]

    class PATH_SOURCE(C.Structure):
        _fields_ = [
            ("adapterId", LUID), ("id", C.c_uint32),
            ("modeInfoIdx", C.c_uint32), ("statusFlags", C.c_uint32),
        ]

    class RATIONAL(C.Structure):
        _fields_ = [("Numerator", C.c_uint32), ("Denominator", C.c_uint32)]

    class PATH_TARGET(C.Structure):
        _fields_ = [
            ("adapterId", LUID), ("id", C.c_uint32), ("modeInfoIdx", C.c_uint32),
            ("outputTechnology", C.c_uint32), ("rotation", C.c_uint32), ("scaling", C.c_uint32),
            ("refreshRate", RATIONAL), ("scanLineOrdering", C.c_uint32),
            ("targetAvailable", C.c_int), ("statusFlags", C.c_uint32),
        ]

    class PATH_INFO(C.Structure):
        _fields_ = [("sourceInfo", PATH_SOURCE), ("targetInfo", PATH_TARGET), ("flags", C.c_uint32)]

    class MODE_INFO(C.Structure):
        _fields_ = [("infoType", C.c_uint32), ("id", C.c_uint32), ("adapterId", LUID), ("data", C.c_ubyte * 48)]

    class DEVICE_INFO_HEADER(C.Structure):
        _fields_ = [("type", C.c_uint32), ("size", C.c_uint32), ("adapterId", LUID), ("id", C.c_uint32)]

    class TARGET_DEVICE_NAME(C.Structure):
        _fields_ = [
            ("header", DEVICE_INFO_HEADER),
            ("flags", C.c_uint32),
            ("outputTechnology", C.c_uint32),
            ("edidManufactureId", C.c_uint16),
            ("edidProductCodeId", C.c_uint16),
            ("connectorInstance", C.c_uint32),
            ("monitorFriendlyDeviceName", C.c_wchar * 64),
            ("monitorDevicePath", C.c_wchar * 128),
        ]

    return LUID, PATH_INFO, MODE_INFO, TARGET_DEVICE_NAME


def inspect_windows_displays():
    """Query Windows CCD for Corsair XENEON 32UHD144 video paths and power settings."""
    if sys.platform != "win32":
        return {"supported": False, "xeneon_paths": [], "power": {}}
    power = _read_windows_power_settings()
    try:
        user32 = C.WinDLL("user32", use_last_error=True)
        _, PATH_INFO, MODE_INFO, TARGET_DEVICE_NAME = _ccd_structs()
        user32.GetDisplayConfigBufferSizes.argtypes = [C.c_uint32, C.POINTER(C.c_uint32), C.POINTER(C.c_uint32)]
        user32.QueryDisplayConfig.argtypes = [
            C.c_uint32, C.POINTER(C.c_uint32), C.POINTER(PATH_INFO),
            C.POINTER(C.c_uint32), C.POINTER(MODE_INFO), C.c_void_p,
        ]
        user32.DisplayConfigGetDeviceInfo.argtypes = [C.c_void_p]

        np = C.c_uint32()
        nm = C.c_uint32()
        # QDC_ALL_PATHS = 1
        if user32.GetDisplayConfigBufferSizes(1, C.byref(np), C.byref(nm)) != 0:
            return {"supported": True, "xeneon_paths": [], "power": power, "error": "GetDisplayConfigBufferSizes failed"}
        paths = (PATH_INFO * np.value)()
        modes = (MODE_INFO * nm.value)()
        if user32.QueryDisplayConfig(1, C.byref(np), paths, C.byref(nm), modes, None) != 0:
            return {"supported": True, "xeneon_paths": [], "power": power, "error": "QueryDisplayConfig failed"}

        # Deduplicate by physical target (adapter + targetId), preferring active path entry.
        by_target = {}
        for i in range(np.value):
            p = paths[i]
            active = bool(p.flags & 1)
            available = bool(p.targetInfo.targetAvailable)
            if not active and not available:
                continue
            key = (p.targetInfo.adapterId.HighPart, p.targetInfo.adapterId.LowPart, p.targetInfo.id)
            if key in by_target and by_target[key]["active"]:
                continue
            tname = TARGET_DEVICE_NAME()
            tname.header.type = 2  # DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME
            tname.header.size = C.sizeof(TARGET_DEVICE_NAME)
            tname.header.adapterId = p.targetInfo.adapterId
            tname.header.id = p.targetInfo.id
            user32.DisplayConfigGetDeviceInfo(C.byref(tname))
            dev_path = tname.monitorDevicePath or ""
            friendly = tname.monitorFriendlyDeviceName or ""
            if "CRM1B1D" not in dev_path.upper() and "32UHD144" not in friendly.upper():
                continue
            denom = p.targetInfo.refreshRate.Denominator
            hz = round(p.targetInfo.refreshRate.Numerator / denom, 2) if denom else 0.0
            tech_id = int(p.targetInfo.outputTechnology)
            by_target[key] = {
                "target_id": int(p.targetInfo.id),
                "connector_instance": int(tname.connectorInstance),
                "technology": TECH_NAMES.get(tech_id, "Other (%d)" % tech_id),
                "active": active,
                "available": available,
                "refresh_hz": hz,
                "name": friendly or "CORSAIR XENEON 32UHD144",
            }
        return {"supported": True, "xeneon_paths": list(by_target.values()), "power": power}
    except OSError as exc:
        return {"supported": True, "xeneon_paths": [], "power": power, "error": str(exc)}


def analyze_connection(display_info, values=None, errors=None):
    """Return human-readable warnings about cable conflicts, standby lockups, or deep-sleep risks."""
    values = values or {}
    errors = errors or {}
    warnings = []
    if not display_info or not display_info.get("supported"):
        return warnings

    paths = display_info.get("xeneon_paths") or []
    active_paths = [p for p in paths if p.get("active")]
    techs = {p.get("technology") for p in paths if p.get("technology")}

    if "HDMI" in techs and "DisplayPort" in techs:
        warnings.append(
            "Both HDMI and DisplayPort connections to the 32UHD144 are detected. "
            "Use a single video cable to this PC to avoid ghost-display wake deadlocks."
        )

    if active_paths and not values and errors:
        tech_list = ", ".join(sorted({p["technology"] for p in active_paths}))
        warnings.append(
            "Windows sees an active 32UHD144 video path (%s), but the monitor's USB scaler "
            "is not responding. The monitor is likely stuck in amber standby or parked on a "
            "different input—switch inputs with the rear joystick, use Wake display, or power-cycle."
            % tech_list
        )

    if "input_source" in values and active_paths:
        expected_tech = INPUT_TO_TECH.get(values["input_source"])
        active_techs = {p.get("technology") for p in active_paths}
        if expected_tech in ("HDMI", "DisplayPort") and expected_tech not in active_techs:
            warnings.append(
                "Input mismatch: the monitor is set to %s, while Windows is outputting over %s."
                % (expected_tech, ", ".join(sorted(active_techs)))
            )

    power = display_info.get("power") or {}
    timeout = power.get("display_timeout_ac_sec")
    if isinstance(timeout, int) and timeout > 0:
        mins = max(1, round(timeout / 60))
        warnings.append(
            "Windows turns off displays after %d min on AC power. Firmware 0.08 can hang in "
            "amber deep sleep on wake; enable 'Keep display awake' or set Windows display sleep to Never."
            % mins
        )

    if power.get("usb_selective_suspend_ac") is True:
        warnings.append(
            "Windows USB selective suspend is enabled on AC power, which can suspend the "
            "monitor's USB control bridge while idle."
        )

    if values.get("source_detection") == 1:
        warnings.append(
            "Monitor Source Detection is set to Auto. Setting it to Manual for your active "
            "cable reduces wake/input-scan lockups on firmware 0.08."
        )

    return warnings


def wake_and_redetect_displays():
    """Request display wake and force Windows CCD to re-enumerate active modes without moving screens."""
    if sys.platform != "win32":
        return {"supported": False, "ok": False, "message": "Display wake/re-detect is supported on Windows only."}
    try:
        user32 = C.WinDLL("user32", use_last_error=True)
        kernel32 = C.WinDLL("kernel32", use_last_error=True)
        _, PATH_INFO, MODE_INFO, _ = _ccd_structs()

        # 1. Request display-required execution state pulse.
        kernel32.SetThreadExecutionState.argtypes = [C.c_uint32]
        kernel32.SetThreadExecutionState.restype = C.c_uint32
        kernel32.SetThreadExecutionState(0x00000002)  # ES_DISPLAY_REQUIRED

        # 2. Broadcast non-blocking SC_MONITORPOWER = -1 (wake).
        user32.SendMessageTimeoutW.argtypes = [
            C.c_void_p, C.c_uint32, C.c_size_t, C.c_ssize_t,
            C.c_uint32, C.c_uint32, C.POINTER(C.c_size_t),
        ]
        user32.SendMessageTimeoutW.restype = C.c_ssize_t
        res = C.c_size_t()
        user32.SendMessageTimeoutW(
            C.c_void_p(0xFFFF), 0x0112, 0xF170, -1, 0x0002, 1000, C.byref(res)
        )

        # 3. Query current active topology and re-apply with SDC_FORCE_MODE_ENUMERATION.
        user32.GetDisplayConfigBufferSizes.argtypes = [C.c_uint32, C.POINTER(C.c_uint32), C.POINTER(C.c_uint32)]
        user32.QueryDisplayConfig.argtypes = [
            C.c_uint32, C.POINTER(C.c_uint32), C.POINTER(PATH_INFO),
            C.POINTER(C.c_uint32), C.POINTER(MODE_INFO), C.c_void_p,
        ]
        user32.SetDisplayConfig.argtypes = [
            C.c_uint32, C.POINTER(PATH_INFO), C.c_uint32, C.POINTER(MODE_INFO), C.c_uint32,
        ]

        np = C.c_uint32()
        nm = C.c_uint32()
        # QDC_ONLY_ACTIVE_PATHS = 2
        err = user32.GetDisplayConfigBufferSizes(2, C.byref(np), C.byref(nm))
        if err != 0:
            return {"supported": True, "ok": False, "message": "Could not query display config (error %d)." % err}
        paths = (PATH_INFO * np.value)()
        modes = (MODE_INFO * nm.value)()
        err = user32.QueryDisplayConfig(2, C.byref(np), paths, C.byref(nm), modes, None)
        if err != 0:
            return {"supported": True, "ok": False, "message": "Could not read active display paths (error %d)." % err}

        # SDC_APPLY (0x80) | SDC_USE_SUPPLIED_DISPLAY_CONFIG (0x20) | SDC_ALLOW_CHANGES (0x400) | SDC_FORCE_MODE_ENUMERATION (0x1000)
        flags = 0x00000080 | 0x00000020 | 0x00000400 | 0x00001000
        err = user32.SetDisplayConfig(np.value, paths, nm.value, modes, flags)
        info = inspect_windows_displays()
        if err != 0:
            return {
                "supported": True,
                "ok": False,
                "message": "Wake pulse sent, but Windows display re-enumeration returned error %d." % err,
                "display_status": info,
            }
        return {
            "supported": True,
            "ok": True,
            "message": "Sent display wake signal and forced Windows GPU mode re-enumeration.",
            "display_status": info,
        }
    except OSError as exc:
        return {"supported": True, "ok": False, "message": "Display wake failed: " + str(exc)}


class KeepAwake:
    """Opt-in Windows display keep-awake guard using SetThreadExecutionState."""

    ES_CONTINUOUS = 0x80000000
    ES_DISPLAY_REQUIRED = 0x00000002

    def __init__(self, kernel32=None):
        self.enabled = False
        self._kernel = kernel32
        if self._kernel is None and sys.platform == "win32":
            self._kernel = C.WinDLL("kernel32", use_last_error=True)
            self._kernel.SetThreadExecutionState.argtypes = [C.c_uint32]
            self._kernel.SetThreadExecutionState.restype = C.c_uint32

    def available(self):
        return self._kernel is not None

    def set_enabled(self, enabled):
        enabled = bool(enabled)
        if not self._kernel:
            self.enabled = False
            return False
        flags = self.ES_CONTINUOUS | (self.ES_DISPLAY_REQUIRED if enabled else 0)
        result = self._kernel.SetThreadExecutionState(flags)
        if not result:
            return False
        self.enabled = enabled
        return True

    def close(self):
        if self.enabled:
            self.set_enabled(False)
