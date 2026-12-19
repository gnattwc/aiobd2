"""Offline DTC-definition lookup backed by the vendored community database.

Data: src/aiobd2/data/dtc_codes.db (see NOTICE for provenance). Definitions
are community-aggregated — generic SAE rows and per-manufacturer variants
are different trust tiers, so both are returned, labeled.
"""

import re
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).parent / "data" / "dtc_codes.db"
SOURCE = "Wal33D/dtc-database (MIT, community-aggregated)"

_CODE_RE = re.compile(r"^[PCBU][0-9A-F]{4}$")


def lookup(codes: list[str]) -> dict[str, dict]:
    """Look up definitions for each code; per-code errors never kill the batch.

    Raises sqlite3.Error/OSError only for database-level failures (missing or
    corrupt vendored file) — the caller maps those to a tool-level error.
    """
    results: dict[str, dict] = {}
    conn = sqlite3.connect(f"{DB_PATH.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        for raw in dict.fromkeys(codes):  # preserve order, drop duplicates
            code = str(raw).strip().upper()
            if not _CODE_RE.match(code):
                results[raw] = {
                    "error": f"not a valid DTC format: {raw!r} (expected like P0171)"
                }
                continue
            if code in results:  # "p0171" and "P0171" collapse post-normalization
                continue
            rows = conn.execute(
                "SELECT manufacturer, description, is_generic FROM dtc_definitions"
                " WHERE code = ? AND locale = 'en'"
                " ORDER BY is_generic DESC, manufacturer",
                (code,),
            ).fetchall()
            if not rows:
                results[code] = {"error": f"{code} not found in the DTC database"}
                continue
            results[code] = {
                "generic": next((d for _, d, g in rows if g), None),
                "by_manufacturer": {m: d for m, d, g in rows if not g},
                "source": SOURCE,
            }
    finally:
        conn.close()
    return results
