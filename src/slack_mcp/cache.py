"""What the snapshot tools can answer without the Slack API.

Window: messages that arrived over Socket Mode, per conversation, since a
per-conversation start point. A history question is answered from it only
when it provably covers the range (the conversation's window started at or
before the cursor and the startup/reconnect resync found no gap).

ReadStates: your last_read per conversation, polled from conversations.info
(Slack sends no reliable "marked read" event to apps), and moved forward when
you post a message yourself.

Watches: named sets of conversations and cursors, on disk.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any

from .slackapi import Directory, mention_kind, plain_text
from .ts import ZERO, iso, max_ts, newer, now_ts, ts_key

log = logging.getLogger("slack_mcp")

# Channel-housekeeping subtypes: shown when asked, but not unread and not "activity".
SYSTEM_SUBTYPES = frozenset({
    "channel_join", "channel_leave", "group_join", "group_leave", "channel_topic", "channel_purpose",
    "channel_name", "group_topic", "group_purpose", "group_name", "channel_archive", "channel_unarchive",
    "group_archive", "group_unarchive", "pinned_item", "unpinned_item", "bot_add", "bot_remove",
    "channel_convert_to_private", "channel_posting_permissions", "reminder_add",
})
SKIP_SUBTYPES = frozenset({"message_changed", "message_deleted", "message_replied", "thread_broadcast_removed"})


def record(msg: dict, cid: str, d: Directory) -> dict:
    """Slack message -> compact record (kept in the window; also what tools return)."""
    raw = msg.get("text") or ""
    if not raw:
        for a in msg.get("attachments") or []:
            raw = a.get("fallback") or a.get("text") or a.get("title") or ""
            if raw:
                break
    uid = msg.get("user") or msg.get("bot_id")
    author = d.user_label(msg["user"]) if msg.get("user") else (
        msg.get("username") or (msg.get("bot_profile") or {}).get("name") or uid or "?")
    rec: dict[str, Any] = {
        "ts": msg["ts"],
        "channel_id": cid,
        "author": author,
        "author_id": uid,
        "bot": bool(msg.get("bot_id")) or bool((d.users.get(msg.get("user") or "") or {}).get("is_bot")),
        "text": plain_text(raw, d),
        "mention": mention_kind(raw, d),
    }
    st = msg.get("subtype")
    if st and st not in ("bot_message", "thread_broadcast", "file_share"):
        rec["subtype"] = st
    if msg.get("thread_ts") and msg.get("thread_ts") != msg["ts"]:
        rec["thread_ts"] = msg["thread_ts"]
        if st == "thread_broadcast":
            rec["broadcast"] = True
    if msg.get("reply_count"):
        rec["replies"] = msg["reply_count"]
        rec["latest_reply"] = msg.get("latest_reply")
    files = [f.get("name") or f.get("title") for f in msg.get("files") or [] if isinstance(f, dict)]
    if files:
        rec["files"] = [f for f in files if f]
    return rec


def top_level(rec: dict) -> bool:
    """In the channel's own timeline (what conversations.history returns)."""
    return "thread_ts" not in rec or bool(rec.get("broadcast"))


def counts(rec: dict, self_id: str | None) -> bool:
    """Counts as activity / unread: not housekeeping, not your own."""
    return rec.get("subtype") not in SYSTEM_SUBTYPES and rec.get("author_id") != self_id


def compact(rec: dict, max_chars: int) -> dict:
    out = {"ts": rec["ts"], "at": iso(rec["ts"]), "author": rec["author"]}
    text = rec.get("text") or ""
    out["text"] = text if len(text) <= max_chars else text[: max_chars - 1] + "…"
    for k in ("bot", "mention", "subtype", "thread_ts", "broadcast", "replies", "files"):
        if rec.get(k):
            out[k] = rec[k]
    if rec.get("latest_reply"):
        out["latest_reply_at"] = iso(rec["latest_reply"])
    return out


