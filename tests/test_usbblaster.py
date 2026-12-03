import ctypes
import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch


PATH = Path(__file__).resolve().parents[1] / "src" / "intel_jtag_uart" / "_usbblaster.py"
spec = importlib.util.spec_from_file_location("usbblaster_under_test", str(PATH))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class FakeFtdi:
    def __init__(self, devices=None):
        # Handle, product, description, serial, bus, address.
        self.devices = devices if devices is not None else [
            (11, 0x6001, b"USB-Blaster", b"FIRST", 1, 2)]
        self.prefix = module._ContextPrefix()
        self.nodes = []
        self.events = []
        self.writes = bytearray()
        self.write_plan = []
        self.read_plan = []
        self.error = b"device disconnected"
        self.fail_operation = None
        self.open_result = 0
        self.ftdi_new = MagicMock(return_value=ctypes.addressof(self.prefix))
        self.ftdi_free = MagicMock(side_effect=lambda ctx: self.events.append("free"))
        self.ftdi_usb_close = MagicMock(side_effect=self.close)
        self.ftdi_get_error_string = MagicMock(side_effect=lambda ctx: self.error)
        self.ftdi_usb_open_dev = MagicMock(side_effect=self.open)
        for operation in ("ftdi_usb_reset", "ftdi_set_latency_timer",
                          "ftdi_disable_bitbang", "ftdi_usb_purge_buffers"):
            setattr(self, operation, MagicMock(side_effect=self.configure(operation)))

    def configure(self, name):
        def operation(*args):
            self.events.append(name)
            return -1 if self.fail_operation == name else 0
        return operation

    def open(self, ctx, device):
        self.events.append(("open", device))
        if self.open_result == 0:
            self.prefix.usb_dev = device
        return self.open_result

    def close(self, ctx):
        self.events.append("close")
        self.prefix.usb_dev = None
        return 0

    def ftdi_usb_find_all(self, ctx, output, vid, pid):
        matches = [item for item in self.devices if item[1] == pid]
        nodes = [module._DeviceList() for item in matches]
        for index, item in enumerate(matches):
            nodes[index].dev = item[0]
            if index + 1 < len(nodes):
                nodes[index].next = ctypes.pointer(nodes[index + 1])
        self.nodes.extend(nodes)
        pointer = ctypes.cast(output, ctypes.POINTER(ctypes.POINTER(module._DeviceList)))
        pointer[0] = ctypes.pointer(nodes[0]) if nodes else ctypes.POINTER(module._DeviceList)()
        return len(nodes)

    def ftdi_list_free(self, output):
        self.events.append("list_free")

    def ftdi_usb_get_strings(self, ctx, dev, manufacturer, ml, description, dl, serial, sl):
        device = next(item for item in self.devices if item[0] == dev)
        manufacturer.value = b"Intel"
        description.value = device[2]
        serial.value = device[3]
        return 0

    def libusb_get_bus_number(self, dev):
        return next(item[4] for item in self.devices if item[0] == dev)

    def libusb_get_device_address(self, dev):
        return next(item[5] for item in self.devices if item[0] == dev)

    def ftdi_write_data(self, ctx, buffer, size):
        count = min(size, self.write_plan.pop(0)) if self.write_plan else size
        if count > 0:
            self.writes.extend(bytes(buffer[:count]))
        return count

    def ftdi_read_data(self, ctx, buffer, size):
        item = self.read_plan.pop(0) if self.read_plan else 0
        if isinstance(item, int):
            return item
        part = item[:size]
        if len(item) > size:
            self.read_plan.insert(0, item[size:])
        buffer[:len(part)] = part
        return len(part)


