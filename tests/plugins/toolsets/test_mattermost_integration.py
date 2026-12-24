"""Live integration tests for the Mattermost toolset.

These tests run against a real Mattermost server and are skipped unless
explicitly enabled, following the pattern used by the Datadog live tests
(RUN_SLOW_TESTS + service credentials) so CI without secrets stays green.

Setup assumptions (seed a throwaway Mattermost, e.g. the official
mattermost-preview image, then create):
- a bot account that is a member of the test channel, with a bot token
- at least one SHORT message (< 2000 chars, so it survives truncation)
  in the test channel containing MATTERMOST_SEARCH_TERM near its start.
  Use a UNIQUE term (e.g. a random suffix) so the seeded message is not
  crowded out of the search limit on a busy channel
- optionally a thread reply in the test channel (or set
  MATTERMOST_TEST_POST_ID to a root post id)
- optionally a second channel the bot is a member of, to verify the
  channel allowlist blocks it (MATTERMOST_BLOCKED_CHANNEL_ID)

Required environment:
- RUN_SLOW_TESTS=1
- MATTERMOST_API_URL       e.g. http://localhost:8065
- MATTERMOST_BOT_TOKEN     bot token (read-only usage)
- MATTERMOST_TEST_CHANNEL_ID

Optional environment:
- MATTERMOST_SEARCH_TERM        default "INCIDENT"; use a unique term
- MATTERMOST_TEST_POST_ID       root post id for the thread test
- MATTERMOST_BLOCKED_CHANNEL_ID channel outside the allowlist
- MATTERMOST_TEAM_ID            restrict to a single team
"""

import os

import pytest

from holmes.core.tools import StructuredToolResultStatus
from holmes.plugins.toolsets.mattermost.mattermost import MattermostToolset
from tests.conftest import create_mock_tool_invoke_context

REQUIRED_ENV = (
    "MATTERMOST_API_URL",
    "MATTERMOST_BOT_TOKEN",
    "MATTERMOST_TEST_CHANNEL_ID",
)


@pytest.mark.skipif(
    not os.getenv("RUN_SLOW_TESTS")
    or not all(os.getenv(name) for name in REQUIRED_ENV),
    reason=(
        "Slow test - set RUN_SLOW_TESTS=1 and MATTERMOST_API_URL, "
        "MATTERMOST_BOT_TOKEN, MATTERMOST_TEST_CHANNEL_ID to run"
    ),
)
class TestMattermostLiveIntegration:
    """Live integration tests against a real Mattermost server."""

    def setup_method(self):
        self.channel_id = os.environ["MATTERMOST_TEST_CHANNEL_ID"]
        self.search_term = os.getenv("MATTERMOST_SEARCH_TERM", "INCIDENT")
        self.toolset = self._make_toolset(
            channel_allowlist=[self.channel_id],
            # Raise the cap so the seeded message is found even on a
            # busy channel; the search test asks for the full limit.
            max_results=200,
        )
        self.tools = {tool.name: tool for tool in self.toolset.tools}
        self.context = create_mock_tool_invoke_context()

    def _make_toolset(self, **overrides):
        config = {
            "api_url": os.environ["MATTERMOST_API_URL"],
            "bot_token": os.environ["MATTERMOST_BOT_TOKEN"],
        }
        if os.getenv("MATTERMOST_TEAM_ID"):
            config["team_id"] = os.environ["MATTERMOST_TEAM_ID"]
        config.update(overrides)
        toolset = MattermostToolset()
        success, error_msg = toolset.prerequisites_callable(config)
        assert success, f"Failed to initialize toolset: {error_msg}"
        return toolset

    def test_list_channels_live(self):
        result = self.tools["mattermost_list_channels"]._invoke({}, self.context)

        assert result.status == StructuredToolResultStatus.SUCCESS, result.error
        channel_ids = [c["id"] for c in result.data["channels"]]
        assert self.channel_id in channel_ids
        # Allowlist is enforced: nothing outside it is listed.
        assert channel_ids == [self.channel_id]

    def test_search_messages_live(self):
        result = self.tools["mattermost_search_messages"]._invoke(
            {"query": self.search_term, "limit": 200}, self.context
        )

        assert result.status == StructuredToolResultStatus.SUCCESS, result.error
        assert result.data["count"] >= 1
        for post in result.data["posts"]:
            assert post["channel_id"] == self.channel_id
        # At least one returned (short, seeded) message contains the term;
        # long messages may legitimately truncate it away.
        assert any(
            self.search_term.lower() in post["message"].lower()
            for post in result.data["posts"]
        )

    def test_search_messages_limit_live(self):
        result = self.tools["mattermost_search_messages"]._invoke(
            {"query": self.search_term, "limit": 1}, self.context
        )

        assert result.status == StructuredToolResultStatus.SUCCESS, result.error
        assert result.data["count"] == 1

    def test_get_channel_history_live(self):
        result = self.tools["mattermost_get_channel_history"]._invoke(
            {"channel_id": self.channel_id}, self.context
        )

        assert result.status == StructuredToolResultStatus.SUCCESS, result.error
        assert result.data["count"] >= 1
        assert all(
            post["channel_id"] == self.channel_id for post in result.data["posts"]
        )

    def test_get_thread_live(self):
        post_id = os.getenv("MATTERMOST_TEST_POST_ID")
        if not post_id:
            # Derive a root post from channel history.
            history = self.tools["mattermost_get_channel_history"]._invoke(
                {"channel_id": self.channel_id}, self.context
            )
            assert history.status == StructuredToolResultStatus.SUCCESS, history.error
            roots = [p for p in history.data["posts"] if not p["root_id"]]
            if not roots:
                pytest.skip("No root post found; set MATTERMOST_TEST_POST_ID")
            post_id = roots[0]["id"]

        result = self.tools["mattermost_get_thread"]._invoke(
            {"post_id": post_id}, self.context
        )

        assert result.status == StructuredToolResultStatus.SUCCESS, result.error
        assert result.data["count"] >= 1
        assert post_id in [post["id"] for post in result.data["posts"]]

    def test_allowlist_blocks_other_channel_live(self):
        blocked_channel_id = os.getenv("MATTERMOST_BLOCKED_CHANNEL_ID")
        if not blocked_channel_id:
            pytest.skip(
                "Set MATTERMOST_BLOCKED_CHANNEL_ID to a channel the bot is "
                "a member of but that is outside the allowlist"
            )

        result = self.tools["mattermost_get_channel_history"]._invoke(
            {"channel_id": blocked_channel_id}, self.context
        )

        assert result.status == StructuredToolResultStatus.ERROR
        assert "allowlist" in result.error

        # Search results from the blocked channel are filtered out too.
        search = self.tools["mattermost_search_messages"]._invoke(
            {"query": self.search_term}, self.context
        )
        if search.status == StructuredToolResultStatus.SUCCESS:
            assert all(
                post["channel_id"] != blocked_channel_id
                for post in search.data["posts"]
            )
