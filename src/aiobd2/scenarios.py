"""Vendored replay scenarios: real-car capture traffic for AIOBD2_PORT=mock:<name>.

Scenario files live in data/scenarios/<name>.json, generated from
docs/captures/*.jsonl by scripts/build_scenario.py. Format:
{"meta": {...provenance...}, "responses": {cmd: [response, ...]}}.
Feed the responses dict to transport.ReplayTransport.
"""

import json
from pathlib import Path

SCENARIOS_DIR = Path(__file__).parent / "data" / "scenarios"


def available_scenarios() -> list[str]:
    return sorted(p.stem for p in SCENARIOS_DIR.glob("*.json"))


def load_scenario(name: str) -> dict[str, list[str]]:
    if not name.isidentifier():
        raise ValueError(f"invalid scenario name {name!r}")
    path = SCENARIOS_DIR / f"{name}.json"
    if not path.is_file():
        available = ", ".join(available_scenarios()) or "none"
        raise ValueError(f"unknown scenario {name!r}; available: {available}")
    with open(path, encoding="utf-8") as f:
        responses = json.load(f).get("responses")
    if not isinstance(responses, dict):
        raise ValueError(f"scenario file {path} has no 'responses' object")
    return responses
