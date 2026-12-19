"""Decoding for OBD-II diagnostic trouble code responses (modes 03/07)."""

_PREFIXES = "PCBU"


def decode_dtc(a: int, b: int) -> str:
    """Decode a two-byte DTC into its code string, e.g. (0x01, 0x71) -> 'P0171'."""
    return (
        _PREFIXES[(a >> 6) & 0x3]
        + f"{(a >> 4) & 0x3:X}"
        + f"{a & 0xF:X}"
        + f"{b >> 4:X}"
        + f"{b & 0xF:X}"
    )


def decode_dtc_response(payload: list[int], mode: int) -> list[str]:
    """Decode a full mode 03/07 response payload into DTC strings.

    The payload starts with the mode echo byte (mode + 0x40). On CAN the
    next byte is a DTC count, which makes the remainder odd-length; on
    other protocols the DTC pairs follow directly, zero-padded.
    """
    if not payload or payload[0] != mode + 0x40:
        raise ValueError(f"expected mode {mode + 0x40:02X} echo, got {payload!r}")
    rest = payload[1:]
    if len(rest) % 2 == 1:
        rest = rest[1:]  # CAN responses lead with a DTC count byte
    pairs = zip(rest[0::2], rest[1::2])
    return [decode_dtc(a, b) for a, b in pairs if (a, b) != (0, 0)]


def mil_status(payload: list[int]) -> bool:
    """Extract the check-engine-light state from a mode 01 PID 01 payload."""
    if len(payload) < 3 or payload[0] != 0x41 or payload[1] != 0x01:
        raise ValueError(f"expected mode 01 PID 01 payload, got {payload!r}")
    return bool(payload[2] & 0x80)


def decode_dtc_lines(lines: list[list[int]], mode: int) -> list[str]:
    """Decode per-ECU response lines and union their DTCs, order-preserving.

    Each broadcast (7DF) request can draw replies from several ECUs on
    separate lines; decoding them together fabricates phantom codes
    (two "no codes" replies concatenate into C0300/C0700). Lines that
    don't echo this mode (e.g. a 7F negative response from an ECU that
    doesn't support it) are skipped; if no line matches, raise.
    """
    matching = [line for line in lines if line and line[0] == mode + 0x40]
    if not matching:
        raise ValueError(f"no mode {mode + 0x40:02X} response in {lines!r}")
    codes: list[str] = []
    for line in matching:
        for code in decode_dtc_response(line, mode):
            if code not in codes:
                codes.append(code)
    return codes


def mil_status_lines(lines: list[list[int]]) -> bool:
    """Check-engine-light state across per-ECU mode 01 PID 01 replies.

    Non-matching lines (other responders on the broadcast) are skipped;
    the MIL is on if any ECU reports it on.
    """
    matching = [
        line for line in lines if len(line) >= 3 and line[0] == 0x41 and line[1] == 0x01
    ]
    if not matching:
        raise ValueError(f"no mode 01 PID 01 response in {lines!r}")
    return any(bool(line[2] & 0x80) for line in matching)
