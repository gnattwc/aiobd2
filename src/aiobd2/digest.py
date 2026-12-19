"""Token-lean serialization of monitor results — pure, no I/O, no env.

monitor.run() keeps returning full-fidelity samples; these functions reshape
that result at the tool boundary: per-sensor stats, deduplicated errors,
columnar rows, and CSV text. server.py owns file I/O and env resolution.
"""


def trim(v: float) -> float:
    """Round to 4 significant digits. Sig-figs, not fixed decimals: small O2
    voltages must survive (0.0004884 stays 0.0004884) while long decode
    floats shrink (12.941176470588236 -> 12.94)."""
    return float(f"{v:.4g}")


def sensor_stats(result: dict) -> dict:
    """Per-sensor digest over result["samples"]: n (good reads), nulls
    (failed reads), and trimmed min/max/mean when any good read exists.
    Never fabricates stats for a sensor with zero good samples."""
    stats: dict = {}
    for name in result["units"]:
        good = [s[name] for s in result["samples"] if s[name] is not None]
        entry: dict = {
            "n": len(good),
            "nulls": len(result["samples"]) - len(good),
        }
        if good:
            entry["min"] = trim(min(good))
            entry["max"] = trim(max(good))
            entry["mean"] = trim(sum(good) / len(good))
        stats[name] = entry
    return stats



def dedup_errors(errors: list[dict]) -> list[dict]:
    """Collapse monitor.run's per-tick error objects: group by (name, error)
    -> {"name","error","count","first_t","last_t"}, ordered by first_t. A
    sensor failing every tick of a 120-sample run becomes one entry."""
    grouped: dict[tuple[str, str], dict] = {}
    for e in errors:
        g = grouped.get((e["name"], e["error"]))
        if g is None:
            grouped[(e["name"], e["error"])] = {
                "name": e["name"],
                "error": e["error"],
                "count": 1,
                "first_t": e["t"],
                "last_t": e["t"],
            }
        else:
            g["count"] += 1
            g["last_t"] = e["t"]
    return sorted(grouped.values(), key=lambda g: g["first_t"])


def columnar(result: dict) -> tuple[list[str], list[list]]:
    """(columns, rows): columns = ["t", *sensor names]; rows = one bare array
    per sample (trimmed values, None = failed read). The key-per-sample
    repetition of the legacy format is what this removes."""
    names = list(result["units"])
    rows = [
        [s["t"], *(None if s[n] is None else trim(s[n]) for n in names)]
        for s in result["samples"]
    ]
    return ["t", *names], rows


def csv_text(result: dict) -> str:
    """The CSV file body: header + one line per sample, blank cell for a
    failed read. Sensor names are registry identifiers (no commas/quotes),
    so plain joins are safe."""
    columns, rows = columnar(result)
    lines = [",".join(columns)]
    for row in rows:
        lines.append(",".join("" if v is None else repr(v) for v in row))
    return "\n".join(lines) + "\n"
