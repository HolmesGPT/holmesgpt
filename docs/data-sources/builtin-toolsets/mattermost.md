# Mattermost

By enabling this toolset, HolmesGPT can search and read Mattermost channel and thread history for incident context — previous incidents, decisions, and runbook links shared in team chat.

It is designed for **private / self-hosted Mattermost** deployments where Slack is not available: the base URL is fully configurable, including instances without internet access, and access is **read-only** via a bot token. `api_url` must use **https** so the bot token is not sent in plaintext; plaintext `http` is accepted only for loopback, unless you explicitly set `allow_insecure_http: true` — do that only when the entire network path to Mattermost is a trusted private network (for example in-cluster service DNS), since a hostname alone cannot prove it resolves privately. Access is scoped to the channels the bot is a member of.

## Setup

1. In Mattermost, go to **System Console > Integrations > Bot Accounts** and create a bot account (enable bot account creation under **System Console > Integrations > Integration Management** if needed).
2. Copy the bot's access token.
3. Add the bot to a team and to the channels Holmes should be able to read. The bot can only read channels it is a member of; a bot in no team can read nothing.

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
      # Only for plaintext http on a trusted private network path
      # allow_insecure_http: true
      # Self-signed certificate: prefer adding your CA to the trust
      # store (or REQUESTS_CA_BUNDLE); as a last resort you can disable
      # verification for this instance only:
      # verify_ssl: false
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

## Search completeness

Mattermost's database search backend (used when Elasticsearch is not configured, the default for Team Edition) ignores `per_page` and returns at most the 100 newest matches, with no further pages. The search tool accounts for this: with a `channel_allowlist` it searches each allowlisted channel separately (DM/group channels are scoped by channel ID), so newer matches in blocked channels cannot fill the 100-match cap and hide older allowed matches. `in:`/`-in:` modifiers in the query are intersected with the allowlist rather than widening the search back to team-wide, so they cannot reintroduce that cap problem either. When a search returns exactly 100 matches and fewer than the requested limit are usable, exhaustion cannot be established, so the result is flagged `incomplete` rather than silently presenting a partial result as complete (this can be a false positive when exactly 100 matches exist). With Elasticsearch configured, paging works normally.

## Multiple instances

Several Mattermost servers can be configured with `instances:` (see the multi-instance toolset docs). Endpoint-scoped settings (`api_url`, `bot_token`, `allow_insecure_http`, `verify_ssl`, `team_id`, `channel_allowlist`) are inherited as a unit: an instance that sets its own endpoint must also set its own token, and a `verify_ssl: false` or plaintext opt-in granted for one server never carries over to another. Setting `verify_ssl: false` explicitly on an instance remains supported.
