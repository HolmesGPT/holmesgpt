import responses

from holmes.plugins.toolsets.grafana.loki_api import (
    execute_loki_query,
    parse_loki_response,
)


def test_parse_loki_response_preserves_stream_and_metric_labels():
    stream_results = [
        {
            "stream": {"job": "demo", "pod": "api-1"},
            "values": [["1700000000000000000", "error line"]],
        }
    ]
    assert parse_loki_response(stream_results) == [
        {
            "timestamp": "1700000000000000000",
            "log": "error line",
            "labels": {"job": "demo", "pod": "api-1"},
        }
    ]

    metric_results = [
        {
            "metric": {"pod": "api-1"},
            "values": [[1700000000, "5"]],
        },
        {
            "metric": {"pod": "api-2"},
            "values": [[1700000000, "2"]],
        },
    ]
    assert parse_loki_response(metric_results) == [
        {"timestamp": 1700000000, "log": "5", "labels": {"pod": "api-1"}},
        {"timestamp": 1700000000, "log": "2", "labels": {"pod": "api-2"}},
    ]

    vector_results = [
        {
            "metric": {"service_name": "checkout"},
            "value": [1700000000, "12"],
        }
    ]
    assert parse_loki_response(vector_results) == [
        {"timestamp": 1700000000, "log": "12", "labels": {"service_name": "checkout"}},
    ]


def test_execute_loki_query_preserves_metric_series_labels():
    base_url = "http://loki.example.com"
    payload = {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {"metric": {"pod": "api-1"}, "values": [[1700000000, "5"]]},
                {"metric": {"pod": "api-2"}, "values": [[1700000000, "2"]]},
            ],
        },
    }

    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.GET,
            f"{base_url}/loki/api/v1/query_range",
            json=payload,
            status=200,
        )
        entries = execute_loki_query(
            base_url=base_url,
            api_key=None,
            headers=None,
            query='sum by (pod) (count_over_time({job="demo"}[10m]))',
            start=0,
            end=600,
            limit=100,
        )

    assert entries == [
        {"timestamp": 1700000000, "log": "5", "labels": {"pod": "api-1"}},
        {"timestamp": 1700000000, "log": "2", "labels": {"pod": "api-2"}},
    ]
