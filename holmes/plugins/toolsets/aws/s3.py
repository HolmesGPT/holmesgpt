"""Native Amazon S3 toolset (direct boto3 calls, no AWS MCP server required).

Works with AWS S3 and S3-compatible stores (MinIO, Ceph RGW, Cloudflare R2, ...)
via ``s3_url``. All tools are read-only.
"""

import json
import os
import zlib
from abc import ABC
from datetime import datetime
from typing import Any, ClassVar, Dict, List, Optional, Tuple, Type

import boto3
from botocore.config import Config as BotoConfig
from botocore.credentials import RefreshableCredentials
from botocore.exceptions import BotoCoreError, ClientError
from botocore.session import get_session as get_botocore_session
from pydantic import (
    AliasChoices,
    Field,
    PrivateAttr,
    ValidationError,
    model_validator,
)

from holmes.core.tools import (
    CallablePrerequisite,
    StructuredToolResult,
    StructuredToolResultStatus,
    Tool,
    ToolInvokeContext,
    ToolParameter,
    Toolset,
    ToolsetTag,
)
from holmes.plugins.prompts import load_and_render_prompt
from holmes.plugins.toolsets.consts import TOOLSET_CONFIG_MISSING_ERROR
from holmes.plugins.toolsets.utils import toolset_name_for_one_liner
from holmes.utils.pydantic_utils import ToolsetConfig

# Hard ceilings so a misconfigured default or an LLM-supplied value can never
# pull unbounded data into the context window.
MAX_KEYS_CEILING = 1000
MAX_OBJECT_BYTES_CEILING = 1024 * 1024  # 1 MiB
GZIP_READ_CHUNK = 64 * 1024
# Compressed bytes a gzip read may consume: this many times the output limit,
# plus a fixed allowance for headers. Stops a stream whose headers, comments or
# empty members produce no text from being downloaded in full.
GZIP_INPUT_FACTOR = 4
GZIP_INPUT_ALLOWANCE = 64 * 1024
# Prefix of a continuation token for a page cut locally, when the backend
# ignored MaxBuckets and returned more buckets than asked for.
LOCAL_PAGE_TOKEN_PREFIX = "local-offset:"
INSTRUCTIONS_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "s3_instructions.jinja2")
)


class S3Config(ToolsetConfig):
    """Configuration for S3 access, the same three values an S3 browser asks for.

    Minimal configuration (on-prem / S3-compatible storage such as MinIO or Ceph):
    ```yaml
    s3_url: https://s3.internal.example:9000
    s3_user: <access key>
    s3_secret: <secret key>
    ```

    Amazon S3 needs no s3_url. When s3_user/s3_secret are omitted, boto3's
    default credential chain is used (IRSA, EKS Pod Identity, instance profile).
    The AWS names (endpoint_url, aws_access_key_id, aws_secret_access_key)
    are accepted as aliases.
    """

    s3_url: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("s3_url", "endpoint_url"),
        title="S3 URL",
        description="S3 endpoint URL. Leave empty for Amazon S3; set it for MinIO, Ceph or any S3-compatible storage.",
        examples=["https://s3.internal.example:9000"],
    )
    s3_user: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("s3_user", "aws_access_key_id", "access_key"),
        title="S3 user (access key)",
        description="Access key. Leave empty to use the default AWS credential chain.",
    )
    s3_secret: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("s3_secret", "aws_secret_access_key", "secret_key"),
        title="S3 secret (secret key)",
        description="Secret key (required with s3_user).",
    )
    region: str = Field(
        default="us-east-1",
        title="Region",
        description="Signing region. Only matters on Amazon S3; S3-compatible storage usually ignores it.",
        examples=["us-east-1"],
    )
    session_token: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("session_token", "aws_session_token"),
        title="Session token",
        description="Optional session token for temporary credentials.",
    )
    profile_name: Optional[str] = Field(
        default=None,
        title="Profile name",
        description="Named profile from the AWS shared config/credentials files.",
    )
    role_arn: Optional[str] = Field(
        default=None,
        title="Role ARN",
        description="IAM role to assume via STS on top of the base credentials (Amazon S3 only; needs STS reachable).",
        examples=["arn:aws:iam::123456789012:role/holmes-s3-readonly"],
    )
    external_id: Optional[str] = Field(
        default=None,
        title="External ID",
        description="External ID passed when assuming role_arn.",
    )
    force_path_style: Optional[bool] = Field(
        default=None,
        title="Force path-style addressing",
        description="Use path-style URLs (https://host/bucket/key). Defaults to true when s3_url is set, "
        "which MinIO and Ceph need, and to false for Amazon S3.",
    )
    verify_ssl: bool = Field(
        default=True,
        title="Verify SSL",
        description="Verify TLS certificates of the S3 endpoint. A private CA is read from "
        "AWS_CA_BUNDLE or the profile's ca_bundle.",
    )
    allow_http: bool = Field(
        default=False,
        title="Allow plain HTTP",
        description="Allow an http:// s3_url. Requests and object data then travel unencrypted; "
        "set it only for storage that serves no HTTPS.",
    )
    allowed_buckets: Optional[List[str]] = Field(
        default=None,
        title="Allowed buckets",
        description="If set, tools may only access these buckets.",
        examples=[["app-logs", "alb-access-logs"]],
    )
    health_check_bucket: Optional[str] = Field(
        default=None,
        title="Health check bucket",
        description="Bucket probed at startup (HeadBucket). If unset, ListBuckets is used, "
        "or the first allowed bucket when allowed_buckets is set.",
    )
    default_max_keys: int = Field(
        default=100,
        ge=1,
        le=MAX_KEYS_CEILING,
        title="Default max keys",
        description="Default number of entries returned by listing tools.",
    )
    max_object_bytes: int = Field(
        default=65536,
        ge=1,
        le=MAX_OBJECT_BYTES_CEILING,
        title="Max object bytes",
        description="Default/maximum number of bytes s3_get_object returns per call.",
    )
    timeout_seconds: int = Field(
        default=30,
        ge=1,
        title="Timeout seconds",
        description="Connect/read timeout for S3 API calls.",
    )
    max_retries: int = Field(
        default=3,
        ge=0,
        title="Max retries",
        description="Retry attempts for throttled/transient S3 API errors.",
    )

    @model_validator(mode="after")
    def validate_credentials(self) -> "S3Config":
        if bool(self.s3_user) != bool(self.s3_secret):
            raise ValueError("s3_user and s3_secret must be set together")
        if self.s3_user and self.profile_name:
            raise ValueError("use either s3_user/s3_secret or profile_name, not both")
        if (
            self.s3_url
            and self.s3_url.lower().startswith("http://")
            and not self.allow_http
        ):
            raise ValueError(
                "s3_url uses plain http://, which sends requests and object data unencrypted. "
                "Use https://, or set allow_http: true for storage that serves no HTTPS"
            )
        if self.allowed_buckets is not None and not self.allowed_buckets:
            raise ValueError(
                "allowed_buckets is empty: list at least one bucket, or leave it out to allow all buckets"
            )
        return self

    @property
    def path_style(self) -> bool:
        if self.force_path_style is not None:
            return self.force_path_style
        return bool(self.s3_url)


