#!/usr/bin/env python3
"""Opt-in Mac lifecycle checks against an already-loaded, known echo image.

No programming or flash access. Payloads exclude 0x04 for the teacher echo.
Run with PYTHONPATH=src; use --instances 0 1 for the two-UART fixture.
--backpressure requires an echo application that honors TX flow control;
the teacher echo does not, so use the supplied two-UART fixture for that test.
An outer process timeout should bound failures of native calls themselves.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import platform
import random
import statistics
import threading
import time

from intel_jtag_uart import intel_jtag_uart as UART
from intel_jtag_uart import _macos


def payload(seed, size):
    rng = random.Random(seed)
    alphabet = bytes(i for i in range(256) if i != 4)
    return bytes(rng.choice(alphabet) for _ in range(size))


def echo(uart, expected, timeout=30):
    sent = 0
    received = bytearray()
    deadline = time.monotonic() + timeout
    while len(received) < len(expected):
        if time.monotonic() > deadline:
            raise TimeoutError('echo stalled: accepted={}, received={}'.format(sent, len(received)))
        if sent < len(expected):
            count = uart.write(expected[sent:], flush=False)
            if not 0 <= count <= len(expected) - sent:
                raise AssertionError('invalid accepted prefix')
            sent += count
        data = uart.read()
        if len(received) + len(data) > sent or data != expected[len(received):len(received) + len(data)]:
            raise AssertionError('missing, reordered, duplicate or cross-node bytes at {}'.format(len(received)))
        received.extend(data)
        if not data:
            time.sleep(0.001)
    uart.flush()


def assert_released():
    with _macos._POOL_LOCK:
        if _macos._SESSIONS:
            raise AssertionError('cable session remains after completed close')
    if any(t.name == 'intel-jtag-uart' for t in threading.enumerate()):
        raise AssertionError('scanner remains after completed close')


def lifecycle(cable, device, instances, cycles):
    close_times = []
    canonical = cable
    for cycle in range(cycles):
        connections = []
        try:
            for instance in instances:
                uart = UART(canonical, device, instance)
                connections.append(uart)
                if uart.wait_open() != 0:
                    raise AssertionError('setup failed')
                canonical = uart.get_info()[0]
            with ThreadPoolExecutor(max_workers=len(connections)) as pool:
                futures = [pool.submit(echo, uart, payload(cycle * 1000 + index, 256))
                           for index, uart in enumerate(connections)]
                for future in futures:
                    future.result()
            for index, uart in enumerate(connections):
                started = time.monotonic()
                uart.close()
                uart.close()
                close_times.append(time.monotonic() - started)
                if index + 1 < len(connections):
                    echo(connections[index + 1], payload(100000 + cycle, 32))
        finally:
            # Attempt cleanup for every node even if an earlier close fails.
            errors = []
            for uart in connections:
                try:
                    uart.close()
                except Exception as error:
                    errors.append(error)
            if errors:
                raise RuntimeError('cleanup failed: {}'.format(errors))
        assert_released()
    return {'cycles': cycles, 'instances': instances,
            'close_seconds_median': statistics.median(close_times),
            'close_seconds_max': max(close_times)}


def backpressure(cable, device, instance):
    uart = UART(cable, device, instance)
    expected = payload(20261204, 20000)
    try:
        if uart.wait_open() != 0:
            raise AssertionError('setup failed')
        first = uart.write(expected, flush=False)
        if not 0 < first < len(expected):
            raise AssertionError('expected a partial host-buffer write')
        deadline = time.monotonic() + 30
        while uart.bytes_available() < first:
            if time.monotonic() > deadline:
                raise TimeoutError('RX buffer did not fill')
            time.sleep(0.002)
        second = uart.write(expected[first:], flush=False)
        if second != len(expected) - first:
            raise AssertionError('second prefix was not queued as expected')
        time.sleep(0.1)  # Intentional consumer pause, not a progress-wait heuristic.
        if uart.bytes_available() != first:
            raise AssertionError('RX exceeded its full-buffer bound')
        received = bytearray()
        deadline = time.monotonic() + 30
        while len(received) < len(expected):
            if time.monotonic() > deadline:
                raise TimeoutError('transfer did not resume after draining RX')
            data = uart.read()
            if data != expected[len(received):len(received) + len(data)]:
                raise AssertionError('backpressure echo mismatch at byte {}'.format(len(received)))
            received.extend(data)
            if not data:
                time.sleep(0.001)
        uart.flush()
        return {'bytes': len(received), 'first_accepted': first, 'second_accepted': second}
    finally:
        uart.close()
        assert_released()


def cancel_with_sibling(cable, device, instances):
    """Cancel queued traffic; only the sibling stream must finish losslessly.

    The cancelled node may retain FPGA-side bytes. Run this case last and
    reload the known fixture before further exact-echo checks on that node.
    """
    first = UART(cable, device, instances[0])
    try:
        second = UART(cable, device, instances[1])
        try:
            if first.wait_open() != 0 or second.wait_open() != 0:
                raise AssertionError('setup failed')
            with ThreadPoolExecutor(max_workers=1) as pool:
                sibling = pool.submit(echo, second, payload(303, 4096))
                accepted = first.write(payload(404, 16384), flush=False)
                deadline = time.monotonic() + 10
                while first.bytes_available() == 0:
                    if time.monotonic() > deadline:
                        raise TimeoutError('cancel target never began receiving')
                    time.sleep(0.001)
                handle = first.handle
                with handle.condition:
                    queued = len(handle.tx)
                if queued == 0:
                    raise AssertionError('cancellation stimulus missed pending TX')
                started = time.monotonic()
                first.close()
                duration = time.monotonic() - started
                sibling.result(timeout=30)
            echo(second, b'sibling-survived-close')
            return {'host_accepted': accepted, 'pending_before_close': queued,
                    'close_seconds': duration, 'sibling_bytes': 4096}
        finally:
            second.close()
    finally:
        first.close()
        assert_released()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cable')
    parser.add_argument('--device', type=int, default=-1)
    parser.add_argument('--instances', type=int, nargs='+', default=[0])
    parser.add_argument('--cycles', type=int, default=100)
    parser.add_argument('--backpressure', action='store_true',
                        help='requires an application that honors TX flow control')
    parser.add_argument('--cancel-peer', action='store_true',
                        help='last test; needs two UARTs and may leave bytes on the cancelled node')
    args = parser.parse_args()
    if args.cancel_peer and len(args.instances) < 2:
        parser.error('--cancel-peer requires at least two instances')
    if platform.system() != 'Darwin':
        parser.error('this stress test exercises the macOS backend')
    if not 1 <= args.cycles <= 1000 or len(set(args.instances)) != len(args.instances):
        parser.error('cycles must be 1..1000 and instances must be distinct')
    result = lifecycle(args.cable, args.device, args.instances, args.cycles)
    if args.backpressure:
        result['backpressure'] = backpressure(args.cable, args.device, args.instances[0])
    if args.cancel_peer:
        result['cancel_peer'] = cancel_with_sibling(args.cable, args.device, args.instances)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
