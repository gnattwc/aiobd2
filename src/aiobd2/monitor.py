"""Timed sampling loop over the sensor registry (monitor_live_data core)."""

import time
from collections.abc import Callable

from . import reader
from .elm import Elm327, ElmError
from .registry import PidDefinition
from .transport import TransportError

MAX_DURATION_SECONDS = 120.0
MIN_INTERVAL_SECONDS = 0.5
MAX_INTERVAL_SECONDS = 30.0
MAX_SAMPLES = 120


def validate(duration_seconds: float, interval_seconds: float) -> str | None:
    """Return a client-facing message for out-of-range parameters, else None."""
    if not 0 < duration_seconds <= MAX_DURATION_SECONDS:
        return f"duration_seconds must be in (0, {MAX_DURATION_SECONDS:g}]"
    if not MIN_INTERVAL_SECONDS <= interval_seconds <= MAX_INTERVAL_SECONDS:
        return (
            f"interval_seconds must be in "
            f"[{MIN_INTERVAL_SECONDS:g}, {MAX_INTERVAL_SECONDS:g}]"
        )
    if duration_seconds / interval_seconds > MAX_SAMPLES:
        return (
            f"duration_seconds/interval_seconds allows at most {MAX_SAMPLES} "
            "samples per call; raise interval_seconds or shorten the run"
        )
    return None


def run(
    elm: Elm327,
    defs: list[PidDefinition],
    duration_seconds: float,
    interval_seconds: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Sample `defs` at t = 0, interval, 2*interval, ... while t < duration.

    A transport failure mid-run does not end it: keep reconnecting (the
    driver's backoff ladder) until the time budget runs out. A recovered
    outage becomes a `gaps` entry; an unrecovered one sets `error`.
    Collected samples are always returned either way.
    """
    samples: list[dict] = []
    errors: list[dict] = []
    gaps: list[dict] = []
    result: dict = {
        "interval_seconds": interval_seconds,
        "requested_duration_seconds": duration_seconds,
        "units": {d.name: d.unit for d in defs},
        "samples": samples,
    }
    unverified = [d.name for d in defs if not d.verified]
    if unverified:
        result["unverified"] = unverified

    t0 = clock()
    tick = 0  # next scheduled sample index
    last_good_t = 0.0
    gap_start: float | None = None  # an outage is open, starting after this t
    while tick * interval_seconds < duration_seconds:
        t = round(clock() - t0, 1)
        try:
            batch = reader.read_batch(elm, defs)
        except (ElmError, TransportError) as e:
            # Power-cycle signature mid-run: keep reconnecting while the
            # time budget lasts; a recovered outage is data, not failure.
            if gap_start is None:
                gap_start = last_good_t
            recovered = False
            last_exc: Exception | None = e
            # The budget is checked only between reconnect attempts, so an
            # unrecoverable outage may overshoot duration_seconds by up to
            # one backoff ladder (~3.5 s); gaps report real elapsed time.
            while clock() - t0 < duration_seconds:
                try:
                    elm.reconnect()
                    recovered = True
                    break
                except TransportError as retry_exc:
                    last_exc = retry_exc
            if not recovered:
                gaps.append(
                    {
                        "from_t": gap_start,
                        "to_t": round(clock() - t0, 1),
                        "reason": "adapter lost; reconnect failed",
                    }
                )
                result["error"] = (
                    "adapter lost mid-monitor and could not be reconnected "
                    f"within the time budget ({last_exc}); returning the "
                    "samples collected so far"
                )
                break
            continue  # sample immediately: the next good sample closes the gap
        sample: dict = {"t": t}
        for name, entry in batch.items():
            if "error" in entry:
                sample[name] = None
                errors.append({"t": t, "name": name, "error": entry["error"]})
            else:
                sample[name] = entry["value"]
        samples.append(sample)
        if gap_start is not None:
            gaps.append(
                {
                    "from_t": gap_start,
                    "to_t": t,
                    "reason": "adapter reconnected after power-cycle",
                }
            )
            gap_start = None
        last_good_t = t
        # Skip any tick slots that elapsed during a slow pass or an outage
        # instead of replaying them in a burst.
        tick = max(tick + 1, int((clock() - t0) // interval_seconds) + 1)
        delay = t0 + tick * interval_seconds - clock()
        if delay > 0:
            sleep(delay)
    if errors:
        result["errors"] = errors
    if gaps:
        result["gaps"] = gaps
    return result
