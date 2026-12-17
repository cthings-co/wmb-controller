import asyncio
from concurrent.futures import Future
from functools import cached_property, partial
import logging
import math
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from weakref import WeakSet

from crccheck.crc import Crc16Modbus
from wsctrl.receive_queue import ReceiveQueue
from wirepas_gateway.dbus.sink_manager import DBUS_SINK_PREFIX, Sink
from wirepas_mesh_messaging import GatewayResultCode
from wsctrl.exceptions import SinkCtrlNoComms
from wsctrl.sink_ctrl import Nbor, SinkController, WirepasResponse
from mbproto import mb_protocol_answers_pb2 as answers, mb_protocol_pb2 as protocol
from mbproto.mb_protocol_iface import MBProto
from wmbc.routing import validate_csma_route
from wmbc import _is_unicast, DEFAULT_PROTOCOL_VERSION, validate_command_destination
from wmbc import validate_network_reset_destination as validate_network_reset_destination


logging.basicConfig(level=logging.INFO)

_DEFAULT_TIMEOUT = object()
_READY_TIMEOUT = 60


class _ExchangeTimeout(TimeoutError):
    """The reply deadline expired. A retry can wait for the route to be released."""

    def __init__(self, released, message="No matching reply before timeout. Command outcome is unknown."):
        super().__init__(message)
        self.released = released


class _RetryableSubmissionError(RuntimeError):
    """A temporary condition prevented successful gateway submission."""


class _CommandBusy(RuntimeError):
    """A conflicting exchange owns the route. No submission was attempted."""

    def __init__(self, released):
        super().__init__("A matching command is already pending")
        self.released = released


_TEMPORARY_GATEWAY_RESULTS = {
    GatewayResultCode.GW_RES_INTERNAL_ERROR, GatewayResultCode.GW_RES_INVALID_SINK_STATE,
    GatewayResultCode.GW_RES_SINK_OUT_OF_MEMORY, GatewayResultCode.GW_RES_SINK_TIMEOUT,
}


class _SinkRoute:
    def __init__(self, bus, sink_id, owner):
        self._bus = bus
        self.sink_id = sink_id
        self.unique_name = owner

    @cached_property
    def sink(self):
        # Resolve the well-known name when a command needs the service. Slow
        # or disappearing sinks must not block discovery on the receiver thread.
        proxy = self._bus.get(DBUS_SINK_PREFIX + self.sink_id, "/com/wirepas/sink")
        return Sink(self._bus, proxy, self.sink_id, self.unique_name, None, None)


class _SinkManager:
    def __init__(self, bus):
        self._bus = bus
        self._monitor = bus.get("org.freedesktop.DBus")
        self._sinks = {}
        self._available = ()
        self.sender_to_name = {}
        subscription = bus.subscribe(sender="org.freedesktop.DBus", iface="org.freedesktop.DBus",
                                     object="/org/freedesktop/DBus", signal="NameOwnerChanged",
                                     signal_fired=self._on_name_owner_changed)
        try:
            for name in self._monitor.ListNames():
                if name.startswith(DBUS_SINK_PREFIX):
                    self._refresh(name)
        except Exception:
            subscription.unsubscribe()
            raise

    def _on_name_owner_changed(self, sender, path, iface, signal, params):
        name = params[0]
        if name.startswith(DBUS_SINK_PREFIX):
            # A queued startup event can predate the owner found during enumeration.
            self._refresh(name)

    def _refresh(self, name):
        from gi.repository import Gio, GLib

        sink_id = name[len(DBUS_SINK_PREFIX):]
        previous = self._sinks.get(sink_id)
        try:
            owner = self._monitor.GetNameOwner(name)
        except GLib.Error as exc:
            if not exc.matches(Gio.dbus_error_quark(), Gio.DBusError.NAME_HAS_NO_OWNER):
                raise
            owner = None

        if previous is not None and previous.unique_name == owner:
            return

        if previous is not None:
            self.sender_to_name.pop(previous.unique_name, None)
            del self._sinks[sink_id]
        if owner is not None:
            self._sinks[sink_id] = _SinkRoute(self._bus, sink_id, owner)
            self.sender_to_name[owner] = sink_id
        # The receiver owns the maps. Command threads see a complete snapshot.
        self._available = tuple(self._sinks.values())

    def get_sinks(self):
        return self._available


