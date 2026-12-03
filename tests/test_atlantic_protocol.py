"""Deterministic wire-contract tests; no libraries, USB devices or hardware."""

import runpy
import unittest
from dataclasses import replace
from pathlib import Path


MODULE = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "src" / "intel_jtag_uart" / "_atlantic.py"
))
Node = MODULE["Node"]
ProtocolError = MODULE["ProtocolError"]
AtlanticLink = MODULE["AtlanticLink"]
discover_nodes = MODULE["discover_nodes"]


class FakeChain:
    def __init__(self, devices=None):
        self.devices = [0x020F30DD] if devices is None else devices
        self.pending = []
        self.calls = []

    def ir_scan(self, device_nr, value):
        self.calls.append(("ir", device_nr, value))

    def dr_scan(self, device_nr, bits, value):
        self.calls.append(("dr", device_nr, bits, value))
        if not self.pending:
            raise AssertionError("Unexpected DR scan: {}".format(self.calls[-1]))
        device, expected_bits, expected_value, response = self.pending.pop(0)
        if (device_nr, bits) != (device, expected_bits):
            raise AssertionError("Unexpected device/width: {}".format(self.calls[-1]))
        if expected_value is not None and value != expected_value:
            raise AssertionError("Unexpected outgoing value: {}".format(self.calls[-1]))
        if isinstance(response, Exception):
            raise response
        return response

    def expect(self, device, bits, value, response=0):
        self.pending.append((device, bits, value, response))

    def word(self, device, word):
        for offset in range(0, 32, 4):
            self.expect(device, 4, 0, (word >> offset) & 15)

    def hub(self, records, width=5, manufacturer=0x6E, version=1, device=1):
        self.expect(device, 64, 0)
        self.word(device, (version << 27) | (len(records) << 19)
                  | (manufacturer << 8) | width)
        for record in records:
            self.word(device, record)


def node_record(instance=0, node_type=0x80, manufacturer=0x6E, version=1):
    return ((version << 27) | (node_type << 19)
            | (manufacturer << 8) | instance)


def endpoint():
    return Node(device_nr=1, instance_nr=47, address=2, vir_width=5,
                total_vir_width=7, version=1, idcode=0x4006E)


def wire_response(slots, delay=3, marker=True):
    response = int(marker)
    for index, slot in enumerate(slots):
        response |= slot << (1 + index * 10)
    return response << delay


