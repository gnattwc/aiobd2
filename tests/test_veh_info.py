"""Unit tests for mode 09 vehicle-info decoding (pure, no I/O)."""

import pytest

from aiobd2 import veh_info

# ELM327 datasheet p. 44 VIN payload, already reassembled by query_lines.
VIN_PAYLOAD = [
    0x49, 0x02, 0x01, 0x31, 0x44, 0x34, 0x47, 0x50, 0x30, 0x30,
    0x52, 0x35, 0x35, 0x42, 0x31, 0x32, 0x33, 0x34, 0x35, 0x36,
]


def test_decode_datasheet_vin():
    assert veh_info.decode_vin([VIN_PAYLOAD]) == "1D4GP00R55B123456"


def test_decode_vin_strips_leading_zero_pad():
    padded = [[0x49, 0x02, 0x01, 0x00, 0x00] + VIN_PAYLOAD[3:]]
    assert veh_info.decode_vin(padded) == "1D4GP00R55B123456"


def test_decode_vin_no_matching_line_raises():
    with pytest.raises(ValueError, match="no mode 49 02"):
        veh_info.decode_vin([[0x7F, 0x09, 0x11]])


def test_decode_vin_wrong_length_raises():
    short = [[0x49, 0x02, 0x01, 0x31, 0x44, 0x34]]
    with pytest.raises(ValueError, match="17-char VIN"):
        veh_info.decode_vin(short)
