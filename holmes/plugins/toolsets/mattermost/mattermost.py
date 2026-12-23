"""Mattermost toolset: read-only incident context from team chat.

Thin wrapper around the Mattermost REST API v4, following the same pattern
as the ServiceNow tables toolset. Designed for private / self-hosted
Mattermost deployments where Slack is not available: the base URL is fully
configurable (including instances without internet access) and access is
read-only via a bot token, scoped to the channels the bot is a member of.

Privacy controls, enforced client-side before anything reaches the model:
- ``channel_allowlist``: when set, only these channel IDs are readable.
- ``max_results``: hard cap on messages returned by any single tool call.
- ``max_message_chars``: per-message truncation.
- ``since_hours`` tool parameter: time-window filter on search/history.
"""

import ipaddress
import logging
import os
import re
import time
from abc import ABC
from datetime import datetime, timezone
from typing import Any, ClassVar, Dict, List, Optional, Tuple, Type, cast
from urllib.parse import urlparse

import requests  # type: ignore
from pydantic import Field, field_validator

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
from holmes.plugins.toolsets.utils import toolset_name_for_one_liner
from holmes.utils.pydantic_utils import ToolsetConfig

logger = logging.getLogger(__name__)

MATTERMOST_ICON_URL = (
    "https://raw.githubusercontent.com/gilbarbara/logos/"
    "de2c1f96ff6e74ea7ea979b43202e8d4b863c655/logos/mattermost.svg"
)

# Mattermost caps per_page at 200 for post listing endpoints.
_API_MAX_PER_PAGE = 200


class MattermostConfig(ToolsetConfig):
    """Configuration for the Mattermost toolset.

    Example:
    ```yaml
    api_url: "https://mattermost.yourcompany.com"
    bot_token: "{{ env.MATTERMOST_BOT_TOKEN }}"
    channel_allowlist: ["<channel-id>"]
    ```
    """

    _name: ClassVar[Optional[str]] = "Mattermost"
    _description: ClassVar[Optional[str]] = (
        "Search and read Mattermost channel/thread history for incident "
        "context. Read-only, via a bot token; works with self-hosted "
        "instances, including ones without internet access."
    )
    _icon_url: ClassVar[Optional[str]] = MATTERMOST_ICON_URL
    _docs_anchor: ClassVar[Optional[str]] = "mattermost"

    api_url: str = Field(
        title="Mattermost URL",
        description=(
            "Base URL of your Mattermost instance. Point this at your "
            "self-hosted server; no internet access is required."
        ),
        examples=["https://mattermost.yourcompany.com"],
    )
    bot_token: str = Field(
        title="Bot Token",
        description=(
            "Mattermost bot access token. Create a bot account in System "
            "Console > Integrations > Bot Accounts and add it to the "
            "channels Holmes should be able to read. Access is read-only "
            "and limited to channels the bot is a member of."
        ),
        examples=["{{ env.MATTERMOST_BOT_TOKEN }}"],
        json_schema_extra={"format": "password"},
    )
    team_id: Optional[str] = Field(
        default=None,
        title="Team ID",
        description=(
            "Optional Mattermost team ID to scope searches and channel "
            "listing to a single team. When unset, all teams the bot "
            "belongs to are searched."
        ),
    )
    channel_allowlist: List[str] = Field(
        default_factory=list,
        title="Channel Allowlist",
        description=(
            "Optional list of channel IDs Holmes is allowed to read. "
            "When set, search results, channel history and threads from "
            "any other channel are blocked client-side, even if the bot "
            "is a member. Empty means all channels the bot belongs to."
        ),
    )
    max_results: int = Field(
        default=50,
        ge=1,
        le=_API_MAX_PER_PAGE,
        title="Max Results",
        description=(
            "Hard cap on the number of messages any single tool call may "
            "return to the model, regardless of the limit the model asks for."
        ),
    )
    max_message_chars: int = Field(
        default=2000,
        ge=100,
        title="Max Message Characters",
        description="Messages longer than this are truncated before reaching the model.",
    )
    request_timeout_seconds: int = Field(
        default=30,
        ge=1,
        title="Request Timeout (seconds)",
        description="Timeout for Mattermost API requests.",
    )
    verify_ssl: bool = Field(
        default=True,
        title="Verify SSL",
        description=(
            "Verify the Mattermost server's TLS certificate. Disable only "
            "for self-hosted instances with a self-signed certificate you "
            "cannot add to the trust store."
        ),
    )

    @field_validator("api_url")
    @classmethod
    def _validate_api_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("api_url must be an http(s) URL with a hostname")
        if parsed.username or parsed.password:
            # Credentials in the URL would be echoed in connection errors;
            # authentication is via bot_token only.
            raise ValueError(
                "api_url must not contain a username or password; "
                "use bot_token for authentication"
            )
        if parsed.scheme == "http" and not cls._is_private_host(parsed.hostname):
            raise ValueError(
                "api_url must use https for public hosts so the bot token "
                "is not sent in plaintext; http is only allowed for "
                "localhost/private/self-hosted hosts"
            )
        return value

    @staticmethod
    def _is_private_host(hostname: str) -> bool:
        host = hostname.lower()
        if host in ("localhost",) or host.endswith((".local", ".internal")):
            return True
        if "." not in host:  # bare service name, e.g. Kubernetes service DNS
            return True
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return False
        return ip.is_private or ip.is_loopback or ip.is_link_local

    @field_validator("bot_token")
    @classmethod
    def _validate_bot_token(cls, value: str) -> str:
        # Tokens copied from consoles often carry a trailing newline; strip
        # it rather than letting Requests reject the Authorization header
        # (whose error text would contain the credential).
        value = value.strip()
        if not value or any(ch.isspace() for ch in value):
            raise ValueError("bot_token must be a single non-empty token")
        return value


