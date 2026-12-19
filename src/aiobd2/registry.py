"""PID registry: plain-text sensor names -> OBD-II/CAN request definitions.

Adding a sensor is a reviewed code change here — the LLM can only name
entries from this menu; it can never inject requests. Every entry cites
its source; verified=True is reserved for SAE-spec formulas and values
confirmed against the car in the garage.
"""

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Network:
    name: str
    select_commands: tuple[str, ...]  # AT commands, without the "AT" prefix


# HS-CAN: ISO 15765-4 CAN 11-bit/500k (ELM protocol 6) — the diagnostic bus.
# Init still uses ATSP0 (auto) exactly as the validated PoC did; SP6 only
# pins the protocol when restoring after an MS-CAN excursion (see spec).
HS_CAN = Network("HS-CAN", ("SP6",))

# MS-CAN: the 125 kbit/s bus behind the vLinker MS's software relay.
# UNVERIFIED select sequence: no registry entry uses MS-CAN yet, so it has
# never run on a car. Keeping the sequence as data means correcting it is a
# one-line change with no driver logic touched.
MS_CAN = Network("MS-CAN", ("SP B",))


@dataclass(frozen=True)
class PidDefinition:
    name: str                 # canonical LLM-facing menu key, e.g. "RPM"
    description: str
    network: Network
    header: str | None        # custom tx header ("7E0"); None = default 7DF
    mode: int                 # 0x01 standard, 0x22 proprietary
    pid: int
    pid_width: int            # request PID bytes: 1 (mode 01) or 2 (mode 22)
    decode: Callable[[list[int]], float]  # data bytes (echo stripped) -> value
    unit: str
    verified: bool
    source: str


def _std(name: str, description: str, pid: int,
         decode: Callable[[list[int]], float], unit: str) -> PidDefinition:
    """A standard SAE J1979 Mode 01 sensor on HS-CAN with default headers."""
    return PidDefinition(
        name=name, description=description, network=HS_CAN, header=None,
        mode=0x01, pid=pid, pid_width=1, decode=decode, unit=unit,
        verified=True, source="SAE J1979",
    )


REGISTRY: dict[str, PidDefinition] = {
    d.name: d
    for d in [
        _std("ENGINE_LOAD", "Calculated engine load", 0x04,
             lambda d: d[0] / 2.55, "%"),
        _std("COOLANT_TEMP", "Engine coolant temperature", 0x05,
             lambda d: d[0] - 40, "degC"),
        _std("STFT_B1", "Short-term fuel trim, bank 1", 0x06,
             lambda d: d[0] / 1.28 - 100, "%"),
        _std("LTFT_B1", "Long-term fuel trim, bank 1", 0x07,
             lambda d: d[0] / 1.28 - 100, "%"),
        _std("RPM", "Engine speed", 0x0C,
             lambda d: (d[0] * 256 + d[1]) / 4, "rpm"),
        _std("VEHICLE_SPEED", "Vehicle speed", 0x0D,
             lambda d: d[0], "km/h"),
        _std("TIMING_ADVANCE", "Ignition timing advance before TDC", 0x0E,
             lambda d: d[0] / 2 - 64, "deg"),
        _std("INTAKE_TEMP", "Intake air temperature", 0x0F,
             lambda d: d[0] - 40, "degC"),
        _std("MAF", "Mass air flow rate", 0x10,
             lambda d: (d[0] * 256 + d[1]) / 100, "g/s"),
        _std("THROTTLE", "Throttle position", 0x11,
             lambda d: d[0] / 2.55, "%"),
        _std("O2_B1S1_VOLTAGE", "O2 sensor voltage, bank 1 sensor 1", 0x14,
             lambda d: d[0] / 200, "V"),
        _std("RUNTIME", "Time since engine start", 0x1F,
             lambda d: d[0] * 256 + d[1], "s"),
        _std("CONTROL_MODULE_VOLTAGE", "ECU supply voltage", 0x42,
             lambda d: (d[0] * 256 + d[1]) / 1000, "V"),
    ]
}
