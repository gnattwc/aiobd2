"""digest.py: token-lean reshaping of monitor results — pure unit tests."""

from aiobd2 import digest


class TestTrim:
    def test_long_decode_float_shrinks(self):
        assert digest.trim(12.941176470588236) == 12.94

    def test_negative_value(self):
        assert digest.trim(-0.78125) == -0.7812

    def test_round_value_unchanged(self):
        assert digest.trim(728.0) == 728.0

    def test_small_o2_voltage_survives(self):
        # The fixed-decimal failure case: round(0.0004884, 3) would be 0.0.
        assert digest.trim(0.0004884) == 0.0004884

    def test_returns_float(self):
        assert isinstance(digest.trim(83), float)


def _result(samples, names=("RPM", "MAF")):
    return {"units": {n: "x" for n in names}, "samples": samples}


class TestSensorStats:
    def test_min_max_mean_n(self):
        samples = [
            {"t": 0.0, "RPM": 700.0, "MAF": 5.0},
            {"t": 1.0, "RPM": 900.0, "MAF": 7.0},
            {"t": 2.0, "RPM": 800.0, "MAF": 6.0},
        ]
        stats = digest.sensor_stats(_result(samples))
        assert stats["RPM"] == {"n": 3, "nulls": 0, "min": 700.0, "max": 900.0, "mean": 800.0}
        assert stats["MAF"]["mean"] == 6.0

    def test_nulls_excluded_from_math_and_counted(self):
        samples = [
            {"t": 0.0, "RPM": 700.0},
            {"t": 1.0, "RPM": None},
            {"t": 2.0, "RPM": 800.0},
        ]
        stats = digest.sensor_stats(_result(samples, names=("RPM",)))
        assert stats["RPM"] == {"n": 2, "nulls": 1, "min": 700.0, "max": 800.0, "mean": 750.0}

    def test_all_null_sensor_has_no_fabricated_stats(self):
        # n counts GOOD samples; nulls counts failed reads. No min/max/mean
        # is ever fabricated for a sensor with zero good reads.
        samples = [{"t": 0.0, "RPM": None}, {"t": 1.0, "RPM": None}]
        stats = digest.sensor_stats(_result(samples, names=("RPM",)))
        assert stats["RPM"] == {"n": 0, "nulls": 2}

    def test_empty_run_lists_each_sensor(self):
        stats = digest.sensor_stats(_result([], names=("RPM", "MAF")))
        assert stats == {"RPM": {"n": 0, "nulls": 0}, "MAF": {"n": 0, "nulls": 0}}

    def test_values_are_trimmed(self):
        samples = [{"t": 0.0, "RPM": 12.941176470588236}]
        stats = digest.sensor_stats(_result(samples, names=("RPM",)))
        assert stats["RPM"]["min"] == 12.94
        assert stats["RPM"]["mean"] == 12.94


class TestDedupErrors:
    def test_repeated_error_collapses_to_one_entry(self):
        errors = [
            {"t": float(i), "name": "MAF", "error": "no response"} for i in range(120)
        ]
        deduped = digest.dedup_errors(errors)
        assert deduped == [
            {"name": "MAF", "error": "no response", "count": 120,
             "first_t": 0.0, "last_t": 119.0}
        ]

    def test_distinct_name_error_pairs_stay_separate_ordered_by_first_t(self):
        errors = [
            {"t": 5.0, "name": "MAF", "error": "no response"},
            {"t": 1.0, "name": "RPM", "error": "no response"},
            {"t": 6.0, "name": "MAF", "error": "timeout"},
        ]
        deduped = digest.dedup_errors(errors)
        assert [d["name"] for d in deduped] == ["RPM", "MAF", "MAF"]
        assert deduped[1] == {"name": "MAF", "error": "no response", "count": 1,
                              "first_t": 5.0, "last_t": 5.0}

    def test_empty_list(self):
        assert digest.dedup_errors([]) == []


class TestColumnar:
    SAMPLES = [
        {"t": 0.0, "RPM": 707.25, "MAF": 5.0},
        {"t": 1.0, "RPM": None, "MAF": 12.941176470588236},
    ]

    def test_columns_and_rows(self):
        columns, rows = digest.columnar(_result(self.SAMPLES))
        assert columns == ["t", "RPM", "MAF"]
        assert rows == [[0.0, 707.2, 5.0], [1.0, None, 12.94]]

    def test_empty_samples(self):
        columns, rows = digest.columnar(_result([]))
        assert columns == ["t", "RPM", "MAF"]
        assert rows == []


class TestCsvText:
    def test_round_trips_through_csv_reader(self):
        import csv
        import io

        text = digest.csv_text(_result(TestColumnar.SAMPLES))
        parsed = list(csv.reader(io.StringIO(text)))
        assert parsed[0] == ["t", "RPM", "MAF"]
        assert parsed[1] == ["0.0", "707.2", "5.0"]
        assert parsed[2] == ["1.0", "", "12.94"]  # blank cell = failed read
        assert text.endswith("\n")
