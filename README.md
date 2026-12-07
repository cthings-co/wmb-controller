# Wireless Modbus Bridge Controller

Wireless Modbus Bridge Controller is a reference software of how to use and manage Wireless Modbus Bridge device. It provides a dedicated `WMBController` interface which can be used in standalone application to manually send out configuration and Modbus data to the device or it can be integrated into a 3rd party software.

## 2.0 release notes

**Breaking change for multi-sink gateways.** Modbus one-shots, including
reads, and commands that change a device now transmit once through the first
available selected sink. Earlier versions could send the same command through
several sinks. A diagnostic reply through `sink1` does not mean a Modbus
request through `sink0` will reach that device. For a WMB on the second
mesh, select `--sink-id sink1`. On one mesh with several sinks, add
`--reply-sink-id sink0` if older WMBs return replies through either sink.

With the default `sink0` and `sink1`, WMBC warns if only one sink starts
or accepts a diagnostic. A matching diagnostic reply still counts if the
other sink has not finished by the deadline. The next diagnostic waits
for the pending submission to finish. When all fail, the operation fails. Explicitly
selected sinks retain strict startup and diagnostic submission checks.
WMBC never repeats a write or reset through another sink on failure.

Group and broadcast Modbus one-shots print matching replies until interrupted.
For unicast, the CLI exits after one matching reply.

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

### Sniffer and periodic reports

These commands listen on running sinks without starting the stack or sending traffic.

```sh
python -m wmbc --reports sniffer --dst-addr 21 --target-port 2
python -m wmbc --reports periodic --dst-addr 22
```

Omit `--target-port` to see both ports, or `--dst-addr` to see all WMBs.
Use `--sink-id sink0 --sink-id sink1` to select sinks on the same mesh.
The default is all local sinks. A sniffer sends raw requests and replies on
78 → 67. Each line shows the port, hex bytes and Modbus CRC status, including
short or damaged frames. Periodic readings on 66 → 77 include the slot number.

Listening leaves the WMB in its current mode. To switch modes, send
`--cmd dev_mode --dev-mode 1` to the intended node for sniffer mode or
`--cmd dev_mode --dev-mode 0` for master mode. After acknowledgement,
use `--cmd reset` on that node to reboot it. `network_reset` clears the radio network.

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

### Persistent LE-01MQ meter readings

