"""Integration tests for the native S3 toolset, using botocore's Stubber.

Stubber validates every request against the real S3 API model, so parameter
names/shapes sent by the tools are checked without network access.
"""

import gzip
import io
from datetime import datetime, timezone
from unittest.mock import patch

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber

from holmes.core.tools import StructuredToolResultStatus, ToolsetStatusEnum
from holmes.plugins.toolsets.aws.s3 import (
    GetBucketInfo,
    GzipInputLimitExceeded,
    S3Config,
    S3Toolset,
    assume_role_credentials,
    gunzip_bounded,
)
from holmes.plugins.toolsets.consts import TOOLSET_CONFIG_MISSING_ERROR
from holmes.plugins.toolsets.multi_instance import _alias_map, _parse_instances
from tests.conftest import create_mock_tool_invoke_context

TS = datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc)


def _client():
    return boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )


def _body(data: bytes) -> StreamingBody:
    return StreamingBody(io.BytesIO(data), len(data))


@pytest.fixture
def stubbed():
    """Yield (toolset, stubber) with a validated config and a stubbed client."""
    toolset = S3Toolset()
    client = _client()
    toolset._s3_config = S3Config(region="us-east-1", max_object_bytes=1024)
    toolset._client = client
    with Stubber(client) as stubber:
        yield toolset, stubber
        stubber.assert_no_pending_responses()


def _run(toolset: S3Toolset, tool_name: str, params: dict):
    tool = next(t for t in toolset.tools if t.name == tool_name)
    assert tool is not None
    return tool.invoke(params, context=create_mock_tool_invoke_context())


class TestS3Config:
    def test_empty_config_uses_default_chain(self):
        cfg = S3Config()
        assert cfg.s3_user is None
        assert cfg.default_max_keys == 100

    def test_s3_browser_style_config(self):
        cfg = S3Config(s3_url="https://minio.local:9000", s3_user="user", s3_secret="pass")
        assert cfg.s3_user == "user"
        assert cfg.region == "us-east-1"
        assert cfg.path_style is True

    def test_aws_names_are_aliases(self):
        cfg = S3Config(
            endpoint_url="https://minio.local:9000",
            aws_access_key_id="AKIA",
            aws_secret_access_key="secret",
        )
        assert (cfg.s3_url, cfg.s3_user, cfg.s3_secret) == (
            "https://minio.local:9000",
            "AKIA",
            "secret",
        )

    def test_amazon_s3_defaults_to_virtual_host_style(self):
        assert S3Config().path_style is False
        assert S3Config(s3_url="https://x", force_path_style=False).path_style is False

    def test_build_client_uses_endpoint_and_path_style(self):
        client = S3Toolset._build_client(
            S3Config(s3_url="https://minio.local:9000", s3_user="u", s3_secret="p")
        )
        assert client.meta.endpoint_url == "https://minio.local:9000"
        assert client.meta.config.s3["addressing_style"] == "path"
        assert client.meta.region_name == "us-east-1"

    def test_keys_must_be_paired(self):
        with pytest.raises(ValueError, match="must be set together"):
            S3Config(s3_user="AKIA")

    def test_keys_and_profile_conflict(self):
        with pytest.raises(ValueError, match="not both"):
            S3Config(aws_access_key_id="a", aws_secret_access_key="b", profile_name="p")

    def test_plain_http_needs_opt_in(self):
        with pytest.raises(ValueError, match="allow_http"):
            S3Config(s3_url="http://minio.local:9000")
        cfg = S3Config(s3_url="http://minio.local:9000", allow_http=True)
        assert cfg.s3_url == "http://minio.local:9000"

    def test_empty_allowed_buckets_is_rejected(self):
        with pytest.raises(ValueError, match="allowed_buckets is empty"):
            S3Config(allowed_buckets=[])

    def test_empty_allowed_buckets_fails_startup(self):
        toolset = S3Toolset()
        ok, msg = toolset.prerequisites_callable({"allowed_buckets": []})
        assert ok is False
        assert "allowed_buckets is empty" in msg

    def test_verification_keeps_configured_ca_bundle(self, monkeypatch, tmp_path):
        bundle = tmp_path / "ca.pem"
        bundle.write_text("")
        monkeypatch.setenv("AWS_CA_BUNDLE", str(bundle))
        keys = {"s3_user": "u", "s3_secret": "p"}  # no credential-chain lookups
        client = S3Toolset._build_client(S3Config(s3_url="https://minio.local:9000", **keys))
        assert client._endpoint.http_session._verify == str(bundle)
        client = S3Toolset._build_client(
            S3Config(s3_url="https://minio.local:9000", verify_ssl=False, **keys)
        )
        assert client._endpoint.http_session._verify is False

    def test_plain_http_endpoint_from_environment_needs_opt_in(self, monkeypatch):
        monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://minio.local:9000")
        keys = {"s3_user": "u", "s3_secret": "p"}
        with patch.object(S3Toolset, "_perform_health_check") as health:
            ok, msg = S3Toolset().prerequisites_callable(keys)
            assert ok is False
            assert "http://minio.local:9000" in msg and "allow_http" in msg
            health.assert_not_called()

            health.return_value = (True, "ok")
            assert S3Toolset().prerequisites_callable({**keys, "allow_http": True}) == (True, "ok")

    def test_limits_are_bounded(self):
        with pytest.raises(ValueError):
            S3Config(default_max_keys=5000)


