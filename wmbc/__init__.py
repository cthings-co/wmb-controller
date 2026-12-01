def _is_unicast(address):
    """Wirepas Dual-MCU API, addressing summary (unicast ranges)."""
    return isinstance(address, int) and not isinstance(address, bool) and (
        1 <= address <= 0x7FFFFFFF or 0x81000000 <= address <= 0xFFFFFFFD
    )


def validate_network_reset_destination(address):
    if not _is_unicast(address):
        raise ValueError("network_reset requires an explicit unicast --dst-addr")
