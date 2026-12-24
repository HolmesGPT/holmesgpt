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
from pydantic import Field, ValidationError, field_validator, model_validator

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

# Mattermost's database search backend (used when Elasticsearch is not
# configured, the default for Team Edition) ignores per_page and
# hard-caps search at the 100 newest matches; page > 0 returns nothing
# (verified live against Team Edition 12.2.1). A search page of exactly
# this size therefore does not establish that results are exhausted.
_DB_SEARCH_CAP = 100

# in:/-in: modifiers in a user query. With a channel allowlist these are
# intersected with the allowlist (see SearchMessages) instead of falling
# back to a team-wide search, so blocked-channel matches cannot fill the
# database backend's 100-match cap and hide allowed matches.
_IN_MODIFIER_RE = re.compile(r"(?:^|\s)(-?)in:(\S+)", re.IGNORECASE)
_QUOTED_SPAN_RE = re.compile(r'"[^"]*"')


def _is_valid_id(value: Any) -> bool:
    """Mattermost IDs are alphanumeric; anything else in an ID slot is
    path traversal / query injection, not an ID."""
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]+", value))


def _normalize_channel_handle(handle: str) -> str:
    """Normalize an in:/-in: selector: Mattermost accepts ~channel and
    @user (DM) spellings; compare lowercased without the prefix."""
    return handle.strip().lower().lstrip("~@")


