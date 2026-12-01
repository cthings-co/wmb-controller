# SPDX-License-Identifier: Apache-2.0
"""Configure or display persistent LE-01MQ readings through a local Wirepas sink."""

import argparse
import asyncio
from datetime import datetime, timezone
import logging
import math
import struct

from crccheck.crc import Crc16Modbus
from mbproto import mb_protocol_answers_pb2 as answers
from mbproto import mb_protocol_pb2 as protocol
from mbproto.mb_protocol_iface import MBProto
from pymodbus.client import ModbusFrameGenerator
from pymodbus.framer import FramerType
from wmbc import _is_unicast
from wmbc.routing import add_csma_option, validate_csma_route


# F&F LE-01MQ manual v4.5, section 8.1. Each value spans two input registers.
# One block occupies one global WMB periodic slot. Only named values are decoded.
BLOCKS = (
    ((0, "Voltage (V)"),),
    ((6, "Current (A)"),),
    ((12, "Active power (W)"), (18, "Apparent power (VA)"),
     (24, "Reactive power (var)"), (30, "Power factor")),
    ((36, "Phase angle (degrees)"),),
    ((70, "Frequency (Hz)"),),
    ((72, "Imported active energy (kWh)"), (74, "Exported active energy (kWh)"),
     (76, "Imported reactive energy (kvarh)"), (78, "Exported reactive energy (kvarh)")),
    ((86, "Maximum power demand (W)"),),
    ((342, "Total active energy (kWh)"), (344, "Total reactive energy (kvarh)")),
)


def register_count(block):
    return block[-1][0] - block[0][0] + 2


def measurements(block, unit, frame):
    if len(frame) < 5 or Crc16Modbus.calc(frame[:-2]) != int.from_bytes(frame[-2:], "little"):
        raise ValueError("invalid Modbus RTU length or CRC")
    if frame[0] != unit:
        raise ValueError(f"unexpected Modbus unit {frame[0]}")
    if frame[1] == 0x84 and len(frame) == 5:
        raise ValueError(f"Modbus exception 0x{frame[2]:02x}")
    start = block[0][0]
    size = 2 * register_count(block)
    if block == BLOCKS[2] and frame[2] == 36:
        # The original MQTT profile requests 18 words from 11, ending at 28.
        start, size = 11, 36
        block = block[:-1]  # Power factor at 30 is absent in this profile.
    if frame[1] != 4 or frame[2] != size or len(frame) != size + 5:
        raise ValueError("unexpected FC04 response function or byte count")
    return {name: struct.unpack_from(">f", frame, 3 + 2 * (address - start))[0]
            for address, name in block}


def periodic_answer(codec, payload):
    valid, _, message = codec.decode_response(payload)
    if (valid and message.header == codec.PROTOCOL_HEADER
            and message.version >= 1 and not message.request_id
            and message.cmd == protocol.CMD_MODBUS_PERIODICAL
            and message.payload.WhichOneof("payload_frame") == "payload_answer_frame"):
        return message


async def configure(args, codec, sink):
    generator = ModbusFrameGenerator(framer=FramerType.RTU, slave=args.modbus_addr)
    codec.target_port = args.target_port

    def matches_ack(payload):
        message = periodic_answer(codec, payload)
        if message is None:
            return False
        answer = message.payload.payload_answer_frame
        return (answer.WhichOneof("answer_frame") == "ack_frame" and
                answer.ack_frame.acknowladge in (answers.ACKNOWLADGE_ACK, answers.ACKNOWLADGE_NACK))

    for slot, block in enumerate(BLOCKS, args.first_index):
        rtu = generator.read_input_registers(address=block[0][0], count=register_count(block))
        payload = codec.create_modbus_periodic(slot, args.modbus_interval, rtu)
        try:
            async with asyncio.timeout(args.timeout):
                reply, released = await sink.exchange_with_release(payload, matches_ack, args.timeout)
                answer = periodic_answer(codec, reply.payload).payload.payload_answer_frame
                if answer.ack_frame.acknowladge == answers.ACKNOWLADGE_NACK:
                    raise RuntimeError("WMB rejected the configuration")
                # The device can reply before the local gateway call has returned.
                await asyncio.shield(asyncio.wrap_future(released))
        except TimeoutError as error:
            raise TimeoutError(f"Timed out configuring slot {slot}; check its state before retrying") from error
        except RuntimeError as error:
            raise RuntimeError(f"Could not configure slot {slot}: {error}") from error
        logging.info("WMB acknowledged slot %d", slot)


