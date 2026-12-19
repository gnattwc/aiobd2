import pytest

from aiobd2.registry import HS_CAN, MS_CAN, REGISTRY, Network, PidDefinition


class TestDecodeFormulas:
    """SAE J1979 worked examples: raw data bytes -> physical value."""

    CASES = [
        ("ENGINE_LOAD", [0xFF], 100.0),
        ("COOLANT_TEMP", [0x7B], 83),
        ("STFT_B1", [0x80], 0.0),
        ("LTFT_B1", [0xC0], 50.0),
        ("RPM", [0x0B, 0xB8], 750.0),
        ("VEHICLE_SPEED", [0x40], 64),
        ("TIMING_ADVANCE", [0x80], 0.0),
        ("INTAKE_TEMP", [0x28], 0),
        ("MAF", [0x01, 0xF4], 5.0),
        ("THROTTLE", [0x00], 0.0),
        ("O2_B1S1_VOLTAGE", [0x64], 0.5),
        ("RUNTIME", [0x01, 0x2C], 300),
        ("CONTROL_MODULE_VOLTAGE", [0x39, 0xD4], 14.804),
    ]

    @pytest.mark.parametrize("name,data,expected", CASES)
    def test_decode(self, name, data, expected):
        assert REGISTRY[name].decode(data) == pytest.approx(expected)

    def test_every_standard_entry_has_a_decode_case(self):
        tested = {name for name, _, _ in self.CASES}
        standard = {d.name for d in REGISTRY.values() if d.source == "SAE J1979"}
        assert standard == tested


class TestRegistryInvariants:
    def test_keys_match_entry_names(self):
        assert all(name == d.name for name, d in REGISTRY.items())

    def test_mode01_entries_use_one_byte_pids(self):
        for d in REGISTRY.values():
            assert d.pid_width in (1, 2)
            if d.mode == 0x01:
                assert d.pid_width == 1
                assert d.pid <= 0xFF

    def test_verified_entries_cite_sae_or_garage(self):
        for d in REGISTRY.values():
            assert d.source, f"{d.name} has no source"
            if not d.verified:
                assert d.source.startswith("http"), (
                    f"unverified entry {d.name} needs a citation URL"
                )

    def test_standard_entries_are_hs_can_defaults(self):
        for d in REGISTRY.values():
            if d.source == "SAE J1979":
                assert d.network is HS_CAN
                assert d.header is None
                assert d.verified is True


class TestNetworks:
    def test_networks_are_distinct_frozen_values(self):
        assert HS_CAN != MS_CAN
        assert isinstance(HS_CAN, Network)
        with pytest.raises(Exception):
            HS_CAN.name = "x"  # frozen

    def test_definitions_are_frozen(self):
        with pytest.raises(Exception):
            REGISTRY["RPM"].pid = 0x0D
