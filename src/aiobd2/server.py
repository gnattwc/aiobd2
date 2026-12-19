"""aiobd2 MCP server: vehicle diagnostic tools (read-only except clear_dtcs)."""

import os
import sqlite3
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ClientCapabilities, ElicitationCapability
from pydantic import BaseModel

from . import digest, dtc, dtc_db, mode04, monitor, reader, veh_info
from .elm import Elm327, ElmError
from .registry import REGISTRY, PidDefinition
from .scenarios import load_scenario
from .transport import (
    CaptureTransport,
    MockTransport,
    ReplayTransport,
    SerialTransport,
    TransportError,
)

# Canned adapter responses for AIOBD2_PORT=mock: a car with one confirmed
# code (P0171), no pending codes, and the check-engine light on.
DEMO_RESPONSES = {
    "ATZ": "ELM327 v2.2",
    "ATE0": "OK",
    "ATSP0": "OK",
    "ATRV": "12.4V",
    "03": "43 01 01 71",
    "07": "47 00",
    "0A": "4A 00",
    "0902": (
        "014\r"
        "0: 49 02 01 31 44 34\r"
        "1: 47 50 30 30 52 35 35\r"
        "2: 42 31 32 33 34 35 36"
    ),
    "020200": "42 02 00 01 71",   # freeze frame triggered by P0171
    "020C00": "42 0C 00 25 80",   # RPM 2400 at fault time
    "020500": "42 05 00 82",       # COOLANT_TEMP 90 degC at fault time
    "0600": "46 00 80 00 00 00",    # mode 06: MID 0x01 supported
    "0620": "46 20 80 00 00 00",    # MID 0x21 supported
    "0601": (
        "46 01 01 0A 0B B0 0B B0 0B B0 "
        "01 05 10 00 48 00 00 00 64 "
        "01 85 24 00 96 00 4B FF FF"
    ),
    "0621": "46 21 87 2E 00 00 00 00 00 00",
    "0101": "41 01 81 07 E5 00",
    # Mode 01 live data for AIOBD2_PORT=mock: a warm car idling at 750 rpm.
    "0104": "41 04 3F",        # ENGINE_LOAD ~24.7%
    "0105": "41 05 7B",        # COOLANT_TEMP 83 degC
    "0106": "41 06 80",        # STFT_B1 0%
    "0107": "41 07 7E",        # LTFT_B1 -1.6%
    "010C": "41 0C 0B B8",     # RPM 750
    "010D": "41 0D 00",        # VEHICLE_SPEED 0
    "010E": "41 0E 90",        # TIMING_ADVANCE 8 deg
    "010F": "41 0F 44",        # INTAKE_TEMP 28 degC
    "0110": "41 10 01 F4",     # MAF 5.0 g/s
    "0111": "41 11 28",        # THROTTLE ~15.7%
    "0114": "41 14 64",        # O2_B1S1_VOLTAGE 0.5 V
    "011F": "41 1F 01 2C",     # RUNTIME 300 s
    "0142": "41 42 35 E6",     # CONTROL_MODULE_VOLTAGE 13.798 V
}

mcp = FastMCP("aiobd2")
_elm: Elm327 | None = None


def get_elm() -> Elm327:
    global _elm
    if _elm is None:
        port = os.environ.get("AIOBD2_PORT", "mock")
        if port == "mock":
            transport: MockTransport | ReplayTransport | SerialTransport | CaptureTransport = (
                MockTransport(DEMO_RESPONSES)
            )
        elif port.startswith("mock:"):
            # ValueError from an unknown name surfaces as {"error": ...}
            # via _with_recovery — tools never raise to the client.
            transport = ReplayTransport(load_scenario(port.removeprefix("mock:")))
        else:
            transport = SerialTransport(port)
        capture_path = os.environ.get("AIOBD2_CAPTURE")
        if capture_path:
            transport = CaptureTransport(transport, capture_path)
        _elm = Elm327(transport)
    _elm.connect()
    return _elm


_RUNBOOK_ERROR = (
    "adapter unreachable after reconnect attempts — likely an adapter "
    "power-cycle or a wedged macOS Bluetooth stack; see "
    "scripts/reset_vlinker.sh and the recovery runbook in docs/bluetooth-macos.md"
)


