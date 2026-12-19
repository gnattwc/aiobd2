import pytest

from aiobd2 import dtc


class TestDecodeDtc:
    def test_powertrain_code(self):
        assert dtc.decode_dtc(0x01, 0x71) == "P0171"

    def test_chassis_code(self):
        assert dtc.decode_dtc(0x41, 0x23) == "C0123"

    def test_body_code(self):
        assert dtc.decode_dtc(0x81, 0x00) == "B0100"

    def test_network_code(self):
        assert dtc.decode_dtc(0xD0, 0x00) == "U1000"

    def test_hex_digits_render_as_hex(self):
        assert dtc.decode_dtc(0x0A, 0xBC) == "P0ABC"


class TestDecodeDtcResponse:
    def test_can_response_with_count_byte(self):
        assert dtc.decode_dtc_response([0x43, 0x01, 0x01, 0x71], 0x03) == ["P0171"]

    def test_can_response_no_codes(self):
        assert dtc.decode_dtc_response([0x47, 0x00], 0x07) == []

    def test_legacy_response_skips_zero_padding(self):
        payload = [0x43, 0x01, 0x71, 0x00, 0x00, 0x00, 0x00]
        assert dtc.decode_dtc_response(payload, 0x03) == ["P0171"]

    def test_multiple_codes(self):
        payload = [0x43, 0x02, 0x01, 0x71, 0x03, 0x00]
        assert dtc.decode_dtc_response(payload, 0x03) == ["P0171", "P0300"]

    def test_wrong_mode_echo_raises(self):
        with pytest.raises(ValueError):
            dtc.decode_dtc_response([0x41, 0x01, 0x71], 0x03)


class TestMilStatus:
    def test_mil_on(self):
        assert dtc.mil_status([0x41, 0x01, 0x81, 0x07, 0xE5, 0x00]) is True

    def test_mil_off(self):
        assert dtc.mil_status([0x41, 0x01, 0x00, 0x07, 0xE5, 0x00]) is False

    def test_wrong_payload_raises(self):
        with pytest.raises(ValueError):
            dtc.mil_status([0x43, 0x01])


class TestDecodeDtcLines:
    def test_two_healthy_ecus_yield_no_codes(self):
        # Garage regression: two ECUs each answering "43 00" (zero codes)
        # must NOT merge into a phantom C0300.
        assert dtc.decode_dtc_lines([[0x43, 0x00], [0x43, 0x00]], 0x03) == []

    def test_codes_union_across_ecus(self):
        lines = [[0x43, 0x01, 0x01, 0x71], [0x43, 0x00]]
        assert dtc.decode_dtc_lines(lines, 0x03) == ["P0171"]

    def test_same_code_from_two_ecus_reported_once(self):
        lines = [[0x43, 0x01, 0x01, 0x71], [0x43, 0x01, 0x01, 0x71]]
        assert dtc.decode_dtc_lines(lines, 0x03) == ["P0171"]

    def test_wrong_echo_line_raises(self):
        with pytest.raises(ValueError):
            dtc.decode_dtc_lines([[0x41, 0x00]], 0x03)

    def test_negative_response_line_skipped_when_another_matches(self):
        # An ECU that doesn't support mode 03 may answer 7F 03 12 on the
        # broadcast; that must not kill codes from the ECU that does.
        lines = [[0x7F, 0x03, 0x12], [0x43, 0x01, 0x01, 0x71]]
        assert dtc.decode_dtc_lines(lines, 0x03) == ["P0171"]


class TestMilStatusLines:
    def test_any_ecu_reporting_mil_on_wins(self):
        lines = [[0x41, 0x01, 0x00, 0x07, 0xE5, 0x00], [0x41, 0x01, 0x81, 0x07, 0xE5, 0x00]]
        assert dtc.mil_status_lines(lines) is True

    def test_all_ecus_mil_off(self):
        lines = [[0x41, 0x01, 0x00, 0x07, 0xE5, 0x00], [0x41, 0x01, 0x00, 0x07, 0xE5, 0x00]]
        assert dtc.mil_status_lines(lines) is False

    def test_non_matching_lines_skipped(self):
        lines = [[0x7F, 0x01, 0x12], [0x41, 0x01, 0x81, 0x07, 0xE5, 0x00]]
        assert dtc.mil_status_lines(lines) is True

    def test_no_matching_line_raises(self):
        with pytest.raises(ValueError):
            dtc.mil_status_lines([[0x7F, 0x01, 0x12]])