class DiscoveryTests(unittest.TestCase):
    def assert_error(self, code, function, *args, **kwargs):
        with self.assertRaises(ProtocolError) as raised:
            function(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        self.assertEqual(raised.exception.message, str(raised.exception))

    def test_nibble_scans_and_instance_is_not_address(self):
        chain = FakeChain()
        chain.hub([node_record(instance=9, node_type=8),
                   node_record(instance=47)], width=5)
        nodes = discover_nodes(chain, instance_nr=47)
        self.assertEqual(nodes, [endpoint()])
        self.assertEqual(nodes[0].manufacturer, 0x6E)
        self.assertEqual(nodes[0].node_type, 0x80)
        self.assertEqual(chain.calls[:3], [("ir", 1, 0x0E),
                                         ("dr", 1, 64, 0), ("ir", 1, 0x0C)])
        self.assertEqual(len(chain.calls[3:]), 24)
        self.assertTrue(all(call[2:4] == (4, 0) for call in chain.calls[3:]))
        self.assertFalse(chain.pending)

    def test_original_image_node_record_matches_native_identifier(self):
        chain = FakeChain()
        chain.hub([0x0C006E00], width=4)
        node = discover_nodes(chain)[0]
        self.assertEqual(node, Node(1, 0, 1, 4, 5, 1, 0x4006E))
        self.assertEqual((node.manufacturer, node.node_type), (110, 128))

    def test_original_two_instance_records_use_wire_instances_not_jdi(self):
        # The fixture requested JDI instances 3/7; the physical hub reports 0/1.
        chain = FakeChain()
        chain.hub([0x0C006E00, 0x0C006E01], width=4)
        nodes = discover_nodes(chain)
        self.assertEqual([(node.instance_nr, node.address) for node in nodes],
                         [(0, 1), (1, 2)])

    def test_broken_transport_error_is_not_reclassified_or_skipped(self):
        chain = FakeChain([0x123, 0x456])
        error = ProtocolError(-5, "Transport disconnected")
        chain.expect(1, 64, 0, error)
        with self.assertRaises(ProtocolError) as raised:
            discover_nodes(chain)
        self.assertIs(raised.exception, error)
        self.assertFalse(any(call[1] == 2 for call in chain.calls))

    def test_all_matching_instances_and_devices_are_returned(self):
        chain = FakeChain([0x123, 0x456])
        chain.hub([node_record(instance=0), node_record(instance=5)], device=1)
        chain.hub([node_record(instance=5)], device=2)
        nodes = discover_nodes(chain)
        self.assertEqual([(n.device_nr, n.instance_nr, n.address) for n in nodes],
                         [(1, 0, 1), (1, 5, 2), (2, 5, 1)])
        self.assertEqual([n.total_vir_width for n in nodes], [7, 7, 6])

    def test_explicit_device_does_not_scan_others(self):
        chain = FakeChain([0x123, 0x456])
        chain.hub([node_record(instance=7)], device=2)
        self.assertEqual(discover_nodes(chain, 2, 7)[0].device_nr, 2)
        self.assertTrue(all(call[1] == 2 for call in chain.calls))

    def test_wrong_node_manufacturer_and_generic_virtual_jtag_do_not_match(self):
        chain = FakeChain()
        chain.hub([node_record(manufacturer=0x6F), node_record(node_type=8)])
        self.assert_error(-8, discover_nodes, chain)

    def test_native_identifier_matches_exactly_not_just_manufacturer(self):
        chain = FakeChain()
        chain.hub([node_record(node_type=0x81), node_record(node_type=0)])
        self.assert_error(-8, discover_nodes, chain)

    def test_supported_version_only(self):
        for version in (0, 2, 31):
            with self.subTest(version=version):
                chain = FakeChain()
                chain.hub([node_record(version=version)])
                self.assert_error(-9, discover_nodes, chain)

    def test_supported_node_survives_unrelated_unsupported_version(self):
        chain = FakeChain()
        chain.hub([node_record(instance=1, version=2), node_record(instance=2)])
        self.assertEqual([n.instance_nr for n in discover_nodes(chain)], [2])

    def test_instance_filter_applies_before_version_error(self):
        chain = FakeChain()
        chain.hub([node_record(instance=1, version=2)])
        self.assert_error(-8, discover_nodes, chain, instance_nr=2)

    def test_wrong_hub_manufacturer_is_incompatible(self):
        chain = FakeChain()
        chain.hub([], manufacturer=0x6F)
        self.assert_error(-9, discover_nodes, chain)

    def test_zero_and_all_ones_hub_are_incompatible(self):
        for word in (0, 0xFFFFFFFF):
            with self.subTest(word=word):
                chain = FakeChain()
                chain.expect(1, 64, 0)
                chain.word(1, word)
                self.assert_error(-9, discover_nodes, chain)
                self.assertFalse(chain.pending)

    def test_empty_hub_is_not_corrupt_and_needs_no_node_scans(self):
        chain = FakeChain()
        chain.hub([], width=0)
        self.assert_error(-8, discover_nodes, chain)
        self.assertFalse(chain.pending)
        self.assertEqual(len(chain.calls), 11)

    def test_invalid_widths_stop_before_node_scans(self):
        for width in (0, 64, 255):
            with self.subTest(width=width):
                chain = FakeChain()
                chain.expect(1, 64, 0)
                chain.word(1, (1 << 27) | (1 << 19) | (0x6E << 8) | width)
                self.assert_error(-9, discover_nodes, chain)
                self.assertFalse(chain.pending)

    def test_largest_supported_total_width(self):
        chain = FakeChain()
        chain.hub([node_record()], width=63)
        node = discover_nodes(chain)[0]
        self.assertEqual((node.vir_width, node.total_vir_width), (63, 64))

    def test_maximum_node_count_uses_eight_address_bits(self):
        chain = FakeChain()
        chain.hub([node_record(instance=0, node_type=8)] * 254
                  + [node_record(instance=255)], width=56)
        node = discover_nodes(chain)[0]
        self.assertEqual((node.address, node.instance_nr, node.total_vir_width),
                         (255, 255, 64))
        self.assertFalse(chain.pending)

    def test_invalid_node_records_are_incompatible(self):
        for record in (0, 0xFFFFFFFF):
            with self.subTest(record=record):
                chain = FakeChain()
                chain.hub([record])
                self.assert_error(-9, discover_nodes, chain)

    def test_invalid_hub_can_be_skipped_for_another_device(self):
        chain = FakeChain([0x123, 0x456])
        chain.hub([], manufacturer=0x6F, device=1)
        chain.hub([node_record()], device=2)
        self.assertEqual(discover_nodes(chain)[0].device_nr, 2)

    def test_final_error_preserves_invalid_hub_diagnostic(self):
        chain = FakeChain([0x123, 0x456])
        chain.hub([], manufacturer=0x6F, device=1)
        chain.hub([], device=2)
        with self.assertRaises(ProtocolError) as raised:
            discover_nodes(chain)
        self.assertEqual(raised.exception.code, -9)
        self.assertIn("Device 1", str(raised.exception))
        self.assertIn("SLD hub", str(raised.exception))

    def test_no_match_and_invalid_selectors(self):
        for device, instance in ((0, -1), (-2, -1), (2, -1), (-1, -2), (-1, 256)):
            with self.subTest(device=device, instance=instance):
                chain = FakeChain()
                self.assert_error(-8, discover_nodes, chain, device, instance)
                self.assertFalse(chain.calls)
        chain = FakeChain()
        chain.hub([node_record(instance=8)])
        self.assert_error(-8, discover_nodes, chain, instance_nr=9)

    def test_empty_physical_chain_is_communication_error(self):
        self.assert_error(-5, discover_nodes, FakeChain([]))
        self.assert_error(-5, discover_nodes, FakeChain([]), device_nr=1)

    def test_selectors_require_integers_not_booleans(self):
        for value in (True, 1.0, "1", None):
            with self.subTest(value=value):
                with self.assertRaises(TypeError):
                    discover_nodes(FakeChain(), device_nr=value)
                with self.assertRaises(TypeError):
                    discover_nodes(FakeChain(), instance_nr=value)

    def test_malformed_nibble_response_is_rejected(self):
        for value in (-1, 16, True, None):
            with self.subTest(value=value):
                chain = FakeChain()
                chain.expect(1, 64, 0)
                chain.expect(1, 4, 0, value)
                self.assert_error(-9, discover_nodes, chain)


class AtlanticLinkTests(unittest.TestCase):
    def queue_setup(self, chain, fifo=0x44, delay=3, marker=None):
        chain.expect(1, 7, 2 << 5)
        marker = (1 << delay) if marker is None else marker
        chain.expect(1, 128, 9, marker)
        if (isinstance(marker, bool) or not isinstance(marker, int)
                or not 0 < marker < (1 << 128)):
            return
        delay = (marker & -marker).bit_length() - 1
        if delay == 0:
            return
        chain.expect(1, 7, (2 << 5) | 1)
        chain.expect(1, 8 + delay - 1, 0, fifo << (delay - 1))
        chain.expect(1, 7, 2 << 5)

    def ready_link(self, fifo=0x44, delay=3):
        chain = FakeChain()
        link = AtlanticLink(chain, endpoint())
        self.queue_setup(chain, fifo, delay)
        link.setup()
        chain.calls.clear()
        return chain, link

    def queue_exchange(self, chain, slots, responses=None, delay=3,
                       status=0, outgoing=None, marker=True):
        chain.expect(1, 7, 2 << 5)
        if responses is None:
            responses = [0] * slots
        chain.expect(1, 1 + slots * 10 + delay, outgoing,
                     wire_response(responses, delay, marker))
        if marker:
            chain.expect(1, delay + 4, 9, (status << (delay + 1)) | (1 << delay))

    def data_scan(self, chain):
        return [call for call in chain.calls if call[0] == "dr"][1]

    def test_constructor_never_scans_hardware(self):
        chain = FakeChain()
        link = AtlanticLink(chain, endpoint())
        self.assertFalse(chain.calls)
        self.assertFalse(link.setup_done)
        self.assertEqual((link.tx_fifo_size, link.rx_fifo_size), (0, 0))
        self.assertIsNone(link.last_status)

    def test_invalid_constructor_node_is_rejected_without_io(self):
        for changes in ({"version": 2}, {"idcode": 0x406E}, {"address": 0},
                        {"address": 4}, {"vir_width": 0}, {"total_vir_width": 65},
                        {"total_vir_width": 5}, {"device_nr": 2}):
            with self.subTest(changes=changes):
                chain = FakeChain()
                with self.assertRaises(ProtocolError):
                    AtlanticLink(chain, replace(endpoint(), **changes))
                self.assertFalse(chain.calls)

    def test_setup_trains_delay_then_reads_aligned_fifo_and_returns_to_data(self):
        chain, link = self.ready_link(fifo=0xA3, delay=9)
        self.assertTrue(link.setup_done)
        self.assertEqual((link.tx_fifo_size, link.rx_fifo_size, link.delay),
                         (8, 1024, 9))
        self.assertFalse(chain.pending)
        # Observe the entire setup sequence independently of exchange.
        chain = FakeChain()
        self.queue_setup(chain, fifo=0xA3, delay=9)
        AtlanticLink(chain, endpoint()).setup()
        self.assertEqual(chain.calls, [
            ("ir", 1, 0x0E), ("dr", 1, 7, 64), ("ir", 1, 0x0C),
            ("dr", 1, 128, 9), ("ir", 1, 0x0E), ("dr", 1, 7, 65),
            ("ir", 1, 0x0C), ("dr", 1, 16, 0),
            ("ir", 1, 0x0E), ("dr", 1, 7, 64), ("ir", 1, 0x0C)])

    def test_parent_observed_physical_descriptors_and_host_fifo_directions(self):
        # Original FPGA FIFO TX/RX exponents 6/6, 4/5, 6/7 respectively.
        for raw, host_tx, host_rx in ((0xCC, 64, 64),
                                      (0x8A, 32, 16), (0xCE, 128, 64)):
            with self.subTest(raw=raw):
                chain = FakeChain()
                link = AtlanticLink(chain, endpoint())
                chain.expect(1, 7, 64)
                chain.expect(1, 128, 9, 1 << 2)
                chain.expect(1, 7, 65)
                chain.expect(1, 9, 0, raw)
                chain.expect(1, 7, 64)
                link.setup()
                self.assertEqual((link.tx_fifo_size, link.rx_fifo_size, link.delay),
                                 (host_tx, host_rx, 2))
                self.assertTrue(link.setup_done)
                self.assertFalse(chain.pending)
                self.assertEqual(chain.calls[-1], ("ir", 1, 0x0C))

    def test_pipeline_scan_preserves_high_descriptor_bit_and_ignores_padding(self):
        for delay in (2, 5, 9):
            with self.subTest(delay=delay):
                chain = FakeChain()
                link = AtlanticLink(chain, endpoint())
                pipeline = delay - 1
                chain.expect(1, 7, 64)
                chain.expect(1, 128, 9, 1 << delay)
                chain.expect(1, 7, 65)
                # 0xe3 needs bit 7, lost by an unextended eight-bit scan.
                chain.expect(1, 8 + pipeline, 0,
                             (0xE3 << pipeline) | ((1 << pipeline) - 1))
                chain.expect(1, 7, 64)
                link.setup()
                self.assertEqual((link.tx_fifo_size, link.rx_fifo_size),
                                 (8, 1 << 14))
                self.assertFalse(chain.pending)

    def test_fifo_nibbles_are_directional_exponents_including_zero(self):
        for exponent in range(16):
            with self.subTest(exponent=exponent):
                _, link = self.ready_link(fifo=((15 - exponent) << 4) | exponent)
                self.assertEqual(link.tx_fifo_size, 1 << exponent)
                self.assertEqual(link.rx_fifo_size, 1 << (15 - exponent))

    def test_malformed_fifo_response_leaves_setup_incomplete(self):
        for fifo in (-1, 1 << 10, True, None):
            with self.subTest(fifo=fifo):
                chain = FakeChain()
                link = AtlanticLink(chain, endpoint())
                chain.expect(1, 7, 64)
                chain.expect(1, 128, 9, 1 << 3)
                chain.expect(1, 7, 65)
                chain.expect(1, 10, 0, fifo)
                with self.assertRaises(ProtocolError) as raised:
                    link.setup()
                self.assertEqual(raised.exception.code, -5)
                self.assertFalse(link.setup_done)
                self.assertFalse(chain.pending)

    def test_delay_is_lowest_set_bit_not_highest(self):
        chain = FakeChain()
        link = AtlanticLink(chain, endpoint())
        self.queue_setup(chain, marker=(1 << 17) | (1 << 4))
        link.setup()
        self.assertEqual(link.delay, 4)

    def test_delay_edge_values(self):
        for delay in (1, 127):
            with self.subTest(delay=delay):
                chain, link = self.ready_link(delay=delay)
                self.queue_exchange(chain, 1, delay=delay)
                self.assertEqual(link.exchange(b"", 0), (0, b""))
                self.assertEqual(link.delay, delay)

    def test_missing_and_out_of_range_setup_markers_leave_setup_incomplete(self):
        for marker in (0, 1, 1 << 128, -1, True):
            with self.subTest(marker=marker):
                chain = FakeChain()
                link = AtlanticLink(chain, endpoint())
                self.queue_setup(chain, marker=marker)
                with self.assertRaises(ProtocolError) as raised:
                    link.setup()
                self.assertEqual(raised.exception.code, -5)
                self.assertFalse(link.setup_done)
                self.assertIsNone(link.delay)
                self.assertEqual((link.tx_fifo_size, link.rx_fifo_size), (0, 0))

    def test_failed_retraining_clears_previous_setup(self):
        chain, link = self.ready_link()
        self.queue_setup(chain, marker=0)
        with self.assertRaises(ProtocolError):
            link.setup()
        self.assertFalse(link.setup_done)
        with self.assertRaises(ProtocolError):
            link.exchange(b"a", 1)

    def test_exchange_requires_explicit_setup(self):
        chain = FakeChain()
        link = AtlanticLink(chain, endpoint())
        with self.assertRaises(ProtocolError) as raised:
            link.exchange(b"a", 1)
        self.assertEqual(raised.exception.code, -5)
        self.assertFalse(chain.calls)

    def test_reads_are_last_slots_writes_first_and_padding_is_zero(self):
        chain, link = self.ready_link()
        # Three writes, one read: only the third slot can consume RX.
        self.queue_exchange(chain, 3,
                            responses=[1 | (0xAA << 2), 1 | (0xBB << 2), 1],
                            status=5)
        self.assertEqual(link.exchange(b"\x00\xff\x80", 1), (3, b"\x00"))
        _, _, bits, outgoing = self.data_scan(chain)
        self.assertEqual(bits, 34)
        self.assertEqual(outgoing & 1, 1)
        self.assertEqual([(outgoing >> (1 + 10 * i)) & 0x3FF for i in range(3)],
                         [2, 2 | (255 << 2), 3 | (128 << 2)])
        self.assertEqual(outgoing >> 31, 0)
        self.assertEqual(link.last_status, 5)
        self.assertFalse(chain.pending)

    def test_more_reads_than_writes_and_binary_data(self):
        chain, link = self.ready_link()
        self.queue_exchange(chain, 3, responses=[1, 1 | (255 << 2), 1 | (128 << 2)])
        self.assertEqual(link.exchange(b"\x00", 3), (1, b"\x00\xff\x80"))
        outgoing = self.data_scan(chain)[3]
        self.assertEqual([(outgoing >> (1 + 10 * i)) & 0x3FF for i in range(3)],
                         [3, 1, 1])

    def test_parent_observed_delay_two_write_then_read_frames(self):
        chain, link = self.ready_link(fifo=0x66, delay=2)
        chain.expect(1, 7, 64)
        chain.expect(1, 13, 0x20D, 0x9 << 2)
        chain.expect(1, 6, 9, 5 << 3)
        self.assertEqual(link.exchange(b"A", 0), (1, b""))
        self.assertEqual(link.last_status, 5)
        chain.expect(1, 7, 64)
        chain.expect(1, 13, 3, 0x20B << 2)
        chain.expect(1, 6, 9, 4 << 3)
        self.assertEqual(link.exchange(b"", 1), (0, b"A"))
        self.assertEqual(link.last_status, 4)
        self.assertFalse(chain.pending)

    def test_invalid_read_slots_do_not_become_null_bytes(self):
        chain, link = self.ready_link()
        self.queue_exchange(chain, 3, responses=[0xFF << 2, 1, 0x80 << 2])
        self.assertEqual(link.exchange(b"", 3), (0, b"\x00"))

    def test_zero_read_capacity_never_enables_or_returns_rx(self):
        chain, link = self.ready_link()
        self.queue_exchange(chain, 2, responses=[1 | (65 << 2), 1 | (66 << 2)])
        self.assertEqual(link.exchange(b"AB", 0), (2, b""))
        outgoing = self.data_scan(chain)[3]
        self.assertFalse(outgoing & (1 << 1))
        self.assertFalse(outgoing & (1 << 11))

    def test_empty_exchange_polls_one_slot_without_consuming_data(self):
        chain, link = self.ready_link()
        self.queue_exchange(chain, 1, responses=[1 | (255 << 2)], outgoing=1, status=1)
        self.assertEqual(link.exchange(b"", 0), (0, b""))
        self.assertEqual(link.last_status, 1)

    def test_batch_is_bounded_to_256_slots(self):
        chain, link = self.ready_link(fifo=0xFF)
        self.queue_exchange(chain, 256)
        self.assertEqual(link.exchange(b"a" * 1000, 1000), (256, b""))
        self.assertEqual(self.data_scan(chain)[2], 2564)
        self.assertFalse(chain.pending)

    def test_each_direction_is_bounded_by_its_own_fifo(self):
        chain, link = self.ready_link(fifo=0x12)
        self.queue_exchange(chain, 4, responses=[0, 0, 1 | (65 << 2), 1 | (66 << 2)])
        self.assertEqual(link.exchange(b"abcdef", 9), (4, b"AB"))
        outgoing = self.data_scan(chain)[3]
        self.assertEqual([(outgoing >> (1 + 10 * i)) & 1 for i in range(4)],
                         [0, 0, 1, 1])

    def test_no_overflow_status_accepts_all_even_if_slot_has_marker(self):
        chain, link = self.ready_link()
        self.queue_exchange(chain, 3, responses=[2, 2, 2], status=5)
        self.assertEqual(link.exchange(b"abc", 0), (3, b""))

    def test_single_write_overflow_accepts_zero(self):
        chain, link = self.ready_link()
        self.queue_exchange(chain, 1, status=2)
        self.assertEqual(link.exchange(b"a", 0), (0, b""))
        self.assertEqual(link.last_status, 2)

    def test_native_overflow_marker_positions_define_accepted_prefix(self):
        for marker_index, expected in ((1, 0), (2, 1), (3, 2), (None, 3)):
            with self.subTest(marker_index=marker_index):
                chain, link = self.ready_link()
                slots = [0] * 4
                if marker_index is not None:
                    slots[marker_index] = 2
                self.queue_exchange(chain, 4, responses=slots, status=2)
                self.assertEqual(link.exchange(b"abcd", 0), (expected, b""))

    def test_first_overflow_marker_wins_and_slot_zero_is_not_acknowledgment(self):
        chain, link = self.ready_link()
        self.queue_exchange(chain, 4, responses=[2, 0, 2, 2], status=2)
        self.assertEqual(link.exchange(b"abcd", 0), (1, b""))

    def test_rejected_suffix_can_be_resubmitted_without_silent_loss(self):
        chain, link = self.ready_link()
        data = b"\x00\xffAB"
        self.queue_exchange(chain, 4, responses=[0, 0, 2, 0], status=2)
        accepted, _ = link.exchange(data, 0)
        self.assertEqual(accepted, 1)
        chain.calls.clear()
        self.queue_exchange(chain, 3)
        self.assertEqual(link.exchange(data[accepted:], 0), (3, b""))
        outgoing = self.data_scan(chain)[3]
        self.assertEqual([(outgoing >> (3 + 10 * i)) & 255 for i in range(3)],
                         [255, 65, 66])

    def test_overflow_status_with_no_writes_never_returns_negative_count(self):
        chain, link = self.ready_link()
        self.queue_exchange(chain, 2, status=2)
        self.assertEqual(link.exchange(b"", 2), (0, b""))

    def test_all_status_bits_are_exposed_without_fabricated_errors(self):
        for status in range(8):
            with self.subTest(status=status):
                chain, link = self.ready_link()
                self.queue_exchange(chain, 1, status=status)
                self.assertEqual(link.exchange(b"", 0), (0, b""))
                self.assertEqual(link.last_status, status)

    def test_missing_response_marker_is_communication_error(self):
        chain, link = self.ready_link()
        self.queue_exchange(chain, 1, marker=False)
        with self.assertRaises(ProtocolError) as raised:
            link.exchange(b"a", 0)
        self.assertEqual(raised.exception.code, -5)
        self.assertIsNone(link.last_status)
        self.assertFalse(chain.pending)

    def test_invalid_status_response_is_communication_error(self):
        chain, link = self.ready_link()
        chain.expect(1, 7, 64)
        chain.expect(1, 14, None, 1 << 3)
        chain.expect(1, 7, 9, 1 << 7)
        with self.assertRaises(ProtocolError) as raised:
            link.exchange(b"a", 0)
        self.assertEqual(raised.exception.code, -5)
        self.assertIsNone(link.last_status)

    def test_integer_and_bytes_validation_never_scans(self):
        chain, link = self.ready_link()
        for data in ("abc", bytearray(b"abc"), None):
            with self.subTest(data=data):
                with self.assertRaises(TypeError):
                    link.exchange(data, 1)
        for capacity in (True, 1.5, "1", None):
            with self.subTest(capacity=capacity):
                with self.assertRaises(TypeError):
                    link.exchange(b"", capacity)
        with self.assertRaises(ValueError):
            link.exchange(b"", -1)
        self.assertFalse(chain.calls)


if __name__ == "__main__":
    unittest.main()