def _extract_in_modifiers(query: str) -> Tuple[set, set, str]:
    """Extract in:/-in: modifiers outside quoted phrases.

    A quoted phrase is literal search text: in "failure in:parser" the
    in: is part of the phrase, not a channel modifier, and must reach
    the server untouched. Returns (include, exclude, base_query) with
    handles normalized and unquoted modifiers removed from base_query.
    """
    include: set = set()
    exclude: set = set()
    parts: List[str] = []
    pos = 0
    for match in _QUOTED_SPAN_RE.finditer(query):
        segment = query[pos : match.start()]
        for negated, handle in _IN_MODIFIER_RE.findall(segment):
            (exclude if negated else include).add(_normalize_channel_handle(handle))
        parts.append(_IN_MODIFIER_RE.sub(" ", segment))
        parts.append(match.group(0))
        pos = match.end()
    segment = query[pos:]
    for negated, handle in _IN_MODIFIER_RE.findall(segment):
        (exclude if negated else include).add(_normalize_channel_handle(handle))
    parts.append(_IN_MODIFIER_RE.sub(" ", segment))
    return include, exclude, " ".join("".join(parts).split())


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
        le=20000,
        title="Max Message Characters",
        description="Messages longer than this are truncated before reaching the model.",
    )
    request_timeout_seconds: int = Field(
        default=30,
        ge=1,
        le=300,
        title="Request Timeout (seconds)",
        description="Timeout for Mattermost API requests.",
    )
    allow_insecure_http: bool = Field(
        default=False,
        title="Allow Insecure HTTP",
        description=(
            "Explicitly allow a plaintext http api_url beyond loopback. "
            "Only enable when the entire network path to Mattermost is a "
            "trusted private network (e.g. in-cluster service DNS): the "
            "bot token and message content are otherwise sent unencrypted, "
            "and a hostname alone cannot prove it resolves privately."
        ),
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
        try:
            _ = parsed.port
        except ValueError:
            raise ValueError("api_url has an invalid port")
        if value.endswith("/api/v4"):
            value = value[: -len("/api/v4")]
        if parsed.query or parsed.fragment:
            raise ValueError("api_url must not contain a query string or fragment")
        if parsed.username or parsed.password:
            # Credentials in the URL would be echoed in connection errors;
            # authentication is via bot_token only.
            raise ValueError(
                "api_url must not contain a username or password; "
                "use bot_token for authentication"
            )
        return value

    @model_validator(mode="after")
    def _validate_http_opt_in(self) -> "MattermostConfig":
        # A hostname cannot prove where it resolves: a bare service name
        # or *.internal name may resolve to a public address, which would
        # send the bot token in plaintext. Resolving at validation time
        # would not fix that (TOCTOU, and names may only resolve inside
        # the cluster), so plaintext http beyond loopback -- where the
        # destination provably stays on this host -- requires an explicit
        # operator opt-in asserting a trusted private network path.
        parsed = urlparse(self.api_url)
        if (
            parsed.scheme == "http"
            and not self.allow_insecure_http
            and not self._is_loopback_host(parsed.hostname or "")
        ):
            raise ValueError(
                "api_url uses plaintext http, which would send the bot "
                "token unencrypted; use https, or set "
                "allow_insecure_http=true only if the whole network path "
                "to Mattermost is a trusted private network"
            )
        return self

    @staticmethod
    def _is_loopback_host(hostname: str) -> bool:
        host = hostname.lower()
        if host == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    @field_validator("team_id")
    @classmethod
    def _validate_team_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        if not value or not (value.isascii() and value.isalnum()):
            raise ValueError("team_id must be a Mattermost team ID")
        return value

    @field_validator("channel_allowlist")
    @classmethod
    def _validate_channel_allowlist(cls, value: List[str]) -> List[str]:
        # Entries are matched against channel IDs. A channel *name*
        # (which may contain '-'/'_'/'.' or spaces) can never match an
        # ID and would silently exclude every channel, so reject
        # anything that cannot be an ID instead of failing open-endedly
        # at search time. Length/charset beyond this is deliberately
        # not enforced: real IDs are alphanumeric, and a stricter shape
        # could reject IDs from imports or future Mattermost versions.
        cleaned: List[str] = []
        for entry in value:
            entry = entry.strip()
            if not entry or not (entry.isascii() and entry.isalnum()):
                raise ValueError(
                    "channel_allowlist entries must be channel IDs "
                    "(from mattermost_list_channels), not channel names"
                )
            if entry not in cleaned:
                cleaned.append(entry)
        return cleaned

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
            docs_url="https://holmesgpt.dev/latest/data-sources/builtin-toolsets/mattermost/",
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
            parsed_config = MattermostConfig(**config)
            unknown = sorted((parsed_config.model_extra or {}).keys())
            if unknown:
                # A typo like channel_allow_list would otherwise fail
                # open: every bot channel readable, no warning.
                return False, (
                    "Invalid Mattermost configuration: unknown keys "
                    f"{unknown}; check for typos (privacy controls such "
                    "as channel_allowlist only apply when spelled exactly)"
                )
            self.config = parsed_config
        except Exception as e:
            # Pydantic errors echo the offending input value (possibly the
            # bot token, escaped or truncated, so string redaction cannot
            # be relied on); report location + message only, never input.
            if isinstance(e, ValidationError):
                detail = "; ".join(
                    f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
                    for err in e.errors(include_url=False, include_input=False)
                )
            else:
                detail = "configuration could not be validated"
            detail = self._redact(detail, config.get("bot_token"))
            return False, f"Invalid Mattermost configuration: {detail}"
        return self._perform_health_check()

    def _perform_health_check(self) -> Tuple[bool, str]:
        try:
            me = self._api_request("GET", "/users/me", timeout=10)
            username = (
                me.get("username", "unknown") if isinstance(me, dict) else "unknown"
            )
            warning = ""
            if isinstance(me, dict) and me.get("is_bot") is False:
                warning = (
                    " WARNING: this token belongs to a regular user, not a "
                    "bot account; it can read everything that user can. "
                    "Use a bot token."
                )
            return (
                True,
                f"Mattermost API is accessible (bot user: {username}).{warning}",
            )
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
        kwargs: Dict[str, Any] = {}
        if self._direct_routing_required():
            # The loopback http exception assumes the token never leaves
            # this host; a deployment proxy (HTTP_PROXY etc.) would break
            # that assumption, so bypass proxies entirely for loopback.
            kwargs["proxies"] = {"http": None, "https": None}
            session = requests.Session()
            session.trust_env = False
            request_fn = session.request
        else:
            request_fn = requests.request
        response = request_fn(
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
            **kwargs,
        )
        response.raise_for_status()
        return response.json()

    def _direct_routing_required(self) -> bool:
        parsed = urlparse(self.mattermost_config.api_url)
        return parsed.scheme == "http" and MattermostConfig._is_loopback_host(
            parsed.hostname or ""
        )

    def _team_ids(self) -> List[str]:
        if self.mattermost_config.team_id:
            return [self.mattermost_config.team_id]
        teams = self._api_request("GET", "/users/me/teams")
        return [
            team["id"] for team in teams if isinstance(team, dict) and team.get("id")
        ]

    def _member_channels(self, team_id: str) -> List[Dict[str, Any]]:
        data = self._api_request("GET", f"/users/me/teams/{team_id}/channels")
        if not isinstance(data, list):
            return []
        return [channel for channel in data if isinstance(channel, dict)]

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
        hours = float(since_hours)
        if hours < 0 or hours != hours or hours == float("inf"):
            raise ValueError("since_hours must be a finite number >= 0")
        # since_hours=0 is an empty window (from now), not "no filter".
        return int((time.time() - hours * 3600) * 1000)

    def _normalize_posts(self, posts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Reduce raw Mattermost posts to the fields the model needs,
        applying allowlist, truncation, and username resolution."""
        allowed = [
            p
            for p in posts
            if isinstance(p, dict) and self._is_channel_allowed(p.get("channel_id", ""))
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
                    "type": post.get("type") or None,
                    "file_count": len(post.get("file_ids") or []),
                    "reply_count": post.get("reply_count"),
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
        incomplete: bool = False,
    ) -> StructuredToolResult:
        # Slice before normalizing so discarded posts cost no username
        # resolution or truncation work.
        allowed_posts = [
            p
            for p in posts
            if isinstance(p, dict)
            and self._toolset._is_channel_allowed(p.get("channel_id", ""))
        ]
        normalized = self._toolset._normalize_posts(allowed_posts[:limit])
        if not normalized:
            note = f"No messages found for {searched}."
            if incomplete or truncated:
                note += (
                    " Retrieval stopped before all matching messages were "
                    "checked, so this may be incomplete."
                )
            return StructuredToolResult(
                status=StructuredToolResultStatus.NO_DATA,
                data={"posts": [], "note": note},
                params=params,
            )
        data: Dict[str, Any] = {"posts": normalized, "count": len(normalized)}
        notes = []
        if truncated:
            data["truncated"] = True
            notes.append(
                "More messages exist beyond the returned limit; "
                "increase limit (up to the toolset cap) to see more."
            )
        if incomplete:
            data["incomplete"] = True
            notes.append(
                "Retrieval stopped before all matching messages were "
                "checked; results may be incomplete."
            )
        if notes:
            data["note"] = " ".join(notes)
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
            incomplete = False
            may_have_more = False
            allowlist = self._toolset.mattermost_config.channel_allowlist
            # With an allowlist, search each allowlisted channel
            # separately (in:<channel>): on the database search backend
            # a team-wide search returns only the 100 newest matches, so
            # newer matches in blocked channels could fill that cap and
            # silently hide older allowed matches. in:/-in: modifiers in
            # the user's query are intersected with the allowlist rather
            # than widening the search back to team-wide: an in: naming
            # only blocked channels searches nothing readable, and -in:
            # excludes that allowlisted channel. DM/group channels
            # without a usable name are scoped by channel ID, which in:
            # also accepts, so no team-wide fallback scope is needed.
            scope_per_channel = bool(allowlist)
            include_handles = set()
            exclude_handles = set()
            base_query = query
            if scope_per_channel:
                include_handles, exclude_handles, base_query = _extract_in_modifiers(
                    query
                )
            matched_allowlist_ids = set()
            scoped_channel_ids = set()
            for team_id in self._toolset._team_ids():
                scopes = [query]
                if scope_per_channel:
                    scopes = []
                    member_channels = self._toolset._member_channels(team_id)
                    # Only resolve DM @user handles when a selector
                    # actually names one (avoids extra API calls).
                    dm_handles = (
                        self._dm_channel_handles(member_channels)
                        if any(handle for handle in include_handles | exclude_handles)
                        and "@" in query
                        else {}
                    )
                    for channel in member_channels:
                        if channel.get("id") not in allowlist:
                            continue
                        matched_allowlist_ids.add(channel.get("id"))
                        if channel.get("type") in ("D", "G"):
                            if channel.get("id") in scoped_channel_ids:
                                continue  # DM/group repeats across teams
                            scoped_channel_ids.add(channel.get("id"))
                        name = channel.get("name")
                        handles = {_normalize_channel_handle(str(channel.get("id")))}
                        if name:
                            handles.add(_normalize_channel_handle(str(name)))
                        # in:@alice selects the DM with alice; resolve it
                        # to this channel before allowlist intersection.
                        handles.update(dm_handles.get(str(channel.get("id")), set()))
                        if include_handles and not handles & include_handles:
                            continue
                        if handles & exclude_handles:
                            continue
                        # in: resolves named public/private channels by
                        # name and any channel (incl. DM/group) by ID.
                        handle = (
                            name
                            if name and channel.get("type") in ("O", "P", None)
                            else channel.get("id")
                        )
                        scopes.append(f"{base_query} in:{handle}".strip())
                    # No scopes: no allowlisted channel in this team is
                    # both readable and inside the query's in:/-in: scope.
                for terms in scopes:
                    try:
                        scope_incomplete, scope_more = self._search_scope(
                            team_id, terms, limit, since_ms, seen_ids, posts
                        )
                    except Exception:
                        if not posts:
                            raise
                        # Partial results beat discarding other scopes.
                        incomplete = True
                        continue
                    incomplete = incomplete or scope_incomplete
                    may_have_more = may_have_more or scope_more
            if scope_per_channel and matched_allowlist_ids != set(allowlist):
                # Some allowlisted channel was not among the bot's member
                # channels in any team (bot not a member, or an entry
                # that is not a real channel ID): its messages were not
                # searched, so do not present this as exhaustive.
                incomplete = True
        except Exception as e:
            return self._error_result(params, f"search for '{query}'", e)

        if since_ms is not None:
            posts = [p for p in posts if (p.get("create_at") or 0) >= since_ms]
        posts.sort(key=lambda p: p.get("create_at") or 0, reverse=True)
        usable_total = sum(
            1
            for post in posts
            if self._toolset._is_channel_allowed(post.get("channel_id", ""))
        )
        return self._posts_result(
            params,
            posts,
            limit,
            f"search '{query}'",
            truncated=usable_total > limit or may_have_more,
            incomplete=incomplete,
        )

    def _dm_channel_handles(self, channels: List[Dict[str, Any]]) -> Dict[str, set]:
        """Map DM channel ID -> {@username} handles for in:@user selectors.

        A DM channel's name is "<user_id>__<other_user_id>"; the selector
        names the other party, so resolve that user ID to a username.
        """
        if not any(c.get("type") == "D" for c in channels):
            return {}
        # Identify the bot so the handle names the other party, not us.
        try:
            me = self._toolset._api_request("GET", "/users/me")
            bot_id = me.get("id") if isinstance(me, dict) else None
        except Exception:
            bot_id = None
        other_ids: Dict[str, str] = {}
        for channel in channels:
            if channel.get("type") != "D" or not channel.get("id"):
                continue
            parts = str(channel.get("name") or "").split("__")
            if len(parts) != 2:
                continue
            others = [part for part in parts if part != bot_id]
            if others:
                other_ids[str(channel["id"])] = others[0]
        usernames = self._toolset._resolve_usernames(list(other_ids.values()))
        return {
            channel_id: {_normalize_channel_handle(usernames[user_id])}
            for channel_id, user_id in other_ids.items()
            if usernames.get(user_id)
        }

    def _search_scope(
        self,
        team_id: str,
        terms: str,
        limit: int,
        since_ms: Optional[int],
        seen_ids: set,
        posts: List[Dict[str, Any]],
    ) -> Tuple[bool, bool]:
        """Page through one search scope, appending new posts.

        Returns (incomplete, may_have_more): incomplete when exhaustion
        was not established while fewer than ``limit`` usable posts were
        found; may_have_more when exactly ``limit`` usable posts were
        found on a full/capped page, so more may exist beyond the limit.
        Usable posts are counted per scope: an earlier scope filling the
        limit must not stop a later scope after its first (possibly
        all-blocked) page and hide newer allowed matches.
        """
        scope_posts: List[Dict[str, Any]] = []
        previous_page_size = 0
        # Bounded pages + repeated-page detection keep this safe on
        # backends that ignore pagination.
        for page in range(5):
            data = self._toolset._api_request(
                "POST",
                f"/teams/{team_id}/posts/search",
                json_body={
                    "terms": terms,
                    "is_or_search": False,
                    "page": page,
                    "per_page": _API_MAX_PER_PAGE,
                },
            )
            page_posts = self._toolset._posts_from_response(data)
            new_posts = [post for post in page_posts if post.get("id") not in seen_ids]
            if not new_posts:
                if page_posts:
                    # A repeated full/capped page means paging is not
                    # advancing; exhaustion is not established. A short
                    # repeated page does establish it.
                    return len(page_posts) >= _DB_SEARCH_CAP, False
                # An empty page after an exactly cap-sized page is
                # ambiguous: the database backend returns empty pages
                # beyond page 0 even when more matches sit behind its
                # 100 cap, and exactly 100 total matches looks the
                # same. Report incomplete conservatively (a false
                # positive only when exactly 100 matches exist).
                return previous_page_size == _DB_SEARCH_CAP, False
            seen_ids.update(post.get("id") for post in new_posts)
            posts.extend(new_posts)
            scope_posts.extend(new_posts)
            usable = [
                post
                for post in scope_posts
                if self._toolset._is_channel_allowed(post.get("channel_id", ""))
                and (since_ms is None or (post.get("create_at") or 0) >= since_ms)
            ]
            if len(usable) >= limit:
                # Truncation is already reported when usable > limit;
                # exactly at the limit on a full/capped page, more
                # matches may exist beyond what was returned.
                return False, len(usable) == limit and len(page_posts) in (
                    _DB_SEARCH_CAP,
                    _API_MAX_PER_PAGE,
                )
            if len(page_posts) not in (_DB_SEARCH_CAP, _API_MAX_PER_PAGE):
                # A short page (either backend) or an over-full page
                # (per_page ignored) establishes exhaustion.
                return False, False
            # Exactly 100 (possible database-backend cap) or a full
            # 200 page (Elasticsearch): probe the next page.
            previous_page_size = len(page_posts)
        # Page budget exhausted on full/capped pages without reaching
        # the limit: unchecked matches may remain.
        return True, False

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
        if not _is_valid_id(channel_id):
            return StructuredToolResult(
                status=StructuredToolResultStatus.ERROR,
                error="channel_id must be a Mattermost channel ID from mattermost_list_channels.",
                params=params,
            )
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
        # Fetch one extra post (API cap permitting) so truncation is
        # reported instead of silently presenting a full page as all.
        query_params: Dict[str, Any] = {
            "page": 0,
            "per_page": min(limit + 1, _API_MAX_PER_PAGE),
        }
        try:
            data = self._toolset._api_request(
                "GET", f"/channels/{channel_id}/posts", params=query_params
            )
        except Exception as e:
            return self._error_result(params, f"history for channel {channel_id}", e)
        posts = self._toolset._posts_from_response(data)
        truncated = len(posts) > limit
        if since_ms is not None:
            posts = [p for p in posts if (p.get("create_at") or 0) >= since_ms]
        return self._posts_result(
            params, posts, limit, f"channel {channel_id}", truncated=truncated
        )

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
        if not _is_valid_id(post_id):
            return StructuredToolResult(
                status=StructuredToolResultStatus.ERROR,
                error="post_id must be a Mattermost post ID from a previous tool result.",
                params=params,
            )
        limit = self._toolset._effective_limit(params.get("limit"))

        def unreadable() -> StructuredToolResult:
            # One indistinguishable result for a thread that does not
            # exist, is not accessible to the bot, or is excluded by the
            # channel allowlist, so probing post IDs cannot confirm that
            # a thread exists in a channel the caller may not read.
            return StructuredToolResult(
                status=StructuredToolResultStatus.ERROR,
                error=(
                    f"Thread {post_id} was not found or is not readable "
                    "by this toolset."
                ),
                params=params,
            )

        try:
            posts: List[Dict[str, Any]] = []
            seen_ids = set()
            # direction=down is the documented server default; send it
            # explicitly so the first page is the earliest page and the
            # fromPost cursor then advances toward newer replies.
            cursor: Dict[str, Any] = {"direction": "down"}
            page_size = max(1, min(limit, 50))
            incomplete = False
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
                # An explicit has_next=false establishes exhaustion even
                # on a full or repeated page (e.g. limit=1 root-only
                # thread, where the cursor page repeats the root).
                has_next = data.get("has_next") if isinstance(data, dict) else None
                new_posts = [
                    post for post in page_posts if post.get("id") not in seen_ids
                ]
                if not new_posts:
                    # A repeated nonempty page does not establish that
                    # the thread is exhausted; an empty page does.
                    if page_posts and has_next is not False:
                        incomplete = True
                    break
                seen_ids.update(post.get("id") for post in new_posts)
                posts.extend(new_posts)
                if (
                    has_next is False
                    or len(posts) > limit
                    or len(page_posts) < page_size
                ):
                    break
                last = max(page_posts, key=lambda p: p.get("create_at") or 0)
                # Timestamp-tie boundary: if several posts on this full
                # page share the cursor timestamp, unseen posts may
                # share it too, and a create_at-based cursor can skip
                # them while a later has_next=false looks exhaustive.
                # fromPost may disambiguate server-side, but that is not
                # guaranteed, so report incomplete conservatively.
                if (
                    sum(
                        1
                        for p in page_posts
                        if (p.get("create_at") or 0) == (last.get("create_at") or 0)
                    )
                    > 1
                ):
                    incomplete = True
                cursor = {
                    "direction": "down",
                    "fromPost": last.get("id"),
                    "fromCreateAt": last.get("create_at"),
                }
            else:
                # Paging budget exhausted without establishing exhaustion.
                incomplete = True
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code in (403, 404):
                return unreadable()
            return self._error_result(params, f"thread {post_id}", e)
        except Exception as e:
            return self._error_result(params, f"thread {post_id}", e)
        if not posts or not any(
            self._toolset._is_channel_allowed(p.get("channel_id", "")) for p in posts
        ):
            return unreadable()
        posts.sort(key=lambda p: p.get("create_at") or 0)
        truncated = len(posts) > limit
        return self._posts_result(
            params,
            posts,
            limit,
            f"thread {post_id}",
            truncated=truncated,
            incomplete=incomplete,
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
            seen_channel_ids = set()
            for team_id in self._toolset._team_ids():
                for channel in self._toolset._member_channels(team_id):
                    if channel.get("id") in seen_channel_ids:
                        continue  # DM/group channels repeat across teams
                    seen_channel_ids.add(channel.get("id"))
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
        data: Dict[str, Any] = {
            "channels": channels[:200],
            "count": min(len(channels), 200),
        }
        if len(channels) > 200:
            data["truncated"] = True
            data["note"] = (
                f"Showing 200 of {len(channels)} channels; set team_id or "
                "channel_allowlist to narrow the list."
            )
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS,
            data=data,
            params=params,
        )

    def get_parameterized_one_liner(self, params: Dict) -> str:
        return f"{toolset_name_for_one_liner(self._toolset.name)}: List channels"
