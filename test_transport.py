"""Linux USB discovery and failure cleanup, without physical device access."""
import ctypes as C
import sys
import unittest
from unittest.mock import Mock, patch

from transport import LinuxUsb, UsbError, VID, PID


class LinuxUsbTests(unittest.TestCase):
    def library(self, ids=((VID, PID),), open_result=0, list_result=None):
        lib = Mock()
        devices = (C.c_void_p * len(ids))(*range(1, len(ids) + 1))

        def init(context):
            context._obj.value = 123
            return 0

        def get_list(context, output):
            C.cast(output, C.POINTER(C.POINTER(C.c_void_p)))[0] = devices
            return len(ids) if list_result is None else list_result

        def descriptor(device, output):
            vendor, product = ids[device - 1]
            output[8:10] = vendor.to_bytes(2, sys.byteorder)
            output[10:12] = product.to_bytes(2, sys.byteorder)
            return 0

        def open_device(device, handle):
            if open_result == 0:
                handle._obj.value = 456
            return open_result

        lib.libusb_init.side_effect = init
        lib.libusb_get_device_list.side_effect = get_list
        lib.libusb_get_device_descriptor.side_effect = descriptor
        lib.libusb_open.side_effect = open_device
        lib.libusb_reset_device.return_value = 0
        lib.libusb_error_name.side_effect = lambda code: {
            -1: b'LIBUSB_ERROR_IO', -3: b'LIBUSB_ERROR_ACCESS',
            -6: b'LIBUSB_ERROR_BUSY',
        }[code]
        return lib

    def open(self, lib):
        with patch('transport.ctypes.util.find_library', return_value='libusb.so'), \
             patch('transport.C.CDLL', return_value=lib):
            return LinuxUsb()

    def test_selects_only_the_monitor_and_releases_resources(self):
        lib = self.library(ids=((0x1234, 0x5678), (VID, PID)))
        usb = self.open(lib)
        self.assertEqual(usb.handle.value, 456)
        self.assertEqual(lib.libusb_open.call_args.args[0], 2)
        lib.libusb_free_device_list.assert_called_once()
        usb.close()
        usb.close()
        lib.libusb_close.assert_called_once()
        lib.libusb_exit.assert_called_once()

    def test_access_denied_has_setup_instructions_and_cleans_up(self):
        lib = self.library(open_result=-3)
        with self.assertRaisesRegex(UsbError, 'connected, but USB access is denied.*--permissions-only'):
            self.open(lib)
        lib.libusb_free_device_list.assert_called_once()
        lib.libusb_exit.assert_called_once()
        lib.libusb_close.assert_not_called()

    def test_missing_monitor_has_cable_instructions(self):
        lib = self.library(ids=((0x1234, 0x5678),))
        with self.assertRaisesRegex(UsbError, 'not found.*USB IN'):
            self.open(lib)
        lib.libusb_open.assert_not_called()
        lib.libusb_free_device_list.assert_called_once()
        lib.libusb_exit.assert_called_once()

    def test_other_open_error_is_preserved(self):
        lib = self.library(open_result=-6)
        with self.assertRaisesRegex(UsbError, 'LIBUSB_ERROR_BUSY'):
            self.open(lib)
        lib.libusb_exit.assert_called_once()

    def test_enumeration_failure_closes_context(self):
        lib = self.library(list_result=-1)
        with self.assertRaisesRegex(UsbError, 'Cannot enumerate.*LIBUSB_ERROR_IO'):
            self.open(lib)
        lib.libusb_free_device_list.assert_not_called()
        lib.libusb_exit.assert_called_once()

    def test_recovery_resets_and_reopens_only_once(self):
        lib = self.library()
        usb = self.open(lib)
        with patch('transport.time.sleep'):
            self.assertTrue(usb.recover())
            self.assertFalse(usb.recover())
        self.assertEqual(usb.handle.value, 456)
        lib.libusb_reset_device.assert_called_once()
        self.assertEqual(lib.libusb_open.call_count, 2)
        usb.close()
        self.assertEqual(lib.libusb_close.call_count, 2)
        lib.libusb_exit.assert_called_once()

    def test_failed_reopen_never_transfers_using_a_null_handle(self):
        lib = self.library()
        usb = self.open(lib)
        lib.libusb_open.side_effect = lambda device, handle: -3
        with patch('transport.time.sleep'), self.assertRaisesRegex(UsbError, 'access is denied'):
            usb.recover()
        with self.assertRaisesRegex(UsbError, 'connection was lost'):
            usb.transfer(0xc0, 0xa3, length=12)
        lib.libusb_control_transfer.assert_not_called()
        self.assertFalse(usb.recover())
        usb.close()
        lib.libusb_exit.assert_called_once()


if __name__ == '__main__':
    unittest.main()
