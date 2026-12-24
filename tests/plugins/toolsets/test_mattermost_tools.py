import json
import time

import pytest
import responses

from holmes.core.tools import StructuredToolResultStatus, ToolInvokeContext
from holmes.plugins.toolsets.mattermost.mattermost import (
    MattermostConfig,
    MattermostToolset,
)
from holmes.plugins.toolsets.multi_instance import multi_instance

BASE = "https://mattermost.example.com/api/v4"
TEAM_ID = "team1"
CHANNEL_ID = "chan1"
OTHER_CHANNEL_ID = "chan2"


def make_post(post_id, channel_id=CHANNEL_ID, message="hello", hours_ago=1, root_id=""):
    return {
        "id": post_id,
        "channel_id": channel_id,
        "user_id": "user1",
        "message": message,
        "create_at": int((time.time() - hours_ago * 3600) * 1000),
        "root_id": root_id,
    }


def posts_response(posts):
    return {
        "order": [p["id"] for p in posts],
        "posts": {p["id"]: p for p in posts},
    }


@pytest.fixture()
def toolset():
    ts = MattermostToolset()
    ts.config = MattermostConfig(
        api_url="https://mattermost.example.com/",
        bot_token="test-bot-token",
        team_id=TEAM_ID,
    )
    return ts


@pytest.fixture()
def context():
    return ToolInvokeContext.model_construct(
        llm=None, max_token_count=1000, tool_call_id="test", tool_name="test"
    )


def add_username_mock(rsps):
    rsps.add(
        responses.POST,
        f"{BASE}/users/ids",
        json=[{"id": "user1", "username": "alice"}],
        status=200,
    )


def add_channel_list_mock(rsps, team_id=TEAM_ID, channels=None):
    # Allowlisted search first resolves the bot's member channels so it
    # can scope the search per channel (database-backend 100 cap).
    if channels is None:
        channels = [
            {
                "id": CHANNEL_ID,
                "team_id": team_id,
                "name": "incidents",
                "display_name": "Incidents",
                "type": "O",
            }
        ]
    rsps.add(
        responses.GET,
        f"{BASE}/users/me/teams/{team_id}/channels",
        json=channels,
        status=200,
    )


class TestConfig:
    def test_trailing_slash_stripped(self):
        config = MattermostConfig(
            api_url="https://mattermost.example.com/", bot_token="t"
        )
        assert config.api_url == "https://mattermost.example.com"

    def test_bot_token_trailing_newline_stripped(self):
        config = MattermostConfig(
            api_url="https://mattermost.example.com", bot_token="secret-token\n"
        )
        assert config.bot_token == "secret-token"

    def test_bot_token_with_internal_whitespace_rejected_without_leak(self):
        ts = MattermostToolset()
        ok, msg = ts.prerequisites_callable(
            {
                "api_url": "https://mattermost.example.com",
                "bot_token": "secret token value",
            }
        )
        assert ok is False
        assert "secret" not in msg

    def test_http_public_host_rejected(self):
        with pytest.raises(Exception):
            MattermostConfig(api_url="http://mattermost.example.com", bot_token="t")

    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:8065",
            "http://127.0.0.1:8065",
            "http://[::1]:8065",
            "https://mattermost.example.com",
        ],
    )
    def test_http_loopback_and_https_allowed_without_opt_in(self, url):
        assert MattermostConfig(api_url=url, bot_token="t").api_url == url

    @pytest.mark.parametrize(
        "url",
        [
            # A hostname cannot prove it resolves privately, and a
            # private-IP literal still sends the token in plaintext over
            # the LAN: both need the explicit operator opt-in.
            "http://10.0.0.5:8065",
            "http://192.168.1.10:8065",
            "http://mattermost.internal:8065",
            "http://mattermost.local:8065",
            "http://mattermost:8065",
            "http://mattermost.example.com",
        ],
    )
    def test_http_beyond_loopback_requires_opt_in(self, url):
        with pytest.raises(Exception, match="allow_insecure_http"):
            MattermostConfig(api_url=url, bot_token="t")
        config = MattermostConfig(api_url=url, bot_token="t", allow_insecure_http=True)
        assert config.api_url == url

    @pytest.mark.parametrize(
        "url",
        [
            "https://user:secretpass@mattermost.example.com",
            "https://user@mattermost.example.com",
        ],
    )
    def test_api_url_userinfo_rejected_without_leak(self, url):
        ts = MattermostToolset()
        ok, msg = ts.prerequisites_callable(
            {"api_url": url, "bot_token": "test-bot-token"}
        )
        assert ok is False
        assert "username or password" in msg
        assert "secretpass" not in msg
        assert "user@" not in msg

    @pytest.mark.parametrize(
        "entry", ["town-square", "#incidents", "Incidents Channel", "", "  "]
    )
    def test_channel_allowlist_names_rejected(self, entry):
        with pytest.raises(Exception, match="channel IDs"):
            MattermostConfig(
                api_url="https://mattermost.example.com",
                bot_token="t",
                channel_allowlist=[entry],
            )

    def test_channel_allowlist_ids_stripped_and_deduped(self):
        config = MattermostConfig(
            api_url="https://mattermost.example.com",
            bot_token="t",
            channel_allowlist=[" chan1 ", "chan1", "chan2"],
        )
        assert config.channel_allowlist == ["chan1", "chan2"]

    def test_max_results_bounds(self):
        with pytest.raises(Exception):
            MattermostConfig(api_url="https://x", bot_token="t", max_results=0)


