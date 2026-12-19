import json
import subprocess
import sys
from pathlib import Path

import pytest
from aiobd2.scenarios import available_scenarios, load_scenario

REPO_ROOT = Path(__file__).resolve().parent.parent
SCENARIO_PATH = REPO_ROOT / "src" / "aiobd2" / "data" / "scenarios" / "mazda3.json"
# The scenario is pinned to an IMMUTABLE snapshot of the 2026-07-17 Mazda
# captures under scenario-source/, NOT the live capture logs in docs/captures/
# (those are append targets for AIOBD2_CAPTURE and accumulate later sessions /
# other cars). This keeps the drift guard meaningful.
BUILD_CMD = [
    sys.executable,
    "scripts/build_scenario.py",
    "docs/captures/scenario-source/mazda3-garage-2026-07-17.jsonl",
    "docs/captures/scenario-source/mazda3-drive-2026-07-17.jsonl",
    "--vehicle",
    "2009 Mazda 3 2.3L",
    "--adapter",
    "vLinker MS (ELM327 v2.3)",
    "--captured",
    "2026-07-17",
]


class TestVendoredMazda3:
    def test_structure_and_provenance(self):
        data = json.loads(SCENARIO_PATH.read_text(encoding="utf-8"))
        assert data["meta"]["vehicle"] == "2009 Mazda 3 2.3L"
        assert data["meta"]["sources"] == [
            "docs/captures/scenario-source/mazda3-garage-2026-07-17.jsonl",
            "docs/captures/scenario-source/mazda3-drive-2026-07-17.jsonl",
        ]
        # 20 distinct commands across both captures; garage's 107 idle RPM
        # samples precede the drive's 480 (chronological merge order).
        assert len(data["responses"]) == 20
        assert len(data["responses"]["010C"]) == 587
        assert data["responses"]["ATRV"][0] == "12.1V\r\r"

    def test_vendored_file_matches_regeneration(self, tmp_path):
        out = tmp_path / "mazda3.json"
        subprocess.run(
            BUILD_CMD + ["-o", str(out)], check=True, cwd=REPO_ROOT
        )
        assert out.read_bytes() == SCENARIO_PATH.read_bytes()


class TestLoadScenario:
    def test_available_scenarios_lists_mazda3(self):
        assert available_scenarios() == ["mazda3"]

    def test_loads_mazda3_responses(self):
        responses = load_scenario("mazda3")
        assert responses["ATRV"][0] == "12.1V\r\r"
        assert len(responses["010C"]) == 587

    def test_unknown_name_raises_listing_available(self):
        with pytest.raises(ValueError, match=r"unknown scenario 'nope'.*mazda3"):
            load_scenario("nope")

    def test_non_identifier_name_rejected(self):
        with pytest.raises(ValueError, match="invalid scenario name"):
            load_scenario("../evil")

    def test_malformed_scenario_file_raises_value_error(self, tmp_path, monkeypatch):
        import aiobd2.scenarios as scenarios

        (tmp_path / "broken.json").write_text('{"meta": {}}', encoding="utf-8")
        monkeypatch.setattr(scenarios, "SCENARIOS_DIR", tmp_path)
        with pytest.raises(ValueError, match="no 'responses' object"):
            scenarios.load_scenario("broken")
