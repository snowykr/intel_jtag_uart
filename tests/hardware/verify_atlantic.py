#!/usr/bin/env python3
"""Verify an already-loaded Atlantic echo design; never programs hardware.

Use --exclude-eot for the teacher echo, whose application terminates on 0x04.
The two-instance fixture echoes every byte. A successful test is specific to
this host, cable and loaded FPGA image, not electrical qualification.
"""
import argparse
import hashlib
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'src'))
from intel_jtag_uart import intel_jtag_uart


def verify(args):
    randomizer = random.Random(20261203)
    alphabet = bytes(value for value in range(256) if not (args.exclude_eot and value == 4))
    payload = (alphabet + bytes(randomizer.choice(alphabet) for _ in range(max(0, args.size - len(alphabet)))))[:args.size]
    uart = intel_jtag_uart(args.cable, args.device, args.instance)
    started = time.monotonic()
    try:
        if uart.wait_open() != 0 or not uart.is_setup_done():
            raise RuntimeError('Atlantic setup failed')
        info = uart.get_info()
        warning = uart.cable_warning()
        uart.scan_thread()  # Automatic-worker mode: must not start a second scanner.
        sent = 0
        received = bytearray()
        deadline = started + args.timeout
        while len(received) < len(payload):
            if time.monotonic() >= deadline:
                raise TimeoutError('sent={}, received={}'.format(sent, len(received)))
            if sent < len(payload):
                accepted = uart.write(payload[sent:], flush=False)
                if not 0 <= accepted <= len(payload) - sent:
                    raise AssertionError('invalid partial write count')
                sent += accepted
            data = uart.read()
            if data:
                offset = len(received)
                if offset + len(data) > sent or data != payload[offset:offset + len(data)]:
                    raise AssertionError('echo mismatch/unsolicited bytes at {}'.format(offset))
                received.extend(data)
            else:
                time.sleep(0.001)
        uart.flush()
        if sent != len(payload):
            raise AssertionError('echo completed before the entire payload was sent')
        elapsed = time.monotonic() - started
        return dict(status='passed', info=info, bytes=len(payload), seconds=elapsed,
                    bytes_per_second=len(payload)/elapsed, cable_warning=warning,
                    exclude_eot=args.exclude_eot, payload_sha256=hashlib.sha256(payload).hexdigest())
    finally:
        uart.close()
        uart.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cable')
    parser.add_argument('--device', type=int, default=-1)
    parser.add_argument('--instance', type=int, default=-1)
    parser.add_argument('--size', type=int, default=4096)
    parser.add_argument('--timeout', type=float, default=120)
    parser.add_argument('--exclude-eot', action='store_true')
    parser.add_argument('--record', type=Path)
    args = parser.parse_args()
    if not 1 <= args.size <= 16 * 1024 * 1024 or not 0 < args.timeout <= 3600:
        parser.error('size must be 1..16777216 and timeout must be >0 and <=3600')
    result = verify(args)
    text = json.dumps(result, indent=2)
    if args.record:
        # Never replace an earlier evidence receipt.
        with args.record.open('x') as stream:
            stream.write(text + '\n')
    print(text)


if __name__ == '__main__':
    main()
