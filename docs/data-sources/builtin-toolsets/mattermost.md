# Mattermost

By enabling this toolset, HolmesGPT can search and read Mattermost channel and thread history for incident context — previous incidents, decisions, and runbook links shared in team chat.

It is designed for **private / self-hosted Mattermost** deployments where Slack is not available: the base URL is fully configurable, including instances without internet access, and access is **read-only** via a bot token, scoped to the channels the bot is a member of.

## Setup

1. In Mattermost, go to **System Console > Integrations > Bot Accounts** and create a bot account (enable bot account creation under **System Console > Integrations > Integration Management** if needed).
2. Copy the bot's access token.
3. Add the bot to the channels Holmes should be able to read. The bot can only read channels it is a member of.

## Configuration

```yaml-toolset-config
toolsets:
  mattermost:
    enabled: true
    config:
      api_url: "{{ env.MATTERMOST_URL }}"
      bot_token: "{{ env.MATTERMOST_BOT_TOKEN }}"
      # Optional: scope to a single team (default: all teams the bot belongs to)
      # team_id: "<team-id>"
      # Optional: only these channel IDs may be read, enforced client-side
      # channel_allowlist: ["<channel-id>"]
      # Optional privacy/volume controls
      # max_results: 50
      # max_message_chars: 2000
---
secret:
  - --from-literal=MATTERMOST_URL="https://mattermost.yourcompany.com"
  - --from-literal=MATTERMOST_BOT_TOKEN=your-bot-token
test: |
  holmes ask "search Mattermost for previous incidents about the payments service"
```

## Privacy controls

Chat content is private, so the toolset bounds what can reach the model:

- **Channel allowlist** (`channel_allowlist`): when set, only the listed channel IDs are readable. Search results, channel history, and threads from any other channel are blocked client-side, even if the bot is a member.
- **Result cap** (`max_results`): hard cap on messages returned by any single tool call.
- **Message truncation** (`max_message_chars`): long messages are truncated before reaching the model.
- **Time window** (`since_hours` tool parameter): searches and history reads can be bounded to recent hours.

## Tools

- `mattermost_search_messages` — search messages across the bot's channels; supports Mattermost modifiers such as `in:channel-name`, `from:username`, `after:2026-01-01`.
- `mattermost_list_channels` — list readable channels with their IDs.
- `mattermost_get_channel_history` — recent messages from one channel.
- `mattermost_get_thread` — a root post and its replies.
