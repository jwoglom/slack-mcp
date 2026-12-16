import time

from conftest import ME, msg

from slack_mcp.cache import Watches
from slack_mcp.events import Background
from slack_mcp.ts import norm

T0 = time.time()


def ts(offset: float) -> str:
    return norm(T0 + offset)


async def connect(fake, state):
    bg = Background(fake, state, app_token=None)
    state.window.on_connect()
    state.window.connected_at = ts(0)
    await bg.resync()
    return bg


def event(bg, cid, **m):
    bg.handle_event({"type": "message", "channel": cid, **m})


async def test_cache_answers_without_api(env):
    fake, state, tools = env
    fake.history["CGEN"] = [msg(ts(-100))]
    await connect(fake, state)
    before = fake.calls.get("conversations.history", 0)
    out = await tools.snapshot_messages("#general", ts(-50), None, 25, None, False, None, 200, "messages")
    assert out["source"] == "cache" and out["count"] == 0
    assert fake.calls["conversations.history"] == before


async def test_window_then_api(env):
    fake, state, tools = env
    fake.history["CGEN"] = [msg(ts(-100), text="old")]
    bg = await connect(fake, state)
    event(bg, "CGEN", ts=ts(1), user="UANN", text="new one")
    event(bg, "CGEN", ts=ts(1), user="UANN", text="new one")  # retried event: deduped
    out = await tools.snapshot_messages("CGEN", ts(0), None, 25, None, False, None, 200, "messages")
    assert out["source"] == "window" and [m["text"] for m in out["messages"]] == ["new one"]
    assert out["next_after"] == ts(1)
    # Cursor before the window started: has to ask Slack.
    fake.history["CGEN"].append(msg(ts(1), text="new one"))
    out = await tools.snapshot_messages("CGEN", ts(-200), None, 25, None, False, None, 200, "messages")
    assert out["source"] == "api" and out["count"] == 2


async def test_newest_first_limit_sets_more_older(env):
    fake, state, tools = env
    fake.history["CGEN"] = [msg(ts(-100 + i), text=str(i)) for i in range(5)]
    out = await tools.snapshot_messages("CGEN", ts(-1000), None, 2, None, False, None, 200, "messages")
    assert [m["text"] for m in out["messages"]] == ["3", "4"] and out["more_older"] is True


async def test_unread_counts_and_own_messages(env):
    fake, state, tools = env
    fake.history["CGEN"] = [msg(ts(-100))]
    fake.last_read = {"CGEN": ts(-200), "CALR": ts(0.5), "GPRV": ts(-10), "DANN": ts(0.5)}
    bg = await connect(fake, state)
    await bg.poll_read_states()
    event(bg, "CALR", ts=ts(1), user="UBOT", bot_id="B1", text="disk full <!here>")
    event(bg, "CALR", ts=ts(2), user="UBOB", subtype="channel_join", text="joined")
    event(bg, "DANN", ts=ts(3), user="UANN", text="ping")
    out = await tools.snapshot_unread(True, False, None, 20, 0)
    chans = {c["name"]: c for c in out["channels"]}
    assert chans["#alerts"]["count"] == 1 and chans["#alerts"]["mentions"] == 1
    assert chans["#general"]["count"] is None          # last read before the window started
    assert out["dms"][0]["name"] == "@ann" and out["dms"][0]["mentions"] == 1
    assert "#secret" not in chans                       # nothing newer than last_read
    # api_counts fills in the unknown one
    out = await tools.snapshot_unread(True, False, None, 20, 1)
    assert {c["name"]: c for c in out["channels"]}["#general"]["count"] == 1
    # Replying yourself reads the DM
    event(bg, "DANN", ts=ts(4), user=ME, text="pong")
    out = await tools.snapshot_unread(True, False, None, 20, 0)
    assert out["dms"] == []


async def test_cursors_changed_only(env):
    fake, state, tools = env
    fake.history["CGEN"] = [msg(ts(-100))]
    bg = await connect(fake, state)
    event(bg, "CALR", ts=ts(5), user="UBOT", bot_id="B1", text="x")
    out = await tools.snapshot_cursors(None, None, {"#general": ts(-100), "#alerts": ts(0)}, True)
    assert [c["name"] for c in out["changed"]] == ["#alerts"]
    assert out["cursors"] == {"CALR": ts(5)}


async def test_activity_free_paid_and_threads(env):
    fake, state, tools = env
    fake.history["CGEN"] = [msg(ts(-100), text="before window")]
    bg = await connect(fake, state)
    event(bg, "CALR", ts=ts(1), user="UBOT", bot_id="B1", text="alert 1")
    event(bg, "CALR", ts=ts(2), user="UANN", text="reply", thread_ts=ts(1))
    out = await tools.snapshot_activity(ts(0), None, None, mode="headlines", per_channel=3, max_channels=5,
                                        exclude_bots=False, max_chars=140, include_threads=True)
    assert out["api_requests"] == 0
    row = out["channels"][0]
    assert row["name"] == "#alerts" and row["count"] == 1 and row["thread_replies"] == 1 and row["source"] == "window"
    # since before the window: general has something newer and costs a request
    out = await tools.snapshot_activity(ts(-200), ["#general"], None, mode="counts", per_channel=3, max_channels=5,
                                        exclude_bots=False, max_chars=140, include_threads=True)
    assert out["api_requests"] == 1 and out["channels"][0]["count"] == 1


