import pytest

from aiobd2 import dtc_db

SOURCE = "Wal33D/dtc-database (MIT, community-aggregated)"


class TestLookup:
    def test_known_code_returns_generic_and_variants(self):
        result = dtc_db.lookup(["P0171"])
        entry = result["P0171"]
        assert entry["generic"] == "System Too Lean Bank 1"
        assert "AUDI" in entry["by_manufacturer"]
        assert "BUICK" in entry["by_manufacturer"]
        assert entry["source"] == SOURCE

    def test_phantom_codes_are_not_in_the_database(self):
        # C0300/C0700 were flatten-parser artifacts; the DB agrees they
        # don't exist as real definitions.
        result = dtc_db.lookup(["C0300", "C0700"])
        assert "not found" in result["C0300"]["error"]
        assert "not found" in result["C0700"]["error"]

    def test_invalid_format_is_a_per_code_error(self):
        result = dtc_db.lookup(["FOO", "P017", ""])
        for raw in ("FOO", "P017", ""):
            assert "not a valid DTC" in result[raw]["error"]

    def test_input_normalized_and_keyed_by_canonical_code(self):
        result = dtc_db.lookup([" p0171 "])
        assert list(result) == ["P0171"]
        assert result["P0171"]["generic"] == "System Too Lean Bank 1"

    def test_duplicates_collapse(self):
        result = dtc_db.lookup(["P0171", "p0171", "P0171"])
        assert list(result) == ["P0171"]

    def test_mixed_batch_isolates_errors(self):
        result = dtc_db.lookup(["P0171", "C0300", "FOO"])
        assert "generic" in result["P0171"]
        assert "error" in result["C0300"]
        assert "error" in result["FOO"]


class TestDatabaseInvariants:
    def test_vendored_db_present_and_populated(self):
        import sqlite3

        assert dtc_db.DB_PATH.is_file()
        conn = sqlite3.connect(f"file:{dtc_db.DB_PATH}?mode=ro&immutable=1", uri=True)
        try:
            (n,) = conn.execute(
                "SELECT count(DISTINCT code) FROM dtc_definitions WHERE locale='en'"
            ).fetchone()
        finally:
            conn.close()
        assert n >= 12000


def test_lookup_works_when_the_path_has_uri_characters(tmp_path, monkeypatch):
    odd = tmp_path / "c#?100%" / "dtc_codes.db"
    odd.parent.mkdir()
    odd.write_bytes(dtc_db.DB_PATH.read_bytes())
    monkeypatch.setattr(dtc_db, "DB_PATH", odd)
    assert dtc_db.lookup(["P0171"])["P0171"]["generic"]
