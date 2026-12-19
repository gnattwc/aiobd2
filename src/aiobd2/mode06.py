"""OBD-II Service $06 (on-board monitor test results) decoding — pure, no I/O.

The UASID (Unit And Scaling ID) table is transcribed from ISO 15031-5:2006
Annex E (normative, "Unit and Scaling definition for Service $06") and
cross-checked value-for-value against python-OBD's UnitsAndScaling.py (verified
equal; python-OBD is GPL and used only as a cross-check, never copied). Only
the 2006-edition IDs that were confirmed against the primary source are
included; an unrecognized or reserved ($00/$FF) UASID decodes to a raw value
with a note rather than a guessed scaling.
"""

from dataclasses import dataclass

SOURCE = "ISO 15031-5:2006 Annex E (Unit and Scaling definition for Service $06)"


@dataclass(frozen=True)
class Uas:
    unit: str | None
    scale: float
    offset: float = 0.0
    signed: bool = False
    boolean: bool = False


UASID: dict[int, Uas] = {
    # Unsigned $01-$39
    0x01: Uas("", 1.0),
    0x02: Uas("", 0.1),
    0x03: Uas("", 0.01),
    0x04: Uas("", 0.001),
    0x05: Uas("", 0.0000305),
    0x06: Uas("", 0.000305),
    0x07: Uas("rpm", 0.25),
    0x08: Uas("km/h", 0.01),
    0x09: Uas("km/h", 1.0),
    0x0A: Uas("mV", 0.122),
    0x0B: Uas("V", 0.001),
    0x0C: Uas("V", 0.01),
    0x0D: Uas("mA", 0.00390625),
    0x0E: Uas("A", 0.001),
    0x0F: Uas("A", 0.01),
    0x10: Uas("ms", 1.0),
    0x11: Uas("ms", 100.0),
    0x12: Uas("s", 1.0),
    0x13: Uas("mOhm", 1.0),
    0x14: Uas("Ohm", 1.0),
    0x15: Uas("kOhm", 1.0),
    0x16: Uas("degC", 0.1, offset=-40.0),
    0x17: Uas("kPa", 0.01),
    0x18: Uas("kPa", 0.0117),
    0x19: Uas("kPa", 0.079),
    0x1A: Uas("kPa", 1.0),
    0x1B: Uas("kPa", 10.0),
    0x1C: Uas("deg", 0.01),
    0x1D: Uas("deg", 0.5),
    0x1E: Uas("ratio", 0.0000305),
    0x1F: Uas("A/F", 0.05),
    0x20: Uas("ratio", 0.00390625),
    0x21: Uas("mHz", 1.0),
    0x22: Uas("Hz", 1.0),
    0x23: Uas("kHz", 1.0),
    0x24: Uas("count", 1.0),
    0x25: Uas("km", 1.0),
    0x26: Uas("mV/ms", 0.1),
    0x27: Uas("g/s", 0.01),
    0x28: Uas("g/s", 1.0),
    0x29: Uas("Pa/s", 0.25),
    0x2A: Uas("kg/h", 0.001),
    0x2B: Uas("count", 1.0),
    0x2C: Uas("g/cyl", 0.01),
    0x2D: Uas("mg/stroke", 0.01),
    0x2E: Uas(None, 1.0, boolean=True),
    0x2F: Uas("%", 0.01),
    0x30: Uas("%", 0.001526),
    0x31: Uas("L", 0.001),
    0x32: Uas("inch", 0.0000305),
    0x33: Uas("ratio", 0.00024414),
    0x34: Uas("min", 1.0),
    0x35: Uas("ms", 10.0),
    0x36: Uas("g", 0.01),
    0x37: Uas("g", 0.1),
    0x38: Uas("g", 1.0),
    0x39: Uas("%", 0.01, offset=-327.68),
    # Signed $80-$FE (two's-complement)
    0x81: Uas("", 1.0, signed=True),
    0x82: Uas("", 0.1, signed=True),
    0x83: Uas("", 0.01, signed=True),
    0x84: Uas("", 0.001, signed=True),
    0x85: Uas("", 0.0000305, signed=True),
    0x86: Uas("", 0.000305, signed=True),
    0x8A: Uas("mV", 0.122, signed=True),
    0x8B: Uas("V", 0.001, signed=True),
    0x8C: Uas("V", 0.01, signed=True),
    0x8D: Uas("mA", 0.00390625, signed=True),
    0x8E: Uas("A", 0.001, signed=True),
    0x90: Uas("ms", 1.0, signed=True),
    0x96: Uas("degC", 0.1, signed=True),
    0x9C: Uas("deg", 0.01, signed=True),
    0x9D: Uas("deg", 0.5, signed=True),
    0xA8: Uas("g/s", 1.0, signed=True),
    0xA9: Uas("Pa/s", 0.25, signed=True),
    0xAF: Uas("%", 0.01, signed=True),
    0xB0: Uas("%", 0.003052, signed=True),
    0xB1: Uas("mV/s", 2.0, signed=True),
    0xFD: Uas("kPa", 0.001, signed=True),
    0xFE: Uas("Pa", 0.25, signed=True),
}


