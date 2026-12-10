# Wireless Modbus Bridge Controller

Wireless Modbus Bridge Controller is a reference software of how to use and manage Wireless Modbus Bridge device. It provides a dedicated `WMBController` interface which can be used in standalone application to manually send out configuration and Modbus data to the device or it can be integrated into a 3rd party software.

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
`cthingsco-smpclient[wirepas]>=7.5.1,<8` and `cthingsco-smpmgr>=0.20.3,<0.21`.

Build docker image:

    docker build -f docker/image/Dockerfile -t wmbc-runner .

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

WMBC requires mbproto 2.0.0 or a later 2.x release. CI and Docker use
`requirements-integration.txt` to install mbproto 2.0.0 from PyPI and the
reviewed wsctrl revision until wsctrl 1.0.3rc1 is available on PyPI.
mbproto uses upstream PyModbus. Use a fresh environment when moving from
cthingsco-pymodbus because both distributions install the same Python modules.

Run offline command/CLI tests with:

```sh
poetry run python -m unittest discover -s tests -v
```
