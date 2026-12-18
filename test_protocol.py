import json
import threading
import unittest
from unittest.mock import Mock
from unittest.mock import patch
from protocol import packet, parse_reply, checksum, Monitor, StaleReplyError, WrongFeatureError, watch_input_on_wake
from settings import SETTINGS, BY_KEY
from transport import UsbError
from xeneon_control import validate_profile, MODEL, DemoMonitor, set_verified, diagnostic, read_all, resolve_input_value


def reply(code, value, vendor=False):
    if vendor:
        data = bytes([0x6E, 0x89, 2, 0, 0xFE, code, 0, 0, 100, 0, value])
    else:
        data = bytes([0x6E, 0x88, 2, 0, code, 0, 0, 100, 0, value])
    return data + bytes([checksum(data) ^ 0x50]) + (b"" if vendor else b"\0")


class FramingTests(unittest.TestCase):
    def test_standard_get_and_set_packets(self):
        self.assertEqual(packet(0x10), bytes.fromhex("6e 51 82 01 10 ac"))
        self.assertEqual(packet(0x10, value=34), bytes.fromhex("6e 51 84 03 10 00 22 8a"))

    def test_vendor_read_uses_fe_write_uses_e0(self):
        self.assertEqual(packet(0xD3, True), bytes.fromhex("6e 51 83 01 fe d3 90"))
        data = packet(0xD3, True, 8)
        self.assertEqual(data[:7], bytes.fromhex("6e 51 84 03 e0 d3 08"))
        self.assertEqual(checksum(data), 0)

    def test_reply_formats(self):
        self.assertEqual(parse_reply(reply(0x10, 33), 0x10), 33)
        self.assertEqual(parse_reply(reply(0xD3, 8, True), 0xD3, True), 8)

    def test_rejects_invalid_checksums_wrong_features_and_error_status(self):
        valid = reply(0x10, 33)
        cases = [valid[:3], bytes([0]) + valid[1:], valid[:9] + bytes([99]) + valid[10:]]
        for bad in cases:
            with self.assertRaises(UsbError):
                parse_reply(bad, 0x10)
        with self.assertRaises(UsbError):
            parse_reply(valid, 0x12)
        invalid = bytearray(valid)
        invalid[3] = 1
        invalid[10] = checksum(invalid[:10]) ^ 0x50
        with self.assertRaises(UsbError):
            parse_reply(bytes(invalid), 0x10)

    def test_busy_is_retried_before_success(self):
        class Usb:
            def __init__(self):
                self.requests = []
                self.replies = [bytes(12), reply(0x10, 33)]
            def transfer(self, request_type, request, **kwargs):
                self.requests.append((request_type, request, kwargs))
                if request_type & 0x80:
                    return self.replies.pop(0)
        usb = Usb()
        with patch("protocol.time.sleep"):
            self.assertEqual(Monitor(usb).get(0x10), 33)
        self.assertEqual(len(usb.requests), 4)
        self.assertEqual(usb.requests[1], (0xC0, 0xA3, {"index": 0x6F, "length": 12}))

    def test_empty_monitor_reply_has_recovery_instructions(self):
        with self.assertRaisesRegex(UsbError, 'empty reply.*USB data cable'):
            parse_reply(bytes(12), 0x10)

    def test_persistent_empty_replies_reset_the_bridge_then_retry_the_read(self):
        usb = Mock()
        replies = iter([bytes(12)] * 3 + [reply(0x10, 33)])
        usb.transfer.side_effect = lambda kind, request, **kw: next(replies) if kind & 0x80 else None
        usb.recover.return_value = True
        with patch('protocol.time.sleep'):
            self.assertEqual(Monitor(usb).get(0x10), 33)
        usb.recover.assert_called_once()
        self.assertEqual(usb.transfer.call_count, 8)
        for call in usb.transfer.call_args_list:
            if not call.args[0] & 0x80:
                self.assertEqual(call.kwargs['data'], packet(0x10))

    def test_malformed_replies_do_not_reset_usb(self):
        usb = Mock()
        usb.transfer.return_value = bytes([0x12]) * 12
        with patch('protocol.time.sleep'), self.assertRaises(UsbError):
            Monitor(usb).get(0x10)
        usb.recover.assert_not_called()
        self.assertEqual(usb.transfer.call_count, 6)

    def test_recovery_cannot_loop_indefinitely(self):
        usb = Mock()
        usb.transfer.return_value = bytes(12)
        usb.recover.return_value = True
        with patch('protocol.time.sleep'), self.assertRaisesRegex(UsbError, 'empty reply'):
            Monitor(usb).get(0x10)
        usb.recover.assert_called_once()
        self.assertEqual(usb.transfer.call_count, 12)

    def test_stale_cached_reply_raises_clear_standby_error_and_skips_firmware(self):
        cached_fw = bytes.fromhex("6e 89 02 00 fe c7 01 00 50 00 08 d5")
        self.assertRaises(WrongFeatureError, parse_reply, cached_fw, 0x10, False)
        self.assertRaises(WrongFeatureError, parse_reply, cached_fw, 0xD3, True)
        usb = Mock()
        usb.transfer.side_effect = lambda kind, req, **kw: cached_fw if kind & 0x80 else None
        usb.recover.return_value = True
        with patch("protocol.time.sleep"):
            mon = Monitor(usb)
            with self.assertRaisesRegex(StaleReplyError, "stale cached reply.*amber"):
                mon.get(0x10, False)
        usb.recover.assert_not_called()
        # read_all should fail fast after 2 controls and diagnostic should not report fake cached firmware.
        usb2 = Mock()
        usb2.transfer.side_effect = lambda kind, req, **kw: cached_fw if kind & 0x80 else None
        with patch("protocol.time.sleep"):
            report = diagnostic(Monitor(usb2), demo=True)
        self.assertEqual(report["values"], {})
        self.assertEqual(len(report["errors"]), len(SETTINGS))
        self.assertIsNone(report["firmware_version"])
        self.assertIn("stale cached data", report["firmware_error"])
        # 2 controls * 3 attempts * 2 transfers = 12 transfers (not 25 * 6 = 150)
        self.assertEqual(usb2.transfer.call_count, 12)

    def test_watch_input_on_wake_handles_power_cycle_and_switches_port(self):
        events = []

        class FirstUsb:
            def __init__(self):
                self.calls = 0
                self.closed = False
            def transfer(self, kind, req, **kw):
                self.calls += 1
                if self.calls <= 2:
                    return bytes(12) if kind & 0x80 else None
                raise UsbError("Device disconnected on power-off")
            def close(self):
                self.closed = True

        class ReconnectedUsb:
            def __init__(self):
                self.current = 0x0F  # DisplayPort
                self.closed = False
                self.writes = []
            def transfer(self, kind, req, **kw):
                if not (kind & 0x80):
                    data = kw["data"]
                    if data[3] == 3 and data[4] == 0x60:
                        self.current = data[6]
                        self.writes.append(data[6])
                    return None
                return reply(0x60, self.current, False)
            def close(self):
                self.closed = True

        first = FirstUsb()
        second = ReconnectedUsb()
        handles = iter([first, UsbError("Powered off"), second])
        def fake_open():
            item = next(handles)
            if isinstance(item, Exception):
                raise item
            return item
        with patch("protocol.time.sleep"):
            result = watch_input_on_wake(
                fake_open,
                BY_KEY["input_source"],
                0x11,
                timeout=30,
                on_status=events.append,
            )
        self.assertTrue(result["switched"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["before"], 0x0F)
        self.assertEqual(result["value"], 0x11)
        self.assertEqual(second.writes, [0x11])
        self.assertTrue(first.closed)
        self.assertTrue(second.closed)
        self.assertTrue(any("switching to hdmi 1" in e.lower() for e in events))

    def test_watch_input_on_wake_cancellation_and_validation(self):
        with self.assertRaises(ValueError):
            watch_input_on_wake(lambda: None, BY_KEY["brightness"], 50)
        stop = threading.Event()
        stop.set()
        result = watch_input_on_wake(lambda: None, BY_KEY["input_source"], 0x12, timeout=30, stop_event=stop)
        self.assertTrue(result["cancelled"])
        self.assertFalse(result["verified"])
        self.assertEqual(resolve_input_value("hdmi1"), 0x11)
        self.assertEqual(resolve_input_value("HDMI 2"), 0x12)
        self.assertEqual(resolve_input_value("dp"), 0x0F)
        self.assertEqual(resolve_input_value("usb-c"), 0x10)
        self.assertEqual(resolve_input_value("0x11"), 0x11)

    def test_firmware_query_is_a_vendor_read(self):
        class Usb:
            def __init__(self): self.requests = []
            def transfer(self, request_type, request, **kwargs):
                self.requests.append((request_type, request, kwargs))
                if request_type & 0x80:
                    # Captured from the actual monitor; checksum included.
                    return bytes.fromhex("6e 89 02 00 fe c7 01 00 50 00 08 d5")
        usb = Usb()
        with patch("protocol.time.sleep"):
            self.assertEqual(Monitor(usb).firmware_version(), "0.08")
        self.assertEqual(usb.requests[0], (0x40, 0xB2, {"data": bytes.fromhex("6e 51 83 01 fe c7 84")}))
        self.assertEqual(len(usb.requests), 2)
        self.assertNotIn((0xC7, True), {(s.code, s.vendor) for s in SETTINGS})

    def test_firmware_failure_does_not_hide_working_settings(self):
        class MissingVersion(DemoMonitor):
            def firmware_version(self): raise UsbError("Version unavailable")
        result = diagnostic(MissingVersion())
        self.assertIsNone(result["firmware_version"])
        self.assertEqual(result["firmware_error"], "Version unavailable")
        self.assertEqual(len(result["values"]), len(SETTINGS))
        self.assertEqual(result["errors"], {})

    def test_write_validation_precedes_usb_access(self):
        class NoUsb:
            def transfer(self, *args, **kwargs):
                raise AssertionError("invalid value reached USB")
        for bad in (-1, 101, True, "33"):
            with self.assertRaises(ValueError):
                Monitor(NoUsb()).set(BY_KEY["brightness"], bad)


class SettingTests(unittest.TestCase):
    def test_known_non_sequential_wire_values(self):
        self.assertEqual(BY_KEY["preset"].choices[8], "Adobe RGB")
        self.assertEqual(BY_KEY["response_time"].choices[3], "Faster")
        self.assertEqual(BY_KEY["response_time"].choices[2], "Fastest")
        self.assertEqual(BY_KEY["input_source"].choices[0x10], "USB-C")
        self.assertEqual(BY_KEY["aspect_ratio"].choices[1], "Auto")

    def test_allowlist_is_unique_and_choices_validate(self):
        self.assertEqual(len(SETTINGS), len(BY_KEY))
        self.assertEqual(len(SETTINGS), len({(s.code, s.vendor) for s in SETTINGS}))
        for s in SETTINGS:
            for v in s.choices or [s.minimum, s.maximum]:
                s.validate(v)

    def test_profiles_cannot_switch_inputs_or_write_unknown_controls(self):
        for values in ({"input_source": 17}, {"0xF0": 1}, {"brightness": True}, {"gamma": 4}, {"brightness": 101}):
            with self.assertRaises(ValueError):
                validate_profile({"format": "xeneon-control-v1", "model": MODEL, "values": values})

    def test_profile_sets_preset_before_dependent_controls(self):
        data = {"format": "xeneon-control-v1", "model": MODEL,
                "values": {"brightness": 33, "preset": 8}}
        self.assertEqual([s.key for s, v in validate_profile(data)], ["preset", "brightness"])

    def test_readback_detects_ignored_writes(self):
        class Locked(DemoMonitor):
            def set(self, s, value):
                pass
        with self.assertRaisesRegex(UsbError, "stayed at"):
            set_verified(Locked(), BY_KEY["brightness"], 34)


if __name__ == "__main__":
    unittest.main()
