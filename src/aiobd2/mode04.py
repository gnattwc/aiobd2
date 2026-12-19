"""OBD-II Service $04 (Clear Diagnostic Information) response handling.

Pure functions over already-parsed ELM byte lines — no transport, no driver.
Service $04 takes no sub-parameters; a positive response is SID 0x44, a
negative response is 0x7F 0x04 <NRC>. There is no scaling/decoding to do — the
only question a mode-04 response answers is "did an ECU acknowledge the clear?"
"""

POSITIVE_SID = 0x44
NEGATIVE_SID = 0x7F
CLEAR_SERVICE = 0x04

# ISO 14229 negative-response codes plausibly seen for service $04. The
# common one on a running engine is 0x22 (conditions not correct): most ECUs
# refuse to clear unless the engine is off.
_NRC = {
    0x11: "service not supported by this ECU",
    0x12: "sub-function not supported",
    0x22: "conditions not correct (retry with the ignition on and the engine off)",
    0x31: "request out of range",
    0x33: "security access denied",
    0x78: "response pending (ECU busy) — retry",
}


def parse_clear_response(lines: list[list[int]]) -> None:
    """Return normally if any ECU acknowledged the clear (a line led by 0x44).

    Otherwise raise ValueError: decode a ``7F 04 <NRC>`` negative response into
    a human-readable reason, or report the unexpected bytes. Raising ValueError
    (rather than a bespoke exception) lets ``server._with_recovery`` map it to
    ``{"error": ...}`` per the tools-never-raise invariant, exactly as it does
    for a decode failure.
    """
    if any(line and line[0] == POSITIVE_SID for line in lines):
        return
    for line in lines:
        if len(line) >= 3 and line[0] == NEGATIVE_SID and line[1] == CLEAR_SERVICE:
            nrc = line[2]
            reason = _NRC.get(nrc, f"negative response (NRC 0x{nrc:02X})")
            raise ValueError(f"ECU refused to clear codes: {reason}")
    raise ValueError(
        f"unexpected clear response (no 0x44 acknowledgement): {lines!r}"
    )
