"""MCP server: tool registration, bearer auth, and the ASGI app."""

from __future__ import annotations

import contextlib
import hmac
import json
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from .tools import ToolFailure, Tools

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
WATCH = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)

INSTRUCTIONS = """Read-only access to one Slack workspace, as the workspace member whose token this server holds.
Nothing here can post, react, edit, delete or mark anything read.

Channels can be given as an ID (C…, G…, D…), '#name', or '@person' for your DM with them.
Cursors (after/since/before) take a Slack message ts, an ISO-8601 time, or an age like '30m', '6h', '2d'.

For automations and summaries, start with the snapshot_* tools: they answer from a live event cache
when they can and say where each answer came from (cache / window / api / search).
- snapshot_unread: what's unread for you, with mention counts.
- snapshot_watch: "what's new since my last run" with cursors kept on the server.
- snapshot_activity / snapshot_messages / snapshot_mentions / snapshot_cursors for ad-hoc checks.
Slack returns the newest messages first: when more are new than the limit, you get the newest ones and
more_older=true."""


def _json(result: dict) -> CallToolResult:
    text = json.dumps(result, separators=(",", ":"), ensure_ascii=False, default=str)
    return CallToolResult(content=[TextContent(type="text", text=text)])


async def _run(coro) -> CallToolResult:
    try:
        return _json(await coro)
    except ToolFailure as exc:
        raise ToolError(str(exc)) from None
    except ValueError as exc:
        raise ToolError(str(exc)) from None


ChannelTypes = list[Literal["public", "private", "mpim", "im"]] | None
ActivityMode = Literal["counts", "headlines", "messages"]


