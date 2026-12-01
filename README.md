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

For more details about your commercial deployment please reach out: [support.cthings.co](https://cthings.atlassian.net/servicedesk/customer/portals)

## Usage with pre-deployed Wirepas composition

Build docker image:

    cd docker/image && docker build -t wmbc-runner .

Run an example WMBC composition:

    cd docker/examples/wmbc && docker compose up

FOTA (Note: you need a binary provided by CTHINGS.CO):

    cd docker/examples/fota && docker compose up

## Usage with MQTT
For MQTT examples go to [wmb-controller-mqtt](https://github.com/cthings-co/wmb-controller-mqtt)


## Protocol v2 and Open Join reset

Version 2.0 defaults to protocol v2. To send diagnostics to older firmware:

```sh
python -m wmbc --dst-addr 22 --protocol-version 1 --cmd diag
```

To clear a commissioned device's radio configuration and re-enable Open Join:

```sh
python -m wmbc --dst-addr 22 --protocol-version 2 --cmd network_reset
```

Supply the device’s unicast node address explicitly for a network reset.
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

This feature branch depends on the matching `mbproto` feature commit, pinned in
`pyproject.toml` so source installs and PR CI use the tested schema. Before a
package release, publish mbproto 2.0.0 and replace that VCS dependency with the
released package constraint. Version selection is explicit, not negotiated.

Run offline command/CLI tests with:

```sh
poetry run python -m unittest discover -s tests -v
```