class TestPrerequisites:
    def _check(self, config, stub_setup):
        toolset = S3Toolset()
        client = _client()
        stubber = Stubber(client)
        stub_setup(stubber)
        stubber.activate()
        toolset.config = config
        with patch.object(S3Toolset, "_build_client", return_value=client):
            toolset.check_prerequisites()
        return toolset

    def test_list_buckets_health_check(self):
        toolset = self._check(
            {"region": "us-east-1"},
            lambda s: s.add_response("list_buckets", {"Buckets": []}, {"MaxBuckets": 1}),
        )
        assert toolset.status == ToolsetStatusEnum.ENABLED

    def test_health_check_bucket_uses_head_bucket(self):
        toolset = self._check(
            {"health_check_bucket": "logs"},
            lambda s: s.add_response("head_bucket", {}, {"Bucket": "logs"}),
        )
        assert toolset.status == ToolsetStatusEnum.ENABLED

    def test_health_check_access_denied(self):
        toolset = self._check(
            {},
            lambda s: s.add_client_error(
                "list_buckets", "AccessDenied", "Access Denied", 403
            ),
        )
        assert toolset.status == ToolsetStatusEnum.FAILED
        assert "AccessDenied (HTTP 403)" in toolset.error
        assert "ListBuckets" in toolset.error

    def test_invalid_config(self):
        toolset = S3Toolset()
        toolset.config = {"aws_access_key_id": "only-id"}
        toolset.check_prerequisites()
        assert toolset.status == ToolsetStatusEnum.FAILED
        assert "must be set together" in toolset.error

    def test_invalid_config_error_does_not_leak_secret(self):
        toolset = S3Toolset()
        ok, msg = toolset.prerequisites_callable({"s3_secret": "TOP-SECRET-VALUE"})
        assert not ok
        assert "must be set together" in msg
        assert "TOP-SECRET-VALUE" not in msg

    def test_instructions_name_allowed_buckets_after_config(self):
        toolset = S3Toolset()
        client = _client()
        with Stubber(client) as stubber, patch.object(S3Toolset, "_build_client", return_value=client):
            stubber.add_response("head_bucket", {}, {"Bucket": "app-logs"})
            ok, _ = toolset.prerequisites_callable({"allowed_buckets": ["app-logs", "backups"]})
        assert ok
        assert "app-logs, backups" in toolset.llm_instructions


