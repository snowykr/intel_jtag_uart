"""Platform dispatch for the original Intel JTAG Atlantic API."""
import platform

if platform.uname().system == "Darwin":
    from ._macos import intel_jtag_uart
else:
    from ._native import intel_jtag_uart

__all__ = ["intel_jtag_uart"]
