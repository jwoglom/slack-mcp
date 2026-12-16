"""Background work: directory refresh, Socket Mode events, resync, read-state polling.

Socket Mode is an outbound websocket (no public endpoint). Each new
connection starts with a "hello"; after it, every conversation's newest
message is fetched once (conversations.history limit=1) so the window knows
where it starts and can tell whether it missed anything while disconnected.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .cache import SKIP_SUBTYPES, State, record
from .slackapi import SlackCaller, SlackError, plain_text, write_scopes

log = logging.getLogger("slack_mcp")


class Background:
    def __init__(self, slack: SlackCaller, state: State, *, app_token: str | None,
                 read_state_poll_seconds: int = 300, directory_refresh_seconds: int = 900,
                 allow_write_scopes: bool = False):
        self.slack = slack
        self.s = state
        self.app_token = app_token
        self.poll_s = read_state_poll_seconds
        self.dir_s = directory_refresh_seconds
        self.allow_write_scopes = allow_write_scopes
        self.socket: Any = None
        self._tasks: list[asyncio.Task] = []
        self._resync_lock = asyncio.Lock()

    # ------------------------------------------------------------ startup
    async def check_token(self) -> None:
        """Fail closed if the token can write. Called before anything else."""
        me = await self.slack.call("auth.test")
        scopes = getattr(self.slack, "last_scopes", None)
        if scopes is None:
            log.warning("could not read the token's scopes; skipping the write-scope check")
            return
        bad = write_scopes(scopes)
        if bad and not self.allow_write_scopes:
            raise SystemExit(f"the Slack token has write scopes {bad}; this server is read-only. Remove them "
                             "from the Slack app (or set SLACK_ALLOW_WRITE_SCOPES=1)")
        if (me.get("bot_id") or "") and not me.get("user_id"):
            log.warning("token looks like a bot token: unread state will be the bot's, not yours")
        log.info("token ok: user %s in %s, scopes %s", me.get("user_id"), me.get("team"), ",".join(scopes))

    async def start(self) -> None:
        await self.check_token()
        await self.s.directory.refresh(self.slack)
        self._tasks.append(asyncio.create_task(self._directory_loop(), name="directory"))
        self._tasks.append(asyncio.create_task(self._read_state_loop(), name="read-states"))
        if self.app_token:
            await self._start_socket()
        else:
            log.warning("SLACK_APP_TOKEN not set: no live window; every snapshot read uses the API")

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self.socket is not None:
            try:
                await self.socket.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------- socket
    async def _start_socket(self) -> None:
        from slack_sdk.socket_mode.aiohttp import SocketModeClient
        from slack_sdk.web.async_client import AsyncWebClient

        self.socket = SocketModeClient(app_token=self.app_token, web_client=AsyncWebClient())
        self.socket.message_listeners.append(self._on_raw)
        self.socket.socket_mode_request_listeners.append(self._on_request)
        await self.socket.connect()

    async def _on_raw(self, client: Any, message: dict, raw: str | None) -> None:  # noqa: ARG002
        t = message.get("type")
        if t == "hello":
            self.s.window.on_connect()
            log.info("socket connected (connection %d)", self.s.window.connections)
            self._tasks.append(asyncio.create_task(self.resync(), name="resync"))
        elif t == "disconnect":
            self.s.window.on_disconnect()
            log.info("socket disconnect requested (%s)", message.get("reason"))

    async def _on_request(self, client: Any, req: Any) -> None:
        from slack_sdk.socket_mode.response import SocketModeResponse

        await client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        if req.type == "events_api":
            self.handle_event((req.payload or {}).get("event") or {})

    # ------------------------------------------------------------- events
    def handle_event(self, ev: dict) -> None:
        w, d = self.s.window, self.s.directory
        etype = ev.get("type")
        w.events[etype or "?"] += 1
        if etype != "message":
            return
        cid = ev.get("channel")
        if not cid:
            return
        st = ev.get("subtype")
        if st == "message_changed":
            m = ev.get("message") or {}
            if m.get("ts"):
                w.edit(cid, m["ts"], plain_text(m.get("text") or "", d))
            return
        if st == "message_deleted":
            if ev.get("deleted_ts"):
                w.delete(cid, ev["deleted_ts"])
            return
        if st in SKIP_SUBTYPES or ev.get("hidden") or not ev.get("ts"):
            return
        rec = record(ev, cid, d)
        w.add(rec)
        if d.self_id and ev.get("user") == d.self_id and "thread_ts" not in rec:
            self.s.reads.own_message(cid, ev["ts"])
        if cid not in d.convs:
            # A conversation we haven't listed yet (new DM, just joined): pick it up next refresh.
            w.events["unknown_conversation"] += 1

    async def resync(self) -> None:
        """Newest message per conversation after (re)connecting."""
        async with self._resync_lock:
            started = time.time()
            for cid in list(self.s.directory.convs):
                try:
                    data = await self.slack.call("conversations.history", channel=cid, limit=1, inclusive=False)
                except SlackError as exc:
                    log.warning("resync %s: %s", cid, exc)
                    continue
                msgs = [m for m in data.get("messages") or []
                        if m.get("subtype") not in SKIP_SUBTYPES and not m.get("hidden")]
                self.s.window.resynced(cid, msgs[0]["ts"] if msgs else None)
            log.info("resync: %d conversations in %.1fs, %d gaps so far",
                     len(self.s.window.synced), time.time() - started, self.s.window.gaps)

    # -------------------------------------------------------------- loops
    async def _directory_loop(self) -> None:
        while True:
            await asyncio.sleep(self.dir_s)
            before = set(self.s.directory.convs)
            try:
                await self.s.directory.refresh(self.slack)
            except Exception as exc:  # noqa: BLE001
                log.warning("directory refresh failed: %s", exc)
                continue
            new = set(self.s.directory.convs) - before
            if new and self.s.window.connected:
                for cid in new:
                    try:
                        data = await self.slack.call("conversations.history", channel=cid, limit=1)
                        msgs = data.get("messages") or []
                        self.s.window.resynced(cid, msgs[0]["ts"] if msgs else None)
                    except SlackError as exc:
                        log.warning("sync new conversation %s: %s", cid, exc)

    async def poll_read_states(self) -> None:
        reads = self.s.reads
        for cid in list(self.s.directory.convs):
            try:
                data = await self.slack.call("conversations.info", channel=cid)
                reads.apply_info(cid, data.get("channel") or {})
            except SlackError as exc:
                reads.errors += 1
                log.debug("read state %s: %s", cid, exc)
        reads.polled_at = time.time()

    async def _read_state_loop(self) -> None:
        while True:
            try:
                await self.poll_read_states()
            except Exception as exc:  # noqa: BLE001
                log.warning("read-state poll failed: %s", exc)
            await asyncio.sleep(self.poll_s)
