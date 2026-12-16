"""Settings from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass

MIN_AUTH_TOKEN_LEN = 32


@dataclass
class Settings:
    user_token: str
    app_token: str | None = None       # xapp-... for Socket Mode; without it, API-only (no live window)
    auth_token: str | None = None      # bearer token clients must send; None only with MCP_AUTH_DISABLED=1
    host: str = "0.0.0.0"
    port: int = 8080
    state_dir: str = "/data"
    window_per_channel: int = 200
    read_state_poll_seconds: int = 300
    directory_refresh_seconds: int = 900
    allow_write_scopes: bool = False
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        user = (env.get("SLACK_USER_TOKEN") or "").strip()
        if not user:
            raise SystemExit("SLACK_USER_TOKEN is not set")
        if user.startswith("xoxc-") or user.startswith("xoxd-"):
            raise SystemExit("SLACK_USER_TOKEN: browser session tokens (xoxc/xoxd) aren't supported; use an app's xoxp user token")
        app = (env.get("SLACK_APP_TOKEN") or "").strip() or None
        if app and not app.startswith("xapp-"):
            raise SystemExit("SLACK_APP_TOKEN must be an app-level token (xapp-...)")
        auth = (env.get("MCP_AUTH_TOKEN") or "").strip() or None
        disabled = (env.get("MCP_AUTH_DISABLED") or "") == "1"
        if not disabled and (auth is None or len(auth) < MIN_AUTH_TOKEN_LEN):
            raise SystemExit(f"MCP_AUTH_TOKEN must be set and at least {MIN_AUTH_TOKEN_LEN} characters "
                             "(MCP_AUTH_DISABLED=1 for local testing only)")
        return cls(
            user_token=user,
            app_token=app,
            auth_token=None if disabled else auth,
            host=env.get("MCP_HOST") or "0.0.0.0",
            port=int(env.get("MCP_PORT") or 8080),
            state_dir=env.get("SNAPSHOT_STATE_DIR") or "/data",
            window_per_channel=int(env.get("SNAPSHOT_WINDOW_PER_CHANNEL") or 200),
            read_state_poll_seconds=int(env.get("READ_STATE_POLL_SECONDS") or 300),
            directory_refresh_seconds=int(env.get("DIRECTORY_REFRESH_SECONDS") or 900),
            allow_write_scopes=(env.get("SLACK_ALLOW_WRITE_SCOPES") or "") == "1",
            log_level=(env.get("LOG_LEVEL") or "INFO").upper(),
        )