class Gateway:
    """One D-Bus receiver for all WMBC clients in this process."""

    _instance = None
    _instance_lock = Lock()

    def __init__(self, sink_manager):
        self.sink_manager = sink_manager
        self._lock = Lock()
        self._clients = WeakSet()
        self._active = {}
        self._probes = {}

    @classmethod
    def _open(cls):
        from gi.repository import GLib
        from pydbus import SystemBus

        ready = Future()

        def run():
            # Bind subscriptions to this receiver thread's own GLib context.
            # Running the default context here would dispatch the caller's GLib events too.
            try:
                context = GLib.MainContext.new()
                context.push_thread_default()
                try:
                    bus = SystemBus()
                    gateway = cls(_SinkManager(bus))
                    bus.subscribe(iface="com.wirepas.sink.data1", object="/com/wirepas/sink",
                                  signal="MessageReceived", signal_fired=gateway._on_bus_message)
                    gateway.loop = GLib.MainLoop.new(context, False)
                    ready.set_result(gateway)
                    gateway.loop.run()
                finally:
                    context.pop_thread_default()
            except Exception as exc:
                if ready.done():
                    logging.exception("WMBC D-Bus receiver stopped")
                else:
                    ready.set_exception(exc)

        Thread(target=run, name="wmbc-dbus", daemon=True).start()
        try:
            return ready.result()
        except (GLib.Error, OSError) as exc:
            raise SinkCtrlNoComms(f"Cannot connect to the Wirepas gateway over system D-Bus: {exc}") from exc

    @classmethod
    def connect(cls, client):
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls._open()
            gateway = cls._instance
        with gateway._lock:
            gateway._clients.add(client)
        return gateway

    def _on_bus_message(self, sender, path, iface, signal, params):
        # Signals from the retired owner can already be in flight.
        self.on_data_received(self.sink_manager.sender_to_name.get(sender), *params)

    def on_data_received(self, sink_id, *fields, **named_fields):
        if sink_id is None:
            return
        with self._lock:
            clients = tuple(self._clients)
        for client in clients:
            client.on_data_received(sink_id, *fields, **named_fields)

    def reserve(self, client, sinks):
        # Legacy firmware routes replies to any sink. Different transmit routes
        # therefore cannot distinguish two v1 requests to the same node.
        cmd = client.command[1] if client.command is not None else None
        with self._lock:
            for other, (routes, released) in self._active.items():
                same_device = (client.dst == other.dst or not _is_unicast(client.dst)
                               or not _is_unicast(other.dst))
                same_command = other.command is not None and cmd == other.command[1]
                if other is client or (same_device and same_command
                                       and (cmd != protocol.CMD_NETWORK_RESET or sinks & routes)):
                    raise _CommandBusy(released)
            released = Future()
            # The reservation is live. A cancelled waiter cannot release it.
            released.set_running_or_notify_cancel()
            self._active[client] = sinks, released
            return released

    def release(self, client):
        with self._lock:
            _, released = self._active.pop(client)
        released.set_result(None)

    async def probe(self, route, check, timeout):
        """Share only a live check. A previous success says nothing about a new boot."""
        owner = Future()
        with self._lock:
            pending = self._probes.setdefault(route, owner)
            if pending is owner:
                # Cancellation of a loop-local waiter must not cancel the
                # shared future or strand a shielded wrapper on later failure.
                owner.set_running_or_notify_cancel()
        if pending is not owner:
            async with asyncio.timeout(timeout):
                return await asyncio.wrap_future(pending)
        try:
            try:
                response = await check()
            finally:
                # Retire the probe before waking callers on other event loops.
                with self._lock:
                    del self._probes[route]
        except asyncio.CancelledError:
            owner.set_exception(_RetryableSubmissionError("Readiness probe interrupted"))
            raise
        except Exception as exc:
            owner.set_exception(exc)
            raise
        else:
            owner.set_result(response)
            return response


def _matches_rtu(request, response):
    if len(request) < 4 or len(response) < 4 or request[0] != response[0]:
        return False
    if Crc16Modbus.calc(response[:-2]) != int.from_bytes(response[-2:], "little"):
        return False
    function = request[1]
    if response[1] == (function | 0x80):
        return len(response) == 5
    if response[1] != function:
        return False
    if function in (1, 2, 3, 4, 23):
        if len(request) < 8:
            return False
        count = int.from_bytes(request[4:6], "big")
        size = (count + 7) // 8 if function in (1, 2) else 2 * count
        return size > 0 and len(response) == size + 5 and response[2] == size
    if function in (5, 6, 15, 16, 22):
        end = 8 if function == 22 else 6
        return len(request) >= end + 2 and len(response) == end + 2 and request[2:end] == response[2:end]
    return True