def decode_value(uasid: int, raw: int) -> dict:
    """Scale a 16-bit mode 06 test word per its UASID (ISO 15031-5 Annex E).

    value = twos_comp_if_signed(raw) * scale + offset. Boolean UASIDs
    ($2E) map $0000->False / nonzero->True. An unrecognized or reserved
    ($00/$FF) UASID returns the raw word with a note and no unit — never a
    fabricated scaling.
    """
    u = UASID.get(uasid)
    if u is None:
        return {"raw": raw, "unit": None, "note": f"unrecognized UASID 0x{uasid:02X}"}
    if u.boolean:
        return {"value": bool(raw), "unit": None}
    v = raw - 0x10000 if (u.signed and raw & 0x8000) else raw
    return {"value": v * u.scale + u.offset, "unit": u.unit}


def _word(hi: int, lo: int) -> int:
    return (hi << 8) | lo


def parse_monitor_records(lines: list[list[int]]) -> list[dict]:
    """Decode every 9-byte monitor record from the `46 ...` response line(s).

    Record layout (ISO 15031-5:2006 Table 160): OBDMID, S/MDTID, UASID,
    TestValue(hi,lo), MinLimit(hi,lo), MaxLimit(hi,lo). Non-`46` lines and any
    trailing partial record are ignored. in_range = min <= value <= max is a
    naive bounds check (some monitors are one-sided); it and the limits are
    omitted for boolean and unrecognized-UASID records.
    """
    records: list[dict] = []
    for line in lines:
        if not line or line[0] != 0x46:
            continue
        body = line[1:]
        for i in range(0, len(body) - len(body) % 9, 9):
            mid, tid, uasid = body[i], body[i + 1], body[i + 2]
            tv = _word(body[i + 3], body[i + 4])
            mn = _word(body[i + 5], body[i + 6])
            mx = _word(body[i + 7], body[i + 8])
            dv = decode_value(uasid, tv)
            rec: dict = {"mid": f"0x{mid:02X}", "tid": f"0x{tid:02X}"}
            if "value" in dv and dv["unit"] is not None:
                lo = decode_value(uasid, mn)["value"]
                hi = decode_value(uasid, mx)["value"]
                rec.update(value=dv["value"], unit=dv["unit"], min=lo, max=hi,
                           in_range=lo <= dv["value"] <= hi)
            else:
                rec.update(dv)  # boolean {value,unit} or unknown {raw,unit,note}
            records.append(rec)
    return records


def supported_mids(base: int, lines: list[list[int]]) -> list[int]:
    """Decode one `06 <base>` supported-bitmap response into absolute MID ints.

    The 4-byte bitmap after the `46 <base>` echo flags MIDs base+1..base+32,
    MSB first. Reserved bitmap-base IDs (multiples of 0x20 -- $20/$40/.../$E0)
    are never emitted as monitors. On a multi-ECU car each ECU answers with its
    own bitmap line; the flagged MIDs are unioned across all matching lines
    (order-preserving) so no ECU's monitors are missed.
    """
    out: list[int] = []
    for line in lines:
        if len(line) >= 6 and line[0] == 0x46 and line[1] == base:
            bitmap = line[2:6]
            for k in range(32):
                if bitmap[k // 8] & (1 << (7 - k % 8)):
                    mid = base + k + 1
                    if mid % 0x20 != 0 and mid not in out:
                        out.append(mid)
    return out