def _with_recovery(fn: Callable[[], dict]) -> dict:
    """Run a tool body; a transport failure (the adapter power-cycle
    signature) triggers one reconnect-with-backoff, then one retry of the
    body. Tools never raise to the client."""
    try:
        return fn()
    except TransportError:
        pass  # recovery below
    except (ElmError, ValueError) as e:
        return {"error": str(e)}
    try:
        if _elm is not None:
            _elm.reconnect()
    except TransportError as e:
        return {"error": f"{_RUNBOOK_ERROR} ({e})"}
    try:
        return fn()
    except TransportError as e:
        return {"error": f"{_RUNBOOK_ERROR} ({e})"}
    except (ElmError, ValueError) as e:
        return {"error": str(e)}


def get_battery_voltage() -> dict:
    """Read the battery voltage at the OBD port. Works with the ignition off."""
    return _with_recovery(lambda: {"volts": get_elm().voltage()})


def _permanent_dtcs(elm: Elm327) -> list[str]:
    """Best-effort mode 0A read. An ECU that doesn't support permanent DTCs
    (common pre-2010) answers with a negative/no-data response; that yields
    []. Deliberately broad: any protocol-level oddity (ElmError incl.
    no-data/unparseable, or a ValueError from decode) degrades to [] so a
    quirky 0A never fails the whole scan. TransportError is NOT caught here
    (separate hierarchy) — a power-cycle still propagates to _with_recovery
    for reconnect. Scoped to this one query so it can't mask a
    confirmed/pending decode error."""
    try:
        return dtc.decode_dtc_lines(elm.query_lines(0x0A), 0x0A)
    except (ElmError, ValueError):
        return []


def scan_dtcs() -> dict:
    """Scan the engine ECU for confirmed, pending, and permanent diagnostic
    trouble codes and whether the check-engine light is commanded on."""

    def scan() -> dict:
        elm = get_elm()
        return {
            "confirmed": dtc.decode_dtc_lines(elm.query_lines(0x03), 0x03),
            "pending": dtc.decode_dtc_lines(elm.query_lines(0x07), 0x07),
            "permanent": _permanent_dtcs(elm),
            "mil_on": dtc.mil_status_lines(elm.query_lines(0x01, 0x01)),
        }

    return _with_recovery(scan)


def read_vehicle_info() -> dict:
    """Read the vehicle's VIN (vehicle identification number) from the ECU."""
    return _with_recovery(
        lambda: {"vin": veh_info.decode_vin(get_elm().query_lines(0x09, 0x02))}
    )


def list_sensors() -> dict:
    """List every sensor read_sensors can query: name, description, unit,
    network, and whether its definition is verified."""
    return {
        "sensors": [
            {
                "name": d.name,
                "description": d.description,
                "unit": d.unit,
                "network": d.network.name,
                "verified": d.verified,
            }
            for d in REGISTRY.values()
        ]
    }


def read_sensors(names: list[str]) -> dict:
    """Read the named sensors once and return decoded, unit-labeled values.
    Get valid names from list_sensors. Sensors marked verified=false use
    community-sourced definitions not yet confirmed on this car."""
    results: dict[str, dict] = {}
    known: list[PidDefinition] = []
    for name in dict.fromkeys(names):  # preserve order, drop duplicates
        if name in REGISTRY:
            known.append(REGISTRY[name])
        else:
            results[name] = {
                "error": f"unknown sensor {name!r}; call list_sensors for the menu"
            }
    if not known:
        return {"sensors": results}
    return _with_recovery(
        lambda: {"sensors": results | reader.read_batch(get_elm(), known)}
    )


