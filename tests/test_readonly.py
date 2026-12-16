import pytest

from slack_mcp.slackapi import READ_METHODS, ReadOnlySlack, SlackError


class Recorder:
    def __init__(self):
        self.called = []

    async def api_call(self, method, params=None):
        self.called.append(method)
        return {"ok": True}


async def test_refuses_non_read_methods():
    rec = Recorder()
    s = ReadOnlySlack("xoxp-test", client=rec)
    for m in ("chat.postMessage", "reactions.add", "conversations.mark", "chat.delete", "files.upload"):
        with pytest.raises(SlackError):
            await s.call(m, channel="C1")
    assert rec.called == []
    await s.call("conversations.history", channel="C1")
    assert rec.called == ["conversations.history"]


def test_allowlist_is_reads_only():
    for m in READ_METHODS:
        verb = m.split(".", 1)[1]
        assert verb in {"test", "info", "list", "conversations", "history", "replies", "messages"}, m


async def test_server_refuses_write_scoped_token(fake, tmp_path):
    from slack_mcp.cache import ReadStates, State, Watches, Window
    from slack_mcp.events import Background
    from slack_mcp.slackapi import Directory

    fake.last_scopes = ["channels:history", "chat:write"]
    st = State(Directory(), Window(), ReadStates(), Watches(str(tmp_path)))
    with pytest.raises(SystemExit):
        await Background(fake, st, app_token=None).check_token()
    await Background(fake, st, app_token=None, allow_write_scopes=True).check_token()
