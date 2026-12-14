"""Reconnection and concurrent batch users of the WMBC gateway."""
import asyncio
import gc
from threading import Event
import unittest
from unittest.mock import patch

from mbproto import mb_protocol_answers_pb2 as answers, mb_protocol_pb2 as protocol
from test_network_reset import FakeGateway, GatewayResult, controller


class ReadinessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.gateway = FakeGateway()
        self.enterContext(patch.object(controller.Gateway, "_instance", self.gateway))
        self.diag = controller.WMBController(cmd="diag", dst_addr=22, sink_ids="custom")
        self.codec = self.diag._mbproto

    def emit(self, *, version=3, ack=None, src=22, sink="custom", ep=66):
        msg = protocol.MbMessage(header=0x47, version=version, cmd=protocol.CMD_DIAGNOSTICS)
        frame = msg.payload.payload_answer_frame
        if ack is None:
            frame.diagnostics_ans_frame.SetInParent()
        else:
            frame.ack_frame.acknowladge = ack
        self.gateway.on_data_received(sink, 0, src, 1, ep, 77, 0, 0, 1,
                                      self.codec._add_crc(msg.SerializeToString()))

    async def test_batch_shares_one_live_probe_and_waits_for_gateway_release(self):
        arrived, unblock = Event(), Event()

        def send():
            self.emit(version=1)
            arrived.set()
            unblock.wait(2)

        self.gateway.inject = send
        requests = [asyncio.create_task(self.diag.wait_until_ready(timeout=1)) for _ in range(16)]
        try:
            self.assertTrue(await asyncio.to_thread(arrived.wait, 1))
            requests[-1].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await requests[-1]
            with self.assertRaises(TimeoutError):
                await self.diag.wait_until_ready(timeout=.01)
            self.assertFalse(any(t.done() for t in requests[:-1]))
            self.assertEqual(len(self.gateway.sent), 1)
        finally:
            unblock.set()
        replies = await asyncio.gather(*requests[:-1])
        self.assertTrue(all(r is replies[0] for r in replies))
        self.assertFalse(self.gateway._active)
        self.assertFalse(self.gateway._probes)
        await self.diag.wait_until_ready(timeout=1)
        self.assertEqual(len(self.gateway.sent), 2)

    async def test_wrong_address_endpoint_sink_and_plain_acks_cannot_open_batch(self):
        def unrelated():
            self.emit(src=23)
            self.emit(ep=77)
            self.emit(sink="elsewhere")

        self.gateway.inject = unrelated
        with self.assertRaises(TimeoutError):
            await self.diag.wait_until_ready(timeout=.05)
        for ack in (answers.ACKNOWLADGE_ACK, answers.ACKNOWLADGE_NACK):
            self.gateway.inject = lambda: self.emit(ack=ack)
            with self.assertRaisesRegex(RuntimeError, "diagnostic response"):
                await self.diag.wait_until_ready(timeout=1)
        self.assertFalse(self.gateway._probes)
        self.assertEqual(len(self.gateway.sent), 3)

    async def test_cancelled_probe_does_not_send_the_requested_reset(self):
        reset = controller.WMBController(cmd="network_reset", dst_addr=22, sink_ids="custom")
        sent = Event()
        self.gateway.inject = sent.set
        task = asyncio.create_task(reset.wait_until_ready())
        self.assertTrue(await asyncio.to_thread(sent.wait, 1))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.gateway._probes)
        self.assertEqual(self.gateway.sent, [self.codec.create_diagnostics()])

    async def test_timed_out_waiter_does_not_leak_a_later_probe_error(self):
        loop = asyncio.get_running_loop()
        errors, started, stop = [], asyncio.Event(), asyncio.Event()

        async def fail():
            started.set()
            await stop.wait()
            raise RuntimeError("probe failed")

        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda loop, context: errors.append(context["message"]))
        try:
            owner = asyncio.create_task(self.gateway.probe("route", fail, 1))
            await asyncio.wait_for(started.wait(), 1)
            with self.assertRaises(TimeoutError):
                await self.gateway.probe("route", fail, .01)
            stop.set()
            with self.assertRaisesRegex(RuntimeError, "probe failed"):
                await owner
            del owner
            await asyncio.sleep(0)
            gc.collect()
            self.assertEqual(errors, [])
        finally:
            loop.set_exception_handler(previous)

    async def test_slow_gateway_cannot_release_batch_on_early_device_reply(self):
        unblock = Event()

        def send():
            self.emit()
            unblock.wait(2)

        self.gateway.inject = send
        try:
            with self.assertRaises(controller._ExchangeTimeout) as caught:
                await self.diag.wait_until_ready(timeout=.1)
            self.assertFalse(caught.exception.released.done())
            with self.assertRaisesRegex(RuntimeError, "already pending"):
                self.diag.send_command()
        finally:
            unblock.set()
        await asyncio.wait_for(asyncio.wrap_future(caught.exception.released), 1)
        self.assertEqual(len(self.gateway.sent), 1)
        self.assertFalse(self.gateway._active)

    async def test_different_routes_do_not_share_success(self):
        self.gateway.available = ("custom", "other")
        other = controller.WMBController(cmd="diag", dst_addr=22, sink_ids="other")
        sent = Event()
        self.gateway.inject = sent.set
        task = asyncio.create_task(self.diag.wait_until_ready(timeout=1))
        self.assertTrue(await asyncio.to_thread(sent.wait, 1))
        # The existing cross-sink guard must still reject ambiguous diagnostics.
        with self.assertRaisesRegex(RuntimeError, "already pending"):
            await other.wait_until_ready(timeout=1)
        self.emit()
        await task
        self.assertEqual(self.gateway.routes, ["custom"])
        self.assertFalse(self.gateway._probes)

    async def test_requires_finite_wait_and_addressed_command(self):
        for timeout in (0, -1, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                await self.diag.wait_until_ready(timeout)
        for options in (dict(cmd="diag", dst_addr=0xFFFFFFFF), dict(dst_addr=22)):
            with self.assertRaises(ValueError):
                await controller.WMBController(**options).wait_until_ready()
        self.assertFalse(self.gateway.sent)

    async def test_legacy_and_passive_return_route(self):
        self.gateway.available = ("custom", "passive")
        client = controller.WMBController(cmd="modbus_1s", dst_addr=22, target_port=1,
                                          modbus_frame=bytes.fromhex("010300000001840a"),
                                          sink_ids=self.gateway.available, protocol_version=1)
        self.gateway.inject = lambda: self.emit(sink="passive", version=1)
        await client.wait_until_ready(timeout=1)
        self.assertEqual(self.gateway.routes, ["custom"])
        msg = self.codec.decode_response(self.gateway.sent[0])[2]
        self.assertEqual((msg.cmd, msg.version), (protocol.CMD_DIAGNOSTICS, 1))

    async def test_poll_uses_first_reply_then_rechecks_after_timeout(self):
        received, done = [], asyncio.Event()
        deadlines = []
        original = controller.CommandSink.exchange_with_release

        async def exchange(client, payload, matches, timeout, **kwargs):
            deadlines.append(timeout)
            # Simulate the short operational timeout without sleeping five seconds.
            if len(deadlines) == 2:
                timeout = .02
            return await original(client, payload, matches, timeout, **kwargs)

        def send():
            if len(self.gateway.sent) != 2:
                self.emit(version=1 if len(self.gateway.sent) == 1 else 3)

        def receive(msg, unused):
            received.append(msg.version)
            if len(received) == 2:
                done.set()

        self.gateway.inject = send
        with patch.object(controller.CommandSink, "exchange_with_release", exchange):
            task = asyncio.create_task(self.diag.run_periodically(period=.01, _callback=receive))
            try:
                await asyncio.wait_for(done.wait(), 1)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(received, [1, 3])
        self.assertEqual(deadlines, [60, 5, 60])
        self.assertEqual(len(self.gateway.sent), 3)

    def answer_latest(self):
        sink = self.gateway.routes[-1]
        msg = self.codec.decode_response(self.gateway.sent[-1])[2]
        if msg.cmd == protocol.CMD_DIAGNOSTICS:
            self.emit(sink=sink)
            return
        reply = protocol.MbMessage(header=0x47, version=3, cmd=msg.cmd, request_id=msg.request_id)
        response = reply.payload.payload_answer_frame.modbus_response_frame
        response.modbus_port = msg.payload.payload_cmd_frame.modbus_one_shot_frame.modbus_port
        response.modbus_frame = bytes.fromhex("01030200017984")
        self.gateway.on_data_received(sink, 0, 22, 1, 66, 77, 0, 0, 1,
                                      self.codec._add_crc(reply.SerializeToString()))

    def reader(self, port=1):
        return controller.WMBController(cmd="modbus_1s", dst_addr=22, target_port=port,
                                        modbus_frame=bytes.fromhex("010300000001840a"),
                                        sink_ids=self.gateway.available)

    async def test_two_ports_share_the_probe_and_take_turns_after_it(self):
        started, unblock = Event(), Event()
        received, done = [], asyncio.Event()

        def send():
            if len(self.gateway.sent) == 1:
                started.set()
                unblock.wait(2)
            self.answer_latest()

        def receive(msg, unused):
            received.append(msg.payload.payload_answer_frame.modbus_response_frame.modbus_port)
            if len(received) == 2:
                done.set()

        self.gateway.inject = send
        tasks = [asyncio.create_task(self.reader(port).run_periodically(_callback=receive))
                 for port in (1, 2)]
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            unblock.set()
            await asyncio.wait_for(done.wait(), 1)
            self.assertCountEqual(received, [1, 2])
            self.assertEqual(len(self.gateway.sent), 3)
            self.assertFalse(any(t.done() for t in tasks))
        finally:
            unblock.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_two_ports_also_take_turns_with_an_explicit_timeout(self):
        started, unblock = Event(), Event()
        results = asyncio.Queue()

        def send():
            if len(self.gateway.sent) == 1:
                started.set()
                unblock.wait(2)
            self.answer_latest()

        def poll(port):
            return asyncio.create_task(self.reader(port).run_periodically(
                timeout=.5, _callback=lambda msg, _: results.put_nowait(
                    msg.payload.payload_answer_frame.modbus_response_frame.modbus_port)))

        self.gateway.inject = send
        tasks = [poll(1)]
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            tasks.append(poll(2))
            await asyncio.sleep(0)
            self.assertFalse(tasks[1].done())
            unblock.set()
            self.assertEqual([await asyncio.wait_for(results.get(), 1) for _ in tasks], [1, 2])
            self.assertEqual(len(self.gateway.sent), 2)
        finally:
            unblock.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_slow_second_sink_does_not_invalidate_an_automatic_diagnostic(self):
        self.gateway.available = ("sink0", "sink1")
        for explicit in (False, True):
            unblock = Event()
            options = {"sink_ids": self.gateway.available} if explicit else {}
            diag = controller.WMBController(cmd="diag", dst_addr=22, **options)

            def send():
                if self.gateway.routes[-1] == "sink0":
                    self.emit(sink="sink0")
                else:
                    unblock.wait(2)

            self.gateway.inject = send
            try:
                if explicit:
                    with self.assertRaisesRegex(TimeoutError, "all selected sinks"):
                        await diag.run(quit=True, timeout=.1)
                else:
                    with self.assertLogs(level="WARNING"):
                        await diag.run(quit=True, timeout=.1)
                with self.assertRaises(controller._CommandBusy):
                    await diag.run(quit=True, timeout=.1)
                self.assertEqual(self.gateway.routes[-2:], ["sink0", "sink1"])
            finally:
                unblock.set()
                async with asyncio.timeout(1):
                    while True:
                        with self.gateway._lock:
                            if not self.gateway._active:
                                break
                        await asyncio.sleep(.001)

    async def test_automatic_diagnostics_survive_one_failed_sink(self):
        self.gateway.available = ("sink0", "sink1")
        results = asyncio.Queue()

        def send():
            if self.gateway.routes[-1] == "sink0":
                raise OSError("disconnected")
            self.emit(sink="sink1")

        def reject():
            if self.gateway.routes[-1] == "sink1":
                self.gateway.gateway_result = GatewayResult.GW_RES_ACCESS_DENIED
            else:
                self.gateway.gateway_result = GatewayResult.GW_RES_OK
                self.emit(sink="sink0")

        self.gateway.inject = send
        diag = controller.WMBController(cmd="diag", dst_addr=22)
        with self.assertLogs(level="WARNING") as logs:
            task = asyncio.create_task(diag.run_periodically(
                period=.02, _callback=lambda *_: results.put_nowait(True)))
            try:
                await asyncio.wait_for(results.get(), 1)
                self.gateway.inject = reject
                await asyncio.wait_for(results.get(), 1)
                self.assertFalse(task.done())
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertIn("sink0", logs.output[0])
        self.assertTrue(any("GW_RES_ACCESS_DENIED" in line for line in logs.output))

    async def test_modbus_read_waits_and_only_returns_modbus_result(self):
        received, done = [], asyncio.Event()

        def receive(msg, unused):
            received.append(msg.cmd)
            done.set()

        self.gateway.inject = self.answer_latest
        task = asyncio.create_task(self.reader().run_periodically(_callback=receive))
        try:
            await asyncio.wait_for(done.wait(), 1)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(received, [protocol.CMD_MODBUS_ONE_SHOT])
        self.assertEqual([self.codec.decode_response(b)[2].cmd for b in self.gateway.sent],
                         [protocol.CMD_DIAGNOSTICS, protocol.CMD_MODBUS_ONE_SHOT])

    async def test_read_poll_survives_an_existing_diagnostic_or_cancelled_owner(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                started, unblock = Event(), Event()
                done = asyncio.Event()

                def send():
                    if not started.is_set():
                        started.set()
                        unblock.wait(2)
                    self.answer_latest()

                self.gateway.inject = send
                command = self.diag.wait_until_ready() if cancel else self.diag.run(quit=True)
                owner = asyncio.create_task(command)
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                read = asyncio.create_task(self.reader().run_periodically(
                    period=.02, _callback=lambda *_: done.set()))
                try:
                    await asyncio.sleep(0)  # let the reader try to acquire the diagnostic route
                    if cancel:
                        owner.cancel()
                    unblock.set()
                    await asyncio.wait_for(done.wait(), 1)
                    self.assertFalse(read.done())
                finally:
                    unblock.set()
                    read.cancel()
                    await asyncio.gather(owner, read, return_exceptions=True)

    async def test_read_rechecks_on_handoff_and_replacement_without_replaying(self):
        self.gateway.available = ("left", "right")
        done = asyncio.Event()
        calls = []

        def send():
            sink = self.gateway.routes[-1]
            command = self.codec.decode_response(self.gateway.sent[-1])[2].cmd
            calls.append((sink, self.gateway.owners.get(sink), command))
            if len(calls) == 1:
                self.gateway.available = ("right",)
            self.answer_latest()

        def receive(msg, unused):
            if self.gateway.owners:
                done.set()
            else:
                self.gateway.owners["right"] = "replacement"

        self.gateway.inject = send
        read = asyncio.create_task(self.reader().run_periodically(period=.03, _callback=receive))
        try:
            await asyncio.wait_for(done.wait(), 1)
        finally:
            read.cancel()
            await asyncio.gather(read, return_exceptions=True)
        self.assertEqual(calls, [
            ("left", None, protocol.CMD_DIAGNOSTICS),
            ("right", None, protocol.CMD_DIAGNOSTICS),
            ("right", None, protocol.CMD_MODBUS_ONE_SHOT),
            ("right", "replacement", protocol.CMD_DIAGNOSTICS),
            ("right", "replacement", protocol.CMD_MODBUS_ONE_SHOT),
        ])

    async def test_disappearing_sink_reprobes_reads_but_never_retries_a_write(self):
        self.gateway.available = ("left", "right")

        def send():
            if self.gateway.routes[-1] == "left":
                self.gateway.available = ("right",)
                raise OSError("old service disconnected")
            self.answer_latest()

        self.gateway.inject = send
        done = asyncio.Event()
        read = asyncio.create_task(self.reader().run_periodically(period=.02, _callback=lambda *_: done.set()))
        try:
            await asyncio.wait_for(done.wait(), 1)
        finally:
            read.cancel()
            await asyncio.gather(read, return_exceptions=True)
        self.assertEqual(self.gateway.routes, ["left", "right", "right"])
        self.assertEqual([self.codec.decode_response(b)[2].cmd for b in self.gateway.sent],
                         [protocol.CMD_DIAGNOSTICS, protocol.CMD_DIAGNOSTICS, protocol.CMD_MODBUS_ONE_SHOT])

        self.gateway.available = ("left", "right")
        write = controller.WMBController(cmd="modbus_1s", dst_addr=22, target_port=1,
                                         modbus_frame=bytes.fromhex("010600010003980b"),
                                         sink_ids=self.gateway.available)
        with self.assertRaises(controller.SinkCtrlNoComms):
            await asyncio.wait_for(write.run_periodically(period=.02), 1)
        self.assertEqual(self.gateway.routes[3:], ["left"])
