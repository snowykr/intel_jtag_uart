"""Original Atlantic client for macOS; importing this module never opens USB.

Unlike the native library's unbounded waits, setup and flush wait at most
INTEL_JTAG_UART_TIMEOUT seconds (positive, finite; default 10). Cable warnings
are conservative: without an ExtendedId query, cable capability is unknown.
"""

import math
import os
import threading
import time


_BUFFER_SIZE = 16 * 1024
_POLL_INTERVAL = 0.01
# USB-Blaster exchange has a two-second deadline. Cancellation is checked
# between USB exchanges; a cancelled scan is reset before the next transaction.
_STOP_TIMEOUT = 3.0
_POOL_LOCK = threading.RLock()
_SESSIONS = {}


class _LinkError(OSError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(code, message)


def _timeout_seconds():
    timeout = float(os.environ.get("INTEL_JTAG_UART_TIMEOUT", "10"))
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("INTEL_JTAG_UART_TIMEOUT must be positive finite seconds")
    return timeout


class _Cancelled(Exception):
    pass


class _Session:
    """One physical cable, one chain, and whole-transaction serialization.

    Sharing is in-process only. The transport retains its exclusive OS cable
    lock, so other processes cannot concurrently use different nodes.
    """

    def __init__(self, descriptor):
        self.descriptor = descriptor
        self.transport = None
        self.chain = None
        self.open_lock = threading.Lock()
        self.transaction_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.pending = 0
        self.closing = False
        self.connections = set()
        self.nodes = set()
        self.error = None
        self.owner = None  # Accessed only inside the transaction lock.
        self.dirty = False

    def exchange(self, data, read_count):
        # JtagChain uses this proxy, not the raw cable, allowing a closing
        # connection to stop between bounded USB calls without closing siblings.
        if self.owner is not None and self.owner.stopping:
            self.dirty = True
            raise _Cancelled()
        try:
            return self.transport.exchange(data, read_count)
        except Exception as error:
            self.invalidate(error)
            raise

    def invalidate(self, error):
        with self.state_lock:
            if self.error is None:
                self.error = error
            connections = list(self.connections)
            error = self.error
        for connection in connections:
            with connection.condition:
                if not connection.closed:
                    connection._fail_locked(error)

    def transact(self, owner, function):
        while not self.transaction_lock.acquire(timeout=0.05):
            if owner is not None and owner.stopping:
                raise _Cancelled()
        try:
            if owner is not None and owner.stopping:
                raise _Cancelled()
            if self.error is not None:
                raise self.error
            self.owner = owner
            if self.dirty:
                # Cancellation may leave TAP in SHIFT_DR/IR. Reset before any
                # sibling discovery/setup/exchange, also clearing chain IR cache.
                self.chain.reset()
                self.dirty = False
            return function()
        finally:
            self.owner = None
            self.transaction_lock.release()

    def release(self, connection=None):
        # Pool bookkeeping never waits for USB or a transaction. In-progress
        # opens pin the session, preventing final-close races during discovery.
        with _POOL_LOCK:
            with self.state_lock:
                if connection is None:
                    self.pending -= 1
                elif connection in self.connections:
                    self.connections.remove(connection)
                    self.nodes.remove((connection.node.device_nr, connection.node.address))
                else:
                    return
                final = not self.connections and not self.pending and not self.closing
                if final:
                    self.closing = True
        if final:
            try:
                if self.transport is not None:
                    self.transport.close()
            finally:
                with _POOL_LOCK:
                    if _SESSIONS.get(self.descriptor.identity) is self:
                        del _SESSIONS[self.descriptor.identity]


class _Connection:
    """Opaque node lease, owning one automatic worker on a shared cable."""

    def __init__(self, session, node, link, timeout, record_error):
        self.session = session
        self.transport = session.transport
        self.node = node
        self.link = link
        self.timeout = timeout
        self.record_error = record_error
        self.condition = threading.Condition()
        self.tx = bytearray()
        self.rx = bytearray()
        self.queued = 0
        self.accepted = 0
        self.setup_complete = False
        self.error = None
        self.closed = False
        self.stopping = False
        self.worker = threading.Thread(target=self._run, name="intel-jtag-uart")
        self.worker.daemon = True

    def start(self):
        self.worker.start()

    def _fail_locked(self, error):
        if self.error is None:
            self.error = error
            self.record_error(error)
        self.stopping = True
        self.condition.notify_all()

    def _check_locked(self):
        if self.closed:
            raise RuntimeError("JTAG UART connection is closed")
        if self.error is not None:
            raise _LinkError(getattr(self.error, "code", -5),
                             "Connection broken: {}".format(self.error)) from self.error

    def _run(self):
        try:
            self.session.transact(self, self.link.setup)
            if not self.link.setup_done:
                raise _LinkError(-5, "Atlantic setup did not complete")
            with self.condition:
                self.setup_complete = True
                self.condition.notify_all()
            while True:
                with self.condition:
                    if self.stopping:
                        return
                    data = bytes(self.tx)
                    capacity = _BUFFER_SIZE - len(self.rx)
                    if not data and not capacity:
                        self.condition.wait()
                        continue
                # Clients can append TX or consume RX while wire I/O is blocked.
                accepted, received = self.session.transact(
                    self, lambda: self.link.exchange(data, capacity))
                if not isinstance(accepted, int) or not 0 <= accepted <= len(data):
                    raise _LinkError(-5, "Invalid Atlantic accepted-byte count")
                if not isinstance(received, bytes) or len(received) > capacity:
                    raise _LinkError(-5, "Atlantic receive buffer overrun")
                with self.condition:
                    if self.stopping:
                        return
                    del self.tx[:accepted]
                    self.accepted += accepted
                    self.rx.extend(received)
                    self.condition.notify_all()
                    if not accepted and not received:
                        # Poll for unsolicited RX/backpressure without busy spinning.
                        self.condition.wait(_POLL_INTERVAL)
        except _Cancelled:
            pass
        except Exception as error:
            if getattr(error, "code", None) == -4:
                self.session.invalidate(error)
            with self.condition:
                if not self.closed:
                    self._fail_locked(error)
        finally:
            try:
                self.session.release(self)
            except Exception as error:
                with self.condition:
                    if not self.closed:
                        self._fail_locked(error)
            finally:
                with self.condition:
                    self.setup_complete = True
                    self.condition.notify_all()

    def shutdown(self):
        with self.condition:
            self.closed = True
            self.stopping = True
            self.condition.notify_all()
        # Closed rejects I/O, but a previous join may have timed out. Always
        # rejoin before reporting completion.
        # Worker cancellation affects only this lease. Its finally block releases
        # the node, closing the cable only after the last worker is finished.
        self.worker.join(_STOP_TIMEOUT)
        if self.worker.is_alive():
            raise RuntimeError("JTAG UART worker did not stop within transport deadline")

    def wait_locked(self, predicate, operation):
        deadline = time.monotonic() + self.timeout
        while True:
            self._check_locked()
            if predicate():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._fail_locked(_LinkError(-5, "{} timed out after {} seconds".format(
                    operation, self.timeout)))
                self._check_locked()
            self.condition.wait(remaining)


class intel_jtag_uart:
    # Same public error catalogue as the native Atlantic wrapper.
    ERROR_MSGS = [
        "No error",
        "Unable to connect to local JTAG server",
        "More than one cable available, provide more specific cable name",
        "Cable not available",
        "Selected cable is not plugged",
        "JTAG not connected to board, or board powered down",
        "Another program is already using the UART",
        "More than one UART available, specify device/instance",
        "No UART matching the specified device/instance",
        "Selected UART is not compatible with this version of the library",
    ]
    last_error = 0
    _last_exception = None
    _error_lock = threading.Lock()
    # A public handle is invalidated before its worker has necessarily exited.
    _pending_close = None

    @classmethod
    def _record_error(cls, error):
        code = getattr(error, "code", -5)
        if code not in range(-9, 0):
            code = -5
        with cls._error_lock:
            cls.last_error = code
            cls._last_exception = error

    def __init__(self, cable_name=None, device_nr=-1, instance_nr=-1):
        self.exe_name = None
        self.handle = None
        self._handle_lock = threading.Lock()
        handle, error = self._open_result(cable_name, device_nr, instance_nr)
        if error is not None:
            # A sibling worker can overwrite process-local last_error at any
            # time. Constructor failure must describe its own failed open.
            code = getattr(error, "code", -5)
            if code not in range(-9, 0):
                code = -5
            raise _LinkError(code, self.ERROR_MSGS[-code]) from error
        self.handle = handle

    def open(self, cable_name, device_nr, instance_nr, exe_name):
        """Return a new opaque connection without assigning self.handle.

        Discovery errors return None and set the process-local error, as native
        open does. Link setup runs asynchronously on the automatic scan worker.
        exe_name is accepted for API parity, not used as a server client name.
        """
        handle, error = self._open_result(cable_name, device_nr, instance_nr)
        return handle

    def _open_result(self, cable_name, device_nr, instance_nr):
        timeout = _timeout_seconds()
        if isinstance(cable_name, bytes):
            cable_name = cable_name.decode("utf-8")
        if cable_name is not None and not isinstance(cable_name, str):
            raise TypeError("cable_name must be str, bytes, or None")
        # Delayed imports keep platform dispatch independent of optional USB code.
        from ._usbblaster import UsbBlaster, enumerate_cables, resolve_cable
        from ._jtag import JtagChain
        from ._atlantic import AtlanticLink, discover_nodes

        session = None
        connection = None
        failure = None
        try:
            # Never fall back to an arbitrary live session on a busy error.
            # Real enumeration and ambiguity resolution precede pool lookup.
            descriptors = enumerate_cables()
            with _POOL_LOCK:
                descriptor = resolve_cable(
                    cable_name, descriptors, [item.descriptor for item in _SESSIONS.values()])
                candidate = _SESSIONS.get(descriptor.identity)
                if candidate is None:
                    candidate = _Session(descriptor)
                    _SESSIONS[descriptor.identity] = candidate
                with candidate.state_lock:
                    if candidate.closing:
                        raise _LinkError(-4, "USB-Blaster session is closing")
                    candidate.pending += 1
                    candidate.descriptor = descriptor
                session = candidate
            # Only opens on this physical cable wait for each other. Neither
            # enumeration nor any wire transaction holds the global pool lock.
            with session.open_lock:
                if session.error is not None:
                    raise session.error
                if session.transport is None:
                    try:
                        session.transport = UsbBlaster(cable_name=cable_name, _resolved=descriptor)
                        with _POOL_LOCK:
                            session.descriptor = session.transport.descriptor
                        session.chain = session.transact(None, lambda: JtagChain(session))
                    except Exception as error:
                        session.invalidate(error)
                        raise

                def reserve():
                    nodes = discover_nodes(session.chain, device_nr=device_nr,
                                           instance_nr=instance_nr)
                    if len(nodes) != 1:
                        code = -7 if nodes else -8
                        raise _LinkError(code, self.ERROR_MSGS[-code])
                    node = nodes[0]
                    key = (node.device_nr, node.address)
                    with session.state_lock:
                        if key in session.nodes:
                            raise _LinkError(-6, "Selected UART is already in use")
                    link = AtlanticLink(session.chain, node)
                    result = _Connection(session, node, link, timeout, type(self)._record_error)
                    with session.state_lock:
                        session.nodes.add(key)
                        session.connections.add(result)
                    return result

                connection = session.transact(None, reserve)
                connection.start()
            return connection, None
        except Exception as error:
            failure = error
            self._record_error(error)
            if connection is not None:
                session.release(connection)
            return None, error
        finally:
            if session is not None:
                try:
                    session.release()  # Drop the opening pin, not a node lease.
                except Exception as error:
                    if failure is None:
                        self._record_error(error)

    def _require_handle(self):
        with self._handle_lock:
            if self.handle is None:
                raise RuntimeError("JTAG UART connection is closed")
            return self.handle

    def close(self):
        """Invalidate first; retain timed-out cleanup for subsequent close calls."""
        with self._handle_lock:
            if self.handle is not None:
                self._pending_close = self.handle
                self.handle = None
            handle = self._pending_close
        if handle is not None:
            handle.shutdown()
            with self._handle_lock:
                if self._pending_close is handle:
                    self._pending_close = None

    def get_error_nr(self):
        """Process-local last mapped failure; available even after close."""
        with self._error_lock:
            return self.last_error

    def get_error_msg(self):
        error = self.get_error_nr()
        return self.ERROR_MSGS[-error] if -9 <= error <= 0 else None

    def get_info(self):
        handle = self._require_handle()
        with handle.condition:
            if handle.closed:
                raise RuntimeError("JTAG UART connection is closed")
            return [handle.transport.cable_name, handle.node.device_nr,
                    handle.node.instance_nr]

    def write(self, data_bytes, flush=True):
        """Queue a prefix without waiting for buffer space; optionally flush.

        At most 16 KiB is buffered. Retry only the unaccepted suffix after short
        writes, including zero. Embedded NULs and all byte values are preserved.
        """
        handle = self._require_handle()
        if not isinstance(data_bytes, bytes):
            raise TypeError("data_bytes must be bytes")
        with handle.condition:
            handle._check_locked()
            count = min(len(data_bytes), _BUFFER_SIZE - len(handle.tx))
            handle.tx.extend(data_bytes[:count])
            handle.queued += count
            target = handle.queued
            handle.condition.notify_all()
            if flush:
                handle.wait_locked(lambda: handle.setup_complete and
                                   handle.accepted >= target, "JTAG UART flush")
            return count

    def read(self):
        """Consume buffered RX bytes immediately, returning b'' when empty."""
        handle = self._require_handle()
        with handle.condition:
            handle._check_locked()
            data = bytes(handle.rx)
            handle.rx.clear()
            handle.condition.notify_all()
            return data

    def flush(self):
        """Wait for setup and acceptance of the bytes queued at entry."""
        handle = self._require_handle()
        with handle.condition:
            target = handle.queued
            handle.wait_locked(lambda: handle.setup_complete and
                               handle.accepted >= target, "JTAG UART flush")

    def bytes_available(self):
        handle = self._require_handle()
        with handle.condition:
            handle._check_locked()
            return len(handle.rx)

    def cable_warning(self):
        """True means unknown ExtendedId capability, not proven old hardware.

        The native advisory is not device-compatibility proof. This transport
        cannot verify ExtendedId and makes no USB-Blaster II support claim.
        """
        handle = self._require_handle()
        with handle.condition:
            if handle.closed:
                raise RuntimeError("JTAG UART connection is closed")
            return True

    def is_setup_done(self):
        """Whether setup finished, even on failure; wait_open reports outcome."""
        handle = self._require_handle()
        with handle.condition:
            if handle.closed:
                raise RuntimeError("JTAG UART connection is closed")
            return handle.setup_complete

    def wait_open(self):
        """Wait finitely for real setup; return 0 on success, -1 on failure."""
        handle = self._require_handle()
        with handle.condition:
            try:
                handle.wait_locked(lambda: handle.setup_complete, "JTAG UART setup")
            except OSError:
                return -1
            return 0

    def scan_thread(self):
        """Native default-mode no-op, returning None after checking the handle.

        The constructor already owns the scan worker. The native exported void
        function does nothing in this mode; calling it must not start a second
        worker, perform a scan, or wait for setup.
        """
        handle = self._require_handle()
        with handle.condition:
            if handle.closed:
                raise RuntimeError("JTAG UART connection is closed")
        return None
