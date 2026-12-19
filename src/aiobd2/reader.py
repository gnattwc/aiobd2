"""Batch sensor reads: group by network, switch, query, decode, restore."""

from dataclasses import replace
from itertools import groupby

from . import digest, dtc, mode06
from .elm import Elm327, ElmError, NoDataError, UnparseableResponseError
from .registry import HS_CAN, PidDefinition
from .transport import TransportError


def read_batch(elm: Elm327, defs: list[PidDefinition]) -> dict[str, dict]:
    """Read each sensor, minimizing network switches; always restore HS-CAN.

    Per-sensor failures become {"error": ...} entries and the batch
    continues. Transport-level failures abort the batch (after a restore
    attempt) and propagate to the caller.
    """
    results: dict[str, dict] = {}
    ordered = sorted(defs, key=lambda d: (d.network is not HS_CAN, d.network.name))
    try:
        for network, group in groupby(ordered, key=lambda d: d.network):
            elm.set_network(network)
            for d in group:
                results[d.name] = _read_one(elm, d)
    finally:
        # A torn-down session (power-cycle signature: _send already reset)
        # can't be restored and must not mask the in-flight TransportError.
        if elm.connected:
            try:
                elm.set_header(None)
                elm.set_network(HS_CAN)
            except TransportError:
                elm.reset_session()
                raise
            except Exception as e:
                elm.reset_session()
                raise ElmError(
                    "failed to restore HS-CAN after the batch; session reset, "
                    f"the next call re-initializes the adapter ({e})"
                ) from e
    return results


# ISO 14229 negative response codes worth naming; others show as raw hex.
_NRC = {
    0x10: "general reject",
    0x11: "service not supported",
    0x12: "sub-function not supported / invalid format",
    0x13: "incorrect message length or format",
    0x21: "busy, repeat request",
    0x22: "conditions not correct",
    0x31: "request out of range (PID not supported)",
    0x33: "security access denied",
    0x78: "response pending",
    0x7E: "sub-function not supported in this session",
    0x7F: "service not supported in this session",
}


def _no_match_message(d: PidDefinition, lines: list[list[int]]) -> str:
    """Say what the car sent instead of the expected echo. A refusal
    (7F <mode> <code>) means the module is there and declined the request,
    which is a different finding from a silent bus (NO DATA)."""
    raw = " | ".join(" ".join(f"{b:02X}" for b in line) for line in lines)
    codes = [
        line[2] for line in lines
        if len(line) >= 3 and line[0] == 0x7F and line[1] == d.mode
    ]
    if codes:
        # 0x78 only means "wait"; a later code is the real reason.
        code = next((c for c in codes if c != 0x78), 0x78)
        return (
            f"the car refused {d.name}: {_NRC.get(code, 'unknown reason')} "
            f"(code 0x{code:02X}; raw: {raw})"
        )
    return f"no response line matched the expected echo for {d.name} (raw: {raw})"


def _read_one(elm: Elm327, d: PidDefinition) -> dict:
    try:
        elm.set_header(d.header)
        lines = elm.query_lines(d.mode, d.pid, d.pid_width)
        echo = [d.mode + 0x40] + [
            (d.pid >> (8 * i)) & 0xFF for i in reversed(range(d.pid_width))
        ]
        data = next(
            (line[len(echo):] for line in lines if line[: len(echo)] == echo), None
        )
        if data is None:
            raise UnparseableResponseError(_no_match_message(d, lines))
        value = digest.trim(float(d.decode(data)))
    except (NoDataError, UnparseableResponseError, IndexError) as e:
        return {"error": str(e)}
    result: dict = {"value": value, "unit": d.unit}
    if not d.verified:
        result["verified"] = False
    return result


_FREEZE_FRAME = 0x00  # only frame 00 (the DTC that lit the MIL) is mandated