def read_freeze_frame(names: list[str]) -> dict:
    """Read the stored freeze frame: the DTC that triggered it plus the named
    sensors' values captured at that instant. Get valid names from
    list_sensors. Returns triggering_dtc=null when no freeze frame is stored."""
    unknown = {
        name: {"error": f"unknown sensor {name!r}; call list_sensors for the menu"}
        for name in dict.fromkeys(names)
        if name not in REGISTRY
    }
    # Freeze frames hold only standard mode-01 sensors (reader assumes
    # HS-CAN + default header); manufacturer-specific entries are refused.
    unknown |= {
        name: {"error": f"{name!r} is manufacturer-specific; freeze frames hold only standard sensors"}
        for name in dict.fromkeys(names)
        if name in REGISTRY and REGISTRY[name].mode != 0x01
    }
    known = [
        REGISTRY[name] for name in dict.fromkeys(names)
        if name in REGISTRY and REGISTRY[name].mode == 0x01
    ]

    def run() -> dict:
        result = reader.read_freeze_frame(get_elm(), known)
        result["frame"] = unknown | result["frame"]
        return result

    return _with_recovery(run)


def read_monitor_results() -> dict:
    """Read OBD-II mode 06 on-board monitor test results: each self-test's
    measured value, unit, and pass/fail limits (in_range is a naive bounds
    check). Auto-discovers which monitors the vehicle supports."""
    return _with_recovery(
        lambda: {"monitors": reader.read_monitor_results(get_elm())}
    )


def lookup_dtc(codes: list[str]) -> dict:
    """Look up offline definitions for OBD-II diagnostic trouble codes
    (e.g. from scan_dtcs). Returns the generic SAE meaning plus
    per-manufacturer variants; definitions are community-aggregated and
    not manufacturer-verified."""
    try:
        return {"codes": dtc_db.lookup(codes)}
    except (sqlite3.Error, OSError) as e:
        return {"error": f"DTC database unavailable: {e}"}


def _monitor_dir() -> str:
    """Where monitor CSVs land: AIOBD2_MONITOR_DIR, else next to the
    AIOBD2_CAPTURE file, else the system temp dir — always resolvable, so
    the digest-by-default contract never depends on configuration."""
    explicit = os.environ.get("AIOBD2_MONITOR_DIR")
    if explicit:
        return explicit
    capture = os.environ.get("AIOBD2_CAPTURE")
    if capture:
        return os.path.dirname(os.path.abspath(capture))
    return tempfile.gettempdir()


