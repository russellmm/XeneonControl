#!/usr/bin/env python3
"""Xeneon Control: a small, local control panel for the Corsair 32UHD144."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time

from background_refresh import BackgroundRefresh
from display_diag import (
    KeepAwake,
    analyze_connection,
    inspect_windows_displays,
    wake_and_redetect_displays,
)
from protocol import EmptyReplyError, Monitor, StaleReplyError, watch_input_on_wake
from settings import SETTINGS, BY_KEY
from transport import UsbError, open_usb

VERSION = "1.2.5"
MODEL = "CORSAIR XENEON 32UHD144"

INPUT_ALIASES = {
    "hdmi1": 0x11,
    "hdmi 1": 0x11,
    "hdmi2": 0x12,
    "hdmi 2": 0x12,
    "dp": 0x0F,
    "displayport": 0x0F,
    "usbc": 0x10,
    "usb-c": 0x10,
}


def resolve_input_value(raw):
    text = str(raw).strip()
    lower = text.lower()
    if lower in INPUT_ALIASES:
        return INPUT_ALIASES[lower]
    setting = BY_KEY["input_source"]
    for code, label in setting.choices.items():
        if label.lower() == lower:
            return code
    value = int(text, 0)
    setting.validate(value)
    return value


class InstanceLock:
    """Serialize this application's processes so replies cannot cross between them."""
    def __enter__(self):
        self.file = None
        if sys.platform == "win32":
            import ctypes as c
            self.kernel = c.WinDLL("kernel32", use_last_error=True)
            self.kernel.CreateMutexW.argtypes = [c.c_void_p, c.c_int, c.c_wchar_p]
            self.kernel.CreateMutexW.restype = c.c_void_p
            self.kernel.CloseHandle.argtypes = [c.c_void_p]
            self.mutex = self.kernel.CreateMutexW(None, False, "Local\\XeneonControl_1B1C_0D05")
            if not self.mutex or c.get_last_error() == 183:
                if self.mutex:
                    self.kernel.CloseHandle(self.mutex)
                raise UsbError("Xeneon Control is already running. Choose Exit in its window or tray menu before starting another command.")
        else:
            import fcntl
            directory = Path(os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir()))
            self.file = open(directory / ("xeneon-control-%d.lock" % os.getuid()), "a+")
            try:
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.file.close()
                self.file = None
                raise UsbError("Xeneon Control is already running. Choose Exit in its window or tray menu before starting another command.")
        return self

    def __exit__(self, *args):
        if self.file:
            self.file.close()
        if sys.platform == "win32":
            self.kernel.CloseHandle(self.mutex)


class DemoMonitor:
    def __init__(self):
        self.values = {s.key: next(iter(s.choices)) if s.choices else s.minimum for s in SETTINGS}
        self.values.update(brightness=33, contrast=50, volume=62, preset=8)

    def get(self, code, vendor=False):
        return next(self.values[s.key] for s in SETTINGS if (s.code, s.vendor) == (code, vendor))

    def firmware_version(self):
        return "0.08"

    def set(self, setting, value):
        setting.validate(value)
        self.values[setting.key] = value

    def close(self):
        pass


def read_all(monitor):
    values, errors = {}, {}
    unresponsive_streak = 0
    for idx, s in enumerate(SETTINGS):
        try:
            values[s.key] = monitor.get(s.code, s.vendor)
            unresponsive_streak = 0
        except (UsbError, OSError) as exc:
            msg = str(exc)
            errors[s.key] = msg
            if isinstance(exc, (EmptyReplyError, StaleReplyError)) and not values:
                unresponsive_streak += 1
                if unresponsive_streak >= 2:
                    # Scaler is asleep or ignoring MCCS; fail fast instead of stalling ~20s.
                    for remaining in SETTINGS[idx + 1:]:
                        errors[remaining.key] = msg
                    break
    return values, errors


def validate_profile(data):
    if not isinstance(data, dict) or data.get("format") != "xeneon-control-v1" or data.get("model") != MODEL:
        raise ValueError("This is not a 32UHD144 Xeneon Control profile.")
    values = data.get("values")
    if not isinstance(values, dict) or not values:
        raise ValueError("The profile contains no settings.")
    result = []
    for key, value in values.items():
        s = BY_KEY.get(key)
        if s is None or not s.profile:
            raise ValueError("Profile contains a setting that cannot be restored: " + str(key))
        if type(value) is not int:
            raise ValueError("Invalid value for " + key)
        s.validate(value)
        result.append((s, value))
    order = {s.key: n for n, s in enumerate(SETTINGS)}
    return sorted(result, key=lambda pair: order[pair[0].key])


def set_verified(monitor, setting, value):
    before = monitor.get(setting.code, setting.vendor)
    monitor.set(setting, value)
    actual = monitor.get(setting.code, setting.vendor)
    if actual != value:
        raise UsbError("%s stayed at %s. The current preset, HDR, or another monitor setting may lock it." % (setting.label, actual))
    return before



def apply_one(monitor, setting, value):
    """Verify only the edited control; unrelated reads must not delay its result."""
    try:
        before = set_verified(monitor, setting, value)
        return before, value, None
    except UsbError as exc:
        try:
            actual = monitor.get(setting.code, setting.vendor)
        except (UsbError, OSError):
            actual = None
        return None, actual, str(exc)


def related_settings(setting):
    if setting.key == "preset":
        return [s for s in SETTINGS if s.group in ("Picture", "Color") and s.key != "preset"]
    dependencies = {
        "color_temperature": ("red", "green", "blue"),
        "low_blue_light": ("color_temperature", "gamma", "red", "green", "blue"),
        "mprt": ("brightness", "local_dimming", "freesync", "response_time"),
        "local_dimming": ("brightness", "contrast"),
        "freesync": ("mprt", "aspect_ratio", "response_time"),
    }
    return [BY_KEY[key] for key in dependencies.get(setting.key, ())]


