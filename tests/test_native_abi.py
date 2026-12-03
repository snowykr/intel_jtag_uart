import ctypes
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch


class NativeAbiTests(unittest.TestCase):
    def setUp(self):
        library = MagicMock()
        symbols = {}
        library.__getitem__.side_effect = lambda name: symbols.setdefault(name, MagicMock())
        path = Path(__file__).resolve().parents[1] / 'src/intel_jtag_uart/_native.py'
        with patch('platform.uname', return_value=SimpleNamespace(system='Linux')), patch('ctypes.CDLL', return_value=library):
            self.cls = runpy.run_path(str(path))['intel_jtag_uart']
        self.uart = self.cls.__new__(self.cls)
        self.uart.handle = 123

    def test_flush_preserves_success_and_reports_native_failure(self):
        native = self.cls.function_table['jtagatlantic_flush']['ptr']
        self.assertIs(native.restype, ctypes.c_int)
        native.return_value = 0
        self.assertIsNone(self.uart.flush())
        native.return_value = -1
        with self.assertRaisesRegex(Exception, 'Connection broken'):
            self.uart.flush()
        self.assertEqual(native.call_count, 2)

    def test_void_scanner_does_not_read_undefined_return_register(self):
        native = self.cls.function_table['jtagatlantic_scan_thread']['ptr']
        self.assertIsNone(native.restype)
        native.return_value = None
        self.assertIsNone(self.uart.scan_thread())
        native.assert_called_once_with(123)

    def test_setup_boolean_return_uses_boolean_abi(self):
        native = self.cls.function_table['jtagatlantic_is_setup_done']['ptr']
        self.assertIs(native.restype, ctypes.c_bool)
        native.return_value = False
        self.assertFalse(self.uart.is_setup_done())
        native.return_value = True
        self.assertTrue(self.uart.is_setup_done())