class TestPrerequisites:
    def test_health_check_ok(self):
        ts = MattermostToolset()
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/users/me",
                json={"id": "bot1", "username": "holmes-bot"},
                status=200,
            )
            ok, msg = ts.prerequisites_callable(
                {
                    "api_url": "https://mattermost.example.com",
                    "bot_token": "test-bot-token",
                }
            )
            # Bot token sent as Bearer auth, never in the URL
            assert (
                rsps.calls[0].request.headers["Authorization"]
                == "Bearer test-bot-token"
            )
            assert "test-bot-token" not in rsps.calls[0].request.url
        assert ok is True
        assert "holmes-bot" in msg

    def test_health_check_auth_failure(self):
        ts = MattermostToolset()
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/users/me",
                json={"message": "Invalid or expired session"},
                status=401,
            )
            ok, msg = ts.prerequisites_callable(
                {
                    "api_url": "https://mattermost.example.com",
                    "bot_token": "bad-token",
                }
            )
        assert ok is False
        assert "401" in msg
        assert "bad-token" not in msg

    def test_health_check_error_body_token_redacted(self):
        # A server/proxy echoing the credential in the error body must
        # not leak it into the health-check message.
        ts = MattermostToolset()
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/users/me",
                body="denied for Bearer <redacted> token=secret-token",
                status=401,
            )
            ok, msg = ts.prerequisites_callable(
                {
                    "api_url": "https://mattermost.example.com",
                    "bot_token": "secret-token",
                }
            )
        assert ok is False
        assert "401" in msg
        assert "secret-token" not in msg
        assert "[redacted]" in msg


class TestToolErrorRedaction:
    def test_tool_error_body_token_redacted(self, toolset, context):
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                body="echo: Bearer <redacted> test-bot-token",
                status=401,
            )
            result = toolset.tools[0]._invoke({"query": "hello"}, context)
        assert result.status == StructuredToolResultStatus.ERROR
        assert "401" in result.error
        assert "test-bot-token" not in result.error
        assert "[redacted]" in result.error


class TestSearchMessages:
    def test_search_returns_normalized_posts(self, toolset, context):
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response([make_post("p1", message="db is down")]),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "db down"}, context)
        assert result.status == StructuredToolResultStatus.SUCCESS
        post = result.data["posts"][0]
        assert post["message"] == "db is down"
        assert post["username"] == "alice"
        assert post["channel_id"] == CHANNEL_ID

    def test_search_allowlist_filters_results(self, toolset, context):
        toolset.config.channel_allowlist = [CHANNEL_ID]
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(rsps)
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response(
                    [
                        make_post("p1"),
                        make_post("p2", channel_id=OTHER_CHANNEL_ID, message="secret"),
                    ]
                ),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello"}, context)
        assert [p["id"] for p in result.data["posts"]] == ["p1"]

    def test_search_since_hours_filter(self, toolset, context):
        # No result cap masking the filter: assert exactly which posts the
        # time window keeps (hours avoid the cutoff boundary).
        posts = [make_post(f"p{i}", hours_ago=h) for i, h in enumerate([0, 1, 2, 5, 6])]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response(posts),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke(
                {"query": "hello", "since_hours": 3}, context
            )
        assert [p["id"] for p in result.data["posts"]] == ["p0", "p1", "p2"]

    def test_search_limit_cap(self, toolset, context):
        toolset.config.max_results = 2
        posts = [make_post(f"p{i}", hours_ago=i) for i in range(5)]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response(posts),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello", "limit": 100}, context)
        assert result.data["count"] == 2

    def test_search_since_hours_zero_is_empty_window(self, toolset, context):
        posts = [make_post("p1", hours_ago=1)]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response(posts),
                status=200,
            )
            result = toolset.tools[0]._invoke(
                {"query": "hello", "since_hours": 0}, context
            )
        assert result.status == StructuredToolResultStatus.NO_DATA

    def test_search_since_hours_negative_is_error(self, toolset, context):
        result = toolset.tools[0]._invoke(
            {"query": "hello", "since_hours": -1}, context
        )
        assert result.status == StructuredToolResultStatus.ERROR
        assert "since_hours" in result.error

    def test_search_pages_past_blocked_channel_results(self, toolset, context):
        # First page is full (200) of blocked-channel matches; allowed
        # matches on the next page must still be found.
        toolset.config.channel_allowlist = [CHANNEL_ID]
        blocked = [
            make_post(f"b{i}", channel_id=OTHER_CHANNEL_ID, message="secret")
            for i in range(200)
        ]
        allowed = [make_post("p1", message="allowed hit")]
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(rsps)
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response(blocked),
                status=200,
            )
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response(allowed),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello"}, context)
        assert [p["id"] for p in result.data["posts"]] == ["p1"]

    def test_search_no_results(self, toolset, context):
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response([]),
                status=200,
            )
            result = toolset.tools[0]._invoke({"query": "nothing"}, context)
        assert result.status == StructuredToolResultStatus.NO_DATA

    def test_search_api_error_is_detailed_without_token(self, toolset, context):
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json={"message": "You do not have the appropriate permissions"},
                status=403,
            )
            result = toolset.tools[0]._invoke({"query": "hello"}, context)
        assert result.status == StructuredToolResultStatus.ERROR
        assert "403" in result.error
        assert "test-bot-token" not in result.error