def _write_monitor_csv(text: str) -> str:
    """Write the CSV, return its absolute path. monitor-<UTC>Z.csv, suffixed
    -2, -3, ... on collision (rapid same-second runs). OSError propagates to
    the caller's fallback — collected data must never be lost to a disk
    hiccup."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = os.path.join(_monitor_dir(), f"monitor-{stamp}")
    path = f"{base}.csv"
    n = 2
    while True:
        try:
            # "x" never overwrites a file or follows a planted symlink.
            with open(path, "x", encoding="utf-8") as f:
                f.write(text)
            return os.path.abspath(path)
        except FileExistsError:
            path = f"{base}-{n}.csv"
            n += 1


def _monitor_envelope(result: dict, include_samples: bool) -> dict:
    """Reshape monitor.run's full-fidelity result into the token-lean
    contract: digest + csv_path by default; inline columnar rows when asked
    for (include_samples) or forced to (CSV write failure)."""
    envelope = {
        "interval_seconds": result["interval_seconds"],
        "requested_duration_seconds": result["requested_duration_seconds"],
        "units": result["units"],
        "samples_collected": len(result["samples"]),
        "stats": digest.sensor_stats(result),
    }
    for key in ("unverified", "gaps", "error"):
        if key in result:
            envelope[key] = result[key]
    if "errors" in result:
        envelope["errors"] = digest.dedup_errors(result["errors"])
    csv_failure: str | None = None
    if result["samples"]:
        try:
            envelope["csv_path"] = _write_monitor_csv(digest.csv_text(result))
        except OSError as e:
            csv_failure = str(e)
    if include_samples or csv_failure is not None:
        envelope["columns"], envelope["rows"] = digest.columnar(result)
    if csv_failure is not None:
        envelope["note"] = (
            f"CSV write failed ({csv_failure}); full series returned inline"
        )
    return envelope


def monitor_live_data(
    names: list[str],
    duration_seconds: float,
    interval_seconds: float = 1.0,
    include_samples: bool = False,
) -> dict:
    """Sample the named sensors on a fixed interval. Returns a token-lean
    digest: units, per-sensor stats (min/max/mean/n/nulls), samples_collected,
    and csv_path — an absolute path to a local CSV holding the full series,
    which you can open with a script or the file reader when you need
    per-sample detail (don't read the whole file into context — filter or
    aggregate it; older runs persist in the same dir, see AIOBD2_MONITOR_DIR,
    which defaults next to AIOBD2_CAPTURE, else the temp dir). The digest
    usually answers the question directly (a dip shows in min). Pass
    include_samples=true only when you need every point inline — it adds
    columns + rows arrays at ~17 tokens per sample. Failed reads are null in
    rows/CSV and summarized in errors; connection drops are auto-recovered and
    reported in gaps. Get valid names from list_sensors. Limits: duration
    <= 120 s, interval 0.5-30 s, <= 120 samples per call. The server is
    single-user stdio: a monitor run blocks all other tool calls for its
    duration and cannot be cancelled mid-run."""
    err = monitor.validate(duration_seconds, interval_seconds)
    if err is not None:
        return {"error": err}
    unique = list(dict.fromkeys(names))
    unknown = [n for n in unique if n not in REGISTRY]
    if unknown:
        return {"error": f"unknown sensors {unknown}; call list_sensors for the menu"}
    if not unique:
        return {"error": "names must name at least one sensor from list_sensors"}
    defs = [REGISTRY[n] for n in unique]
    result = _with_recovery(
        lambda: monitor.run(get_elm(), defs, duration_seconds, interval_seconds)
    )
    if "samples" not in result:
        return result  # recovery-level error; nothing was collected
    return _monitor_envelope(result, include_samples)


class ActionOutcome(BaseModel):
    """Elicitation form: one optional free-text field for observations."""

    notes: str = ""


_ELICIT_FALLBACK = {
    "error": (
        "elicitation unavailable — relay the instruction to the user in "
        "chat and wait for their explicit confirmation before continuing"
    )
}


async def request_user_action(instruction: str, ctx: Context) -> dict:
    """Ask the human at the vehicle to perform a physical action and wait
    for their answer (e.g. "Start the engine and let it idle"). Use it
    only for physical actions at the vehicle, one instruction per call.
    Blocks until the user responds in the client UI.
    Returns {"status": "done", "notes": ...} when the user confirms (notes
    may carry observations like "engine won't start"), or
    {"status": "declined", "notes": ""} when they refuse — adapt the plan
    rather than retrying the same request. If the client cannot prompt the
    user, returns {"error": ...} telling you to relay the instruction in
    chat and wait for the user's reply before continuing. Never touches
    the vehicle adapter; safe with ignition off."""
    text = instruction.strip()
    if not text:
        return {"error": "instruction must be a non-empty string"}
    if len(text) > 500:
        return {"error": "instruction too long (max 500 characters)"}
    if not ctx.session.check_client_capability(
        ClientCapabilities(elicitation=ElicitationCapability())
    ):
        return _ELICIT_FALLBACK
    try:
        result = await ctx.elicit(message=text, schema=ActionOutcome)
    except Exception as exc:
        print(f"aiobd2: elicitation failed: {exc!r}", file=sys.stderr)
        return _ELICIT_FALLBACK
    if result.action == "accept":
        return {"status": "done", "notes": result.data.notes if result.data else ""}
    if result.action == "decline":
        return {"status": "declined", "notes": ""}
    return _ELICIT_FALLBACK  # cancel: no human reachable — degrade to chat relay


_WRITE_UNGATED_ERROR = {
    "error": (
        "cannot clear diagnostic codes: this client cannot show a confirmation "
        "prompt, and a write to the vehicle must never proceed without explicit "
        "human authorization. Ask the user to run this from an interactive "
        "client (not headless)."
    )
}
_CLEAR_CANCELLED_ERROR = {
    "error": "clear not confirmed (cancelled); no diagnostic codes were cleared."
}


def _dtc_status(elm: Elm327) -> dict:
    """Confirmed DTCs + MIL state — the before/after snapshot for a clear.
    Reuses the scan_dtcs decoders; no new decode math."""
    return {
        "confirmed": dtc.decode_dtc_lines(elm.query_lines(0x03), 0x03),
        "mil_on": dtc.mil_status_lines(elm.query_lines(0x01, 0x01)),
    }


def _after_state(elm: Elm327) -> dict:
    """Best-effort post-clear re-read. The clear has already succeeded (an ECU
    acknowledged with 44); a malformed or no-data re-read must NOT masquerade
    as a failed clear, so a decode/no-data hiccup degrades to a note instead of
    raising. (Deliberately broad like _permanent_dtcs; TransportError still
    propagates to _with_recovery — a re-clear on retry is idempotent.)"""
    try:
        return _dtc_status(elm)
    except (ElmError, ValueError):
        return {"note": "clear acknowledged; post-clear state re-read unavailable"}


def _clear_and_verify(elm: Elm327, before: dict) -> dict:
    """Send mode 04, confirm an ECU acknowledged (44), then best-effort re-read
    to show the result. A non-acknowledgement raises (via mode04) → the clear
    is reported as an error; a successful ack is never overturned by the
    verify read."""
    mode04.parse_clear_response(elm.query_lines(0x04))
    return {"status": "cleared", "before": before, "after": _after_state(elm)}


async def clear_dtcs(ctx: Context) -> dict:
    """Clear stored diagnostic trouble codes (OBD-II mode 04) after explicit
    human confirmation. This ERASES confirmed/pending codes, turns off the
    check-engine light, clears freeze-frame data, and RESETS all readiness
    monitors — the car may fail an emissions test until its drive cycles
    re-run. Best done with the ignition on and the engine off.

    Blocks on a confirmation prompt in the client UI and only writes to the
    car if the user accepts. Returns {"status": "cleared", "before", "after"}
    on success (before/after each = {"confirmed": [...], "mil_on": bool}),
    {"status": "declined", "before"} if the user refuses (adapt the plan), or
    {"error": ...} if the client cannot prompt (the clear is refused, not
    relayed) or the ECU rejects the request. Run scan_dtcs first so you can
    tell the user what will be erased."""
    # 0. Gate first — refuse before touching the car if we cannot confirm.
    if not ctx.session.check_client_capability(
        ClientCapabilities(elicitation=ElicitationCapability())
    ):
        return _WRITE_UNGATED_ERROR

    # 1. Read the current codes for the confirmation prompt + before-state.
    before = _with_recovery(lambda: _dtc_status(get_elm()))
    if "error" in before:
        return before

    # 2. Confirm, naming the exact codes and the consequences.
    codes = before["confirmed"]
    listed = ", ".join(codes) if codes else "no stored fault codes"
    message = (
        f"Clear diagnostic trouble codes? This will erase {listed}, turn off "
        "the check-engine light, clear freeze-frame data, and RESET all "
        "readiness monitors — the car may fail an emissions/smog test until "
        "its drive cycles re-run. Best done with the ignition on and the "
        "engine off. Accept to clear, or decline to cancel."
    )
    try:
        result = await ctx.elicit(message=message, schema=ActionOutcome)
    except Exception as exc:
        print(f"aiobd2: clear_dtcs elicitation failed: {exc!r}", file=sys.stderr)
        return _CLEAR_CANCELLED_ERROR
    if result.action == "decline":
        return {"status": "declined", "before": before}
    if result.action != "accept":
        return _CLEAR_CANCELLED_ERROR  # cancel: no authorization — fail closed

    # 3. Write + verify (own recovery scope; the adapter may have power-cycled
    #    while the human was deciding).
    return _with_recovery(lambda: _clear_and_verify(get_elm(), before))


# Registered via direct calls (not decorators) so tests can call the plain
# functions above without depending on what the decorator returns.
mcp.tool()(get_battery_voltage)
mcp.tool()(scan_dtcs)
mcp.tool()(read_vehicle_info)
mcp.tool()(list_sensors)
mcp.tool()(read_sensors)
mcp.tool()(read_freeze_frame)
mcp.tool()(read_monitor_results)
mcp.tool()(lookup_dtc)
mcp.tool()(monitor_live_data)
mcp.tool()(request_user_action)
mcp.tool()(clear_dtcs)


def main() -> None:
    mcp.run()
