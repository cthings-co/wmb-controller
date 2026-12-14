"""Opt-in Wirepas routing for WMB commands."""

from wmbc import _is_unicast


def add_csma_option(parser):
    parser.add_argument('--csma-hops', type=int, choices=range(1, 16), metavar='1..15',
                        help='Use unacknowledged CSMA-CA for a unicast command through one sink')


def add_route_options(parser):
    parser.add_argument('--sink-id', dest='sink_ids', action='append',
                        help='Sink ID. Select one for --csma-hops or a multi-sink network reset')
    add_csma_option(parser)


def validate_csma_route(hops, dst, sink_ids, *, monitor=False):
    if hops is None:
        return
    if type(hops) is not int or not 1 <= hops <= 15:
        raise ValueError("--csma-hops must be an integer from 1 to 15")
    if monitor or not _is_unicast(dst):
        raise ValueError("--csma-hops requires a command and a unicast destination")
    if not sink_ids or len(sink_ids) != 1 or not isinstance(sink_ids[0], str) or not sink_ids[0].strip():
        raise ValueError("--csma-hops requires one --sink-id")


def parse_example_args(parser):
    add_route_options(parser)
    args = parser.parse_args()
    try:
        validate_csma_route(args.csma_hops, args.dst_addr, args.sink_ids)
    except ValueError as error:
        parser.error(str(error))
    return args