class TestChannelHistory:
    def test_history(self, toolset, context):
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/channels/{CHANNEL_ID}/posts",
                json=posts_response([make_post("p2"), make_post("p1")]),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[1]._invoke({"channel_id": CHANNEL_ID}, context)
        assert result.status == StructuredToolResultStatus.SUCCESS
        assert result.data["count"] == 2

    def test_history_blocked_by_allowlist_without_api_call(self, toolset, context):
        toolset.config.channel_allowlist = [CHANNEL_ID]
        with responses.RequestsMock() as rsps:
            result = toolset.tools[1]._invoke({"channel_id": OTHER_CHANNEL_ID}, context)
            assert len(rsps.calls) == 0
        assert result.status == StructuredToolResultStatus.ERROR
        assert "allowlist" in result.error

    def test_history_does_not_send_since_param(self, toolset, context):
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/channels/{CHANNEL_ID}/posts",
                json=posts_response(
                    [make_post("p2", hours_ago=1), make_post("p1", hours_ago=10)]
                ),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[1]._invoke(
                {"channel_id": CHANNEL_ID, "since_hours": 3}, context
            )
            assert "since=" not in rsps.calls[0].request.url
        assert [p["id"] for p in result.data["posts"]] == ["p2"]


class TestThread:
    def test_thread_sorted_chronologically(self, toolset, context):
        root = make_post("p1", message="root", hours_ago=2)
        reply = make_post("p2", message="reply", hours_ago=1, root_id="p1")
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p1/thread",
                json=posts_response([reply, root]),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[2]._invoke({"post_id": "p1"}, context)
        assert [p["id"] for p in result.data["posts"]] == ["p1", "p2"]

    def test_thread_blocked_by_allowlist(self, toolset, context):
        toolset.config.channel_allowlist = [CHANNEL_ID]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p9/thread",
                json=posts_response([make_post("p9", channel_id=OTHER_CHANNEL_ID)]),
                status=200,
            )
            result = toolset.tools[2]._invoke({"post_id": "p9"}, context)
        assert result.status == StructuredToolResultStatus.ERROR
        assert "allowlist" not in result.error
        assert "not found or is not readable" in result.error

    @pytest.mark.parametrize("status", [403, 404])
    def test_thread_missing_or_inaccessible_indistinguishable_from_blocked(
        self, toolset, context, status
    ):
        # Probing a post ID must not reveal whether the thread exists in
        # a channel the caller may not read: missing, inaccessible and
        # allowlist-blocked all return the identical result.
        toolset.config.channel_allowlist = [CHANNEL_ID]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p9/thread",
                json={"message": "post not found / no permission"},
                status=status,
            )
            missing = toolset.tools[2]._invoke({"post_id": "p9"}, context)
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p9/thread",
                json=posts_response([make_post("p9", channel_id=OTHER_CHANNEL_ID)]),
                status=200,
            )
            blocked = toolset.tools[2]._invoke({"post_id": "p9"}, context)
        assert missing.status == blocked.status == StructuredToolResultStatus.ERROR
        assert missing.error == blocked.error


class TestThreadPaging:
    def test_thread_truncated_flag_when_more_replies_exist(self, toolset, context):
        posts = [make_post(f"p{i}", hours_ago=10 - i, root_id="p0") for i in range(5)]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p0/thread",
                json=posts_response(posts),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[2]._invoke({"post_id": "p0", "limit": 2}, context)
        assert result.data["count"] == 2
        assert result.data["truncated"] is True

    def test_thread_pages_with_cursor(self, toolset, context):
        # limit=2 -> page_size=2; first page full, tool must follow the
        # fromPost cursor to learn a third post exists (truncated).
        page1 = [
            make_post("p0", hours_ago=3),
            make_post("p1", hours_ago=2, root_id="p0"),
        ]
        page2 = [
            make_post("p1", hours_ago=2, root_id="p0"),
            make_post("p2", hours_ago=1, root_id="p0"),
        ]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p0/thread",
                json=posts_response(page1),
                status=200,
            )
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p0/thread",
                json=posts_response(page2),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[2]._invoke({"post_id": "p0", "limit": 2}, context)
            assert "fromPost=p1" in rsps.calls[1].request.url
            assert "direction=down" in rsps.calls[1].request.url
        assert [p["id"] for p in result.data["posts"]] == ["p0", "p1"]
        assert result.data["truncated"] is True


class TestListChannels:
    def test_list_channels_allowlist_filtered(self, toolset, context):
        toolset.config.channel_allowlist = [CHANNEL_ID]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/users/me/teams/{TEAM_ID}/channels",
                json=[
                    {
                        "id": CHANNEL_ID,
                        "team_id": TEAM_ID,
                        "name": "incidents",
                        "display_name": "Incidents",
                        "type": "O",
                    },
                    {
                        "id": OTHER_CHANNEL_ID,
                        "team_id": TEAM_ID,
                        "name": "random",
                        "display_name": "Random",
                        "type": "O",
                    },
                ],
                status=200,
            )
            result = toolset.tools[3]._invoke({}, context)
        assert [c["id"] for c in result.data["channels"]] == [CHANNEL_ID]


