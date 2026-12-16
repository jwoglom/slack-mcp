"""Entry point: python -m slack_mcp (or the slack-mcp script)."""

from __future__ import annotations

import logging

import uvicorn

from .cache import ReadStates, State, Watches, Window
from .config import Settings
from .events import Background
from .server import build_app, build_mcp
from .slackapi import Directory, ReadOnlySlack
from .tools import Tools


def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    slack = ReadOnlySlack(settings.user_token)
    state = State(directory=Directory(), window=Window(per_channel=settings.window_per_channel),
                  reads=ReadStates(), watches=Watches(settings.state_dir))
    background = Background(slack, state, app_token=settings.app_token,
                            read_state_poll_seconds=settings.read_state_poll_seconds,
                            directory_refresh_seconds=settings.directory_refresh_seconds,
                            allow_write_scopes=settings.allow_write_scopes)
    app = build_app(build_mcp(Tools(slack, state)), settings.auth_token, background)
    logging.getLogger("slack_mcp").info("starting on %s:%d (live window %s, auth %s)", settings.host, settings.port,
                                        "on" if settings.app_token else "off",
                                        "bearer" if settings.auth_token else "DISABLED")
    # Request paths can carry the token (/<token>/mcp); never log them.
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info", access_log=False,
                server_header=False, proxy_headers=False, lifespan="on")


if __name__ == "__main__":
    main()
