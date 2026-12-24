"""Health check behaviour of the Elasticsearch toolsets, mainly for 403 responses.

`_cluster/health` needs the cluster-level `monitor` privilege. elasticsearch/cluster
needs it too, but searching with elasticsearch/data does not.
"""

import pytest
import responses

from holmes.core.tools import StructuredToolResultStatus
from holmes.plugins.toolsets.elasticsearch.elasticsearch import (
    ElasticsearchClusterToolset,
    ElasticsearchDataToolset,
)
from holmes.plugins.toolsets.multi_instance import (
    INSTANCE_PARAM_NAME,
    multi_instance,
)
from tests.conftest import create_mock_tool_invoke_context

URL = "https://es.internal:9200"
BOTH_TOOLSETS = [ElasticsearchDataToolset, ElasticsearchClusterToolset]


def _security_exception(reason):
    cause = {"type": "security_exception", "reason": reason}
    return {"error": {"root_cause": [cause], **cause}, "status": 403}


# Reasons returned by Elasticsearch 8.17.0 and OpenSearch 2.17.0 for a user that
# only has the index-level `read` privilege.
ELASTICSEARCH_REASON = (
    "action [cluster:monitor/health] is unauthorized for user [u0] with effective "
    "roles [r0], this action is granted by the cluster privileges [monitor,manage,all]"
)
OPENSEARCH_REASON = (
    "no permissions for [cluster:monitor/health] and User [name=u0, "
    "backend_roles=[], requestedTenant=null]"
)
BOTH_REASONS = pytest.mark.parametrize(
    "reason",
    [ELASTICSEARCH_REASON, OPENSEARCH_REASON],
    ids=["elasticsearch", "opensearch"],
)


def _check(toolset_cls, **response):
    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, f"{URL}/_cluster/health", **response)
        return toolset_cls().prerequisites_callable({"api_url": URL, "api_key": "k"})


@pytest.mark.parametrize("toolset_cls", BOTH_TOOLSETS)
def test_200_passes(toolset_cls):
    ok, message = _check(
        toolset_cls, json={"cluster_name": "prod", "status": "green"}, status=200
    )
    assert ok is True
    assert message == "Connected to Elasticsearch cluster 'prod' (status: green)"


@pytest.mark.parametrize("toolset_cls", BOTH_TOOLSETS)
def test_401_fails(toolset_cls):
    ok, message = _check(
        toolset_cls, json=_security_exception("unable to authenticate"), status=401
    )
    assert ok is False
    assert "authentication failed" in message


@BOTH_REASONS
def test_missing_monitor_privilege_does_not_disable_data_toolset(reason):
    ok, message = _check(
        ElasticsearchDataToolset, json=_security_exception(reason), status=403
    )
    assert ok is True
    assert "'monitor'" in message
    assert "index-level access" in message
    assert reason in message


@BOTH_REASONS
def test_missing_monitor_privilege_fails_cluster_toolset(reason):
    ok, message = _check(
        ElasticsearchClusterToolset, json=_security_exception(reason), status=403
    )
    assert ok is False
    assert "'monitor'" in message
    assert reason in message


@pytest.mark.parametrize(
    "toolset_cls,expected_ok",
    [(ElasticsearchDataToolset, True), (ElasticsearchClusterToolset, False)],
)
def test_expired_license_is_not_reported_as_certainly_missing_privilege(
    toolset_cls, expected_ok
):
    # Elasticsearch blocks _cluster/health, but not searches, when its license expires.
    reason = "current license is non-compliant for [security]"
    ok, message = _check(toolset_cls, json=_security_exception(reason), status=403)
    assert ok is expected_ok
    assert "probably" in message
    assert reason in message


@pytest.mark.parametrize("toolset_cls", BOTH_TOOLSETS)
@pytest.mark.parametrize(
    "response,expected",
    [
        ({"body": "<html>Blocked by proxy</html>"}, "Blocked by proxy"),
        ({"json": {"Message": "User: anonymous is not authorized"}}, "User: anonymous"),
        ({"json": {"error": "forbidden by gateway"}}, "forbidden by gateway"),
        ({"json": {"error": {"type": "cluster_block_exception"}}}, "cluster_block"),
        ({"json": ["denied"]}, "denied"),
        ({"body": ""}, "empty response body"),
    ],
    ids=["html", "aws", "error-string", "other-error-type", "list", "empty"],
)
def test_403_that_is_not_a_permission_error_fails(toolset_cls, response, expected):
    ok, message = _check(toolset_cls, status=403, **response)
    assert ok is False
    assert "403" in message
    assert expected in message
    assert "'monitor'" not in message


@pytest.mark.parametrize("toolset_cls", BOTH_TOOLSETS)
@pytest.mark.parametrize(
    "response",
    [{"body": "x" * 5000}, {"json": _security_exception("x" * 5000)}],
    ids=["html", "security-exception"],
)
def test_long_403_bodies_are_truncated(toolset_cls, response):
    ok, message = _check(toolset_cls, status=403, **response)
    # Only a security_exception may pass, and only for the data toolset.
    assert ok is ("json" in response and toolset_cls is ElasticsearchDataToolset)
    assert "x" * 500 in message
    assert "x" * 501 not in message


def test_multi_instance_data_toolset_keeps_instance_without_monitor_privilege():
    urls = {
        name: f"https://{name}.internal:9200" for name in ("full", "limited", "bad")
    }
    toolset = multi_instance(ElasticsearchDataToolset)
    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.GET,
            f"{urls['full']}/_cluster/health",
            json={"cluster_name": "c", "status": "green"},
        )
        rsps.add(
            responses.GET,
            f"{urls['limited']}/_cluster/health",
            json=_security_exception(ELASTICSEARCH_REASON),
            status=403,
        )
        rsps.add(responses.GET, f"{urls['bad']}/_cluster/health", status=401)
        rsps.add(
            responses.POST, f"{urls['limited']}/logs-app/_search", json={"hits": {}}
        )

        ok, _ = toolset.prerequisites_callable(
            {
                "instances": [
                    {"name": name, "api_url": url, "api_key": "k"}
                    for name, url in urls.items()
                ]
            }
        )
        search = next(t for t in toolset.tools if t.name == "elasticsearch_search")
        result = search.invoke(
            {INSTANCE_PARAM_NAME: "limited", "index": "logs-app"},
            create_mock_tool_invoke_context(),
        )

    assert ok is True
    assert set(toolset._children) == {"full", "limited"}
    assert set(toolset._offline_instances) == {"bad"}
    assert result.status is StructuredToolResultStatus.SUCCESS
