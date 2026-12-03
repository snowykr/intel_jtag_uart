"""SLD discovery and the original JTAG Atlantic wire protocol.

SLD register fields and nibble ordering follow the Altera Virtual JTAG guide
(and the explanatory comments in OpenOCD's or1k_tap_vjtag.c). Atlantic framing,
FIFO nibbles, delay training and overflow accounting follow observations of
native 25.1. Direct-transport hardware observations additionally establish the
SLD descriptor pipeline correction in setup(). This module does not implement
the unrelated IPDBG protocol.
"""

from dataclasses import dataclass


ALTERA_MANUFACTURER = 0x06E
ATLANTIC_IDCODE = 0x4006E
ATLANTIC_VERSION = 1
MAX_BATCH_SLOTS = 256


class ProtocolError(Exception):
    """A native-style negative error code and a protocol diagnostic."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Node:
    device_nr: int
    instance_nr: int
    address: int
    vir_width: int
    total_vir_width: int
    version: int
    idcode: int

    @property
    def manufacturer(self):
        return self.idcode & 0x7FF

    @property
    def node_type(self):
        return (self.idcode >> 11) & 0xFF


def _integer(name, value):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("{} must be an integer".format(name))
    return value


def _scan(chain, device_nr, bits, value, code=-5):
    result = chain.dr_scan(device_nr, bits, value)
    if (isinstance(result, bool) or not isinstance(result, int)
            or result < 0 or result.bit_length() > bits):
        raise ProtocolError(code, "Invalid {}-bit JTAG scan response".format(bits))
    return result


def _info_word(chain, device_nr):
    # Separate scans are intentional: each nibble must reach UPDATE_DR.
    word = 0
    for shift in range(0, 32, 4):
        word |= _scan(chain, device_nr, 4, 0, code=-9) << shift
    return word


def _device_nodes(chain, device_nr):
    chain.ir_scan(device_nr, 0x0E)
    _scan(chain, device_nr, 64, 0, code=-9)
    chain.ir_scan(device_nr, 0x0C)
    hub = _info_word(chain, device_nr)
    if hub in (0, 0xFFFFFFFF) or ((hub >> 8) & 0x7FF) != ALTERA_MANUFACTURER:
        raise ProtocolError(-9, "Device {} has no valid Altera SLD hub".format(device_nr))
    count = (hub >> 19) & 0xFF
    if not count:
        return []
    width = hub & 0xFF
    total_width = width + count.bit_length()
    if width < 1 or total_width > 64:
        raise ProtocolError(-9, "Device {} has invalid SLD instruction widths".format(device_nr))

    nodes = []
    for address in range(1, count + 1):
        record = _info_word(chain, device_nr)
        if record in (0, 0xFFFFFFFF):
            raise ProtocolError(-9, "Device {} has an invalid SLD node record".format(device_nr))
        nodes.append(Node(device_nr, record & 0xFF, address, width,
                          total_width, (record >> 27) & 0x1F,
                          (record >> 8) & 0x7FFFF))
    return nodes


def discover_nodes(chain, device_nr: int = -1, instance_nr: int = -1) -> list:
    """Return every matching version-1 Atlantic node, using 1-based devices.

    Instance numbers are the node's low-byte identifier, not its hub address.
    ``-1`` selects all devices/instances. Unrelated hubs may be skipped while
    searching other devices; if none matches, their diagnostics are preserved.
    An empty hub is valid, but an empty physical chain is not.
    """
    _integer("device_nr", device_nr)
    _integer("instance_nr", instance_nr)
    if not chain.devices:
        raise ProtocolError(-5, "The JTAG chain contains no devices")
    if device_nr != -1 and not 1 <= device_nr <= len(chain.devices):
        raise ProtocolError(-8, "No JTAG device matches device_nr {}".format(device_nr))
    if instance_nr != -1 and not 0 <= instance_nr <= 255:
        raise ProtocolError(-8, "No SLD instance matches instance_nr {}".format(instance_nr))
    devices = range(1, len(chain.devices) + 1) if device_nr == -1 else [device_nr]
    matches = []
    diagnostics = []
    for device in devices:
        try:
            nodes = _device_nodes(chain, device)
        except ProtocolError as error:
            if error.code != -9:
                raise
            diagnostics.append(str(error))
            continue
        for node in nodes:
            # Native aji_find_node identifier: type 0x80, not Virtual JTAG 0x08.
            if node.idcode != ATLANTIC_IDCODE:
                continue
            if instance_nr != -1 and node.instance_nr != instance_nr:
                continue
            if node.version != ATLANTIC_VERSION:
                diagnostics.append("Device {} instance {} has unsupported Atlantic version {}".format(
                    device, node.instance_nr, node.version))
                continue
            matches.append(node)
    if matches:
        return matches
    message = "No UART matches the selected device/instance"
    if diagnostics:
        message += ": " + "; ".join(diagnostics)
    raise ProtocolError(-9 if diagnostics else -8, message)


class AtlanticLink:
    """An explicitly initialized, bounded original-Atlantic scan endpoint."""

    def __init__(self, chain, node):
        # Constructing a link never clocks hardware.
        for name in ("device_nr", "instance_nr", "address", "vir_width",
                     "total_vir_width", "version", "idcode"):
            _integer(name, getattr(node, name))
        if (node.idcode != ATLANTIC_IDCODE or node.version != ATLANTIC_VERSION):
            raise ProtocolError(-9, "Unsupported Atlantic node identifier/version")
        if (not 1 <= node.device_nr <= len(chain.devices)
                or not 0 <= node.instance_nr <= 255):
            raise ProtocolError(-8, "Atlantic node device/instance is out of range")
        if (not 1 <= node.address <= 255 or not 1 <= node.vir_width
                or not node.vir_width < node.total_vir_width <= 64
                or node.address.bit_length() > node.total_vir_width - node.vir_width):
            raise ProtocolError(-9, "Invalid Atlantic node instruction widths/address")
        self.chain = chain
        self.node = node
        self.setup_done = False
        self.tx_fifo_size = 0
        self.rx_fifo_size = 0
        self.delay = None
        self.last_status = None

    def _select_instruction(self, instruction):
        self.chain.ir_scan(self.node.device_nr, 0x0E)
        _scan(self.chain, self.node.device_nr, self.node.total_vir_width,
              (self.node.address << self.node.vir_width) | instruction)
        self.chain.ir_scan(self.node.device_nr, 0x0C)

    def setup(self):
        """Train the data delay, then read the pipeline-aligned FIFO descriptor.

        The physical SLD path adds ``delay - 1`` bits to the descriptor; the
        data marker includes one further protocol bit. Direct scans with data
        delay 2 returned descriptors 0xcc, 0x8a and 0xce, corresponding to 0x66,
        0x45 and 0x67. Low/high descriptor nibbles are host TX/RX exponents
        (opposite FPGA FIFO directions), not fixed FIFO sizes.
        """
        self.setup_done = False
        self.tx_fifo_size = self.rx_fifo_size = 0
        self.delay = self.last_status = None
        self._select_instruction(0)
        marker = _scan(self.chain, self.node.device_nr, 128, 9)
        if marker == 0:
            raise ProtocolError(-5, "Atlantic delay training returned no marker")
        delay = (marker & -marker).bit_length() - 1
        if not 1 <= delay < 128:
            raise ProtocolError(-5, "Atlantic physical-node delay must be in 1..127")
        pipeline = delay - 1
        self._select_instruction(1)
        raw_fifo = _scan(self.chain, self.node.device_nr, 8 + pipeline, 0)
        fifo = (raw_fifo >> pipeline) & 0xFF
        self._select_instruction(0)
        self.tx_fifo_size = 1 << (fifo & 0x0F)
        self.rx_fifo_size = 1 << (fifo >> 4)
        self.delay = delay
        self.setup_done = True

    def exchange(self, data: bytes, read_capacity: int) -> tuple:
        """Return (accepted prefix length, received bytes) for one scan batch.

        Rejected or unattempted bytes remain the caller's responsibility. RX
        enables occupy the last slots and TX enables the first slots, as in
        the native protocol. Status bits are exposed without inventing ready
        or flush semantics: bit 0 is pending RX, bit 1 overflow, bit 2 activity.
        """
        if not isinstance(data, bytes):
            raise TypeError("data must be bytes")
        _integer("read_capacity", read_capacity)
        if read_capacity < 0:
            raise ValueError("read_capacity must not be negative")
        if not self.setup_done:
            raise ProtocolError(-5, "Atlantic link has not completed setup")
        tx_count = min(len(data), self.tx_fifo_size, MAX_BATCH_SLOTS)
        read_count = min(read_capacity, self.rx_fifo_size, MAX_BATCH_SLOTS)
        slots = max(tx_count, read_count, 1)
        read_start = slots - read_count
        outgoing = 1
        for index in range(slots):
            slot = int(index >= read_start)
            if index < tx_count:
                slot |= 2 | (data[index] << 2)
            outgoing |= slot << (1 + 10 * index)
        self._select_instruction(0)
        raw = _scan(self.chain, self.node.device_nr,
                    1 + 10 * slots + self.delay, outgoing)
        response = raw >> self.delay
        if not response & 1:
            raise ProtocolError(-5, "Atlantic response is missing its framing marker")
        received = bytearray()
        for index in range(read_start, slots):
            slot = (response >> (1 + 10 * index)) & 0x3FF
            if slot & 1:
                received.append((slot >> 2) & 0xFF)
        status_raw = _scan(self.chain, self.node.device_nr, self.delay + 4, 9)
        self.last_status = (status_raw >> (self.delay + 1)) & 7
        accepted = tx_count
        if tx_count and self.last_status & 2:
            # Native finish_scan observes overflow one slot after the write.
            # Even with no marker, the last write is not acknowledged.
            accepted = tx_count - 1
            for index in range(1, tx_count):
                if response & (1 << (2 + 10 * index)):
                    accepted = index - 1
                    break
        return accepted, bytes(received)
