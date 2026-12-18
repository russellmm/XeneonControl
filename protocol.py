"""NT68500 MCCS-over-USB framing recovered from MccsProtocols 5.52.93.

Only allowlisted display settings are exposed; no firmware/ISP/register commands.
"""
from functools import reduce
import operator
import threading
import time
from transport import UsbError


class EmptyReplyError(UsbError):
    """The USB bridge responded, but supplied no monitor reply."""


class WrongFeatureError(UsbError):
    """The USB bridge returned a valid MCCS reply for a different feature."""


class StaleReplyError(UsbError):
    """The USB bridge repeatedly returned the same cached reply from an earlier read."""


def checksum(data):
    return reduce(operator.xor, data, 0)


def _is_valid_mccs_reply(data):
    """Return True if data is a syntactically valid standard or vendor MCCS reply."""
    if len(data) < 11 or data[0] != 0x6E:
        return False
    size = data[1] & 0x7F
    if size not in (8, 9):
        return False
    expected = size + 3
    if len(data) < expected or data[2] != 2 or data[3] != 0:
        return False
    if size == 9 and data[4] != 0xFE:
        return False
    return checksum(data[:expected]) == 0x50


def packet(code, vendor=False, value=None):
    if not 0 <= code <= 255:
        raise ValueError("Feature code must be a byte")
    if value is not None and not 0 <= value <= 255:
        raise ValueError("Setting must be a byte")
    if value is None:
        body = [1, 0xFE, code] if vendor else [1, code]
    else:
        body = [3, 0xE0, code, value] if vendor else [3, code, 0, value]
    data = bytes([0x6E, 0x51, 0x80 | len(body)] + body)
    return data + bytes([checksum(data)])


def parse_reply(data, code, vendor=False):
    expected = 12 if vendor else 11
    if len(data) >= expected and not any(data):
        raise EmptyReplyError(
            "The monitor returned an empty reply. Check that it is powered on "
            "and showing this PC, then reconnect its USB data cable and Refresh. "
            "If this persists, turn the monitor off and on.")
    if len(data) < expected or data[0] != 0x6E:
        raise UsbError("Invalid monitor reply")
    size = data[1] & 0x7F
    if size == 0:
        raise UsbError("Monitor busy")
    if size != expected - 3 or data[2] != 2 or data[3] != 0:
        if _is_valid_mccs_reply(data):
            raise WrongFeatureError("Monitor replied to a different setting")
        raise UsbError("Unsupported setting or invalid monitor reply: " + data.hex(" "))
    if checksum(data[:expected]) != 0x50:
        raise UsbError("Monitor reply checksum mismatch")
    if vendor:
        if data[4:6] != bytes([0xFE, code]):
            raise WrongFeatureError("Monitor replied to a different setting")
    elif data[4] != code:
        raise WrongFeatureError("Monitor replied to a different setting")
    return data[expected - 2]


class Monitor:
    def __init__(self, usb):
        self.usb = usb
        self.lock = threading.RLock()
        self.next_request = 0.0

    def _pace(self):
        time.sleep(max(0.0, self.next_request - time.monotonic()))

    def get(self, code, vendor=False):
        with self.lock:
            last = None
            empty_replies = 0
            stale_reply = None
            stale_count = 0
            for attempt in range(6):
                self._pace()
                reply = None
                try:
                    self.usb.transfer(0x40, 0xB2, data=packet(code, vendor))
                    time.sleep(0.06)
                    reply = self.usb.transfer(0xC0, 0xA3, index=0x6F, length=12)
                    self.next_request = time.monotonic() + 0.05
                    return parse_reply(reply, code, vendor)
                except UsbError as exc:
                    last = exc
                    if isinstance(exc, EmptyReplyError):
                        empty_replies += 1
                    if isinstance(exc, WrongFeatureError) and reply is not None:
                        if stale_reply == reply:
                            stale_count += 1
                        else:
                            stale_reply = reply
                            stale_count = 1
                    self.next_request = time.monotonic() + 0.2
                if attempt == 2:
                    if stale_count == 3:
                        raise StaleReplyError(
                            "The monitor scaler is not responding (USB bridge returned a stale "
                            "cached reply). If the power LED is amber, the monitor is asleep or "
                            "on another input—wake it, check your video cable/input source, or "
                            "power-cycle the monitor.")
                    recover = getattr(self.usb, "recover", None)
                    # Only three empty replies justify resetting the Linux USB
                    # bridge. Unsupported or malformed feature replies do not.
                    if empty_replies != 3 or recover is None or not recover():
                        break
                    self.next_request = 0.0
            raise last

    def firmware_version(self):
        # Corsair's GetFirmwareVersions dispatch reads vendor C7 and builds
        # Version(major=0, minor=reply_byte). Match the OSD's two-digit minor.
        return "0.%02d" % self.get(0xC7, vendor=True)

    def set(self, setting, value):
        # Validation lives here as well as in the UI and CLI.
        setting.validate(value)
        with self.lock:
            self._pace()
            self.usb.transfer(0x40, 0xB2, data=packet(setting.code, setting.vendor, value))
            self.next_request = time.monotonic() + setting.settle_delay(value)

    def close(self):
        with self.lock:
            self.usb.close()