class S3Toolset(Toolset):
    config_classes: ClassVar[list[Type[S3Config]]] = [S3Config]

    _s3_config: Optional[S3Config] = PrivateAttr(default=None)
    _client: Any = PrivateAttr(default=None)

    def __init__(self):
        super().__init__(
            name="aws/s3",
            description="Read-only access to Amazon S3 (and S3-compatible) buckets and objects",
            icon_url="https://upload.wikimedia.org/wikipedia/commons/b/bc/Amazon-S3-Logo.svg",
            docs_url="https://holmesgpt.dev/latest/data-sources/builtin-toolsets/s3/",
            prerequisites=[CallablePrerequisite(callable=self.prerequisites_callable)],
            tools=[
                ListBuckets(self),
                GetBucketInfo(self),
                ListObjects(self),
                HeadObject(self),
                GetObject(self),
                ListObjectVersions(self),
            ],
            tags=[ToolsetTag.CORE],
        )
        self._render_instructions()

    # ---- setup -----------------------------------------------------------------

    def _render_instructions(self) -> None:
        # Rendered with the validated config so the template can name the
        # allowed buckets; at construction time there is no config yet.
        self.llm_instructions = load_and_render_prompt(
            prompt=f"file://{INSTRUCTIONS_PATH}",
            context={
                "tool_names": [t.name for t in self.tools],
                "config": self._s3_config,
            },
        )

    def prerequisites_callable(self, config: dict[str, Any]) -> Tuple[bool, str]:
        try:
            self._s3_config = S3Config(**(config or {}))
        except ValidationError as e:
            return False, f"Invalid S3 toolset configuration: {format_validation_error(e)}"
        self._render_instructions()
        try:
            self._client = self._build_client(self._s3_config)
        except (BotoCoreError, ClientError) as e:
            return False, f"Failed to create S3 client: {e}"
        if err := self._plain_http_error():
            self._client = None
            return False, err
        return self._perform_health_check()

    def _plain_http_error(self) -> Optional[str]:
        """Refuse an http:// endpoint that botocore resolved without allow_http.

        With no s3_url, botocore can still pick an endpoint from
        AWS_ENDPOINT_URL_S3, AWS_ENDPOINT_URL or the AWS profile, so the
        validator's s3_url check alone doesn't cover it.
        """
        cfg = self._s3_config
        assert cfg is not None
        endpoint = str(getattr(self._client.meta, "endpoint_url", "") or "")
        if endpoint.lower().startswith("http://") and not cfg.allow_http:
            return (
                f"S3 endpoint {endpoint} uses plain http://, which sends requests and object "
                "data unencrypted. It comes from s3_url, AWS_ENDPOINT_URL_S3, AWS_ENDPOINT_URL "
                "or the AWS profile. Use https://, or set allow_http: true for storage that "
                "serves no HTTPS."
            )
        return None

    @staticmethod
    def _build_client(cfg: S3Config) -> Any:
        session = boto3.session.Session(
            aws_access_key_id=cfg.s3_user,
            aws_secret_access_key=cfg.s3_secret,
            aws_session_token=cfg.session_token,
            profile_name=cfg.profile_name,
            region_name=cfg.region,
        )
        if cfg.role_arn:
            botocore_session = get_botocore_session()
            botocore_session._credentials = assume_role_credentials(
                session.client("sts"), cfg.role_arn, cfg.external_id
            )
            botocore_session.set_config_variable("region", cfg.region)
            session = boto3.session.Session(botocore_session=botocore_session)
        boto_cfg = BotoConfig(
            connect_timeout=cfg.timeout_seconds,
            read_timeout=cfg.timeout_seconds,
            retries={"max_attempts": cfg.max_retries, "mode": "standard"},
            s3={"addressing_style": "path" if cfg.path_style else "auto"},
        )
        return session.client(
            "s3",
            endpoint_url=cfg.s3_url,
            # None, not True: botocore then uses AWS_CA_BUNDLE or the profile's
            # ca_bundle when set, and certifi otherwise; verification stays on.
            verify=None if cfg.verify_ssl else False,
            config=boto_cfg,
        )

    def _perform_health_check(self) -> Tuple[bool, str]:
        cfg = self._s3_config
        assert cfg is not None
        bucket = cfg.health_check_bucket or (
            cfg.allowed_buckets[0] if cfg.allowed_buckets else None
        )
        try:
            if bucket:
                self._client.head_bucket(Bucket=bucket)
                return True, f"S3 is accessible (HeadBucket on '{bucket}' succeeded)"
            self._client.list_buckets(MaxBuckets=1)
            return True, "S3 is accessible (ListBuckets succeeded)"
        except ClientError as e:
            op = f"HeadBucket(Bucket={bucket})" if bucket else "ListBuckets"
            hint = (
                " If these credentials can only access specific buckets, set "
                "health_check_bucket (or allowed_buckets) in the toolset config."
                if not bucket
                else ""
            )
            return False, f"S3 health check failed: {op} -> {format_client_error(e)}.{hint}"
        except BotoCoreError as e:
            return False, f"S3 health check failed: {e}"

    # ---- accessors -------------------------------------------------------------

    @property
    def s3_config(self) -> Optional[S3Config]:
        return self._s3_config

    @property
    def client(self) -> Any:
        return self._client

    def check_bucket_allowed(self, bucket: str) -> Optional[str]:
        cfg = self._s3_config
        if cfg and cfg.allowed_buckets and bucket not in cfg.allowed_buckets:
            return (
                f"Bucket '{bucket}' is not in the toolset's allowed_buckets list: "
                f"{', '.join(cfg.allowed_buckets)}"
            )
        return None


