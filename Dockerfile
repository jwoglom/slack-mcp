# Read-only Slack MCP server (streamable HTTP on :8080, /mcp and /healthz).
# Built and pushed to ghcr.io/jwoglom/slack-mcp/slack-mcp by .github/workflows/docker.yml.
FROM python:3.12-slim

WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . \
 && rm -rf /src

RUN useradd -u 1000 -m -s /usr/sbin/nologin mcp \
 && mkdir -p /data && chown 1000:1000 /data
USER 1000
WORKDIR /home/mcp
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    MCP_HOST=0.0.0.0 MCP_PORT=8080 SNAPSHOT_STATE_DIR=/data
EXPOSE 8080
VOLUME /data
ENTRYPOINT ["slack-mcp"]