def watch_input_on_wake(open_usb_fn, input_setting, target_value, timeout=120.0, stop_event=None, on_status=None):
    """Poll USB until the monitor scaler wakes up (including across power-cycle), then switch input."""
    if input_setting.key != "input_source":
        raise ValueError("Wake watcher only supports the input_source setting")
    input_setting.validate(target_value)
    target_label = input_setting.choices.get(target_value, str(target_value))

    def cancelled():
        return stop_event is not None and stop_event.is_set()

    def sleep_step(seconds):
        if stop_event is not None:
            stop_event.wait(seconds)
        else:
            time.sleep(seconds)

    last_status = [None]
    def emit(message):
        if on_status is not None and message != last_status[0]:
            last_status[0] = message
            on_status(message)

    deadline = time.monotonic() + float(timeout)
    usb = None
    was_disconnected = False
    sent_on_reconnect = False
    try:
        while not cancelled() and time.monotonic() < deadline:
            remaining = max(1, int(deadline - time.monotonic()))
            if usb is None:
                try:
                    usb = open_usb_fn()
                except UsbError:
                    was_disconnected = True
                    emit("Waiting for monitor power-on (%ds left) — turn the monitor on to switch to %s…" % (remaining, target_label))
                    sleep_step(0.25)
                    continue
                if was_disconnected:
                    emit("Monitor USB reconnected — waiting for scaler wake to switch to %s…" % target_label)
                    sleep_step(1.2)
                    sent_on_reconnect = False
                    if cancelled():
                        break
            try:
                usb.transfer(0x40, 0xB2, data=packet(input_setting.code, input_setting.vendor))
                sleep_step(0.06)
                if cancelled():
                    break
                raw = usb.transfer(0xC0, 0xA3, index=0x6F, length=12)
                try:
                    current = parse_reply(raw, input_setting.code, input_setting.vendor)
                except UsbError:
                    if was_disconnected and not sent_on_reconnect:
                        emit("Scaler waking — sending switch to %s…" % target_label)
                        usb.transfer(0x40, 0xB2, data=packet(input_setting.code, input_setting.vendor, target_value))
                        sent_on_reconnect = True
                        sleep_step(1.5)
                        continue
                    emit("Watching for monitor wake (%ds left) — power-cycle the monitor to switch to %s." % (remaining, target_label))
                    sleep_step(0.2)
                    continue

                if current == target_value:
                    return {
                        "switched": False,
                        "already_set": True,
                        "before": current,
                        "value": current,
                        "verified": True,
                        "cancelled": False,
                    }

                current_label = input_setting.choices.get(current, "0x%02X" % current)
                emit("Monitor woke on %s — switching to %s…" % (current_label, target_label))
                usb.transfer(0x40, 0xB2, data=packet(input_setting.code, input_setting.vendor, target_value))
                sleep_step(1.5)
                if cancelled():
                    break
                usb.transfer(0x40, 0xB2, data=packet(input_setting.code, input_setting.vendor))
                sleep_step(0.06)
                if cancelled():
                    break
                raw_after = usb.transfer(0xC0, 0xA3, index=0x6F, length=12)
                try:
                    actual = parse_reply(raw_after, input_setting.code, input_setting.vendor)
                except UsbError:
                    actual = None
                if actual == target_value:
                    return {
                        "switched": True,
                        "already_set": False,
                        "before": current,
                        "value": actual,
                        "verified": True,
                        "cancelled": False,
                    }
                sleep_step(0.25)
            except UsbError:
                try:
                    usb.close()
                except Exception:
                    pass
                usb = None
                was_disconnected = True
                sent_on_reconnect = False
                emit("Monitor powered off / USB disconnected (%ds left) — turn it back on to switch to %s…" % (remaining, target_label))
                sleep_step(0.3)
    finally:
        if usb is not None:
            try:
                usb.close()
            except Exception:
                pass

    if cancelled():
        return {
            "switched": False,
            "already_set": False,
            "before": None,
            "value": None,
            "verified": False,
            "cancelled": True,
        }
    raise UsbError("Timed out after %ds waiting for the monitor to wake up and switch to %s." % (int(timeout), target_label))