def _freeze_def(d: PidDefinition) -> PidDefinition:
    """Same sensor, requested under mode 02 frame 00: pid becomes
    (pid << 8) | frame, width 2, so query_lines emits '02 <pid> 00' and
    _read_one strips the '42 <pid> 00' echo before applying d.decode."""
    return replace(d, mode=0x02, pid=(d.pid << 8) | _FREEZE_FRAME, pid_width=2)


def _freeze_triggering_dtc(elm: Elm327) -> str | None:
    """Mode 02 PID 02 = the DTC that triggered the freeze frame.

    A car with no stored frame answers "NO DATA" -> None. A real bus/connect
    fault (UNABLE TO CONNECT / CAN ERROR / BUS INIT) also raises NoDataError
    but must NOT be disguised as "no frame stored" — it propagates so the
    tool surfaces an error rather than a false all-clear.
    """
    try:
        lines = elm.query_lines(0x02, (0x02 << 8) | _FREEZE_FRAME, pid_width=2)
    except NoDataError as e:
        if "NO DATA" in str(e):
            return None
        raise  # a bus/connect fault is a real error, not an empty frame
    except UnparseableResponseError:
        return None
    echo = [0x42, 0x02, _FREEZE_FRAME]
    data = next((ln[len(echo):] for ln in lines if ln[: len(echo)] == echo), None)
    if not data or len(data) < 2 or (data[0], data[1]) == (0, 0):
        return None
    return dtc.decode_dtc(data[0], data[1])


def read_freeze_frame(elm: Elm327, defs: list[PidDefinition]) -> dict:
    """Read the stored freeze frame: the triggering DTC plus each requested
    sensor's value captured at fault time. Reuses _read_one (echo strip +
    registry decode) via a mode-02 variant of each definition.

    Assumes every def is HS-CAN with the default header (true for the whole
    current REGISTRY) — so, unlike read_batch, it does no set_network and no
    header restore. If an MS-CAN or custom-header sensor is ever added to the
    registry, this must grow the switch/restore machinery before it can read
    that sensor's freeze data.
    """
    return {
        "triggering_dtc": _freeze_triggering_dtc(elm),
        "frame": {d.name: _read_one(elm, _freeze_def(d)) for d in defs},
    }


_MID_BITMAP_BASES = (0x00, 0x20, 0x40, 0x60, 0x80, 0xA0, 0xC0, 0xE0)


def _query_or_skip(elm: Elm327, pid: int) -> list[list[int]] | None:
    """Query `06 <pid>`; return the response lines, or None to skip this one.

    A range/MID that answers "NO DATA" (unsupported) or a garbled reply is
    skipped so one bad query never kills the whole scan. A genuine bus/connect
    fault (CAN ERROR / UNABLE TO CONNECT / BUS INIT) is NOT swallowed — it
    propagates so read_monitor_results surfaces an error instead of a false
    empty result. TransportError likewise propagates for recovery.
    """
    try:
        return elm.query_lines(0x06, pid)
    except NoDataError as e:
        if "NO DATA" in str(e):
            return None
        raise  # genuine bus fault — not an empty monitor set
    except UnparseableResponseError:
        return None  # a garbled reply drops this query, not the whole scan


def read_monitor_results(elm: Elm327) -> list[dict]:
    """OBD-II mode 06: discover supported monitors via the eight bitmap bases,
    then read and decode each one's test records. Unsupported/garbled queries
    are skipped; a real bus fault or TransportError propagates for recovery.
    Mode 06 is a standard HS-CAN request with the default header, so no network
    switching."""
    supported: list[int] = []
    for base in _MID_BITMAP_BASES:
        lines = _query_or_skip(elm, base)
        if lines is not None:
            supported.extend(mode06.supported_mids(base, lines))
    records: list[dict] = []
    for mid in supported:
        lines = _query_or_skip(elm, mid)
        if lines is not None:
            records.extend(mode06.parse_monitor_records(lines))
    return records