class UsbBlasterTests(unittest.TestCase):
    def connect(self, fake=None, name=None, lock=False):
        fake = fake or FakeFtdi()
        with patch.object(module, "_libraries", return_value=(fake, fake)):
            if lock:
                cable = module.UsbBlaster(name)
            else:
                with patch.object(module.UsbBlaster, "_acquire_lock"):
                    cable = module.UsbBlaster(name)
        self.addCleanup(cable.close)
        return cable, fake

    def test_import_does_not_load_libraries_or_open_usb(self):
        with patch("ctypes.CDLL") as load:
            imported = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(imported)
        load.assert_not_called()

    def test_unknown_abi_is_rejected_before_context_access(self):
        ftdi = MagicMock()
        ftdi.ftdi_get_library_version.return_value = SimpleNamespace(major=2)
        with patch.object(module, "_load_library", side_effect=[ftdi, MagicMock()]):
            with self.assertRaisesRegex(module.CableError, "ABI"):
                module._libraries()
        ftdi.ftdi_new.assert_not_called()

    def test_partial_io_and_zero_progress_are_retried_exactly(self):
        cable, fake = self.connect()
        fake.write_plan = [1, 0, 2]
        fake.read_plan = [b"a", 0, b"bc", b"de"]
        self.assertEqual(cable.exchange(b"hello", 5), b"abcde")
        self.assertEqual(fake.writes, b"hello")
        self.assertGreater(fake.prefix.usb_read_timeout, 0)
        self.assertLessEqual(fake.prefix.usb_write_timeout, 100)

    def test_empty_exchange_does_not_transfer(self):
        cable, fake = self.connect()
        self.assertEqual(cable.exchange(b"", 0), b"")
        self.assertEqual(fake.writes, b"")

    def test_read_timeout_closes_and_preserves_partial_count(self):
        cable, fake = self.connect()
        fake.read_plan = [b"x", 0]
        with patch.object(module.time, "monotonic", side_effect=[0, 0, 0.1, 0.2, 3]):
            with patch.object(module.time, "sleep"):
                with self.assertRaisesRegex(module.CableError, "1/2") as error:
                    cable.exchange(b"", 2)
        self.assertEqual(error.exception.code, -4)
        fake.ftdi_usb_close.assert_called_once()
        with self.assertRaises(module.CableError):
            cable.exchange(b"", 0)
        cable.close()
        fake.ftdi_free.assert_called_once()

    def test_write_timeout_cannot_reuse_partial_command_stream(self):
        cable, fake = self.connect()
        fake.write_plan = [1]
        with patch.object(module.time, "monotonic", side_effect=[0, 0, 3]):
            with self.assertRaisesRegex(module.CableError, "write timed out after 1/2"):
                cable.exchange(b"ab", 0)
        self.assertEqual(fake.writes, b"a")
        self.assertFalse(cable._opened)

    def test_negative_read_means_detached_and_releases_resources(self):
        cable, fake = self.connect()
        fake.read_plan = [-1]
        with self.assertRaises(module.CableError) as error:
            cable.exchange(b"", 1)
        self.assertEqual(error.exception.code, -4)
        fake.ftdi_usb_close.assert_called_once()
        fake.ftdi_free.assert_called_once()

    def test_native_open_claim_failure_is_in_use(self):
        fake = FakeFtdi()
        fake.open_result = -5
        fake.error = b"unable to claim usb device"
        with patch.object(module, "_libraries", return_value=(fake, fake)):
            with patch.object(module.UsbBlaster, "_acquire_lock"):
                with self.assertRaises(module.CableError) as error:
                    module.UsbBlaster()
        self.assertEqual(error.exception.code, -6)
        fake.ftdi_free.assert_called_once()
        self.assertIn("list_free", fake.events)

    def test_enumeration_failure_frees_lists_before_context(self):
        fake = FakeFtdi()
        original = fake.ftdi_usb_find_all

        def enumerate_devices(ctx, output, vid, pid):
            count = original(ctx, output, vid, pid)
            return -1 if pid == 0x6002 else count

        fake.ftdi_usb_find_all = enumerate_devices
        with patch.object(module, "_libraries", return_value=(fake, fake)):
            with self.assertRaises(module.CableError) as error:
                module.UsbBlaster()
        self.assertEqual(error.exception.code, -4)
        self.assertLess(fake.events.index("list_free"), fake.events.index("free"))
        fake.ftdi_usb_open_dev.assert_not_called()
        fake.ftdi_free.assert_called_once()

    def test_null_context_allocation_does_not_free_null(self):
        fake = FakeFtdi()
        fake.ftdi_new.return_value = None
        with patch.object(module, "_libraries", return_value=(fake, fake)):
            with self.assertRaisesRegex(module.CableError, "allocate"):
                module.UsbBlaster()
        fake.ftdi_free.assert_not_called()

    def test_configuration_failure_closes_before_freeing(self):
        for operation in ("ftdi_usb_reset", "ftdi_set_latency_timer",
                          "ftdi_disable_bitbang", "ftdi_usb_purge_buffers"):
            with self.subTest(operation=operation):
                fake = FakeFtdi()
                fake.fail_operation = operation
                with patch.object(module, "_libraries", return_value=(fake, fake)):
                    with patch.object(module.UsbBlaster, "_acquire_lock"):
                        with self.assertRaises(module.CableError):
                            module.UsbBlaster()
                self.assertLess(fake.events.index("close"), fake.events.index("free"))
                fake.ftdi_usb_close.assert_called_once()
                fake.ftdi_free.assert_called_once()

    def test_list_is_alive_until_after_open(self):
        cable, fake = self.connect()
        self.assertLess(fake.events.index(("open", 11)), fake.events.index("list_free"))
        fake.ftdi_set_latency_timer.assert_called_once_with(cable._ctx, 2)
        cable.close()
        cable.close()
        fake.ftdi_usb_close.assert_called_once()
        fake.ftdi_free.assert_called_once()

    def test_ambiguity_never_opens_first_cable(self):
        fake = FakeFtdi([(11, 0x6001, b"USB-Blaster", b"A", 1, 2),
                         (12, 0x6001, b"USB-Blaster", b"B", 1, 3)])
        for name in (None, "USB-Blaster", b"USB-Blaster"):
            with self.subTest(name=name):
                with patch.object(module, "_libraries", return_value=(fake, fake)):
                    with self.assertRaises(module.CableError) as error:
                        module.UsbBlaster(name)
                self.assertEqual(error.exception.code, -2)
        fake.ftdi_usb_open_dev.assert_not_called()

    def test_exact_canonical_selection_and_utf8_description(self):
        fake = FakeFtdi([(11, 0x6001, b"USB-Blaster", b"A", 1, 2),
                         (12, 0x6002, "Bláster".encode("utf-8"), b"B", 1, 3)])
        canonical = "USB-Blaster [09fb:6002 serial=B usb=001:003]"
        cable, fake = self.connect(fake, canonical.encode("utf-8"))
        self.assertEqual(cable.cable_name, canonical)
        self.assertIn(("open", 12), fake.events)
        cable.close()
        cable, fake = self.connect(fake, "Bláster".encode("utf-8"))
        self.assertEqual(cable.cable_name, canonical)

    def test_missing_serial_uses_bus_and_address(self):
        cable, fake = self.connect(FakeFtdi([(11, 0x6003, b"USB-Blaster", b"", 2, 5)]))
        self.assertEqual(cable.cable_name, "USB-Blaster [09fb:6003 usb=002:005]")

    def test_unavailable_strings_still_allow_canonical_bus_selection(self):
        fake = FakeFtdi()
        fake.ftdi_usb_get_strings = MagicMock(return_value=-1)
        canonical = "USB-Blaster [09fb:6001 usb=001:002]"
        cable, fake = self.connect(fake, canonical)
        self.assertEqual(cable.cable_name, canonical)
        self.assertIn(("open", 11), fake.events)

    def test_no_match_and_unsupported_ii_do_not_open(self):
        for devices, name in (([], None), (FakeFtdi().devices, "absent"),
                              ([(11, 0x6010, b"USB-Blaster II", b"II", 1, 2)], None),
                              ([(11, 0x6810, b"USB-Blaster II", b"II", 1, 2)], "USB-Blaster II")):
            with self.subTest(devices=devices, name=name):
                fake = FakeFtdi(devices)
                with patch.object(module, "_libraries", return_value=(fake, fake)):
                    with self.assertRaises(module.CableError) as error:
                        module.UsbBlaster(name)
                self.assertEqual(error.exception.code, -3)
                fake.ftdi_usb_open_dev.assert_not_called()

    def test_lock_excludes_other_owner_and_is_released_on_close(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(module.tempfile, "gettempdir", return_value=directory):
                cable, first = self.connect(lock=True)
                second = FakeFtdi()
                with patch.object(module, "_libraries", return_value=(second, second)):
                    with self.assertRaises(module.CableError) as error:
                        module.UsbBlaster()
                self.assertEqual(error.exception.code, -6)
                second.ftdi_usb_open_dev.assert_not_called()
                cable.close()
                replacement, fake = self.connect(lock=True)
                replacement.close()

    def test_lock_filesystem_failure_has_in_use_code_and_frees_context(self):
        fake = FakeFtdi()
        with patch.object(module, "_libraries", return_value=(fake, fake)):
            with patch.object(module.UsbBlaster, "_acquire_lock", side_effect=PermissionError("denied")):
                with self.assertRaises(module.CableError) as error:
                    module.UsbBlaster()
        self.assertEqual(error.exception.code, -6)
        fake.ftdi_usb_open_dev.assert_not_called()
        fake.ftdi_free.assert_called_once()

    def test_close_releases_lock_even_if_native_close_raises(self):
        cable, fake = self.connect()
        fake.ftdi_usb_close.side_effect = RuntimeError("close failed")
        with self.assertRaisesRegex(RuntimeError, "close failed"):
            cable.close()
        cable.close()
        fake.ftdi_usb_close.assert_called_once()
        fake.ftdi_free.assert_called_once()
        self.assertFalse(cable._opened)

    def test_enumeration_returns_stable_values_without_claiming_or_resetting(self):
        fake = FakeFtdi()
        with patch.object(module, "_libraries", return_value=(fake, fake)):
            descriptors = module.enumerate_cables()
        self.assertEqual(len(descriptors), 1)
        descriptor = descriptors[0]
        self.assertEqual(descriptor.identity, (0x6001, 1, 2))
        self.assertEqual(descriptor.serial, "FIRST")
        self.assertEqual(descriptor.description, "USB-Blaster")
        self.assertEqual(descriptor.cable_name,
                         "USB-Blaster [09fb:6001 serial=FIRST usb=001:002]")
        fake.ftdi_usb_open_dev.assert_not_called()
        fake.ftdi_usb_reset.assert_not_called()
        fake.ftdi_usb_close.assert_not_called()
        fake.ftdi_free.assert_called_once()
        self.assertLess(fake.events.index("list_free"), fake.events.index("free"))

    def test_enumeration_failure_still_frees_context(self):
        fake = FakeFtdi()
        fake.ftdi_usb_find_all = MagicMock(return_value=-1)
        with patch.object(module, "_libraries", return_value=(fake, fake)):
            with self.assertRaises(module.CableError):
                module.enumerate_cables()
        fake.ftdi_usb_open_dev.assert_not_called()
        fake.ftdi_free.assert_called_once()

    def test_resolver_merges_metadata_only_for_current_exact_identity(self):
        cached = module.CableDescriptor(0x6001, 1, 2, "USB-Blaster", "FIRST")
        unavailable = cached._replace(description="", serial="")
        self.assertEqual(module.resolve_cable(cached.cable_name, [unavailable], [cached]), cached)
        self.assertEqual(module.resolve_cable("USB-Blaster", [unavailable], [cached]), cached)
        self.assertEqual(module.resolve_cable(unavailable.cable_name, [unavailable], [cached]), cached)
        for changed in (unavailable._replace(address=3),
                        unavailable._replace(bus=2),
                        unavailable._replace(pid=0x6002)):
            with self.subTest(identity=changed.identity):
                with self.assertRaises(module.CableError) as error:
                    module.resolve_cable(cached.cable_name, [changed], [cached])
                self.assertEqual(error.exception.code, -3)
        with self.assertRaises(module.CableError) as error:
            module.resolve_cable(None, [cached._replace(serial="NEW")], [cached])
        self.assertEqual(error.exception.code, -4)
        # Cached cables that no longer enumerate cannot satisfy any selector.
        with self.assertRaises(module.CableError) as error:
            module.resolve_cable(cached.cable_name, [], [cached])
        self.assertEqual(error.exception.code, -3)

    def test_resolver_does_not_hide_ambiguity_using_cached_metadata(self):
        first = module.CableDescriptor(0x6001, 1, 2, "USB-Blaster", "FIRST")
        second = first._replace(address=3, serial="SECOND")
        for selector in (None, "USB-Blaster"):
            with self.subTest(selector=selector):
                with self.assertRaises(module.CableError) as error:
                    module.resolve_cable(selector, [first._replace(serial=""), second], [first])
                self.assertEqual(error.exception.code, -2)
        self.assertEqual(module.resolve_cable(first.cable_name, [first, second], [first]), first)

    def test_private_resolved_descriptor_revalidates_identity_and_serial(self):
        descriptor = module.CableDescriptor(0x6001, 1, 2, "USB-Blaster", "FIRST")
        for changed in (descriptor._replace(address=3), descriptor._replace(serial="OTHER")):
            with self.subTest(changed=changed):
                fake = FakeFtdi([(11, changed.pid, changed.description.encode("utf-8"),
                                  changed.serial.encode("utf-8"), changed.bus, changed.address)])
                with patch.object(module, "_libraries", return_value=(fake, fake)):
                    with patch.object(module.UsbBlaster, "_acquire_lock"):
                        with self.assertRaises(module.CableError) as error:
                            module.UsbBlaster(_resolved=descriptor)
                self.assertEqual(error.exception.code, -4)
                fake.ftdi_usb_open_dev.assert_not_called()
                fake.ftdi_free.assert_called_once()

    def test_private_resolved_descriptor_can_open_without_claimed_strings(self):
        descriptor = module.CableDescriptor(0x6001, 1, 2, "USB-Blaster", "FIRST")
        fake = FakeFtdi()
        fake.ftdi_usb_get_strings = MagicMock(return_value=-1)
        with patch.object(module, "_libraries", return_value=(fake, fake)):
            with patch.object(module.UsbBlaster, "_acquire_lock"):
                cable = module.UsbBlaster(descriptor.cable_name, _resolved=descriptor)
        self.addCleanup(cable.close)
        self.assertEqual(cable.descriptor, descriptor)
        self.assertEqual(cable.cable_name, descriptor.cable_name)
        self.assertIn(("open", 11), fake.events)

    def test_argument_errors_do_not_close_live_connection(self):
        cable, fake = self.connect()
        for commands, count, error in ((bytearray(b"a"), 0, TypeError),
                                       (b"", -1, ValueError), (b"", True, ValueError)):
            with self.assertRaises(error):
                cable.exchange(commands, count)
        self.assertTrue(cable._opened)
        fake.ftdi_usb_close.assert_not_called()


if __name__ == "__main__":
    unittest.main()
