import argparse
import asyncio
from wmbc.routing import add_route_options, validate_csma_route
from wmbc import DEFAULT_PROTOCOL_VERSION, _is_unicast, validate_command_destination

async def main():
    """
        Main for WMB Controller
    """

    parser = argparse.ArgumentParser(description='WMB Controller - sends out MB Protocol requests over Wirepas \
            (assumes the Sink is preconfigured with correct Network Address and Channel).')
    parser.add_argument(
        '--dst-addr',
        required=False,
        type=int,
        help='Destination node address (required for network_reset; other commands default to 21; omit to monitor all nodes)'
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--reports', choices=['sniffer', 'periodic'],
                      help='Listen passively on the selected report endpoints')
    mode.add_argument(
        '--cmd',
        required=False,
        type=str,
        choices=['reset', 'network_reset', 'diag', 'dev_mode', 'ant_cfg', 'port_cfg', 'modbus_1s', 'modbus_p'],
        help='Command Types'
    )
    parser.add_argument(
            '--dev-mode',
            required=False,
            type=int,
            choices=[0, 1],
            help='Device mode: 0 - Modbus Master, 1 - Modbus Sniffer'
    )
    parser.add_argument(
            '--ant-cfg',
            required=False,
            type=int,
            choices=[0, 1],
            help='Antenna config: 0 - Internal Antenna, 1 - External Antenna'
    )
    parser.add_argument(
            '--target-port',
            required=False,
            type=int,
            choices=[1, 2],
            help='Target port: 1 - Port 1 (Channel 1), 2 - Port 2 (Channel 2); Use it with port-cfg or modbus commands'
    )
    parser.add_argument(
            '--port-cfg',
            required=False,
            nargs=3,
            help='Port Serial configuration: <baudrate> <parity (0 - none, 1 - odd, 2 - even)> <stop_bits (1 or 2)>'
    )
    parser.add_argument(
            '--modbus-file',
            required=False,
            type=str,
            help='File with binary modbus frame needed for modbus_1s or modbus_p commands'
    )
    parser.add_argument(
            '--modbus-cfg-idx',
            required=False,
            type=int,
            help='Config index for periodic modbus frame'
    )
    parser.add_argument(
            '--modbus-interval',
            required=False,
            type=int,
            help='Interval for periodic modbus frame'
    )
    parser.add_argument(
        '--protocol-version', type=int, choices=[1, 2, 3], default=DEFAULT_PROTOCOL_VERSION,
        help='Outgoing command version (default 3); 3.7 replies are accepted automatically'
    )
    add_route_options(parser)
    parser.add_argument('--reply-sink-id', dest='reply_sink_ids', action='append',
                        help='Also accept replies via this sink on the same mesh (repeatable)')
    args = parser.parse_args()
    if args.cmd not in (None, 'network_reset') and args.dst_addr is None:
        args.dst_addr = 21
    try:
        validate_command_destination(args.cmd, args.dst_addr)
        validate_csma_route(args.csma_hops, args.dst_addr, args.sink_ids, monitor=args.cmd is None)
    except ValueError as error:
        parser.error(str(error))
    if args.cmd == 'network_reset' and args.protocol_version == 1:
        parser.error("network_reset requires protocol version 2 or later")
    args_dict = vars(args)

    # The gateway extension opens the system bus on import.
    try:
        from wmbc.wmbc import SinkCtrlNoComms, WMBController
    except (OSError, SystemError) as error:
        parser.exit(1, f"Cannot initialize the Wirepas gateway. Check system D-Bus access. {error}\n")

    try:
        WMBC = WMBController(**args_dict)
        if args.reports is None:
            WMBC.initialize_sink()
        await WMBC.run(quit=args.cmd is not None and _is_unicast(args.dst_addr))
    except (ValueError, RuntimeError, OSError, SinkCtrlNoComms) as error:
        parser.exit(1, f"{error}\n")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