# ---- helpers -------------------------------------------------------------------


def assume_role_credentials(
    sts_client: Any, role_arn: str, external_id: Optional[str]
) -> RefreshableCredentials:
    """Credentials for role_arn that botocore renews via STS before they expire."""
    assume_kwargs: Dict[str, Any] = {
        "RoleArn": role_arn,
        "RoleSessionName": "holmesgpt-s3",
    }
    if external_id:
        assume_kwargs["ExternalId"] = external_id

    def fetch() -> Dict[str, Any]:
        creds = sts_client.assume_role(**assume_kwargs)["Credentials"]
        return {
            "access_key": creds["AccessKeyId"],
            "secret_key": creds["SecretAccessKey"],
            "token": creds["SessionToken"],
            "expiry_time": creds["Expiration"].isoformat(),
        }

    return RefreshableCredentials.create_from_metadata(
        metadata=fetch(), refresh_using=fetch, method="sts-assume-role"
    )


def format_validation_error(e: ValidationError) -> str:
    """Field locations and messages only: never echo input values (credentials)."""
    parts = []
    for err in e.errors(include_input=False, include_url=False, include_context=False):
        loc = ".".join(str(x) for x in err.get("loc", ())) or "config"
        parts.append(f"{loc}: {err.get('msg')}")
    return "; ".join(parts)


def format_client_error(e: ClientError) -> str:
    err = e.response.get("Error", {})
    status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return f"{err.get('Code', 'Unknown')} (HTTP {status}): {err.get('Message', str(e))}"


