# slack-mcp

A read-only [MCP](https://modelcontextprotocol.io) server for one Slack workspace, run as the
workspace member whose token it holds. It has the same `snapshot_*` summary and tracking tools as
the Discord proxy in home-infra (`kubernetes/apps/discord-mcp`), adapted to Slack.

Nothing here can post, react, edit, delete or mark anything read:

- The Slack app only has read scopes (see `slack-app-manifest.yaml`).
- The server refuses any Slack API method outside a fixed list of reads before it makes a request.
- At start-up it reads the token's scopes and exits if any of them can write, unless
  `SLACK_ALLOW_WRITE_SCOPES=1`.

## Tools

| Tool | What it answers | Slack requests |
| --- | --- | --- |
| `channels_list` | Conversations you're in | none (cache) |
| `conversations_history` | Messages in a channel or DM between two times | 1+ |
| `conversations_replies` | One thread | 1+ |
| `search_messages` | Slack search, with its `in:` / `from:` / date modifiers | 1 |
| `users_search`, `user_info` | People, by name or handle | none (cache) |
| `usergroups_list` | User groups and which you're in | none (cache) |
| `snapshot_unread` | Channels and DMs with messages after your last-read point, with mention counts | none, or up to `api_counts` |
| `snapshot_cursors` | Newest message per conversation; with `known`, only what changed | none |
| `snapshot_messages` | One conversation after a cursor, compact | none if the live window covers it |
| `snapshot_activity` | What happened since a time across conversations | one per active conversation the window doesn't cover, capped by `max_channels` |
| `snapshot_watch` | What's new since a named watch last ran; cursors kept on disk in `/data` | as `snapshot_activity` |
| `snapshot_mentions` | Messages that mention you (direct, group, @here/@channel, DMs) | none from the window, else 1 search |
| `snapshot_cache_status` | What the snapshot tools can answer without Slack right now | none |

Cursors (`after`, `since`, `before`) take a Slack ts, an ISO-8601 time, or an age like `30m`, `6h`,
`2d`. Every snapshot answer says where it came from: `cache`, `window`, `api` or `search`.

Slack returns the newest messages first. When more are new than the limit, you get the newest
`limit` messages (still printed oldest first) and `more_older: true`. The Discord version reads
oldest-first instead.

### Live window

With `SLACK_APP_TOKEN` set, the server holds a Socket Mode connection and keeps the last
`SNAPSHOT_WINDOW_PER_CHANNEL` messages of every conversation you're in, from the moment it
connected. After a reconnect it checks each conversation's newest message, and restarts that
conversation's window if it missed something. Without an app token every snapshot read goes to the
API, which works but is slower and uses more of the rate limit.

Read state (`last_read`) comes from `conversations.info`, polled every `READ_STATE_POLL_SECONDS`,
and moves forward when you post in a conversation yourself.

## Slack setup (bklan)

1. At https://api.slack.com/apps choose **Create New App > From a manifest**, pick the workspace,
   and paste `slack-app-manifest.yaml`.
2. **Install to Workspace** and approve. Copy the **User OAuth Token** (`xoxp-…`) from
   *OAuth & Permissions*.
3. Under *Basic Information > App-Level Tokens*, generate a token with the `connections:write`
   scope. That's the `xapp-…` token.
4. Give both to the server as secrets. Don't paste them anywhere else.

Session tokens copied from a browser (`xoxc-` / `xoxd-`) are refused.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `SLACK_USER_TOKEN` | required | `xoxp-…` user token |
| `SLACK_APP_TOKEN` | unset | `xapp-…` app-level token; turns on the live window |
| `MCP_AUTH_TOKEN` | required | Bearer token clients must send, 32+ characters. Also accepted as the first path segment (`/<token>/mcp`). `MCP_AUTH_DISABLED=1` turns auth off. |
| `MCP_HOST` / `MCP_PORT` | `0.0.0.0` / `8080` | |
| `SNAPSHOT_STATE_DIR` | `/data` | Where `watches.json` lives |
| `SNAPSHOT_WINDOW_PER_CHANNEL` | `200` | Messages kept per conversation |
| `READ_STATE_POLL_SECONDS` | `300` | |
| `DIRECTORY_REFRESH_SECONDS` | `900` | Users, conversations, groups |
| `SLACK_ALLOW_WRITE_SCOPES` | unset | Start even if the token can write |
| `LOG_LEVEL` | `INFO` | |

The MCP endpoint is `/mcp` (streamable HTTP, stateless). `GET /healthz` needs no token.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/pytest -q
```

The tests run against a fake workspace in `tests/conftest.py`; they make no Slack requests.

## Image

`.github/workflows/docker.yml` tests, then pushes `ghcr.io/jwoglom/slack-mcp/slack-mcp` with tags
`main`, `sha-<short>` and, for version tags, `vX.Y.Z` / `X.Y`.