Install this WMBC checkout (`python -m pip install -r requirements-integration.txt .`) and run the example
from it on a gateway with a local Wirepas sink.
Configure the WMB as a Modbus master and match its RS485 port to the meter's
baud rate, parity and stop bits first. The LE-01MQ v4.5 manual gives factory
settings of unit 1, 2400 baud and 8N1. The WMB and this meter both support 4800
and 9600 baud. For a factory meter, select e.g. 9600 8N1 on both ends.
[F&F LE-01MQ manual, §§4.3.1 and 8](https://www.fif.com.pl/en/index.php?controller=attachment&id_attachment=3317)

```sh
python examples/le_01mq_continuous.py --dst-addr 22 --sink-id sink0 --target-port 1 --modbus-addr 1
```

By default this writes **global WMB slots 1–8** with a 120-second interval and
exits after the WMB acknowledges each write. The WMB continues polling after
the script exits and across a WMB reboot. Installing the profile replaces any
jobs already using those slots on either port. Select another contiguous range
with `--first-index`. A failure stops setup at the current slot. Earlier
acknowledged writes remain saved. Use one configurator per WMB at a time.

To read an existing profile through a running sink, use the configured node,
port, meter address and first slot.

```sh
python examples/le_01mq_continuous.py --dst-addr 22 --sink-id sink0 --target-port 1 --listen-only
```

`--listen-only` passively listens for WMB uplinks. Each decoded frame prints
one line to standard output, including the UTC date and time when the listener
processed it, the node, port, unit, slot and measurements. A voltage
reading looks like this.

```text
2026-11-06T13:47:44.903+00:00 node=22 port=1 unit=1 slot=1 Voltage (V) = 235.09598
```

Use `--listen` to configure the jobs and then display readings. Ctrl+C exits
the listener while the WMB keeps polling. To disable the eight slots, run the
setup command with the same first index and `--modbus-interval 0`.

The eight FC04 groups follow the MQTT example. In the third group this example
reads registers 12–31, starting on the active-power float and including the
power factor at 30. The MQTT script starts at 11 and reads 18 registers. Each
measurement uses two registers. The listener also decodes the original
18-register power group, which contains active, apparent and reactive power.
[MQTT example](https://github.com/cthings-co/wmb-controller-mqtt/blob/main/le_01mq_set_continous_mqtt.py)

## Usage with pre-deployed Wirepas composition

The Docker image installs the Wirepas-enabled SMP Client and SMP Manager
from PyPI for firmware updates. Building it requires published releases of
`cthingsco-smpclient[wirepas]>=7.5.2,<8` and `cthingsco-smpmgr>=0.20.4,<0.21`.

Build docker image:

    docker build -f docker/image/Dockerfile -t wmbc-runner .

Run an example WMBC composition:

    cd docker/examples/wmbc && docker compose up

FOTA (Note: you need a binary provided by CTHINGS.CO):

    cd docker/examples/fota && docker compose up

WMB 3.7 (0.0.34) can return `ENOTSUP` for the optional MCUmgr parameter
probe. The client continues with the 512-byte Wirepas limit. Use `smpmgr --wirepas 22 image state-read` to inspect the images on node 22.
The separate SMP slot information command is unavailable on this firmware.

The updater accepts `WMB_SINK_ID` (default `sink0`) and optional
`WMB_CSMA_HOPS` (1–15) for an explicit low-latency route. It checks the
active image and reads back the selected trial hash and pending flag before
resetting the WMB. It then waits up to 180 seconds for the WMB to confirm
its own boot. During this wait, temporary sink failures and lost replies
trigger another image state read. The updater sends the reset only once.

## Usage with MQTT
For MQTT examples go to [wmb-controller-mqtt](https://github.com/cthings-co/wmb-controller-mqtt)


## Polling and batches after a reconnect

A running radio stack can still be waiting for a route. With the default
timeouts, `run_periodically()` waits up to 60 seconds for an addressed
diagnostic reply before polling a unicast WMB, after a missed poll and
when the transmitting sink changes or its service restarts.
This applies to diagnostics and Modbus reads (functions 1–4). The first
diagnostic reply is also the first sample for a diagnostic poll. Modbus
callbacks receive only Modbus answers. Normal polls use five seconds.
If the sink disconnects, automatic read polling checks again on the next
cycle. Pollers sharing a probe wait their turn to send a conflicting read
so replies from older devices remain unambiguous.
Passing an explicit `timeout` skips automatic probing. Concurrent diagnostic
and Modbus read pollers still wait their turn. The timeout covers submission
and the reply once the earlier command releases the route.

For a batch, wait once after startup or reconnection. This example checks
the route before reading holding register 0 on both ports.

```python
from wmbc.wmbc import WMBController

async def read_both_ports(address):
    route = dict(dst_addr=address, sink_ids=["sink0"])
    await WMBController(cmd="diag", **route).wait_until_ready(timeout=60)
    for port in (1, 2):
        read = WMBController(cmd="modbus_1s", **route, target_port=port,
                             modbus_frame=bytes.fromhex("01 03 00 00 00 01 84 0a"))
        await read.run(quit=True, timeout=10)
```

Concurrent waits for the same node, routing options and protocol version
in one process share an in-flight diagnostic. The first caller owns that
probe and its deadline. Cancelling that caller interrupts the check.
Automatic read polls try again on the next cycle. Cancelling a waiting
caller leaves the probe running for others.
A later call checks again. For a single unicast diagnostic,
`run(quit=True)` also defaults to a 60-second timeout.
If the check fails, the requested command has not been sent. A timeout
after a write or reset has been submitted leaves its outcome unknown.
Check the device state before repeating it. `send_command()` remains a
direct, synchronous submission without any implicit probe or retry.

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

When diagnostics use multiple explicitly selected sinks, success requires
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

WMBC supports mbproto 2.x. CI and Docker use
`requirements-integration.txt` to install mbproto 2.0.1 and wsctrl 1.0.3
from PyPI.
mbproto uses upstream PyModbus. Use a fresh environment when moving from
cthingsco-pymodbus because both distributions install the same Python modules.

Run offline command/CLI tests with:

```sh
poetry run python -m unittest discover -s tests -v
```
