"""Protocol tests with a fake sink; no gateway, D-Bus or radio is required."""
import asyncio
from collections import namedtuple
from enum import Enum
from io import StringIO
import importlib
import sys
from tempfile import NamedTemporaryFile
from threading import Event
import types
import unittest
from unittest.mock import patch

from wsctrl.receive_queue import ReceiveQueue
from mbproto.mb_protocol_iface import MBProto
from mbproto import mb_protocol_pb2 as protocol
from mbproto import mb_protocol_answers_pb2 as answers


class GatewayResult(Enum):
    GW_RES_OK = 0
    GW_RES_INTERNAL_ERROR = 1
    GW_RES_INVALID_SINK_STATE = 2
    GW_RES_SINK_OUT_OF_MEMORY = 3
    GW_RES_SINK_TIMEOUT = 4
    GW_RES_ACCESS_DENIED = 5


class FakeBus:
    available = ("custom",)

    def __init__(self):
        self.sent = []
        self.owners = {}
        self.routes = []
        self.started = set()
        self.config_results = {}
        self.expected_routing = (False, 15)
        self.gateway_result = GatewayResult.GW_RES_OK
        self.inject = None

    def get_sinks(self):
        def route(name):
            sink = types.SimpleNamespace(
                send_data=lambda *args: self.gateway_send(name, *args),
                write_config=lambda config: self.write_config(name, config))
            return types.SimpleNamespace(sink_id=name, sink=sink, unique_name=self.owners.get(name, name))
        return [route(name) for name in self.available]

    def write_config(self, name, config):
        result = self.config_results.get(name, GatewayResult.GW_RES_OK)
        if result == GatewayResult.GW_RES_OK:
            if config["started"]:
                self.started.add(name)
            else:
                self.started.discard(name)
        return result

    def gateway_send(self, name, dst, src_ep, dst_ep, qos, delay, payload, unack, hop_limit):
        assert (dst, src_ep, dst_ep, qos, delay, unack, hop_limit) == (22, 77, 66, 0, 0, *self.expected_routing)
        self.sent.append(payload)
        self.routes.append(name)
        if self.inject:
            self.inject()
        return self.gateway_result


sink_module = types.ModuleType('wsctrl.sink_ctrl')
sink_module.Nbor = object
sink_module.SinkController = types.SimpleNamespace(DEFAULT_QOS=0, DEFAULT_DELAY_MS=0, MAX_HOP_LIMIT=15)
sink_module.WirepasResponse = namedtuple("WirepasResponse",
    "dst src src_ep dst_ep travel_time qos hop_count payload")
with patch.dict(sys.modules, {'wirepas_mesh_messaging': types.SimpleNamespace(GatewayResultCode=GatewayResult),
                              'wsctrl.exceptions': types.SimpleNamespace(SinkCtrlNoComms=ConnectionError),
                              'wirepas_gateway.dbus.sink_manager': types.SimpleNamespace(
                                  Sink=object, DBUS_SINK_PREFIX='com.wirepas.sink.'),
                              'wsctrl': types.ModuleType('wsctrl'),
                              'wsctrl.sink_ctrl': sink_module}):
    controller = importlib.import_module('wmbc.wmbc')
    cli = importlib.import_module('wmbc.__main__')


class FakeGateway(FakeBus, controller.Gateway):
    def __init__(self):
        FakeBus.__init__(self)
        controller.Gateway.__init__(self, self)


class NetworkResetTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(controller.Gateway, "_instance", None))
        self.enterContext(patch.object(controller.Gateway, "_open", side_effect=FakeGateway))
        self.enterContext(patch.dict(sys.modules, {"wmbc.wmbc": controller}))

    def test_csma_route_transmits_once_only_on_selected_sink(self):
        for command in ("diag", "network_reset"):
            client = controller.WMBController(cmd=command, dst_addr=22, csma_hops=2,
                                              sink_ids="custom", reply_sink_ids=["other"])
            gateway = client._client._gateway
            gateway.available = ("other", "custom")
            gateway.expected_routing = (True, 2)
            gateway.routes.clear()
            client.send_command()
            self.assertEqual(gateway.routes, ["custom"])

    def test_csma_rejects_unbounded_or_ambiguous_routes(self):
        for override in ({"csma_hops": 0}, {"csma_hops": 16}, {"csma_hops": True},
                         {"csma_hops": 1.5}, {"sink_ids": None}, {"sink_ids": ["  "]},
                         {"sink_ids": ["custom", "other"]}, {"dst_addr": 0xffffffff}, {"cmd": None}):
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, "csma-hops"):
                controller.WMBController(**(dict(cmd="diag", dst_addr=22, sink_ids=["custom"],
                                                 csma_hops=2) | override))
        self.assertIsNone(controller.Gateway._instance)

    def test_default_network_reset_and_endpoints(self):
        client = controller.WMBController(cmd='network_reset', dst_addr=22)
        client.send_command()
        sink = client._client._gateway
        self.assertEqual(len(sink.sent), 1)
        ok, error, message = MBProto().decode_response(sink.sent[0])
        self.assertTrue(ok, error)
        self.assertEqual((message.version, message.cmd), (3, protocol.CMD_NETWORK_RESET))
        self.assertEqual(message.payload.payload_cmd_frame.WhichOneof('cmd_frame'),
                         'empty_frame')

    def test_v1_diagnostics_and_reset_guard(self):
        client = controller.WMBController(cmd='diag', dst_addr=22, protocol_version=1, sink_ids=['custom'])
        client.send_command()
        ok, error, message = MBProto().decode_response(client._client._gateway.sent[0])
        self.assertTrue(ok, error)
        self.assertEqual((message.version, message.cmd), (1, protocol.CMD_DIAGNOSTICS))
        with self.assertRaises(ValueError):
            controller.WMBController(cmd='network_reset', dst_addr=22, protocol_version=1)
        self.assertEqual(len(client._client._gateway.sent), 1)

    def test_reset_requires_unicast_before_constructing_sink(self):
        for address in (None, True, -1, 0, 0x80000000, 0x80FFFFFF,
                        0xFFFFFFFE, 0xFFFFFFFF, (1 << 32) + 22):
            with self.subTest(address=address), self.assertRaises(ValueError):
                controller.WMBController(cmd='network_reset', dst_addr=address)
        self.assertIsNone(controller.Gateway._instance)
        for address in (1, 0x7FFFFFFF, 0x81000000, 0xFFFFFFFD):
            client = controller.WMBController(cmd='network_reset', dst_addr=address)
            self.assertEqual(client._client.dst, address)

    def test_selection_for_initialize_and_direct_send(self):
        with patch.object(FakeBus, "available", ("left", "right")):
            for ids in (None, [], ["missing"], ["left", "right"]):
                with self.subTest(ids=ids), self.assertRaises(ValueError):
                    controller.WMBController(cmd="network_reset", dst_addr=22, sink_ids=ids).send_command()
            client = controller.WMBController(cmd="network_reset", dst_addr=22)
            with self.assertRaises(ValueError):
                client.initialize_sink()
            client = controller.WMBController(cmd="network_reset", dst_addr=22, sink_ids=["right"])
            client.initialize_sink()
            client.send_command()
            self.assertEqual(client._client._gateway.started, {"right"})
            self.assertEqual(client._client._gateway.routes, ["right"])
        # A selected sink disappearing never redirects a later send.
        with self.assertRaises(ValueError):
            client.send_command()
        self.assertEqual(client._client._gateway.routes, ["right"])

    def test_command_destination_range(self):
        for address in (None, True, False, "22", 22.0, -1, 0, 1 << 32, (1 << 32) + 22):
            with self.subTest(address=address), self.assertRaises(ValueError):
                controller.WMBController(cmd="diag", dst_addr=address)
        self.assertIsNone(controller.Gateway._instance)
        with patch.object(FakeBus, "gateway_send", autospec=True,
                          return_value=GatewayResult.GW_RES_OK) as send:
            for address in (1, 22, 0x80000000, 0x80FFFFFF, 0xFFFFFFFE, 0xFFFFFFFF):
                with self.subTest(address=address):
                    client = controller.WMBController(cmd="diag", dst_addr=address, sink_ids=["custom"])
                    client.send_command()
                    self.assertEqual(send.call_args.args[2], address)

    def test_sink_state_rejection_and_recovery(self):
        client = controller.WMBController(cmd="diag", dst_addr=22, sink_ids=["left", "right"])
        gateway = client._client._gateway
        gateway.available = ("left", "right")
        gateway.config_results["right"] = GatewayResult.GW_RES_INVALID_SINK_STATE
        with self.assertRaisesRegex(RuntimeError, r"start.*right.*GW_RES_INVALID_SINK_STATE"):
            client.initialize_sink()
        self.assertEqual(gateway.started, {"left"})
        gateway.config_results.clear()
        client.initialize_sink()
        self.assertEqual(gateway.started, {"left", "right"})
        gateway.config_results["right"] = GatewayResult.GW_RES_ACCESS_DENIED
        with self.assertRaisesRegex(RuntimeError, r"stop.*right.*GW_RES_ACCESS_DENIED"):
            client.deinitialize_sink()
        self.assertEqual(gateway.started, {"right"})
        gateway.config_results.clear()
        client.deinitialize_sink()
        self.assertFalse(gateway.started)

    def test_missing_diagnostic_route_fails_before_waiting_and_recovers(self):
        client = controller.WMBController(cmd="diag", dst_addr=22, sink_ids=["absent", "left"])
        gateway = client._client._gateway
        with self.assertRaisesRegex(RuntimeError, "No selected transmit sink"):
            client.send_command()
        with self.assertRaisesRegex(RuntimeError, "No selected transmit sink"):
            asyncio.run(client.run(quit=True, timeout=None))
        self.assertFalse(gateway.sent)
        self.assertFalse(gateway._active)
        with patch.object(FakeBus, "available", ("left",)):
            client.send_command()
        self.assertEqual(gateway.routes, ["left"])

    def test_sink_state_attempts_all_selected_routes_on_mixed_failures(self):
        names = ["left", "middle", "right"]
        client = controller.WMBController(cmd="diag", dst_addr=22, sink_ids=names)
        gateway = client._client._gateway
        gateway.available = (*names, "unselected")
        order = [route.sink_id for route in client._client._selected()]
        accepted = order[2]
        for started in (True, False):
            change = client.initialize_sink if started else client.deinitialize_sink
            for broken, rejected in (order[:2], order[:2][::-1]):
                with self.subTest(started=started, broken=broken):
                    attempted = []
                    gateway.started = set() if started else set(names)
                    gateway.config_results = {rejected: GatewayResult.GW_RES_ACCESS_DENIED}
                    apply_config = gateway.write_config
                    error = OSError("service disconnected")

                    def write(name, config):
                        attempted.append(name)
                        if name == broken:
                            raise error
                        return apply_config(name, config)

                    with patch.object(gateway, "write_config", side_effect=write):
                        with self.assertRaises(controller.SinkCtrlNoComms) as raised:
                            change()
                    self.assertCountEqual(attempted, names)
                    self.assertIs(raised.exception.__cause__, error)
                    self.assertIn(f"{broken} (service disconnected)", str(raised.exception))
                    self.assertIn(f"{rejected} (GW_RES_ACCESS_DENIED)", str(raised.exception))
                    self.assertEqual(gateway.started, {accepted} if started else set(names) - {accepted})

    def test_reply_identity_and_single_submission(self):
        async def exercise():
            for final in ("ACK", "NACK", "timeout"):
                client = controller.WMBController(cmd="network_reset", dst_addr=22)
                sink = client._client
                sink._gateway.routes.clear()

                def emit(sink_id="custom", src=22, src_ep=66, dst_ep=77, version=3,
                         cmd=protocol.CMD_NETWORK_RESET, ack=answers.ACKNOWLADGE_ACK,
                         header=0x47, echo=False, corrupt=False):
                    msg = protocol.MbMessage(header=header, cmd=cmd, version=version)
                    msg.payload.payload_answer_frame.ack_frame.acknowladge = ack
                    frame = client._mbproto._add_crc(msg.SerializeToString())
                    if echo:
                        frame = client._payload_coded
                    if corrupt:
                        frame = frame[:-1]
                    sink.on_data_received(sink_id, 0, src, 0, src_ep, dst_ep, 0, 0, 1, frame)

                def replies():
                    for kwargs in ({"sink_id": "other"}, {"src": 23}, {"src_ep": 65},
                                   {"dst_ep": 76}, {"version": 1}, {"header": 0}, {"echo": True},
                                   {"cmd": protocol.CMD_DIAGNOSTICS}, {"ack": 0}, {"corrupt": True}):
                        emit(**kwargs)
                    if final != "timeout":
                        emit(ack=answers.ACKNOWLADGE_ACK if final == "ACK" else answers.ACKNOWLADGE_NACK)

                sink._gateway.inject = replies
                if final == "timeout":
                    with self.assertRaisesRegex(TimeoutError, "outcome is unknown"):
                        await client.run(timeout=0.01)
                elif final == "NACK":
                    with self.assertRaisesRegex(RuntimeError, "rejected"):
                        await client.run()
                else:
                    await client.run()
                with self.assertRaises(ValueError):
                    await client.run_periodically()
                self.assertEqual(sink._gateway.routes, ["custom"])
                # A device reply can precede the end of the synchronous D-Bus call.
                async with asyncio.timeout(1):
                    while True:
                        with sink._gateway._lock:
                            if sink not in sink._gateway._active:
                                break
                        await asyncio.sleep(.001)

        asyncio.run(exercise())

    def test_legacy_first_submission_can_answer_via_the_other_selected_sink(self):
        async def exercise(available):
            client = controller.WMBController(cmd="diag", dst_addr=22, protocol_version=1,
                                              sink_ids=["left", "right"])
            gateway = client._client._gateway
            gateway.routes.clear()
            gateway.available = available
            message = protocol.MbMessage(header=0x47, version=1, cmd=protocol.CMD_DIAGNOSTICS)
            message.payload.payload_answer_frame.diagnostics_ans_frame.SetInParent()
            reply = client._mbproto._add_crc(message.SerializeToString())

            def respond():
                if len(gateway.routes) == 1:
                    gateway.available = ("left", "right")
                    other, = set(gateway.available) - set(gateway.routes)
                    gateway.on_data_received(other, 0, 22, 0, 66, 77, 0, 0, 1, reply)

            gateway.inject = respond
            await client.run(quit=True, timeout=1)
        for available in (("left", "right"), ("left",)):
            with self.subTest(available=available):
                asyncio.run(exercise(available))

    def test_legacy_conflict_across_sinks_and_v2_reply_only_sink(self):
        async def exercise(legacy):
            options = dict(cmd="diag") if legacy else dict(cmd="network_reset", protocol_version=2)
            client = controller.WMBController(dst_addr=22, sink_ids=["left"],
                                              reply_sink_ids="right", **options)
            peer_options = dict(options, protocol_version=1) if legacy else options
            peer = controller.WMBController(dst_addr=22, sink_ids=["third" if legacy else "right"],
                                            **peer_options)
            gateway = client._client._gateway
            gateway.available = ("left", "right", "third")
            client.initialize_sink()
            entered = asyncio.Event()
            loop = asyncio.get_running_loop()
            gateway.inject = lambda: loop.call_soon_threadsafe(entered.set)
            task = asyncio.create_task(client.run(quit=True, timeout=2))
            await asyncio.wait_for(entered.wait(), 1)
            with self.assertRaisesRegex(RuntimeError, "already pending"):
                peer.send_command()
            message = protocol.MbMessage(header=0x47, version=1 if legacy else 2, cmd=client._request_cmd)
            message.payload.payload_answer_frame.ack_frame.acknowladge = answers.ACKNOWLADGE_NACK
            nack = client._mbproto._add_crc(message.SerializeToString())
            received = []
            with patch.object(client._mbproto, "print_decoded_msg", side_effect=received.append):
                gateway.on_data_received("third", 0, 22, 0, 66, 77, 0, 0, 1, nack)
                gateway.on_data_received("right", 0, 23, 0, 66, 77, 0, 0, 1, nack)
                if legacy:
                    message.payload.payload_answer_frame.diagnostics_ans_frame.SetInParent()
                else:
                    message.payload.payload_answer_frame.ack_frame.acknowladge = answers.ACKNOWLADGE_ACK
                ack = client._mbproto._add_crc(message.SerializeToString())
                gateway.on_data_received("right", 0, 22, 0, 66, 77, 0, 0, 1, ack)
                await task
            self.assertEqual(received, [ack])
            self.assertEqual(gateway.routes, ["left"])
            self.assertEqual(gateway.started, {"left"})
            async with asyncio.timeout(1):
                while True:
                    with gateway._lock:
                        if client._client not in gateway._active:
                            break
                    await asyncio.sleep(.001)
            peer.send_command()

        for legacy in (False, True):
            with self.subTest(legacy=legacy), patch.object(controller.Gateway, "_instance", None):
                asyncio.run(exercise(legacy))

    def test_explicit_fanout_reports_a_rejected_route_despite_radio_reply(self):
        async def exercise(rejected):
            client = controller.WMBController(cmd="diag", dst_addr=22, protocol_version=1,
                                              sink_ids=["sink0", "sink1"])
            gateway = client._client._gateway
            gateway.routes.clear()
            gateway.available = ("sink0", "sink1")
            msg = protocol.MbMessage(header=0x47, version=1, cmd=protocol.CMD_DIAGNOSTICS)
            msg.payload.payload_answer_frame.diagnostics_ans_frame.SetInParent()
            reply = client._mbproto._add_crc(msg.SerializeToString())

            def respond():
                route = gateway.routes[-1]
                gateway.gateway_result = (GatewayResult.GW_RES_INTERNAL_ERROR if route == rejected
                                          else GatewayResult.GW_RES_OK)
                if route != rejected:
                    gateway.on_data_received(route, 0, 22, 0, 66, 77, 0, 0, 1, reply)

            gateway.inject = respond
            with self.assertRaisesRegex(RuntimeError, rejected):
                await client.run(quit=True, timeout=1)
            self.assertEqual(gateway.routes, ["sink0", "sink1"])

        for rejected in ("sink0", "sink1"):
            with self.subTest(rejected=rejected):
                asyncio.run(exercise(rejected))

    def test_periodic_poll_rejects_invalid_period_before_sending(self):
        client = controller.WMBController(cmd="diag", dst_addr=22, sink_ids=["custom"])
        with patch.object(client._client, "exchange_with_release") as exchange:
            for period in (0, -1, float("nan"), float("inf")):
                with self.subTest(period=period), self.assertRaisesRegex(ValueError, "period"):
                    asyncio.run(client.run_periodically(period=period))
            exchange.assert_not_awaited()

    def test_coil_example_finishes_after_one_legacy_reply(self):
        example = importlib.import_module("examples.zephyr_rtu_server")
        for version in (1, 2, 3):
            gateway = FakeGateway()
            args = ["example", "--dst-addr", "22", "--sink-id", "custom", "--target-port", "1",
                    "--led-num", "1", "--led-val", "1", "--protocol-version", str(version)]
            codec = MBProto()

            def reply():
                request = codec.decode_response(gateway.sent[-1])[2]
                cmd = request.payload.payload_cmd_frame.modbus_one_shot_frame
                msg = protocol.MbMessage(header=0x47, version=1, cmd=protocol.CMD_MODBUS_ONE_SHOT)
                data = msg.payload.payload_answer_frame.modbus_response_frame
                data.modbus_port = cmd.modbus_port
                data.modbus_frame = cmd.modbus_frame  # A successful FC05 echoes the request.
                payload = codec._add_crc(msg.SerializeToString())
                gateway.on_data_received("custom", 0, 22, 1, 66, 77, 0, 0, 1, payload)

            gateway.inject = reply
            with (self.subTest(version=version), patch.object(sys, "argv", args),
                  patch.object(controller.Gateway, "_instance", gateway)):
                asyncio.run(asyncio.wait_for(example.main(), 1))
                self.assertEqual(len(gateway.sent), 1)
                self.assertEqual(codec.decode_response(gateway.sent[0])[2].version, version)

    def test_polling_examples_reject_invalid_period_before_opening_gateway(self):
        for name in ("diagnostic", "le_01mq", "inferrix_win_io_4aim"):
            example = importlib.import_module(f"examples.{name}")
            for period in ("0", "-1"):
                with (self.subTest(example=name, period=period),
                      patch.object(sys, "argv", [name, "--period", period]),
                      patch("sys.stderr", new_callable=StringIO) as stderr):
                    with self.assertRaises(SystemExit) as exc:
                        asyncio.run(example.main())
                    self.assertEqual(exc.exception.code, 2)
                    self.assertIn("--period must be positive", stderr.getvalue())
        self.assertIsNone(controller.Gateway._instance)

    def test_periodic_fanout_survives_temporary_rejection(self):
        async def exercise(permanent_route):
            client = controller.WMBController(cmd="diag", dst_addr=22, protocol_version=1)
            gateway = client._client._gateway
            gateway.available = ("sink0", "sink1")
            msg = protocol.MbMessage(header=0x47, version=1, cmd=protocol.CMD_DIAGNOSTICS)
            msg.payload.payload_answer_frame.diagnostics_ans_frame.SetInParent()
            reply = client._mbproto._add_crc(msg.SerializeToString())
            completed = []

            def submit():
                route = gateway.routes[-1]
                cycle = (len(gateway.routes) - 1) // 2
                if cycle == 2:
                    gateway.gateway_result = (GatewayResult.GW_RES_ACCESS_DENIED if route == permanent_route
                                              else GatewayResult.GW_RES_SINK_TIMEOUT)
                elif cycle == 0 and route == "sink1":
                    gateway.gateway_result = GatewayResult.GW_RES_SINK_OUT_OF_MEMORY
                else:
                    gateway.gateway_result = GatewayResult.GW_RES_OK
                    gateway.on_data_received(route, 0, 22, 0, 66, 77, 0, 0, 1, reply)

            gateway.inject = submit
            with patch.object(asyncio, "sleep", wraps=asyncio.sleep) as sleep:
                with self.assertRaisesRegex(RuntimeError, "GW_RES_ACCESS_DENIED"):
                    await asyncio.wait_for(client.run_periodically(period=.01, timeout=.5,
                        _callback=lambda *_: completed.append(True)), 2)
            # A partial rejection on the implicit pair still yielded a valid sample.
            self.assertEqual(completed, [True, True])
            self.assertEqual([call.args for call in sleep.await_args_list], [(.01,), (.01,)])
            self.assertEqual(gateway.routes, ["sink0", "sink1"] * 3)
            self.assertNotIn(client._client, gateway._active)

        for route in ("sink0", "sink1"):
            with self.subTest(route=route), patch.object(controller.Gateway, "_instance", None):
                asyncio.run(exercise(route))

    def test_single_route_diagnostics_submission(self):
        async def exercise():
            client = controller.WMBController(cmd="diag", dst_addr=22, sink_ids=["custom"])
            gateway = client._client._gateway
            gateway.gateway_result = GatewayResult.GW_RES_ACCESS_DENIED
            with self.assertRaisesRegex(RuntimeError, "GW_RES_ACCESS_DENIED"):
                client.send_command()
            with self.assertRaisesRegex(RuntimeError, "GW_RES_ACCESS_DENIED"):
                await client.run(quit=True, timeout=1)

            results = iter([GatewayResult.GW_RES_SINK_TIMEOUT, GatewayResult.GW_RES_ACCESS_DENIED])
            gateway.inject = lambda: setattr(gateway, "gateway_result", next(results))
            with self.assertRaisesRegex(RuntimeError, "GW_RES_ACCESS_DENIED"):
                await asyncio.wait_for(client.run_periodically(period=.01, timeout=.5), 1)
            self.assertEqual(len(gateway.sent), 4)

            msg = protocol.MbMessage(header=0x47, version=2, cmd=protocol.CMD_DIAGNOSTICS)
            msg.payload.payload_answer_frame.ack_frame.acknowladge = answers.ACKNOWLADGE_NACK
            nack = client._mbproto._add_crc(msg.SerializeToString())
            gateway.inject = lambda: gateway.on_data_received("custom", 0, 22, 0, 66, 77,
                                                               0, 0, 1, nack)
            with self.assertLogs(level="INFO") as logs, self.assertRaisesRegex(RuntimeError, "Device rejected diag"):
                await client.run(quit=True, timeout=1)
            self.assertIn("ACKNOWLADGE_NACK", " ".join(logs.output))

        asyncio.run(exercise())

    def test_unicast_diagnostics_need_data_even_after_ack(self):
        client = controller.WMBController(cmd="diag", dst_addr=22, sink_ids=["custom"])
        gateway = client._client._gateway
        msg = protocol.MbMessage(header=0x47, version=1, cmd=protocol.CMD_DIAGNOSTICS)
        msg.payload.payload_answer_frame.ack_frame.acknowladge = answers.ACKNOWLADGE_ACK
        ack = client._mbproto._add_crc(msg.SerializeToString())
        gateway.inject = lambda: gateway.on_data_received("custom", 0, 22, 0, 66, 77, 0, 0, 1, ack)
        with self.assertRaisesRegex(RuntimeError, "diagnostic response"):
            asyncio.run(client.run(quit=True, timeout=1))
        self.assertEqual(len(gateway.sent), 1)

    def test_gateway_error_ends_wait_without_retry(self):
        async def exercise():
            client = controller.WMBController(cmd="network_reset", dst_addr=22)
            client._client._gateway.gateway_result = GatewayResult.GW_RES_INTERNAL_ERROR
            with self.assertRaisesRegex(RuntimeError, "GW_RES_INTERNAL_ERROR"):
                await client.run()
            self.assertEqual(client._client._gateway.routes, ["custom"])
            self.assertIsNone(client._client._pending)
        asyncio.run(exercise())

    def test_interrupted_reset_is_unconfirmed_and_sent_once(self):
        async def exercise():
            client = controller.WMBController(cmd="network_reset", dst_addr=22)
            sink = client._client
            submitted = asyncio.Event()
            loop = asyncio.get_running_loop()
            sink._gateway.inject = lambda: loop.call_soon_threadsafe(submitted.set)
            task = asyncio.create_task(client.run())
            await submitted.wait()
            with self.assertLogs(level="WARNING") as logs:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertIn("outcome is unknown", " ".join(logs.output))
            self.assertEqual(sink._gateway.routes, ["custom"])
            self.assertIsNone(sink._pending)
        asyncio.run(exercise())

    def test_passive_reports_filter_routes_versions_and_ports(self):
        async def run(report):
            monitor = controller.WMBController(reports=report, target_port=2, dst_addr=22, sink_ids=["left"])
            sink = monitor._client
            gateway = sink._gateway
            sniffer = report == "sniffer"
            endpoints = (78, 67) if sniffer else (66, 77)
            command = protocol.CMD_MODBUS_ONE_SHOT if sniffer else protocol.CMD_MODBUS_PERIODICAL

            def inject(version=3, port=2, slot=0 if sniffer else 64, req=0, source=22,
                       pair=endpoints, route="left", raw="010300000001840a", corrupt=False):
                msg = protocol.MbMessage(header=0x47, version=version, cmd=command, request_id=req)
                data = msg.payload.payload_answer_frame.modbus_response_frame
                data.modbus_port, data.configuration_index = port, slot
                data.modbus_frame = bytes.fromhex(raw)
                payload = monitor._mbproto._add_crc(msg.SerializeToString())
                gateway.on_data_received(route, 0, source, 1, *pair, 0, 0, 1, payload[:-1] if corrupt else payload)

            inject(pair=(66, 77) if sniffer else (78, 67))
            inject(source=23)
            inject(route="other")
            self.assertTrue(sink._monitor.empty())
            inject(version=0)
            inject(port=1)
            inject(slot=1 if sniffer else 0)
            inject(req=42)
            inject(corrupt=True)
            for version in (1, 2, 3, 4):
                inject(version=version)
                with self.assertLogs(level="INFO") as logs:
                    await asyncio.wait_for(monitor.run(quit=True), 1)
                self.assertIn("01 03 00 00 00 01 84 0a", logs.output[-1])
                self.assertIn("CRC ok" if sniffer else "slot 64", logs.output[-1])
                self.assertTrue(sink._monitor.empty())
            if sniffer:
                for raw, status in (("0103000000018400", "bad"), ("01", "short")):
                    inject(raw=raw)
                    with self.assertLogs(level="INFO") as logs:
                        await asyncio.wait_for(monitor.run(quit=True), 1)
                    self.assertIn("CRC " + status, logs.output[-1])
            self.assertFalse(gateway.sent)
            self.assertFalse(gateway.started)

        for report in ("sniffer", "periodic"):
            asyncio.run(run(report))

    def test_invalid_cli_command_arguments_do_not_contact_a_sink(self):
        for args in (["--cmd", "port_cfg", "--target-port", "1"],
                     ["--cmd", "modbus_p", "--target-port", "2", "--modbus-file", "/missing/rtu"],
                     ["--cmd", "diag", "--reports", "sniffer"],
                     ["--reports", "sniffer", "--dst-addr", "0"]):
            with (self.subTest(args=args), patch.object(sys, "argv", ["wmbc", *args]),
                  patch("sys.stderr"), self.assertRaises(SystemExit) as caught):
                asyncio.run(cli.main())
            self.assertIn(caught.exception.code, (1, 2))
            self.assertIsNone(controller.Gateway._instance)

    def test_periodic_validates_before_traffic_and_preserves_wire_format(self):
        args = dict(cmd="modbus_p", dst_addr=22, target_port=1,
                    modbus_frame=bytes.fromhex("010300000001840a"))
        for index, interval in ((None, 60), (1, None), (64, 59), (0, 0), (65, 60), (1, 2592001)):
            with self.subTest(index=index, interval=interval), self.assertRaises(ValueError):
                controller.WMBController(**args, modbus_cfg_idx=index, modbus_interval=interval)
        self.assertIsNone(controller.Gateway._instance)
        for frame in (None, b""):
            fields = {**args, "modbus_frame": frame, "modbus_cfg_idx": 64}
            disable = controller.WMBController(**fields, modbus_interval=0)
            self.assertEqual(disable._modbus_frame, b"")
            with self.assertRaises(ValueError):
                controller.WMBController(**fields, modbus_interval=60)
        with NamedTemporaryFile() as f:
            f.write(args["modbus_frame"])
            f.flush()
            for interval in (0, 60, 2592000):
                cmd = controller.WMBController(**args, modbus_cfg_idx=64, modbus_interval=interval)
                via_file = controller.WMBController(**{**args, "modbus_frame": None}, modbus_file=f.name,
                                                     modbus_cfg_idx=64, modbus_interval=interval)
                self.assertEqual(cmd._payload_coded, via_file._payload_coded)

    def test_monitor_queues_are_isolated_and_respect_selection(self):
        async def exercise():
            all_sinks = controller.WMBController()._client
            right = controller.WMBController(sink_ids="right")._client
            command = controller.WMBController(cmd="diag", dst_addr=22, sink_ids=["left"])._client
            command.start_monitoring()
            for sink_id, endpoint in (("other", 42), ("right", 66), ("left", 66), ("left", 42)):
                all_sinks._gateway.on_data_received(sink_id=sink_id, timestamp=0, src=22, dst=208,
                    src_ep=endpoint, dst_ep=77, travel_time=0, qos=0, hop_count=1, data=sink_id.encode())
            await asyncio.sleep(0)
            for monitor, expected in ((right, ["right"]), (command, ["left"]),
                                      (all_sinks, ["other", "right", "left", "left"])):
                for name in expected:
                    self.assertEqual((await asyncio.wait_for(monitor.async_receive(), 1)).payload,
                                     name.encode())
                self.assertTrue(monitor._monitor.empty())
        asyncio.run(exercise())

    def test_single_submission_in_configured_order(self):
        gateway = FakeGateway()
        gateway.available = ("sink0", "sink1")
        with patch.object(controller.Gateway, "_open", return_value=gateway):
            for ids, expected in ((None, "sink0"), (["missing", "sink1", "sink0"], "sink1")):
                c = controller.WMBController(cmd="modbus_1s", dst_addr=22, target_port=1,
                                             sink_ids=ids, modbus_frame=bytes.fromhex("010300000001840a"))
                c.send_command()
                self.assertEqual(gateway.routes, [expected])
                gateway.routes.clear()

    def test_default_start_skips_a_failed_sink_without_replaying_a_write(self):
        client = controller.WMBController(cmd="reset", dst_addr=22)
        gateway = client._client._gateway
        gateway.available = ("sink0", "sink1")
        gateway.config_results["sink0"] = GatewayResult.GW_RES_ACCESS_DENIED
        with self.assertLogs(level="WARNING") as logs:
            client.initialize_sink()
        self.assertIn("sink0", logs.output[0])
        client.send_command()
        self.assertEqual(gateway.routes, ["sink1"])
        gateway.config_results.clear()
        client.initialize_sink()
        client.send_command()
        self.assertEqual(gateway.routes, ["sink1", "sink0"])
        gateway.config_results = dict.fromkeys(gateway.available, GatewayResult.GW_RES_ACCESS_DENIED)
        with self.assertRaisesRegex(RuntimeError, "start.*sink0.*sink1"):
            client.initialize_sink()

    def test_group_one_shot_prints_multiple_matching_replies(self):
        async def exercise():
            client = controller.WMBController(cmd="modbus_1s", dst_addr=0xffffffff, target_port=1,
                                              modbus_frame=bytes.fromhex("010300000001840a"))
            gateway, codec = client._client._gateway, client._mbproto
            gateway.available = ("sink0", "sink1", "other-mesh")
            done = asyncio.Event()
            seen = []

            def submit(route, dst, src_ep, dst_ep, qos, delay, payload, *unused):
                request = codec.decode_response(payload)[2]
                for source, version, request_id in ((19, 3, 0), (20, 3, request.request_id ^ 1),
                                                     (21, 3, request.request_id), (22, 1, 0),
                                                     (23, 4, request.request_id)):
                    reply = protocol.MbMessage(header=0x47, version=version, cmd=request.cmd,
                                               request_id=request_id)
                    data = reply.payload.payload_answer_frame.modbus_response_frame
                    data.modbus_port = 1
                    data.modbus_frame = bytes.fromhex("010302002a399b")
                    payload = codec._add_crc(reply.SerializeToString())
                    gateway.on_data_received("other-mesh", 0, source, 1, 66, 77, 0, 0, 1, payload)
                    gateway.on_data_received("sink1" if source == 22 else route, 0,
                                             source, 1, 66, 77, 0, 0, 1, payload)
                return GatewayResult.GW_RES_OK

            def display(payload, **unused):
                seen.append(codec.decode_response(payload)[2].version)
                if len(seen) == 3:
                    done.set()

            with patch.object(gateway, "gateway_send", side_effect=submit) as send, \
                    patch.object(codec, "print_decoded_msg", side_effect=display):
                task = asyncio.create_task(client.run(quit=False))
                try:
                    await asyncio.wait_for(done.wait(), 1)
                    self.assertEqual(seen, [3, 1, 4])
                    self.assertFalse(task.done())
                    send.assert_called_once()
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            self.assertIsNone(client._client._monitor)

        asyncio.run(exercise())

    def test_oneshot_cli_reports_rejection_on_other_selected_sink(self):
        gateway = FakeGateway()
        gateway.available = ("sink0", "sink1")
        codec = MBProto()

        def reply():
            request = codec.decode_response(gateway.sent[-1])[2]
            msg = protocol.MbMessage(header=request.header, version=request.version, cmd=request.cmd,
                                     request_id=request.request_id)
            msg.payload.payload_answer_frame.ack_frame.acknowladge = answers.ACKNOWLADGE_NACK
            gateway.on_data_received("sink1", 0, 22, 208, 66, 77, 0, 0, 1, codec._add_crc(msg.SerializeToString()))

        gateway.inject = reply
        with NamedTemporaryFile() as frame:
            frame.write(bytes.fromhex("010300000001840a"))
            frame.flush()
            args = ["wmbc", "--cmd", "modbus_1s", "--dst-addr", "22", "--target-port", "1",
                    "--modbus-file", frame.name]
            with (patch.object(controller.Gateway, "_instance", gateway), patch.object(sys, "argv", args),
                  patch("sys.stderr", new_callable=StringIO) as stderr, self.assertRaises(SystemExit) as error):
                asyncio.run(cli.main())
        self.assertEqual(error.exception.code, 1)
        self.assertIn("Device rejected modbus_1s", stderr.getvalue())
        self.assertEqual(gateway.started, {"sink0", "sink1"})
        self.assertEqual(gateway.routes, ["sink0"])

    def test_monitor_filters_before_buffering_and_reports_overflow(self):
        async def exercise():
            sink = controller.WMBController(dst_addr=22)._client
            for i in range(300):
                for peer in (21, 22):
                    sink.on_data_received("sink0", 0, peer, 0, 66, 77, 0, 0, 1, i.to_bytes(2, "big"))
            self.assertEqual(sink.monitor_dropped, 44)
            frames = [await sink.async_receive() for _ in range(256)]
            self.assertEqual([frame.src for frame in frames], [22] * 256)
            self.assertEqual([int.from_bytes(f.payload, "big") for f in frames], list(range(44, 300)))
        asyncio.run(exercise())

    def test_standard_rtu_response_shapes(self):
        from crccheck.crc import Crc16Modbus

        def rtu(hexstr):
            raw = bytes.fromhex(hexstr)
            return raw + Crc16Modbus.calc(raw).to_bytes(2, "little")

        for request, good, wrong in (
                ("010300640002", "010304002a002b", "010302002a"),
                ("010100000009", "0101020001", "01010101"),
                ("01060064002a", "01060064002a", "01060064002b"),
                ("0110006400020400010002", "011000640002", "011000650002"),
                ("0116006400010002", "0116006400010002", "0116006400010003")):
            with self.subTest(request=request):
                self.assertTrue(controller._matches_rtu(rtu(request), rtu(good)))
                self.assertFalse(controller._matches_rtu(rtu(request), rtu(wrong)))
        self.assertTrue(controller._matches_rtu(rtu("010300640002"), rtu("018302")))
        self.assertFalse(controller._matches_rtu(rtu("010300640002"), bytes.fromhex("0183020000")))

    def test_one_shot_requires_same_port_and_diagnostics_require_answer(self):
        async def exercise(cmd, fields, right_frame):
            client = controller.WMBController(cmd=cmd, dst_addr=22, sink_ids=["sink1"], protocol_version=2, **fields)
            client._client._gateway.available = ("sink1",)
            sink = client._client

            def replies():
                for kind, port, index in (("bad", 0, 0), ("modbus_response_frame", 2, 0),
                                          ("modbus_response_frame", 1, 1), (right_frame, 1, 0)):
                    response = protocol.MbMessage(header=0x47, version=2, cmd=client._request_cmd)
                    if kind == "bad":
                        response.payload.payload_cmd_frame.empty_frame.SetInParent()
                    else:
                        payload = getattr(response.payload.payload_answer_frame, kind)
                        payload.SetInParent()
                        if kind == "modbus_response_frame":
                            payload.modbus_port = port
                            payload.configuration_index = index
                            payload.modbus_frame = bytes.fromhex("01 03 02 00 01 79 84")
                    data = client._mbproto._add_crc(response.SerializeToString())
                    self.assertEqual(client._matches_reply(data), kind == right_frame and port == 1 and index == 0)
                    sink.on_data_received("sink1", 0, 22, 0, 66, 77, 0, 0, 1, data)

            sink._gateway.inject = replies
            await client.run(quit=True)

        asyncio.run(exercise("modbus_1s", {"target_port": 1, "modbus_frame": bytes.fromhex("01 03 00 00 00 01 84 0a")},
                             "modbus_response_frame"))
        asyncio.run(exercise("diag", {}, "diagnostics_ans_frame"))

    def test_request_id_wire_field_is_exclusive_to_v3_one_shots(self):
        for version in (1, 2, 3):
            for cmd in ("diag", "modbus_1s"):
                fields = dict(target_port=1, modbus_frame=bytes.fromhex("010300000001840a"))
                client = controller.WMBController(cmd=cmd, dst_addr=22, protocol_version=version, **fields)
                raw, _ = client._submission()
                ok, error, message = client._mbproto.decode_response(raw)
                self.assertTrue(ok, error)
                self.assertEqual(message.version, version)
                needs_id = cmd == "modbus_1s" and version == 3
                self.assertEqual(bool(message.request_id), needs_id)
                message.ClearField("request_id")
                self.assertEqual(raw == client._mbproto._add_crc(message.SerializeToString()), not needs_id)

    def test_default_one_shot_uses_received_version_to_match(self):
        client = controller.WMBController(cmd="modbus_1s", dst_addr=22, target_port=1,
                                          modbus_frame=bytes.fromhex("010300000001840a"))
        payload, matches = client._submission()
        request = client._mbproto.decode_response(payload)[2]
        self.assertEqual(request.version, 3)
        for version, rid, accepted in ((1, 0, True), (2, 0, True), (0, 0, False),
                                       (2, request.request_id, False), (3, 0, False),
                                       (4, request.request_id, True), (4, 0, False),
                                       (0xFFFFFFFF, request.request_id, True),
                                       (0xFFFFFFFF, request.request_id ^ 1, False)):
            with self.subTest(version=version, request_id=rid):
                msg = protocol.MbMessage(header=request.header, version=version,
                                         cmd=request.cmd, request_id=rid)
                response = msg.payload.payload_answer_frame.modbus_response_frame
                response.modbus_port = 1
                response.modbus_frame = bytes.fromhex("010302002a399b")
                self.assertEqual(matches(client._mbproto._add_crc(msg.SerializeToString())), accepted)

    def test_one_shot_after_timeout_ignores_other_unit_and_function(self):
        from crccheck.crc import Crc16Modbus

        def rtu(hex_data):
            data = bytes.fromhex(hex_data)
            return data + Crc16Modbus.calc(data).to_bytes(2, "little")

        async def exercise(version, file, expected):
            options = dict(cmd="modbus_1s", dst_addr=22, target_port=1,
                           protocol_version=version, sink_ids=["custom"])
            first = controller.WMBController(**options, modbus_frame=rtu("01 03 00 00 00 01"))
            gateway = first._client._gateway
            gateway.inject = None
            with self.assertRaises(controller._ExchangeTimeout) as timeout:
                await first.run(quit=True, timeout=.05)
            await asyncio.wait_for(asyncio.wrap_future(timeout.exception.released), 1)
            request = rtu("02 03 00 00 00 01")
            source = {"modbus_file": file} if file else {"modbus_frame": request}
            second = controller.WMBController(**options, **source)

            def response(frame):
                message = protocol.MbMessage(header=0x47, version=version, cmd=second._request_cmd)
                answer = message.payload.payload_answer_frame.modbus_response_frame
                answer.modbus_port = 1
                answer.modbus_frame = frame
                return second._mbproto._add_crc(message.SerializeToString())

            expected_reply = response(rtu(expected))
            ack = protocol.MbMessage(header=0x47, version=version, cmd=second._request_cmd)
            for value in (answers.ACKNOWLADGE_ACK, answers.ACKNOWLADGE_NACK):
                ack.payload.payload_answer_frame.ack_frame.acknowladge = value
                self.assertEqual(second._matches_reply(second._mbproto._add_crc(ack.SerializeToString())),
                                 value == answers.ACKNOWLADGE_NACK)

            def replies():
                for frame in (rtu("01 03 02 00 01"), rtu("01 83 02"), rtu("02 04 02 00 01"),
                              rtu("02 84 02"), rtu("02 83"), b"\x02", b"\x02\x03"):
                    gateway.on_data_received("custom", 0, 22, 0, 66, 77, 0, 0, 1, response(frame))
                gateway.on_data_received("custom", 0, 22, 0, 66, 77, 0, 0, 1, expected_reply)

            gateway.inject = replies
            with patch.object(second._mbproto, "print_decoded_msg") as report:
                await second.run(quit=True, timeout=1)
            report.assert_called_once_with(expected_reply)

        with NamedTemporaryFile() as file:
            file.write(rtu("02 03 00 00 00 01"))
            file.flush()
            for version in (1, 2):
                for path, expected in ((None, "02 03 02 00 05"), (file.name, "02 83 0b")):
                    # The last reply can precede the end of the fake send.
                    # Share a route within a case, never across independent cases.
                    with self.subTest(version=version, expected=expected), patch.object(
                            controller.Gateway, "_instance", None):
                        asyncio.run(exercise(version, path, expected))

    def test_v3_one_shot_rejects_stale_data_exceptions_and_nacks(self):
        from crccheck.crc import Crc16Modbus

        def rtu(data):
            return data + Crc16Modbus.calc(data).to_bytes(2, "little")

        async def exercise():
            def read(address):
                request = rtu(bytes((1, 3)) + address.to_bytes(2, "big") + bytes((0, 1)))
                return controller.WMBController(cmd="modbus_1s", dst_addr=22, target_port=1,
                                                sink_ids=["custom"], modbus_frame=request)

            first, next_read = read(100), read(101)
            codec = next_read._mbproto
            gateway = first._client._gateway

            def answer(request_id, kind):
                msg = protocol.MbMessage(header=0x47, version=3, cmd=next_read._request_cmd,
                                         request_id=request_id)
                body = msg.payload.payload_answer_frame
                if kind == "nack":
                    body.ack_frame.acknowladge = answers.ACKNOWLADGE_NACK
                else:
                    response = body.modbus_response_frame
                    response.modbus_port = 1
                    response.modbus_frame = rtu(bytes.fromhex("018302" if kind == "exception" else "010302002a"))
                return codec._add_crc(msg.SerializeToString())

            with self.assertRaises(TimeoutError):
                await first.run(timeout=.05)
            old = codec.decode_response(gateway.sent[-1])[2]
            self.assertEqual(old.version, 3)
            self.assertNotEqual(old.request_id, 0)
            for final in ("data", "exception", "nack"):
                received = []
                def replies():
                    current = codec.decode_response(gateway.sent[-1])[2]
                    for request_id in (old.request_id, 0):
                        for kind in ("data", "exception", "nack"):
                            gateway.on_data_received("custom", 0, 22, 208, 66, 77, 0, 0, 1, answer(request_id, kind))
                    received.append(answer(current.request_id, final))
                    gateway.on_data_received("custom", 0, 22, 208, 66, 77, 0, 0, 1, received[0])
                gateway.inject = replies
                with patch.object(codec, "print_decoded_msg") as report:
                    if final == "nack":
                        with self.assertRaisesRegex(RuntimeError, "Device rejected modbus_1s"):
                            await next_read.run(timeout=1)
                    else:
                        await next_read.run(timeout=1)
                report.assert_called_once_with(received[0])
                old = codec.decode_response(gateway.sent[-1])[2]
                # Wait until the previous gateway call is released before resubmitting.
                async with asyncio.timeout(1):
                    while next_read._client in gateway._active:
                        await asyncio.sleep(.001)
            gateway.inject = None
            next_read.send_command()
            ids = [codec.decode_response(raw)[2].request_id for raw in gateway.sent]
            self.assertEqual(len(set(ids)), 5)
            self.assertNotIn(0, ids)

        asyncio.run(exercise())

    def test_v3_periodic_one_shot_allocates_a_new_id_after_timeout(self):
        async def exercise():
            client = controller.WMBController(cmd="modbus_1s", dst_addr=22, target_port=1,
                                              sink_ids=["custom"], modbus_frame=bytes.fromhex("010300000001840a"))
            gateway = client._client._gateway
            codec = client._mbproto
            ids = []
            delivered = asyncio.Event()
            reported = []

            def send():
                rid = codec.decode_response(gateway.sent[-1])[2].request_id
                ids.append(rid)
                if len(ids) == 2:
                    for current in ids:
                        reply = protocol.MbMessage(header=0x47, version=3, cmd=client._request_cmd,
                                                   request_id=current)
                        reply.payload.payload_answer_frame.ack_frame.acknowladge = answers.ACKNOWLADGE_NACK
                        gateway.on_data_received("custom", 0, 22, 208, 66, 77, 0, 0, 1,
                                                 codec._add_crc(reply.SerializeToString()))

            def receive(reply, _args):
                reported.append(reply.request_id)
                delivered.set()

            gateway.inject = send
            with patch.object(codec, "new_request_id", side_effect=[100, 101]):
                task = asyncio.create_task(client.run_periodically(period=.03, timeout=.1, _callback=receive))
                try:
                    await asyncio.wait_for(delivered.wait(), 2)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            self.assertEqual(ids, [100, 101])
            self.assertEqual(reported, [101])

        asyncio.run(exercise())

    def test_deadline_and_cancellation_during_gateway_submission(self):
        async def exercise(cancel):
            client = controller.WMBController(cmd="network_reset", dst_addr=22)
            peer = controller.WMBController(cmd="network_reset", dst_addr=22)
            gateway = client._client._gateway
            gateway.routes.clear()
            entered, unblock, finished = asyncio.Event(), Event(), asyncio.Event()
            loop = asyncio.get_running_loop()

            def slow_send():
                loop.call_soon_threadsafe(entered.set)
                try:
                    assert unblock.wait(2)
                finally:
                    loop.call_soon_threadsafe(finished.set)

            gateway.inject = slow_send
            with self.assertRaises(TimeoutError):
                await client.run(timeout=0)
            self.assertFalse(gateway.routes)
            task = asyncio.create_task(client.run(timeout=1 if cancel else 0.1))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                if cancel:
                    task.cancel()
                with self.assertRaises(asyncio.CancelledError if cancel else TimeoutError):
                    await task
                self.assertFalse(finished.is_set())
                with self.assertRaisesRegex(RuntimeError, "already pending"):
                    peer.send_command()
                self.assertEqual(gateway.routes, ["custom"])
            finally:
                unblock.set()
                await asyncio.wait_for(finished.wait(), 1)
            gateway.inject = None
            # The worker may still be publishing its result after leaving send_data.
            async with asyncio.timeout(1):
                while True:
                    try:
                        peer.send_command()
                    except RuntimeError as err:
                        self.assertIn("already pending", str(err))
                        await asyncio.sleep(.001)
                    else:
                        break
            self.assertEqual(gateway.routes, ["custom", "custom"])

        asyncio.run(exercise(False))
        asyncio.run(exercise(True))

    def test_periodic_reply_precedes_gateway_error(self):
        async def exercise():
            client = controller.WMBController(cmd="diag", dst_addr=22, sink_ids=["custom"])
            sink, unblock = client._client, Event()
            message = protocol.MbMessage(header=0x47, version=2, cmd=protocol.CMD_DIAGNOSTICS)
            message.payload.payload_answer_frame.diagnostics_ans_frame.SetInParent()
            reply = client._mbproto._add_crc(message.SerializeToString())
            received = asyncio.Queue()

            def submit():
                sink.on_data_received("custom", 0, 22, 0, 66, 77, 0, 0, 1, reply)
                if len(sink._gateway.routes) == 1:
                    assert unblock.wait(3)
                    raise OSError("late gateway failure")

            sink._gateway.inject = submit
            task = asyncio.create_task(client.run_periodically(period=.01, timeout=.5,
                _callback=lambda *_: received.put_nowait(True)))
            try:
                await asyncio.wait_for(received.get(), 1)
                with self.assertRaisesRegex(RuntimeError, "already pending"):
                    client.send_command()
                self.assertEqual(sink._gateway.routes, ["custom"])
                unblock.set()
                await asyncio.wait_for(received.get(), 1)
            finally:
                unblock.set()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(exercise())

    def test_periodic_poll_resumes_after_its_own_slow_submission(self):
        async def exercise(cancel_while_waiting):
            client = controller.WMBController(cmd="diag", dst_addr=22, sink_ids=["custom"])
            sink = client._client
            entered, unblock, answered = asyncio.Event(), Event(), asyncio.Event()
            loop = asyncio.get_running_loop()
            message = protocol.MbMessage(header=0x47, version=2, cmd=protocol.CMD_DIAGNOSTICS)
            message.payload.payload_answer_frame.diagnostics_ans_frame.SetInParent()
            reply = client._mbproto._add_crc(message.SerializeToString())

            def submit():
                if not unblock.is_set():
                    loop.call_soon_threadsafe(entered.set)
                    assert unblock.wait(3)
                else:
                    sink.on_data_received("custom", 0, 22, 0, 66, 77, 0, 0, 1, reply)

            gateway = sink._gateway
            gateway.routes.clear()
            gateway.inject = submit
            task = asyncio.create_task(client.run_periodically(period=.02, timeout=.1,
                _callback=lambda *_: answered.set()))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                await asyncio.sleep(.2)  # The first deadline and next poll have passed.
                self.assertFalse(task.done())
                self.assertEqual(gateway.routes, ["custom"])
                with self.assertRaisesRegex(RuntimeError, "already pending"):
                    client.send_command()
                if not cancel_while_waiting:
                    unblock.set()
                    await asyncio.wait_for(answered.wait(), 1)
                    self.assertEqual(gateway.routes, ["custom", "custom"])
            finally:
                task.cancel()
                try:
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                finally:
                    unblock.set()
            # Cancellation while waiting must also let another caller use the route.
            gateway.inject = None
            async with asyncio.timeout(1):
                while True:
                    try:
                        client.send_command()
                        break
                    except RuntimeError as err:
                        self.assertIn("already pending", str(err))
                        await asyncio.sleep(.005)

        asyncio.run(exercise(False))
        asyncio.run(exercise(True))

    def test_cli_rejects_missing_or_invalid_reset_destination(self):
        for extra in ([], ['--dst-addr', '4294967296'],
                      ['--dst-addr', '22', '--protocol-version', '1']):
            with patch.object(sys, 'argv', ['wmbc', '--cmd', 'network_reset'] + extra):
                with patch('sys.stderr'), self.assertRaises(SystemExit) as error:
                    asyncio.run(cli.main())
                self.assertEqual(error.exception.code, 2)
        self.assertIsNone(controller.Gateway._instance)

    def test_cli_rejects_out_of_range_diagnostic_destination(self):
        argv = ["wmbc", "--cmd", "diag", "--dst-addr", "4294967318"]
        with patch.object(sys, "argv", argv), patch("sys.stderr", new_callable=StringIO) as stderr:
            with self.assertRaises(SystemExit) as error:
                asyncio.run(cli.main())
        self.assertEqual(error.exception.code, 2)
        self.assertIn("--dst-addr", stderr.getvalue())
        self.assertIsNone(controller.Gateway._instance)

    def test_cli_stops_before_transmitting_when_sink_start_fails(self):
        gateway = FakeGateway()
        argv = ["wmbc", "--cmd", "diag", "--dst-addr", "22", "--sink-id", "custom"]
        failures = [GatewayResult.GW_RES_INVALID_SINK_STATE, OSError("bus disconnected")]
        with (patch.object(controller.Gateway, "_instance", gateway),
              patch.object(sys, "argv", argv), patch.object(controller.WMBController, "run") as run,
              patch.object(gateway, "write_config", side_effect=failures)):
            for reason in ("GW_RES_INVALID_SINK_STATE", "bus disconnected"):
                with self.subTest(reason=reason), patch("sys.stderr", new_callable=StringIO) as stderr:
                    with self.assertRaises(SystemExit) as error:
                        asyncio.run(cli.main())
                    self.assertEqual(error.exception.code, 1)
                    self.assertIn("custom", stderr.getvalue())
                    self.assertIn(reason, stderr.getvalue())
        run.assert_not_awaited()
        self.assertFalse(gateway.sent)

    def test_cli_forwards_command_and_version(self):
        calls = []

        class CLIController:
            def __init__(self, **kwargs):
                calls.append(kwargs)

            def initialize_sink(self):
                pass

            async def run(self, quit=False):
                calls[-1]["quit"] = quit

        with patch.object(controller, 'WMBController', CLIController):
            with patch.object(sys, 'argv', ['wmbc', '--dst-addr', '22', '--cmd',
                                           'network_reset', '--sink-id', 'bench', '--reply-sink-id', 'second',
                                           '--csma-hops', '2']):
                asyncio.run(cli.main())
            with patch.object(sys, 'argv', ['wmbc', '--cmd', 'diag',
                                           '--protocol-version', '1']):
                asyncio.run(cli.main())
        self.assertTrue(all(call["quit"] for call in calls))
        self.assertEqual(calls[0]['protocol_version'], 3)
        self.assertEqual(calls[0]['cmd'], 'network_reset')
        self.assertEqual(calls[0]['sink_ids'], ['bench'])
        self.assertEqual(calls[0]['csma_hops'], 2)
        self.assertIsNone(calls[1]['csma_hops'])
        self.assertEqual(calls[0]['reply_sink_ids'], ['second'])
        self.assertEqual(calls[0]['dst_addr'], 22)
        self.assertEqual(calls[1]['protocol_version'], 1)
        self.assertEqual(calls[1]['dst_addr'], 21)


if __name__ == '__main__':
    unittest.main()
