import pytest

from holmes.core.openai_formatting import type_to_open_ai_schema
from holmes.core.tools import StructuredToolResultStatus
from holmes.plugins.toolsets.elasticsearch.elasticsearch import (
    ElasticsearchConfig,
    ElasticsearchDataToolset,
    ElasticsearchSearch,
)
from tests.conftest import create_mock_tool_invoke_context


@pytest.mark.parametrize("strict_mode", [False, True])
def test_search_source_schema_supports_each_filter_format(strict_mode):
    search = ElasticsearchSearch(ElasticsearchDataToolset())
    schema = type_to_open_ai_schema(search.parameters["source"], strict_mode)

    branches = {branch["type"]: branch for branch in schema.get("anyOf", [])}
    assert set(branches) == {"array", "string", "object", "boolean", "null"}
    assert branches["array"]["items"] == {"type": "string"}
    assert set(branches["object"]["properties"]) == {"includes", "excludes"}


@pytest.mark.parametrize(
    "source",
    [
        ["@timestamp", "message"],
        "message",
        {"includes": ["message"], "excludes": ["message.raw"]},
        False,
        None,
    ],
)
def test_search_forwards_source_filter(source, monkeypatch):
    toolset = ElasticsearchDataToolset()
    toolset.config = ElasticsearchConfig(api_url="https://elasticsearch.example")
    search = ElasticsearchSearch(toolset)
    requests = []

    def record_request(self, **kwargs):
        requests.append(kwargs)
        return {"hits": {"hits": []}}

    monkeypatch.setattr(type(toolset), "_make_request", record_request)
    result = search.invoke(
        {"index": "logs", "source": source}, create_mock_tool_invoke_context()
    )

    assert result.status is StructuredToolResultStatus.SUCCESS
    assert len(requests) == 1
    assert requests[0]["method"] == "POST"
    assert requests[0]["endpoint"] == "logs/_search"
    if source is None:
        assert "_source" not in requests[0]["body"]
    else:
        assert requests[0]["body"]["_source"] == source