class TestTruncation:
    def test_long_message_truncated(self, toolset, context):
        toolset.config.max_message_chars = 100
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response([make_post("p1", message="x" * 500)]),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "x"}, context)
        post = result.data["posts"][0]
        assert post["message_truncated"] is True
        assert len(post["message"]) == 101  # 100 chars + ellipsis


class TestConfigHardening:
    @pytest.mark.parametrize(
        "url",
        [
            "http://[2606:4700:4700::1111]:8065",  # public IPv6, no dot
            "http://8.8.8.8:8065",
        ],
    )
    def test_http_public_ip_literals_rejected(self, url):
        with pytest.raises(Exception):
            MattermostConfig(api_url=url, bot_token="t")

    @pytest.mark.parametrize(
        "url",
        [
            "http://[fd00::1]:8065",
            "http://[fe80::1]:8065",
        ],
    )
    def test_private_ipv6_http_requires_opt_in(self, url):
        with pytest.raises(Exception, match="allow_insecure_http"):
            MattermostConfig(api_url=url, bot_token="t")
        config = MattermostConfig(api_url=url, bot_token="t", allow_insecure_http=True)
        assert config.api_url == url

    def test_https_public_ipv6_allowed(self):
        url = "https://[2606:4700:4700::1111]:8065"
        assert MattermostConfig(api_url=url, bot_token="t").api_url == url

    def test_malformed_api_url_returns_error_not_exception(self):
        ts = MattermostToolset()
        ok, msg = ts.prerequisites_callable(
            {"api_url": "https://[::1", "bot_token": "test-bot-token"}
        )
        assert ok is False
        assert "Invalid Mattermost configuration" in msg
        assert "test-bot-token" not in msg

    @pytest.mark.parametrize(
        "token",
        ["abc\ndefsecret", "A" * 100 + " " + "B" * 100],
    )
    def test_rejected_token_value_not_echoed_escaped_or_truncated(self, token):
        ts = MattermostToolset()
        ok, msg = ts.prerequisites_callable(
            {"api_url": "https://mattermost.example.com", "bot_token": token}
        )
        assert ok is False
        assert "bot_token" in msg
        assert "defsecret" not in msg
        assert "AAAA" not in msg
        assert "BBBB" not in msg


class TestMultiInstanceCredentialPairing:
    def test_url_only_override_does_not_inherit_bot_token(self):
        wrapper = multi_instance(MattermostToolset)
        with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
            rsps.add(
                responses.GET,
                "https://other.example.com/api/v4/users/me",
                json={"id": "bot1", "username": "holmes-bot"},
                status=200,
            )
            ok, msg = wrapper.prerequisites_callable(
                {
                    "api_url": "https://mattermost.example.com",
                    "bot_token": "shared-secret-token",
                    "instances": [
                        {"name": "other", "api_url": "https://other.example.com"}
                    ],
                }
            )
            # The inherited token must never be sent to the other server.
            assert len(rsps.calls) == 0
        assert ok is False
        assert "bot_token" in msg
        assert "shared-secret-token" not in msg

    def test_token_only_override_does_not_inherit_api_url(self):
        wrapper = multi_instance(MattermostToolset)
        with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/users/me",
                json={"id": "bot1", "username": "holmes-bot"},
                status=200,
            )
            ok, msg = wrapper.prerequisites_callable(
                {
                    "api_url": "https://mattermost.example.com",
                    "bot_token": "shared-secret-token",
                    "instances": [{"name": "other", "bot_token": "other-token"}],
                }
            )
            assert len(rsps.calls) == 0
        assert ok is False
        assert "api_url" in msg
        assert "other-token" not in msg

    def test_instance_setting_both_url_and_token_works(self):
        wrapper = multi_instance(MattermostToolset)
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                "https://other.example.com/api/v4/users/me",
                json={"id": "bot1", "username": "holmes-bot"},
                status=200,
            )
            ok, msg = wrapper.prerequisites_callable(
                {
                    "channel_allowlist": [CHANNEL_ID],
                    "instances": [
                        {
                            "name": "other",
                            "api_url": "https://other.example.com",
                            "bot_token": "other-token",
                        }
                    ],
                }
            )
            assert (
                rsps.calls[0].request.headers["Authorization"] == "Bearer other-token"
            )
        assert ok is True

    def test_insecure_http_opt_in_not_inherited_by_other_instance(self):
        wrapper = multi_instance(MattermostToolset)
        with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
            rsps.add(
                responses.GET,
                "http://other.internal:8065/api/v4/users/me",
                json={"id": "bot1", "username": "holmes-bot"},
                status=200,
            )
            ok, msg = wrapper.prerequisites_callable(
                {
                    "api_url": "http://mattermost.internal:8065",
                    "bot_token": "shared-secret-token",
                    "allow_insecure_http": True,
                    "instances": [
                        {
                            "name": "other",
                            "api_url": "http://other.internal:8065",
                            "bot_token": "other-token",
                        }
                    ],
                }
            )
            # The plaintext opt-in was granted for the global endpoint
            # only; the other instance must opt in explicitly itself.
            assert len(rsps.calls) == 0
        assert ok is False
        assert "allow_insecure_http" in msg


