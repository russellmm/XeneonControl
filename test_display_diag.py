"""Tests for Windows display diagnostics, connection warnings, and KeepAwake."""
import unittest
from unittest.mock import Mock

from display_diag import KeepAwake, analyze_connection


class DisplayDiagTests(unittest.TestCase):
    def test_warns_on_dual_cable_and_standby_deadlock(self):
        info = {
            "supported": True,
            "xeneon_paths": [
                {"technology": "HDMI", "active": True, "available": True, "refresh_hz": 60.0},
                {"technology": "DisplayPort", "active": False, "available": True, "refresh_hz": 0.0},
            ],
            "power": {"display_timeout_ac_sec": 1200, "usb_selective_suspend_ac": True},
        }
        warnings = analyze_connection(info, values={}, errors={"preset": "stale cached reply"})
        text = "\n".join(warnings)
        self.assertIn("Both HDMI and DisplayPort", text)
        self.assertIn("amber standby", text)
        self.assertIn("20 min", text)
        self.assertIn("USB selective suspend", text)

    def test_warns_on_input_source_mismatch(self):
        info = {
            "supported": True,
            "xeneon_paths": [
                {"technology": "HDMI", "active": True, "available": True, "refresh_hz": 60.0},
            ],
            "power": {"display_timeout_ac_sec": 0, "usb_selective_suspend_ac": False},
        }
        warnings = analyze_connection(info, values={"input_source": 0x0F, "source_detection": 1}, errors={})
        text = "\n".join(warnings)
        self.assertIn("Input mismatch", text)
        self.assertIn("Source Detection is set to Auto", text)

    def test_clean_single_cable_manual_no_sleep_has_no_warnings(self):
        info = {
            "supported": True,
            "xeneon_paths": [
                {"technology": "HDMI", "active": True, "available": True, "refresh_hz": 144.0},
            ],
            "power": {"display_timeout_ac_sec": 0, "usb_selective_suspend_ac": False},
        }
        warnings = analyze_connection(info, values={"input_source": 0x11, "source_detection": 0}, errors={})
        self.assertEqual(warnings, [])

    def test_keep_awake_sets_and_clears_execution_state(self):
        kernel = Mock()
        kernel.SetThreadExecutionState.return_value = 0x80000000
        guard = KeepAwake(kernel32=kernel)
        self.assertTrue(guard.available())
        self.assertTrue(guard.set_enabled(True))
        self.assertTrue(guard.enabled)
        kernel.SetThreadExecutionState.assert_called_with(KeepAwake.ES_CONTINUOUS | KeepAwake.ES_DISPLAY_REQUIRED)
        guard.close()
        self.assertFalse(guard.enabled)
        kernel.SetThreadExecutionState.assert_called_with(KeepAwake.ES_CONTINUOUS)


if __name__ == "__main__":
    unittest.main()
