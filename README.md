# Wireless Modbus Bridge Controller

Wireless Modbus Bridge Controller is a reference software of how to use and manage Wireless Modbus Bridge device. It provides a dedicated `WMBController` interface which can be used in standalone application to manually send out configuration and Modbus data to the device or it can be integrated into a 3rd party software.

## Selecting a Wirepas route

Start with the sink receiving the WMB’s periodic reports. For a low-latency
WMB outside that sink’s routing tree, try a bounded CSMA-CA transmission
from one selected sink. For example, to allow up to two hops through the
second local service, use its D-Bus ID `sink1`.

```sh
python -m wmbc --dst-addr 22 --cmd diag --sink-id sink1 --csma-hops 2
```

The Python equivalent is `WMBController(cmd="diag", dst_addr=22, sink_ids=["sink1"], csma_hops=2)`.
The limit must be 1–15. This mode requires unicast and one transmit sink.
Use `--reply-sink-id` for additional receive paths. Omitting `--csma-hops`
keeps the existing routing behavior. A successful gateway submission does
not confirm delivery. Check the WMB reply before retrying a write or reset.

## Usage on live system

WMBC needs Wirepas `sinkService` running in the background.

System prequisities:

    apt install pkg-config libcairo2-dev libgirepository1.0-dev

For Debian 12 and lower versions pre-install:

    pip install pygobject==3.50

Install WMBC via `pip`:

    pip install wmbc


Example commands to use it in a manual standalone workflow:

* Getting diagnostic data from a device:
`python -m wmbc --cmd diag --dst-addr <addr>`
* Reseting a device:
`python -m wmbc --cmd reset --dst-addr <addr>`
* Switching between internal/external antenna:
`python -m wmbc --cmd ant_cfg --dst-addr <addr> --ant-cfg <0/1>`
* Modbus Port configuration
`python -m wmbc --cmd port_cfg --dst-addr <addr> --port-cfg <baud> <parity> <stop bits> --target-port <port id>`

For more details please check: `python -m wmbc --help`
For integration examples please check `examples` directory in this repository.

WMBC sends commands in protocol v3 by default. A 3.7 WMB executes its
supported commands and replies in v1. WMBC accepts that reply directly.
The 3.7 firmware ignores the Open Join network-reset command. Each v3 one-shot gets a fresh 64-bit request ID. Replies marked
v3 or higher must echo it. Legacy one-shot replies have no ID and are matched
by node, command, port and Modbus response. Use `--protocol-version 1` or
`2` when a device specifically requires that outgoing format.

The ID travels between WMBC and the WMB. After an RS485 receive timeout, the
updated WMB also waits one extra serial response window before transmitting
again on that port. If a meter replies after that window and a new request is
already on the bus, identically shaped RTU replies can still be ambiguous.
On legacy protocol versions, delayed replies can also be ambiguous over Wirepas.

For more details about your commercial deployment please reach out: [support.cthings.co](https://cthings.atlassian.net/servicedesk/customer/portals)

### Raw Modbus commands

Save the complete binary RTU request, including its CRC. For example, read one
holding register at address 0 from unit 1 on port 2.

```sh
printf '\001\003\000\000\000\001\204\012' > read.rtu
python -m wmbc --dst-addr 22 --cmd modbus_1s --target-port 2 --modbus-file read.rtu
```

For continuous reads, replace `--cmd modbus_1s` with
`--cmd modbus_p --modbus-cfg-idx 64 --modbus-interval 120`. This replaces
global slot 64. Use slots 1–64 and intervals of 60–2592000 seconds.
An interval of 0 disables the slot and allows omitting `--modbus-file`.
Unicast commands exit after the matching response. A rejection or timeout
returns a nonzero status. Verify the device state before repeating a timed-out write.

## Usage with pre-deployed Wirepas composition

Build docker image:

    cd docker/image && docker build -t wmbc-runner .

Run an example WMBC composition:

    cd docker/examples/wmbc && docker compose up

FOTA (Note: you need a binary provided by CTHINGS.CO):

    cd docker/examples/fota && docker compose up

## Usage with MQTT
For MQTT examples go to [wmb-controller-mqtt](https://github.com/cthings-co/wmb-controller-mqtt)


## Protocol compatibility and Open Join reset

All commands use protocol v3 by default. To send diagnostics to a 3.7 or 4.5 WMB, run

```sh
python -m wmbc --dst-addr 22 --cmd diag
```

To clear a commissioned device's radio configuration and re-enable Open Join:

```sh
python -m wmbc --dst-addr 22 --cmd network_reset
```

Supply the device’s unicast node address explicitly for a network reset.
With multiple gateway sinks, select one with `--sink-id sink1` (Python:
`sink_ids=["sink1"]`). With a single sink, WMBC selects it automatically.
WMBC sends one reset and waits up to ten seconds for its ACK or NACK.
It reports a matching device reply as soon as it arrives. If the gateway is
still processing the send, WMBC keeps the route reserved until that call ends.
Interrupting that wait with Ctrl+C exits with status 130. The device may
already have accepted the reset. WMBC does not retry it automatically.
Older v2 firmware may return the reset ACK through any sink on its mesh. If
`sink1` sends the reset and `sink2` is on the same mesh, use
`--sink-id sink1 --reply-sink-id sink2` (Python: `reply_sink_ids=["sink2"]`).
WMBC also listens for the reply on `sink2`; only `sink1` transmits the reset.
Include only sinks known to share the target mesh, since other meshes can reuse node addresses.

When monitoring, `--sink-id` also selects which sinks' traffic to display.
Omit it to listen to all sinks. Multiple Python controllers share one D-Bus
receiver. For commands supported by 3.7, WMBC accepts replies on the selected
sinks once submission begins. It reserves the command and destination across
routes because a legacy device may reply through any sink. Network resets can
run concurrently on disjoint routes. The
command timeout covers both gateway submission and the wait for the reply.
One-shot Modbus requests and commands that change settings transmit through
the first available selected sink, in the order supplied. Other selected sinks
can receive the reply. Use
`--reply-sink-id` to accept a response through another sink on the same
mesh. Diagnostics can transmit through multiple sinks.
Each monitor buffers the latest 256 messages. Selecting a unicast destination
filters incoming traffic before buffering. Python exposes the overflow count
as `CommandSink.monitor_dropped`.

When a command transmits through multiple available sinks, success requires
a matching device reply and a successful gateway send on each transmit sink.
WMBC reports a partial submission if a reply arrives but another send is
still outstanding at the deadline.
If a timeout or cancellation occurs during sink discovery, WMBC skips the
pending submission. Once submission has started, the device may act on it.
This requires Open Join firmware on both host and radio and a commissioning
proxy configured with the matching private provisioning key. The command clears
**all radio settings**, including keys, radio role, network/channel and node
address. Host Modbus ports, periodic jobs, application role and antenna choice
are retained. An ACK means accepted; erasure and restart happen afterwards.
The device leaves its old network. Commission it again, then use its new node
address. A lost ACK does not prove that no reset occurred. This command cannot
reach a device that is already off the network; use the local commissioning
service path in that case.

The Python API exposes the same selection:

```python
WMBController(cmd="network_reset", dst_addr=22)
```

mbproto uses upstream PyModbus. Use a fresh environment when moving from
cthingsco-pymodbus because both distributions install the same Python modules.

Run offline command/CLI tests with:

```sh
poetry run python -m unittest discover -s tests -v
```
