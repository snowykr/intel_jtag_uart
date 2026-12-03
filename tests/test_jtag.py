import importlib.util
from pathlib import Path
import unittest


PATH = Path(__file__).resolve().parents[1] / "src" / "intel_jtag_uart" / "_jtag.py"
spec = importlib.util.spec_from_file_location("jtag_under_test", str(PATH))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class TapTransport:
    """Independent TAP state machine and USB-Blaster command decoder."""

    TRANSITIONS = {
        "reset": ("idle", "reset"), "idle": ("idle", "select_dr"),
        "select_dr": ("capture_dr", "select_ir"),
        "capture_dr": ("shift_dr", "exit1_dr"),
        "shift_dr": ("shift_dr", "exit1_dr"),
        "exit1_dr": ("pause_dr", "update_dr"),
        "pause_dr": ("pause_dr", "exit2_dr"),
        "exit2_dr": ("shift_dr", "update_dr"),
        "update_dr": ("idle", "select_dr"),
        "select_ir": ("capture_ir", "reset"),
        "capture_ir": ("shift_ir", "exit1_ir"),
        "shift_ir": ("shift_ir", "exit1_ir"),
        "exit1_ir": ("pause_ir", "update_ir"),
        "pause_ir": ("pause_ir", "exit2_ir"),
        "exit2_ir": ("shift_ir", "update_ir"),
        "update_ir": ("idle", "select_dr"),
    }

    def __init__(self, ids=None, lengths=None, captures=None):
        self.ids = [0x02b050dd] if ids is None else ids
        self.lengths = [10] * len(self.ids) if lengths is None else lengths
        self.captures = [1] * len(self.ids) if captures is None else captures
        self.instructions = [None] * len(self.ids)
        self.data = {}  # device index -> (width, captured data).
        self.state = "reset"
        self.tck = 0
        self.tms = 1
        self.register = []
        self.scans = []
        self.current = None
        self.calls = []
        self.edges = []
        self.byte_headers = []

    @staticmethod
    def unpack(value, width):
        return [(value >> index) & 1 for index in range(width)]

    @staticmethod
    def pack(bits):
        return sum(bit << index for index, bit in enumerate(bits))

    def clock(self, tms, tdi):
        old = self.state
        sample = self.register[0] if self.register else tdi
        if old in ("shift_ir", "shift_dr"):
            if self.register:
                self.register = self.register[1:] + [tdi]
            self.current["in"].append(tdi)
            self.current["out"].append(sample)
            self.current["tms"].append(tms)
        elif old in ("capture_ir", "capture_dr"):
            self.register = []
            if old == "capture_ir":
                for length, capture in zip(self.lengths, self.captures):
                    self.register.extend(self.unpack(capture, length))
            else:
                for index, instruction in enumerate(self.instructions):
                    if instruction is None:
                        self.register.extend(self.unpack(self.ids[index], 32))
                    elif instruction == (1 << self.lengths[index]) - 1:
                        self.register.append(0)  # BYPASS Capture-DR is zero.
                    else:
                        width, value = self.data.get(index, (1, 0))
                        self.register.extend(self.unpack(value, width))
            self.current = {"kind": old[-2:], "in": [], "out": [], "tms": []}
        self.state = self.TRANSITIONS[old][tms]
        self.edges.append((old, self.state, tms, tdi))
        if self.state == "reset":
            self.instructions = [None] * len(self.ids)
        if self.state in ("update_ir", "update_dr"):
            if self.state == "update_ir":
                offset = 0
                for index, width in enumerate(self.lengths):
                    self.instructions[index] = self.pack(self.register[offset:offset + width])
                    offset += width
            self.scans.append(self.current)
            self.current = None
        return sample

    def exchange(self, commands, read_count):
        self.calls.append((commands, read_count))
        reply = bytearray()
        index = 0
        while index < len(commands):
            command = commands[index]
            index += 1
            if command & 0x80:
                count = command & 0x3f
                if not count or self.tck:
                    raise AssertionError("byte shifts require 1..63 bytes and TCK low")
                self.byte_headers.append(command)
                payload = commands[index:index + count]
                if len(payload) != count:
                    raise AssertionError("truncated byte shift")
                index += count
                for byte in payload:
                    captured = 0
                    for bit in range(8):
                        captured |= self.clock(self.tms, (byte >> bit) & 1) << bit
                    if command & 0x40:
                        reply.append(captured)
            else:
                if command & 0x2c != 0x2c:
                    raise AssertionError("programming pins must remain deasserted")
                high = command & 1
                rising = high and not self.tck
                self.tms = (command >> 1) & 1
                sample = self.clock(self.tms, (command >> 4) & 1) if rising else 0
                self.tck = high
                if command & 0x40:
                    if not rising:
                        raise AssertionError("bitbang samples must be requested on rising TCK")
                    reply.append(0xa0 | sample)  # Only low bit is TDO.
        if len(reply) != read_count:
            raise AssertionError("read count does not match encoded samples")
        return bytes(reply)


