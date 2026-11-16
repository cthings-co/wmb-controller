"""Integration with real gateway subscriptions and a private D-Bus daemon."""
import asyncio
from contextlib import ExitStack
from importlib.util import find_spec
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


def serve(name, directory, sink_id):
    from gi.repository import GLib
    from pydbus import SystemBus
    from pydbus.generic import signal
    from mbproto import mb_protocol_answers_pb2 as answers, mb_protocol_pb2 as protocol
    from mbproto.mb_protocol_iface import MBProto

    reply = protocol.MbMessage(header=0x47, version=2, cmd=protocol.CMD_NETWORK_RESET)
    reply.payload.payload_answer_frame.ack_frame.acknowladge = (
        answers.ACKNOWLADGE_NACK if name == "right" else answers.ACKNOWLADGE_ACK)
    encoded_reply = MBProto()._add_crc(reply.SerializeToString())

    class Sink:
        """
        <node><interface name='com.wirepas.sink.data1'>
          <signal name='MessageReceived'>
            <arg type='t'/><arg type='u'/><arg type='u'/><arg type='y'/><arg type='y'/>
            <arg type='u'/><arg type='y'/><arg type='y'/><arg type='ay'/>
          </signal>
          <method name='SendMessage'>
            <arg type='u' direction='in'/><arg type='y' direction='in'/>
            <arg type='y' direction='in'/><arg type='u' direction='in'/>
            <arg type='y' direction='in'/><arg type='b' direction='in'/>
            <arg type='y' direction='in'/><arg type='ay' direction='in'/>
            <arg type='u' direction='out'/>
          </method>
        </interface></node>
        """
        MessageReceived = signal()

        def emit(self):
            if (directory / "alternate").exists():
                pending = directory / "reply"
                if name == "right" and pending.exists():
                    payload = pending.read_bytes()
                    pending.unlink()
                    self.MessageReceived(10, 22, 1, 66, 77, 0, 0, 1, payload)
                return True
            release = directory / (name + "-relinquish")
            if release.exists():
                release.unlink()
                assert monitor.ReleaseName(service) == 1
                self.MessageReceived(10, 22, 1, 66, 77, 0, 0, 1, b"retired")
                # A round trip orders the retired signal before the standby emits.
                assert monitor.GetNameOwner(service) != owner
                (directory / "retired").touch()
            if name == "standby" and not (directory / "retired").exists():
                return True
            if (directory / "commands").exists() or monitor.GetNameOwner(service) != owner:
                return True
            self.MessageReceived(10, 22, 1, 66, 77, 0, 0, 1, name.encode())
            return True

        def SendMessage(self, *args):
            with (directory / "submitted").open("a") as out:
                print(name, file=out)
            if (directory / "alternate").exists():
                if name == "left":
                    valid, _, request = MBProto().decode_response(bytes(args[-1]))
                    assert valid
                    response = protocol.MbMessage(header=request.header, version=request.version, cmd=request.cmd)
                    if request.cmd == protocol.CMD_DIAGNOSTICS:
                        response.payload.payload_answer_frame.diagnostics_ans_frame.SetInParent()
                    else:
                        response.payload.payload_answer_frame.ack_frame.acknowladge = (
                            answers.ACKNOWLADGE_NACK if (directory / "nack").exists()
                            else answers.ACKNOWLADGE_ACK)
                    staged = directory / "staged"
                    staged.write_bytes(MBProto()._add_crc(response.SerializeToString()))
                    staged.rename(directory / "reply")
                    deadline = time.monotonic() + 3
                    while not (directory / "observed").exists() and time.monotonic() < deadline:
                        time.sleep(.005)
                    assert (directory / "observed").exists()
                    (directory / "send-returning").touch()
                return 0
            if not (directory / "slow").exists():
                self.MessageReceived(10, 22, 1, 66, 77, 0, 0, 1, encoded_reply)
                return 0
            # Remain in the real D-Bus call until the client's timeout has fired.
            limit = time.monotonic() + 4
            while not (directory / "release").exists() and time.monotonic() < limit:
                time.sleep(.01)
            (directory / "returned").touch()
            return 0

    sink = Sink()
    bus = SystemBus()
    service = "com.wirepas.sink." + sink_id
    owner = bus.con.get_unique_name()
    monitor = bus.get("org.freedesktop.DBus")
    with bus.register_object("/com/wirepas/sink", sink, None):
        (directory / name).write_text(str(monitor.RequestName(service, 0)))
        GLib.timeout_add(50, sink.emit)
        GLib.MainLoop().run()


