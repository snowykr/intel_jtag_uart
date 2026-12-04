
`intel_jtag_uart` is a Python module that can be used to interact with the JTAG UART instances inside
Intel FPGA designs.

The official ways to do this are either interactively, through `nios2-terminal` utility,
or by scripting some TCL code inside the Quartus System Console. There is no official 
straightforward way to interact with a JTAG UART with Python. 

This fork adds a native macOS backend for the **original Intel JTAG Atlantic
protocol**. It does not require a replacement FPGA protocol, IPDBG, OpenOCD,
a Linux container, or Quartus shared libraries for runtime communication.
Linux and Windows retain the Quartus `jtag_atlantic`/`jtag_client` backend.

On macOS, Python uses the public libftdi1 API to drive USB-Blaster I, discovers
SLD UART nodes, and exchanges the native Atlantic frames. Import does not open
USB hardware. Both `from intel_jtag_uart import intel_jtag_uart` and
`from intel_jtag_uart.intel_jtag_uart import intel_jtag_uart` select the same
platform backend. Python 3.7 or later is required.

This is a development branch of the fork, not an upstream PyPI macOS release.
Unsupported platforms and missing dependencies raise exceptions; the library
does not exit the calling application.

## Usage

### macOS

```sh
brew install libftdi
python3 -m pip install 'git+https://github.com/snowykr/intel_jtag_uart.git@feat/macos-atlantic'
```

The already-programmed FPGA must contain `alt_jtag_atlantic` or an Intel JTAG
UART using that protocol. This library never programs the board or flash.
Stop other programs using the cable before opening it.

### Linux and Windows

* Install this fork with the Git command above, or install the upstream package
  with `pip3 install intel_jtag_uart` (which does not include this macOS port).
* Point to the `jtag_atlantic` and `jtag_client` shared libraries, so that the module can find it.

    The module uses the following sequence to find these libraries:

    1. Look in the package directory containing `_native.py`
    1. Look in the current working directory
    1. Use the OS-provided way to find shared libraries. (E.g. for Linux, it will check
       the directories of the `$LD_LIBRARY_PATH` environment variable.) 
    1. Look in `$QUARTUS_ROOTDIR/linux64` (Linux) or `$QUARTUS_ROOTDIR/bin64` (Windows), when `QUARTUS_ROOTDIR` is set

    Most default Quartus installations will have `$QUARTUS_ROOTDIR` environment variable
    set to the correct directory, so everything should just work&trade;.

* Use some variation of the script below:

```python
import sys
import time
import intel_jtag_uart

try:
    ju = intel_jtag_uart.intel_jtag_uart()

except Exception as e:
    print(e, file=sys.stderr)
    sys.exit(1)

try:
    if ju.wait_open() != 0:
        raise RuntimeError("JTAG UART setup failed")
    if ju.write(b'r') != 1:
        raise RuntimeError("JTAG UART did not accept the command")
    time.sleep(1)
    print("read: ", ju.read())
finally:
    ju.close()
```

