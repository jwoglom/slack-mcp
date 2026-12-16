"""A fake Slack workspace for tests: only the read methods the server uses."""

from __future__ import annotations

import pytest

from slack_mcp.cache import ReadStates, State, Watches, Window
from slack_mcp.slackapi import READ_METHODS, Directory, SlackError
from slack_mcp.tools import Tools
from slack_mcp.ts import ts_key

ME = "UME"


def msg(ts, user="UANN", text="hi", **kw):
    return {"type": "message", "ts": ts, "user": user, "text": text, **kw}


class FakeSlack:
    def __init__(self):
        self.calls: dict[str, int] = {}
        self.log: list[tuple[str, dict]] = []
        self.last_scopes = ["channels:history", "channels:read", "search:read", "users:read"]
        self.users = [
            {"id": ME, "name": "james", "profile": {"real_name": "James W", "display_name": "james"}},
            {"id": "UANN", "name": "ann", "profile": {"real_name": "Ann A", "display_name": "ann"}},
            {"id": "UBOB", "name": "bob", "profile": {"real_name": "Bob B", "display_name": ""}},
            {"id": "UBOT", "name": "alertbot", "is_bot": True, "profile": {"real_name": "Alert Bot"}},
        ]
        self.convs = [
            {"id": "CGEN", "name": "general", "is_channel": True},
            {"id": "CALR", "name": "alerts", "is_channel": True},
            {"id": "GPRV", "name": "secret", "is_private": True},
            {"id": "DANN", "is_im": True, "user": "UANN"},
        ]
        self.history: dict[str, list[dict]] = {c["id"]: [] for c in self.convs}
        self.last_read: dict[str, str] = {}
        self.search_matches: list[dict] = []
        self.groups = [{"id": "SOPS", "handle": "ops", "name": "Ops", "users": [ME, "UBOB"]}]

    async def call(self, method, **params):
        assert method in READ_METHODS, method
        params = {k: v for k, v in params.items() if v is not None}
        self.calls[method] = self.calls.get(method, 0) + 1
        self.log.append((method, params))
        if method == "auth.test":
            return {"ok": True, "user_id": ME, "team": "bklan"}
        if method == "users.list":
            return {"members": self.users}
        if method == "users.conversations":
            return {"channels": self.convs}
        if method == "usergroups.list":
            return {"usergroups": self.groups}
        if method == "conversations.info":
            ch = params["channel"]
            out = {"id": ch}
            if ch in self.last_read:
                out["last_read"] = self.last_read[ch]
            return {"channel": out}
        if method == "conversations.history":
            msgs = sorted(self.history.get(params["channel"], []), key=lambda m: ts_key(m["ts"]), reverse=True)
            if "oldest" in params:
                msgs = [m for m in msgs if ts_key(m["ts"]) > ts_key(params["oldest"])]
            if "latest" in params:
                msgs = [m for m in msgs if ts_key(m["ts"]) < ts_key(params["latest"])]
            lim = params.get("limit", 100)
            return {"messages": msgs[:lim], "has_more": len(msgs) > lim}
        if method == "conversations.replies":
            return {"messages": [m for m in self.history.get(params["channel"], [])
                                 if m["ts"] == params["ts"] or m.get("thread_ts") == params["ts"]]}
        if method == "search.messages":
            return {"messages": {"total": len(self.search_matches), "matches": self.search_matches}}
        raise SlackError(f"{method}: not faked")


@pytest.fixture
def fake():
    return FakeSlack()


@pytest.fixture
async def env(fake, tmp_path):
    d = Directory()
    await d.refresh(fake)
    state = State(directory=d, window=Window(per_channel=50), reads=ReadStates(), watches=Watches(str(tmp_path)))
    return fake, state, Tools(fake, state)