async def exercise(directory):
    from wmbc.wmbc import WMBController

    monitors = [WMBController(sink_ids=[name])._client for name in ("left", "right")]
    async with asyncio.timeout(3):
        frames = await asyncio.gather(*(client.async_receive() for client in monitors))
    assert [frame.payload for frame in frames] == [b"left", b"right"]
    (directory / "commands").touch()
    left, right = [WMBController(cmd="network_reset", dst_addr=22, sink_ids=[name])
                   for name in ("left", "right")]
    ack, nack = await asyncio.gather(left.run(timeout=2), right.run(timeout=2), return_exceptions=True)
    assert ack is None and isinstance(nack, RuntimeError) and "rejected" in str(nack)
    assert sorted((directory / "submitted").read_text().splitlines()) == ["left", "right"]
    (directory / "submitted").unlink()
    (directory / "slow").touch()
    try:
        try:
            await right.run(timeout=.3)
        except TimeoutError:
            pass
        else:
            raise AssertionError("Unexpected reset success")
        assert (directory / "submitted").read_text().splitlines() == ["right"]
        assert not (directory / "returned").exists(), "gateway call blocked the asyncio loop"
    finally:
        (directory / "release").touch()


async def alternate_replies(directory):
    from wmbc.wmbc import WMBController

    monitor = WMBController(sink_ids=["sink1"])._client
    for cmd, version, nack in (("diag", 1, False), ("network_reset", 2, False),
                               ("network_reset", 2, True)):
        if nack:
            (directory / "nack").touch()
        routes = {} if version == 1 else dict(sink_ids=["sink0"], reply_sink_ids=["sink1"])
        client = WMBController(cmd=cmd, dst_addr=22, protocol_version=version, **routes)
        task = asyncio.create_task(client.run(quit=True, timeout=3))
        try:
            frame = await asyncio.wait_for(monitor.async_receive(), 2)
            assert client._matches_reply(frame.payload)
            if version == 2:
                # The transmitting sink is still blocked. A matching device
                # result is conclusive, but a second reset must stay excluded.
                try:
                    await asyncio.wait_for(asyncio.shield(task), 1)
                except RuntimeError as exc:
                    assert nack and "Device rejected" in str(exc)
                else:
                    assert not nack
                peer = WMBController(cmd=cmd, dst_addr=22, **routes)
                try:
                    peer.send_command()
                except RuntimeError as exc:
                    assert "already pending" in str(exc)
                else:
                    raise AssertionError("Released an in-flight reset route")
        finally:
            (directory / "observed").touch()  # Allow the first D-Bus SendMessage to return.
        if version == 1:
            await task
        async with asyncio.timeout(2):
            while not (directory / "send-returning").exists():
                await asyncio.sleep(.005)
            while True:
                with client._client._gateway._lock:
                    if client._client not in client._client._gateway._active:
                        break
                await asyncio.sleep(.005)
        (directory / "send-returning").unlink()
        expected = ["left", "right"] if version == 1 else ["left"]
        assert (directory / "submitted").read_text().splitlines() == expected
        (directory / "submitted").unlink()
        (directory / "observed").unlink()


    # The first call delivered a device reply through the other sink but
    # remained blocked for the rest of the command's submission deadline.
    client = WMBController(cmd="diag", dst_addr=22, protocol_version=1)
    task = asyncio.create_task(client.run(quit=True, timeout=.8))
    try:
        frame = await asyncio.wait_for(monitor.async_receive(), 2)
        assert client._matches_reply(frame.payload)
        try:
            await task
        except TimeoutError as exc:
            assert "Matching reply received" in str(exc)
        else:
            raise AssertionError("Reported success after submitting to only one sink")
        with client._client._gateway._lock:
            assert client._client in client._client._gateway._active
    finally:
        (directory / "observed").touch()
    async with asyncio.timeout(2):
        while True:
            with client._client._gateway._lock:
                if client._client not in client._client._gateway._active:
                    break
            await asyncio.sleep(.005)
    assert (directory / "submitted").read_text().splitlines() == ["left"]


