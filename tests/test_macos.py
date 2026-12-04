"""Hardware-free contracts for the macOS Atlantic facade and worker."""

import importlib.util
from pathlib import Path
import runpy
import sys
import threading
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "src" / "intel_jtag_uart"
PACKAGE = "_test_macos_uart"
CAPACITY = 16 * 1024


class CodedError(OSError):
    def __init__(self, code, message="fake failure"):
        self.code = code
        super().__init__(code, message)


class MacosTests(unittest.TestCase):
    def setUp(self):
        package = ModuleType(PACKAGE)
        package.__path__ = [str(SOURCE)]
        self.modules = patch.dict(sys.modules, {PACKAGE: package})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        spec = importlib.util.spec_from_file_location(PACKAGE + "._macos", SOURCE / "_macos.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.uart_class = self.module.intel_jtag_uart
        self.setup_gate = threading.Event()
        self.setup_gate.set()
        self.setup_entered = threading.Event()
        self.transports = []
        self.links = []
        usb_spec = importlib.util.spec_from_file_location(
            PACKAGE + "._descriptor_types", SOURCE / "_usbblaster.py")
        self.usb_types = importlib.util.module_from_spec(usb_spec)
        usb_spec.loader.exec_module(self.usb_types)
        self.descriptor = self.usb_types.CableDescriptor(0x6001, 1, 2, "fake", "FIRST")
        self.descriptors = [self.descriptor]
        self.enumerations = 0
        self.nodes = [SimpleNamespace(device_nr=2, instance_nr=3, address=1,
                                      vir_width=1, total_vir_width=1, version=1,
                                      idcode=0x020F30DD)]
        self.discovery_error = None
        self.setup_error = None
        self.exchange = lambda data, capacity: (len(data), b"")
        test = self

        class Transport:
            def __init__(self, cable_name=None, *, _resolved=None):
                if _resolved is None:
                    raise AssertionError("pool must pass an explicitly resolved descriptor")
                self.descriptor = _resolved
                self.cable_name = _resolved.cable_name
                self.requested_name = cable_name
                self.closed = False
                self.close_calls = 0
                test.transports.append(self)

            def exchange(self, data, read_count):
                if self.closed:
                    raise CodedError(-4, "transport closed")
                return b"\x00" * read_count

            def close(self):
                if not self.closed:
                    self.close_calls += 1
                    self.closed = True
                    test.setup_gate.set()

        class Chain:
            def __init__(self, transport):
                self.transport = transport
                self.devices = [test.nodes[0].idcode] if test.nodes else []
                self.resets = 0

            def reset(self):
                self.resets += 1
                self.transport.exchange(b"reset", 0)

        class Link:
            def __init__(self, chain, node):
                self.chain = chain
                self.node = node
                self.setup_done = False
                self.last_status = None
                self.calls = []
                test.links.append(self)

            def setup(self):
                test.setup_entered.set()
                while not test.setup_gate.wait(0.01):
                    # Model real setup's cancellation check between USB calls.
                    self.chain.transport.exchange(b"setup", 0)
                self.chain.transport.exchange(b"setup", 0)
                if test.setup_error is not None:
                    raise test.setup_error
                self.setup_done = True

            def exchange(self, data, read_capacity):
                self.calls.append((data, read_capacity))
                return test.exchange(data, read_capacity)

        def discover(chain, device_nr=-1, instance_nr=-1):
            self.selection = (device_nr, instance_nr)
            if self.discovery_error is not None:
                raise self.discovery_error
            return [node for node in self.nodes
                    if (device_nr == -1 or node.device_nr == device_nr)
                    and (instance_nr == -1 or node.instance_nr == instance_nr)]

        def enumerate_cables():
            self.enumerations += 1
            return list(self.descriptors)

        usb = ModuleType(PACKAGE + "._usbblaster")
        usb.UsbBlaster = Transport
        usb.enumerate_cables = enumerate_cables
        usb.resolve_cable = self.usb_types.resolve_cable
        jtag = ModuleType(PACKAGE + "._jtag")
        jtag.JtagChain = Chain
        atlantic = ModuleType(PACKAGE + "._atlantic")
        atlantic.AtlanticLink = Link
        atlantic.discover_nodes = discover
        for module in (usb, jtag, atlantic):
            sys.modules[module.__name__] = module
        self.environment = patch.dict("os.environ", {"INTEL_JTAG_UART_TIMEOUT": "1"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def connect(self, **kwargs):
        uart = self.uart_class(**kwargs)
        self.addCleanup(uart.close)
        return uart

    def wait_state(self, handle, predicate):
        with handle.condition:
            self.assertTrue(handle.condition.wait_for(predicate, timeout=2),
                            "worker state did not arrive")

    def test_constructor_starts_real_asynchronous_setup(self):
        self.setup_gate.clear()
        uart = self.connect(cable_name=b"fake", device_nr=2, instance_nr=3)
        self.assertTrue(self.setup_entered.wait(1))
        self.assertFalse(uart.is_setup_done())
        self.assertEqual(self.links[0].calls, [])
        self.assertEqual(self.selection, (2, 3))
        self.assertEqual(self.transports[0].requested_name, "fake")
        self.assertIsNone(uart.scan_thread())
        self.assertEqual(self.links[0].calls, [])
        self.setup_gate.set()
        self.assertEqual(uart.wait_open(), 0)
        self.assertTrue(uart.is_setup_done())
        self.assertEqual(uart.get_info(), [self.descriptor.cable_name, 2, 3])
        self.assertTrue(uart.cable_warning())

    def test_import_dispatch_never_loads_native_or_usb_on_darwin(self):
        sentinel = object()
        facade = ModuleType(PACKAGE + "._macos")
        facade.intel_jtag_uart = sentinel
        with patch.dict(sys.modules, {facade.__name__: facade}):
            with patch("platform.uname", return_value=SimpleNamespace(system="Darwin")):
                with patch("ctypes.CDLL", side_effect=AssertionError("native load")):
                    result = runpy.run_path(str(SOURCE / "__init__.py"),
                                            run_name=PACKAGE + ".__init__")
        self.assertIs(result["intel_jtag_uart"], sentinel)
        self.assertEqual(self.transports, [])

    def test_other_platforms_keep_native_dispatch(self):
        sentinel = object()
        native = ModuleType(PACKAGE + ".intel_jtag_uart")
        native.intel_jtag_uart = sentinel
        with patch.dict(sys.modules, {native.__name__: native}):
            for system in ("Linux", "Windows"):
                with self.subTest(system=system):
                    with patch("platform.uname", return_value=SimpleNamespace(system=system)):
                        result = runpy.run_path(str(SOURCE / "__init__.py"),
                                                run_name=PACKAGE + ".__init__")
                    self.assertIs(result["intel_jtag_uart"], sentinel)

    def test_importing_backend_does_not_import_usb_dependency(self):
        # setUp loaded the backend before installing the fake dependency modules.
        # Re-load with the import hook rejecting all optional implementation imports.
        import builtins
        original = builtins.__import__

        def guarded(name, *args, **kwargs):
            if name in ("_usbblaster", "_jtag", "_atlantic"):
                raise AssertionError("hardware dependency imported eagerly")
            return original(name, *args, **kwargs)

        spec = importlib.util.spec_from_file_location(PACKAGE + "._macos", SOURCE / "_macos.py")
        module = importlib.util.module_from_spec(spec)
        with patch("builtins.__import__", side_effect=guarded):
            spec.loader.exec_module(module)
        self.assertEqual(self.transports, [])

    def test_tx_buffer_short_zero_writes_and_binary_partial_progress(self):
        self.setup_gate.clear()
        uart = self.connect()
        payload = bytes(range(256)) * 65
        self.assertEqual(uart.write(payload, flush=False), CAPACITY)
        self.assertEqual(uart.write(b"extra", flush=False), 0)
        self.assertEqual(len(uart.handle.tx), CAPACITY)
        accepted_bytes = bytearray()
        attempts = [0]

        def partial(data, capacity):
            attempts[0] += 1
            count = 0 if attempts[0] == 1 else min(137, len(data))
            accepted_bytes.extend(data[:count])
            return count, b""

        self.exchange = partial
        self.setup_gate.set()
        uart.flush()
        self.assertEqual(bytes(accepted_bytes), payload[:CAPACITY])
        self.assertEqual(uart.handle.tx, b"")
        self.assertGreater(attempts[0], 2)

    def test_rx_binary_nonblocking_read_and_exact_free_capacity(self):
        self.setup_gate.clear()
        remaining = bytearray(bytes(range(256)) * 64)
        budgets = []

        def receive(data, capacity):
            budgets.append(capacity)
            count = min(4096, capacity, len(remaining))
            result = bytes(remaining[:count])
            del remaining[:count]
            return len(data), result

        self.exchange = receive
        uart = self.connect()
        self.assertEqual(uart.read(), b"")
        self.setup_gate.set()
        handle = uart.handle
        self.wait_state(handle, lambda: len(handle.rx) == CAPACITY)
        self.assertEqual(uart.bytes_available(), CAPACITY)
        self.assertEqual(budgets[:4], [CAPACITY, CAPACITY - 4096, 8192, 4096])
        self.assertEqual(uart.write(b"tx", flush=False), 2)
        uart.flush()
        self.assertIn((b"tx", 0), self.links[0].calls)
        self.assertEqual(uart.read(), bytes(range(256)) * 64)
        self.assertEqual(uart.read(), b"")

    def test_wire_io_does_not_hold_client_condition(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked(data, capacity):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test exchange gate timed out")
            return len(data), b""

        self.exchange = blocked
        uart = self.connect()
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(1))
        # These operations would deadlock behind wire I/O if it held the lock.
        self.assertEqual(uart.write(b"\x00\xff", flush=False), 2)
        self.assertEqual(uart.read(), b"")
        self.assertEqual(uart.bytes_available(), 0)
        release.set()
        uart.flush()

    def test_inflight_partial_acceptance_preserves_concurrent_append(self):
        self.setup_gate.clear()
        entered = threading.Event()
        release = threading.Event()
        accepted_bytes = bytearray()
        first = [True]

        def partial(data, capacity):
            if first[0]:
                first[0] = False
                entered.set()
                if not release.wait(2):
                    raise RuntimeError("test exchange gate timed out")
                count = 2
            else:
                count = len(data)
            accepted_bytes.extend(data[:count])
            return count, b""

        self.exchange = partial
        uart = self.connect()
        self.addCleanup(release.set)
        uart.write(b"abcd", False)
        self.setup_gate.set()
        self.assertTrue(entered.wait(1))
        self.assertEqual(uart.write(b"ef", False), 2)
        release.set()
        uart.flush()
        self.assertEqual(bytes(accepted_bytes), b"abcdef")
        self.assertEqual(uart.handle.accepted, 6)

    def test_flush_waits_for_actual_acceptance_not_just_queueing(self):
        self.setup_gate.clear()
        uart = self.connect()
        uart.write(b"queued", flush=False)
        completed = threading.Event()
        errors = []

        def flush():
            try:
                uart.flush()
            except Exception as error:
                errors.append(error)
            finally:
                completed.set()

        waiter = threading.Thread(target=flush)
        waiter.start()
        try:
            self.assertFalse(completed.wait(0.02))
            self.setup_gate.set()
            self.assertTrue(completed.wait(1))
        finally:
            self.setup_gate.set()
            waiter.join(2)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(uart.handle.accepted, 6)

    def test_disconnect_is_stored_and_breaks_io(self):
        def disconnect(data, capacity):
            raise CodedError(-4, "cable unplugged")

        self.exchange = disconnect
        uart = self.connect()
        handle = uart.handle
        self.wait_state(handle, lambda: handle.error is not None)
        self.assertEqual(uart.get_error_nr(), -4)
        self.assertEqual(uart.wait_open(), -1)
        for operation in (uart.read, uart.bytes_available, uart.flush,
                          lambda: uart.write(b"x", False)):
            with self.assertRaisesRegex(OSError, "Connection broken.*cable unplugged"):
                operation()
        uart.close()
        self.assertFalse(handle.worker.is_alive())
        self.assertTrue(self.transports[0].closed)

    def test_flush_timeout_marks_connection_broken(self):
        self.exchange = lambda data, capacity: (0, b"")
        with patch.dict("os.environ", {"INTEL_JTAG_UART_TIMEOUT": "0.03"}):
            uart = self.connect()
        uart.write(b"never accepted", False)
        with self.assertRaisesRegex(OSError, "flush timed out"):
            uart.flush()
        self.assertEqual(uart.get_error_nr(), -5)
        with self.assertRaisesRegex(OSError, "Connection broken"):
            uart.read()

    def test_setup_timeout_does_not_report_setup_complete_prematurely(self):
        self.setup_gate.clear()
        entered = threading.Event()
        release = threading.Event()
        transport_class = sys.modules[PACKAGE + "._usbblaster"].UsbBlaster
        original = transport_class.exchange

        def blocked(transport, data, read_count):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test setup wire gate timed out")
            return original(transport, data, read_count)

        with patch.object(transport_class, "exchange", blocked):
            with patch.dict("os.environ", {"INTEL_JTAG_UART_TIMEOUT": "0.03"}):
                uart = self.connect()
            self.addCleanup(release.set)
            self.assertTrue(entered.wait(1))
            self.assertEqual(uart.wait_open(), -1)
            self.assertFalse(uart.is_setup_done())
            handle = uart.handle
            release.set()
            uart.close()
        self.assertFalse(handle.worker.is_alive())
        self.assertTrue(self.transports[0].closed)

    def test_setup_failure_completes_with_error_and_releases_transport(self):
        self.setup_error = CodedError(-9, "unsupported Atlantic version")
        uart = self.connect()
        self.assertEqual(uart.wait_open(), -1)
        self.wait_state(uart.handle, lambda: uart.handle.setup_complete)
        self.assertTrue(uart.is_setup_done())
        self.assertEqual(uart.get_error_nr(), -9)
        self.assertTrue(self.transports[0].closed)
        self.assertEqual(self.links[0].calls, [])

    def test_discovery_selection_and_version_failures_release_transport(self):
        cases = [(0, None, -8), (2, None, -7),
                 (1, CodedError(-9, "bad version"), -9),
                 (1, CodedError(-9, "bad manufacturer"), -9),
                 (1, OSError("scan failed"), -5)]
        for count, error, code in cases:
            with self.subTest(code=code):
                node = SimpleNamespace(idcode=1, device_nr=0, instance_nr=0)
                self.nodes = [node] * count
                self.discovery_error = error
                with self.assertRaises(OSError) as raised:
                    self.uart_class()
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(self.uart_class.last_error, code)
                self.assertTrue(self.transports[-1].closed)
        self.assertEqual(self.links, [])

    def test_cable_failure_mapping(self):
        usb = sys.modules[PACKAGE + "._usbblaster"]
        for code in (-2, -3, -4, -6):
            with self.subTest(code=code):
                with patch.object(usb, "UsbBlaster", side_effect=CodedError(code)):
                    with self.assertRaises(OSError) as raised:
                        self.uart_class()
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(self.uart_class.last_error, code)

    def test_bad_link_results_are_not_silently_accepted(self):
        for result in ((-1, b""), (1, b""), (0, b"x" * (CAPACITY + 1))):
            with self.subTest(result_length=len(result[1])):
                self.exchange = lambda data, capacity, value=result: value
                uart = self.connect()
                handle = uart.handle
                self.wait_state(handle, lambda: handle.error is not None)
                self.assertEqual(uart.get_error_nr(), -5)
                uart.close()

    def test_close_cancels_setup_joins_once_and_guards_all_operations(self):
        self.setup_gate.clear()
        uart = self.connect()
        self.assertTrue(self.setup_entered.wait(1))
        handle = uart.handle
        original_close = handle.transport.close

        def close():
            self.assertIsNone(uart.handle)
            original_close()

        with patch.object(handle.transport, "close", side_effect=close):
            uart.close()
            uart.close()
        self.assertFalse(handle.worker.is_alive())
        self.assertEqual(self.transports[0].close_calls, 1)
        for operation in (uart.read, uart.flush, uart.bytes_available,
                          uart.get_info, uart.cable_warning, uart.is_setup_done,
                          uart.wait_open, uart.scan_thread,
                          lambda: uart.write(b"x", False)):
            with self.assertRaisesRegex(RuntimeError, "connection is closed"):
                operation()
        self.assertIsInstance(uart.get_error_nr(), int)
        self.assertIsInstance(uart.get_error_msg(), str)

    def test_concurrent_close_is_idempotent(self):
        uart = self.connect()
        handle = uart.handle
        errors = []

        def close():
            try:
                uart.close()
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=close) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertIsNone(uart.handle)
        self.assertFalse(handle.worker.is_alive())
        self.assertEqual(self.transports[0].close_calls, 1)

    def test_raw_shutdown_timeout_can_rejoin_the_same_worker(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked(data, capacity):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test shutdown gate timed out")
            return len(data), b""

        self.exchange = blocked
        # Raw open remains a factory, including on facades constructed via __new__.
        uart = self.uart_class.__new__(self.uart_class)
        uart.handle = None
        uart._handle_lock = threading.Lock()
        handle = uart.open(None, -1, -1, None)
        self.assertIsNotNone(handle)
        self.addCleanup(handle.shutdown)
        self.addCleanup(release.set)
        self.assertIsNone(uart.handle)
        uart.close()
        self.assertTrue(entered.wait(1))
        with patch.object(self.module, "_STOP_TIMEOUT", 0.02):
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "worker did not stop"):
                    handle.shutdown()
                self.assertTrue(handle.worker.is_alive())
                self.assertFalse(handle.transport.closed)
                self.assertIn(handle, handle.session.connections)
        release.set()
        handle.shutdown()
        handle.shutdown()
        self.assertFalse(handle.worker.is_alive())
        self.assertEqual(handle.session.connections, set())
        self.assertEqual(handle.session.nodes, set())
        self.assertEqual(handle.session.pending, 0)
        self.assertEqual(self.module._SESSIONS, {})
        self.assertEqual(handle.transport.close_calls, 1)

    def test_close_timeout_retains_cleanup_without_exposing_live_handle(self):
        node1, node2 = self.two_nodes()
        first = self.connect(instance_nr=node1.instance_nr)
        second = self.connect(instance_nr=node2.instance_nr)
        self.assertEqual(first.wait_open(), 0)
        self.assertEqual(second.wait_open(), 0)
        handle = first.handle
        session = handle.session
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def blocked(data, capacity):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test shutdown gate timed out")
            return len(data), b""

        with patch.object(handle.link, "exchange", side_effect=blocked):
            self.assertTrue(entered.wait(1))
            with patch.object(self.module, "_STOP_TIMEOUT", 0.02):
                with self.assertRaisesRegex(RuntimeError, "worker did not stop"):
                    first.close()
                self.assertIsNone(first.handle)
                self.assertIs(first._pending_close, handle)
                for operation in (first.read, first.flush, first.bytes_available,
                                  first.get_info, first.cable_warning, first.is_setup_done,
                                  first.wait_open, first.scan_thread,
                                  lambda: first.write(b"x", False)):
                    with self.assertRaisesRegex(RuntimeError, "connection is closed"):
                        operation()
                with self.assertRaisesRegex(RuntimeError, "worker did not stop"):
                    first.close()
                self.assertTrue(handle.worker.is_alive())
                self.assertEqual(session.connections, {handle, second.handle})
                self.assertEqual(len(session.nodes), 2)
                self.assertEqual(session.pending, 0)
                self.assertFalse(handle.transport.closed)
                self.assertEqual(handle.transport.close_calls, 0)
            release.set()
            first.close()
        self.assertFalse(handle.worker.is_alive())
        self.assertIsNone(first._pending_close)
        first.close()
        self.assertEqual(session.connections, {second.handle})
        self.assertEqual(session.nodes, {(node2.device_nr, node2.address)})
        self.assertEqual(second.write(b"sibling still live"), 18)
        second.close()
        self.assertEqual(session.connections, set())
        self.assertEqual(session.nodes, set())
        self.assertEqual(session.pending, 0)
        self.assertEqual(self.module._SESSIONS, {})
        self.assertEqual(handle.transport.close_calls, 1)

    def test_concurrent_close_retries_all_join_before_single_lease_release(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked(data, capacity):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test shutdown gate timed out")
            return len(data), b""

        self.exchange = blocked
        uart = self.connect()
        self.addCleanup(release.set)
        handle = uart.handle
        self.assertTrue(entered.wait(1))
        with patch.object(self.module, "_STOP_TIMEOUT", 0.02):
            with self.assertRaisesRegex(RuntimeError, "worker did not stop"):
                uart.close()
        joined = threading.Barrier(5)
        original_join = handle.worker.join
        errors = []
        completed = []

        def join(timeout):
            joined.wait(2)
            original_join(timeout)

        def close():
            try:
                uart.close()
                completed.append(True)
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=close) for _ in range(4)]
        with patch.object(handle.worker, "join", side_effect=join), \
                patch.object(handle.session, "release", wraps=handle.session.release) as relinquish:
            try:
                for thread in threads:
                    thread.start()
                joined.wait(2)
                self.assertEqual(completed, [])
                self.assertEqual(errors, [])
                self.assertTrue(handle.worker.is_alive())
                self.assertIsNone(uart.handle)
                self.assertIs(uart._pending_close, handle)
                self.assertEqual(handle.transport.close_calls, 0)
                self.assertIn(handle, handle.session.connections)
            finally:
                release.set()
                for thread in threads:
                    thread.join(2)
            relinquish.assert_called_once_with(handle)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(completed), 4)
        self.assertFalse(handle.worker.is_alive())
        self.assertIsNone(uart._pending_close)
        self.assertEqual(handle.session.connections, set())
        self.assertEqual(handle.session.nodes, set())
        self.assertEqual(handle.session.pending, 0)
        self.assertEqual(self.module._SESSIONS, {})
        self.assertEqual(handle.transport.close_calls, 1)
        uart.close()

    def test_raw_open_is_handle_factory_but_duplicate_node_is_busy(self):
        uart = self.connect()
        original = uart.handle
        self.assertEqual(uart.wait_open(), 0)
        self.assertIsNone(uart.open(None, -1, -1, b"ignored-client-name"))
        self.assertEqual(uart.get_error_nr(), -6)
        self.assertIs(uart.handle, original)
        self.assertEqual(uart.write(b"still live"), 10)
        self.assertFalse(original.transport.closed)
        self.assertEqual(len(self.transports), 1)
        uart.close()
        raw = uart.open("fake", -1, -1, None)
        self.assertIsNotNone(raw)
        self.addCleanup(raw.shutdown)
        self.assertIsNone(uart.handle)
        raw.shutdown()
        self.assertFalse(raw.worker.is_alive())

    def two_nodes(self):
        original = self.nodes[0]
        other = SimpleNamespace(**vars(original))
        other.instance_nr += 1
        other.address += 1
        self.nodes = [original, other]
        return original, other

    def test_distinct_nodes_share_one_usb_until_final_close(self):
        node1, node2 = self.two_nodes()
        first = self.connect(instance_nr=node1.instance_nr)
        second = self.connect(instance_nr=node2.instance_nr)
        self.assertEqual(first.wait_open(), 0)
        self.assertEqual(second.wait_open(), 0)
        self.assertIs(first.handle.session, second.handle.session)
        self.assertEqual(len(self.transports), 1)
        self.assertEqual(self.enumerations, 2)
        first_handle = first.handle
        first.close()
        self.assertFalse(first_handle.worker.is_alive())
        self.assertFalse(self.transports[0].closed)
        self.assertEqual(second.write(b"sibling"), 7)
        second.close()
        self.assertTrue(self.transports[0].closed)
        self.assertEqual(self.transports[0].close_calls, 1)
        self.assertEqual(self.module._SESSIONS, {})

    def test_duplicate_constructor_is_busy_without_breaking_sibling(self):
        first = self.connect()
        self.assertEqual(first.wait_open(), 0)
        with self.assertRaises(OSError) as error:
            self.uart_class()
        self.assertEqual(error.exception.code, -6)
        self.assertEqual(first.write(b"ok"), 2)
        self.assertEqual(len(self.transports), 1)

    def test_closing_inflight_node_resets_chain_without_closing_sibling(self):
        node1, node2 = self.two_nodes()
        first = self.connect(instance_nr=node1.instance_nr)
        second = self.connect(instance_nr=node2.instance_nr)
        self.assertEqual(first.wait_open(), 0)
        self.assertEqual(second.wait_open(), 0)
        handle = first.handle
        entered = threading.Event()

        def interrupted(data, capacity):
            handle.session.exchange(b"partial scan", 0)
            entered.set()
            with handle.condition:
                if not handle.condition.wait_for(lambda: handle.stopping, timeout=2):
                    raise RuntimeError("test close did not arrive")
            # Real multi-scan operations check cancellation at this boundary.
            handle.session.exchange(b"cancelled remainder", 0)
            raise AssertionError("cancelled scan continued")

        with patch.object(handle.link, "exchange", side_effect=interrupted):
            self.assertTrue(entered.wait(1))
            first.close()
        self.assertFalse(handle.worker.is_alive())
        self.assertFalse(self.transports[0].closed)
        self.wait_state(second.handle, lambda: handle.session.chain.resets > 0)
        self.assertEqual(second.write(b"after reset"), 11)

    def test_close_is_not_blocked_by_another_nodes_pending_discovery(self):
        node1, node2 = self.two_nodes()
        first = self.connect(instance_nr=node1.instance_nr)
        self.assertEqual(first.wait_open(), 0)
        entered = threading.Event()
        release = threading.Event()
        closed = threading.Event()
        result = []
        errors = []
        atlantic = sys.modules[PACKAGE + "._atlantic"]
        original = atlantic.discover_nodes

        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test discovery gate timed out")
            return original(*args, **kwargs)

        def open_second():
            try:
                result.append(self.uart_class(instance_nr=node2.instance_nr))
            except Exception as error:
                errors.append(error)

        def close_first():
            try:
                first.close()
            except Exception as error:
                errors.append(error)
            finally:
                closed.set()

        with patch.object(atlantic, "discover_nodes", side_effect=blocked):
            opener = threading.Thread(target=open_second)
            opener.start()
            self.addCleanup(release.set)
            self.assertTrue(entered.wait(1))
            closer = threading.Thread(target=close_first)
            closer.start()
            try:
                self.assertTrue(closed.wait(1))
                self.assertFalse(self.transports[0].closed)
            finally:
                release.set()
                opener.join(2)
                closer.join(2)
        self.assertFalse(opener.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(result), 1)
        self.addCleanup(result[0].close)
        self.assertEqual(result[0].write(b"still live"), 10)

    def test_worker_start_failure_releases_node_and_transport(self):
        with patch.object(self.module._Connection, "start", side_effect=RuntimeError("cannot start")):
            with self.assertRaises(OSError) as error:
                self.uart_class()
        self.assertEqual(error.exception.code, -5)
        self.assertTrue(self.transports[0].closed)
        self.assertEqual(self.module._SESSIONS, {})
        replacement = self.connect()
        self.assertEqual(replacement.wait_open(), 0)

    def test_constructor_reports_own_failure_after_global_error_overwrite(self):
        original = self.uart_class._record_error

        def overwrite(error):
            original(error)
            original(CodedError(-4, "unrelated sibling disconnect"))

        self.discovery_error = CodedError(-9, "own version error")
        with patch.object(self.uart_class, "_record_error", side_effect=overwrite):
            with self.assertRaises(OSError) as raised:
                self.uart_class()
        self.assertEqual(raised.exception.code, -9)
        self.assertIs(raised.exception.__cause__, self.discovery_error)
        self.assertEqual(self.uart_class.last_error, -4)
        self.assertTrue(self.transports[0].closed)

    def test_active_pool_does_not_bypass_current_cable_ambiguity(self):
        first = self.connect()
        self.assertEqual(first.wait_open(), 0)
        self.descriptors.append(self.descriptor._replace(address=3, serial="SECOND"))
        with self.assertRaises(OSError) as error:
            self.uart_class()
        self.assertEqual(error.exception.code, -2)
        self.assertEqual(len(self.transports), 1)
        self.assertEqual(first.write(b"ok"), 2)

    def test_busy_other_cable_never_reuses_an_arbitrary_live_session(self):
        first = self.connect()
        self.assertEqual(first.wait_open(), 0)
        other = self.descriptor._replace(address=3, serial="SECOND")
        self.descriptors.append(other)
        usb = sys.modules[PACKAGE + "._usbblaster"]
        with patch.object(usb, "UsbBlaster", side_effect=CodedError(-6, "other process owns cable")):
            self.assertIsNone(first.open(other.cable_name, -1, -1, None))
        self.assertEqual(first.get_error_nr(), -6)
        self.assertEqual(len(self.transports), 1)
        self.assertEqual(first.write(b"ok"), 2)
        self.assertEqual(len(self.module._SESSIONS), 1)

    def test_claimed_cable_metadata_merge_requires_exact_identity(self):
        node1, node2 = self.two_nodes()
        first = self.connect(instance_nr=node1.instance_nr)
        self.assertEqual(first.wait_open(), 0)
        self.descriptors = [self.descriptor._replace(description="", serial="")]
        second = self.connect(cable_name=self.descriptor.cable_name,
                              instance_nr=node2.instance_nr)
        self.assertEqual(second.wait_open(), 0)
        self.assertEqual(len(self.transports), 1)
        second.close()
        self.descriptors = [self.descriptor._replace(address=9, description="", serial="")]
        with self.assertRaises(OSError) as error:
            self.uart_class(cable_name=self.descriptor.cable_name)
        self.assertEqual(error.exception.code, -3)
        self.descriptors = [self.descriptor._replace(serial="REPLACEMENT")]
        with self.assertRaises(OSError) as error:
            self.uart_class(cable_name=self.descriptor.cable_name)
        self.assertEqual(error.exception.code, -4)
        self.assertEqual(len(self.transports), 1)

    def test_discovery_failure_on_shared_cable_does_not_close_sibling(self):
        first = self.connect()
        self.assertEqual(first.wait_open(), 0)
        with self.assertRaises(OSError) as error:
            self.uart_class(instance_nr=99)
        self.assertEqual(error.exception.code, -8)
        self.assertEqual(first.write(b"ok"), 2)
        self.assertFalse(self.transports[0].closed)

    def test_broken_usb_wakes_all_node_workers_and_releases_session(self):
        node1, node2 = self.two_nodes()
        first = self.connect(instance_nr=node1.instance_nr)
        second = self.connect(instance_nr=node2.instance_nr)
        self.assertEqual(first.wait_open(), 0)
        self.assertEqual(second.wait_open(), 0)
        handles = [first.handle, second.handle]
        with patch.object(self.transports[0], "exchange",
                          side_effect=CodedError(-4, "shared unplug")):
            # Exercise the real session transport proxy, not a fake link-only error.
            handles[0].session.transact(
                None, lambda: self.assertRaises(CodedError,
                                                handles[0].session.exchange, b"wire", 0))
            for handle in handles:
                self.wait_state(handle, lambda h=handle: h.error is not None)
            for uart in (first, second):
                with self.assertRaisesRegex(OSError, "shared unplug"):
                    uart.flush()
            first.close()
            second.close()
        for handle in handles:
            self.assertFalse(handle.worker.is_alive())
        self.assertTrue(self.transports[0].closed)
        self.assertEqual(self.module._SESSIONS, {})

    def test_whole_exchange_blocks_discovery_and_sibling_setup(self):
        node1, node2 = self.two_nodes()
        first = self.connect(instance_nr=node1.instance_nr)
        self.assertEqual(first.wait_open(), 0)
        entered = threading.Event()
        release = threading.Event()
        discovered = threading.Event()
        result = []
        errors = []
        original_exchange = first.handle.link.exchange
        atlantic = sys.modules[PACKAGE + "._atlantic"]
        original_discover = atlantic.discover_nodes

        def blocked(data, capacity):
            # Two separate wire operations must remain one indivisible transaction.
            first.handle.session.exchange(b"first scan", 0)
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test transaction gate timed out")
            first.handle.session.exchange(b"second scan", 0)
            return original_exchange(data, capacity)

        def discover(*args, **kwargs):
            discovered.set()
            return original_discover(*args, **kwargs)

        def open_second():
            try:
                result.append(self.uart_class(instance_nr=node2.instance_nr))
            except Exception as error:
                errors.append(error)

        with patch.object(first.handle.link, "exchange", side_effect=blocked):
            self.addCleanup(release.set)
            self.assertTrue(entered.wait(1))
            with patch.object(atlantic, "discover_nodes", side_effect=discover):
                opener = threading.Thread(target=open_second)
                opener.start()
                try:
                    self.assertFalse(discovered.wait(0.03))
                    self.assertEqual(len(self.links), 1)
                finally:
                    release.set()
                    opener.join(2)
                self.assertFalse(opener.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(result), 1)
        self.addCleanup(result[0].close)
        self.assertEqual(result[0].wait_open(), 0)
        self.assertTrue(discovered.is_set())
        self.assertEqual(len(self.transports), 1)

    def test_invalid_timeouts_fail_before_hardware_access(self):
        for value in ("0", "-1", "nan", "inf", "nonsense"):
            with self.subTest(value=value):
                with patch.dict("os.environ", {"INTEL_JTAG_UART_TIMEOUT": value}):
                    with self.assertRaises(ValueError):
                        self.uart_class()
        self.assertEqual(self.transports, [])


if __name__ == "__main__":
    unittest.main()
