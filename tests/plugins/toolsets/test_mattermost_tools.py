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

    def test_search_since_hours_and_limit_cap(self, toolset, context):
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
            result = toolset.tools[0]._invoke(
                {"query": "hello", "limit": 100, "since_hours": 3}, context
            )
        # since_hours=3 keeps p0..p2, max_results caps at 2
        assert result.data["count"] == 2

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
