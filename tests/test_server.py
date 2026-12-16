import contextlib
import json

import httpx
from slack_mcp.server import build_app, build_mcp
from slack_mcp.tools import Tools

TOKEN = "t" * 40
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
HDRS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


@contextlib.asynccontextmanager
async def serve(tools):
    mcp = build_mcp(tools)
    app = build_app(mcp, TOKEN)
    async with mcp.session_manager.run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://slack-mcp.svc") as c:
            yield c


async def test_auth(env):
  async with serve(env[2]) as client:
    r = await client.post("/mcp", json=INIT, headers=HDRS)
    assert r.status_code == 401
    r = await client.post("/mcp", json=INIT, headers={**HDRS, "authorization": "Bearer wrong"})
    assert r.status_code == 401
    r = await client.get("/healthz")
    assert r.status_code == 200
    r = await client.post("/mcp", json=INIT, headers={**HDRS, "authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200
    r = await client.post(f"/{TOKEN}/mcp", json=INIT, headers=HDRS)
    assert r.status_code == 200


async def test_tools_over_http(env):
  async with serve(env[2]) as client:
    h = {**HDRS, "authorization": f"Bearer {TOKEN}"}
    r = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=h)
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert {"snapshot_unread", "snapshot_watch", "snapshot_mentions", "search_messages"} <= names
    r = await client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                          "params": {"name": "channels_list", "arguments": {"channel_types": ["public"]}}})
    body = json.loads(r.json()["result"]["content"][0]["text"])
    assert [c["name"] for c in body["channels"]] == ["#alerts", "#general"]
    r = await client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                          "params": {"name": "snapshot_messages", "arguments": {"channel": "#nope", "after": "1h"}}})
    assert r.json()["result"]["isError"] is True
