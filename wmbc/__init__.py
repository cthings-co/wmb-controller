def _is_destination(address):
    return isinstance(address, int) and not isinstance(address, bool) and 1 <= address <= 0xFFFFFFFF


def _is_unicast(address):
    """Wirepas Dual-MCU API, addressing summary (unicast ranges)."""
    return _is_destination(address) and (
        address <= 0x7FFFFFFF or 0x81000000 <= address <= 0xFFFFFFFD
    )


def validate_network_reset_destination(address):
    if not _is_unicast(address):
        raise ValueError("network_reset requires an explicit unicast --dst-addr")


DEFAULT_PROTOCOL_VERSION = 3


def default_protocol_version(command):
    """Return the default wire version for any command."""
    return DEFAULT_PROTOCOL_VERSION


def validate_command_destination(command, address):
    if command == "network_reset":
        validate_network_reset_destination(address)
    elif command is not None and not _is_destination(address):
        raise ValueError("--dst-addr must be an integer from 1 to 4294967295")
