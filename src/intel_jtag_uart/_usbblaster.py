"""Native USB-Blaster I byte transport using the public libftdi1 C API.

Loading this module does not load libraries, enumerate USB, or open a cable.
Only the original 09fb:6001/6002/6003 FTDI-based adapters are supported.
"""

from collections import namedtuple
import ctypes
import ctypes.util
import errno
import fcntl
import hashlib
import math
import os
import stat
import tempfile
import threading
import time


class CableError(OSError):
    """Cable failure with the corresponding jtag_atlantic error code."""

    def __init__(self, code, message):
        self.code = code
        super().__init__(code, message)


class _ContextPrefix(ctypes.Structure):
    # Public libftdi1/ftdi.h ABI, used only after checking major version == 1.
    _fields_ = [("usb_ctx", ctypes.c_void_p), ("usb_dev", ctypes.c_void_p),
                ("usb_read_timeout", ctypes.c_int),
                ("usb_write_timeout", ctypes.c_int)]


class _Version(ctypes.Structure):
    _fields_ = [("major", ctypes.c_int), ("minor", ctypes.c_int),
                ("micro", ctypes.c_int), ("version_str", ctypes.c_char_p),
                ("snapshot_str", ctypes.c_char_p)]


class _DeviceList(ctypes.Structure):
    pass


_DeviceList._fields_ = [("next", ctypes.POINTER(_DeviceList)),
                        ("dev", ctypes.c_void_p)]


def _load_library(name):
    candidates = ["/opt/homebrew/lib/lib{}.dylib".format(name),
                  "/usr/local/lib/lib{}.dylib".format(name)]
    located = ctypes.util.find_library(name)
    if located:
        candidates.append(located)
    last_error = None
    for path in candidates:
        try:
            return ctypes.CDLL(path)
        except OSError as exc:
            last_error = exc
    raise CableError(-4, "Cannot load lib{}; install Homebrew libftdi "
                     "(brew install libftdi): {}".format(name, last_error))