class TestSearchIncomplete:
    def _blocked_page(self, prefix):
        return [
            make_post(f"{prefix}{i}", channel_id=OTHER_CHANNEL_ID, message="secret")
            for i in range(200)
        ]

    def test_search_budget_exhausted_no_data_reports_incomplete(self, toolset, context):
        toolset.config.channel_allowlist = [CHANNEL_ID]
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(rsps)
            for page in range(5):
                rsps.add(
                    responses.POST,
                    f"{BASE}/teams/{TEAM_ID}/posts/search",
                    json=posts_response(self._blocked_page(f"b{page}-")),
                    status=200,
                )
            result = toolset.tools[0]._invoke({"query": "hello"}, context)
            assert len(rsps.calls) == 6  # channel listing + 5 search pages
        assert result.status == StructuredToolResultStatus.NO_DATA
        assert "incomplete" in result.data["note"]

    def test_search_budget_exhausted_with_results_reports_incomplete(
        self, toolset, context
    ):
        toolset.config.channel_allowlist = [CHANNEL_ID]
        first = [make_post("p1", message="allowed hit")] + self._blocked_page("b0-")[
            :199
        ]
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(rsps)
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response(first),
                status=200,
            )
            for page in range(1, 5):
                rsps.add(
                    responses.POST,
                    f"{BASE}/teams/{TEAM_ID}/posts/search",
                    json=posts_response(self._blocked_page(f"b{page}-")),
                    status=200,
                )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello"}, context)
        assert result.status == StructuredToolResultStatus.SUCCESS
        assert [p["id"] for p in result.data["posts"]] == ["p1"]
        assert result.data["incomplete"] is True
        assert "incomplete" in result.data["note"]

    def test_search_usable_count_is_per_team(self, toolset, context):
        # Team 1 fills the limit with older posts; team 2's first page is
        # all blocked, but a newer allowed match sits on its second page
        # and must still be found (and sort first).
        toolset.config.team_id = None
        toolset.config.channel_allowlist = [CHANNEL_ID]
        team1_posts = [make_post(f"t1-{i}", hours_ago=10 + i) for i in range(20)]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/users/me/teams",
                json=[{"id": "team1"}, {"id": "team2"}],
                status=200,
            )
            add_channel_list_mock(rsps, team_id="team1")
            add_channel_list_mock(rsps, team_id="team2")
            rsps.add(
                responses.POST,
                f"{BASE}/teams/team1/posts/search",
                json=posts_response(team1_posts),
                status=200,
            )
            rsps.add(
                responses.POST,
                f"{BASE}/teams/team2/posts/search",
                json=posts_response(self._blocked_page("t2b-")),
                status=200,
            )
            rsps.add(
                responses.POST,
                f"{BASE}/teams/team2/posts/search",
                json=posts_response([make_post("t2-new", hours_ago=0)]),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello", "limit": 20}, context)
        assert result.data["posts"][0]["id"] == "t2-new"
        assert result.data["count"] == 20
        assert result.data["truncated"] is True


class TestThreadIncomplete:
    def test_thread_repeated_page_reports_incomplete(self, toolset, context):
        page = [make_post(f"p{i}", hours_ago=20 - i, root_id="p0") for i in range(10)]
        with responses.RequestsMock() as rsps:
            for _ in range(2):
                rsps.add(
                    responses.GET,
                    f"{BASE}/posts/p0/thread",
                    json=posts_response(page),
                    status=200,
                )
            add_username_mock(rsps)
            result = toolset.tools[2]._invoke({"post_id": "p0", "limit": 10}, context)
            assert "direction=down" in rsps.calls[0].request.url
        assert result.data["count"] == 10
        assert result.data["incomplete"] is True
        assert "incomplete" in result.data["note"]

    def test_thread_budget_exhausted_reports_incomplete(self, toolset, context):
        # limit=200 -> page_size=50; each later page adds only one new
        # post, so 10 pages end on budget, not exhaustion or truncation.
        toolset.config.max_results = 200
        first = [make_post(f"p{i}", hours_ago=100 - i, root_id="p0") for i in range(50)]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p0/thread",
                json=posts_response(first),
                status=200,
            )
            for page in range(9):
                posts = first[:49] + [
                    make_post(f"extra{page}", hours_ago=1, root_id="p0")
                ]
                rsps.add(
                    responses.GET,
                    f"{BASE}/posts/p0/thread",
                    json=posts_response(posts),
                    status=200,
                )
            add_username_mock(rsps)
            result = toolset.tools[2]._invoke({"post_id": "p0", "limit": 200}, context)
            assert len(rsps.calls) == 11  # 10 thread pages + usernames
        assert result.data["count"] == 59
        assert result.data["incomplete"] is True
        assert "truncated" not in result.data

    def test_thread_empty_page_is_exhausted_not_incomplete(self, toolset, context):
        page = [make_post(f"p{i}", hours_ago=20 - i, root_id="p0") for i in range(10)]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p0/thread",
                json=posts_response(page),
                status=200,
            )
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p0/thread",
                json=posts_response([]),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[2]._invoke({"post_id": "p0", "limit": 10}, context)
        assert result.data["count"] == 10
        assert "incomplete" not in result.data


