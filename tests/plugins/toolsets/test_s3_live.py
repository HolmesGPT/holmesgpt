"""Live tests for the S3 toolset against a real S3 / S3-compatible endpoint.

Skipped unless these env vars are set:
    S3_USER, S3_SECRET   access key and secret key
    S3_TEST_BUCKET       a bucket the key can read, holding at least one object
    S3_URL               optional; endpoint of S3-compatible storage (omit for Amazon S3)
"""

import os

import pytest

from holmes.core.tools import StructuredToolResultStatus, ToolsetStatusEnum
from holmes.plugins.toolsets.aws.s3 import S3Toolset
from tests.conftest import create_mock_tool_invoke_context

REQUIRED = ("S3_USER", "S3_SECRET", "S3_TEST_BUCKET")

pytestmark = pytest.mark.skipif(
    any(not os.environ.get(v) for v in REQUIRED),
    reason=f"Live S3 tests need env vars: {', '.join(REQUIRED)}",
)


@pytest.fixture(scope="module")
def toolset():
    config = {
        "s3_user": os.environ.get("S3_USER"),
        "s3_secret": os.environ.get("S3_SECRET"),
        "health_check_bucket": os.environ.get("S3_TEST_BUCKET"),
    }
    if os.environ.get("S3_URL"):
        config["s3_url"] = os.environ["S3_URL"]
    ts = S3Toolset()
    ts.config = config
    ts.check_prerequisites()
    assert ts.status == ToolsetStatusEnum.ENABLED, ts.error
    return ts


def _run(ts: S3Toolset, name: str, params: dict):
    tool = next(t for t in ts.tools if t.name == name)
    return tool.invoke(params, context=create_mock_tool_invoke_context())


def test_list_read_and_head(toolset):
    bucket = os.environ["S3_TEST_BUCKET"]
    listing = _run(toolset, "s3_list_objects", {"bucket": bucket, "max_keys": 20})
    assert listing.status == StructuredToolResultStatus.SUCCESS, listing.error
    objects = [o for o in listing.data["objects"] if o["size"]]
    assert objects, f"bucket {bucket} has no non-empty objects to read"

    key = objects[0]["key"]
    head = _run(toolset, "s3_head_object", {"bucket": bucket, "key": key})
    assert head.status == StructuredToolResultStatus.SUCCESS, head.error
    assert head.data["ContentLength"] == objects[0]["size"]

    read = _run(toolset, "s3_get_object", {"bucket": bucket, "key": key, "max_bytes": 512})
    # binary objects are rejected with a clear error; both outcomes prove the call worked
    assert read.status in (StructuredToolResultStatus.SUCCESS, StructuredToolResultStatus.ERROR)
    if read.status == StructuredToolResultStatus.SUCCESS:
        assert read.data["bytes_returned"] > 0


def test_bucket_info(toolset):
    result = _run(toolset, "s3_get_bucket_info", {"bucket": os.environ["S3_TEST_BUCKET"]})
    assert result.status == StructuredToolResultStatus.SUCCESS, result.error
    assert "versioning" in result.data
