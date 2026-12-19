"""Distill AIOBD2_CAPTURE JSONL files into a replay scenario JSON.

Reads capture files in argument order; every record with both "cmd" and
"response" appends to that command's response list (verbatim — echo,
SEARCHING..., dual-ECU lines intact). Records with "event" (open/close) or
"error" keys are session lifecycle and failure telemetry, not adapter
responses, and are skipped.

Usage (regenerating the vendored mazda3 scenario):
    uv run scripts/build_scenario.py \
        docs/captures/scenario-source/mazda3-garage-2026-07-17.jsonl \
        docs/captures/scenario-source/mazda3-drive-2026-07-17.jsonl \
        --vehicle "2009 Mazda 3 2.3L" \
        --adapter "vLinker MS (ELM327 v2.3)" \
        --captured 2026-07-17 \
        -o src/aiobd2/data/scenarios/mazda3.json

The scenario is built from an IMMUTABLE snapshot under
docs/captures/scenario-source/, NOT the live docs/captures/*.jsonl logs
(those are AIOBD2_CAPTURE append targets and accumulate later/other-car
sessions). A drift-guard test (tests/test_scenarios.py) pins the two.
"""

import argparse
import json
from pathlib import Path


def build_scenario(
    capture_paths: list[Path], vehicle: str, adapter: str, captured: str
) -> dict:
    responses: dict[str, list[str]] = {}
    for path in capture_paths:
        with open(path, encoding="utf-8") as f:
            for line in f:
                record = json.loads(line)
                if "cmd" in record and "response" in record:
                    responses.setdefault(record["cmd"], []).append(
                        record["response"]
                    )
    return {
        "meta": {
            "vehicle": vehicle,
            "adapter": adapter,
            "sources": [str(p) for p in capture_paths],
            "captured": captured,
            "generator": "scripts/build_scenario.py",
        },
        "responses": responses,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("captures", nargs="+", type=Path)
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--vehicle", required=True)
    parser.add_argument("--adapter", required=True)
    parser.add_argument("--captured", required=True, help="capture date, YYYY-MM-DD")
    args = parser.parse_args()
    scenario = build_scenario(
        args.captures, args.vehicle, args.adapter, args.captured
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(scenario, indent=2) + "\n", encoding="utf-8"
    )
    total = sum(len(seq) for seq in scenario["responses"].values())
    print(
        f"wrote {args.output}: {total} responses "
        f"over {len(scenario['responses'])} commands"
    )


if __name__ == "__main__":
    main()