async def slow_lookup(directory, cancel):
    from threading import Event
    from unittest.mock import patch
    from pydbus.bus import Bus
    from wmbc.wmbc import WMBController

    client = WMBController(cmd="network_reset", dst_addr=22, sink_ids=["left"])
    entered, unblock = Event(), Event()
    get_proxy = Bus.get

    def delayed(bus, name, *args, **kwargs):
        if name == "com.wirepas.sink.left":
            entered.set()
            assert unblock.wait(3)
        return get_proxy(bus, name, *args, **kwargs)

    with patch.object(Bus, "get", delayed):
        task = asyncio.create_task(client.run(timeout=3 if cancel else .3))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            if cancel:
                task.cancel()
            try:
                await task
            except (asyncio.CancelledError if cancel else TimeoutError):
                pass
            else:
                raise AssertionError("Command unexpectedly completed during discovery")
            assert not (directory / "submitted").exists()
        finally:
            unblock.set()

    # A successful command on the same route proves the earlier worker finished.
    async with asyncio.timeout(3):
        while True:
            try:
                await client.run(timeout=2)
                break
            except RuntimeError as error:
                assert "already pending" in str(error)
                await asyncio.sleep(.005)
    assert (directory / "submitted").read_text().splitlines() == ["left"]


def run_clients(directory, mode):
    os.environ["DBUS_SYSTEM_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
    if mode == "connection-retry":
        from unittest.mock import patch
        from gi.repository import GLib
        from wmbc.wmbc import Gateway, SinkCtrlNoComms, WMBController

        with patch("pydbus.SystemBus", side_effect=GLib.Error("disconnected")):
            try:
                WMBController(cmd="diag", dst_addr=22)
            except SinkCtrlNoComms as error:
                assert "system D-Bus" in str(error) and isinstance(error.__cause__, GLib.Error)
            else:
                raise AssertionError("Gateway opened on a disconnected bus")
        assert Gateway._instance is None
        WMBController(cmd="diag", dst_addr=22)
        return
    with ExitStack() as children:
        processes = {}

        def start(name, sink_id):
            child = children.enter_context(subprocess.Popen(
                [sys.executable, __file__, name, str(directory), sink_id]))
            processes[name] = child
            children.callback(child.terminate)
            limit = time.monotonic() + 5
            while not (directory / name).exists() or not (directory / name).stat().st_size:
                if child.poll() is not None or time.monotonic() >= limit:
                    raise RuntimeError(f"Test sink {name} did not start")
                time.sleep(.02)
            return int((directory / name).read_text())

        if mode == "alternate":
            (directory / "alternate").touch()
            assert start("left", "sink0") == 1
            assert start("right", "sink1") == 1
            asyncio.run(alternate_replies(directory))
            return
        assert start("left", "left") == 1
        if mode in ("lookup-timeout", "lookup-cancel"):
            asyncio.run(slow_lookup(directory, mode == "lookup-cancel"))
        elif mode in ("handoff", "startup", "disappear"):
            if mode != "handoff":
                from unittest.mock import Mock, patch
                from pydbus.bus import Bus

                if mode == "startup":
                    assert start("standby", "left") == 2
                get_proxy = Bus.get

                def handoff_during_discovery(bus, name, *args, **kwargs):
                    proxy = get_proxy(bus, name, *args, **kwargs)
                    if name != "org.freedesktop.DBus":
                        return proxy
                    monitor = Mock(wraps=proxy)

                    def get_owner(service):
                        if service != "com.wirepas.sink.left":
                            return proxy.GetNameOwner(service)
                        if mode == "disappear":
                            old = processes["left"]
                            if old.poll() is None:
                                old.terminate()
                                old.wait(timeout=2)
                            return proxy.GetNameOwner(service)
                        owner = proxy.GetNameOwner(service)
                        if not (directory / "retired").exists():
                            (directory / "left-relinquish").touch()
                            until = time.monotonic() + 3
                            while not (directory / "retired").exists():
                                if time.monotonic() >= until:
                                    raise TimeoutError("Sink did not transfer ownership")
                                time.sleep(.005)
                        return owner

                    monitor.GetNameOwner.side_effect = get_owner
                    return monitor

                children.enter_context(patch.object(Bus, "get", handoff_during_discovery))

            async def replace_owner():
                from wmbc.wmbc import WMBController

                monitor = WMBController(sink_ids=["left"])._client
                replacement = "replacement" if mode == "disappear" else "standby"
                if mode == "handoff":
                    assert (await asyncio.wait_for(monitor.async_receive(), 2)).payload == b"left"
                    assert start("standby", "left") == 2
                    (directory / "left-relinquish").touch()
                elif mode == "disappear":
                    assert not monitor._gateway.sink_manager.get_sinks()
                    assert start(replacement, "left") == 1
                async with asyncio.timeout(3):
                    while True:
                        frame = await monitor.async_receive()
                        assert frame.payload != b"retired"
                        if frame.payload == replacement.encode():
                            break
                (directory / "commands").touch()
                command = WMBController(cmd="network_reset", dst_addr=22, sink_ids=["left"])
                assert await command.run(timeout=2) is None
                assert (directory / "submitted").read_text().splitlines() == [replacement]

            asyncio.run(replace_owner())
        else:
            assert start("right", "right") == 1
            asyncio.run(exercise(directory))


@unittest.skipUnless(shutil.which("dbus-run-session") and find_spec("wirepas_gateway"),
                     "requires dbus-run-session and the gateway bindings")
class GatewayTests(unittest.TestCase):
    def test_cli_with_unavailable_system_bus(self):
        root = str(Path(__file__).resolve().parents[1])
        with tempfile.TemporaryDirectory() as path:
            env = dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=f"unix:path={path}/missing",
                       PYTHONPATH=os.pathsep.join((root, os.environ.get("PYTHONPATH", ""))))
            result = subprocess.run([sys.executable, "-m", "wmbc", "--cmd", "diag"],
                                    cwd=root, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn("system D-Bus", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def run_bus(self, mode):
        with tempfile.TemporaryDirectory() as path:
            root = str(Path(__file__).resolve().parents[1])
            env = dict(os.environ, PYTHONPATH=os.pathsep.join((root, os.environ.get("PYTHONPATH", ""))))
            subprocess.run(["dbus-run-session", "--", sys.executable, __file__, mode, path],
                           env=env, check=True, timeout=20)

    def test_alternate_reply_during_first_submission(self):
        self.run_bus("alternate")

    def test_two_controllers_and_slow_submission(self):
        self.run_bus("clients")

    def test_gateway_can_retry_after_connection_failure(self):
        self.run_bus("connection-retry")

    def test_handoff_during_initial_discovery(self):
        self.run_bus("startup")

    def test_timeout_and_cancellation_during_proxy_lookup(self):
        for mode in ("lookup-timeout", "lookup-cancel"):
            with self.subTest(mode=mode):
                self.run_bus(mode)

    def test_sink_lost_between_enumeration_and_owner_lookup(self):
        self.run_bus("disappear")

    def test_queued_sink_replaces_live_owner(self):
        self.run_bus("handoff")


if __name__ == "__main__":
    action, path = sys.argv[1:3]
    if action in ("alternate", "clients", "handoff", "startup", "disappear", "lookup-timeout", "lookup-cancel",
                  "connection-retry"):
        run_clients(Path(path), action)
    else:
        serve(action, Path(path), sys.argv[3])