class TestSearchDatabaseCap:
    """Mattermost's database search backend ignores per_page, returns at
    most the 100 newest matches, and returns nothing for page > 0
    (verified live on Team Edition 12.2.1)."""

    def test_allowlist_search_scopes_per_channel_past_db_cap(self, toolset, context):
        # 3 older allowed matches behind 250 newer blocked ones: a
        # team-wide search would return only the 100 newest (all
        # blocked) and silently report no data.
        toolset.config.channel_allowlist = [CHANNEL_ID]
        allowed = [make_post(f"a{i}", hours_ago=100 + i) for i in range(3)]
        blocked = [
            make_post(f"b{i}", channel_id=OTHER_CHANNEL_ID, hours_ago=i / 100)
            for i in range(250)
        ]
        seen_terms = []

        def search_callback(request):
            terms = json.loads(request.body)["terms"]
            seen_terms.append(terms)
            if "in:incidents" in terms:
                return (200, {}, json.dumps(posts_response(allowed)))
            # Simulate the database backend cap.
            return (200, {}, json.dumps(posts_response(blocked[:100])))

        with responses.RequestsMock() as rsps:
            add_channel_list_mock(rsps)
            rsps.add_callback(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                callback=search_callback,
                content_type="application/json",
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello"}, context)
        assert seen_terms == ["hello in:incidents"]
        assert [p["id"] for p in result.data["posts"]] == ["a0", "a1", "a2"]
        assert "incomplete" not in result.data

    def test_in_modifier_naming_only_blocked_channel_searches_nothing(
        self, toolset, context
    ):
        # in: is intersected with the allowlist: naming only a blocked
        # channel must not fall back to a team-wide search whose 100
        # cap blocked matches could fill. Nothing readable is in scope,
        # so NO_DATA here is exhaustive, not incomplete.
        toolset.config.channel_allowlist = [CHANNEL_ID]
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello in:secret-ops"}, context)
            assert len(rsps.calls) == 1  # channel listing only, no search
        assert result.status == StructuredToolResultStatus.NO_DATA
        assert "incomplete" not in result.data["note"]

    def test_db_cap_with_results_reports_incomplete(self, toolset, context):
        toolset.config.max_results = 200
        posts = [make_post(f"p{i}", hours_ago=i / 100) for i in range(100)]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response(posts),
                status=200,
            )
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response([]),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello", "limit": 200}, context)
        assert result.data["count"] == 100
        assert result.data["incomplete"] is True
        assert "truncated" not in result.data

    def test_db_cap_at_limit_reports_truncated(self, toolset, context):
        toolset.config.max_results = 200
        posts = [make_post(f"p{i}", hours_ago=i / 100) for i in range(100)]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response(posts),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello", "limit": 100}, context)
            assert len(rsps.calls) == 2  # one search page + usernames
        assert result.data["count"] == 100
        assert result.data["truncated"] is True
        assert "incomplete" not in result.data

    def test_in_modifier_query_scopes_per_allowlisted_channel(self, toolset, context):
        # in: naming an allowlisted channel keeps per-channel scoping
        # (modifier stripped, then re-applied per channel), so blocked
        # matches still cannot fill the database backend cap.
        toolset.config.channel_allowlist = [CHANNEL_ID]
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(rsps)
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response([make_post("p1")]),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello in:incidents"}, context)
            assert json.loads(rsps.calls[1].request.body)["terms"] == (
                "hello in:incidents"
            )
        assert [p["id"] for p in result.data["posts"]] == ["p1"]
        assert "incomplete" not in result.data

    def test_negated_in_modifier_excludes_allowlisted_channel(self, toolset, context):
        toolset.config.channel_allowlist = [CHANNEL_ID]
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello -in:incidents"}, context)
            assert len(rsps.calls) == 1  # channel listing only, no search
        assert result.status == StructuredToolResultStatus.NO_DATA

    def test_unnamed_allowlisted_channel_scoped_by_channel_id(self, toolset, context):
        # DM/group channels may lack a name usable with in:; scope them
        # by channel ID instead of a team-wide fallback whose cap
        # blocked matches could fill.
        toolset.config.channel_allowlist = [CHANNEL_ID]
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(
                rsps,
                channels=[
                    {"id": CHANNEL_ID, "team_id": TEAM_ID, "name": "", "type": "D"}
                ],
            )
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response([make_post("p1")]),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello"}, context)
            assert json.loads(rsps.calls[1].request.body)["terms"] == (
                f"hello in:{CHANNEL_ID}"
            )
        assert [p["id"] for p in result.data["posts"]] == ["p1"]

    def test_search_continues_past_100_when_backend_pages(self, toolset, context):
        # Elasticsearch-style backend: a 100-post page is not the end.
        toolset.config.max_results = 200
        first = [make_post(f"p{i}", hours_ago=i / 100) for i in range(100)]
        second = [make_post(f"q{i}", hours_ago=2 + i / 100) for i in range(5)]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response(first),
                status=200,
            )
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response(second),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[0]._invoke({"query": "hello", "limit": 200}, context)
        assert result.data["count"] == 105
        assert "incomplete" not in result.data