class CommandSink:
    """A logical controller with its own destination, reply and monitor queue."""

    _default_sink_ids = ("sink0", "sink1")

    def __init__(self, dst, src_ep=1, dst_ep=1, *, command=None, network_reset=False,
                 sink_ids=None, reply_sink_ids=None, pm=False, csma_hops=None):
        self.dst = dst
        self.src_ep = src_ep
        self.dst_ep = dst_ep
        self.command = command
        self._network_reset = network_reset
        self._lock = Lock()
        self._pending = None
        self._promiscuous = pm
        self._monitor = None
        if pm:
            self.start_monitoring()
        if sink_ids is not None:
            sink_ids = (sink_ids,) if isinstance(sink_ids, str) else tuple(sink_ids)
        validate_csma_route(csma_hops, dst, sink_ids, monitor=pm)
        self._csma_hops = csma_hops
        if network_reset and sink_ids is not None and (len(sink_ids) != 1 or not sink_ids[0]):
            raise ValueError("network_reset requires one --sink-id")
        self._sink_ids = None if sink_ids is None else tuple(dict.fromkeys(sink_ids))
        self._failed_starts = frozenset()
        if isinstance(reply_sink_ids, str):
            reply_sink_ids = (reply_sink_ids,)
        self._reply_sinks = frozenset(reply_sink_ids or ())
        if self._reply_sinks and (command is None or not all(
                isinstance(name, str) and name for name in self._reply_sinks)):
            raise ValueError("--reply-sink-id requires a command and a nonempty sink ID")
        monitor_ids = self._sink_ids
        if monitor_ids is None and command is not None:
            monitor_ids = self._default_sink_ids
        self._monitor_sinks = None if monitor_ids is None else self._reply_sinks.union(monitor_ids)
        self._gateway = Gateway.connect(self)

    def start_monitoring(self):
        with self._lock:
            self._monitor = ReceiveQueue()

    @property
    def monitor_dropped(self):
        with self._lock:
            return self._monitor.dropped if self._monitor is not None else 0

    def stop_monitoring(self):
        with self._lock:
            self._monitor = None

    async def async_receive(self):
        with self._lock:
            queue = self._monitor
        return await queue.async_get()

    def _selected(self):
        available = {sink.sink_id: sink for sink in self._gateway.sink_manager.get_sinks()}
        with self._lock:
            if self._network_reset and self._sink_ids is None:
                if len(available) != 1:
                    raise ValueError("Select one available sink with --sink-id for network_reset")
                # Bind an automatically selected reset to the same sink for its lifetime.
                self._sink_ids = tuple(available)
            ids = self._default_sink_ids if self._sink_ids is None else self._sink_ids
            if self._network_reset and self._sink_ids[0] not in available:
                raise ValueError(f"Sink {self._sink_ids[0]} is unavailable")
        sinks = [available[name] for name in ids if name in available]
        if self.command is not None and not sinks:
            raise _RetryableSubmissionError("No selected transmit sink is available")
        return sinks

    def _command_routes(self):
        sinks = self._selected()
        # A restarted service can be used again even under the same sink ID.
        with self._lock:
            failed = self._failed_starts
        if failed:
            sinks = [s for s in sinks if (s.sink_id, s.unique_name) not in failed]
            if self.command is not None and not sinks:
                raise _RetryableSubmissionError("No selected transmit sink started successfully")
        if self.command and self.command[1] != protocol.CMD_DIAGNOSTICS:
            # Other selected sinks can receive the reply to this one transmission.
            return sinks[:1], self._reply_sinks.union(s.sink_id for s in sinks[1:])
        return sinks, self._reply_sinks

    @staticmethod
    def _route_key(sinks):
        # A restarted D-Bus service can reuse the same logical sink ID.
        return tuple((s.sink_id, s.unique_name) for s in sinks)

    def transmit_route(self):
        sinks, _ = self._command_routes()
        return self._route_key(sinks)

    def _set_started(self, started):
        action = "start" if started else "stop"
        failures = []
        failed = set()
        first_bus_error = None
        sinks = self._selected()
        for route in sinks:
            try:
                result = route.sink.write_config({"started": started})
            except Exception as exc:
                if first_bus_error is None:
                    first_bus_error = exc
                failures.append(f"{route.sink_id} ({exc})")
            else:
                if result == GatewayResultCode.GW_RES_OK:
                    continue
                failures.append(f"{route.sink_id} ({result.name})")
            failed.add((route.sink_id, route.unique_name))
        if started and self._sink_ids is None:
            with self._lock:
                self._failed_starts = frozenset(failed)
        if failures:
            message = f"Failed to {action} sinks: {', '.join(failures)}"
            if started and self._sink_ids is None and len(failed) < len(sinks):
                logging.warning("%s. Continuing with the other default sink.", message)
                return
            if first_bus_error is not None:
                raise SinkCtrlNoComms(message) from first_bus_error
            raise RuntimeError(message)

    def initialize_sink(self):
        self._set_started(True)

    def deinitialize_sink(self):
        self._set_started(False)

    def _submit(self, payload, sinks, begin=None, accepted=None):
        rejections = []
        bus_errors = []
        for route in sinks:
            try:
                send_data = route.sink.send_data  # Proxy discovery may block.
                if begin is not None and not begin(route.sink_id):
                    return False
                result = send_data(self.dst, self.src_ep, self.dst_ep,
                                   SinkController.DEFAULT_QOS, SinkController.DEFAULT_DELAY_MS,
                                   payload, self._csma_hops is not None,
                                   self._csma_hops or SinkController.MAX_HOP_LIMIT)
            except _RetryableSubmissionError:
                raise
            except Exception as exc:
                if self._network_reset:
                    raise
                if self._sink_ids is None and len(sinks) > 1:
                    bus_errors.append((route.sink_id, exc))
                    continue
                raise SinkCtrlNoComms(f"Bus error: {exc}") from exc
            if result != GatewayResultCode.GW_RES_OK:
                rejections.append((route.sink_id, result))
            elif accepted is not None:
                accepted.set()
        if rejections or bus_errors:
            details = [f"Sink {name} returned {result.name}" for name, result in rejections]
            details.extend(f"Sink {name} bus error: {exc}" for name, exc in bus_errors)
            if self._sink_ids is None and len(details) < len(sinks):
                logging.warning("%s. Another default sink accepted the diagnostic.", ", ".join(details))
                return True
            message = f"{', '.join(details)}. Command outcome is unknown."
            if bus_errors:
                raise SinkCtrlNoComms(message) from bus_errors[0][1]
            if all(result in _TEMPORARY_GATEWAY_RESULTS for _, result in rejections):
                raise _RetryableSubmissionError(message)
            raise RuntimeError(message)
        return True

    def send(self, payload):
        sinks, passive = self._command_routes()
        self._gateway.reserve(self, passive.union(s.sink_id for s in sinks))
        try:
            self._submit(payload, sinks)
        finally:
            self._gateway.release(self)

    async def exchange(self, payload, matches, timeout):
        response, _ = await self.exchange_with_release(payload, matches, timeout)
        return response

    async def exchange_with_release(self, payload, matches, timeout, *, expected_route=None):
        """Return the device reply and a future for the end of gateway submission."""
        deadline = None if timeout is None else monotonic() + timeout
        sinks, passive = self._command_routes()
        if expected_route is not None and self._route_key(sinks) != expected_route:
            raise _RetryableSubmissionError("Transmit route changed before submission")
        routes = passive.union(s.sink_id for s in sinks)
        loop = asyncio.get_running_loop()
        reply = loop.create_future()
        submitted = Future()
        accepted = Event()
        stopped = False
        # A v1 reply can arrive on another selected sink during the first send.
        # Publish no receive routes until a gateway submission actually starts.
        sending = passive
        if self.command and self.command[1] != protocol.CMD_NETWORK_RESET:
            selected = self._default_sink_ids if self._sink_ids is None else self._sink_ids
            sending = sending.union(selected)

        def release(_):
            self._gateway.release(self)

        def begin(sink_id):
            nonlocal sending
            # Proxy discovery runs in this thread and may outlast a handoff.
            if expected_route is not None and self.transmit_route() != expected_route:
                raise _RetryableSubmissionError("Transmit route changed during discovery")
            with self._lock:
                if stopped or (deadline is not None and monotonic() >= deadline):
                    return False
                sending = sending.union((sink_id,))
                self._pending = (loop, reply, matches, sending)
                return True

        def submit_error(exc):
            if not reply.done():
                reply.set_exception(exc)

        def submit():
            if not submitted.set_running_or_notify_cancel():
                return
            try:
                complete = self._submit(payload, sinks, begin, accepted)
            except Exception as exc:
                submitted.set_result(exc)
                try:
                    loop.call_soon_threadsafe(submit_error, exc)
                except RuntimeError:
                    if not loop.is_closed():
                        raise
            else:
                submitted.set_result(complete)

        released = self._gateway.reserve(self, routes)
        try:
            # One deadline covers both D-Bus submission and the radio answer.
            # A slow synchronous gateway call must not hold up the asyncio loop
            # or prevent the CLI from exiting after its deadline.
            remaining = None if deadline is None else deadline - monotonic()
            try:
                if remaining is not None and remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    Thread(target=submit, name="wmbc-send", daemon=True).start()
                    response = await reply
            except TimeoutError:
                raise _ExchangeTimeout(released) from None

            # One radio reply resolves a single-route command immediately.
            # Only explicit fanout requires confirmation on every route.
            if len(sinks) > 1:
                remaining = None if deadline is None else max(0, deadline - monotonic())
                if not submitted.done():
                    await asyncio.wait((asyncio.wrap_future(submitted),), timeout=remaining)
                outcome = submitted.result() if submitted.done() else False
                if isinstance(outcome, Exception):
                    raise outcome
                if not outcome and (self._sink_ids is not None or not accepted.is_set()):
                    raise _ExchangeTimeout(released, "Matching reply received, but submission to all "
                                           "selected sinks was not confirmed before timeout.")
                if not outcome:
                    logging.warning("Diagnostic reply received. A default sink did not confirm "
                                    "submission before the deadline.")
            return response, released
        except asyncio.CancelledError:
            if self._network_reset:
                logging.warning("Network reset interrupted. Command outcome is unknown.")
            raise
        finally:
            with self._lock:
                stopped = True
                self._pending = None
            reply.cancel()
            # Release only once an already-running gateway call has returned.
            # If it never started, cancellation prevents any subsequent write.
            submitted.cancel()
            submitted.add_done_callback(release)

    @staticmethod
    def _deliver_reply(reply, matches, response):
        if not reply.done() and matches(response.payload):
            reply.set_result(response)

    def on_data_received(self, sink_id, timestamp, src, dst, src_ep, dst_ep,
                         travel_time, qos, hop_count, data):
        with self._lock:
            pending, monitor = self._pending, self._monitor
        endpoints_match = src_ep == self.dst_ep and dst_ep == self.src_ep
        if pending is None:
            if (monitor is None or (not self._promiscuous and not endpoints_match)
                    or (_is_unicast(self.dst) and src != self.dst)
                    or (self._monitor_sinks is not None and sink_id not in self._monitor_sinks)):
                return
            monitor.put(WirepasResponse(dst, src, src_ep, dst_ep, travel_time, qos, hop_count, bytes(data)))
            return
        else:
            loop, reply, matches, routes = pending
            if (not endpoints_match or sink_id not in routes
                    or (_is_unicast(self.dst) and src != self.dst)):
                return
            callback, args = self._deliver_reply, (reply, matches)

        response = WirepasResponse(dst, src, src_ep, dst_ep, travel_time, qos, hop_count, bytes(data))
        try:
            loop.call_soon_threadsafe(callback, *args, response)
        except RuntimeError:
            if not loop.is_closed():
                raise


