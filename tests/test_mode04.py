"""Mode 04 (Clear Diagnostic Information) response parsing — pure unit tests."""

import pytest

from aiobd2 import mode04


class TestPositiveAcknowledgement:
    def test_single_ecu_ack(self):
        # 44 = 0x40 + 0x04 positive response, no data.
        assert mode04.parse_clear_response([[0x44]]) is None

    def test_multi_ecu_ack(self):
        assert mode04.parse_clear_response([[0x44], [0x44]]) is None

    def test_any_ack_wins_over_a_negative(self):
        # Broadcast 04: one ECU clears, another refuses. Any 0x44 = success.
        assert mode04.parse_clear_response([[0x44], [0x7F, 0x04, 0x22]]) is None


class TestNegativeResponse:
    def test_conditions_not_correct_names_engine_off(self):
        with pytest.raises(ValueError) as exc:
            mode04.parse_clear_response([[0x7F, 0x04, 0x22]])
        assert "conditions not correct" in str(exc.value)
        assert "engine off" in str(exc.value)

    def test_known_nrc_service_not_supported(self):
        with pytest.raises(ValueError, match="service not supported"):
            mode04.parse_clear_response([[0x7F, 0x04, 0x11]])

    def test_unknown_nrc_reports_hex(self):
        with pytest.raises(ValueError, match=r"NRC 0x99"):
            mode04.parse_clear_response([[0x7F, 0x04, 0x99]])

    def test_all_ecus_negative(self):
        with pytest.raises(ValueError, match="refused to clear"):
            mode04.parse_clear_response([[0x7F, 0x04, 0x22], [0x7F, 0x04, 0x22]])


class TestUnexpected:
    def test_empty_lines(self):
        with pytest.raises(ValueError, match="no 0x44"):
            mode04.parse_clear_response([])

    def test_garbage_bytes(self):
        # An echoed request line or a wrong-service response — not an ack.
        with pytest.raises(ValueError, match="no 0x44"):
            mode04.parse_clear_response([[0x41, 0x00]])

    def test_truncated_negative_response_is_unexpected(self):
        # 7F 04 with no NRC byte can't be decoded as a known refusal.
        with pytest.raises(ValueError, match="no 0x44"):
            mode04.parse_clear_response([[0x7F, 0x04]])
