"""Read-only access to the Slack Web API, and a cached directory of people and conversations.

ReadOnlySlack only lets through the Web API methods in READ_METHODS; anything
else raises before a request is made. The Slack app should only have read
scopes too (check_scopes refuses to start when the token carries a write
scope), so read-only holds at two layers.
"""

from __future__ import annotations

import html
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

log = logging.getLogger("slack_mcp")

READ_METHODS = frozenset({
    "auth.test",
    "team.info",
    "users.list",
    "users.info",
    "users.conversations",
    "conversations.info",
    "conversations.history",
    "conversations.replies",
    "usergroups.list",
    "search.messages",
})

# Scopes that let the token change something. Any of these on the token means
# the Slack app was set up with more than this server needs.
_WRITE_SCOPE = re.compile(r"(:write\b|:write\.|^admin|^chat:|^files:write|^reactions:write|^pins:write|"
                          r"^bookmarks:write|^reminders:write|^stars:write|^calls:write|^dnd:write|"
                          r"^users\.profile:write|^usergroups:write|^channels:manage|^groups:write|"
                          r"^im:write|^mpim:write|^channels:join|^client$|^post$|^identify$)")


class SlackError(Exception):
    pass


class SlackCaller(Protocol):
    async def call(self, method: str, **params: Any) -> dict: ...


class ReadOnlySlack:
    """Wraps slack_sdk's AsyncWebClient; refuses any method not in READ_METHODS."""

    def __init__(self, token: str, client: Any | None = None):
        if client is None:
            from slack_sdk.http_retry.builtin_async_handlers import (
                AsyncConnectionErrorRetryHandler,
                AsyncRateLimitErrorRetryHandler,
            )
            from slack_sdk.web.async_client import AsyncWebClient

            client = AsyncWebClient(token=token, retry_handlers=[
                AsyncConnectionErrorRetryHandler(max_retry_count=2),
                AsyncRateLimitErrorRetryHandler(max_retry_count=3),
            ])
        self._client = client
        self.calls: dict[str, int] = {}
        self.last_scopes: list[str] | None = None

    async def call(self, method: str, **params: Any) -> dict:
        if method not in READ_METHODS:
            raise SlackError(f"{method} is not a read-only method this server allows")
        params = {k: v for k, v in params.items() if v is not None}
        self.calls[method] = self.calls.get(method, 0) + 1
        try:
            resp = await self._client.api_call(method, params=params)
        except Exception as exc:  # slack_sdk.errors.SlackApiError and transport errors
            data = getattr(getattr(exc, "response", None), "data", None)
            err = data.get("error") if isinstance(data, dict) else None
            raise SlackError(f"{method}: {err or exc}") from None
        if method == "auth.test":
            hdr = (getattr(resp, "headers", None) or {})
            scopes = hdr.get("x-oauth-scopes") or hdr.get("X-OAuth-Scopes")
            if isinstance(scopes, list):
                scopes = scopes[0] if scopes else ""
            self.last_scopes = [s.strip() for s in scopes.split(",") if s.strip()] if scopes else None
        return resp.data if hasattr(resp, "data") else resp


def write_scopes(scopes: list[str] | None) -> list[str]:
    return sorted(s for s in (scopes or []) if _WRITE_SCOPE.search(s))


