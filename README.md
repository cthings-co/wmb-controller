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

One-shot Modbus commands default to wire protocol v3. Each exchange, including
each iteration of `run_periodically()`, gets a fresh 64-bit request ID. The
WMB echoes it on data, exceptions and NACKs. WMBC ignores stale replies and
the v3 CLI exits after the matching result. Select `--protocol-version 2` or
`1` for older firmware. WMBC never resends an unanswered request at a lower
version automatically.

The ID travels between WMBC and the WMB. After an RS485 receive timeout, the
updated WMB also waits one extra serial response window before transmitting
again on that port. If a meter replies after that window and a new request is
already on the bus, identically shaped RTU replies can still be ambiguous.
On legacy protocol versions, delayed replies can also be ambiguous over Wirepas.

For more details about your commercial deployment please reach out: [support.cthings.co](https://cthings.atlassian.net/servicedesk/customer/portals)

## Usage with pre-deployed Wirepas composition

Build docker image:

    docker build -f docker/image/Dockerfile -t wmbc-runner .

Run an example WMBC composition:

    cd docker/examples/wmbc && docker compose up

FOTA (Note: you need a binary provided by CTHINGS.CO):

    cd docker/examples/fota && docker compose up

## Usage with MQTT
For MQTT examples go to [wmb-controller-mqtt](https://github.com/cthings-co/wmb-controller-mqtt)


## Protocol v2 and Open Join reset

Commands other than one-shot Modbus use protocol v2 by default. To send diagnostics to older firmware:

```sh
python -m wmbc --dst-addr 22 --protocol-version 1 --cmd diag
```

To clear a commissioned device's radio configuration and re-enable Open Join:

```sh
python -m wmbc --dst-addr 22 --protocol-version 2 --cmd network_reset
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
receiver. For protocol v1, WMBC accepts replies on all selected sinks from
the first submission and rejects a concurrent identical command to the same
node even if its transmit sink differs. For protocol v2, commands can run
concurrently when their reply routes are disjoint. The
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
WMBController(cmd="network_reset", dst_addr=22, protocol_version=2)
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
