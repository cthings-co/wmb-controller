"""Protocol tests with a fake sink; no gateway, D-Bus or radio is required."""
import asyncio
import importlib
import sys
import types
import unittest
from unittest.mock import patch

from mbproto.mb_protocol_iface import MBProto
from mbproto import mb_protocol_pb2 as protocol


class FakeSink:
    instances = []
    DEFAULT_QOS = DEFAULT_DELAY_MS = 0
    MAX_HOP_LIMIT = 15

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.sent = []
        self.sink_id = "sink0"
        self.available = [self]
        self.sink_manager = types.SimpleNamespace(get_sinks=lambda: self.available)
        self.instances.append(self)

    def send_data(self, dst, src_ep, dst_ep, qos, delay, payload, unack, hops):
        assert (dst, src_ep, dst_ep, qos, delay, unack, hops) == (22, 77, 66, 0, 0, False, 15)
        self.sent.append(payload)


sink_module = types.ModuleType('wsctrl.sink_ctrl')
sink_module.SinkController = FakeSink
sink_module.Nbor = object
with patch.dict(sys.modules, {'wsctrl': types.ModuleType('wsctrl'),
                              'wsctrl.exceptions': types.SimpleNamespace(SinkCtrlNoComms=ConnectionError),
                              'wsctrl.sink_ctrl': sink_module}):
    controller = importlib.import_module('wmbc.wmbc')
    cli = importlib.import_module('wmbc.__main__')


class NetworkResetTests(unittest.TestCase):
    def setUp(self):
        FakeSink.instances.clear()

    def test_v2_network_reset_and_endpoints(self):
        client = controller.WMBController(cmd='network_reset', dst_addr=22)
        client.send_command()
        sink = FakeSink.instances[-1]
        self.assertEqual(sink.args, (22, 77, 66))
        self.assertEqual(len(sink.sent), 1)
        ok, error, message = MBProto().decode_response(sink.sent[0])
        self.assertTrue(ok, error)
        self.assertEqual((message.version, message.cmd), (2, protocol.CMD_NETWORK_RESET))
        self.assertEqual(message.payload.payload_cmd_frame.WhichOneof('cmd_frame'),
                         'empty_frame')

    def test_missing_transmit_route_and_recovery(self):
        client = controller.WMBController(cmd="diag", dst_addr=22, sink_ids=["left", "right"])
        sink = FakeSink.instances[-1]
        with self.assertRaisesRegex(RuntimeError, "No selected transmit sink"):
            client.send_command()
        with self.assertRaisesRegex(RuntimeError, "No selected transmit sink"):
            asyncio.run(client.run(quit=True))
        self.assertFalse(sink.sent)
        sink.sink_id = "right"
        client.send_command()
        self.assertEqual(len(sink.sent), 1)

    def test_v1_diagnostics_and_reset_guard(self):
        client = controller.WMBController(cmd='diag', dst_addr=22, protocol_version=1)
        client.send_command()
        ok, error, message = MBProto().decode_response(FakeSink.instances[-1].sent[0])
        self.assertTrue(ok, error)
        self.assertEqual((message.version, message.cmd), (1, protocol.CMD_DIAGNOSTICS))
        with self.assertRaises(ValueError):
            controller.WMBController(cmd='network_reset', dst_addr=22, protocol_version=1)
        self.assertFalse(FakeSink.instances[-1].sent)

    def test_reset_requires_unicast_before_constructing_sink(self):
        for address in (None, True, -1, 0, 0x80000000, 0x80FFFFFF,
                        0xFFFFFFFE, 0xFFFFFFFF, (1 << 32) + 22):
            with self.subTest(address=address), self.assertRaises(ValueError):
                controller.WMBController(cmd='network_reset', dst_addr=address)
        self.assertFalse(FakeSink.instances)
        for address in (1, 0x7FFFFFFF, 0x81000000, 0xFFFFFFFD):
            controller.WMBController(cmd='network_reset', dst_addr=address)
            self.assertEqual(FakeSink.instances[-1].args[0], address)

    def test_cli_rejects_missing_or_invalid_reset_destination(self):
        for extra in ([], ['--dst-addr', '4294967296']):
            with patch.object(sys, 'argv', ['wmbc', '--cmd', 'network_reset'] + extra):
                with patch('sys.stderr'), self.assertRaises(SystemExit) as error:
                    asyncio.run(cli.main())
                self.assertEqual(error.exception.code, 2)
        self.assertFalse(FakeSink.instances)

    def test_cli_forwards_command_and_version(self):
        calls = []

        class CLIController:
            def __init__(self, **kwargs):
                calls.append(kwargs)

            def initialize_sink(self):
                pass

            async def run(self):
                pass

        with patch.object(cli, 'WMBController', CLIController):
            with patch.object(sys, 'argv', ['wmbc', '--dst-addr', '22', '--cmd',
                                           'network_reset']):
                asyncio.run(cli.main())
            with patch.object(sys, 'argv', ['wmbc', '--cmd', 'diag',
                                           '--protocol-version', '1']):
                asyncio.run(cli.main())
        self.assertEqual(calls[0]['protocol_version'], 2)
        self.assertEqual(calls[0]['cmd'], 'network_reset')
        self.assertEqual(calls[0]['dst_addr'], 22)
        self.assertEqual(calls[1]['protocol_version'], 1)
        self.assertEqual(calls[1]['dst_addr'], 21)


if __name__ == '__main__':
    unittest.main()
