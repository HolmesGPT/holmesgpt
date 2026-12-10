"""Tests for the cleanup of completed HealthChecks (operator.cleanupCompletedChecks)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from apscheduler.triggers.interval import IntervalTrigger
from freezegun import freeze_time
from kubernetes import client

from holmes_operator import context
from holmes_operator.config import OperatorConfig
from holmes_operator.scheduler.job_executor import cleanup_completed_checks
from holmes_operator.scheduler.manager import CLEANUP_JOB_ID, SchedulerManager


def _check(name, phase, completed_hours_ago=None, completion_time=None):
    status = {"phase": phase}
    if completed_hours_ago is not None:
        completion_time = (
            datetime.now(timezone.utc) - timedelta(hours=completed_hours_ago)
        ).isoformat()
    if completion_time is not None:
        status["completionTime"] = completion_time
    return {
        "metadata": {
            "name": name,
            "namespace": "default",
            "uid": f"uid-{name}",
            "resourceVersion": f"rv-{name}",
        },
        "status": status,
    }


def _api(*checks):
    api = MagicMock()
    api.list_cluster_custom_object.return_value = {
        "items": list(checks),
        "metadata": {},
    }
    return api


def _deleted(api):
    return [
        c.kwargs["name"] for c in api.delete_namespaced_custom_object.call_args_list
    ]


async def test_deletes_finished_checks_older_than_ttl():
    api = _api(
        _check("old-completed", "Completed", completed_hours_ago=25),
        _check("old-failed", "Failed", completed_hours_ago=48),
        _check("recent-completed", "Completed", completed_hours_ago=1),
    )

    await cleanup_completed_checks(api, ttl_hours=24)

    assert _deleted(api) == ["old-completed", "old-failed"]
    call = api.delete_namespaced_custom_object.call_args_list[0]
    assert call.kwargs["namespace"] == "default"
    assert call.kwargs["plural"] == "healthchecks"
    assert call.kwargs["body"].preconditions.uid == "uid-old-completed"
    assert call.kwargs["body"].preconditions.resource_version == "rv-old-completed"


async def test_zero_ttl_still_waits_15_minutes():
    api = _api(
        _check("at-15-minutes", "Completed", completion_time="2026-01-01T11:45:00Z"),
        _check(
            "just-under", "Completed", completion_time="2026-01-01T11:45:00.000001Z"
        ),
    )

    with freeze_time("2026-01-01T12:00:00Z"):
        await cleanup_completed_checks(api, ttl_hours=0)

    assert _deleted(api) == ["at-15-minutes"]


async def test_walks_every_page_of_the_list():
    api = MagicMock()
    api.list_cluster_custom_object.side_effect = [
        {
            "items": [_check("page-1", "Completed", completed_hours_ago=30)],
            "metadata": {"continue": "token-2"},
        },
        {
            "items": [_check("page-2", "Failed", completed_hours_ago=30)],
            "metadata": {},
        },
    ]

    calls = MagicMock()
    calls.attach_mock(api.list_cluster_custom_object, "list")
    calls.attach_mock(api.delete_namespaced_custom_object, "delete")

    await cleanup_completed_checks(api, ttl_hours=24)

    assert _deleted(api) == ["page-1", "page-2"]
    # Every page is listed before the first delete, so slow deletes can't expire the token
    assert [c[0] for c in calls.mock_calls] == ["list", "list", "delete", "delete"]
    first, second = api.list_cluster_custom_object.call_args_list
    assert first.kwargs["_continue"] is None
    assert second.kwargs["_continue"] == "token-2"
    assert first.kwargs["limit"] > 0
    assert first.kwargs["_request_timeout"] > 0


async def test_failed_page_still_deletes_what_was_listed():
    api = MagicMock()
    api.list_cluster_custom_object.side_effect = [
        {
            "items": [_check("page-1", "Completed", completed_hours_ago=30)],
            "metadata": {"continue": "token-2"},
        },
        client.exceptions.ApiException(status=410),
    ]

    await cleanup_completed_checks(api, ttl_hours=24)

    assert _deleted(api) == ["page-1"]


async def test_transport_error_on_one_delete_does_not_stop_the_sweep():
    api = _api(
        _check("times-out", "Completed", completed_hours_ago=30),
        _check("next", "Completed", completed_hours_ago=30),
    )
    api.delete_namespaced_custom_object.side_effect = [TimeoutError(), None]

    await cleanup_completed_checks(api, ttl_hours=24)

    assert _deleted(api) == ["times-out", "next"]


async def test_keeps_checks_that_are_not_finished():
    # A rerun goes back to Pending/Running but keeps the previous completionTime
    api = _api(
        _check("pending", "Pending", completed_hours_ago=100),
        _check("running", "Running", completed_hours_ago=100),
        {"metadata": {"name": "no-status", "namespace": "default", "uid": "u"}},
    )

    await cleanup_completed_checks(api, ttl_hours=24)

    api.delete_namespaced_custom_object.assert_not_called()


async def test_keeps_checks_without_a_valid_completion_time():
    api = _api(
        _check("missing", "Completed"),
        _check("garbage", "Failed", completion_time="not-a-date"),
    )

    await cleanup_completed_checks(api, ttl_hours=24)

    api.delete_namespaced_custom_object.assert_not_called()


async def test_parses_zulu_naive_and_long_fraction_completion_times():
    api = _api(
        _check("zulu", "Completed", completion_time="2020-01-01T00:00:00Z"),
        _check("naive", "Completed", completion_time="2020-01-01T00:00:00"),
        _check("nanos", "Completed", completion_time="2020-01-01T00:00:00.123456789Z"),
        _check("tenths", "Completed", completion_time="2020-01-01T00:00:00.5+00:00"),
    )

    await cleanup_completed_checks(api, ttl_hours=24)

    assert _deleted(api) == ["zulu", "naive", "nanos", "tenths"]


# 404: already deleted; 409: rerun or replaced since it was listed
@pytest.mark.parametrize("status_code", [404, 409])
async def test_tolerates_already_deleted_or_changed_checks(status_code):
    api = _api(
        _check("gone", "Completed", completed_hours_ago=30),
        _check("next", "Completed", completed_hours_ago=30),
    )
    api.delete_namespaced_custom_object.side_effect = [
        client.exceptions.ApiException(status=status_code),
        None,
    ]

    await cleanup_completed_checks(api, ttl_hours=24)

    assert _deleted(api) == ["gone", "next"]


async def test_list_failure_does_not_raise():
    api = MagicMock()
    api.list_cluster_custom_object.side_effect = client.exceptions.ApiException(
        status=500
    )

    await cleanup_completed_checks(api, ttl_hours=24)

    api.delete_namespaced_custom_object.assert_not_called()


def test_add_cleanup_job_registers_interval_job():
    api = MagicMock()
    manager = SchedulerManager(timezone_str="UTC", k8s_api=api)

    manager.add_cleanup_job(ttl_hours=48)

    job = manager.scheduler.get_job(CLEANUP_JOB_ID)
    assert job is not None
    assert job.func is cleanup_completed_checks
    assert job.args == (api, 48)
    assert isinstance(job.trigger, IntervalTrigger)
    assert job.trigger.interval == timedelta(minutes=10)
    # First run one interval after startup, not straight away
    first_run = datetime.now(timezone.utc) + timedelta(minutes=10)
    assert abs(job.next_run_time - first_run) < timedelta(seconds=5)


@pytest.mark.parametrize("enabled", [True, False])
async def test_initialize_registers_cleanup_only_when_enabled(enabled):
    config = OperatorConfig(
        holmes_api_url="http://mock-holmes-api:80",
        holmes_api_timeout=300,
        log_level="INFO",
        max_history_items=10,
        cleanup_completed_checks=enabled,
        completed_check_ttl_hours=48,
    )
    manager = MagicMock()
    manager.start = AsyncMock()

    with (
        patch.object(OperatorConfig, "load", return_value=config),
        patch("holmes_operator.context.k8s_config"),
        patch("holmes_operator.context.client"),
        patch("holmes_operator.context.SchedulerManager", return_value=manager),
    ):
        await context.initialize()

    try:
        if enabled:
            manager.add_cleanup_job.assert_called_once_with(48)
        else:
            manager.add_cleanup_job.assert_not_called()
    finally:
        await context.api_client.close()
        context.config = None
        context.api_client = None
        context.k8s_api = None
        context.scheduler_manager = None