class MattermostToolset(Toolset):
    config_classes: ClassVar[list[Type[MattermostConfig]]] = [MattermostConfig]

    def __init__(self) -> None:
        super().__init__(
            name="mattermost",
            description=(
                "Search and read Mattermost channel and thread history "
                "for incident context (read-only)"
            ),
            icon_url=MATTERMOST_ICON_URL,
            docs_url="https://holmesgpt.dev/data-sources/builtin-toolsets/mattermost/",
            prerequisites=[CallablePrerequisite(callable=self.prerequisites_callable)],
            tools=[
                SearchMessages(self),
                GetChannelHistory(self),
                GetThread(self),
                ListChannels(self),
            ],
            tags=[ToolsetTag.CORE],
        )
        self._load_llm_instructions_from_file(
            os.path.dirname(__file__), "instructions.jinja2"
        )

    @property
    def mattermost_config(self) -> MattermostConfig:
        return cast(MattermostConfig, self.config)

    @staticmethod
    def _redact(text: str, *secrets: Optional[str]) -> str:
        for secret in secrets:
            if secret:
                text = text.replace(secret, "[redacted]")
        # Belt and braces: strip any Authorization header value or URL
        # userinfo that an underlying library/server may have embedded.
        text = re.sub(r"(Bearer\s+)\S+", r"\1[redacted]", text)
        return re.sub(r"(://)[^/@\s]+@", r"\1[redacted]@", text)

    def _safe_error_text(self, error: Exception) -> str:
        token = None
        try:
            token = self.mattermost_config.bot_token
        except Exception:
            pass
        return self._redact(str(error), token)

    def prerequisites_callable(self, config: dict[str, Any]) -> Tuple[bool, str]:
        try:
            self.config = MattermostConfig(**config)
        except Exception as e:
            # Pydantic errors echo the offending input value, which may be
            # the bot token; never surface it.
            url_password = None
            if isinstance(config.get("api_url"), str):
                url_password = urlparse(config["api_url"]).password
            detail = self._redact(str(e), config.get("bot_token"), url_password)
            return False, f"Invalid Mattermost configuration: {detail}"
        return self._perform_health_check()

    def _perform_health_check(self) -> Tuple[bool, str]:
        try:
            me = self._api_request("GET", "/users/me", timeout=10)
            username = (
                me.get("username", "unknown") if isinstance(me, dict) else "unknown"
            )
            return True, f"Mattermost API is accessible (bot user: {username})."
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else "unknown"
            body = (
                self._redact(
                    (e.response.text or "").strip(),
                    self.mattermost_config.bot_token,
                )
                if e.response is not None
                else ""
            )
            if len(body) > 300:
                body = body[:300] + "…"
            return False, f"Mattermost API error: HTTP {status}: {body}"
        except requests.exceptions.ConnectionError as e:
            return (
                False,
                f"Failed to connect to Mattermost at {self.mattermost_config.api_url}: {self._safe_error_text(e)}",
            )
        except requests.exceptions.Timeout:
            return False, "Mattermost health check timed out"
        except Exception as e:
            return False, f"Mattermost health check failed: {self._safe_error_text(e)}"

    # ── API plumbing ──

    def _api_request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Any = None,
        timeout: Optional[int] = None,
    ) -> Any:
        """Call the Mattermost REST API v4. The bot token is only ever sent
        in the Authorization header and never included in errors/logs."""
        url = f"{self.mattermost_config.api_url}/api/v4{path}"
        response = requests.request(
            method,
            url,
            headers={
                "Authorization": f"Bearer {self.mattermost_config.bot_token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            params=params,
            json=json_body,
            timeout=timeout or self.mattermost_config.request_timeout_seconds,
            verify=self.mattermost_config.verify_ssl,
        )
        response.raise_for_status()
        return response.json()

    def _team_ids(self) -> List[str]:
        if self.mattermost_config.team_id:
            return [self.mattermost_config.team_id]
        teams = self._api_request("GET", "/users/me/teams")
        return [
            team["id"] for team in teams if isinstance(team, dict) and team.get("id")
        ]

    def _is_channel_allowed(self, channel_id: str) -> bool:
        allowlist = self.mattermost_config.channel_allowlist
        return not allowlist or channel_id in allowlist

    def _effective_limit(self, requested: Optional[int]) -> int:
        cap = self.mattermost_config.max_results
        if requested is None:
            return min(20, cap)
        return max(1, min(int(requested), cap))

    @staticmethod
    def _since_ms(since_hours: Optional[float]) -> Optional[int]:
        if since_hours is None:
            return None
        if float(since_hours) < 0:
            raise ValueError("since_hours must be >= 0")
        # since_hours=0 is an empty window (from now), not "no filter".
        return int((time.time() - float(since_hours) * 3600) * 1000)

    def _normalize_posts(self, posts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Reduce raw Mattermost posts to the fields the model needs,
        applying allowlist, truncation, and username resolution."""
        allowed = [
            p for p in posts if self._is_channel_allowed(p.get("channel_id", ""))
        ]
        usernames = self._resolve_usernames([p.get("user_id", "") for p in allowed])
        max_chars = self.mattermost_config.max_message_chars
        normalized = []
        for post in allowed:
            message = post.get("message") or ""
            truncated = len(message) > max_chars
            create_at = post.get("create_at")
            normalized.append(
                {
                    "id": post.get("id"),
                    "channel_id": post.get("channel_id"),
                    "user_id": post.get("user_id"),
                    "username": usernames.get(post.get("user_id", "")),
                    "message": message[:max_chars] + ("…" if truncated else ""),
                    "message_truncated": truncated,
                    "create_at": (
                        datetime.fromtimestamp(
                            create_at / 1000, tz=timezone.utc
                        ).isoformat()
                        if isinstance(create_at, (int, float))
                        else None
                    ),
                    "root_id": post.get("root_id") or None,
                }
            )
        return normalized

    def _resolve_usernames(self, user_ids: List[str]) -> Dict[str, str]:
        unique = sorted({uid for uid in user_ids if uid})
        if not unique:
            return {}
        try:
            users = self._api_request("POST", "/users/ids", json_body=unique)
        except Exception as e:  # best-effort: usernames are a nicety, not required
            logger.debug(
                "Mattermost username resolution failed: %s", self._safe_error_text(e)
            )
            return {}
        return {
            user["id"]: user.get("username", "")
            for user in users
            if isinstance(user, dict) and user.get("id")
        }

    @staticmethod
    def _posts_from_response(data: Any) -> List[Dict[str, Any]]:
        """Mattermost post-list responses are {order: [ids], posts: {id: post}}."""
        if not isinstance(data, dict):
            return []
        posts_by_id = data.get("posts") or {}
        order = data.get("order") or list(posts_by_id.keys())
        return [posts_by_id[pid] for pid in order if pid in posts_by_id]


class BaseMattermostTool(Tool, ABC):
    def __init__(self, toolset: MattermostToolset, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._toolset = toolset

    def _error_result(
        self, params: dict, action: str, error: Exception
    ) -> StructuredToolResult:
        if (
            isinstance(error, requests.exceptions.HTTPError)
            and error.response is not None
        ):
            body = self._toolset._redact(
                (error.response.text or "").strip(),
                self._toolset.mattermost_config.bot_token,
            )
            detail = f"HTTP {error.response.status_code}: {body[:500]}"
        else:
            detail = self._toolset._safe_error_text(error)
        return StructuredToolResult(
            status=StructuredToolResultStatus.ERROR,
            error=f"Mattermost {action} failed: {detail}",
            params=params,
        )

    def _posts_result(
        self,
        params: dict,
        posts: List[Dict[str, Any]],
        limit: int,
        searched: str,
        truncated: bool = False,
    ) -> StructuredToolResult:
        normalized = self._toolset._normalize_posts(posts)[:limit]
        if not normalized:
            return StructuredToolResult(
                status=StructuredToolResultStatus.NO_DATA,
                data={"posts": [], "note": f"No messages found for {searched}."},
                params=params,
            )
        data: Dict[str, Any] = {"posts": normalized, "count": len(normalized)}
        if truncated:
            data["truncated"] = True
            data["note"] = (
                "More messages exist beyond the returned limit; "
                "increase limit (up to the toolset cap) to see more."
            )
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS,
            data=data,
            params=params,
        )

    def _since_ms_or_error(
        self, params: dict
    ) -> Tuple[Optional[int], Optional[StructuredToolResult]]:
        try:
            return self._toolset._since_ms(params.get("since_hours")), None
        except ValueError as e:
            return None, StructuredToolResult(
                status=StructuredToolResultStatus.ERROR,
                error=self._toolset._safe_error_text(e),
                params=params,
            )


_LIMIT_PARAM = ToolParameter(
    description="Maximum number of messages to return (default 20, capped by toolset config)",
    type="integer",
    required=False,
)
_SINCE_PARAM = ToolParameter(
    description="Only return messages from the last N hours (time-window filter)",
    type="number",
    required=False,
)


class SearchMessages(BaseMattermostTool):
    def __init__(self, toolset: MattermostToolset):
        super().__init__(
            toolset=toolset,
            name="mattermost_search_messages",
            description=(
                "Search Mattermost messages across the channels the bot is a "
                "member of. Use to find previous incidents, decisions and "
                "runbook links mentioned in team chat. Supports Mattermost "
                "search modifiers in the query, e.g. 'in:channel-name', "
                "'from:username', 'before:2026-01-01', 'after:2026-01-01'."
            ),
            parameters={
                "query": ToolParameter(
                    description="Search terms, optionally with Mattermost modifiers (in:, from:, before:, after:)",
                    type="string",
                    required=True,
                ),
                "limit": _LIMIT_PARAM,
                "since_hours": _SINCE_PARAM,
            },
        )

    def _invoke(self, params: dict, context: ToolInvokeContext) -> StructuredToolResult:
        query = params["query"]
        limit = self._toolset._effective_limit(params.get("limit"))
        since_ms, error = self._since_ms_or_error(params)
        if error is not None:
            return error
        try:
            posts: List[Dict[str, Any]] = []
            seen_ids = set()
            for team_id in self._toolset._team_ids():
                # Page through results: allowlist/time filtering happens
                # client-side, so a first page full of blocked-channel
                # matches must not hide allowed matches on later pages.
                # Bounded pages + repeated-page detection keep this safe on
                # backends that ignore pagination and return everything.
                for page in range(5):
                    data = self._toolset._api_request(
                        "POST",
                        f"/teams/{team_id}/posts/search",
                        json_body={
                            "terms": query,
                            "is_or_search": False,
                            "page": page,
                            "per_page": _API_MAX_PER_PAGE,
                        },
                    )
                    page_posts = self._toolset._posts_from_response(data)
                    new_posts = [
                        post for post in page_posts if post.get("id") not in seen_ids
                    ]
                    if not new_posts:
                        break
                    seen_ids.update(post.get("id") for post in new_posts)
                    posts.extend(new_posts)
                    usable = [
                        post
                        for post in posts
                        if self._toolset._is_channel_allowed(post.get("channel_id", ""))
                        and (
                            since_ms is None or (post.get("create_at") or 0) >= since_ms
                        )
                    ]
                    if len(usable) >= limit or len(page_posts) < _API_MAX_PER_PAGE:
                        break
        except Exception as e:
            return self._error_result(params, f"search for '{query}'", e)

        if since_ms is not None:
            posts = [p for p in posts if (p.get("create_at") or 0) >= since_ms]
        posts.sort(key=lambda p: p.get("create_at") or 0, reverse=True)
        return self._posts_result(params, posts, limit, f"search '{query}'")

    def get_parameterized_one_liner(self, params: Dict) -> str:
        return f"{toolset_name_for_one_liner(self._toolset.name)}: Search '{params.get('query', '')}'"


class GetChannelHistory(BaseMattermostTool):
    def __init__(self, toolset: MattermostToolset):
        super().__init__(
            toolset=toolset,
            name="mattermost_get_channel_history",
            description=(
                "Read recent message history from a Mattermost channel by "
                "channel ID (use mattermost_list_channels to discover IDs). "
                "Returns newest messages first."
            ),
            parameters={
                "channel_id": ToolParameter(
                    description="Mattermost channel ID, from mattermost_list_channels or a previous search result. Never guess IDs.",
                    type="string",
                    required=True,
                ),
                "limit": _LIMIT_PARAM,
                "since_hours": _SINCE_PARAM,
            },
        )

    def _invoke(self, params: dict, context: ToolInvokeContext) -> StructuredToolResult:
        channel_id = params["channel_id"]
        if not self._toolset._is_channel_allowed(channel_id):
            return StructuredToolResult(
                status=StructuredToolResultStatus.ERROR,
                error=(
                    f"Channel {channel_id} is not in the Mattermost channel "
                    "allowlist configured for this toolset."
                ),
                params=params,
            )
        limit = self._toolset._effective_limit(params.get("limit"))
        since_ms, error = self._since_ms_or_error(params)
        if error is not None:
            return error
        # Do not pass the API "since" parameter: GetPostsSince selects up
        # to 1,000 updated posts without a guaranteed order, which can
        # silently omit recent messages in busy channels. Fetch the
        # latest posts and apply the time window locally instead.
        query_params: Dict[str, Any] = {"page": 0, "per_page": limit}
        try:
            data = self._toolset._api_request(
                "GET", f"/channels/{channel_id}/posts", params=query_params
            )
        except Exception as e:
            return self._error_result(params, f"history for channel {channel_id}", e)
        posts = self._toolset._posts_from_response(data)
        if since_ms is not None:
            posts = [p for p in posts if (p.get("create_at") or 0) >= since_ms]
        return self._posts_result(params, posts, limit, f"channel {channel_id}")

    def get_parameterized_one_liner(self, params: Dict) -> str:
        return f"{toolset_name_for_one_liner(self._toolset.name)}: History of channel {params.get('channel_id', '')}"


class GetThread(BaseMattermostTool):
    def __init__(self, toolset: MattermostToolset):
        super().__init__(
            toolset=toolset,
            name="mattermost_get_thread",
            description=(
                "Read a Mattermost thread: the root post and its replies, "
                "by root post ID from a previous search/history result."
            ),
            parameters={
                "post_id": ToolParameter(
                    description="Root post ID, from a previous mattermost tool result. Never guess IDs.",
                    type="string",
                    required=True,
                ),
                "limit": _LIMIT_PARAM,
            },
        )

    def _invoke(self, params: dict, context: ToolInvokeContext) -> StructuredToolResult:
        post_id = params["post_id"]
        limit = self._toolset._effective_limit(params.get("limit"))
        try:
            posts: List[Dict[str, Any]] = []
            seen_ids = set()
            cursor: Dict[str, Any] = {}
            page_size = max(1, min(limit, 50))
            # Page with fromPost/fromCreateAt + direction=down until we
            # have one post beyond the limit (to report truncation) or
            # the thread is exhausted. Bounded; repeated pages stop us.
            for _ in range(10):
                data = self._toolset._api_request(
                    "GET",
                    f"/posts/{post_id}/thread",
                    params={"perPage": page_size, **cursor},
                )
                page_posts = self._toolset._posts_from_response(data)
                new_posts = [
                    post for post in page_posts if post.get("id") not in seen_ids
                ]
                if not new_posts:
                    break
                seen_ids.update(post.get("id") for post in new_posts)
                posts.extend(new_posts)
                if len(posts) > limit or len(page_posts) < page_size:
                    break
                last = max(page_posts, key=lambda p: p.get("create_at") or 0)
                cursor = {
                    "direction": "down",
                    "fromPost": last.get("id"),
                    "fromCreateAt": last.get("create_at"),
                }
        except Exception as e:
            return self._error_result(params, f"thread {post_id}", e)
        # _normalize_posts drops posts outside the channel allowlist; if the
        # whole thread is filtered out, say so instead of returning empty.
        if posts and not any(
            self._toolset._is_channel_allowed(p.get("channel_id", "")) for p in posts
        ):
            return StructuredToolResult(
                status=StructuredToolResultStatus.ERROR,
                error=(
                    "This thread's channel is not in the Mattermost channel "
                    "allowlist configured for this toolset."
                ),
                params=params,
            )
        posts.sort(key=lambda p: p.get("create_at") or 0)
        truncated = len(posts) > limit
        return self._posts_result(
            params, posts, limit, f"thread {post_id}", truncated=truncated
        )

    def get_parameterized_one_liner(self, params: Dict) -> str:
        return f"{toolset_name_for_one_liner(self._toolset.name)}: Thread {params.get('post_id', '')}"


class ListChannels(BaseMattermostTool):
    def __init__(self, toolset: MattermostToolset):
        super().__init__(
            toolset=toolset,
            name="mattermost_list_channels",
            description=(
                "List Mattermost channels the bot is a member of (and that "
                "pass the configured allowlist), with their IDs. Use to "
                "discover channel IDs for mattermost_get_channel_history."
            ),
            parameters={},
        )

    def _invoke(self, params: dict, context: ToolInvokeContext) -> StructuredToolResult:
        try:
            channels: List[Dict[str, Any]] = []
            for team_id in self._toolset._team_ids():
                data = self._toolset._api_request(
                    "GET", f"/users/me/teams/{team_id}/channels"
                )
                for channel in data if isinstance(data, list) else []:
                    if not self._toolset._is_channel_allowed(channel.get("id", "")):
                        continue
                    channels.append(
                        {
                            "id": channel.get("id"),
                            "team_id": channel.get("team_id"),
                            "name": channel.get("name"),
                            "display_name": channel.get("display_name"),
                            "type": channel.get("type"),
                        }
                    )
        except Exception as e:
            return self._error_result(params, "list channels", e)
        if not channels:
            return StructuredToolResult(
                status=StructuredToolResultStatus.NO_DATA,
                data={
                    "channels": [],
                    "note": "The bot is not a member of any (allowlisted) channels.",
                },
                params=params,
            )
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS,
            data={"channels": channels, "count": len(channels)},
            params=params,
        )

    def get_parameterized_one_liner(self, params: Dict) -> str:
        return f"{toolset_name_for_one_liner(self._toolset.name)}: List channels"