class TestThreadHasNext:
    def test_thread_limit1_root_only_has_next_false_not_incomplete(
        self, toolset, context
    ):
        # limit=1 -> page_size=1; the single root post fills the page,
        # but explicit has_next=false establishes exhaustion without a
        # cursor probe repeating the root.
        body = posts_response([make_post("p0")])
        body["has_next"] = False
        with responses.RequestsMock() as rsps:
            rsps.add(responses.GET, f"{BASE}/posts/p0/thread", json=body, status=200)
            add_username_mock(rsps)
            result = toolset.tools[2]._invoke({"post_id": "p0", "limit": 1}, context)
            assert len(rsps.calls) == 2  # one thread page + usernames
        assert result.data["count"] == 1
        assert "incomplete" not in result.data
        assert "truncated" not in result.data

    def test_thread_repeated_page_with_has_next_false_not_incomplete(
        self, toolset, context
    ):
        page = [make_post(f"p{i}", hours_ago=20 - i, root_id="p0") for i in range(10)]
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p0/thread",
                json=posts_response(page),
                status=200,
            )
            repeated = posts_response(page)
            repeated["has_next"] = False
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p0/thread",
                json=repeated,
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[2]._invoke({"post_id": "p0", "limit": 10}, context)
        assert result.data["count"] == 10
        assert "incomplete" not in result.data

    def test_thread_timestamp_tie_at_page_boundary_reports_incomplete(
        self, toolset, context
    ):
        # Full first page whose newest posts share one timestamp: unseen
        # posts may share it too and a create_at cursor could skip them
        # while the next page's has_next=false looks exhaustive.
        page = [make_post(f"p{i}", hours_ago=20 - i, root_id="p0") for i in range(9)]
        tie_at = page[-1]["create_at"]
        page.append(make_post("p9", root_id="p0"))
        page[-1]["create_at"] = tie_at
        tail = posts_response([make_post("p10", hours_ago=1, root_id="p0")])
        tail["has_next"] = False
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/posts/p0/thread",
                json=posts_response(page),
                status=200,
            )
            rsps.add(responses.GET, f"{BASE}/posts/p0/thread", json=tail, status=200)
            add_username_mock(rsps)
            result = toolset.tools[2]._invoke({"post_id": "p0", "limit": 10}, context)
        assert result.data["count"] == 10
        assert result.data["incomplete"] is True


class TestSearchUnmatchedAllowlist:
    def test_allowlist_entry_matching_no_member_channel_reports_incomplete(
        self, toolset, context
    ):
        # e.g. an allowlist entry that is not a real channel ID, or a
        # channel the bot was removed from: search must not silently
        # present NO_DATA as exhaustive.
        toolset.config.channel_allowlist = ["notarealchannelid"]
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(rsps)  # bot is only in CHANNEL_ID
            result = toolset.tools[0]._invoke({"query": "hello"}, context)
            assert len(rsps.calls) == 1  # channel listing only, no search
        assert result.status == StructuredToolResultStatus.NO_DATA
        assert "incomplete" in result.data["note"]


class TestFifthReview:
    def test_loopback_http_bypasses_proxy(self, monkeypatch):
        ts = MattermostToolset()
        ts.config = MattermostConfig(
            api_url="http://127.0.0.1:8065", bot_token="test-bot-token"
        )
        captured = {}

        class FakeResponse:
            def raise_for_status(self):
                pass

            def json(self):
                return {"id": "bot1", "username": "holmes-bot"}

        def fake_request(self, method, url, **kwargs):
            captured["trust_env"] = self.trust_env
            captured.update(kwargs)
            return FakeResponse()

        monkeypatch.setattr("requests.Session.request", fake_request)
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.com:8080")
        assert ts._api_request("GET", "/users/me")["username"] == "holmes-bot"
        assert captured["trust_env"] is False
        assert captured["proxies"] == {"http": None, "https": None}

    def test_verify_ssl_not_inherited_by_other_instance(self):
        from holmes.plugins.toolsets.multi_instance import _merge_instance_config

        merged = _merge_instance_config(
            {
                "api_url": "https://a.example.com",
                "bot_token": "token-a",
                "verify_ssl": False,
            },
            {"api_url": "https://b.example.com", "bot_token": "token-b"},
        )
        assert "verify_ssl" not in merged

    def _allowlisted_toolset(self):
        ts = MattermostToolset()
        ts.config = MattermostConfig(
            api_url="https://mattermost.example.com",
            bot_token="test-bot-token",
            team_id=TEAM_ID,
            channel_allowlist=[CHANNEL_ID],
        )
        return ts

    def test_quoted_in_is_literal_not_modifier(self, context):
        ts = self._allowlisted_toolset()
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(rsps)
            rsps.add(
                responses.POST,
                f"{BASE}/teams/{TEAM_ID}/posts/search",
                json=posts_response([make_post("p1")]),
                status=200,
            )
            add_username_mock(rsps)
            result = ts.tools[0]._invoke(
                {"query": '"failure in:parser" outage'}, context
            )
            search_body = json.loads(rsps.calls[1].request.body)
        assert result.status == StructuredToolResultStatus.SUCCESS
        assert '"failure in:parser"' in search_body["terms"]
        assert "in:incidents" in search_body["terms"]

    @pytest.mark.parametrize(
        "query,expect_search",
        [("outage in:~incidents", True), ("outage -in:~incidents", False)],
    )
    def test_tilde_channel_handle_normalized(self, context, query, expect_search):
        ts = self._allowlisted_toolset()
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(rsps)
            if expect_search:
                rsps.add(
                    responses.POST,
                    f"{BASE}/teams/{TEAM_ID}/posts/search",
                    json=posts_response([make_post("p1")]),
                    status=200,
                )
                add_username_mock(rsps)
            result = ts.tools[0]._invoke({"query": query}, context)
        if expect_search:
            assert result.status == StructuredToolResultStatus.SUCCESS
        else:
            assert result.status == StructuredToolResultStatus.NO_DATA

    @pytest.mark.parametrize(
        "query,expect_search",
        [("outage in:@alice", True), ("outage -in:@alice", False)],
    )
    def test_dm_selector_resolved_to_channel(self, context, query, expect_search):
        ts = MattermostToolset()
        ts.config = MattermostConfig(
            api_url="https://mattermost.example.com",
            bot_token="test-bot-token",
            team_id=TEAM_ID,
            channel_allowlist=["dm1"],
        )
        with responses.RequestsMock() as rsps:
            add_channel_list_mock(
                rsps,
                channels=[
                    {
                        "id": "dm1",
                        "team_id": "",
                        "name": "bot1__user1",
                        "display_name": "alice",
                        "type": "D",
                    }
                ],
            )
            rsps.add(
                responses.GET,
                f"{BASE}/users/me",
                json={"id": "bot1", "username": "holmes-bot"},
                status=200,
            )
            rsps.add(
                responses.POST,
                f"{BASE}/users/ids",
                json=[{"id": "user1", "username": "alice"}],
                status=200,
            )
            if expect_search:
                rsps.add(
                    responses.POST,
                    f"{BASE}/teams/{TEAM_ID}/posts/search",
                    json=posts_response([make_post("p1", channel_id="dm1")]),
                    status=200,
                )
                add_username_mock(rsps)
            result = ts.tools[0]._invoke({"query": query}, context)
            if expect_search:
                terms = [
                    json.loads(c.request.body)["terms"]
                    for c in rsps.calls
                    if c.request.url.endswith("/posts/search")
                ]
                assert terms and "in:dm1" in terms[0]
        if expect_search:
            assert result.status == StructuredToolResultStatus.SUCCESS
        else:
            assert result.status == StructuredToolResultStatus.NO_DATA


