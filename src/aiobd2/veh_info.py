"""Mode 09 (vehicle information) decoding — pure, no I/O."""


def decode_vin(lines: list[list[int]]) -> str:
    """Decode a reassembled mode 09 PID 02 response into the 17-char VIN.

    Payload layout (SAE J1979 mode 09, ELM327 DS p. 44): 49 02 <NumItems>
    then the VIN bytes as ASCII. NumItems is 01 for the VIN. Some ECUs
    left-pad the field with 0x00 before the ASCII; those pads are stripped.
    Expects the single reassembled line from query_lines(0x09, 0x02).
    """
    matching = [
        line for line in lines
        if len(line) >= 3 and line[0] == 0x49 and line[1] == 0x02
    ]
    if not matching:
        raise ValueError(f"no mode 49 02 response in {lines!r}")
    data = matching[0][3:]                          # strip 49 02 <count>
    i = 0
    while i < len(data) and data[i] == 0x00:        # strip leading zero pad
        i += 1
    vin = bytes(data[i:]).decode("ascii", errors="strict")
    if len(vin) != 17:
        raise ValueError(f"expected 17-char VIN, got {vin!r}")
    return vin