class WMBController():
    """
    Implementation of WMB controller
    """

    MB_PROTO_SRC_EP = 77
    MB_PROTO_DST_EP = 66
    SNIFFER_SRC_EP = 78
    SNIFFER_DST_EP = 67

    def __init__(self, **kwargs):

        logging.info("Starting WMB Controller")
        self._sink_ids = kwargs.get("sink_ids")
        reply_sink_ids = kwargs.get("reply_sink_ids")
        self._cmd_type = kwargs.get("cmd")
        self._dst_addr = kwargs.get("dst_addr")
        validate_command_destination(self._cmd_type, self._dst_addr)
        self._dev_mode = kwargs.get("dev_mode")
        self._ant_cfg = kwargs.get("ant_cfg")
        self._target_port = kwargs.get("target_port")
        self._port_cfg = kwargs.get("port_cfg")
        self._modbus_file = kwargs.get("modbus_file")
        self._modbus_frame = kwargs.get("modbus_frame")
        self._modbus_interval = kwargs.get("modbus_interval")
        self._modbus_cfg_idx = kwargs.get("modbus_cfg_idx")
        self._polling_only = self._cmd_type is None
        self._reports = kwargs.get("reports")
        if self._reports is not None:
            if not self._polling_only or self._reports not in ("sniffer", "periodic"):
                raise ValueError("Select either a command or a report type")
            if self._dst_addr is not None and not _is_unicast(self._dst_addr):
                raise ValueError("Select a unicast report source or omit --dst-addr")
            if self._target_port not in (None, 1, 2):
                raise ValueError("Invalid Modbus port")

        self._mbproto = MBProto(protocol_version=kwargs.get("protocol_version", DEFAULT_PROTOCOL_VERSION))
        if self._polling_only:
            if kwargs.get("csma_hops") is not None:
                raise ValueError("--csma-hops requires a command")
            if reply_sink_ids:
                raise ValueError("--reply-sink-id requires a command")
            if self._reports is None:
                self._client = CommandSink(self._dst_addr, pm=True, sink_ids=self._sink_ids)
            else:
                # Match the reverse endpoint pair before buffering high-rate traffic.
                endpoints = ((self.SNIFFER_DST_EP, self.SNIFFER_SRC_EP) if self._reports == "sniffer"
                             else (self.MB_PROTO_SRC_EP, self.MB_PROTO_DST_EP))
                self._client = CommandSink(self._dst_addr, *endpoints, sink_ids=self._sink_ids)
                self._client.start_monitoring()
            return

        if self._cmd_type == "reset":
            self._payload_coded = self._mbproto.create_device_reset()
        elif self._cmd_type == "network_reset":
            self._payload_coded = self._mbproto.create_network_reset()
        elif self._cmd_type == "diag":
            self._payload_coded = self._mbproto.create_diagnostics()
        elif self._cmd_type == "dev_mode":
            self._mbproto.device_mode = self._dev_mode
            self._payload_coded = self._mbproto.create_device_mode()
        elif self._cmd_type == "ant_cfg":
            self._mbproto.antenna_config = self._ant_cfg
            self._payload_coded = self._mbproto.create_antenna_config()
        elif self._cmd_type == "port_cfg":
            if self._port_cfg is None or len(self._port_cfg) != 3:
                raise ValueError("port_cfg requires --port-cfg BAUD PARITY STOP_BITS")
            self._mbproto.target_port = self._target_port
            self._mbproto.baudrate_config = int(self._port_cfg[0])
            self._mbproto.parity_bit = int(self._port_cfg[1])
            self._mbproto.stop_bits = int(self._port_cfg[2])
            self._payload_coded = self._mbproto.create_port_config()
        elif self._cmd_type in ("modbus_1s", "modbus_p"):
            if self._modbus_file is not None and self._modbus_frame is not None:
                raise ValueError("Both file and frame defined as payload")
            if self._modbus_file is not None:
                self._modbus_frame = Path(self._modbus_file).read_bytes()
            disable = self._cmd_type == "modbus_p" and self._modbus_interval == 0
            if self._modbus_frame is None:
                if not disable:
                    raise ValueError("No Modbus Payload!")
                self._modbus_frame = b""
            self._modbus_frame = bytes(self._modbus_frame)
            if not 4 <= len(self._modbus_frame) <= 256 and not (disable and not self._modbus_frame):
                raise ValueError("Expected a Modbus RTU frame of 4 to 256 bytes")
            self._mbproto.target_port = self._target_port
            if self._cmd_type == "modbus_p":
                if self._modbus_cfg_idx is None or self._modbus_interval is None:
                    raise ValueError("modbus_p requires --modbus-cfg-idx and --modbus-interval")
                if self._modbus_interval != 0 and self._modbus_interval < 60:
                    raise ValueError("Use 0 to disable the slot or an interval of at least 60 seconds")
                self._payload_coded = self._mbproto.create_modbus_periodic(
                    self._modbus_cfg_idx, self._modbus_interval, self._modbus_frame)
        else:
            raise ValueError("Unsupported command type!")

        if self._cmd_type == "modbus_1s":
            self._request_cmd = protocol.CMD_MODBUS_ONE_SHOT
        else:
            _, _, request = self._mbproto.decode_response(self._payload_coded)
            self._request_cmd = request.cmd
        self._client = CommandSink(self._dst_addr, self.MB_PROTO_SRC_EP,
                                   self.MB_PROTO_DST_EP, sink_ids=self._sink_ids,
                                   reply_sink_ids=reply_sink_ids, command=(self._mbproto.protocol_version, self._request_cmd),
                                   network_reset=self._cmd_type == "network_reset", csma_hops=kwargs.get("csma_hops"))

    def _submission(self):
        if self._cmd_type != "modbus_1s":
            return self._payload_coded, self._matches_reply
        request_id = self._mbproto.new_request_id() if self._mbproto.protocol_version == 3 else None
        payload = self._mbproto.create_modbus_oneshot(self._modbus_frame, request_id=request_id)
        return payload, partial(self._matches_reply, request_id=request_id)

    def _matches_reply(self, payload, *, request_id=None):
        valid, _, message = self._mbproto.decode_response(payload)
        if (not valid or message.header != self._mbproto.PROTOCOL_HEADER
                or not message.version or message.cmd != self._request_cmd):
            return False
        if self._cmd_type == "network_reset" and message.version < 2:
            return False
        if self._cmd_type == "modbus_1s" and message.version >= 3:
            if not request_id or message.request_id != request_id:
                return False
        elif message.request_id:
            return False
        frame = message.payload.payload_answer_frame
        kind = frame.WhichOneof("answer_frame")
        if kind == "ack_frame":
            if self._cmd_type == "modbus_1s":
                # The WMB returns a NACK when it cannot produce an RTU response.
                return frame.ack_frame.acknowladge == answers.ACKNOWLADGE_NACK
            return frame.ack_frame.acknowladge in (answers.ACKNOWLADGE_ACK, answers.ACKNOWLADGE_NACK)
        if self._cmd_type == "modbus_1s" and kind == "modbus_response_frame":
            modbus = frame.modbus_response_frame
            return (modbus.modbus_port == self._mbproto.target_port and modbus.configuration_index == 0
                    and _matches_rtu(self._modbus_frame, modbus.modbus_frame))
        return self._cmd_type == "diag" and kind == "diagnostics_ans_frame"

    def _stop_sinks(self):
        self._client.deinitialize_sink()

    def _start_sinks(self):
        self._client.initialize_sink()

    def send_command(self):
        if not self._polling_only:
            payload, _ = self._submission()
            self._client.send(payload)

    async def wait_until_ready(self, timeout=_READY_TIMEOUT):
        """Require one addressed diagnostic reply before starting a batch."""
        if self._polling_only or not _is_unicast(self._dst_addr):
            raise ValueError("Readiness requires a unicast command destination")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Readiness timeout must be positive and finite")

        sinks, passive = self._client._command_routes()
        ids = tuple(s.sink_id for s in sinks)
        version = self._mbproto.protocol_version
        hops = self._client._csma_hops
        transmit = self._client._route_key(sinks)
        automatic_diag = self._cmd_type == "diag" and self._sink_ids is None
        route = (self._dst_addr, transmit, passive, version, hops, automatic_diag)

        async def check():
            # Keep implicit diagnostics best-effort. A probe for a Modbus
            # command must use the exact sink that will submit the request.
            probe = self if automatic_diag else WMBController(
                cmd="diag", dst_addr=self._dst_addr, sink_ids=ids,
                reply_sink_ids=passive, protocol_version=version, csma_hops=hops)
            deadline = monotonic() + timeout
            reply, released = await probe._client.exchange_with_release(
                probe._payload_coded, probe._matches_reply, timeout, expected_route=transmit)
            # A fast reply can precede the end of the synchronous D-Bus call.
            # Do not let the next diagnostic collide with that reservation.
            if not released.done() and not (automatic_diag and len(sinks) > 1):
                try:
                    async with asyncio.timeout(max(0, deadline - monotonic())):
                        await asyncio.shield(asyncio.wrap_future(released))
                except TimeoutError:
                    raise _ExchangeTimeout(released, "Diagnostic submission is still pending") from None
            _, _, message = probe._mbproto.decode_response(reply.payload)
            if not message.payload.payload_answer_frame.HasField("diagnostics_ans_frame"):
                raise RuntimeError("Expected a diagnostic response before sending commands")
            return reply

        reply = await self._client._gateway.probe(route, check, timeout)
        if self._client.transmit_route() != transmit:
            raise _RetryableSubmissionError("Transmit route changed during the readiness check")
        return reply

    def initialize_sink(self):
        self._start_sinks()

    def deinitialize_sink(self):
        self._stop_sinks()

    def _show_report(self, response):
        valid, _, message = self._mbproto.decode_response(response.payload)
        sniffer = self._reports == "sniffer"
        command = protocol.CMD_MODBUS_ONE_SHOT if sniffer else protocol.CMD_MODBUS_PERIODICAL
        if (not valid or message.header != self._mbproto.PROTOCOL_HEADER or not message.version
                or message.cmd != command or message.request_id):
            return False
        answer = message.payload.payload_answer_frame
        if not answer.HasField("modbus_response_frame"):
            return False
        data = answer.modbus_response_frame
        port, slot, frame = data.modbus_port, data.configuration_index, data.modbus_frame
        if (port not in (1, 2) or self._target_port not in (None, port)
                or not 1 <= len(frame) <= 256 or not (slot == 0 if sniffer else 1 <= slot <= 64)):
            return False
        if sniffer:
            crc = "short"
            if len(frame) >= 4:
                crc = "ok" if Crc16Modbus.calc(frame[:-2]) == int.from_bytes(frame[-2:], "little") else "bad"
            logging.info("Node %d sniffer port %d: %s (CRC %s)", response.src, port, frame.hex(" "), crc)
        else:
            logging.info("Node %d periodic port %d slot %d: %s", response.src, port, slot, frame.hex(" "))
        return True

    async def run(self, quit=False, timeout=_DEFAULT_TIMEOUT):
        if timeout is _DEFAULT_TIMEOUT:
            timeout = _READY_TIMEOUT if self._cmd_type == "diag" and _is_unicast(self._dst_addr) else 10
        correlated = self._cmd_type == "modbus_1s" and self._mbproto.protocol_version == 3
        if ((correlated and _is_unicast(self._dst_addr)) or self._cmd_type == "network_reset"
                or (quit and not self._polling_only)):
            payload, matches = self._submission()
            reply = await self._client.exchange(payload, matches, timeout)
            self._mbproto.print_decoded_msg(reply.payload)
            _, _, message = self._mbproto.decode_response(reply.payload)
            answer = message.payload.payload_answer_frame
            if (answer.WhichOneof("answer_frame") == "ack_frame"
                    and answer.ack_frame.acknowladge == answers.ACKNOWLADGE_NACK):
                raise RuntimeError(f"Device rejected {self._cmd_type}")
            if self._cmd_type == "diag" and not answer.HasField("diagnostics_ans_frame"):
                raise RuntimeError("Expected a diagnostic response from the WMB")
            return
        matches = None
        if not self._polling_only:
            self._client.start_monitoring()
        try:
            if not self._polling_only:
                payload, matches = self._submission()
                await asyncio.to_thread(self._client.send, payload)
            if not quit:
                logging.info("Entering infinite polling, press Ctrl+C to exit")
            while True:
                response = await self._client.async_receive()
                if self._cmd_type == "modbus_1s" and not matches(response.payload):
                    continue
                if self._reports is not None:
                    if not self._show_report(response):
                        continue
                else:
                    logging.info(f"Got message from: {response.src}")
                    # Captures also contain RTU requests and truncated frames.
                    raw = (response.src_ep, response.dst_ep) == (self.SNIFFER_SRC_EP, self.SNIFFER_DST_EP)
                    self._mbproto.print_decoded_msg(response.payload, decode_modbus_frame=not raw)
                if quit:
                    return
        finally:
            if not self._polling_only:
                self._client.stop_monitoring()

    async def run_periodically(self, period=10, timeout=_DEFAULT_TIMEOUT, _callback=None,
                               callback_args=None, print_default=False):
        if self._cmd_type is None:
            raise ValueError("Command not defined!")
        if self._cmd_type == "network_reset":
            raise ValueError("network_reset must be sent once")
        if not 0 < period < float("inf"):
            raise ValueError("Polling period must be positive and finite")
        # An explicit timeout retains the caller's existing polling policy.
        modbus_read = (self._cmd_type == "modbus_1s" and len(self._modbus_frame) >= 2
                       and self._modbus_frame[1] in (1, 2, 3, 4))
        check_route = (timeout is _DEFAULT_TIMEOUT and _is_unicast(self._dst_addr)
                       and (self._cmd_type == "diag" or modbus_read))
        if timeout is _DEFAULT_TIMEOUT:
            timeout = 5
        ready_route = None
        logging.info("Entering periodical command send with polling, press Ctrl+C to exit")
        while True:
            try:
                route = self._client.transmit_route() if check_route else None
                released = None
                probing = route != ready_route
                if probing:
                    response = await self.wait_until_ready()
                    ready_route = route
                if not probing or self._cmd_type != "diag":
                    payload, matches = self._submission()
                    response, released = await self._client.exchange_with_release(
                        payload, matches, timeout, expected_route=route)
            except _CommandBusy as exc:
                if self._cmd_type != "diag" and not modbus_read:
                    raise
                # Reservation failed before submission. Explicit timeouts
                # apply to each exchange once the route becomes available.
                await asyncio.shield(asyncio.wrap_future(exc.released))
                continue
            except (asyncio.TimeoutError, _RetryableSubmissionError, SinkCtrlNoComms) as exc:
                # The service can disappear during D-Bus lookup or submission.
                # Only automatic, read-only polls may recover from that ambiguity.
                if isinstance(exc, SinkCtrlNoComms) and not check_route:
                    raise
                ready_route = None
                logging.warning("%s", str(exc) or "No response from the device!")
                await asyncio.sleep(period)
                if isinstance(exc, _ExchangeTimeout):
                    # The previous send can still own the route after the reply timeout.
                    await asyncio.shield(asyncio.wrap_future(exc.released))
                continue
            if _callback != None:
                ret, err, msg = self._mbproto.decode_response(response.payload)
                if (not ret):
                    logging.error("Failed to decode frame!: %s", err)
                else:
                    _callback(msg, callback_args)
            elif print_default:
                logging.info(f"Got message from: {response.src}")
                self._mbproto.print_decoded_msg(response.payload, decode_modbus_frame=False)
            await asyncio.sleep(period)
            if released is not None:
                await asyncio.shield(asyncio.wrap_future(released))