class TestSelfReview:
    def test_api_url_query_or_fragment_rejected(self):
        for url in (
            "https://mattermost.example.com?x=1",
            "https://mattermost.example.com#frag",
        ):
            with pytest.raises(Exception, match="query"):
                MattermostConfig(api_url=url, bot_token="t")

    def test_since_hours_inf_is_error_not_crash(self, toolset, context):
        result = toolset.tools[0]._invoke(
            {"query": "hello", "since_hours": float("inf")}, context
        )
        assert result.status == StructuredToolResultStatus.ERROR

    def test_history_reports_truncated(self, toolset, context):
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/channels/{CHANNEL_ID}/posts",
                json=posts_response([make_post(f"p{i}") for i in range(3)]),
                status=200,
            )
            add_username_mock(rsps)
            result = toolset.tools[1]._invoke(
                {"channel_id": CHANNEL_ID, "limit": 2}, context
            )
            assert "per_page=3" in rsps.calls[0].request.url
        assert result.data["truncated"] is True
        assert result.data["count"] == 2

    def test_list_channels_dedupes_across_teams(self, context):
        ts = MattermostToolset()
        ts.config = MattermostConfig(
            api_url="https://mattermost.example.com", bot_token="test-bot-token"
        )
        dm = {"id": "dm1", "team_id": "", "name": "a__b", "type": "D"}
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                f"{BASE}/users/me/teams",
                json=[{"id": "team1"}, {"id": "team2"}],
                status=200,
            )
            for team in ("team1", "team2"):
                rsps.add(
                    responses.GET,
                    f"{BASE}/users/me/teams/{team}/channels",
                    json=[dm],
                    status=200,
                )
            result = ts.tools[3]._invoke({}, context)
        assert result.data["count"] == 1

    def test_explicit_verify_ssl_false_supported_not_inherited(self):
        # Explicit per-instance opt-out stays supported...
        config = MattermostConfig(
            api_url="https://mattermost.example.com",
            bot_token="t",
            verify_ssl=False,
        )
        assert config.verify_ssl is False
        # ...but is not inherited by an instance with its own endpoint.
        from holmes.plugins.toolsets.multi_instance import _merge_instance_config

        merged = _merge_instance_config(
            {
                "api_url": "https://a.example.com",
                "bot_token": "token-a",
                "verify_ssl": False,
            },
            {"api_url": "https://b.example.com", "bot_token": "token-b"},
        )
        assert MattermostConfig(**merged).verify_ssl is True
        explicit = _merge_instance_config(
            {"api_url": "https://a.example.com", "bot_token": "token-a"},
            {
                "api_url": "https://b.example.com",
                "bot_token": "token-b",
                "verify_ssl": False,
            },
        )
        assert MattermostConfig(**explicit).verify_ssl is False

    def test_id_path_traversal_rejected(self, toolset, context):
        for tool, params in (
            (toolset.tools[1], {"channel_id": "../../../users"}),
            (toolset.tools[2], {"post_id": "../users?x="}),
        ):
            result = tool._invoke(params, context)
            assert result.status == StructuredToolResultStatus.ERROR

    def test_unknown_config_key_fails_closed(self):
        ts = MattermostToolset()
        ok, msg = ts.prerequisites_callable(
            {
                "api_url": "https://mattermost.example.com",
                "bot_token": "test-bot-token",
                "channel_allow_list": ["chan1"],
            }
        )
        assert ok is False
        assert "channel_allow_list" in msg
