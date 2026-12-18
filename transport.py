"""Minimal native USB transport. No Corsair libraries or third-party Python packages."""
import ctypes as C
import ctypes.util
import os
import sys
import time

VID, PID = 0x1B1C, 0x0D05


class UsbError(Exception):
    pass


class WindowsUsb:
    def __init__(self, identifier=None):
        from ctypes import wintypes as W
        import winreg
        self.file = None
        self.handle = C.c_void_p()
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        self.usb = C.WinDLL("winusb", use_last_error=True)
        self.kernel.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p, W.DWORD, W.DWORD, C.c_void_p]
        self.kernel.CreateFileW.restype = C.c_void_p
        self.kernel.CloseHandle.argtypes = [C.c_void_p]
        self.usb.WinUsb_Initialize.argtypes = [C.c_void_p, C.POINTER(C.c_void_p)]
        self.usb.WinUsb_Free.argtypes = [C.c_void_p]

        class Setup(C.LittleEndianStructure):
            _pack_ = 1
            _fields_ = [("request_type", C.c_ubyte), ("request", C.c_ubyte),
                        ("value", C.c_ushort), ("index", C.c_ushort), ("length", C.c_ushort)]
        self.Setup = Setup
        self.usb.WinUsb_ControlTransfer.argtypes = [C.c_void_p, Setup, C.c_void_p, W.ULONG, C.POINTER(W.ULONG), C.c_void_p]
        candidates = []
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\USB\VID_1B1C&PID_0D05") as root:
                for n in range(winreg.QueryInfoKey(root)[0]):
                    serial = winreg.EnumKey(root, n)
                    try:
                        with winreg.OpenKey(root, serial + r"\Device Parameters") as params:
                            path = winreg.QueryValueEx(params, "SymbolicName")[0]
                            candidates.append((serial, "\\\\?\\" + path[4:]))
                    except OSError:
                        continue
        except OSError:
            pass
        errors = []
        for serial, path in candidates:
            if identifier and identifier != serial:
                continue
            file_handle = self.kernel.CreateFileW(path, 0xC0000000, 3, None, 3, 0x40000000, None)
            if file_handle in (None, C.c_void_p(-1).value):
                errors.append(str(C.WinError(C.get_last_error())))
                continue
            if self.usb.WinUsb_Initialize(file_handle, C.byref(self.handle)):
                self.file = file_handle
                self.identifier = serial
                return
            errors.append(str(C.WinError(C.get_last_error())))
            self.kernel.CloseHandle(file_handle)
        raise UsbError("Cannot open the Corsair USB control device. Connect the monitor's USB IN port to this PC with a data cable. " + "; ".join(errors))

    def transfer(self, request_type, request, value=0, index=0, data=b"", length=0):
        from ctypes import wintypes as W
        size = length if request_type & 0x80 else len(data)
        buf = (C.c_ubyte * size)()
        if data:
            C.memmove(buf, data, len(data))
        transferred = W.ULONG()
        setup = self.Setup(request_type, request, value, index, size)
        if not self.usb.WinUsb_ControlTransfer(self.handle, setup, buf, size, C.byref(transferred), None):
            raise UsbError(str(C.WinError(C.get_last_error())))
        if transferred.value != size:
            raise UsbError("Incomplete USB transfer: %d of %d bytes" % (transferred.value, size))
        return bytes(buf)

    def close(self):
        if self.handle.value:
            self.usb.WinUsb_Free(self.handle)
            self.handle = C.c_void_p()
        if self.file is not None:
            self.kernel.CloseHandle(self.file)
            self.file = None


