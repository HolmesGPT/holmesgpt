import time

import pytest
import responses

from holmes.core.tools import StructuredToolResultStatus, ToolInvokeContext
from holmes.plugins.toolsets.mattermost.mattermost import (
    MattermostConfig,
    MattermostToolset,
)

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
            "http://10.0.0.5:8065",
            "http://192.168.1.10:8065",
            "http://mattermost.internal:8065",
            "http://mattermost:8065",
            "https://mattermost.example.com",
        ],
    )
    def test_http_private_hosts_and_https_allowed(self, url):
        assert MattermostConfig(api_url=url, bot_token="t").api_url == url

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
        assert "allowlist" in result.error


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
