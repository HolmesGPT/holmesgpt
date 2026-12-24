import os
import subprocess
import sys
from http import HTTPStatus
from unittest import mock

import pytest

from holmes.version import (
    HOLMES_GET_INFO_URL,
    check_version,
    check_version_async,
    fetch_holmes_info,
)


def test_version_check_matches_latest(responses):
    fetch_holmes_info.cache_clear()
    with mock.patch("holmes.version.get_version", return_value="1.0.0"):
        responses.add(
            responses.GET,
            "https://api.robusta.dev/api/holmes/get_info",
            json={"latest_version": "1.0.0"},
        )
        result = check_version()
        assert result.is_latest
        assert result.current_version == "1.0.0"
        assert result.latest_version == "1.0.0"
        assert result.update_message is None


def test_version_check_matches_latest_on_dev(responses):
    fetch_holmes_info.cache_clear()
    with mock.patch("holmes.version.get_version", return_value="dev-1.0.0"):
        responses.add(
            responses.GET,
            "https://api.robusta.dev/api/holmes/get_info",
            json={"latest_version": "1.0.0"},
        )
        result = check_version()
        assert result.is_latest
        assert result.current_version == "dev-1.0.0"
        assert result.latest_version == "1.0.0"
        assert result.update_message is None


def test_version_check_outdated(responses):
    fetch_holmes_info.cache_clear()
    with mock.patch("holmes.version.get_version", return_value="0.9.0"):
        responses.add(
            responses.GET,
            "https://api.robusta.dev/api/holmes/get_info",
            json={"latest_version": "1.0.0"},
        )
        result = check_version()
        assert not result.is_latest
        assert result.current_version == "0.9.0"
        assert result.latest_version == "1.0.0"
        assert "Update available: 1.0.0 (current: 0.9.0)" in result.update_message


def test_version_check_failed_fetch(responses):
    fetch_holmes_info.cache_clear()
    responses.add(
        responses.GET,
        "https://api.robusta.dev/api/holmes/get_info",
        status=HTTPStatus.INTERNAL_SERVER_ERROR,
    )
    with mock.patch("holmes.version.get_version", return_value="1.0.0"):
        result = check_version()
        assert result.is_latest  # Assumes latest on failure
        assert result.current_version == "1.0.0"
        assert result.latest_version is None
        assert result.update_message is None


@pytest.fixture
def version_cache(tmp_path, monkeypatch):
    config_dir = tmp_path / "holmes-config"
    monkeypatch.setattr("holmes.version.config_path_dir", str(config_dir))
    monkeypatch.setattr("holmes.version.get_version", lambda: "0.9.0")
    fetch_holmes_info.cache_clear()
    yield config_dir / "version"
    fetch_holmes_info.cache_clear()


def test_version_check_uses_cache_in_a_new_process(version_cache, responses):
    responses.add(responses.GET, HOLMES_GET_INFO_URL, json={"latest_version": "1.0.0"})
    results = []
    check_version_async(results.append).join(timeout=5)
    message = "Update available: 1.0.0 (current: 0.9.0)"
    assert [result.update_message for result in results] == [message]
    assert version_cache.read_text(encoding="utf-8") == "1.0.0\n"

    script = """
from unittest.mock import patch
from requests.exceptions import Timeout
from holmes.version import check_version_async

with patch('holmes.__version__', '0.9.0'), patch(
    'holmes.version.requests.get', side_effect=Timeout
) as fetch:
    check_version_async(lambda result: print(result.update_message)).join()
    fetch.assert_called_once()
"""
    next_run = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "HOLMES_CONFIGPATH_DIR": str(version_cache.parent)},
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    assert next_run.stdout.strip() == message
    assert version_cache.read_text(encoding="utf-8") == "1.0.0\n"


def test_version_check_reports_cached_version_before_refresh(version_cache, responses):
    version_cache.parent.mkdir()
    version_cache.write_text("1.0.0\n", encoding="utf-8")
    events = []

    def fetch_latest(_request):
        events.append("fetch")
        return 200, {"Content-Type": "application/json"}, '{"latest_version": "1.1.0"}'

    responses.add_callback(responses.GET, HOLMES_GET_INFO_URL, callback=fetch_latest)
    check_version_async(lambda result: events.append(result.latest_version)).join(
        timeout=5
    )

    assert events == ["1.0.0", "fetch"]
    assert version_cache.read_text(encoding="utf-8") == "1.1.0\n"


@pytest.mark.parametrize(
    "cached",
    ["1.0.0", pytest.param("0" * 5000 + ".0.0", id="oversized-component")],
)
def test_version_check_ignores_stale_or_corrupt_cache_and_reports_live_update(
    version_cache, responses, monkeypatch, cached
):
    monkeypatch.setattr("holmes.version.get_version", lambda: "1.1.0")
    version_cache.parent.mkdir()
    version_cache.write_text(f"{cached}\n", encoding="utf-8")
    responses.add(responses.GET, HOLMES_GET_INFO_URL, json={"latest_version": "1.2.0"})

    results = []
    check_version_async(results.append).join(timeout=5)

    assert [result.update_message for result in results] == [
        "Update available: 1.2.0 (current: 1.1.0)"
    ]
    assert version_cache.read_text(encoding="utf-8") == "1.2.0\n"


@pytest.mark.parametrize(
    ("installed", "cached", "live", "expected"),
    [
        ("0.48.0-alpha", "0.47.0", "0.49.0", "0.49.0"),
        ("0.47.0-alpha.1", "0.47.0", "0.49.0", "0.47.0"),
        ("0.36.0-alpha2", "0.35.0", "0.36.0", "0.36.0"),
        ("0.48.0-alpha", "0.47.0", "0.47.1", None),
        ("0.48.0", "0.49.0-alpha", "0.48.0", None),
        ("0.48.0-dev.1+abc", "0.49.0", "0.49.0", None),
    ],
)
def test_version_check_with_prereleases(
    version_cache, responses, monkeypatch, installed, cached, live, expected
):
    monkeypatch.setattr("holmes.version.get_version", lambda: installed)
    version_cache.parent.mkdir()
    version_cache.write_text(cached, encoding="utf-8")
    responses.add(responses.GET, HOLMES_GET_INFO_URL, json={"latest_version": live})

    results = []
    check_version_async(results.append).join(timeout=5)

    (result,) = results
    assert result.is_latest == (expected is None)
    assert result.update_message == (
        f"Update available: {expected} (current: {installed})" if expected else None
    )
    assert version_cache.read_text(encoding="utf-8") == f"{live}\n"


@pytest.mark.parametrize("latest", ["unavailable", "0.50.0-alpha"])
def test_version_check_keeps_last_stable_cache_on_unusable_refresh(
    version_cache, responses, latest
):
    version_cache.parent.mkdir()
    version_cache.write_text("0.49.0\n", encoding="utf-8")
    responses.add(responses.GET, HOLMES_GET_INFO_URL, json={"latest_version": latest})

    results = []
    check_version_async(results.append).join(timeout=5)

    assert [result.latest_version for result in results] == ["0.49.0"]
    assert len(responses.calls) == 1
    assert version_cache.read_text(encoding="utf-8") == "0.49.0\n"


def test_version_check_reports_live_version_when_cache_is_unavailable(
    version_cache, responses
):
    version_cache.mkdir(parents=True)
    responses.add(responses.GET, HOLMES_GET_INFO_URL, json={"latest_version": "1.0.0"})
    results = []
    check_version_async(results.append).join(timeout=5)

    assert [result.latest_version for result in results] == ["1.0.0"]
    assert list(version_cache.parent.iterdir()) == [version_cache]
