from typing import Dict, List, Optional, Union

import backoff
import requests  # type: ignore
from requests.auth import HTTPBasicAuth

from holmes.plugins.toolsets.grafana.common import build_headers


def parse_loki_response(results: List[Dict]) -> List[Dict]:
    """
    Parse Loki response into a more usable format

    Args:
        results: Raw results from Loki query

    Returns:
        List of formatted log entries
    """
    parsed_logs = []
    for result in results:
        labels = result.get("stream")
        if labels is None:
            labels = result.get("metric")
        if labels is None:
            labels = {}
        values = result.get("values")
        if values is None and "value" in result:
            values = [result["value"]]
        for value in values or []:
            timestamp, log_line = value
            parsed_logs.append(
                {"timestamp": timestamp, "log": log_line, "labels": labels}
            )
    return parsed_logs


def execute_loki_query(
    base_url: str,
    api_key: Optional[str],
    headers: Optional[Dict[str, str]],
    query: str,
    start: Union[int, str],
    end: Union[int, str],
    limit: int,
    verify_ssl: bool = True,
    timeout: Optional[int] = None,
    max_retries: Optional[int] = None,
    auth: Optional[HTTPBasicAuth] = None,
) -> List[Dict]:
    params = {"query": query, "limit": limit, "start": start, "end": end}
    effective_timeout = timeout if timeout is not None else 30
    effective_max_retries = max_retries if max_retries is not None else 3

    @backoff.on_exception(
        backoff.expo,
        requests.exceptions.RequestException,
        max_tries=effective_max_retries,
        giveup=lambda e: isinstance(e, requests.exceptions.HTTPError)
        and getattr(e, "response", None) is not None
        and e.response.status_code < 500,
    )
    def _make_request():
        url = f"{base_url}/loki/api/v1/query_range"
        response = requests.get(
            url,
            headers=build_headers(api_key=api_key, additional_headers=headers),
            auth=auth,
            params=params,  # type: ignore
            verify=verify_ssl,
            timeout=effective_timeout,
        )
        response.raise_for_status()
        return response

    try:
        response = _make_request()
    except requests.exceptions.RequestException as e:
        raise Exception(f"Failed to query Loki logs: {str(e)}")

    try:
        result = response.json()
        if "data" in result and "result" in result["data"]:
            return parse_loki_response(result["data"]["result"])
        return []
    except Exception as e:
        raw = response.text
        raise Exception(
            f"Failed to process Loki response: {e}\n"
            f"--- raw response ({len(raw)} chars, content-type={response.headers.get('Content-Type', 'unknown')}) ---\n"
            f"{raw}\n"
            f"--- end raw response ---"
        )