async def listen(args, codec, sink):
    sink.start_monitoring()
    try:
        while True:
            reply = await sink.async_receive()
            if reply.src != args.dst_addr:
                continue
            message = periodic_answer(codec, reply.payload)
            if message is None:
                continue
            answer = message.payload.payload_answer_frame
            if answer.WhichOneof("answer_frame") != "modbus_response_frame":
                continue
            result = answer.modbus_response_frame
            offset = result.configuration_index - args.first_index
            if result.modbus_port != args.target_port or not 0 <= offset < len(BLOCKS):
                continue
            try:
                values = measurements(BLOCKS[offset], args.modbus_addr, result.modbus_frame)
            except ValueError as error:
                logging.warning("Slot %d: %s", result.configuration_index, error)
                continue
            observed = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            fields = ", ".join(f"{name} = {value:.8g}" for name, value in values.items())
            print(f"{observed} node={reply.src} port={result.modbus_port} unit={args.modbus_addr} "
                  f"slot={result.configuration_index} {fields}", flush=True)
    finally:
        sink.stop_monitoring()


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dst-addr", type=int, required=True, help="WMB unicast node address")
    parser.add_argument("--sink-id", default="sink0", help="Local sink service ID (default: sink0)")
    parser.add_argument("--modbus-addr", type=int, default=1, help="Meter unit address (default: 1)")
    parser.add_argument("--target-port", type=int, choices=(1, 2), default=1)
    parser.add_argument("--modbus-interval", type=int, default=120,
                        help="Polling interval in seconds (default: 120); zero disables these slots")
    parser.add_argument("--first-index", type=int, default=1, help="First of eight global WMB slots (default: 1)")
    parser.add_argument("--protocol-version", type=int, choices=(1, 2, 3), default=3)
    parser.add_argument("--timeout", type=float, default=20, help="Seconds to wait for each slot")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--listen", action="store_true", help="Display periodic readings after setup")
    modes.add_argument("--listen-only", action="store_true",
                       help="Passively display readings from existing jobs on a running sink")
    add_csma_option(parser)
    args = parser.parse_args(argv)
    try:
        validate_csma_route(args.csma_hops, args.dst_addr, [args.sink_id], monitor=args.listen_only)
    except ValueError as error:
        parser.error(str(error))
    if not _is_unicast(args.dst_addr):
        parser.error("--dst-addr must be a WMB unicast address")
    if not 1 <= args.modbus_addr <= 247:
        parser.error("--modbus-addr must be between 1 and 247")
    if not 1 <= args.first_index <= 65 - len(BLOCKS):
        parser.error("--first-index must leave eight slots within 1..64")
    if args.modbus_interval != 0 and not 60 <= args.modbus_interval <= 2592000:
        parser.error("--modbus-interval must be 0 or between 60 and 2592000 seconds")
    if (args.listen or args.listen_only) and args.modbus_interval == 0:
        parser.error("Listening requires enabled polling")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be a finite positive number")
    return args


async def run(args):
    try:
        from wmbc.wmbc import CommandSink, SinkCtrlNoComms, WMBController
    except (OSError, SystemError) as error:
        raise RuntimeError(f"Cannot initialize the Wirepas gateway. Check system D-Bus access. {error}") from error

    codec = MBProto(protocol_version=args.protocol_version)
    try:
        sink = CommandSink(args.dst_addr, WMBController.MB_PROTO_SRC_EP, WMBController.MB_PROTO_DST_EP,
                           command=(args.protocol_version, protocol.CMD_MODBUS_PERIODICAL),
                           sink_ids=[args.sink_id], csma_hops=args.csma_hops)
        if not args.listen_only:
            sink.initialize_sink()
            await configure(args, codec, sink)
        if args.listen or args.listen_only:
            await listen(args, codec, sink)
    except SinkCtrlNoComms as error:
        raise RuntimeError(str(error)) from error


if __name__ == "__main__":
    args = arguments()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass
    except (RuntimeError, ValueError, OSError, SystemError) as error:
        raise SystemExit(str(error))