async def test_activity_caps_api_requests(env):
    fake, state, tools = env
    for c in ("CGEN", "CALR", "GPRV"):
        fake.history[c] = [msg(ts(-100), text=c)]
    await connect(fake, state)
    out = await tools.snapshot_activity(ts(-200), None, ["public", "private"], mode="counts", per_channel=3,
                                        max_channels=2, exclude_bots=False, max_chars=140, include_threads=True)
    assert out["api_requests"] == 2 and len(out["not_fetched"]) == 1


async def test_watch_lifecycle(env, tmp_path):
    fake, state, tools = env
    fake.history["CGEN"] = [msg(ts(-100))]
    bg = await connect(fake, state)
    kw = dict(mode="counts", per_channel=3, max_channels=5, exclude_bots=False, max_chars=140, include_threads=True)
    out = await tools.snapshot_watch("daily", ["#general", "#alerts", "#nope"], None, None, True, None, False, **kw)
    assert out["added"] == 2 and out["channels"] == [] and out["not_found"] == ["#nope"]
    event(bg, "CGEN", ts=ts(1), user="UANN", text="news")
    out = await tools.snapshot_watch("daily", None, None, None, True, None, False, **kw)
    assert [c["name"] for c in out["channels"]] == ["#general"] and out["api_requests"] == 0
    out = await tools.snapshot_watch("daily", None, None, None, True, None, False, **kw)
    assert out["channels"] == []
    # cursors survive a restart
    again = Watches(str(tmp_path))
    assert again.data["daily"]["channels"]["CGEN"] == ts(1)
    out = await tools.snapshot_watch("daily", None, None, None, True, None, True, **kw)
    assert out["deleted"] is True


async def test_watch_keeps_cursor_for_unfetched(env):
    fake, state, tools = env
    for c in ("CGEN", "CALR"):
        fake.history[c] = [msg(ts(-100), text=c)]
    await connect(fake, state)
    kw = dict(mode="counts", per_channel=3, max_channels=1, exclude_bots=False, max_chars=140, include_threads=True)
    await tools.snapshot_watch("w", ["CGEN", "CALR"], None, ts(-200), True, None, False, **kw)
    cur = state.watches.data["w"]["channels"]
    assert sorted(cur.values()) == sorted([ts(-100), ts(-200)])  # one fetched, one skipped and kept


async def test_mentions_window_and_search(env):
    fake, state, tools = env
    fake.history["CGEN"] = [msg(ts(-10), text="older")]
    bg = await connect(fake, state)
    event(bg, "CGEN", ts=ts(1), user="UANN", text=f"<@{ME}> look")
    event(bg, "CGEN", ts=ts(2), user="UBOB", text="<!subteam^SOPS> deploy")
    event(bg, "DANN", ts=ts(3), user="UANN", text="dm")
    event(bg, "CGEN", ts=ts(4), user=ME, text=f"<@{ME}> note to self")
    out = await tools.snapshot_mentions(ts(0), 25, False, False, True, 160)
    assert out["source"] == "window"
    assert [m["kind"] for m in out["mentions"]] == ["dm", "group", "direct"]
    out = await tools.snapshot_mentions(ts(0), 25, True, False, True, 160)
    assert [m["kind"] for m in out["mentions"]] == ["dm", "direct"]
    # before the window: one search
    fake.search_matches = [{"ts": ts(-50), "user": "UANN", "text": f"<@{ME}> old", "channel": {"id": "CGEN", "name": "general"}}]
    out = await tools.snapshot_mentions(ts(-100), 25, False, False, True, 160)
    assert out["source"] == "search" and out["count"] == 1 and fake.calls["search.messages"] == 1


async def test_reconnect_gap_restarts_channel_window(env):
    fake, state, tools = env
    bg = await connect(fake, state)
    event(bg, "CGEN", ts=ts(1), user="UANN", text="seen")
    state.window.on_disconnect()
    fake.history["CGEN"] = [msg(ts(1), text="seen"), msg(ts(2), text="missed")]
    state.window.on_connect()
    await bg.resync()
    assert state.window.gaps == 1
    assert not state.window.covers("CGEN", ts(1))       # the missed message isn't in the window
    assert state.window.covers("CGEN", ts(2))
    assert state.window.covers("CALR", ts(0))            # nothing missed there


async def test_edit_and_delete_events(env):
    fake, state, tools = env
    bg = await connect(fake, state)
    event(bg, "CGEN", ts=ts(1), user="UANN", text="typo")
    event(bg, "CGEN", ts=ts(2), user="UANN", text="gone")
    event(bg, "CGEN", subtype="message_changed", ts=ts(3), message={"ts": ts(1), "text": "fixed"})
    event(bg, "CGEN", subtype="message_deleted", ts=ts(4), deleted_ts=ts(2))
    out = await tools.snapshot_messages("CGEN", ts(0), None, 25, None, False, None, 200, "messages")
    assert [m["text"] for m in out["messages"]] == ["fixed"]
