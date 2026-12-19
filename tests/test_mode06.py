"""Unit tests for mode 06 decoding (pure, no I/O). Values pinned to ISO
15031-5:2006 Annex E and its worked examples (Tables 168, 170)."""

import pytest

from aiobd2 import mode06


def test_unsigned_scale_and_unit():
    # UASID 0x0A = 0.122 mV/bit; ISO Table 168 rec 1 word 0x0BB0.
    assert mode06.decode_value(0x0A, 0x0BB0) == {"value": pytest.approx(365.024), "unit": "mV"}


def test_count_unit():
    assert mode06.decode_value(0x24, 0x0096) == {"value": 150.0, "unit": "count"}


def test_signed_twos_complement():
    # UASID 0x8C = 0.01 V signed; 0xFFFF -> -1 -> -0.01 V.
    assert mode06.decode_value(0x8C, 0xFFFF) == {"value": pytest.approx(-0.01), "unit": "V"}


def test_unsigned_with_offset():
    # UASID 0x16 = 0.1 degC/bit, offset -40; word 0 -> -40 C.
    assert mode06.decode_value(0x16, 0x0000) == {"value": pytest.approx(-40.0), "unit": "degC"}


def test_boolean_uasid():
    assert mode06.decode_value(0x2E, 0x0000) == {"value": False, "unit": None}
    assert mode06.decode_value(0x2E, 0x0001) == {"value": True, "unit": None}


def test_unknown_uasid_returns_raw_with_note():
    result = mode06.decode_value(0x50, 0x1234)
    assert result["raw"] == 0x1234
    assert result["unit"] is None
    assert "0x50" in result["note"]


def test_reserved_uasid_not_fabricated():
    assert "note" in mode06.decode_value(0x00, 0x1234)
    assert "note" in mode06.decode_value(0xFF, 0x1234)


# ISO 15031-5:2006 Table 168: response to `06 01`, three 9-byte records.
TABLE_168 = [[
    0x46,
    0x01, 0x01, 0x0A, 0x0B, 0xB0, 0x0B, 0xB0, 0x0B, 0xB0,
    0x01, 0x05, 0x10, 0x00, 0x48, 0x00, 0x00, 0x00, 0x64,
    0x01, 0x85, 0x24, 0x00, 0x96, 0x00, 0x4B, 0xFF, 0xFF,
]]


def test_parse_three_records():
    recs = mode06.parse_monitor_records(TABLE_168)
    assert len(recs) == 3
    assert recs[0] == {"mid": "0x01", "tid": "0x01", "value": pytest.approx(365.024),
                       "unit": "mV", "min": pytest.approx(365.024),
                       "max": pytest.approx(365.024), "in_range": True}
    assert recs[1]["value"] == 72.0 and recs[1]["max"] == 100.0 and recs[1]["in_range"] is True
    assert recs[2] == {"mid": "0x01", "tid": "0x85", "value": 150.0, "unit": "count",
                       "min": 75.0, "max": 65535.0, "in_range": True}


def test_parse_boolean_record_omits_limits():
    # ISO Table 170: 46 21 87 2E 0000 0000 0000 (catalyst monitor not yet run).
    line = [[0x46, 0x21, 0x87, 0x2E, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]]
    assert mode06.parse_monitor_records(line) == [
        {"mid": "0x21", "tid": "0x87", "value": False, "unit": None}
    ]


def test_parse_ignores_non_46_lines_and_trailing():
    # A stray non-46 line is skipped; a partial trailing record is ignored.
    lines = [[0x7F, 0x06, 0x11], [0x46, 0x01, 0x01, 0x24, 0x00, 0x0A, 0x00, 0x00, 0x00, 0x14, 0x99]]
    recs = mode06.parse_monitor_records(lines)
    assert len(recs) == 1 and recs[0]["value"] == 10.0


def test_supported_mids_decodes_bitmap():
    # 46 00 80 00 00 00 -> MSB set -> MID 0x01 supported.
    assert mode06.supported_mids(0x00, [[0x46, 0x00, 0x80, 0x00, 0x00, 0x00]]) == [0x01]
    # base 0x20, same bit -> MID 0x21.
    assert mode06.supported_mids(0x20, [[0x46, 0x20, 0x80, 0x00, 0x00, 0x00]]) == [0x21]


def test_supported_mids_skips_range_selector_ids():
    # Bit for MID 0x20 (a reserved bitmap-base) must not be emitted as a MID.
    assert 0x20 not in mode06.supported_mids(0x00, [[0x46, 0x00, 0x00, 0x00, 0x00, 0x01]])


def test_signed_with_offset_row_39():
    # UASID 0x39 = 0.01 %, offset -327.68 (unsigned but negative via offset).
    assert mode06.decode_value(0x39, 0x0000) == {"value": pytest.approx(-327.68), "unit": "%"}


def test_parse_unknown_uasid_record_carries_raw_and_note():
    # UASID 0x50 is not in the table -> raw + note, no min/max/in_range.
    line = [[0x46, 0x01, 0x01, 0x50, 0x12, 0x34, 0x00, 0x00, 0xFF, 0xFF]]
    rec = mode06.parse_monitor_records(line)[0]
    assert rec["mid"] == "0x01" and rec["raw"] == 0x1234 and rec["unit"] is None
    assert "0x50" in rec["note"] and "in_range" not in rec


def test_supported_mids_higher_byte_bit_and_wrong_base_ignored():
    # Bit in byte 1 (MID 0x0A) plus a stray non-matching-base line.
    lines = [[0x46, 0x20, 0x80, 0x00, 0x00, 0x00], [0x46, 0x00, 0x00, 0x40, 0x00, 0x00]]
    # base 0x00: byte1=0x40 -> k=9 -> MID 0x0A. The 46 20 line is ignored here.
    assert mode06.supported_mids(0x00, lines) == [0x0A]


def test_supported_mids_unions_across_multiple_ecu_lines():
    # Two ECUs answer 06 00 with different bitmaps; union both, dedup.
    lines = [[0x46, 0x00, 0x80, 0x00, 0x00, 0x00],   # MID 0x01
             [0x46, 0x00, 0xC0, 0x00, 0x00, 0x00]]   # MID 0x01 + 0x02
    assert mode06.supported_mids(0x00, lines) == [0x01, 0x02]