def _bind(library, name, result, arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


def _libraries():
    ftdi = _load_library("ftdi1")
    usb = _load_library("usb-1.0")
    pointer = ctypes.c_void_p
    integer = ctypes.c_int
    byte_pointer = ctypes.POINTER(ctypes.c_ubyte)
    list_pointer = ctypes.POINTER(ctypes.POINTER(_DeviceList))
    _bind(ftdi, "ftdi_get_library_version", _Version, [])
    if ftdi.ftdi_get_library_version().major != 1:
        raise CableError(-4, "Unsupported libftdi ABI; libftdi1 major version 1 is required")
    _bind(ftdi, "ftdi_new", pointer, [])
    _bind(ftdi, "ftdi_free", None, [pointer])
    _bind(ftdi, "ftdi_usb_find_all", integer,
          [pointer, list_pointer, integer, integer])
    _bind(ftdi, "ftdi_list_free", None, [list_pointer])
    _bind(ftdi, "ftdi_usb_get_strings", integer,
          [pointer, pointer, ctypes.c_char_p, integer, ctypes.c_char_p,
           integer, ctypes.c_char_p, integer])
    _bind(ftdi, "ftdi_usb_open_dev", integer, [pointer, pointer])
    for name in ("ftdi_usb_close", "ftdi_usb_reset", "ftdi_disable_bitbang",
                 "ftdi_usb_purge_buffers"):
        _bind(ftdi, name, integer, [pointer])
    _bind(ftdi, "ftdi_set_latency_timer", integer, [pointer, ctypes.c_ubyte])
    for name in ("ftdi_read_data", "ftdi_write_data"):
        _bind(ftdi, name, integer, [pointer, byte_pointer, integer])
    _bind(ftdi, "ftdi_get_error_string", ctypes.c_char_p, [pointer])
    _bind(usb, "libusb_get_bus_number", ctypes.c_ubyte, [pointer])
    _bind(usb, "libusb_get_device_address", ctypes.c_ubyte, [pointer])
    return ftdi, usb


_PIDS = (0x6001, 0x6002, 0x6003)
_UNSUPPORTED_PIDS = (0x6010, 0x6810)


class CableDescriptor(namedtuple("CableDescriptorBase", "pid bus address description serial")):
    """Stable value descriptor, never a borrowed libusb device pointer."""
    __slots__ = ()

    @property
    def identity(self):
        return self.pid, self.bus, self.address

    @property
    def cable_name(self):
        return "USB-Blaster [09fb:{:04x} {}usb={:03d}:{:03d}]".format(
            self.pid, "serial={} ".format(self.serial) if self.serial else "",
            self.bus, self.address)


def _enumerate_devices(ftdi, usb, context, lists):
    candidates = []
    for pid in _PIDS + _UNSUPPORTED_PIDS:
        devices = ctypes.POINTER(_DeviceList)()
        lists.append(devices)
        status = ftdi.ftdi_usb_find_all(context, ctypes.byref(devices), 0x09fb, pid)
        if status < 0:
            raise CableError(-4, "Cannot enumerate USB-Blaster cables")
        node = devices
        while node:
            dev = node.contents.dev
            manufacturer = ctypes.create_string_buffer(256)
            description = ctypes.create_string_buffer(256)
            serial = ctypes.create_string_buffer(256)
            result = ftdi.ftdi_usb_get_strings(
                context, dev, manufacturer, 256, description, 256, serial, 256)
            if result < 0:
                description.value = serial.value = b""
            descriptor = CableDescriptor(
                pid, usb.libusb_get_bus_number(dev), usb.libusb_get_device_address(dev),
                description.value.decode("utf-8", "replace"),
                serial.value.decode("utf-8", "replace"))
            candidates.append((descriptor, dev))
            node = node.contents.next
    return candidates


def enumerate_cables():
    """Enumerate descriptors without claiming/resetting/opening a transport.

    libftdi may transiently open an unclaimed libusb handle to read strings;
    no ftdi_usb_open_dev, interface claim, configuration, or reset is performed.
    Strings can be unavailable for an already claimed cable; physical
    PID/bus/address identity remains available in that case.
    """
    ftdi, usb = _libraries()
    context = ftdi.ftdi_new()
    if not context:
        raise CableError(-4, "libftdi could not allocate a USB context")
    lists = []
    try:
        return [descriptor for descriptor, dev in
                _enumerate_devices(ftdi, usb, context, lists)]
    finally:
        try:
            for devices in lists:
                if devices:
                    ftdi.ftdi_list_free(ctypes.byref(devices))
        finally:
            ftdi.ftdi_free(context)


def resolve_cable(cable_name, descriptors, cached=()):
    """Resolve only current physical devices, supplementing missing metadata.

    Cached strings are used only for exact physical identity. A changed known
    serial is a different device and must never inherit the old metadata.
    """
    if isinstance(cable_name, bytes):
        cable_name = cable_name.decode("utf-8")
    if cable_name is not None and not isinstance(cable_name, str):
        raise TypeError("cable_name must be text, UTF-8 bytes, or None")
    old = {item.identity: item for item in cached}
    candidates = []
    current_names = {}
    for item in descriptors:
        current_names[item.identity] = item.cable_name
        previous = old.get(item.identity)
        if previous is not None:
            if item.serial and previous.serial and item.serial != previous.serial:
                raise CableError(-4, "USB-Blaster identity changed at {}".format(item.identity))
            item = item._replace(description=item.description or previous.description,
                                 serial=item.serial or previous.serial)
        candidates.append(item)
    if cable_name is None:
        matches = [item for item in candidates if item.pid in _PIDS]
    else:
        matches = [item for item in candidates if item.cable_name == cable_name
                   or current_names[item.identity] == cable_name]
        if not matches:
            matches = [item for item in candidates if item.description and
                       item.description == cable_name]
    if not matches:
        raise CableError(-3, "No matching USB-Blaster I (09fb:6001/6002/6003) cable")
    if len(matches) != 1:
        raise CableError(-2, "Ambiguous USB-Blaster cable; use a canonical name: "
                         + ", ".join(item.cable_name for item in matches))
    if matches[0].pid not in _PIDS:
        raise CableError(-3, "USB-Blaster II is unsupported; only USB-Blaster I is supported")
    return matches[0]


class UsbBlaster:
    """Exclusive, exact-I/O connection to one original USB-Blaster.

    Names are ``USB-Blaster [09fb:PPPP serial=SERIAL usb=BBB:AAA]``;
    serial is omitted when unavailable. A unique USB product description is
    also accepted. A missing name selects a cable only when exactly one
    supported cable exists. Names may be UTF-8 bytes or text.
    """

    _TIMEOUT = 2.0
    _PIDS = _PIDS
    _UNSUPPORTED_PIDS = _UNSUPPORTED_PIDS  # USB-Blaster II, never opened.

    def __init__(self, cable_name=None, *, _resolved=None):
        if isinstance(cable_name, bytes):
            cable_name = cable_name.decode("utf-8")
        if cable_name is not None and not isinstance(cable_name, str):
            raise TypeError("cable_name must be text, UTF-8 bytes, or None")
        self.cable_name = ""
        self._ctx = None
        self._opened = False
        self._lock_fd = None
        self._mutex = threading.RLock()
        self._ftdi, self._usb = _libraries()
        lists = []
        try:
            self._ctx = self._ftdi.ftdi_new()
            if not self._ctx:
                raise CableError(-4, "libftdi could not allocate a USB context")
            self._prefix = ctypes.cast(self._ctx, ctypes.POINTER(_ContextPrefix)).contents
            self._prefix.usb_read_timeout = 100
            self._prefix.usb_write_timeout = 100
            candidates = _enumerate_devices(self._ftdi, self._usb, self._ctx, lists)
            descriptors = [item for item, dev in candidates]
            if _resolved is None:
                selected = resolve_cable(cable_name, descriptors)
            else:
                # Re-enumerate, never reuse a borrowed pointer or substitute a
                # different physical cable after selection/open races.
                present = [item for item in descriptors if item.identity == _resolved.identity]
                if len(present) != 1:
                    raise CableError(-4, "Selected USB-Blaster disappeared before open")
                selected = resolve_cable(None, present, [_resolved])
            device = next(dev for item, dev in candidates if item.identity == selected.identity)
            self.descriptor = selected
            self.cable_name = selected.cable_name
            try:
                self._acquire_lock(selected.pid, selected.bus, selected.address)
            except CableError:
                raise
            except OSError as exc:
                raise CableError(-6, "Cannot lock USB-Blaster cable: {}".format(exc)) from exc
            self._check(self._ftdi.ftdi_usb_open_dev(self._ctx, device), "open cable")
            self._opened = True
            for operation, args in (("ftdi_usb_reset", ()),
                                    ("ftdi_set_latency_timer", (2,)),
                                    ("ftdi_disable_bitbang", ()),
                                    ("ftdi_usb_purge_buffers", ())):
                self._check(getattr(self._ftdi, operation)(self._ctx, *args), operation)
        except BaseException:
            # Device references must be released before destroying usb_ctx.
            try:
                for devices in lists:
                    if devices:
                        self._ftdi.ftdi_list_free(ctypes.byref(devices))
            finally:
                lists = []
                self.close()
            raise
        finally:
            for devices in lists:
                if devices:
                    self._ftdi.ftdi_list_free(ctypes.byref(devices))

    def _acquire_lock(self, pid, bus, address):
        # Never unlink a lock file: a waiter may already hold the old inode.
        key = "09fb:{:04x}:{:03d}:{:03d}".format(pid, bus, address)
        digest = hashlib.sha256(key.encode("ascii")).hexdigest()
        directory = os.path.join(tempfile.gettempdir(), "intel-jtag-uart-{}".format(os.getuid()))
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CableError(-6, "Unsafe USB-Blaster lock directory: " + directory)
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
        self._lock_fd = os.open(os.path.join(directory, digest + ".lock"), flags, 0o600)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise CableError(-6, "USB-Blaster cable is already in use: " + self.cable_name)
            raise

    def _check(self, result, operation):
        if result >= 0:
            return result
        message = self._ftdi.ftdi_get_error_string(self._ctx)
        message = message.decode("utf-8", "replace") if message else "unknown USB error"
        busy = any(word in message.lower() for word in ("busy", "claim", "in use", "access", "permission"))
        raise CableError(-6 if busy else -4, "Cannot {}: {}".format(operation, message))

    def exchange(self, commands, read_count):
        """Write every command byte and read exactly read_count payload bytes.

        libftdi strips FTDI modem status bytes. Each operation has a bounded
        wall-clock deadline; any incomplete exchange closes the connection so
        stale command or response bytes cannot contaminate a later exchange.
        """
        if not isinstance(commands, bytes):
            raise TypeError("commands must be bytes")
        if not isinstance(read_count, int) or isinstance(read_count, bool) or read_count < 0:
            raise ValueError("read_count must be a nonnegative integer")
        with self._mutex:
            if not self._opened:
                raise CableError(-4, "USB-Blaster connection is closed or disconnected")
            deadline = time.monotonic() + self._TIMEOUT
            try:
                self._transfer(commands, len(commands), False, deadline)
                return self._transfer(None, read_count, True, deadline)
            except BaseException:
                self.close()
                raise

    def _transfer(self, data, count, reading, deadline):
        output = bytearray()
        offset = 0
        while offset < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CableError(-4, "USB-Blaster {} timed out after {}/{} bytes".format(
                    "read" if reading else "write", offset, count))
            timeout = max(1, min(100, int(math.ceil(remaining * 1000))))
            self._prefix.usb_read_timeout = timeout
            self._prefix.usb_write_timeout = timeout
            # ftdi_read_data may perform multiple bulk reads to fill a
            # request. Ask for one payload byte so a trickling device cannot
            # reset the native timeout repeatedly inside a single C call.
            # Its internal read-ahead buffer still amortizes USB transfers.
            size = 1 if reading else min(count - offset, 4096)
            buffer = (ctypes.c_ubyte * size)()
            if not reading:
                buffer[:] = data[offset:offset + size]
            function = self._ftdi.ftdi_read_data if reading else self._ftdi.ftdi_write_data
            transferred = self._check(function(self._ctx, buffer, size),
                                      "read cable" if reading else "write cable")
            if transferred > size:
                raise CableError(-4, "libftdi returned an invalid transfer length")
            if reading:
                output.extend(bytes(buffer[:transferred]))
            offset += transferred
            if transferred == 0:
                time.sleep(min(0.001, max(0, deadline - time.monotonic())))
        return bytes(output)

    def close(self):
        """Release the native claim and process lock, including after errors."""
        with self._mutex:
            context, opened = self._ctx, self._opened
            self._ctx = None
            self._opened = False
            try:
                if context:
                    try:
                        if opened:
                            self._ftdi.ftdi_usb_close(context)
                    finally:
                        self._ftdi.ftdi_free(context)
            finally:
                if self._lock_fd is not None:
                    descriptor, self._lock_fd = self._lock_fd, None
                    os.close(descriptor)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def __del__(self):
        if getattr(self, "_ctx", None) or getattr(self, "_lock_fd", None) is not None:
            try:
                self.close()
            except Exception:
                pass