class TestTools:
    def test_missing_config(self):
        toolset = S3Toolset()
        result = _run(toolset, "s3_list_buckets", {})
        assert result.status == StructuredToolResultStatus.ERROR
        assert result.error == TOOLSET_CONFIG_MISSING_ERROR

    def test_list_buckets(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "list_buckets",
            {"Buckets": [{"Name": "app-logs", "CreationDate": TS}], "ContinuationToken": "tok"},
            {"MaxBuckets": 100, "Prefix": "app"},
        )
        result = _run(toolset, "s3_list_buckets", {"prefix": "app"})
        assert result.status == StructuredToolResultStatus.SUCCESS
        assert result.data["buckets"][0]["Name"] == "app-logs"
        assert result.data["buckets"][0]["CreationDate"] == TS.isoformat()
        assert result.data["next_continuation_token"] == "tok"

    def test_list_buckets_bounds_a_backend_that_ignores_max_buckets(self, stubbed):
        toolset, stubber = stubbed
        every = {"Buckets": [{"Name": n} for n in ("a", "b", "c")]}
        stubber.add_response("list_buckets", every, {"MaxBuckets": 2})
        stubber.add_response("list_buckets", every, {"MaxBuckets": 2})

        first = _run(toolset, "s3_list_buckets", {"max_buckets": 2})
        assert [b["Name"] for b in first.data["buckets"]] == ["a", "b"]
        assert first.data["truncated"] is True
        assert "3 buckets" in first.data["note"]

        token = first.data["next_continuation_token"]
        second = _run(toolset, "s3_list_buckets", {"max_buckets": 2, "continuation_token": token})
        assert [b["Name"] for b in second.data["buckets"]] == ["c"]
        assert "next_continuation_token" not in second.data

    def test_list_buckets_uses_allowlist(self, stubbed):
        toolset, _ = stubbed
        toolset._s3_config = S3Config(allowed_buckets=["a-logs", "b-data"])
        result = _run(toolset, "s3_list_buckets", {"prefix": "a"})
        assert result.data["buckets"] == [{"Name": "a-logs"}]

    def test_list_buckets_allowlist_is_paged(self, stubbed):
        toolset, _ = stubbed
        toolset._s3_config = S3Config(allowed_buckets=["a", "b", "c"])
        first = _run(toolset, "s3_list_buckets", {"max_buckets": 2})
        assert first.data["buckets"] == [{"Name": "a"}, {"Name": "b"}]
        token = first.data["next_continuation_token"]
        second = _run(toolset, "s3_list_buckets", {"max_buckets": 2, "continuation_token": token})
        assert second.data["buckets"] == [{"Name": "c"}]
        assert "next_continuation_token" not in second.data

    def test_bucket_not_allowed(self, stubbed):
        toolset, _ = stubbed
        toolset._s3_config = S3Config(allowed_buckets=["a-logs"])
        result = _run(toolset, "s3_list_objects", {"bucket": "secret"})
        assert result.status == StructuredToolResultStatus.ERROR
        assert "not in the toolset's allowed_buckets" in result.error

    def test_list_objects_with_delimiter(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "list_objects_v2",
            {
                "Contents": [
                    {"Key": "logs/app.log", "Size": 42, "LastModified": TS, "StorageClass": "STANDARD"}
                ],
                "CommonPrefixes": [{"Prefix": "logs/2025/"}],
                "IsTruncated": True,
                "NextContinuationToken": "next",
            },
            {"Bucket": "b", "MaxKeys": 10, "Prefix": "logs/", "Delimiter": "/"},
        )
        result = _run(
            toolset,
            "s3_list_objects",
            {"bucket": "b", "prefix": "logs/", "delimiter": "/", "max_keys": 10},
        )
        assert result.status == StructuredToolResultStatus.SUCCESS
        assert result.data["objects"][0] == {
            "key": "logs/app.log",
            "size": 42,
            "last_modified": TS.isoformat(),
            "storage_class": "STANDARD",
        }
        assert result.data["common_prefixes"] == ["logs/2025/"]
        assert result.data["next_continuation_token"] == "next"

    def test_list_objects_caps_max_keys(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "list_objects_v2", {"KeyCount": 0}, {"Bucket": "b", "MaxKeys": 1000}
        )
        result = _run(toolset, "s3_list_objects", {"bucket": "b", "max_keys": 99999})
        assert result.status == StructuredToolResultStatus.NO_DATA
        assert "'Bucket': 'b'" in result.data

    def test_list_objects_no_such_bucket(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_client_error(
            "list_objects_v2", "NoSuchBucket", "The specified bucket does not exist", 404
        )
        result = _run(toolset, "s3_list_objects", {"bucket": "nope"})
        assert result.status == StructuredToolResultStatus.ERROR
        assert "NoSuchBucket (HTTP 404)" in result.error
        assert "list_objects_v2(Bucket='nope'" in result.error

    def test_head_object(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "head_object",
            {"ContentLength": 10, "ContentType": "text/plain", "LastModified": TS, "ETag": '"abc"'},
            {"Bucket": "b", "Key": "k.txt"},
        )
        result = _run(toolset, "s3_head_object", {"bucket": "b", "key": "k.txt"})
        assert result.status == StructuredToolResultStatus.SUCCESS
        assert result.data["ContentLength"] == 10
        assert result.data["LastModified"] == TS.isoformat()
        assert "ResponseMetadata" not in result.data

    def test_get_object_whole(self, stubbed):
        toolset, stubber = stubbed
        content = b"line1\nline2\n"
        stubber.add_response(
            "get_object",
            {
                "Body": _body(content),
                "ContentType": "text/plain",
                "ContentRange": f"bytes 0-{len(content) - 1}/{len(content)}",
            },
            {"Bucket": "b", "Key": "app.log", "Range": "bytes=0-1023"},
        )
        result = _run(toolset, "s3_get_object", {"bucket": "b", "key": "app.log"})
        assert result.status == StructuredToolResultStatus.SUCCESS
        assert result.data["content"] == "line1\nline2\n"
        assert result.data["truncated"] is False
        assert "next_offset_bytes" not in result.data

    def test_get_object_paging(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "get_object",
            {"Body": _body(b"abcd"), "ContentRange": "bytes 10-13/100"},
            {"Bucket": "b", "Key": "big.log", "Range": "bytes=10-13"},
        )
        result = _run(
            toolset,
            "s3_get_object",
            {"bucket": "b", "key": "big.log", "offset_bytes": 10, "max_bytes": 4},
        )
        assert result.data["content"] == "abcd"
        assert result.data["truncated"] is True
        assert result.data["total_size_bytes"] == 100
        assert result.data["next_offset_bytes"] == 14

    def test_get_object_tail(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "get_object",
            {"Body": _body(b"tail"), "ContentRange": "bytes 96-99/100"},
            {"Bucket": "b", "Key": "big.log", "Range": "bytes=-4"},
        )
        result = _run(
            toolset,
            "s3_get_object",
            {"bucket": "b", "key": "big.log", "from_end": True, "max_bytes": 4},
        )
        assert result.data["content"] == "tail"
        assert result.data["range_start"] == 96
        assert "next_offset_bytes" not in result.data

    def test_get_object_max_bytes_capped_by_config(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "get_object",
            {"Body": _body(b"x"), "ContentRange": "bytes 0-0/1"},
            {"Bucket": "b", "Key": "k", "Range": "bytes=0-1023"},
        )
        _run(toolset, "s3_get_object", {"bucket": "b", "key": "k", "max_bytes": 10**9})

    def test_get_object_gzip(self, stubbed):
        toolset, stubber = stubbed
        packed = gzip.compress(b"hello from gzip")
        stubber.add_response(
            "get_object",
            {"Body": _body(packed), "ContentLength": len(packed)},
            {"Bucket": "b", "Key": "a.log.gz"},  # no Range: the stream is decoded from its start
        )
        result = _run(toolset, "s3_get_object", {"bucket": "b", "key": "a.log.gz"})
        assert result.status == StructuredToolResultStatus.SUCCESS
        assert result.data["content"] == "hello from gzip"
        assert result.data["truncated"] is False
        assert result.data["compressed_size_bytes"] == len(packed)
        assert "next_offset_bytes" not in result.data

    def test_get_object_gzip_output_is_bounded_and_marked_truncated(self, stubbed):
        toolset, stubber = stubbed
        packed = gzip.compress(b"a" * 100_000)  # ~100 bytes expanding to 100 KB
        stubber.add_response(
            "get_object",
            {"Body": _body(packed), "ContentLength": len(packed)},
            {"Bucket": "b", "Key": "big.log.gz"},
        )
        result = _run(toolset, "s3_get_object", {"bucket": "b", "key": "big.log.gz"})
        assert result.data["bytes_returned"] == 1024  # max_object_bytes of the fixture
        assert result.data["truncated"] is True
        assert "next_offset_bytes" not in result.data

    @pytest.mark.parametrize("params", [{"offset_bytes": 10}, {"from_end": True}])
    def test_get_object_gzip_partial_read_rejected(self, stubbed, params):
        toolset, _ = stubbed  # no S3 call is made
        result = _run(toolset, "s3_get_object", {"bucket": "b", "key": "a.log.gz", **params})
        assert result.status == StructuredToolResultStatus.ERROR
        assert "gzip-compressed" in result.error

    def test_get_object_gzip_detected_by_content_encoding(self, stubbed):
        toolset, stubber = stubbed
        packed = gzip.compress(b"compressed without suffix")
        stubber.add_response(
            "get_object",
            {"Body": _body(packed), "ContentEncoding": "gzip", "ContentRange": f"bytes 0-{len(packed) - 1}/{len(packed)}"},
            {"Bucket": "b", "Key": "events.json", "Range": "bytes=0-1023"},
        )
        stubber.add_response(
            "get_object",
            {"Body": _body(packed), "ContentEncoding": "gzip", "ContentLength": len(packed)},
            {"Bucket": "b", "Key": "events.json"},
        )
        result = _run(toolset, "s3_get_object", {"bucket": "b", "key": "events.json"})
        assert result.data["content"] == "compressed without suffix"

    def test_get_object_gzip_detected_by_content_encoding_mid_range_rejected(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "get_object",
            {"Body": _body(b"\x93\x12\x88\x01"), "ContentEncoding": "gzip", "ContentRange": "bytes 10-13/40"},
            {"Bucket": "b", "Key": "events.json", "Range": "bytes=10-13"},
        )
        result = _run(
            toolset, "s3_get_object", {"bucket": "b", "key": "events.json", "offset_bytes": 10, "max_bytes": 4}
        )
        assert result.status == StructuredToolResultStatus.ERROR
        assert "gzip-compressed" in result.error

    def test_get_object_utf8_boundary_is_not_split(self, stubbed):
        toolset, stubber = stubbed
        text = "A€B".encode()  # 41 e2 82 ac 42
        stubber.add_response(
            "get_object",
            {"Body": _body(text[:2]), "ContentRange": "bytes 0-1/5"},
            {"Bucket": "b", "Key": "u.txt", "Range": "bytes=0-1"},
        )
        first = _run(toolset, "s3_get_object", {"bucket": "b", "key": "u.txt", "max_bytes": 2})
        assert first.data["content"] == "A"
        assert first.data["next_offset_bytes"] == 1

        stubber.add_response(
            "get_object",
            {"Body": _body(text[1:5]), "ContentRange": "bytes 1-4/5"},
            {"Bucket": "b", "Key": "u.txt", "Range": "bytes=1-4"},
        )
        second = _run(
            toolset, "s3_get_object", {"bucket": "b", "key": "u.txt", "offset_bytes": 1, "max_bytes": 4}
        )
        assert second.data["content"] == "€B"
        assert "next_offset_bytes" not in second.data

    def test_get_object_tail_skips_partial_leading_character(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "get_object",
            {"Body": _body("€B".encode()[1:]), "ContentRange": "bytes 2-4/5"},
            {"Bucket": "b", "Key": "u.txt", "Range": "bytes=-3"},
        )
        result = _run(toolset, "s3_get_object", {"bucket": "b", "key": "u.txt", "from_end": True, "max_bytes": 3})
        assert result.data["content"] == "B"
        assert result.data["range_start"] == 4

    def test_get_object_max_bytes_too_small_for_character(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "get_object",
            {"Body": _body("€".encode()[:1]), "ContentRange": "bytes 0-0/3"},
            {"Bucket": "b", "Key": "u.txt", "Range": "bytes=0-0"},
        )
        result = _run(toolset, "s3_get_object", {"bucket": "b", "key": "u.txt", "max_bytes": 1})
        assert result.status == StructuredToolResultStatus.ERROR
        assert "too small" in result.error

    def test_get_object_binary_rejected(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "get_object",
            {"Body": _body(b"\x89PNG\x00\x00"), "ContentType": "image/png", "ContentRange": "bytes 0-5/6"},
            {"Bucket": "b", "Key": "i.png", "Range": "bytes=0-1023"},
        )
        result = _run(toolset, "s3_get_object", {"bucket": "b", "key": "i.png"})
        assert result.status == StructuredToolResultStatus.ERROR
        assert "binary" in result.error

    def test_get_object_invalid_range(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_client_error(
            "get_object", "InvalidRange", "The requested range is not satisfiable", 416
        )
        result = _run(
            toolset, "s3_get_object", {"bucket": "b", "key": "k", "offset_bytes": 500}
        )
        assert result.status == StructuredToolResultStatus.NO_DATA

    def test_access_denied_on_key_named_invalid_range_is_an_error(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_client_error("get_object", "AccessDenied", "Access Denied", 403)
        result = _run(toolset, "s3_get_object", {"bucket": "b", "key": "InvalidRange.log"})
        assert result.status == StructuredToolResultStatus.ERROR
        assert "AccessDenied (HTTP 403)" in result.error

    def test_get_object_no_such_key(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_client_error("get_object", "NoSuchKey", "The specified key does not exist.", 404)
        result = _run(toolset, "s3_get_object", {"bucket": "b", "key": "missing"})
        assert result.status == StructuredToolResultStatus.ERROR
        assert "NoSuchKey (HTTP 404)" in result.error
        assert "Key='missing'" in result.error

    def test_get_bucket_info(self, stubbed):
        toolset, stubber = stubbed
        b = {"Bucket": "b"}
        stubber.add_response("head_bucket", {}, b)
        stubber.add_response("get_bucket_location", {"LocationConstraint": "eu-west-1"}, b)
        stubber.add_response("get_bucket_versioning", {"Status": "Enabled"}, b)
        stubber.add_client_error(
            "get_bucket_encryption", "ServerSideEncryptionConfigurationNotFoundError", "none", 404
        )
        stubber.add_response(
            "get_public_access_block",
            {"PublicAccessBlockConfiguration": {"BlockPublicAcls": True}},
            b,
        )
        stubber.add_response("get_bucket_policy_status", {"PolicyStatus": {"IsPublic": False}}, b)
        stubber.add_response(
            "get_bucket_policy", {"Policy": '{"Version": "2012-10-17", "Statement": []}'}, b
        )
        stubber.add_client_error("get_bucket_lifecycle_configuration", "AccessDenied", "denied", 403)
        stubber.add_response("get_bucket_logging", {}, b)
        stubber.add_client_error(
            "get_bucket_replication", "ReplicationConfigurationNotFoundError", "none", 404
        )
        stubber.add_response("get_bucket_notification_configuration", {}, b)
        stubber.add_client_error(
            "get_bucket_ownership_controls", "OwnershipControlsNotFoundError", "none", 404
        )
        stubber.add_response("get_bucket_tagging", {"TagSet": [{"Key": "team", "Value": "sre"}]}, b)

        result = _run(toolset, "s3_get_bucket_info", {"bucket": "b"})
        assert result.status == StructuredToolResultStatus.SUCCESS
        d = result.data
        assert d["region"] == "eu-west-1"
        assert d["versioning"] == {"Status": "Enabled"}
        assert d["encryption"] == "not configured"
        assert d["policy"] == {"Version": "2012-10-17", "Statement": []}
        assert "AccessDenied (HTTP 403)" in d["lifecycle_rules"]["error"]
        assert d["logging"] == "not configured"
        assert d["tags"] == [{"Key": "team", "Value": "sre"}]

    def test_get_bucket_info_probes_continue_when_head_bucket_is_denied(self, stubbed):
        toolset, stubber = stubbed
        b = {"Bucket": "b"}
        stubber.add_client_error("head_bucket", "403", "Forbidden", 403, expected_params=b)
        stubber.add_response("get_bucket_location", {"LocationConstraint": "eu-west-1"}, b)
        stubber.add_response("get_bucket_versioning", {"Status": "Enabled"}, b)
        for method in (
            "get_bucket_encryption",
            "get_public_access_block",
            "get_bucket_policy_status",
            "get_bucket_policy",
            "get_bucket_lifecycle_configuration",
            "get_bucket_logging",
            "get_bucket_replication",
            "get_bucket_notification_configuration",
            "get_bucket_ownership_controls",
            "get_bucket_tagging",
        ):
            stubber.add_client_error(method, "AccessDenied", "denied", 403)

        result = _run(toolset, "s3_get_bucket_info", {"bucket": "b"})
        assert result.status == StructuredToolResultStatus.SUCCESS
        assert result.data["versioning"] == {"Status": "Enabled"}
        assert "403" in result.data["head_bucket"]["error"]
        assert "AccessDenied" in result.data["tags"]["error"]

    def test_get_bucket_info_denied_everywhere_is_an_error(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_client_error("head_bucket", "403", "Forbidden", 403)
        for _, method, _ in GetBucketInfo._PROBES:
            stubber.add_client_error(method, "AccessDenied", "denied", 403)
        result = _run(toolset, "s3_get_bucket_info", {"bucket": "b"})
        assert result.status == StructuredToolResultStatus.ERROR
        assert "head_bucket(Bucket='b')" in result.error

    def test_get_bucket_info_missing_bucket(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_client_error("head_bucket", "404", "Not Found", 404)
        result = _run(toolset, "s3_get_bucket_info", {"bucket": "nope"})
        assert result.status == StructuredToolResultStatus.ERROR
        assert "head_bucket(Bucket='nope')" in result.error

    def test_list_object_versions(self, stubbed):
        toolset, stubber = stubbed
        stubber.add_response(
            "list_object_versions",
            {
                "Versions": [
                    {"Key": "cfg.yaml", "VersionId": "v1", "IsLatest": False, "LastModified": TS, "Size": 5}
                ],
                "DeleteMarkers": [
                    {
                        "Key": "cfg.yaml",
                        "VersionId": "v2",
                        "IsLatest": True,
                        "LastModified": datetime(2025, 6, 2, tzinfo=timezone.utc),
                    }
                ],
                "IsTruncated": False,
            },
            {"Bucket": "b", "MaxKeys": 100, "Prefix": "cfg.yaml"},
        )
        result = _run(toolset, "s3_list_object_versions", {"bucket": "b", "prefix": "cfg.yaml"})
        assert result.status == StructuredToolResultStatus.SUCCESS
        versions = result.data["versions"]
        assert [v["version_id"] for v in versions] == ["v1", "v2"]
        assert versions[1]["delete_marker"] is True
        assert "size" not in versions[1]

    def test_one_liners(self):
        toolset = S3Toolset()
        tool = next(t for t in toolset.tools if t.name == "s3_get_object")
        assert "s3://b/k" in tool.get_parameterized_one_liner({"bucket": "b", "key": "k"})


class TestAssumeRole:
    def test_credentials_refresh_through_sts(self):
        sts = boto3.client(
            "sts", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y"
        )
        expected = {"RoleArn": "arn:aws:iam::123456789012:role/r", "RoleSessionName": "holmesgpt-s3", "ExternalId": "ext"}

        def creds(suffix, expires):
            return {
                "Credentials": {
                    "AccessKeyId": f"ASIA{suffix}",
                    "SecretAccessKey": "s" * 20,
                    "SessionToken": "t" * 20,
                    "Expiration": expires,
                }
            }

        with Stubber(sts) as stubber:
            # First token is already inside the refresh window, so the next
            # access must call STS again instead of reusing a stale snapshot.
            stubber.add_response("assume_role", creds("FIRSTFIRSTFIRST", datetime.now(timezone.utc)), expected)
            stubber.add_response("assume_role", creds("SECONDSECONDSEC", datetime(2999, 1, 1, tzinfo=timezone.utc)), expected)
            refreshable = assume_role_credentials(sts, expected["RoleArn"], "ext")
            assert refreshable.get_frozen_credentials().access_key == "ASIASECONDSECONDSEC"
            stubber.assert_no_pending_responses()


class TestMultiInstanceMerge:
    def _parse(self, config):
        return dict(_parse_instances(config, _alias_map([S3Config])))

    def test_instance_alias_overrides_global_canonical(self):
        merged = self._parse(
            {
                "s3_url": "https://global:9000",
                "instances": [{"name": "eu", "endpoint_url": "https://eu:9000"}],
            }
        )
        assert merged["eu"]["s3_url"] == "https://eu:9000"
        assert "endpoint_url" not in merged["eu"]
        assert S3Config(**merged["eu"]).s3_url == "https://eu:9000"

    def test_aliases_in_one_block_resolve_in_declared_order(self):
        # Same result as flat S3Config validation, whatever the key order.
        for block in (
            {"aws_access_key_id": "first", "access_key": "second"},
            {"access_key": "second", "aws_access_key_id": "first"},
        ):
            merged = self._parse({"s3_secret": "x", "instances": [{"name": "i", **block}]})
            assert merged["i"]["s3_user"] == "first"
            assert S3Config(s3_secret="x", **block).s3_user == "first"

    def test_instance_profile_drops_global_static_keys(self):
        merged = self._parse(
            {
                "aws_access_key_id": "AKIA",
                "aws_secret_access_key": "secret",
                "role_arn": "arn:aws:iam::123456789012:role/r",
                "instances": [{"name": "p", "profile_name": "ops"}, {"name": "k"}],
            }
        )
        cfg = S3Config(**merged["p"])  # would raise if the static keys leaked in
        assert cfg.profile_name == "ops" and cfg.s3_user is None
        assert cfg.role_arn == "arn:aws:iam::123456789012:role/r"  # role still layered
        assert S3Config(**merged["k"]).s3_user == "AKIA"


def test_gunzip_bounded_handles_multi_member_streams():
    packed = gzip.compress(b"one ") + gzip.compress(b"two")
    out, truncated, complete = gunzip_bounded(iter([packed[:7], packed[7:]]), 100)
    assert (out, truncated, complete) == (b"one two", False, True)


def test_gunzip_bounded_skips_zero_padding():
    padded = gzip.compress(b"one ") + b"\x00" * 8 + gzip.compress(b"two") + b"\x00" * 8
    # Split inside the padding so it spans chunks.
    chunks = [padded[: len(gzip.compress(b"one ")) + 3], padded[len(gzip.compress(b"one ")) + 3 :]]
    assert gunzip_bounded(iter(chunks), 100) == (b"one two", False, True)


def test_gunzip_bounded_limits_compressed_input():
    # A gzip header comment yields no text but must still be downloaded.
    with_comment = b"\x1f\x8b\x08\x10\x00\x00\x00\x00\x00\xff" + b"c" * 200_000 + b"\x00"
    stream = with_comment + gzip.compress(b"hello")[10:]
    chunks = [stream[i : i + 1024] for i in range(0, len(stream), 1024)]
    with pytest.raises(GzipInputLimitExceeded):
        gunzip_bounded(iter(chunks), 1024, max_input=8192)
    assert gunzip_bounded(iter(chunks), 1024) == (b"hello", False, True)
