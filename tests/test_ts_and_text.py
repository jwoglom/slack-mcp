import pytest

from slack_mcp.slackapi import Directory, mention_kind, plain_text, write_scopes
from slack_mcp.ts import iso, newer, parse_cursor


def test_parse_cursor_forms():
    assert parse_cursor("1734300000.123456") == "1734300000.123456"
    assert parse_cursor("1734300000") == "1734300000.000000"
    assert parse_cursor("2024-12-15T22:00:00Z") == "1734300000.000000"
    assert parse_cursor("1h", now=1734300000.0) == "1734296400.000000"
    assert parse_cursor("") is None
    with pytest.raises(ValueError):
        parse_cursor("yesterday-ish")


def test_compare_and_iso():
    assert newer("1734300000.000010", "1734300000.000009")
    assert not newer("1734300000.000009", "1734300000.000010")
    assert iso("1734300000.500000") == "2024-12-15T22:00:00Z"


def test_plain_text_and_mentions():
    d = Directory(self_id="UME", users={"UME": {"display_name": "james"}, "UANN": {"real_name": "Ann A"}},
                  convs={"CGEN": {"id": "CGEN", "type": "public", "name": "general"}}, my_groups={"SOPS": "ops"})
    raw = "hey <@UME> see <#CGEN> and <https://x.example/a|this> &amp; <!subteam^SOPS|@ops> <!here>"
    assert plain_text(raw, d) == "hey @james see #general and this & @ops @here"
    assert mention_kind("<@UME> hi", d) == "direct"
    assert mention_kind("<!subteam^SOPS> hi", d) == "group"
    assert mention_kind("<!subteam^SOTHER> hi", d) is None
    assert mention_kind("<!channel> hi", d) == "everyone"
    assert mention_kind("<@UANN> hi", d) is None


def test_write_scopes_detected():
    assert write_scopes(["channels:history", "search:read", "users:read"]) == []
    # Slack adds identify to user tokens on its own; it only reads who you are.
    assert write_scopes(["identify", "channels:history", "users:read"]) == []
    assert write_scopes(["chat:write", "channels:read", "reactions:write", "im:write", "admin.users:read"]) == \
        ["admin.users:read", "chat:write", "im:write", "reactions:write"]