def _jsonable(value: Any) -> Any:
    """Convert boto3 responses (datetimes, nested dicts) into JSON-friendly data."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {
            k: _jsonable(v) for k, v in value.items() if k != "ResponseMetadata"
        }
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def _bounded_int(value: Any, default: int, ceiling: int) -> int:
    try:
        n = int(value) if value is not None else default
    except (TypeError, ValueError):
        n = default
    return max(1, min(n, ceiling))


class BaseS3Tool(Tool, ABC):
    def __init__(self, toolset: S3Toolset, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._toolset = toolset

    def _error(self, params: dict, msg: str) -> StructuredToolResult:
        return StructuredToolResult(
            status=StructuredToolResultStatus.ERROR, error=msg, params=params
        )

    def _preflight(
        self, params: dict, bucket: Optional[str] = None
    ) -> Optional[StructuredToolResult]:
        if self._toolset.s3_config is None or self._toolset.client is None:
            return self._error(params, TOOLSET_CONFIG_MISSING_ERROR)
        if bucket is not None:
            denied = self._toolset.check_bucket_allowed(bucket)
            if denied:
                return self._error(params, denied)
        return None

    def _call(
        self, params: dict, operation: str, **kwargs: Any
    ) -> Tuple[Optional[Dict[str, Any]], Optional[StructuredToolResult]]:
        """Invoke a client method; return (response, None) or (None, error_result)."""
        resp, err, _ = self._call_with_code(params, operation, **kwargs)
        return resp, err

    def _call_with_code(
        self, params: dict, operation: str, **kwargs: Any
    ) -> Tuple[Optional[Dict[str, Any]], Optional[StructuredToolResult], Optional[str]]:
        """Like `_call`, plus the S3 error code (e.g. ``InvalidRange``) on failure."""
        call_desc = f"{operation}({', '.join(f'{k}={v!r}' for k, v in kwargs.items())})"
        try:
            return getattr(self._toolset.client, operation)(**kwargs), None, None
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code")
            return (
                None,
                self._error(params, f"S3 {call_desc} failed: {format_client_error(e)}"),
                code,
            )
        except BotoCoreError as e:
            return None, self._error(params, f"S3 {call_desc} failed: {e}"), None

    def _prefix(self) -> str:
        return toolset_name_for_one_liner(self._toolset.name)


# ---- tools ---------------------------------------------------------------------


class ListBuckets(BaseS3Tool):
    def __init__(self, toolset: S3Toolset):
        super().__init__(
            toolset=toolset,
            name="s3_list_buckets",
            description="List S3 buckets visible to the configured credentials, optionally filtered by name prefix.",
            parameters={
                "prefix": ToolParameter(
                    description="Only return buckets whose name starts with this prefix",
                    type="string",
                    required=False,
                ),
                "max_buckets": ToolParameter(
                    description="Maximum number of buckets to return (default: toolset default_max_keys)",
                    type="integer",
                    required=False,
                ),
                "continuation_token": ToolParameter(
                    description="Token from a previous call's next_continuation_token to fetch the next page",
                    type="string",
                    required=False,
                ),
            },
        )

    def _invoke(self, params: dict, context: ToolInvokeContext) -> StructuredToolResult:
        if err := self._preflight(params):
            return err
        cfg = self._toolset.s3_config
        assert cfg is not None

        page_size = _bounded_int(
            params.get("max_buckets"), cfg.default_max_keys, MAX_KEYS_CEILING
        )
        if cfg.allowed_buckets:
            names = [
                b
                for b in cfg.allowed_buckets
                if not params.get("prefix") or b.startswith(params["prefix"])
            ]
            token = str(params.get("continuation_token") or "")
            first = int(token) if token.isdigit() else 0
            page = names[first : first + page_size]
            if not page:
                return StructuredToolResult(
                    status=StructuredToolResultStatus.NO_DATA,
                    data=f"No allowed_buckets match prefix={params.get('prefix')!r} "
                    f"at continuation_token={token!r}",
                    params=params,
                )
            data_: Dict[str, Any] = {
                "buckets": [{"Name": n} for n in page],
                "source": "allowed_buckets",
            }
            if first + page_size < len(names):
                data_["next_continuation_token"] = str(first + page_size)
            return StructuredToolResult(
                status=StructuredToolResultStatus.SUCCESS, data=data_, params=params
            )

        token = str(params.get("continuation_token") or "")
        local_offset = 0
        kwargs: Dict[str, Any] = {"MaxBuckets": page_size}
        if params.get("prefix"):
            kwargs["Prefix"] = params["prefix"]
        if token.startswith(LOCAL_PAGE_TOKEN_PREFIX):
            # A page this tool cut from an over-long response: the backend
            # ignores MaxBuckets, so fetch the listing again and slice it.
            offset_text = token[len(LOCAL_PAGE_TOKEN_PREFIX) :]
            local_offset = int(offset_text) if offset_text.isdigit() else 0
        elif token:
            kwargs["ContinuationToken"] = token

        resp, err = self._call(params, "list_buckets", **kwargs)
        if err:
            return err
        assert resp is not None
        all_buckets = resp.get("Buckets", [])
        buckets = _jsonable(all_buckets[local_offset : local_offset + page_size])
        data: Dict[str, Any] = {"buckets": buckets}
        if local_offset + page_size < len(all_buckets):
            # The backend returned more than MaxBuckets: keep the page bounded
            # and page through the rest locally so no bucket is skipped.
            data["next_continuation_token"] = (
                f"{LOCAL_PAGE_TOKEN_PREFIX}{local_offset + page_size}"
            )
            data["truncated"] = True
            data["note"] = (
                f"The storage returned {len(all_buckets)} buckets although "
                f"MaxBuckets={page_size} was requested; showing buckets "
                f"{local_offset + 1}-{local_offset + len(buckets)}. "
                "Pass next_continuation_token to see the rest."
            )
        elif resp.get("ContinuationToken") and not local_offset:
            data["next_continuation_token"] = resp["ContinuationToken"]
        if not buckets:
            return StructuredToolResult(
                status=StructuredToolResultStatus.NO_DATA,
                data=f"No buckets found for ListBuckets({kwargs})",
                params=params,
            )
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS, data=data, params=params
        )

    def get_parameterized_one_liner(self, params: Dict) -> str:
        prefix = params.get("prefix")
        return f"{self._prefix()}: List buckets" + (f" with prefix '{prefix}'" if prefix else "")


class GetBucketInfo(BaseS3Tool):
    # (client method, response key to keep or None for whole response)
    _PROBES: ClassVar[List[Tuple[str, str, Optional[str]]]] = [
        ("region", "get_bucket_location", "LocationConstraint"),
        ("versioning", "get_bucket_versioning", None),
        ("encryption", "get_bucket_encryption", "ServerSideEncryptionConfiguration"),
        ("public_access_block", "get_public_access_block", "PublicAccessBlockConfiguration"),
        ("policy_status", "get_bucket_policy_status", "PolicyStatus"),
        ("policy", "get_bucket_policy", "Policy"),
        ("lifecycle_rules", "get_bucket_lifecycle_configuration", "Rules"),
        ("logging", "get_bucket_logging", "LoggingEnabled"),
        ("replication", "get_bucket_replication", "ReplicationConfiguration"),
        ("notifications", "get_bucket_notification_configuration", None),
        ("ownership_controls", "get_bucket_ownership_controls", "OwnershipControls"),
        ("tags", "get_bucket_tagging", "TagSet"),
    ]
    # Error codes meaning "this feature is simply not configured on the bucket".
    _NOT_CONFIGURED = {
        "ServerSideEncryptionConfigurationNotFoundError",
        "NoSuchPublicAccessBlockConfiguration",
        "NoSuchBucketPolicy",
        "NoSuchLifecycleConfiguration",
        "ReplicationConfigurationNotFoundError",
        "OwnershipControlsNotFoundError",
        "NoSuchTagSet",
    }
    # HeadBucket has no response body, so a denial comes back as a bare "403".
    _ACCESS_DENIED = {"403", "AccessDenied", "Forbidden"}

    def __init__(self, toolset: S3Toolset):
        super().__init__(
            toolset=toolset,
            name="s3_get_bucket_info",
            description=(
                "Get a bucket's configuration: region, versioning, default encryption, public access block, "
                "policy (and whether it is public), lifecycle rules, access logging, replication, event "
                "notifications, ownership controls and tags. Each section reports its own error if access is denied."
            ),
            parameters={
                "bucket": ToolParameter(
                    description="Bucket name", type="string", required=True
                ),
            },
        )

    def _invoke(self, params: dict, context: ToolInvokeContext) -> StructuredToolResult:
        bucket = params["bucket"]
        if err := self._preflight(params, bucket):
            return err

        # Fail fast with a clear message if the bucket is missing. A denied
        # HeadBucket (no s3:ListBucket) does not stop the probes: the
        # credentials may still be allowed to read the bucket's settings.
        _, head_err, head_code = self._call_with_code(
            params, "head_bucket", Bucket=bucket
        )
        head_denied = head_code in self._ACCESS_DENIED
        if head_err and not head_denied:
            return head_err

        client = self._toolset.client
        info: Dict[str, Any] = {"bucket": bucket}
        if head_err:
            info["head_bucket"] = {"error": head_err.error}
        for section, method, key in self._PROBES:
            try:
                resp = getattr(client, method)(Bucket=bucket)
                value = resp.get(key) if key else resp
                if section == "region":
                    value = value or "us-east-1"
                elif section == "policy" and isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        pass
                info[section] = _jsonable(value) if value is not None else "not configured"
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                if code in self._NOT_CONFIGURED:
                    info[section] = "not configured"
                else:
                    info[section] = {"error": f"{method} -> {format_client_error(e)}"}
            except BotoCoreError as e:
                info[section] = {"error": f"{method} -> {e}"}

        probed = [info[section] for section, _, _ in self._PROBES]
        if head_err and all(isinstance(v, dict) and "error" in v for v in probed):
            # Denied everywhere: report it as the error it is.
            return head_err
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS, data=info, params=params
        )

    def get_parameterized_one_liner(self, params: Dict) -> str:
        return f"{self._prefix()}: Get bucket info for {params.get('bucket')}"


class ListObjects(BaseS3Tool):
    def __init__(self, toolset: S3Toolset):
        super().__init__(
            toolset=toolset,
            name="s3_list_objects",
            description=(
                "List objects in a bucket (ListObjectsV2). Use prefix to narrow the listing and delimiter='/' "
                "to browse 'folders' (returned as common_prefixes). Results are in lexicographic key order; "
                "use next_continuation_token to page."
            ),
            parameters={
                "bucket": ToolParameter(description="Bucket name", type="string", required=True),
                "prefix": ToolParameter(
                    description="Only list keys beginning with this prefix, e.g. 'logs/2025/06/01/'",
                    type="string",
                    required=False,
                ),
                "delimiter": ToolParameter(
                    description="Group keys by this delimiter (usually '/') to list folders instead of every key",
                    type="string",
                    required=False,
                ),
                "max_keys": ToolParameter(
                    description="Maximum number of keys to return (default: toolset default_max_keys, max 1000)",
                    type="integer",
                    required=False,
                ),
                "start_after": ToolParameter(
                    description="Start listing after this key (lexicographic)",
                    type="string",
                    required=False,
                ),
                "continuation_token": ToolParameter(
                    description="Token from a previous call's next_continuation_token",
                    type="string",
                    required=False,
                ),
            },
        )

    def _invoke(self, params: dict, context: ToolInvokeContext) -> StructuredToolResult:
        bucket = params["bucket"]
        if err := self._preflight(params, bucket):
            return err
        cfg = self._toolset.s3_config
        assert cfg is not None

        kwargs: Dict[str, Any] = {
            "Bucket": bucket,
            "MaxKeys": _bounded_int(params.get("max_keys"), cfg.default_max_keys, MAX_KEYS_CEILING),
        }
        for param, api in (
            ("prefix", "Prefix"),
            ("delimiter", "Delimiter"),
            ("start_after", "StartAfter"),
            ("continuation_token", "ContinuationToken"),
        ):
            if params.get(param):
                kwargs[api] = params[param]

        resp, err = self._call(params, "list_objects_v2", **kwargs)
        if err:
            return err
        assert resp is not None

        objects = [
            {
                "key": o.get("Key"),
                "size": o.get("Size"),
                "last_modified": _jsonable(o.get("LastModified")),
                "storage_class": o.get("StorageClass"),
            }
            for o in resp.get("Contents", [])
        ]
        prefixes = [p.get("Prefix") for p in resp.get("CommonPrefixes", [])]
        if not objects and not prefixes:
            return StructuredToolResult(
                status=StructuredToolResultStatus.NO_DATA,
                data=f"No objects found: ListObjectsV2({kwargs})",
                params=params,
            )
        data: Dict[str, Any] = {
            "bucket": bucket,
            "prefix": kwargs.get("Prefix", ""),
            "objects": objects,
            "is_truncated": resp.get("IsTruncated", False),
        }
        if prefixes:
            data["common_prefixes"] = prefixes
        if resp.get("NextContinuationToken"):
            data["next_continuation_token"] = resp["NextContinuationToken"]
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS, data=data, params=params
        )

    def get_parameterized_one_liner(self, params: Dict) -> str:
        return f"{self._prefix()}: List s3://{params.get('bucket')}/{params.get('prefix', '')}"


class HeadObject(BaseS3Tool):
    def __init__(self, toolset: S3Toolset):
        super().__init__(
            toolset=toolset,
            name="s3_head_object",
            description="Get an object's metadata (size, content type, last modified, ETag, storage class, encryption, user metadata) without downloading it.",
            parameters={
                "bucket": ToolParameter(description="Bucket name", type="string", required=True),
                "key": ToolParameter(description="Exact object key", type="string", required=True),
                "version_id": ToolParameter(
                    description="Specific object version (from s3_list_object_versions)",
                    type="string",
                    required=False,
                ),
            },
        )

    def _invoke(self, params: dict, context: ToolInvokeContext) -> StructuredToolResult:
        bucket = params["bucket"]
        if err := self._preflight(params, bucket):
            return err
        kwargs: Dict[str, Any] = {"Bucket": bucket, "Key": params["key"]}
        if params.get("version_id"):
            kwargs["VersionId"] = params["version_id"]
        resp, err = self._call(params, "head_object", **kwargs)
        if err:
            return err
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS,
            data={"bucket": bucket, "key": params["key"], **_jsonable(resp)},
            params=params,
        )

    def get_parameterized_one_liner(self, params: Dict) -> str:
        return f"{self._prefix()}: Head s3://{params.get('bucket')}/{params.get('key')}"


class GetObject(BaseS3Tool):
    def __init__(self, toolset: S3Toolset):
        super().__init__(
            toolset=toolset,
            name="s3_get_object",
            description=(
                "Read the content of a text object (logs, JSON, YAML, CSV, config). Returns at most max_bytes "
                "(toolset-capped). Use offset_bytes (next_offset_bytes from the previous call) to page forward, "
                "or from_end=true to read the tail of a file. Gzip objects are decompressed and read from the "
                "start only; offset_bytes and from_end are not supported for them."
            ),
            parameters={
                "bucket": ToolParameter(description="Bucket name", type="string", required=True),
                "key": ToolParameter(description="Exact object key", type="string", required=True),
                "max_bytes": ToolParameter(
                    description="Maximum bytes to read (default and ceiling: toolset max_object_bytes)",
                    type="integer",
                    required=False,
                ),
                "offset_bytes": ToolParameter(
                    description="Byte offset to start reading from (default: 0). Ignored when from_end=true.",
                    type="integer",
                    required=False,
                ),
                "from_end": ToolParameter(
                    description="Read the last max_bytes of the object instead of the start (default: false)",
                    type="boolean",
                    required=False,
                ),
                "version_id": ToolParameter(
                    description="Specific object version (from s3_list_object_versions)",
                    type="string",
                    required=False,
                ),
            },
        )

    def _invoke(self, params: dict, context: ToolInvokeContext) -> StructuredToolResult:
        bucket = params["bucket"]
        key = params["key"]
        if err := self._preflight(params, bucket):
            return err
        cfg = self._toolset.s3_config
        assert cfg is not None

        max_bytes = _bounded_int(params.get("max_bytes"), cfg.max_object_bytes, cfg.max_object_bytes)
        from_end = bool(params.get("from_end"))
        try:
            offset = max(0, int(params.get("offset_bytes") or 0))
        except (TypeError, ValueError):
            offset = 0

        base_kwargs: Dict[str, Any] = {"Bucket": bucket, "Key": key}
        if params.get("version_id"):
            base_kwargs["VersionId"] = params["version_id"]

        if key.lower().endswith(GZIP_SUFFIXES):
            return self._read_gzip(params, base_kwargs, max_bytes, offset, from_end)

        kwargs = dict(base_kwargs)
        kwargs["Range"] = (
            f"bytes=-{max_bytes}" if from_end else f"bytes={offset}-{offset + max_bytes - 1}"
        )
        resp, err, code = self._call_with_code(params, "get_object", **kwargs)
        if err:
            if code == "InvalidRange":
                return StructuredToolResult(
                    status=StructuredToolResultStatus.NO_DATA,
                    data=f"No bytes at offset_bytes={offset} in s3://{bucket}/{key}: "
                    "the object is empty or shorter than the offset",
                    params=params,
                )
            return err
        assert resp is not None

        if _is_gzip_response(resp):
            # Compressed without a .gz suffix: decode it the same way, or refuse a
            # range that starts inside the compressed stream.
            resp["Body"].close()
            return self._read_gzip(params, base_kwargs, max_bytes, offset, from_end)

        raw: bytes = resp["Body"].read(max_bytes)
        content_type = resp.get("ContentType") or ""
        total_size = _total_size(resp)
        start = total_size - len(raw) if from_end and total_size is not None else offset

        if _looks_binary(raw):
            return self._binary_error(params, bucket, key, content_type)

        more_after = total_size is not None and start + len(raw) < total_size
        text, skipped = _utf8_align(raw, trim_start=start > 0, trim_end=more_after)
        if raw and not text:
            return self._error(
                params,
                f"max_bytes={max_bytes} is too small to hold a complete UTF-8 character at "
                f"offset {start} of s3://{bucket}/{key}; raise max_bytes.",
            )
        start += skipped
        next_offset = start + len(text)

        data: Dict[str, Any] = {
            "bucket": bucket,
            "key": key,
            "content_type": content_type,
            "total_size_bytes": total_size,
            "range_start": start,
            "bytes_returned": len(text),
            "truncated": not (start == 0 and total_size is not None and next_offset >= total_size),
            "content": text.decode("utf-8", errors="replace"),
        }
        if not from_end and total_size is not None and next_offset < total_size:
            data["next_offset_bytes"] = next_offset
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS, data=data, params=params
        )

    def _binary_error(
        self, params: dict, bucket: str, key: str, content_type: str
    ) -> StructuredToolResult:
        return self._error(
            params,
            f"s3://{bucket}/{key} appears to be binary (content-type '{content_type}'); "
            "only text objects can be read.",
        )

    def _read_gzip(
        self,
        params: dict,
        base_kwargs: Dict[str, Any],
        max_bytes: int,
        offset: int,
        from_end: bool,
    ) -> StructuredToolResult:
        bucket, key = base_kwargs["Bucket"], base_kwargs["Key"]
        if offset or from_end:
            return self._error(
                params,
                f"s3://{bucket}/{key} is gzip-compressed: offset_bytes and from_end are not "
                "supported because a compressed stream can only be decoded from its start. "
                "Read it without them; up to max_bytes of decompressed text is returned.",
            )
        resp, err = self._call(params, "get_object", **base_kwargs)
        if err:
            return err
        assert resp is not None
        body = resp["Body"]
        try:
            text, truncated, complete = gunzip_bounded(
                body.iter_chunks(GZIP_READ_CHUNK),
                max_bytes,
                max_bytes * GZIP_INPUT_FACTOR + GZIP_INPUT_ALLOWANCE,
            )
        except GzipInputLimitExceeded as e:
            return self._error(params, f"Stopped reading gzip object s3://{bucket}/{key}: {e}")
        except zlib.error as e:
            return self._error(
                params, f"Failed to decompress gzip object s3://{bucket}/{key}: {e}"
            )
        finally:
            # Stop the download once enough text has been decoded.
            body.close()

        content_type = resp.get("ContentType") or ""
        if _looks_binary(text):
            return self._binary_error(params, bucket, key, content_type)
        text, _ = _utf8_align(text, trim_start=False, trim_end=truncated)

        notes = ["gzip-decompressed; offset_bytes paging is not available for compressed objects"]
        if not complete:
            notes.append("gzip stream ended before its end marker (object may be truncated)")
        data: Dict[str, Any] = {
            "bucket": bucket,
            "key": key,
            "content_type": content_type,
            "compressed_size_bytes": resp.get("ContentLength"),
            "range_start": 0,
            "bytes_returned": len(text),
            "truncated": truncated,
            "content": text.decode("utf-8", errors="replace"),
            "notes": notes,
        }
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS, data=data, params=params
        )

    def get_parameterized_one_liner(self, params: Dict) -> str:
        where = " (tail)" if params.get("from_end") else ""
        return f"{self._prefix()}: Read s3://{params.get('bucket')}/{params.get('key')}{where}"


GZIP_SUFFIXES = (".gz", ".gzip")
_GZIP_CONTENT_TYPES = ("application/gzip", "application/x-gzip")


def _is_gzip_response(resp: Dict[str, Any]) -> bool:
    encoding = (resp.get("ContentEncoding") or "").lower()
    content_type = (resp.get("ContentType") or "").lower()
    return "gzip" in encoding or content_type.startswith(_GZIP_CONTENT_TYPES)


def _looks_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


class GzipInputLimitExceeded(Exception):
    """A gzip stream consumed its compressed-input budget before its output limit."""


def gunzip_bounded(
    chunks: Any, limit: int, max_input: Optional[int] = None
) -> Tuple[bytes, bool, bool]:
    """Decompress a gzip stream, producing at most ``limit`` bytes of output.

    Reads compressed chunks lazily and never holds more than ``limit + 1``
    decompressed bytes, so a small, highly compressible object cannot expand in
    memory. Handles multi-member gzip (concatenated streams) and the zero
    padding that may follow a member, as the ``gzip`` module does.

    ``max_input`` bounds the compressed bytes read: raises
    ``GzipInputLimitExceeded`` when more are consumed without reaching ``limit``.

    Returns (output, truncated, complete): ``truncated`` means more output exists
    past ``limit``; ``complete`` means the stream ended at a gzip end marker.
    """
    out = bytearray()
    decomp = zlib.decompressobj(wbits=31)
    # True after a member ends: zero padding may follow before the next member.
    between_members = False
    consumed = 0
    for chunk in chunks:
        consumed += len(chunk)
        data = chunk
        while data:
            if between_members:
                data = data.lstrip(b"\x00")
                if not data:
                    break
                decomp = zlib.decompressobj(wbits=31)
                between_members = False
            out += decomp.decompress(data, limit + 1 - len(out))
            if len(out) > limit:
                return bytes(out[:limit]), True, True
            if decomp.eof:
                data = decomp.unused_data
                between_members = True
            else:
                data = decomp.unconsumed_tail
        if max_input is not None and consumed > max_input:
            raise GzipInputLimitExceeded(
                f"read {consumed} compressed bytes (limit {max_input}) but they "
                f"decompressed to only {len(out)} bytes of text"
            )
    return bytes(out), False, between_members or decomp.eof


def _utf8_align(raw: bytes, trim_start: bool, trim_end: bool) -> Tuple[bytes, int]:
    """Drop partial UTF-8 sequences at chunk edges so pages split on characters.

    ``trim_start``: skip leading continuation bytes (the range began mid-character).
    ``trim_end``: drop an incomplete trailing sequence (more data follows), so the
    next page starts at that character instead of losing it.
    Returns (aligned bytes, number of bytes skipped at the start).
    """
    start = 0
    if trim_start:
        while start < min(3, len(raw)) and raw[start] & 0xC0 == 0x80:
            start += 1
    end = len(raw)
    if trim_end and end > start:
        lead = end - 1
        while lead > start and end - lead < 4 and raw[lead] & 0xC0 == 0x80:
            lead -= 1
        b = raw[lead]
        width = 1 if b < 0x80 else 2 if b >> 5 == 0b110 else 3 if b >> 4 == 0b1110 else 4 if b >> 3 == 0b11110 else 1
        if end - lead < width:
            end = lead
    return raw[start:end], start


def _total_size(resp: Dict[str, Any]) -> Optional[int]:
    content_range = resp.get("ContentRange")  # "bytes 0-99/12345"
    if content_range and "/" in content_range:
        total = content_range.rsplit("/", 1)[1]
        if total.isdigit():
            return int(total)
    length = resp.get("ContentLength")
    return int(length) if length is not None and not content_range else None


class ListObjectVersions(BaseS3Tool):
    def __init__(self, toolset: S3Toolset):
        super().__init__(
            toolset=toolset,
            name="s3_list_object_versions",
            description=(
                "List object versions and delete markers under a prefix (versioned buckets). "
                "Use it to find when an object was overwritten or deleted."
            ),
            parameters={
                "bucket": ToolParameter(description="Bucket name", type="string", required=True),
                "prefix": ToolParameter(
                    description="Key or key prefix to inspect", type="string", required=False
                ),
                "max_keys": ToolParameter(
                    description="Maximum number of versions to return (default: toolset default_max_keys)",
                    type="integer",
                    required=False,
                ),
                "key_marker": ToolParameter(
                    description="next_key_marker from a previous call, to page", type="string", required=False
                ),
                "version_id_marker": ToolParameter(
                    description="next_version_id_marker from a previous call, to page",
                    type="string",
                    required=False,
                ),
            },
        )

    def _invoke(self, params: dict, context: ToolInvokeContext) -> StructuredToolResult:
        bucket = params["bucket"]
        if err := self._preflight(params, bucket):
            return err
        cfg = self._toolset.s3_config
        assert cfg is not None

        kwargs: Dict[str, Any] = {
            "Bucket": bucket,
            "MaxKeys": _bounded_int(params.get("max_keys"), cfg.default_max_keys, MAX_KEYS_CEILING),
        }
        for param, api in (
            ("prefix", "Prefix"),
            ("key_marker", "KeyMarker"),
            ("version_id_marker", "VersionIdMarker"),
        ):
            if params.get(param):
                kwargs[api] = params[param]

        resp, err = self._call(params, "list_object_versions", **kwargs)
        if err:
            return err
        assert resp is not None

        def _row(v: Dict[str, Any], delete_marker: bool) -> Dict[str, Any]:
            row = {
                "key": v.get("Key"),
                "version_id": v.get("VersionId"),
                "is_latest": v.get("IsLatest"),
                "last_modified": _jsonable(v.get("LastModified")),
                "delete_marker": delete_marker,
            }
            if not delete_marker:
                row["size"] = v.get("Size")
            return row

        entries = [_row(v, False) for v in resp.get("Versions", [])] + [
            _row(m, True) for m in resp.get("DeleteMarkers", [])
        ]
        entries.sort(key=lambda r: (r["key"] or "", r["last_modified"] or ""))
        if not entries:
            return StructuredToolResult(
                status=StructuredToolResultStatus.NO_DATA,
                data=f"No versions found: ListObjectVersions({kwargs})",
                params=params,
            )
        data: Dict[str, Any] = {
            "bucket": bucket,
            "versions": entries,
            "is_truncated": resp.get("IsTruncated", False),
        }
        if resp.get("NextKeyMarker"):
            data["next_key_marker"] = resp["NextKeyMarker"]
        if resp.get("NextVersionIdMarker"):
            data["next_version_id_marker"] = resp["NextVersionIdMarker"]
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS, data=data, params=params
        )

    def get_parameterized_one_liner(self, params: Dict) -> str:
        return f"{self._prefix()}: List versions of s3://{params.get('bucket')}/{params.get('prefix', '')}"