class JtagTests(unittest.TestCase):
    def connect(self, ids=None, lengths=None, captures=None):
        transport = TapTransport(ids, lengths, captures)
        chain = module.JtagChain(transport)
        return chain, transport

    def test_discovery_tdo_order_and_measured_ir_lengths(self):
        ids = [0x02b050dd, 0x031820dd, 0x020f40dd]
        chain, transport = self.connect(ids)
        self.assertEqual(chain.devices, ids)
        self.assertEqual(chain.ir_lengths, [10, 10, 10])
        self.assertEqual(transport.instructions, [1023, 1023, 1023])
        self.assertEqual(transport.state, "idle")
        self.assertEqual(transport.tck, 0)

    def test_full_sixteen_device_chain_is_accepted(self):
        chain, transport = self.connect([0x02b050dd] * 16)
        self.assertEqual(len(chain.devices), 16)
        self.assertEqual(transport.instructions, [1023] * 16)

    def test_seventeen_device_chain_is_rejected(self):
        transport = TapTransport([0x02b050dd] * 17)
        with self.assertRaisesRegex(module.JtagError, "exceeds 16"):
            module.JtagChain(transport)

    def test_empty_disconnected_and_invalid_id_chains(self):
        for ids, message in (([], "No JTAG"), ([0], "Invalid IDCODE"),
                             ([0x02b050dc], "Invalid IDCODE"),
                             ([0x12345001], "non-Intel")):
            with self.subTest(ids=ids):
                with self.assertRaisesRegex(module.JtagError, message):
                    self.connect(ids)

    def test_wrong_ir_length_is_measured_not_inferred_from_id(self):
        for width in (5, 8, 11, 20):
            with self.subTest(width=width):
                with self.assertRaisesRegex(module.JtagError, "IR chain length {}".format(width)):
                    self.connect(lengths=[width])

    def test_capture_ir_alignment_rejects_wrong_individual_lengths(self):
        # Total 20 bits alone is insufficient: 9+11 is not two 10-bit TAPs.
        with self.assertRaisesRegex(module.JtagError, "alignment"):
            self.connect([0x02b050dd, 0x031820dd], lengths=[9, 11])
        for captures in ([0], [2], [3]):
            with self.subTest(captures=captures):
                with self.assertRaisesRegex(module.JtagError, "alignment"):
                    self.connect(captures=captures)

    def test_capture_ir_upper_bits_are_not_assumed(self):
        chain, transport = self.connect(captures=[0x2a9])
        self.assertEqual(chain.ir_lengths, [10])

    def test_oversized_ir_never_updates_unknown_instruction(self):
        transport = TapTransport(lengths=[170])
        with self.assertRaisesRegex(module.JtagError, "within 160"):
            module.JtagChain(transport)
        self.assertEqual(transport.state, "shift_ir")
        self.assertIsNone(transport.instructions[0])

    def test_instruction_scan_bypasses_every_other_device(self):
        chain, transport = self.connect([0x02b050dd, 0x031820dd, 0x020f40dd])
        chain.ir_scan(2, 0x0e)
        self.assertEqual(transport.instructions, [1023, 0x0e, 1023])
        scan = transport.scans[-1]
        self.assertEqual(len(scan["in"]), 30)
        self.assertEqual(TapTransport.pack(scan["in"]), 1023 | (0x0e << 10) | (1023 << 20))
        self.assertEqual(scan["tms"], [0] * 29 + [1])
        self.assertEqual(transport.state, "idle")

    def test_bypass_offsets_for_first_middle_and_last_devices(self):
        chain, transport = self.connect([0x02b050dd, 0x031820dd, 0x020f40dd])
        for device in (1, 2, 3):
            with self.subTest(device=device):
                chain.ir_scan(device, 0x0c)
                transport.data[device - 1] = (13, 0x1a65)
                self.assertEqual(chain.dr_scan(device, 13, 0x1234), 0x1a65)
                scan = transport.scans[-1]
                self.assertEqual(len(scan["in"]), 15)
                self.assertEqual(TapTransport.pack(scan["in"]), 0x1234 << (device - 1))
                self.assertEqual(scan["tms"], [0] * 14 + [1])

    def test_byte_packing_remainders_and_last_bit(self):
        chain, transport = self.connect()
        chain.ir_scan(1, 0x0c)
        for width in (1, 7, 8, 9, 15, 16, 17, 504, 505, 512, 1017):
            with self.subTest(width=width):
                mask = (1 << width) - 1
                incoming = (int("a563" * ((width + 15) // 16), 16)) & mask
                outgoing = (int("d29e" * ((width + 15) // 16), 16)) & mask
                transport.data[0] = (width, outgoing)
                self.assertEqual(chain.dr_scan(1, width, incoming), outgoing)
                scan = transport.scans[-1]
                self.assertEqual(TapTransport.pack(scan["in"]), incoming)
                self.assertEqual(len(scan["in"]), width)
                self.assertEqual(scan["tms"], [0] * (width - 1) + [1])
                self.assertEqual(transport.state, "idle")
                self.assertEqual(transport.tck, 0)
        self.assertIn(0xff, transport.byte_headers)  # 63-byte read shift.
        self.assertTrue(all(1 <= (header & 63) <= 63 for header in transport.byte_headers))

    def test_exact_byte_scan_reserves_eighth_bit_for_tms_exit(self):
        chain, transport = self.connect()
        chain.ir_scan(1, 0x0c)
        transport.data[0] = (8, 0x81)
        transport.calls = []
        self.assertEqual(chain.dr_scan(1, 8, 0xa5), 0x81)
        self.assertFalse(any(command[0] & 0x80 for command, count in transport.calls))
        scan = transport.scans[-1]
        self.assertEqual(scan["tms"], [0] * 7 + [1])

    def test_reset_and_mismatched_device_require_instruction_selection(self):
        chain, transport = self.connect([0x02b050dd, 0x031820dd])
        with self.assertRaisesRegex(module.JtagError, "requires ir_scan"):
            chain.dr_scan(1, 1, 0)
        chain.ir_scan(1, 0x0c)
        with self.assertRaisesRegex(module.JtagError, "same device"):
            chain.dr_scan(2, 1, 0)
        transport.data[0] = (1, 1)
        self.assertEqual(chain.dr_scan(1, 1, 0), 1)
        self.assertEqual(chain.dr_scan(1, 1, 1), 1)
        chain.reset()
        self.assertEqual(transport.instructions, [None, None])
        self.assertEqual(transport.state, "idle")
        with self.assertRaises(module.JtagError):
            chain.dr_scan(1, 1, 0)

    def test_invalid_scan_arguments_never_send_commands(self):
        chain, transport = self.connect()
        count = len(transport.calls)
        for device in (0, 2, -1, True, "1"):
            with self.subTest(device=device):
                with self.assertRaises(ValueError):
                    chain.ir_scan(device, 0)
                with self.assertRaises(ValueError):
                    chain.dr_scan(device, 1, 0)
        for value in (-1, 1024, True, "0"):
            with self.assertRaises(ValueError):
                chain.ir_scan(1, value)
        for bits, value in ((0, 0), (-1, 0), (True, 0), (2, 4), (2, -1), (2, True)):
            with self.assertRaises(ValueError):
                chain.dr_scan(1, bits, value)
        self.assertEqual(len(transport.calls), count)

    def test_short_response_is_never_used_as_scan_data(self):
        class ShortTransport:
            def exchange(self, commands, read_count):
                return b"" if not read_count else bytes(read_count - 1)
        with self.assertRaisesRegex(module.JtagError, "incomplete"):
            module.JtagChain(ShortTransport())


if __name__ == "__main__":
    unittest.main()