class LinuxUsb:
    def __init__(self, identifier=None):
        name = ctypes.util.find_library("usb-1.0")
        if not name:
            raise UsbError("Install the USB runtime: sudo apt install libusb-1.0-0")
        try:
            self.lib = C.CDLL(name)
        except OSError as exc:
            raise UsbError("Cannot load libusb-1.0: " + str(exc)) from exc
        self.context = C.c_void_p()
        self.handle = C.c_void_p()
        self.recovery_attempted = False
        self.lib.libusb_init.argtypes = [C.POINTER(C.c_void_p)]
        self.lib.libusb_exit.argtypes = [C.c_void_p]
        self.lib.libusb_exit.restype = None
        self.lib.libusb_close.argtypes = [C.c_void_p]
        self.lib.libusb_close.restype = None
        self.lib.libusb_reset_device.argtypes = [C.c_void_p]
        self.lib.libusb_get_device_list.argtypes = [C.c_void_p, C.POINTER(C.POINTER(C.c_void_p))]
        self.lib.libusb_get_device_list.restype = C.c_ssize_t
        self.lib.libusb_free_device_list.argtypes = [C.POINTER(C.c_void_p), C.c_int]
        self.lib.libusb_free_device_list.restype = None
        self.lib.libusb_get_device_descriptor.argtypes = [C.c_void_p, C.c_void_p]
        self.lib.libusb_open.argtypes = [C.c_void_p, C.POINTER(C.c_void_p)]
        self.lib.libusb_control_transfer.argtypes = [C.c_void_p, C.c_ubyte, C.c_ubyte, C.c_ushort, C.c_ushort, C.c_void_p, C.c_ushort, C.c_uint]
        self.lib.libusb_error_name.argtypes = [C.c_int]
        self.lib.libusb_error_name.restype = C.c_char_p
        result = self.lib.libusb_init(C.byref(self.context))
        if result < 0:
            raise UsbError(self.lib.libusb_error_name(result).decode())
        try:
            self._open_device()
        except Exception:
            self.close()
            raise
        self.identifier = "1b1c:0d05"

    def _open_device(self):
        # The convenience open-by-ID API discards the reason open failed.
        # Enumerate explicitly so a connected but inaccessible monitor is clear.
        devices = C.POINTER(C.c_void_p)()
        count = self.lib.libusb_get_device_list(self.context, C.byref(devices))
        if count < 0:
            raise UsbError("Cannot enumerate USB devices: " + self.lib.libusb_error_name(count).decode())
        errors = []
        try:
            for index in range(count):
                descriptor = (C.c_ubyte * 18)()
                if self.lib.libusb_get_device_descriptor(devices[index], descriptor) < 0:
                    continue
                vendor = int.from_bytes(bytes(descriptor[8:10]), sys.byteorder)
                product = int.from_bytes(bytes(descriptor[10:12]), sys.byteorder)
                if (vendor, product) != (VID, PID):
                    continue
                result = self.lib.libusb_open(devices[index], C.byref(self.handle))
                if result == 0:
                    return
                errors.append(result)
        finally:
            self.lib.libusb_free_device_list(devices, 1)
        if -3 in errors:  # LIBUSB_ERROR_ACCESS
            raise UsbError(
                "The XENEON monitor is connected, but USB access is denied. "
                "Run bash install-ubuntu.sh --permissions-only from the app folder, "
                "then click Refresh. Reconnect the USB data cable if needed. "
                "Run the app as your normal desktop user.")
        if errors:
            names = ", ".join(self.lib.libusb_error_name(code).decode() for code in errors)
            raise UsbError("Cannot open the XENEON USB control device: " + names)
        raise UsbError(
            "XENEON USB control device not found (1b1c:0d05). Connect the monitor's "
            "USB IN port to this PC with a USB data cable, in addition to video. "
            "WSL also requires USB passthrough.")

    def recover(self):
        """Recover a stalled control bridge once per connection, never its USB hub."""
        if self.recovery_attempted or not self.handle.value:
            return False
        self.recovery_attempted = True
        result = self.lib.libusb_reset_device(self.handle)
        # NOT_FOUND means reset caused re-enumeration; the old handle must close.
        if result < 0 and result != -5:
            raise UsbError("Cannot reset the monitor USB connection: " + self.lib.libusb_error_name(result).decode())
        self.lib.libusb_close(self.handle)
        self.handle = C.c_void_p()
        time.sleep(1)
        self._open_device()
        return True

    def transfer(self, request_type, request, value=0, index=0, data=b"", length=0):
        if not self.handle.value:
            raise UsbError("The monitor USB connection was lost. Reconnect its USB data cable and click Refresh.")
        size = length if request_type & 0x80 else len(data)
        buf = (C.c_ubyte * size)()
        if data:
            C.memmove(buf, data, len(data))
        result = self.lib.libusb_control_transfer(self.handle, request_type, request, value, index, buf, size, 1500)
        if result < 0:
            raise UsbError(self.lib.libusb_error_name(result).decode())
        if result != size:
            raise UsbError("Incomplete USB transfer: %d of %d bytes" % (result, size))
        return bytes(buf)

    def close(self):
        if self.handle.value:
            self.lib.libusb_close(self.handle)
            self.handle = C.c_void_p()
        if self.context.value:
            self.lib.libusb_exit(self.context)
            self.context = C.c_void_p()


def open_usb(identifier=None):
    if sys.platform == "win32":
        return WindowsUsb(identifier)
    if sys.platform.startswith("linux"):
        return LinuxUsb(identifier)
    raise UsbError("Supported platforms: Windows and Linux")
