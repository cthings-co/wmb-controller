# SPDX-License-Identifier: Apache-2.0
import asyncio
import contextlib
from datetime import datetime, timezone
import io
import struct
import sys
import unittest
from unittest.mock import patch

from crccheck.crc import Crc16Modbus
from mbproto import mb_protocol_answers_pb2 as answers
from mbproto import mb_protocol_pb2 as protocol
from mbproto.mb_protocol_iface import MBProto

from examples import le_01mq_continuous as example
from test_network_reset import FakeGateway, GatewayResult, controller


class LE01MQTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gateway = FakeGateway()
        self.enterContext(patch.object(controller.Gateway, "_instance", self.gateway))
        self.args = example.arguments(["--dst-addr", "22", "--sink-id", "custom", "--target-port", "2",
                                       "--first-index", "57", "--timeout", "2"])
        self.codec = MBProto(protocol_version=2)
        self.cmd = protocol.CMD_MODBUS_PERIODICAL
        self.sink = controller.CommandSink(22, 77, 66, command=(2, self.cmd), sink_ids=["custom"])

    def emit(self, message, source=22, endpoint=66, sink_id="custom"):
        self.gateway.on_data_received(sink_id, 0, source, 0, endpoint, 77, 0, 0, 1,
                                      self.codec._add_crc(message.SerializeToString()))

    def ack(self, value):
        message = protocol.MbMessage(header=0x47, version=2, cmd=self.cmd)
        message.payload.payload_answer_frame.ack_frame.acknowladge = value
        self.emit(message)

    def reading(self, frame, port=2, slot=57, **route):
        message = protocol.MbMessage(header=0x47, version=2, cmd=self.cmd)
        result = message.payload.payload_answer_frame.modbus_response_frame
        result.modbus_port = port
        result.configuration_index = slot
        result.modbus_frame = frame
        self.emit(message, **route)

    async def test_persistent_slot_requests_and_disable(self):
        def replies():
            # Unsolicited results share the same command and endpoints as the ACK.
            self.reading(bytes.fromhex("01 04 04 43 6b 18 92 14 71"))
            self.ack(answers.ACKNOWLADGE_ACK)

        self.gateway.inject = replies
        ranges = [(0, 2), (6, 2), (12, 20), (36, 2), (70, 2), (72, 8), (86, 2), (342, 4)]
        for interval in (120, 0):
            self.gateway.sent.clear()
            self.args.modbus_interval = interval
            await example.configure(self.args, self.codec, self.sink)
            self.assertEqual(len(self.gateway.sent), 8)
            for slot, (payload, (start, count)) in enumerate(zip(self.gateway.sent, ranges), 57):
                valid, _, msg = self.codec.decode_response(payload)
                self.assertTrue(valid)
                self.assertEqual(msg.cmd, self.cmd)
                job = msg.payload.payload_cmd_frame.modbus_periodical_frame
                self.assertEqual((job.modbus_port, job.configuration_index, job.interval), (2, slot, interval))
                body = struct.pack(">BBHH", 1, 4, start, count)
                self.assertEqual(job.modbus_frame, body + Crc16Modbus.calc(body).to_bytes(2, "little"))

    async def test_nack_and_timeout_stop_without_sending_the_remaining_slots(self):
        for fail_with, exception in ((answers.ACKNOWLADGE_NACK, RuntimeError), (None, TimeoutError)):
            self.gateway.sent.clear()
            self.args.timeout = .15

            def replies():
                if len(self.gateway.sent) == 1:
                    self.ack(answers.ACKNOWLADGE_ACK)
                elif fail_with is not None:
                    self.ack(fail_with)

            self.gateway.inject = replies
            with self.assertRaisesRegex(exception, "slot 58"):
                await example.configure(self.args, self.codec, self.sink)
            self.assertEqual(len(self.gateway.sent), 2)

    async def test_passive_listener_filters_uplinks_and_prints_dated_voltage(self):
        frame = bytes.fromhex("01 04 04 43 6b 18 92 14 71")
        observed = datetime(2026, 11, 6, 13, 47, 44, 903000, tzinfo=timezone.utc)
        self.args.listen_only = True
        with (contextlib.redirect_stdout(io.StringIO()) as output, patch.dict(sys.modules, {"wmbc.wmbc": controller}),
              patch.object(self.gateway, "write_config") as configure, patch.object(example, "datetime") as clock):
            clock.now.return_value = observed
            listener = asyncio.create_task(example.run(self.args))
            await asyncio.sleep(0)
            try:
                self.ack(answers.ACKNOWLADGE_ACK)
                for other in ({"source": 21}, {"endpoint": 247}, {"sink_id": "other"},
                              {"port": 1}, {"slot": 56}):
                    self.reading(frame, **other)
                self.reading(frame)
                async with asyncio.timeout(1):
                    while not output.getvalue():
                        if listener.done():
                            await listener
                        await asyncio.sleep(.001)
            finally:
                listener.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await listener
        configure.assert_not_called()
        self.assertFalse(self.gateway.sent)
        clock.now.assert_called_once_with(timezone.utc)
        self.assertEqual(output.getvalue(), "2026-11-06T13:47:44.903+00:00 node=22 port=2 unit=1 "
                         "slot=57 Voltage (V) = 235.09598\n")

    async def test_gateway_rejection_identifies_slot(self):
        self.gateway.gateway_result = GatewayResult.GW_RES_ACCESS_DENIED
        with self.assertRaisesRegex(RuntimeError, r"slot 57.*GW_RES_ACCESS_DENIED"):
            await example.configure(self.args, self.codec, self.sink)
        self.assertEqual(len(self.gateway.sent), 1)

    def test_grouped_power_uses_the_documented_offsets(self):
        data = bytearray(40)
        for offset, value in ((0, 1.5), (12, 2.5), (24, -.25), (36, .5)):
            struct.pack_into(">f", data, offset, value)
        body = bytes((7, 4, len(data))) + data
        frame = body + Crc16Modbus.calc(body).to_bytes(2, "little")
        self.assertEqual(list(example.measurements(example.BLOCKS[2], 7, frame).values()),
                         [1.5, 2.5, -.25, .5])
        with self.assertRaisesRegex(ValueError, "CRC"):
            example.measurements(example.BLOCKS[2], 7, frame[:-1] + bytes([frame[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, "exception 0x0b"):
            example.measurements(example.BLOCKS[0], 1, bytes.fromhex("01 84 0b 02 c7"))

    def test_decodes_power_from_existing_mqtt_jobs(self):
        recorded = bytes.fromhex("01 04 24 00 00 40 99 ed 3e 00 00 00 00 00 00 00 00 42 06 ba df "
                                 "00 00 00 00 00 00 00 00 c2 05 56 3a 00 00 00 00 00 00 ad 30")
        result = example.measurements(example.BLOCKS[2], 1, recorded)
        self.assertEqual(list(result), ["Active power (W)", "Apparent power (VA)", "Reactive power (var)"])
        for value, expected in zip(result.values(), (4.81021023, 33.6824913, -33.3342056)):
            self.assertAlmostEqual(value, expected, places=6)

    def test_invalid_configuration_rejected_before_gateway_access(self):
        for args in (["--first-index", "58"], ["--modbus-interval", "2"], ["--modbus-addr", "248"],
                     ["--modbus-interval", "0", "--listen"], ["--listen", "--listen-only"],
                     ["--dst-addr", "4294967295"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                example.arguments(["--dst-addr", "22", *args])
