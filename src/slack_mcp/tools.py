"""Tool logic. Every method returns a JSON-able dict or raises ToolFailure.

Nothing here writes to Slack: every request goes through ReadOnlySlack. The
only thing written anywhere is the watch file on local disk.

Slack history order: conversations.history returns the NEWEST messages in a
range first. When more messages are newer than a cursor than `limit`, these
tools return the newest `limit` (oldest first) and set more_older=true; pass
before=<oldest ts returned> to read further back.
"""

from __future__ import annotations

import collections
import re
import time
from typing import Any

from .cache import SKIP_SUBTYPES, State, compact, counts, record, top_level
from .slackapi import CONV_TYPES, SlackCaller, SlackError
from .ts import ZERO, iso, max_ts, newer, now_ts, parse_cursor, ts_key

MAX_MESSAGES = 100
MAX_CHANNELS_PER_CALL = 10
_WATCH_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


class ToolFailure(Exception):
    pass


def _clip_int(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(v)))


class Tools:
    def __init__(self, slack: SlackCaller, state: State):
        self.slack = slack
        self.s = state

    # ----------------------------------------------------------- helpers
    @property
    def d(self):
        return self.s.directory

    @property
    def w(self):
        return self.s.window

    def _ready(self) -> None:
        if not self.d.ready:
            raise ToolFailure("not ready yet: still loading people and conversations from Slack")

    def _cid(self, ref: str) -> str:
        try:
            return self.d.resolve_channel(ref)
        except ValueError as exc:
            raise ToolFailure(str(exc)) from None

    def _name(self, cid: str) -> str:
        return self.d.conv_label(cid)

    def _type(self, cid: str) -> str | None:
        return (self.d.convs.get(cid) or {}).get("type")

    async def _api(self, method: str, **params: Any) -> dict:
        try:
            return await self.slack.call(method, **params)
        except SlackError as exc:
            raise ToolFailure(str(exc)) from None

    def _records(self, msgs: list[dict], cid: str) -> list[dict]:
        out = [record(m, cid, self.d) for m in msgs
               if m.get("ts") and m.get("subtype") not in SKIP_SUBTYPES and not m.get("hidden")]
        out.sort(key=lambda r: ts_key(r["ts"]))
        return out

    async def fetch_since(self, cid: str, after: str, limit: int,
                          before: str | None = None) -> tuple[list[dict], bool, str]:
        """Top-level messages in cid newer than after (and older than before), oldest first.

        Returns (records, more_older, source) with source cache / window / api.
        """
        latest = self.w.known_latest(cid)
        if before is None and cid in self.w.synced and latest is not None and not newer(latest, after):
            self.w.served["cache"] += 1
            return [], False, "cache"
        if before is None and self.w.covers(cid, after):
            recs = self.w.since(cid, after)
            self.w.served["window"] += 1
            return recs[-limit:], len(recs) > limit, "window"
        data = await self._api("conversations.history", channel=cid, oldest=after, latest=before,
                               limit=limit, inclusive=False)
        self.w.served["api"] += 1
        return self._records(data.get("messages") or [], cid), bool(data.get("has_more")), "api"

    def _keep(self, rec: dict, *, author_ids: set[str], exclude_bots: bool, contains: str,
              include_system: bool = True) -> bool:
        if author_ids and rec.get("author_id") not in author_ids:
            return False
        if exclude_bots and rec.get("bot"):
            return False
        if contains and contains not in (rec.get("text") or "").lower():
            return False
        if not include_system and not counts(rec, None):
            return False
        return True

    def _author_ids(self, refs: list[str] | None) -> set[str]:
        out = set()
        for r in refs or []:
            try:
                out.add(self.d.find_user(str(r).lstrip("@")))
            except ValueError as exc:
                raise ToolFailure(str(exc)) from None
        return out

    # -------------------------------------------------------- base tools
    async def channels_list(self, channel_types: list[str] | None, query: str | None, limit: int) -> dict:
        self._ready()
        try:
            cids, _ = self.d.select(None, channel_types)
        except ValueError as exc:
            raise ToolFailure(str(exc)) from None
        q = (query or "").lower().lstrip("#@")
        rows = []
        for cid in cids:
            label = self._name(cid)
            if q and q not in label.lower():
                continue
            row = {"id": cid, "name": label, "type": self._type(cid)}
            lt = self.w.known_latest(cid)
            if lt:
                row["latest_at"] = iso(lt)
            rows.append(row)
        rows.sort(key=lambda r: (CONV_TYPES.index(r["type"]), r.get("latest_at") is None, r["name"]))
        lim = _clip_int(limit, 1, 1000)
        out = {"count": len(rows), "channels": rows[:lim]}
        if len(rows) > lim:
            out["more"] = len(rows) - lim
        return out

    async def conversations_history(self, channel: str, limit: int, oldest: str | None, latest: str | None,
                                    max_chars: int) -> dict:
        self._ready()
        cid = self._cid(channel)
        o = parse_cursor(oldest, "oldest") if oldest else None
        l = parse_cursor(latest, "latest") if latest else None
        data = await self._api("conversations.history", channel=cid, oldest=o, latest=l,
                               limit=_clip_int(limit, 1, 200), inclusive=False)
        recs = self._records(data.get("messages") or [], cid)
        return {"channel_id": cid, "channel": self._name(cid), "count": len(recs),
                "more_older": bool(data.get("has_more")),
                "messages": [compact(r, _clip_int(max_chars, 20, 4000)) for r in recs]}

    async def conversations_replies(self, channel: str, thread_ts: str, limit: int, max_chars: int) -> dict:
        self._ready()
        cid = self._cid(channel)
        data = await self._api("conversations.replies", channel=cid, ts=parse_cursor(thread_ts, "thread_ts"),
                               limit=_clip_int(limit, 1, 200))
        recs = self._records(data.get("messages") or [], cid)
        return {"channel_id": cid, "channel": self._name(cid), "thread_ts": thread_ts, "count": len(recs),
                "more": bool(data.get("has_more")),
                "messages": [compact(r, _clip_int(max_chars, 20, 4000)) for r in recs]}

    async def search_messages(self, query: str, count: int, sort: str, max_chars: int) -> dict:
        self._ready()
        if not query.strip():
            raise ToolFailure("query is empty")
        data = await self._api("search.messages", query=query, count=_clip_int(count, 1, 100),
                               sort=sort if sort in ("timestamp", "score") else "timestamp", sort_dir="desc",
                               highlight=False)
        block = data.get("messages") or {}
        rows = []
        for m in block.get("matches") or []:
            cid = (m.get("channel") or {}).get("id") or "?"
            row = compact(record(m, cid, self.d), _clip_int(max_chars, 20, 4000))
            row["channel_id"] = cid
            row["channel"] = self._name(cid) if cid in self.d.convs else "#" + ((m.get("channel") or {}).get("name") or cid)
            rows.append(row)
        return {"query": query, "total": block.get("total", len(rows)), "count": len(rows), "messages": rows}

    async def users_search(self, query: str, limit: int, include_bots: bool) -> dict:
        self._ready()
        q = query.lower().lstrip("@")
        rows = []
        for u in self.d.users.values():
            if u["deleted"] or (u["is_bot"] and not include_bots):
                continue
            hay = " ".join(filter(None, [u.get("name"), u.get("display_name"), u.get("real_name"), u.get("title")])).lower()
            if q in hay:
                rows.append({k: v for k, v in u.items() if v not in (None, False) and k != "deleted"})
        rows.sort(key=lambda r: r.get("real_name") or r.get("name") or "")
        lim = _clip_int(limit, 1, 200)
        return {"count": len(rows), "users": rows[:lim]}

    async def user_info(self, user: str) -> dict:
        self._ready()
        try:
            uid = self.d.find_user(user.lstrip("@"))
        except ValueError as exc:
            raise ToolFailure(str(exc)) from None
        u = dict(self.d.users[uid])
        dm = next((c["id"] for c in self.d.convs.values() if c["type"] == "im" and c.get("user") == uid), None)
        if dm:
            u["dm_channel_id"] = dm
        u["is_you"] = uid == self.d.self_id
        return u

    async def usergroups_list(self) -> dict:
        self._ready()
        out: dict[str, Any] = {"count": len(self.d.groups), "groups": self.d.groups}
        if self.d.groups_error:
            out["error"] = self.d.groups_error
        return out

    # ---------------------------------------------------- snapshot tools
    def _unread_entry(self, cid: str) -> dict | None:
        """None when read, {"unknown": True} when the read state isn't known."""
        latest = self.w.known_latest(cid)
        lr = self.s.reads.last_read.get(cid)
        if latest is None or lr is None:
            return {"id": cid, "unknown": True}
        if not newer(latest, lr):
            return None
        dm = self._type(cid) in ("im", "mpim")
        info: dict[str, Any] = {"id": cid, "name": self._name(cid), "type": self._type(cid),
                                "latest_ts": latest, "latest_at": iso(latest), "last_read_at": iso(lr)}
        if self.w.covers(cid, lr):
            recs = [r for r in self.w.since(cid, lr) if counts(r, self.d.self_id)]
            if not recs:
                return None  # only housekeeping or your own messages since
            info["count"] = len(recs)
            info["mentions"] = len(recs) if dm else sum(1 for r in recs if r.get("mention"))
            info["source"] = "window"
        elif cid in self.s.reads.unread_display:
            info["count"] = self.s.reads.unread_display[cid]
            info["mentions"] = info["count"] if dm else None
            info["source"] = "slack"
        else:
            info["count"] = None
            info["mentions"] = None
            info["source"] = "cache"
        return info

    async def _count_with_api(self, info: dict) -> None:
        lr = self.s.reads.last_read[info["id"]]
        recs, more, _ = await self.fetch_since(info["id"], lr, MAX_MESSAGES)
        recs = [r for r in recs if counts(r, self.d.self_id)]
        dm = info["type"] in ("im", "mpim")
        info["count"] = f"{len(recs)}+" if more else len(recs)
        info["mentions"] = len(recs) if dm else sum(1 for r in recs if r.get("mention"))
        info["source"] = "api"

    async def snapshot_unread(self, include_dms: bool, mentions_only: bool, channel_types: list[str] | None,
                              max_channels: int, api_counts: int) -> dict:
        self._ready()
        try:
            cids, _ = self.d.select(None, channel_types)
        except ValueError as exc:
            raise ToolFailure(str(exc)) from None
        chans, dms, unknown = [], [], 0
        for cid in cids:
            is_dm = self._type(cid) in ("im", "mpim")
            if is_dm and not include_dms:
                continue
            info = self._unread_entry(cid)
            if info is None:
                continue
            if info.get("unknown"):
                unknown += 1
                continue
            (dms if is_dm else chans).append(info)
        budget = _clip_int(api_counts, 0, MAX_CHANNELS_PER_CALL)
        for info in sorted((i for i in chans + dms if i["count"] is None),
                           key=lambda i: ts_key(i["latest_ts"]), reverse=True)[:budget]:
            await self._count_with_api(info)
            if info["count"] == 0:
                (dms if info in dms else chans).remove(info)
        if mentions_only:
            chans = [c for c in chans if c.get("mentions")]
            dms = [c for c in dms if c.get("mentions")]

        def order(r):
            return (r.get("mentions") or 0, ts_key(r["latest_ts"]))
        chans.sort(key=order, reverse=True)
        dms.sort(key=order, reverse=True)
        for r in chans + dms:
            r.pop("latest_ts", None)
        lim = _clip_int(max_channels, 1, 200)
        out: dict[str, Any] = {
            "as_of": iso(now_ts()),
            "read_state_as_of": iso(f"{self.s.reads.polled_at:.6f}") if self.s.reads.polled_at else None,
            "live": self.w.connected,
            "totals": {"channels": len(chans), "dms": len(dms),
                       "mentions": sum(r["mentions"] or 0 for r in chans + dms),
                       "count_unknown": sum(1 for r in chans + dms if r["count"] is None)},
            "channels": chans[:lim],
            "dms": dms[:lim],
        }
        if len(chans) > lim:
            out["more_channels"] = len(chans) - lim
        if len(dms) > lim:
            out["more_dms"] = len(dms) - lim
        if unknown:
            out["read_state_unknown"] = unknown
        return out

    async def snapshot_cursors(self, channel_ids: list[str] | None, channel_types: list[str] | None,
                               known: dict[str, str] | None, changed_only: bool) -> dict:
        self._ready()
        known_ts: dict[str, str] = {}
        missing: list[str] = []
        for ref, ts in (known or {}).items():
            try:
                known_ts[self.d.resolve_channel(ref)] = parse_cursor(ts, "known") or ZERO
            except ValueError:
                missing.append(str(ref))
        if not channel_ids and not channel_types and not known_ts and not missing:
            raise ToolFailure("give channel_ids, channel_types or known")
        cids: list[str] = []
        if channel_ids or channel_types:
            try:
                cids, miss = self.d.select(channel_ids, channel_types)
            except ValueError as exc:
                raise ToolFailure(str(exc)) from None
            missing += miss
        for cid in known_ts:
            if cid not in cids:
                cids.append(cid)
        cursors: dict[str, str | None] = {}
        changed = []
        for cid in cids:
            latest = self.w.known_latest(cid)
            cursors[cid] = latest
            if known_ts and latest and newer(latest, known_ts.get(cid, ZERO)):
                changed.append({"id": cid, "name": self._name(cid), "latest_ts": latest, "latest_at": iso(latest)})
        out: dict[str, Any] = {"as_of": iso(now_ts()), "live": self.w.connected}
        if known_ts:
            out["changed"] = changed
        ids = {c["id"] for c in changed}
        out["cursors"] = {k: v for k, v in cursors.items() if k in ids} if (changed_only and known_ts) else cursors
        unknown = [k for k, v in cursors.items() if v is None]
        if unknown:
            out["latest_unknown"] = unknown
        if missing:
            out["not_found"] = sorted(set(missing))
        return out

    async def snapshot_messages(self, channel: str, after: str, before: str | None, limit: int,
                                author_ids: list[str] | None, exclude_bots: bool, contains: str | None,
                                max_chars: int, mode: str) -> dict:
        self._ready()
        cid = self._cid(channel)
        a = parse_cursor(after, "after")
        if a is None:
            raise ToolFailure("after is required")
        b = parse_cursor(before, "before") if before else None
        recs, more, source = await self.fetch_since(cid, a, _clip_int(limit, 1, MAX_MESSAGES), b)
        authors = self._author_ids(author_ids)
        kept = [r for r in recs if self._keep(r, author_ids=authors, exclude_bots=exclude_bots,
                                              contains=(contains or "").lower())]
        out: dict[str, Any] = {"channel_id": cid, "channel": self._name(cid), "source": source,
                               "count": len(kept), "scanned": len(recs),
                               "next_after": recs[-1]["ts"] if recs else a, "more_older": more}
        if mode == "count":
            out["newest_at"] = iso(kept[-1]["ts"]) if kept else None
        else:
            out["messages"] = [compact(r, _clip_int(max_chars, 20, 4000)) for r in kept]
        return out

    async def _activity(self, cids: list[str], cursors: dict[str, str], *, mode: str, per_channel: int,
                        max_channels: int, exclude_bots: bool, max_chars: int,
                        include_threads: bool) -> tuple[dict, dict[str, str], list[str]]:
        """Shared by snapshot_activity and snapshot_watch. Returns (result, newest ts seen per cid, cids not fetched)."""
        def has_new(cid):
            latest = self.w.known_latest(cid)
            if latest is None or cid not in self.w.synced:
                return True  # unknown: has to be fetched
            if newer(latest, cursors[cid]):
                return True
            return include_threads and self.w.covers(cid, cursors[cid]) and \
                newer(self.w.latest_reply.get(cid), cursors[cid])
        active = [c for c in cids if has_new(c)]
        free = [c for c in active if self.w.covers(c, cursors[c])]
        paid = sorted((c for c in active if c not in free),
                      key=lambda c: ts_key(self.w.known_latest(c)), reverse=True)
        skipped = paid[max_channels:]
        rows, api_calls, newest = [], 0, {}
        for cid in free + paid[:max_channels]:
            recs, more, source = await self.fetch_since(cid, cursors[cid], MAX_MESSAGES)
            api_calls += source == "api"
            replies = self.w.since(cid, cursors[cid], replies=True) if (include_threads and source == "window") else []
            seen = max_ts(*(r["ts"] for r in recs), *(r["ts"] for r in replies))
            if seen:
                newest[cid] = seen
            recs = [r for r in recs if counts(r, self.d.self_id) and not (exclude_bots and r.get("bot"))]
            replies = [r for r in replies if counts(r, self.d.self_id) and not (exclude_bots and r.get("bot"))]
            threads_active = [r for r in recs if r.get("latest_reply") and newer(r["latest_reply"], cursors[cid])] \
                if include_threads and source == "api" else []
            if not recs and not replies and not threads_active:
                continue
            row: dict[str, Any] = {"id": cid, "name": self._name(cid), "type": self._type(cid),
                                   "count": f"{len(recs)}+" if more else len(recs),
                                   "authors": dict(collections.Counter(r["author"] for r in recs + replies).most_common(5)),
                                   "latest_at": iso(max_ts(*(r["ts"] for r in recs + replies))),
                                   "source": source}
            mentions = sum(1 for r in recs + replies if r.get("mention"))
            if mentions:
                row["mentions"] = mentions
            if include_threads and source == "window":
                row["thread_replies"] = len(replies)
            if threads_active:
                row["threads_with_new_replies"] = len(threads_active)
            if mode != "counts":
                take = recs if mode == "messages" else recs[-per_channel:]
                row["messages"] = [compact(r, max_chars) for r in take]
                if replies:
                    row["replies"] = [compact(r, max_chars) for r in (replies if mode == "messages" else replies[-per_channel:])]
            rows.append(row)
        rows.sort(key=lambda r: (r.get("mentions", 0), r["latest_at"] or ""), reverse=True)
        result: dict[str, Any] = {"checked": len(cids), "active": len(active), "api_requests": api_calls,
                                  "channels": rows}
        if skipped:
            result["not_fetched"] = [{"id": c, "name": self._name(c), "latest_at": iso(self.w.known_latest(c))}
                                     for c in skipped]
        return result, newest, skipped

    @staticmethod
    def _activity_args(mode: str, per_channel: int, max_channels: int, exclude_bots: bool, max_chars: int,
                       include_threads: bool) -> dict:
        if mode not in ("counts", "headlines", "messages"):
            raise ToolFailure("mode must be counts, headlines or messages")
        return {"mode": mode, "per_channel": _clip_int(per_channel, 1, 20),
                "max_channels": _clip_int(max_channels, 1, MAX_CHANNELS_PER_CALL),
                "exclude_bots": exclude_bots, "max_chars": _clip_int(max_chars, 20, 4000),
                "include_threads": include_threads}

    async def snapshot_activity(self, since: str, channel_ids: list[str] | None, channel_types: list[str] | None,
                                **activity: Any) -> dict:
        self._ready()
        s = parse_cursor(since, "since")
        if s is None:
            raise ToolFailure("since is required")
        try:
            cids, missing = self.d.select(channel_ids, channel_types)
        except ValueError as exc:
            raise ToolFailure(str(exc)) from None
        if not cids:
            raise ToolFailure("no conversations matched")
        result, _, _ = await self._activity(cids, {c: s for c in cids}, **self._activity_args(**activity))
        out = {"as_of": iso(now_ts()), "since": iso(s), "live": self.w.connected, **result}
        if missing:
            out["not_found"] = missing
        return out

    async def snapshot_watch(self, watch: str, channel_ids: list[str] | None, channel_types: list[str] | None,
                             since: str | None, advance: bool, remove_channel_ids: list[str] | None,
                             delete: bool, **activity: Any) -> dict:
        self._ready()
        name = str(watch or "")
        if not _WATCH_NAME.match(name):
            raise ToolFailure("watch must be lowercase letters, digits, - or _, up to 40 characters")
        store = self.s.watches
        if delete:
            existed = store.data.pop(name, None) is not None
            store.save()
            return {"watch": name, "deleted": existed}
        args = self._activity_args(**activity)
        added: list[str] = []
        missing: list[str] = []
        if channel_ids or channel_types:
            try:
                added, missing = self.d.select(channel_ids, channel_types)
            except ValueError as exc:
                raise ToolFailure(str(exc)) from None
        s = parse_cursor(since, "since") if since else None
        existing = store.data.get(name)
        if existing is None and not added:
            raise ToolFailure(f"no watch named {name!r}; give channel_ids or channel_types to create it")
        entry = existing or {"channels": {}, "created_at": iso(now_ts())}
        cursors: dict[str, str] = entry["channels"]
        new_ids = set()
        for cid in added:
            if cid not in cursors:
                cursors[cid] = s if s is not None else (self.w.known_latest(cid) or now_ts())
                new_ids.add(cid)
        for ref in remove_channel_ids or []:
            try:
                cursors.pop(self.d.resolve_channel(ref), None)
            except ValueError:
                cursors.pop(str(ref), None)
        present = [c for c in cursors if c in self.d.convs]
        gone = [c for c in cursors if c not in self.d.convs]
        check = [c for c in present if not (c in new_ids and s is None)]
        result, newest, skipped = await self._activity(check, {c: cursors[c] for c in check}, **args)
        if advance:
            for cid in check:
                if cid in skipped:
                    continue  # not fetched: keep its cursor so the next run still sees it
                old = cursors[cid]
                cursors[cid] = max_ts(old, newest.get(cid), self.w.known_latest(cid) if cid not in newest else None) or old
            entry["last_run"] = iso(now_ts())
        store.data[name] = entry
        store.save()
        out: dict[str, Any] = {"watch": name, "as_of": iso(now_ts()), "last_run": entry.get("last_run"),
                               "channels_watched": len(cursors), "live": self.w.connected, **result}
        if new_ids:
            out["added"] = len(new_ids)
        if gone or missing:
            out["not_found"] = sorted(set(gone + missing))
        if not store.persistent:
            out["warning"] = "state dir not writable: cursors are lost when the server restarts"
        return out

    async def snapshot_mentions(self, after: str | None, limit: int, direct_only: bool, unread_only: bool,
                                include_dms: bool, max_chars: int) -> dict:
        self._ready()
        a = parse_cursor(after, "after") if after else None
        lim = _clip_int(limit, 1, 100)
        mc = _clip_int(max_chars, 20, 4000)
        member = list(self.d.convs)
        use_window = a is not None and self.w.connected and all(self.w.covers(c, a) for c in member)
        rows: list[dict] = []
        notes: list[str] = []
        if use_window:
            self.w.served["window"] += 1
            for cid in member:
                is_dm = self._type(cid) in ("im", "mpim")
                for r in self.w.buffers.get(cid, ()):
                    if not newer(r["ts"], a) or r.get("author_id") == self.d.self_id:
                        continue
                    kind = r.get("mention") or ("dm" if is_dm and include_dms else None)
                    if kind and (not direct_only or kind in ("direct", "dm")):
                        rows.append(self._mention_row(r, cid, kind, mc))
            source = "window"
        else:
            if not self.d.self_id:
                raise ToolFailure("your user ID isn't known yet")
            data = await self._api("search.messages", query=f"<@{self.d.self_id}>", count=lim,
                                   sort="timestamp", sort_dir="desc", highlight=False)
            self.w.served["api"] += 1
            for m in (data.get("messages") or {}).get("matches") or []:
                if a and not newer(m.get("ts"), a):
                    continue
                if m.get("user") == self.d.self_id:
                    continue
                cid = (m.get("channel") or {}).get("id") or "?"
                r = record(m, cid, self.d)
                rows.append(self._mention_row(r, cid, r.get("mention") or "direct", mc))
            source = "search"
            notes.append("search finds direct @-mentions only; group, @here/@channel and DMs come from the "
                         "live window when it covers the range")
        if unread_only:
            rows = [r for r in rows if newer(r["ts"], self.s.reads.last_read.get(r["channel_id"], ZERO))]
        rows.sort(key=lambda r: ts_key(r["ts"]), reverse=True)
        rows = rows[:lim]
        out: dict[str, Any] = {"source": source, "count": len(rows),
                               "next_after": max_ts(*(r["ts"] for r in rows)) or a, "mentions": rows}
        if notes:
            out["note"] = notes[0]
        return out

    def _mention_row(self, r: dict, cid: str, kind: str, max_chars: int) -> dict:
        row = compact(r, max_chars)
        row["kind"] = kind
        row["channel_id"] = cid
        row["channel"] = self._name(cid)
        row.pop("mention", None)
        return row

    async def snapshot_cache_status(self) -> dict:
        w, reads, d = self.w, self.s.reads, self.d
        return {
            "ready": d.ready,
            "live": w.connected,
            "connected_at": iso(w.connected_at),
            "connections": w.connections,
            "gaps_after_reconnect": w.gaps,
            "channels_synced": len(w.synced),
            "channels_buffered": len(w.buffers),
            "messages_buffered": sum(len(b) for b in w.buffers.values()),
            "per_channel_cap": w.per_channel,
            "events": dict(w.events),
            "answers": dict(w.served),
            "read_states": {"known": len(reads.last_read), "without_last_read": len(reads.missing),
                            "polled_at": iso(f"{reads.polled_at:.6f}") if reads.polled_at else None,
                            "errors": reads.errors},
            "directory": {"users": len(d.users), "conversations": len(d.convs), "your_groups": len(d.my_groups),
                          "refreshed_at": iso(f"{d.refreshed_at:.6f}") if d.refreshed_at else None},
            "api_calls": dict(getattr(self.slack, "calls", {}) or {}),
            "watches": {k: {"channels": len(v.get("channels", {})), "last_run": v.get("last_run")}
                        for k, v in self.s.watches.data.items()},
            "watches_persistent": self.s.watches.persistent,
            "uptime_s": int(time.time() - self.s.started),
        }