@dataclass
class Window:
    per_channel: int = 200
    connected: bool = False
    connected_at: str | None = None
    connections: int = 0
    buffers: dict[str, collections.deque] = field(default_factory=dict)
    start: dict[str, str] = field(default_factory=dict)      # cid -> window covers cursors >= this ts
    latest: dict[str, str] = field(default_factory=dict)     # cid -> newest top-level message ts
    latest_reply: dict[str, str] = field(default_factory=dict)  # cid -> newest thread reply ts (window only)
    synced: set = field(default_factory=set)                 # cids whose latest is known since this connection
    gaps: int = 0
    events: collections.Counter = field(default_factory=collections.Counter)
    served: collections.Counter = field(default_factory=collections.Counter)

    def on_connect(self) -> None:
        """New Socket Mode connection. Buffers stay; the resync decides per channel whether there was a gap."""
        self.connected, self.connections = True, self.connections + 1
        self.connected_at = now_ts()
        self.synced = set()

    def on_disconnect(self) -> None:
        self.connected = False

    def resynced(self, cid: str, hist_latest: str | None) -> None:
        """Result of conversations.history(limit=1) after (re)connecting."""
        known = self.latest.get(cid)
        if cid not in self.start:
            # First time: the window covers from the moment the connection came up, or from the
            # channel's newest message if that is older (nothing can be missing in between).
            up = self.connected_at or now_ts()
            if not hist_latest:
                self.start[cid] = ZERO
            elif ts_key(hist_latest) <= ts_key(up):
                self.start[cid] = hist_latest
            else:
                self.start[cid] = up
        elif hist_latest and newer(hist_latest, known):
            # A message arrived while we weren't listening: restart this channel's window after it.
            buf = self.buffers.get(cid)
            if not (buf and any(r["ts"] == hist_latest for r in buf)):
                self.gaps += 1
                self.buffers.pop(cid, None)
                self.start[cid] = hist_latest
        self.latest[cid] = max_ts(known, hist_latest) or "0"
        self.synced.add(cid)

    def add(self, rec: dict) -> None:
        cid = rec["channel_id"]
        buf = self.buffers.setdefault(cid, collections.deque(maxlen=self.per_channel))
        if any(r["ts"] == rec["ts"] for r in buf):
            return  # Slack retried the event
        buf.append(rec)
        if len(buf) > 1 and ts_key(buf[-2]["ts"]) > ts_key(rec["ts"]):
            ordered = sorted(buf, key=lambda r: ts_key(r["ts"]))
            buf.clear()
            buf.extend(ordered)
        if top_level(rec):
            self.latest[cid] = max_ts(self.latest.get(cid), rec["ts"])
        else:
            self.latest_reply[cid] = max_ts(self.latest_reply.get(cid), rec["ts"])

    def edit(self, cid: str, ts: str, text: str) -> None:
        for r in self.buffers.get(cid, ()):
            if r["ts"] == ts:
                r["text"] = text
                r["edited"] = True

    def delete(self, cid: str, ts: str) -> None:
        buf = self.buffers.get(cid)
        if buf:
            kept = [r for r in buf if r["ts"] != ts]
            buf.clear()
            buf.extend(kept)

    def known_latest(self, cid: str) -> str | None:
        return self.latest.get(cid)

    def covers(self, cid: str, after: str) -> bool:
        """The window holds every message in cid newer than `after`."""
        if not self.connected or cid not in self.synced:
            return False
        start = self.start.get(cid)
        if start is None or ts_key(start) > ts_key(after):
            return False
        buf = self.buffers.get(cid)
        if buf and len(buf) == buf.maxlen and ts_key(buf[0]["ts"]) > ts_key(after):
            return False  # rotated past the cursor
        return True

    def since(self, cid: str, after: str, *, replies: bool = False) -> list[dict]:
        return [r for r in self.buffers.get(cid, ()) if ts_key(r["ts"]) > ts_key(after)
                and (top_level(r) if not replies else not top_level(r))]


@dataclass
class ReadStates:
    last_read: dict[str, str] = field(default_factory=dict)
    unread_display: dict[str, int] = field(default_factory=dict)
    polled_at: float | None = None
    missing: set = field(default_factory=set)   # conversations.info gave no last_read
    errors: int = 0

    def apply_info(self, cid: str, channel: dict) -> None:
        lr = channel.get("last_read")
        if lr:
            self.last_read[cid] = lr   # Slack's own value wins (you may have marked something unread)
            self.missing.discard(cid)
        else:
            self.missing.add(cid)
        if isinstance(channel.get("unread_count_display"), int):
            self.unread_display[cid] = channel["unread_count_display"]

    def own_message(self, cid: str, ts: str) -> None:
        """Posting reads the channel up to that point."""
        self.last_read[cid] = max_ts(self.last_read.get(cid), ts) or ts
        self.unread_display.pop(cid, None)


class Watches:
    """Named watches on disk: {name: {"channels": {cid: ts}, "created_at", "last_run"}}."""

    def __init__(self, state_dir: str):
        self.path = os.path.join(state_dir, "watches.json")
        self.data: dict[str, dict] = {}
        self.persistent = False
        try:
            os.makedirs(state_dir, exist_ok=True)
            probe = tempfile.NamedTemporaryFile(dir=state_dir, delete=True)
            probe.close()
            self.persistent = True
        except OSError as exc:
            log.warning("[snapshot] state dir %s not writable (%s): watches kept in memory only", state_dir, exc)
        if self.persistent and os.path.exists(self.path):
            try:
                with open(self.path) as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self.data = loaded
            except (OSError, ValueError) as exc:
                log.warning("[snapshot] could not read %s (%s): starting with no watches", self.path, exc)

    def save(self) -> None:
        if not self.persistent:
            return
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path), prefix=".watches.")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self.data, f, separators=(",", ":"), sort_keys=True)
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


@dataclass
class State:
    """Everything the tools share."""

    directory: Directory
    window: Window
    reads: ReadStates
    watches: Watches
    started: float = field(default_factory=time.time)
