import pytest
from dateutil import parser  # type: ignore
from freezegun import freeze_time

from holmes.plugins.toolsets.utils import (
    normalize_relative_time,
    process_timestamps_to_int,
    process_timestamps_to_rfc3339,
    to_unix_ms,
    toolset_name_for_one_liner,
)


@freeze_time("2020-09-14T13:50:40Z")
@pytest.mark.parametrize(
    "start_timestamp, end_timestamp, expected_start, expected_end",
    [
        (
            None,
            None,
            "2020-09-14T12:50:40Z",
            "2020-09-14T13:50:40Z",
        ),
        (
            -7200,
            0,  # alias for now()
            "2020-09-14T11:50:40Z",
            "2020-09-14T13:50:40Z",
        ),
        (
            -7200,  # always relative to end
            -1800,  # relative to now() when negative
            "2020-09-14T11:20:40Z",
            "2020-09-14T13:20:40Z",
        ),
        # Integer timestamps
        (
            1600000000,
            1600003600,
            "2020-09-13T12:26:40Z",
            "2020-09-13T13:26:40Z",
        ),
        # RFC3339 formatted timestamps
        (
            "2020-09-13T12:26:40Z",
            "2020-09-13T13:26:40Z",
            "2020-09-13T12:26:40Z",
            "2020-09-13T13:26:40Z",
        ),
        # Negative start integer as relative time to Unix
        (
            -3600,
            1600003600,
            "2020-09-13T12:26:40Z",
            "2020-09-13T13:26:40Z",
        ),
        # Negative start integer as relative time to RFC3339
        (
            -300,
            "2020-09-13T12:26:40Z",
            "2020-09-13T12:21:40Z",
            "2020-09-13T12:26:40Z",
        ),
        # Auto inversion, Negative end integer as relative time to RFC3339
        (
            "2020-09-13T12:26:40Z",
            -300,
            "2020-09-13T12:21:40Z",
            "2020-09-13T12:26:40Z",
        ),
        # Auto-inversion if start is after end
        (
            1600003600,
            1600000000,
            "2020-09-13T12:26:40Z",
            "2020-09-13T13:26:40Z",
        ),
        # String integers
        (
            "1600000000",
            "1600003600",
            "2020-09-13T12:26:40Z",
            "2020-09-13T13:26:40Z",
        ),
        # Mixed format (RFC3339 + Unix)
        (
            "2020-09-13T12:26:40Z",
            1600003600,
            "2020-09-13T12:26:40Z",
            "2020-09-13T13:26:40Z",
        ),
        # Mixed format (Unix + RFC3339)
        (
            1600000000,
            "2020-09-13T13:26:40Z",
            "2020-09-13T12:26:40Z",
            "2020-09-13T13:26:40Z",
        ),
        # "now" as end
        (
            -3600,
            "now",
            "2020-09-14T12:50:40Z",
            "2020-09-14T13:50:40Z",
        ),
        # Relative duration as start, relative to end
        (
            "-7d",
            "now",
            "2020-09-07T13:50:40Z",
            "2020-09-14T13:50:40Z",
        ),
        # Compound relative duration as start
        (
            "-1h30m",
            "2020-09-13T13:26:40Z",
            "2020-09-13T11:56:40Z",
            "2020-09-13T13:26:40Z",
        ),
        # Relative durations for both, end relative to now()
        (
            "-2h",
            "-30m",
            "2020-09-14T11:20:40Z",
            "2020-09-14T13:20:40Z",
        ),
        # "now-<duration>" as start is absolute, not relative to end
        (
            "now-7d",
            "2020-09-13T13:26:40Z",
            "2020-09-07T13:50:40Z",
            "2020-09-13T13:26:40Z",
        ),
        # Relative duration as end with an absolute start is relative to now
        (
            "2020-09-14T11:50:40Z",
            "-1h",
            "2020-09-14T11:50:40Z",
            "2020-09-14T12:50:40Z",
        ),
        # "now-<duration>" for both
        (
            "now-2h",
            "now-1h",
            "2020-09-14T11:50:40Z",
            "2020-09-14T12:50:40Z",
        ),
    ],
)
def test_process_timestamps_to_rfc3339(
    start_timestamp, end_timestamp, expected_start, expected_end
):
    result_start, result_end = process_timestamps_to_rfc3339(
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
        default_time_span_seconds=3600,
    )

    # For time-dependent tests, we allow a small tolerance
    if start_timestamp is None or end_timestamp is None:
        # Parse the times to compare them within a small tolerance
        result_start_dt = parser.parse(result_start)
        result_end_dt = parser.parse(result_end)
        expected_start_dt = parser.parse(expected_start)
        expected_end_dt = parser.parse(expected_end)

        # Allow 2 seconds tolerance for current time comparisons
        assert abs((result_start_dt - expected_start_dt).total_seconds()) < 2
        assert abs((result_end_dt - expected_end_dt).total_seconds()) < 2
    else:
        assert result_start == expected_start
        assert result_end == expected_end


@freeze_time("2020-09-14T13:50:40Z")
@pytest.mark.parametrize(
    "value, expected",
    [
        ("now", 1600091440),
        (" NOW ", 1600091440),
        ("-7d", -604800),
        ("-1h30m", -5400),
        ("-45s", -45),
        (-3600, -3600),
        (None, None),
        ("2020-09-13T12:26:40Z", "2020-09-13T12:26:40Z"),
        ("1600000000", "1600000000"),
        ("7d", "7d"),
        ("-7x", "-7x"),
        ("now-7d", 1599486640),
        (" NOW-1h30m ", 1600086040),
        ("now-7D", "now-7D"),
        ("now+1h", "now+1h"),
        ("now-", "now-"),
    ],
)
def test_normalize_relative_time(value, expected):
    assert normalize_relative_time(value) == expected


# "-30000101m" would otherwise be parsed by dateutil as 3000-01-01
@freeze_time("2020-09-14T13:50:40Z")
@pytest.mark.parametrize("value", ["now-20000d", "now-30000101m"])
def test_now_minus_duration_before_epoch_is_rejected(value):
    with pytest.raises(ValueError, match="before the Unix epoch"):
        normalize_relative_time(value)


@freeze_time("2020-09-14T13:50:40Z")
@pytest.mark.parametrize("end", ["-20000d", "-30000101m"])
@pytest.mark.parametrize("start", [None, -3600, "2020-09-14T12:00:00Z"])
def test_relative_end_before_epoch_is_rejected(start, end):
    with pytest.raises(ValueError, match="before the Unix epoch"):
        process_timestamps_to_int(start, end, 3600)


@pytest.mark.parametrize(
    "date_time_str, expected_timestamp",
    [
        ("2023-11-20T10:30:45.123Z", 1700476245123),
        ("2023-11-20T10:30:45.123+00:00", 1700476245123),
        ("2023-11-20T08:30:45.123-02:00", 1700476245123),
        ("2023-11-20T12:30:45.123+02:00", 1700476245123),
        ("2023-11-20T19:00:45.123+08:30", 1700476245123),
        ("2023-11-20T02:00:45.123-08:30", 1700476245123),
    ],
)
def test_to_unix_ms(date_time_str, expected_timestamp):
    assert to_unix_ms(date_time_str) == expected_timestamp


@pytest.mark.parametrize(
    "toolset_name, expected_name",
    [
        ("datadog/traces", "Datadog"),
        ("datadog", "Datadog"),
        ("", ""),
    ],
)
def test_toolset_name_for_one_liner(toolset_name, expected_name):
    assert toolset_name_for_one_liner(toolset_name) == expected_name