def read_firmware_version(monitor, values=None):
    # Do not trust a cached firmware reply when zero settings responded.
    if values is not None and not values:
        return None, "Monitor scaler is not responding; skipped firmware read to avoid stale cached data."
    try:
        return monitor.firmware_version(), None
    except (UsbError, OSError) as exc:
        return None, str(exc)


def diagnostic(monitor, demo=False):
    values, errors = read_all(monitor)
    firmware, firmware_error = read_firmware_version(monitor, values)
    display_status = {"supported": False, "xeneon_paths": [], "power": {}} if demo else inspect_windows_displays()
    warnings = analyze_connection(display_status, values, errors)
    return {
        "firmware_version": firmware,
        "firmware_error": firmware_error,
        "application": "Xeneon Control " + VERSION,
        "model": MODEL,
        "platform": sys.platform,
        "transport": "USB 1B1C:0D05",
        "read_only": True,
        "values": values,
        "errors": errors,
        "display_status": display_status,
        "warnings": warnings,
    }


def gui(demo=False, smoke=False, tray_smoke=False, _test_driver=None):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    root = tk.Tk()
    root.title("Xeneon Control" + (" — DEMO" if demo else ""))
    root.geometry("930x740")
    root.minsize(810, 590)
    root.configure(bg="#11151b")
    root.option_add("*Font", ("Segoe UI" if sys.platform == "win32" else "DejaVu Sans", 10))
    bg, panel, muted, accent, ink = "#11151b", "#1c222c", "#9daabb", "#c6ee86", "#edf2f7"
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TCombobox", fieldbackground="#293342", background="#293342", foreground=ink, arrowcolor=accent, borderwidth=0, padding=7)
    style.map("TCombobox", fieldbackground=[("readonly", "#293342")], foreground=[("readonly", ink)])
    style.configure("Vertical.TScrollbar", background="#394454", troughcolor=bg, borderwidth=0, arrowcolor=muted)
    style.configure("Horizontal.TScale", background=accent, troughcolor="#384354", borderwidth=0, lightcolor=accent, darkcolor=accent)
    root.option_add("*TCombobox*Listbox.background", "#293342")
    root.option_add("*TCombobox*Listbox.foreground", ink)
    root.option_add("*TCombobox*Listbox.selectBackground", "#465b39")

    class App:
        def __init__(self):
            self.monitor = None
            self.firmware_version, self.firmware_error = None, None
            self.values, self.errors = {}, {}
            self.display_status = {"supported": False, "xeneon_paths": [], "power": {}}
            self.warnings = []
            self.keep_awake = KeepAwake() if (sys.platform == "win32" and not demo) else None
            self.keep_awake_var = tk.BooleanVar(value=False)
            self.watch_stop = None
            self.watch_active = False
            self.watch_messages = queue.SimpleQueue()
            self.watch_target_var = tk.StringVar(value=BY_KEY["input_source"].choices[0x11])
            self.watch_timeout_var = tk.IntVar(value=120)
            self.busy = False
            self.closed = False
            self.future = None
            self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="monitor-usb")
            self.category = "Picture"
            self.undo = None
            self.widgets = []
            self.rows_by_key = {}
            self.background = BackgroundRefresh(self.executor, root.after,
                lambda setting: self.monitor.get(setting.code, setting.vendor),
                self.receive_background, lambda: self.busy)
            self.tray = None
            self.tray_hidden = False
            header = tk.Frame(root, bg=bg)
            header.pack(fill="x", padx=26, pady=(24, 18))
            tk.Label(header, text="XENEON / CONTROL", fg=accent, bg=bg, font=("Segoe UI", 11, "bold")).pack(anchor="w")
            tk.Label(header, text="Your monitor. Your settings.", fg=ink, bg=bg, font=("Segoe UI", 23, "bold")).pack(anchor="w", pady=(6, 5))
            self.connection = tk.Label(header, text="Connecting to 32UHD144 over USB…", fg=muted, bg=bg)
            self.connection.pack(anchor="w")
            toolbar = tk.Frame(root, bg=bg)
            toolbar.pack(fill="x", padx=26, pady=(0, 18))
            self.refresh_button = self.button(toolbar, "Refresh", self.refresh)
            self.refresh_button.pack(side="left")
            self.wake_button = None
            if sys.platform == "win32":
                self.wake_button = self.button(toolbar, "Wake display", self.wake_display)
                self.wake_button.pack(side="left", padx=(8, 0))
            self.save_button = self.button(toolbar, "Save picture profile", self.save_profile)
            self.save_button.pack(side="left", padx=(8, 0))
            self.load_button = self.button(toolbar, "Load profile", self.load_profile)
            self.load_button.pack(side="left", padx=8)
            self.keep_awake_check = None
            if sys.platform == "win32":
                self.keep_awake_check = tk.Checkbutton(
                    toolbar, text="Keep display awake", variable=self.keep_awake_var,
                    command=self.toggle_keep_awake, bg=bg, fg=muted, selectcolor="#293342",
                    activebackground=bg, activeforeground=ink, highlightthickness=0, bd=0,
                    cursor="hand2",
                )
                self.keep_awake_check.pack(side="left", padx=(6, 0))
            self.undo_button = self.button(toolbar, "Undo last change", self.undo_change)
            self.undo_button.pack(side="right")
            body = tk.Frame(root, bg=bg)
            body.pack(fill="both", expand=True, padx=26)
            sidebar = tk.Frame(body, bg=bg, width=160)
            sidebar.pack(side="left", fill="y", padx=(0, 20))
            sidebar.pack_propagate(False)
            tk.Label(sidebar, text="MONITOR SETTINGS", bg=bg, fg=muted, font=("Segoe UI", 9)).pack(anchor="w", pady=(8, 14))
            self.nav = {}
            for category in ("Picture", "Color", "OSD", "System", "Audio", "Input", "Information"):
                button = self.button(sidebar, category, lambda c=category: self.show(c))
                button.configure(anchor="w", padx=12, pady=11)
                button.pack(fill="x", pady=3)
                self.nav[category] = button
            right = tk.Frame(body, bg=bg)
            right.pack(fill="both", expand=True)
            self.title = tk.Label(right, text="Picture", font=("Segoe UI", 17, "bold"), bg=bg, fg=ink, anchor="w")
            self.title.pack(fill="x", pady=(2, 6))
            self.hint = tk.Label(right, text="Change a value, then choose Apply.", bg=bg, fg=muted, anchor="w", justify="left", wraplength=590)
            self.hint.pack(fill="x", pady=(0, 12))
            viewport = tk.Frame(right, bg=bg)
            viewport.pack(fill="both", expand=True)
            self.canvas = tk.Canvas(viewport, bg=bg, highlightthickness=0)
            scroll = ttk.Scrollbar(viewport, orient="vertical", command=self.canvas.yview)
            self.canvas.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            self.canvas.pack(side="left", fill="both", expand=True)
            self.rows = tk.Frame(self.canvas, bg=bg)
            self.canvas_window = self.canvas.create_window((0, 0), window=self.rows, anchor="nw")
            self.rows.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
            self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.canvas_window, width=e.width))
            root.bind_all("<MouseWheel>", self.wheel)
            self.canvas.bind("<Button-4>", lambda e: self.canvas.yview_scroll(-1, "units"))
            self.canvas.bind("<Button-5>", lambda e: self.canvas.yview_scroll(1, "units"))
            footer = tk.Frame(root, bg=bg)
            footer.pack(fill="x", padx=26, pady=18)
            self.status = tk.Label(footer, text="Reading monitor settings…", fg=muted, bg=bg, anchor="w", justify="left", wraplength=860)
            actions = tk.Frame(footer, bg=bg)
            actions.pack(side="right", padx=(12, 0))
            self.button(actions, "Hide to tray", self.hide_to_tray).pack(side="left", padx=(0, 8))
            self.button(actions, "Exit", self.close).pack(side="left")
            self.status.configure(wraplength=600)
            self.status.pack(side="left", fill="x", expand=True)
            if not smoke:
                try:
                    from tray import create_tray
                    self.tray = create_tray(root, self.restore, self.close)
                except Exception as exc:
                    self.tray_error = str(exc)
            root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
            self.show("Picture")
            root.after(30, self.refresh)

        def button(self, parent, text, command):
            return tk.Button(parent, text=text, command=command, bg="#293342", fg=ink, activebackground="#3b4b35", activeforeground=accent,
                             relief="flat", bd=0, padx=12, pady=8, cursor="hand2", disabledforeground="#657286", takefocus=True)

        def wheel(self, event):
            # Leave combo boxes and spinboxes to handle their own scrolling.
            if event.widget.winfo_class() not in ("TCombobox", "Spinbox", "Scale"):
                self.canvas.yview_scroll(-int(event.delta / 120), "units")

        def run(self, work, done, text, preserve_editors=False):
            if self.busy:
                return
            self.busy = True
            self.background.invalidate()
            self.status.configure(text=text, fg=muted)
            if preserve_editors:
                self.update_editors()
            else:
                self.show(self.category)
            self.update_toolbar()
            self.future = self.executor.submit(work)
            def poll():
                if self.closed:
                    return
                latest = None
                try:
                    while True:
                        latest = self.watch_messages.get_nowait()
                except queue.Empty:
                    pass
                if latest is not None:
                    self.status.configure(text=latest, fg=muted)
                if not self.future.done():
                    root.after(20, poll)
                    return
                self.busy = False
                self.watch_active = False
                self.watch_stop = None
                try:
                    done(self.future.result())
                except Exception as exc:
                    self.status.configure(text=str(exc), fg="#ffb39b")
                    if self.monitor is None:
                        self.values, self.errors = {}, {}
                        self.firmware_version, self.firmware_error = None, None
                        self.connection.configure(text="USB unavailable · reconnect and Refresh", fg="#ffb39b")
                if preserve_editors:
                    self.update_editors()
                else:
                    self.show(self.category)
                self.update_toolbar()
                self.background.resume()
            root.after(20, poll)

        def update_editors(self):
            for key, row in self.rows_by_key.items():
                active = key in self.values and not self.busy
                for widget in row["editors"]:
                    state = "readonly" if widget.winfo_class() == "TCombobox" else "normal"
                    widget.configure(state=state if active else "disabled")

        def sync_row(self, key, preserve_draft=False):
            row = self.rows_by_key.get(key)
            if row is None:
                return
            setting = BY_KEY[key]
            current = self.values.get(key)
            row["current"].configure(text="Unavailable" if current is None else self.display_value(setting, current))
            if current is not None:
                display = setting.choices.get(current, "Select a value") if setting.choices else current
                try:
                    unchanged = row["variable"].get() == row["displayed"]
                except tk.TclError:
                    unchanged = False
                if not preserve_draft or unchanged:
                    row["variable"].set(display)
                    row["displayed"] = display
            self.update_editors()

        def receive_background(self, setting, value, error):
            if error:
                self.errors[setting.key] = error
            else:
                self.values[setting.key] = value
                self.errors.pop(setting.key, None)
            self.sync_row(setting.key, preserve_draft=True)

        def update_toolbar(self):
            connected = self.monitor is not None and bool(self.values)
            self.refresh_button.configure(state="disabled" if self.busy else "normal")
            if self.wake_button is not None:
                self.wake_button.configure(state="disabled" if (self.busy or demo) else "normal")
            for button in (self.save_button, self.load_button):
                button.configure(state="normal" if connected and not self.busy else "disabled")
            self.undo_button.configure(state="normal" if self.undo and not self.busy else "disabled")

        def toggle_keep_awake(self):
            want = bool(self.keep_awake_var.get())
            if demo or self.keep_awake is None:
                self.status.configure(text="Keep display awake is unavailable in demo mode.", fg=muted)
                return
            if self.keep_awake.set_enabled(want):
                msg = ("Keeping display awake while Xeneon Control is open (prevents Windows display sleep)."
                       if want else "Normal Windows display sleep restored.")
                self.status.configure(text=msg, fg=accent if want else muted)
            else:
                self.keep_awake_var.set(self.keep_awake.enabled)
                self.status.configure(text="Could not update Windows display keep-awake state.", fg="#ffb39b")

        def wake_display(self):
            def work():
                wake = wake_and_redetect_displays()
                if self.monitor is not None:
                    self.monitor.close()
                    self.monitor = None
                monitor = Monitor(open_usb())
                try:
                    values, errors = read_all(monitor)
                    firmware, firmware_error = read_firmware_version(monitor, values)
                except BaseException:
                    monitor.close()
                    raise
                display_status = inspect_windows_displays()
                warnings = analyze_connection(display_status, values, errors)
                self.monitor = monitor
                return wake, monitor, values, errors, firmware, firmware_error, display_status, warnings
            def done(result):
                wake, self.monitor, self.values, self.errors, self.firmware_version, self.firmware_error, self.display_status, self.warnings = result
                if not self.values:
                    self.connection.configure(text="USB connected · monitor not responding", fg="#ffb39b")
                    detail = self.warnings[0] if self.warnings else next(iter(self.errors.values()), "Monitor still not responding.")
                    self.status.configure(text=wake.get("message", "") + " " + detail, fg="#ffb39b")
                    return
                self.connection.configure(text="CORSAIR XENEON 32UHD144  ·  USB connected", fg=accent)
                self.status.configure(text=wake.get("message", "Wake sent.") + " Read %d controls." % len(self.values), fg=accent)
            self.run(work, done, "Sending display wake signal and re-enumerating video outputs…")

        def start_input_watcher(self):
            if self.busy:
                return
            input_setting = BY_KEY["input_source"]
            label = self.watch_target_var.get()
            choices = list(input_setting.choices.items())
            target_value = next((code for code, name in choices if name == label), None)
            if target_value is None:
                self.status.configure(text="Select a target input port for the wake watcher.", fg="#ffb39b")
                return
            try:
                timeout = int(self.watch_timeout_var.get())
                if not 5 <= timeout <= 600:
                    raise ValueError
            except (ValueError, tk.TclError):
                self.status.configure(text="Watcher timeout must be between 5 and 600 seconds.", fg="#ffb39b")
                return

            stop_event = threading.Event()
            self.watch_stop = stop_event
            self.watch_active = True
            while True:
                try:
                    self.watch_messages.get_nowait()
                except queue.Empty:
                    break

            def work():
                if self.monitor is not None:
                    self.monitor.close()
                    self.monitor = None
                if demo:
                    self.watch_messages.put("Demo watcher: switching to %s…" % label)
                    if stop_event.wait(0.05):
                        return {"cancelled": True}, None, {}, {}, None, None, {"supported": False, "xeneon_paths": [], "power": {}}, []
                    monitor = DemoMonitor()
                    before = monitor.values["input_source"]
                    monitor.set(input_setting, target_value)
                    values, errors = read_all(monitor)
                    firmware, firmware_error = read_firmware_version(monitor, values)
                    self.monitor = monitor
                    result = {
                        "switched": before != target_value,
                        "already_set": before == target_value,
                        "before": before,
                        "value": target_value,
                        "verified": True,
                        "cancelled": False,
                    }
                    return result, monitor, values, errors, firmware, firmware_error, {"supported": False, "xeneon_paths": [], "power": {}}, []

                result = watch_input_on_wake(
                    open_usb,
                    input_setting,
                    target_value,
                    timeout=timeout,
                    stop_event=stop_event,
                    on_status=self.watch_messages.put,
                )
                if result.get("cancelled"):
                    return result, None, {}, {}, None, None, inspect_windows_displays(), []
                monitor = Monitor(open_usb())
                try:
                    values, errors = read_all(monitor)
                    firmware, firmware_error = read_firmware_version(monitor, values)
                except BaseException:
                    monitor.close()
                    raise
                display_status = inspect_windows_displays()
                warnings = analyze_connection(display_status, values, errors)
                self.monitor = monitor
                return result, monitor, values, errors, firmware, firmware_error, display_status, warnings

            def done(payload):
                result, monitor, values, errors, firmware, firmware_error, display_status, warnings = payload
                self.display_status = display_status
                self.warnings = warnings
                if result.get("cancelled"):
                    self.status.configure(text="Power-on input watcher cancelled.", fg=muted)
                    return
                self.monitor, self.values, self.errors = monitor, values, errors
                self.firmware_version, self.firmware_error = firmware, firmware_error
                if not self.values:
                    self.connection.configure(text="USB connected · monitor not responding", fg="#ffb39b")
                    self.status.configure(text="Switched input to %s, but full settings read did not respond yet. Click Refresh." % label, fg="#ffb39b")
                    return
                self.connection.configure(text=("DEMO — hardware writes disabled" if demo else "CORSAIR XENEON 32UHD144  ·  USB connected"), fg=accent)
                if result.get("already_set"):
                    self.status.configure(text="Monitor is already awake on %s · read %d controls." % (label, len(self.values)), fg=accent)
                else:
                    self.status.configure(text="Switched monitor to %s on wake · verified · read %d controls." % (label, len(self.values)), fg=accent)

            self.run(work, done, "Watching for monitor power-on to switch to %s (%ds) — power-cycle the monitor now." % (label, timeout))

        def cancel_input_watcher(self):
            if self.watch_stop is not None:
                self.watch_stop.set()
                self.status.configure(text="Cancelling power-on input watcher…", fg=muted)

        def watcher_card(self):
            input_setting = BY_KEY["input_source"]
            frame = tk.Frame(self.rows, bg=panel, padx=16, pady=14)
            frame.pack(fill="x", pady=(6, 9))
            top = tk.Frame(frame, bg=panel)
            top.pack(fill="x")
            tk.Label(top, text="Power-on input watcher", bg=panel, fg=ink, anchor="w", font=("Segoe UI", 11, "bold")).pack(side="left")
            badge_text = "Watching…" if self.watch_active else "Ready"
            badge_color = "#ffb39b" if self.watch_active else accent
            tk.Label(top, text=badge_text, bg=panel, fg=badge_color).pack(side="right")
            tk.Label(
                frame,
                text="If the monitor is stuck in Amber standby on another port, choose the target input below, click Start watcher, then power-cycle the monitor (off → on). The app switches ports the instant the scaler wakes.",
                bg=panel, fg=muted, anchor="w", justify="left", wraplength=540,
            ).pack(fill="x", pady=(6, 10))
            controls = tk.Frame(frame, bg=panel)
            controls.pack(fill="x")
            labels = list(input_setting.choices.values())
            combo = ttk.Combobox(
                controls,
                textvariable=self.watch_target_var,
                values=labels,
                state="disabled" if self.busy else "readonly",
            )
            combo.pack(side="left", fill="x", expand=True)
            tk.Label(controls, text="Timeout (s):", bg=panel, fg=muted).pack(side="left", padx=(12, 6))
            spin = tk.Spinbox(
                controls,
                from_=5,
                to=600,
                textvariable=self.watch_timeout_var,
                width=5,
                bg="#293342",
                fg=ink,
                insertbackground=ink,
                buttonbackground="#293342",
                relief="flat",
                font=("Segoe UI", 10),
                state="disabled" if self.busy else "normal",
            )
            spin.pack(side="left")
            if self.watch_active:
                action = self.button(controls, "Cancel watcher", self.cancel_input_watcher)
                action.configure(state="normal")
            else:
                action = self.button(controls, "Start watcher", self.start_input_watcher)
                action.configure(state="disabled" if self.busy else "normal")
            action.pack(side="right", padx=(12, 0))
            self.watch_controls = {"combo": combo, "spin": spin, "button": action}

        def refresh(self):
            def work():
                if self.monitor is not None:
                    self.monitor.close()
                    self.monitor = None
                monitor = DemoMonitor() if demo else Monitor(open_usb())
                try:
                    values, errors = read_all(monitor)
                    firmware, firmware_error = read_firmware_version(monitor, values)
                except BaseException:
                    monitor.close()
                    raise
                display_status = {"supported": False, "xeneon_paths": [], "power": {}} if demo else inspect_windows_displays()
                warnings = analyze_connection(display_status, values, errors)
                self.monitor = monitor
                return monitor, values, errors, firmware, firmware_error, display_status, warnings
            def done(result):
                self.monitor, self.values, self.errors, self.firmware_version, self.firmware_error, self.display_status, self.warnings = result
                if not self.values:
                    self.connection.configure(text="USB connected · monitor not responding", fg="#ffb39b")
                    msg = next(iter(self.errors.values()), "No controls responded. Click Refresh to retry.")
                    if self.warnings:
                        msg = msg + " " + self.warnings[0]
                    self.status.configure(text=msg, fg="#ffb39b")
                    return
                self.connection.configure(text=("DEMO — hardware writes disabled" if demo else "CORSAIR XENEON 32UHD144  ·  USB connected"), fg=accent)
                suffix = " Some controls did not respond." if self.errors else ""
                if self.warnings:
                    suffix += " See Information tab for connection warnings (%d)." % len(self.warnings)
                self.status.configure(text="Read %d controls. Changes apply only when you click Apply.%s" % (len(self.values), suffix), fg=muted)
            self.run(work, done, "Reading OSD settings over USB…")

        def show(self, category):
            self.category = category
            self.title.configure(text=category if category != "OSD" else "OSD settings")
            for key, b in self.nav.items():
                b.configure(bg="#3a4930" if key == category else "#1c222c", fg=accent if key == category else ink)
            for child in self.rows.winfo_children():
                child.destroy()
            self.widgets = []
            self.rows_by_key = {}
            self.canvas.yview_moveto(0)
            if category == "Information":
                self.hint.configure(text="Connection details, Windows video status, and current settings.")
                firmware = self.firmware_version or ("Unavailable: " + self.firmware_error if self.firmware_error else "Unavailable — connect and Refresh")
                video_lines = []
                if self.display_status.get("supported"):
                    paths = self.display_status.get("xeneon_paths") or []
                    if paths:
                        for p in paths:
                            state = "active" if p["active"] else "available"
                            hz = (" @ %g Hz" % p["refresh_hz"]) if p["refresh_hz"] else ""
                            video_lines.append("Windows video path: %s (%s%s)" % (p["technology"], state, hz))
                    else:
                        video_lines.append("Windows video path: none detected")
                    timeout = (self.display_status.get("power") or {}).get("display_timeout_ac_sec")
                    if isinstance(timeout, int):
                        video_lines.append("Windows AC display sleep: %s" % ("Never" if timeout == 0 else "%d min" % max(1, round(timeout / 60))))
                warn_block = ("\n\nConnection warnings:\n- " + "\n- ".join(self.warnings)) if self.warnings else ""
                video_block = ("\n" + "\n".join(video_lines)) if video_lines else ""
                details = ("Xeneon Control " + VERSION + "\n\n" + MODEL + "\nFirmware version: " + firmware + "\nUSB device 1B1C:0D05\nNative WinUSB / libusb transport" + video_block + warn_block + "\n\n"
                           "No Corsair installation, account, network connection,\nstartup entry, or background service.\n\n"
                           "HDR, refresh rate, and resolution are managed by\nyour operating system. The monitor may lock some\ncontrols in HDR or calibrated picture presets.\n\n"
                           "OSD timeout, USB-C lane selection, and factory reset\nare not exposed in this version.\n\n" +
                           "\n".join("%s: %s" % (s.label, self.display_value(s, self.values[s.key])) for s in SETTINGS if s.key in self.values))
                tk.Label(self.rows, text=details, justify="left", anchor="nw", bg=panel, fg=ink, padx=18, pady=18, wraplength=540).pack(fill="x")
                return
            self.hint.configure(text="Picture presets and HDR can lock individual controls. Every change is read back to verify it.")
            if category == "Input":
                self.hint.configure(text="Switch inputs immediately when awake, or use the Power-on input watcher to catch and switch the monitor when it wakes from Amber standby.")
            if self.monitor is None and not self.busy:
                if category == "Input":
                    self.watcher_card()
                tk.Label(self.rows, text="Connect the monitor's USB IN port to your PC\nwith a USB data cable, then click Refresh.\n\nOn Ubuntu, install the included udev rule first.", justify="left", bg=panel, fg=ink, padx=20, pady=24, wraplength=520).pack(fill="x")
                return
            for s in SETTINGS:
                if s.group == category:
                    self.row(s)
            if category == "Input":
                self.watcher_card()

        def display_value(self, s, value):
            if s.key == "color_temperature" and value == 4:
                return "Color space (preset controlled)"
            return s.choices.get(value, "Current value %d (preset controlled)" % value) if s.choices else str(value)

        def row(self, s):
            frame = tk.Frame(self.rows, bg=panel, padx=16, pady=12)
            frame.pack(fill="x", pady=(0, 9))
            top = tk.Frame(frame, bg=panel)
            top.pack(fill="x")
            tk.Label(top, text=s.label, bg=panel, fg=ink, anchor="w", font=("Segoe UI", 11, "bold")).pack(side="left")
            current = self.values.get(s.key)
            current_label = tk.Label(top, text="—" if current is None else self.display_value(s, current), bg=panel, fg=accent)
            current_label.pack(side="right")
            controls = tk.Frame(frame, bg=panel)
            controls.pack(fill="x", pady=(10, 0))
            active = current is not None and not self.busy
            button = self.button(controls, "Apply", lambda: None)
            button.pack(side="right", padx=(14, 0))
            if s.choices:
                choices = list(s.choices)
                labels = list(s.choices.values())
                value = tk.StringVar(value=s.choices.get(current, "Select a value"))
                combo = ttk.Combobox(controls, textvariable=value, values=labels, state="readonly" if active else "disabled")
                combo.pack(side="left", fill="x", expand=True)
                def apply():
                    if value.get() not in labels:
                        return
                    self.apply(s, choices[labels.index(value.get())])
                button.configure(command=apply)
                self.widgets.append(combo)
                editors = [combo, button]
            else:
                value = tk.IntVar(value=current if current is not None else s.minimum)
                spin = tk.Spinbox(controls, from_=s.minimum, to=s.maximum, textvariable=value, width=5, bg="#293342", fg=ink, insertbackground=ink, buttonbackground="#293342", relief="flat", font=("Segoe UI", 11), state="normal" if active else "disabled")
                spin.pack(side="right", padx=(12, 0))
                slider = ttk.Scale(controls, from_=s.minimum, to=s.maximum, variable=value, orient="horizontal",
                                   command=lambda v: value.set(round(float(v))), state="normal" if active else "disabled", takefocus=True)
                slider.pack(side="left", fill="x", expand=True)
                def apply():
                    try:
                        self.apply(s, value.get())
                    except (ValueError, tk.TclError) as exc:
                        self.status.configure(text="Enter a valid number for " + s.label, fg="#ffb39b")
                button.configure(command=apply)
                self.widgets.extend([spin, slider])
                editors = [spin, slider, button]
            self.rows_by_key[s.key] = {"variable": value, "displayed": value.get(), "current": current_label, "editors": editors}
            button.configure(state="normal" if active else "disabled")
            if s.key in self.errors:
                tk.Label(frame, text="Unavailable: " + self.errors[s.key], bg=panel, fg=muted, wraplength=510, justify="left").pack(anchor="w", pady=(8, 0))

        def apply(self, setting, value):
            try:
                setting.validate(value)
            except ValueError as exc:
                self.status.configure(text=str(exc), fg="#ffb39b")
                return
            if setting.key == "input_source" and not messagebox.askokcancel("Switch monitor input", "Switch to %s?\n\nThe picture on this PC may disappear. Use the monitor joystick to switch back if needed." % self.display_value(setting, value), parent=root):
                return
            def work():
                return apply_one(self.monitor, setting, value)
            def done(result):
                before, actual, error = result
                if actual is not None:
                    self.values[setting.key] = actual
                    self.errors.pop(setting.key, None)
                self.sync_row(setting.key)
                if error:
                    self.status.configure(text=error, fg="#ffb39b")
                    return
                self.undo = (setting, before)
                self.status.configure(text="%s set to %s · verified on monitor" %
                    (setting.label, self.display_value(setting, value)), fg=accent)
                if before != value:
                    self.background.request(related_settings(setting))
            self.run(work, done, "Applying %s…" % setting.label, preserve_editors=True)

        def undo_change(self):
            if self.undo:
                self.apply(*self.undo)

        def save_profile(self):
            path = filedialog.asksaveasfilename(parent=root, title="Save picture profile", defaultextension=".json", filetypes=[("Xeneon picture profile", "*.json")])
            if not path:
                return
            def work():
                values, errors = read_all(self.monitor)
                saved = {}
                for s in SETTINGS:
                    if s.profile and s.key in values:
                        try:
                            s.validate(values[s.key])
                            saved[s.key] = values[s.key]
                        except ValueError:
                            pass
                if not saved:
                    raise UsbError("No picture settings could be read.")
                Path(path).write_text(json.dumps({"format": "xeneon-control-v1", "model": MODEL, "values": saved}, indent=2), encoding="utf-8")
                return values, errors
            def done(result):
                self.values, self.errors = result
                self.status.configure(text="Picture profile saved to " + path, fg=accent)
            self.run(work, done, "Reading current picture settings for the profile…")

        def load_profile(self):
            path = filedialog.askopenfilename(parent=root, title="Load picture profile", filetypes=[("Xeneon picture profile", "*.json")])
            if not path:
                return
            try:
                if Path(path).stat().st_size > 65536:
                    raise ValueError("Profile is too large.")
                changes = validate_profile(json.loads(Path(path).read_text(encoding="utf-8")))
            except (ValueError, OSError) as exc:
                messagebox.showerror("Cannot load profile", str(exc), parent=root)
                return
            summary = "\n".join("%s: %s" % (s.label, self.display_value(s, v)) for s, v in changes)
            if not messagebox.askokcancel("Apply picture profile", summary + "\n\nApply these settings to the monitor?", parent=root):
                return
            self.undo = None
            def work():
                applied, skipped = [], []
                # Calibrated modes can reject controls they own. Continue and report each one.
                for s, v in changes:
                    try:
                        set_verified(self.monitor, s, v)
                        applied.append(s.label)
                    except UsbError as exc:
                        skipped.append(str(exc))
                values, errors = read_all(self.monitor)
                return values, errors, applied, skipped
            def done(result):
                self.values, self.errors, applied, skipped = result
                self.status.configure(text="Profile applied: %d verified, %d not applied." % (len(applied), len(skipped)), fg="#ffb39b" if skipped else accent)
                if skipped:
                    messagebox.showinfo("Profile results", "\n\n".join(skipped), parent=root)
            self.run(work, done, "Applying picture profile…")

        def restore(self):
            if self.closed:
                return
            self.tray_hidden = False
            root.deiconify()
            root.lift()
            root.focus_force()

        def hide_to_tray(self):
            if self.closed:
                return
            if self.tray and self.tray.available():
                self.tray_hidden = True
                root.withdraw()
            else:
                messagebox.showinfo("System tray unavailable",
                    "A system tray is not available. The window will stay open.\n\n"
                    "Use Exit to quit. On Ubuntu, install the AppIndicator packages "
                    "and enable your desktop's AppIndicator extension.", parent=root)

        def close(self):
            if self.closed:
                return
            self.closed = True
            if self.watch_stop is not None:
                self.watch_stop.set()
            if self.keep_awake is not None:
                self.keep_awake.close()
            self.background.close()
            if self.tray:
                self.tray.close()
            root.withdraw()
            # Finish the one in-flight transaction before closing its USB handle.
            def cleanup():
                if self.monitor:
                    self.monitor.close()
            cleaned = self.executor.submit(cleanup)
            self.executor.shutdown(wait=False)
            def finish():
                if not cleaned.done():
                    root.after(40, finish)
                    return
                root.destroy()
            root.after(40, finish)

    app = App()
    if _test_driver is not None:
        root.after(0, lambda: _test_driver(root, app))
    smoke_result = [False]
    if smoke or tray_smoke:
        deadline = time.monotonic() + 20
        def guarded(callback):
            def invoke():
                try:
                    assert time.monotonic() < deadline, "GUI smoke test timed out"
                    callback()
                except Exception as exc:
                    if sys.stderr:
                        print("GUI smoke test failed: " + str(exc), file=sys.stderr)
                    app.close()
            return invoke

        def complete():
            smoke_result[0] = True
            if sys.stdout:
                print("GUI smoke test passed: all seven sections rendered; %d controls read" % len(app.values))
                if tray_smoke and sys.platform == "win32":
                    print("Native tray callbacks passed: 10 mouse/keyboard restore cycles and Exit")
            app.close()

        native_events = [0x400, 0x401] * 5
        def native_restore_cycle():
            assert root.state() == "normal", "Native tray event did not restore the window"
            assert not app.closed, "Native tray restore exited the application"
            if not native_events:
                app.tray.on_exit()
                assert app.closed, "Tray Exit did not begin shutdown"
                assert not app.tray.available(), "Exit did not remove the tray icon"
                complete()
                return
            app.hide_to_tray()
            root.update_idletasks()
            assert root.state() == "withdrawn", "Close did not hide the window"
            event = native_events.pop(0)
            posted = app.tray.user.PostMessageW(app.tray.window, 0x8001, 0, (1 << 16) | event)
            assert posted, "Could not deliver the native tray callback"
            root.after(100, guarded(native_restore_cycle))

        def check():
            if app.busy or app.monitor is None:
                root.after(30, guarded(check))
                return
            for category in app.nav:
                app.show(category)
                root.update_idletasks()
                assert app.rows.winfo_width() > 400, category
            app.show("Picture")
            if tray_smoke:
                assert app.tray and app.tray.available(), "No system tray is available"
                if sys.platform == "win32":
                    native_restore_cycle()
                    return
                app.hide_to_tray()
                root.update_idletasks()
                assert root.state() == "withdrawn", "Close did not hide the window"
                app.tray.on_show()
                root.update_idletasks()
                assert root.state() == "normal", "Tray Open did not restore the window"
                app.tray.on_exit()
                assert app.closed and not app.tray.available(), "Tray Exit did not clean up"
            complete()
        root.after(100, guarded(check))
    root.mainloop()
    return not (smoke or tray_smoke) or smoke_result[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Lightweight USB OSD control for Corsair XENEON 32UHD144")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--demo", action="store_true", help="Preview with simulated settings; no USB access")
    parser.add_argument("--smoke-test", action="store_true", help="Render every section with demo data, then exit")
    parser.add_argument("--tray-smoke-test", action="store_true", help="Test native tray hide, restore, and Exit with demo data")
    parser.add_argument("--diagnose", action="store_true", help="Read settings and print a JSON diagnostic")
    parser.add_argument("--display-status", action="store_true", help="Inspect Windows video paths and power settings (no USB access)")
    parser.add_argument("--wake-display", action="store_true", help="Send a Windows display wake pulse and force GPU mode re-enumeration")
    parser.add_argument("--watch-input", metavar="PORT", help="Watch USB across power-cycle and switch to PORT (hdmi1, hdmi2, dp, usbc) as soon as the monitor wakes")
    parser.add_argument("--watch-timeout", type=int, default=120, help="Seconds to wait for --watch-input (default: 120)")
    parser.add_argument("--list", action="store_true", help="List supported settings and allowed values")
    parser.add_argument("--get", metavar="SETTING", choices=sorted(BY_KEY))
    parser.add_argument("--set", nargs=2, metavar=("SETTING", "VALUE"), help="Write an allowlisted setting, then verify it")
    parser.add_argument("--output", type=Path, help="Write CLI output to this file (useful for the Windows EXE)")
    args = parser.parse_args(argv)
    def output(value):
        text = json.dumps(value, indent=2, ensure_ascii=False)
        if args.output:
            args.output.write_text(text + "\n", encoding="utf-8")
        elif sys.stdout:
            print(text)
    if args.list:
        output({s.key: {"label": s.label, "choices": s.choices} if s.choices else {"label": s.label, "minimum": s.minimum, "maximum": s.maximum} for s in SETTINGS})
        return 0
    if args.display_status:
        info = inspect_windows_displays()
        output({"application": "Xeneon Control " + VERSION, "display_status": info, "warnings": analyze_connection(info)})
        return 0
    if args.wake_display:
        result = wake_and_redetect_displays()
        output(result)
        return 0 if result.get("ok") else 1
    try:
        with InstanceLock():
            if args.watch_input is not None:
                target = resolve_input_value(args.watch_input)
                if not 5 <= args.watch_timeout <= 600:
                    raise ValueError("--watch-timeout must be between 5 and 600 seconds")
                if args.demo:
                    demo_mon = DemoMonitor()
                    before = demo_mon.values["input_source"]
                    demo_mon.set(BY_KEY["input_source"], target)
                    output({"setting": "input_source", "before": before, "value": target, "switched": before != target, "already_set": before == target, "verified": True, "demo": True})
                    return 0
                result = watch_input_on_wake(
                    open_usb,
                    BY_KEY["input_source"],
                    target,
                    timeout=args.watch_timeout,
                    on_status=(lambda msg: print(msg, file=sys.stderr, flush=True)) if sys.stderr and not args.output else None,
                )
                result["setting"] = "input_source"
                result["demo"] = False
                output(result)
                return 0 if result.get("verified") else 1
            if not (args.diagnose or args.get or args.set):
                passed = gui(args.demo or args.smoke_test or args.tray_smoke_test, args.smoke_test, args.tray_smoke_test)
                if args.output and (args.smoke_test or args.tray_smoke_test):
                    output({"passed": passed, "tray_test": args.tray_smoke_test, "version": VERSION})
                return 0 if passed else 1
            setting = None
            value = None
            if args.set:
                key, raw = args.set
                if key not in BY_KEY:
                    raise ValueError("Unknown setting: " + key)
                setting = BY_KEY[key]
                value = int(raw, 0)
                setting.validate(value)
            monitor = DemoMonitor() if args.demo else Monitor(open_usb())
            try:
                if args.set:
                    before = set_verified(monitor, setting, value)
                    output({"setting": setting.key, "before": before, "value": value, "verified": True, "demo": args.demo})
                elif args.get:
                    s = BY_KEY[args.get]
                    output({"setting": s.key, "value": monitor.get(s.code, s.vendor), "demo": args.demo})
                else:
                    report = diagnostic(monitor, demo=args.demo)
                    report["demo"] = args.demo
                    output(report)
                    if not report["values"]:
                        return 1
            finally:
                monitor.close()
    except (UsbError, OSError, ValueError) as exc:
        if args.output:
            output({"error": str(exc)})
        elif sys.stderr:
            print("Xeneon Control: " + str(exc), file=sys.stderr)
        else:
            import tkinter.messagebox
            tkinter.messagebox.showerror("Xeneon Control", str(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