def build_mcp(tools: Tools) -> FastMCP:
    from mcp.server.transport_security import TransportSecuritySettings

    # Host checks are replaced by the bearer token (BearerAuth, outermost); the server is
    # only reachable from MCPHub inside the cluster.
    mcp = FastMCP("slack", instructions=INSTRUCTIONS, stateless_http=True, json_response=True,
                  transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    # ------------------------------------------------------------ base tools
    @mcp.tool(annotations=READ_ONLY)
    async def channels_list(channel_types: ChannelTypes = None, query: str | None = None,
                            limit: int = 200) -> CallToolResult:
        """Conversations you're in (public, private, mpim = group DMs, im = DMs), from cache: no Slack request.
        query filters by name. latest_at is the newest message the server knows of."""
        return await _run(tools.channels_list(channel_types, query, limit))

    @mcp.tool(annotations=READ_ONLY)
    async def conversations_history(channel: str, limit: int = 25, oldest: str | None = None,
                                    latest: str | None = None, max_chars: int = 500) -> CallToolResult:
        """Messages in a channel or DM between oldest and latest (newest `limit`, returned oldest first).
        Thread parents show replies and latest_reply_at; read a thread with conversations_replies."""
        return await _run(tools.conversations_history(channel, limit, oldest, latest, max_chars))

    @mcp.tool(annotations=READ_ONLY)
    async def conversations_replies(channel: str, thread_ts: str, limit: int = 50,
                                    max_chars: int = 500) -> CallToolResult:
        """A thread: the parent message and its replies, oldest first."""
        return await _run(tools.conversations_replies(channel, thread_ts, limit, max_chars))

    @mcp.tool(annotations=READ_ONLY)
    async def search_messages(query: str, count: int = 20, sort: Literal["timestamp", "score"] = "timestamp",
                              max_chars: int = 300) -> CallToolResult:
        """Slack search with its modifiers (in:#channel, from:@person, before:/after:/on: dates, has:link,
        is:thread, "exact phrase")."""
        return await _run(tools.search_messages(query, count, sort, max_chars))

    @mcp.tool(annotations=READ_ONLY)
    async def users_search(query: str, limit: int = 20, include_bots: bool = False) -> CallToolResult:
        """Find people by name, display name, real name or title, from cache."""
        return await _run(tools.users_search(query, limit, include_bots))

    @mcp.tool(annotations=READ_ONLY)
    async def user_info(user: str) -> CallToolResult:
        """One person by ID, @handle or name, with their DM channel ID if you have one."""
        return await _run(tools.user_info(user))

    @mcp.tool(annotations=READ_ONLY)
    async def usergroups_list() -> CallToolResult:
        """User groups (@handles) in the workspace, and which ones you're in."""
        return await _run(tools.usergroups_list())

    # -------------------------------------------------------- snapshot tools
    @mcp.tool(annotations=READ_ONLY)
    async def snapshot_unread(include_dms: bool = True, mentions_only: bool = False,
                              channel_types: ChannelTypes = None, max_channels: int = 20,
                              api_counts: int = 0) -> CallToolResult:
        """What's unread for you: channels and DMs with messages after your last-read point, with counts and
        mentions (group DMs and DMs count every message as a mention). No Slack request: read points are polled
        every few minutes (read_state_as_of) and newest messages come from the live window. Housekeeping and
        your own messages don't count. count=null means the window doesn't reach back to your last-read point;
        api_counts=N fills in up to N of those with one request each. Never marks anything read."""
        return await _run(tools.snapshot_unread(include_dms, mentions_only, channel_types, max_channels, api_counts))

    @mcp.tool(annotations=READ_ONLY)
    async def snapshot_cursors(channel_ids: list[str] | None = None, channel_types: ChannelTypes = None,
                               known: dict[str, str] | None = None, changed_only: bool = True) -> CallToolResult:
        """Newest message ts per conversation, from cache: no Slack request. Pass known (channel -> ts from your
        last run) to get back only conversations with something newer. For cursors kept for you, use snapshot_watch."""
        return await _run(tools.snapshot_cursors(channel_ids, channel_types, known, changed_only))

    @mcp.tool(annotations=READ_ONLY)
    async def snapshot_messages(channel: str, after: str, before: str | None = None, limit: int = 25,
                                author_ids: list[str] | None = None, exclude_bots: bool = False,
                                contains: str | None = None, max_chars: int = 200,
                                mode: Literal["messages", "count"] = "messages") -> CallToolResult:
        """Messages in one conversation after a cursor, oldest first, compact. Answered from cache or the live
        window when they cover the range, otherwise with one Slack request; source says which. next_after is the
        cursor for next time. Thread replies aren't included (use conversations_replies)."""
        return await _run(tools.snapshot_messages(channel, after, before, limit, author_ids, exclude_bots,
                                                  contains, max_chars, mode))

    @mcp.tool(annotations=READ_ONLY)
    async def snapshot_activity(since: str, channel_ids: list[str] | None = None, channel_types: ChannelTypes = None,
                                mode: ActivityMode = "counts", per_channel: int = 3, max_channels: int = 5,
                                exclude_bots: bool = False, max_chars: int = 140,
                                include_threads: bool = True) -> CallToolResult:
        """What happened since a time across conversations (default: all you're in). Conversations with nothing new
        are skipped from cache, ones the live window covers cost nothing, the rest take one Slack request each, up to
        max_channels (the rest are listed in not_fetched). counts: per-channel counts, top authors, mentions;
        headlines: plus the newest per_channel messages; messages: everything new (up to 100 per channel).
        thread_replies counts new thread replies when the window covers the range."""
        return await _run(tools.snapshot_activity(since, channel_ids, channel_types, mode=mode,
                                                  per_channel=per_channel, max_channels=max_channels,
                                                  exclude_bots=exclude_bots, max_chars=max_chars,
                                                  include_threads=include_threads))

    @mcp.tool(annotations=WATCH)
    async def snapshot_watch(watch: str, channel_ids: list[str] | None = None, channel_types: ChannelTypes = None,
                             since: str | None = None, advance: bool = True,
                             remove_channel_ids: list[str] | None = None, delete: bool = False,
                             mode: ActivityMode = "counts", per_channel: int = 3, max_channels: int = 5,
                             exclude_bots: bool = False, max_chars: int = 140,
                             include_threads: bool = True) -> CallToolResult:
        """What's new since this watch last ran. Cursors are kept on the server's disk, so a scheduled run only needs
        the watch name. The first call with channel_ids and/or channel_types creates it, starting each conversation at
        its newest message (or at since). Later calls report like snapshot_activity and move the cursors forward,
        except for conversations not fetched this time. advance=false reports without moving them. Writes only the
        server's own watch file; never changes anything in Slack."""
        return await _run(tools.snapshot_watch(watch, channel_ids, channel_types, since, advance, remove_channel_ids,
                                               delete, mode=mode, per_channel=per_channel, max_channels=max_channels,
                                               exclude_bots=exclude_bots, max_chars=max_chars,
                                               include_threads=include_threads))

    @mcp.tool(annotations=READ_ONLY)
    async def snapshot_mentions(after: str | None = None, limit: int = 25, direct_only: bool = False,
                                unread_only: bool = False, include_dms: bool = True,
                                max_chars: int = 160) -> CallToolResult:
        """Messages that mention you (kind: direct, group, everyone for @here/@channel, dm), newest first, compact.
        From the live window when it covers `after` (no Slack request), otherwise one search for direct @-mentions."""
        return await _run(tools.snapshot_mentions(after, limit, direct_only, unread_only, include_dms, max_chars))

    @mcp.tool(annotations=READ_ONLY)
    async def snapshot_cache_status() -> CallToolResult:
        """What the snapshot tools can answer without Slack right now: live connection, window size, read-state
        freshness, how often cache/window/api answered, API calls made, watches. No Slack request."""
        return await _run(tools.snapshot_cache_status())

    return mcp


class BearerAuth:
    """ASGI middleware: every request except GET /healthz needs the token.

    Accepted as `Authorization: Bearer <token>` or as the first path segment (`/<token>/mcp`, for clients
    that only take a URL); a valid path token is stripped before the request goes on.
    """

    def __init__(self, app, token: str | None):
        self.app = app
        self.token = token.encode() if token else None
        self.expected = b"Bearer " + self.token if self.token else None

    def _check(self, scope) -> tuple[bool, Any]:
        if self.token is None:
            return True, scope
        path = scope.get("path", "")
        if path == "/healthz" and scope.get("method") == "GET":
            return True, scope
        first, sep, rest = path[1:].partition("/")
        if sep and hmac.compare_digest(first.encode(), self.token):
            return True, {**scope, "path": "/" + rest, "raw_path": ("/" + rest).encode()}
        supplied = [v for k, v in scope.get("headers", []) if k == b"authorization"]
        return len(supplied) == 1 and hmac.compare_digest(supplied[0], self.expected), scope

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            ok, scope = self._check(scope)
            if not ok:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"www-authenticate", b'Bearer realm="slack-mcp"'),
                                        (b"content-type", b"text/plain")]})
                await send({"type": "http.response.body", "body": b"unauthorized\n"})
                return
        await self.app(scope, receive, send)


def build_app(mcp: FastMCP, auth_token: str | None, background: Any | None = None):
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Mount, Route

    inner = mcp.streamable_http_app()

    async def healthz(request):  # noqa: ARG001
        return PlainTextResponse("ok")

    @contextlib.asynccontextmanager
    async def lifespan(app):  # noqa: ARG001
        if background is not None:
            await background.start()
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            if background is not None:
                await background.stop()

    app = Starlette(routes=[Route("/healthz", healthz, methods=["GET"]), Mount("/", app=inner)], lifespan=lifespan)
    return BearerAuth(app, auth_token)