The script sends `r` to the JTAG UART, waits 1 seconds for a reply, and reads the
reply, if there is any. If you have an Arrow/Terasic DECA FPGA board, you can check
things out right away with a [precompiled example bitstream](https://github.com/tomverbeure/intel_jtag_uart/tree/main/example/arrow_deca).

`write(data)` returns the number of bytes accepted by the native send buffer.
For streaming transfers, retry only `data[bytes_written:]` after a short write;
zero means no progress, so use a deadline and avoid a busy retry loop. The
example above fails explicitly rather than silently ignoring an incomplete write.

## Full List of Functions/Methods

The platform dispatcher is `src/intel_jtag_uart/intel_jtag_uart.py`; `_native.py`
contains the Quartus backend and `_macos.py` contains the native macOS backend.

| API | macOS behavior |
|---|---|
| Constructor `(cable_name=None, device_nr=-1, instance_nr=-1)` | Discovers cable/chain/nodes; unspecified selection must be unambiguous. Starts background setup/scanning. |
| `get_info()` | `[canonical_cable_name, device_number, actual_instance_number]`. Devices are 1-based; instance numbers come from hardware, not hub addresses. |
| `is_setup_done()` / `wait_open()` | Observe actual background setup; `wait_open()` returns 0 on success, -1 on failure. |
| `write(data, flush=True)` | Queues a prefix in the 16 KiB host TX buffer and returns its length. Retry only the remainder. |
| `flush()` | Waits for queued bytes to be accepted by the FPGA, not for the FPGA application to process or echo them. |
| `read()` / `bytes_available()` | Nonblocking access to the 16 KiB host RX buffer. Binary NUL/high bytes are preserved. |
| `close()` | Invalidates the handle, stops its scanner and releases ownership; repeated close is safe. |
| `get_error_nr()` / `get_error_msg()` | Original negative error-code categories and diagnostic strings. |
| `cable_warning()` | Conservatively true: the vendor ExtendedId capability query is unavailable, corresponding to the native unknown-capability advisory. This is not a failed echo test. |
| `scan_thread()` | Returns `None` in automatic-worker mode, matching the native void function for the public constructor; it does not start a second scanner. |
| `open(cable, device, instance, exe_name)` | Low-level handle factory; does not assign or reopen `self.handle`. `exe_name` is not used to emulate a vendor JTAG server. |

`INTEL_JTAG_UART_TIMEOUT` sets a positive finite wait deadline in seconds
(default 10) for setup/flush. Unlike the vendor's potentially unbounded wait,
macOS reports timeouts. USB operations also have bounded deadlines. Large
echo transfers should interleave `write(..., flush=False)` and `read()`;
waiting for all TX while refusing to drain RX can backpressure both directions.
A timeout or disconnect does not prove that previously queued bytes were never
accepted; do not blindly retry an entire command after such an error. After
close, connection operations raise `RuntimeError` before native access.

On macOS, a worker-stop timeout leaves the public handle closed but retains
its pending cleanup. Calling `close()` again waits for that same worker;
it cannot silently report completion while the worker remains alive. Only the
worker releases its node lease, so a retry does not force-close a sibling's
USB connection. This does not restore cancelled or undelivered data.

### Compatibility boundaries

- Supported transport: FTDI USB-Blaster I, VID `09fb`, PIDs `6001/6002/6003`.
  USB-Blaster II, ByteBlaster, remote vendor JTAG servers and other adapters
  are not implemented and are not silently treated as compatible.
- Supported chains: up to 16 Intel/Altera IDCODE TAPs, with measured and
  Capture-IR-validated 10-bit instruction registers. Mixed-vendor chains and
  other IR widths are rejected rather than guessed.
- Supported UART: SLD manufacturer `0x06e`, node type `0x80`, version 1.
  Generic Virtual JTAG nodes (type 8) and IPDBG designs are not UARTs.
  Hierarchical/nested SLD hub discovery is not implemented.
- Cable names are native canonical strings including PID, serial when readable,
  and USB bus/address; a unique product description is also accepted. These
  strings are not vendor JTAG-server network aliases.
- Distinct UART nodes on the same cable may be open concurrently in **one
  process**. Complete scans share a transaction lock; each node is exclusively
  leased. Closing one node does not close a sibling's connection. Duplicate
  node opens fail with `-6`.
- The OS cable claim is exclusive across processes; there is no vendor server
  multiplexing unrelated clients. Reprogramming while connected is unsupported.
- Linux/Windows regression tests mock their native libraries; this work does
  not claim new physical Windows/Linux hardware qualification.

## Verification and reproducible hardware checks

```sh
python3 -B -m unittest discover -s tests -v
iverilog -g2012 -s tb_atlantic_echo -o /tmp/tb_atlantic_echo \
    tests/hardware/atlantic_echo.sv tests/hardware/tb_atlantic_echo.sv
vvp /tmp/tb_atlantic_echo
python3 -m pip wheel --no-deps . -w dist
```

The `tests/hardware` fixture instantiates **real `alt_jtag_atlantic` IP**, with
FPGA-side FIFO depths 16/32 and 64/128. Its echo adapter implements Atlantic's
registered read-request response, not a symmetric ready/valid interface. Its
bounded queue advertises receive space at half capacity; the protocol model
checks 24 in-flight writes against the 32-slot reserve, delayed responses,
consecutive requests and simultaneous enqueue/dequeue. This model tests the
adapter, not a substitute implementation of Intel's UART core.

For a DE0-CV, run Quartus `quartus_sh -t <absolute-path>/tests/hardware/build.tcl`
from a dedicated build directory. Quartus and Cyclone V device support are
required **only to build test FPGA images**, not for macOS runtime use. Inspect
the resulting `.pin` and timing reports before a separately authorized SRAM
load: the only application pin is CLOCK_50 at M9, 3.3-V LVTTL; unused pins must
remain inputs. Build and verify commands do not automatically program hardware.

After loading the fixture with your existing safe board-programming workflow:

```sh
python3 tests/hardware/verify_atlantic.py --instance 0 --size 65536 --timeout 120
python3 tests/hardware/verify_atlantic.py --instance 1 --size 65536 --timeout 120
```

Instance numbers above are the actual physical hub enumeration of the tested
Quartus 25.1 build (0 and 1). Its JDI/requested IDs are 3 and 7; the library
uses the **wire-discovered IDs**, not the requested parameters or hub addresses.
Calling the default constructor on this two-UART image correctly fails with
`-7`. The private teacher example instead has one UART and terminates its
application on `0x04`; use `--exclude-eot` with that image. Private course RTL,
Intel binaries, bitstreams and local logs are not distributed in this fork.

### Mac lifecycle stabilization checks

The Mac-specific helper checks repeated opens, exact per-node streams, sibling
survival after close, and absence of leftover workers or cable sessions:

```sh
# Already-loaded single-UART teacher echo: no forced consumer stall.
PYTHONPATH=src python3 -B tests/hardware/verify_macos_lifecycle.py --cycles 100 --instances 0

# Already-loaded flow-controlled two-UART fixture:
PYTHONPATH=src python3 -B tests/hardware/verify_macos_lifecycle.py \
    --cycles 100 --instances 0 1 --backpressure --cancel-peer
```

The helper accepts `--cable`, `--device` and actual discovered instance IDs;
it does not program a board or assume a particular cable serial or USB port.
Use an outer process timeout to bound a native call that itself stops returning.
`--cancel-peer` runs last: cancelled traffic is not promised delivery and may
leave FPGA-side bytes, so reload the known image before further exact-echo
checks on that node.

On 2026-12-04, the same connected DE0-CV and known images were used for these
stabilization checks:

- **162 regressions passed.** The new event-gated shutdown-retry test failed
  against baseline `9d74a8a` and passed with the correction. Separate cases
  cover concurrent close callers and a surviving sibling; no hanging physical
  USB call was needed or claimed to reproduce the lifecycle defect.
- Baseline and corrected backends each passed **100 two-UART cycles**, including
  concurrent distinct payloads and sibling traffic after closing the other node.
  Every completed cycle left no scanner threads or pooled cable sessions.
- Both backends passed a **20,000-byte consumer-stall test**: the initial host
  write accepted 16,384 bytes, the remainder 3,616; RX filled, consumption paused,
  then draining resumed with exact ordered data. Maximum observed close times
  were 12.34 ms and 13.52 ms respectively. These are observed cleanup latencies,
  not a controlled performance improvement claim or universal bounds.
- Real cancellation accepted 16,384 host bytes and observed 16,352 still queued
  immediately before close. Close completed in 12.67 ms; the other node's
  4,096-byte stream and a subsequent probe remained intact. The snapshot does
  not identify the exact wire instruction at which cancellation occurred.
- After restoring the unchanged teacher image, the corrected backend passed
  **100 single-UART cycles** and a **65,536-byte echo** excluding `0x04` in
  11.541 seconds. Only volatile SRAM was programmed.

A preliminary forced-stall run on the teacher application failed: its echo
state machine does not wait for TX readiness. The same stress passed on the
flow-controlled original-IP fixture for both backends. Consequently
`--backpressure` is opt-in and requires an application that honors flow control;
the teacher failure is not treated as evidence of a Mac protocol defect. No
private teaching source was changed or included.

These changes do not modify the common verifier or implement deferred fork
issues #1–#3. They also do not expand the adapter/chain support matrix above.

### Observed results — Apple Silicon Mac, DE0-CV, USB-Blaster I

On 2026-12-03, Python 3.12.13 and Quartus Prime Lite 25.1std.0 Build 1129:

- **159 unit/regression tests passed**, including mocked native Linux/Windows
  loading, original API regressions, exact USB partial I/O/deadlines, JTAG chain
  and bit packing, SLD enumeration, Atlantic framing/backpressure, shared
  cable/node ownership, worker failures and public import dispatch.
- The HDL adapter simulation returned all 256 byte values on both instances,
  with nonzero coverage of each required request/backpressure case.
- The teacher's **five RTL files were byte-identical to the supplied archive**.
  Only local build output/safe-unused-pin/clock-constraint settings were added.
  All 37 application pins matched its board QSF. Final-backend physical echo
  of 65,536 bytes excluding its terminating `0x04` passed in **11.340 s**.
- The public fixture passed 65,536-byte binary echoes including all byte values
  on each physical instance: **33.406 s** and **25.456 s**. Different FIFO depths
  and conservative scan batching affect these observed end-to-end rates; they
  are not a comparison against the vendor library or a throughput guarantee.
- Two concurrent 4,096-byte transfers on different nodes passed; duplicate-node
  open was rejected, another process was refused cable ownership, and one node
  continued after closing its sibling. No scanner threads remained after close.
- Actual read-disabled backpressure produced short/zero accepted prefixes;
  draining afterward preserved exactly the accepted bytes, without duplication.
- Physical FIFO descriptors matched the expected host-side capacities 64/64,
  32/16 and 128/64 after compensating the observed SLD pipeline. Node IDs,
  instruction width and delay are discovered, not hardcoded for the example.
- An isolated wheel build succeeded and the installed wheel performed a real
  binary echo. Package sources also parse with Python 3.7 grammar, but Python
  3.7 runtime execution and Intel Mac hardware were not tested.

The original-image SOF SHA256 was
`75d37bf172921c912a5055c07c9ce70aa19cd226b254a4a3fd54c5c00d5d3d30`;
the corrected two-UART fixture was
`ba5b6ec3029868e7e88d827d6383cebe992dd76a4883b92f507b8bba56f1ee1f`.
These identify local test builds, not bundled files or hardware attestation.

Both builds completed without errors, with positive constrained timing slacks.
The teacher project reported 214 warnings (including unused board assignments)
and the fixture 18 warnings; vendor JTAG IO/CDC and external electrical timing
were **not fully qualified**. No warnings were hidden to claim sign-off. This
is functional compatibility testing on one board/adapter, not a temperature,
voltage, cable-model or complete electrical qualification. No flash was written.

Protocol framing was independently implemented from observed native 25.1
behavior and verified against hardware; vendor binaries/source are not included.
SLD enumeration follows the [Altera Virtual JTAG guide](https://docs.altera.com/r/docs/683705/20.3/virtual-jtag-ip-core-user-guide/sld_node-discovery-and-enumeration).
Atlantic FPGA-side timing follows the [Atlantic interface specification](https://cdrdv2-public.intel.com/654420/fs_atlantic.pdf).

## Bug Reports/Comments/Questions

Fork/macOS bug reports belong in [the fork issue tracker](https://github.com/snowykr/intel_jtag_uart/issues).
The original project is [tomverbeure/intel_jtag_uart](https://github.com/tomverbeure/intel_jtag_uart).

## References

* [The Intel JTAG UART - Add a Serial Console to Your Design without Extra IO Pins](https://tomverbeure.github.io/2021/05/02/Intel-JTAG-UART.html)
* [Write Your Own C and Python Clients for the Intel JTAG UART](https://tomverbeure.github.io/2021/05/08/Write-Your-Own-C-and-Python-Clients-for-Intel-JTAG-UART-with-libjtag_atlantic.html)
* [`jtag_uart_example` project](https://github.com/tomverbeure/jtag_uart_example)
* [intel-jtag-uart on pypi.org](https://pypi.org/project/intel-jtag-uart/)