async def paginate(slack: SlackCaller, method: str, key: str, limit: int = 200, max_pages: int = 50,
                   **params: Any) -> list[dict]:
    out: list[dict] = []
    cursor = None
    for _ in range(max_pages):
        data = await slack.call(method, limit=limit, cursor=cursor, **params)
        out.extend(data.get(key) or [])
        cursor = (data.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    return out


CONV_TYPES = ("public", "private", "mpim", "im")
_API_TYPES = {"public": "public_channel", "private": "private_channel", "mpim": "mpim", "im": "im"}


def conv_type(c: dict) -> str:
    if c.get("is_im"):
        return "im"
    if c.get("is_mpim"):
        return "mpim"
    if c.get("is_private") or c.get("is_group"):
        return "private"
    return "public"


@dataclass
class Directory:
    """People, conversations you're in, and your user groups. Refreshed on a timer."""

    self_id: str | None = None
    self_name: str | None = None
    team: str | None = None
    users: dict[str, dict] = field(default_factory=dict)
    convs: dict[str, dict] = field(default_factory=dict)
    my_groups: dict[str, str] = field(default_factory=dict)   # usergroup id -> handle
    groups: list[dict] = field(default_factory=list)
    refreshed_at: float | None = None
    groups_error: str | None = None

    @property
    def ready(self) -> bool:
        return self.refreshed_at is not None

    async def refresh(self, slack: SlackCaller) -> None:
        me = await slack.call("auth.test")
        self.self_id, self.team = me.get("user_id"), me.get("team")
        users = await paginate(slack, "users.list", "members")
        self.users = {u["id"]: {
            "id": u["id"],
            "name": u.get("name"),
            "real_name": (u.get("profile") or {}).get("real_name") or u.get("real_name"),
            "display_name": (u.get("profile") or {}).get("display_name") or None,
            "is_bot": bool(u.get("is_bot")) or u.get("id") == "USLACKBOT",
            "deleted": bool(u.get("deleted")),
            "tz": u.get("tz"),
            "title": (u.get("profile") or {}).get("title") or None,
        } for u in users if u.get("id")}
        self.self_name = self.user_label(self.self_id) if self.self_id else None
        convs = await paginate(slack, "users.conversations", "channels",
                               types=",".join(_API_TYPES.values()), exclude_archived=True)
        fresh: dict[str, dict] = {}
        for c in convs:
            t = conv_type(c)
            entry = {"id": c["id"], "type": t, "name": c.get("name"), "user": c.get("user")}
            if t == "mpim":
                entry["name"] = c.get("name") or c.get("purpose", {}).get("value")
            fresh[c["id"]] = entry
        self.convs = fresh
        try:
            groups = await slack.call("usergroups.list", include_users=True)
            self.groups = [{"id": g["id"], "handle": g.get("handle"), "name": g.get("name"),
                            "members": len(g.get("users") or []), "mine": self.self_id in (g.get("users") or [])}
                           for g in groups.get("usergroups") or []]
            self.my_groups = {g["id"]: g["handle"] for g in self.groups if g["mine"]}
            self.groups_error = None
        except SlackError as exc:  # free workspaces have no user groups; missing scope
            self.groups, self.my_groups, self.groups_error = [], {}, str(exc)
        self.refreshed_at = time.time()
        log.info("directory: %d users, %d conversations, %d of your groups",
                 len(self.users), len(self.convs), len(self.my_groups))

    # -- labels ---------------------------------------------------------
    def user_label(self, uid: str | None) -> str:
        if not uid:
            return "?"
        u = self.users.get(uid)
        if not u:
            return uid
        return u.get("display_name") or u.get("real_name") or u.get("name") or uid

    def conv_label(self, cid: str) -> str:
        c = self.convs.get(cid)
        if not c:
            return cid
        if c["type"] == "im":
            return "@" + self.user_label(c.get("user"))
        if c["type"] == "mpim":
            return c.get("name") or cid
        return "#" + (c.get("name") or cid)

    def resolve_channel(self, ref: str) -> str:
        """Channel ID, '#name', 'name', or '@user' (your DM with them) -> conversation ID."""
        ref = str(ref).strip()
        if ref in self.convs or re.match(r"^[CGD][A-Z0-9]{6,}$", ref):
            return ref
        if ref.startswith("@"):
            uid = self.find_user(ref[1:])
            for c in self.convs.values():
                if c["type"] == "im" and c.get("user") == uid:
                    return c["id"]
            raise ValueError(f"no DM with {ref} among your conversations")
        name = ref.lstrip("#").lower()
        for c in self.convs.values():
            if c["type"] in ("public", "private") and (c.get("name") or "").lower() == name:
                return c["id"]
        raise ValueError(f"channel {ref!r} not found among the conversations you're in")

    def find_user(self, ref: str) -> str:
        ref = ref.strip()
        if ref in self.users:
            return ref
        low = ref.lower()
        for u in self.users.values():
            if low in {(u.get("name") or "").lower(), (u.get("display_name") or "").lower(),
                       (u.get("real_name") or "").lower()}:
                return u["id"]
        raise ValueError(f"user {ref!r} not found")

    def select(self, channel_ids: list[str] | None = None, types: list[str] | None = None) -> tuple[list[str], list[str]]:
        """Conversation IDs to work on, and refs that didn't resolve."""
        missing: list[str] = []
        if channel_ids:
            out = []
            for ref in channel_ids:
                try:
                    cid = self.resolve_channel(ref)
                except ValueError:
                    missing.append(str(ref))
                    continue
                if cid not in out:
                    out.append(cid)
            return out, missing
        want = set(types or CONV_TYPES)
        bad = want - set(CONV_TYPES)
        if bad:
            raise ValueError(f"channel_types: unknown {sorted(bad)}; use {list(CONV_TYPES)}")
        return [c["id"] for c in self.convs.values() if c["type"] in want], missing


# -- message text ---------------------------------------------------------

_MENTION = re.compile(r"<@([UW][A-Z0-9]+)(\|[^>]*)?>")
_CHANNEL = re.compile(r"<#([CG][A-Z0-9]+)(?:\|([^>]*))?>")
_SUBTEAM = re.compile(r"<!subteam\^([A-Z0-9]+)(?:\|([^>]*))?>")
_SPECIAL = re.compile(r"<!(here|channel|everyone)(?:\|[^>]*)?>")
_LINK = re.compile(r"<((?:https?|mailto):[^|>]+)(?:\|([^>]*))?>")


def plain_text(text: str, d: Directory) -> str:
    """Slack mrkdwn -> readable text: user/channel/group mentions resolved, links reduced to labels."""
    if not text:
        return ""
    text = _MENTION.sub(lambda m: "@" + d.user_label(m.group(1)), text)
    text = _CHANNEL.sub(lambda m: "#" + (m.group(2) or (d.convs.get(m.group(1)) or {}).get("name") or m.group(1)), text)
    text = _SUBTEAM.sub(lambda m: (m.group(2) or "@" + (d.my_groups.get(m.group(1)) or m.group(1))), text)
    text = _SPECIAL.sub(lambda m: "@" + m.group(1), text)
    text = _LINK.sub(lambda m: m.group(2) or m.group(1), text)
    return html.unescape(text)


def mention_kind(raw_text: str, d: Directory) -> str | None:
    """direct / group / everyone if this message mentions you, else None."""
    if not raw_text:
        return None
    if d.self_id and f"<@{d.self_id}" in raw_text:
        return "direct"
    for gid in _SUBTEAM.findall(raw_text):
        if gid[0] in d.my_groups:
            return "group"
    if _SPECIAL.search(raw_text):
        return "everyone"
    return None
