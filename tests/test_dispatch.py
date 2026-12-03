import os
from pathlib import Path
import subprocess
import sys
import unittest


class DispatchTests(unittest.TestCase):
    def run_import(self, system):
        script = '''
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import importlib
import ctypes
library = MagicMock()
library.__getitem__.side_effect = lambda name: MagicMock(name=name)
with patch('platform.uname', return_value=SimpleNamespace(system=SYSTEM)), patch('ctypes.CDLL', return_value=library) as load:
    import intel_jtag_uart
    module = importlib.import_module('intel_jtag_uart.intel_jtag_uart')
    assert module.intel_jtag_uart is intel_jtag_uart.intel_jtag_uart
    assert intel_jtag_uart.__version__ == '0.1.0.dev0'
    if SYSTEM == 'Darwin':
        load.assert_not_called()
        assert module.intel_jtag_uart.__module__ == 'intel_jtag_uart._macos'
    else:
        assert load.call_count == 2
        assert module.intel_jtag_uart.__module__ == 'intel_jtag_uart._native'
'''.replace('SYSTEM', repr(system))
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
        result = subprocess.run([sys.executable, '-B', '-c', script], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_darwin_import_is_hardware_free_and_both_entry_points_agree(self):
        self.run_import('Darwin')

    def test_linux_keeps_native_backend(self):
        self.run_import('Linux')

    def test_windows_keeps_native_backend(self):
        self.run_import('Windows')
