"""JTAG chain scanning over the original USB-Blaster command protocol.

Only Intel/Altera IDCODE TAPs with measured, Capture-IR-validated 10-bit
instruction registers are accepted. Device numbers start at one, nearest TDO.
No programming instructions are issued by discovery.
"""


class JtagError(OSError):
    """The connected chain cannot be scanned safely by this implementation."""


class JtagChain:
    _BASE = 0x2c  # Output enable, nCE, nCS; never assert programming pins.
    _MAX_DEVICES = 16
    _IR_BITS = 10

    def __init__(self, transport):
        self.transport = transport
        self.devices = []
        self.ir_lengths = []
        self._selected = None
        self.reset()
        self._tms((1, 0, 0))  # IDLE -> SELECT-DR -> CAPTURE-DR -> SHIFT-DR.
        bits = 32 * (self._MAX_DEVICES + 1)
        captured = self._shift(bits, (1 << bits) - 1, read=True)
        for index in range(self._MAX_DEVICES + 1):
            device = (captured >> (32 * index)) & 0xffffffff
            if device == 0xffffffff:
                break
            if index == self._MAX_DEVICES:
                raise JtagError("JTAG chain exceeds 16 devices")
            if device == 0 or not device & 1:
                raise JtagError("Invalid IDCODE chain; TAPs without IDCODE are unsupported")
            if (device >> 1) & 0x7ff != 0x06e:
                raise JtagError("Unsupported non-Intel/Altera TAP IDCODE 0x{:08x}".format(device))
            self.devices.append(device)
        if not self.devices:
            raise JtagError("No JTAG devices detected (TDO stuck high or disconnected)")
        self._validate_ir()
        self.ir_lengths = [self._IR_BITS] * len(self.devices)

    def _exchange(self, commands, read_count):
        result = self.transport.exchange(bytes(commands), read_count)
        if not isinstance(result, bytes) or len(result) != read_count:
            raise JtagError("USB-Blaster returned an incomplete scan response")
        return result

    def _tms(self, sequence):
        commands = bytearray()
        level = self._BASE
        for bit in sequence:
            level = self._BASE | (2 if bit else 0)
            commands.extend((level, level | 1))
        commands.append(level)  # Byte-shift mode requires TCK initially low.
        self._exchange(commands, 0)

    def reset(self):
        """TMS-only TAP reset followed by RUN-TEST/IDLE; no nCONFIG pulse."""
        self._selected = None
        self._tms((1, 1, 1, 1, 1, 0))

    def _shift(self, bits, value, read=False, exit_shift=True):
        # Bytes shift LSB first. Leave at least one bit to clock with TMS=1.
        # With initial TCK low, byte mode outputs on rising and samples on
        # falling TCK. Bitbang READ is requested on the high command, as in
        # the public USB-Blaster protocol reference (returned sample bit 0).
        byte_count = (bits - (1 if exit_shift else 0)) // 8
        captured = 0
        offset = 0
        while byte_count:
            count = min(63, byte_count)
            mask = (1 << (8 * count)) - 1
            payload = ((value >> offset) & mask).to_bytes(count, "little")
            reply = self._exchange(bytes([(0xc0 if read else 0x80) | count]) + payload,
                                   count if read else 0)
            if read:
                captured |= int.from_bytes(reply, "little") << offset
            offset += count * 8
            byte_count -= count
        commands = bytearray()
        tail_bits = bits - offset
        for index in range(tail_bits):
            last = exit_shift and index == tail_bits - 1
            level = self._BASE | (0x10 if (value >> (offset + index)) & 1 else 0)
            if last:
                level |= 2
            commands.extend((level, level | 1 | (0x40 if read else 0)))
            commands.append(level)
        if commands:
            reply = self._exchange(commands, tail_bits if read else 0)
            if read:
                for index, sample in enumerate(reply):
                    captured |= (sample & 1) << (offset + index)
        if exit_shift:
            self._tms((1, 0))  # EXIT1 -> UPDATE -> IDLE.
        return captured

    def _validate_ir(self):
        self._tms((1, 1, 0, 0))  # IDLE -> SHIFT-IR via CAPTURE-IR.
        bound = self._MAX_DEVICES * self._IR_BITS + 1
        ones = (1 << bound) - 1
        capture = self._shift(bound, ones, read=True, exit_shift=False)
        # Flush ones, then locate a single zero marker. This measures total
        # IR length rather than guessing it from IDCODE or Capture-IR data.
        marker_reply = self._shift(bound, ones ^ 1, read=True, exit_shift=False)
        zeros = marker_reply ^ ones
        if not zeros or zeros & (zeros - 1):
            # Stay in SHIFT-IR: never UPDATE an unverified instruction on a
            # chain longer than the supported bound or with a broken TDO.
            raise JtagError("Cannot measure IR chain within 160 bits; unsupported TAP or unstable TDO")
        measured = zeros.bit_length() - 1
        # The marker has left every TAP, leaving all ones (BYPASS). It is now
        # safe to exit even when measured length differs from the expected one.
        self._shift(1, 1, exit_shift=True)
        expected = len(self.devices) * self._IR_BITS
        if measured != expected:
            raise JtagError("Unsupported IR chain length {}; expected {} (10 bits per Intel TAP)".format(
                measured, expected))
        for index in range(len(self.devices)):
            if (capture >> (index * self._IR_BITS)) & 3 != 1:
                raise JtagError("Capture-IR alignment invalid at device {}; only 10-bit Intel TAPs are supported".format(
                    index + 1))

    def _device(self, device_nr):
        if (not isinstance(device_nr, int) or isinstance(device_nr, bool)
                or not 1 <= device_nr <= len(self.devices)):
            raise ValueError("device_nr must be 1..{} (nearest TDO first)".format(len(self.devices)))
        return device_nr - 1

    @staticmethod
    def _value(bits, value):
        if not isinstance(bits, int) or isinstance(bits, bool) or bits <= 0:
            raise ValueError("bits must be a positive integer")
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < 1 << bits:
            raise ValueError("value must be an unsigned integer fitting the scan width")

    def ir_scan(self, device_nr, value):
        """Load one instruction; put every other device into BYPASS."""
        index = self._device(device_nr)
        width = self.ir_lengths[index]
        self._value(width, value)
        total = sum(self.ir_lengths)
        offset = sum(self.ir_lengths[:index])
        instruction = ((1 << total) - 1) ^ (((1 << width) - 1) << offset)
        instruction |= value << offset
        self._selected = None
        self._tms((1, 1, 0, 0))
        self._shift(total, instruction)
        self._selected = device_nr

    def dr_scan(self, device_nr, bits, value):
        """Scan selected data register with one BYPASS bit per other TAP.

        ir_scan for this same device must have succeeded since the last reset.
        Repeated data scans keep the instruction and selected device unchanged.
        """
        index = self._device(device_nr)
        self._value(bits, value)
        if self._selected != device_nr:
            raise JtagError("dr_scan requires ir_scan for the same device after reset")
        self._tms((1, 0, 0))
        # The first bits clocked in/out belong to the device nearest TDO.
        captured = self._shift(bits + len(self.devices) - 1, value << index, read=True)
        return (captured >> index) & ((1 << bits) - 1)
