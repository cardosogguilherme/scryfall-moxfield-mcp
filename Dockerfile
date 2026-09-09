FROM python:3.12-slim

WORKDIR /app

# Copy project files
COPY pyproject.toml requirements.txt ./
COPY scryfallmcp/ scryfallmcp/

# Dependencies come from requirements.txt, which holds the exact pinned versions
# that have actually been tested against Cloudflare and the MCP SDK. Installing
# the project with --no-deps afterwards registers the package without letting pip
# re-resolve those pins. Previously this was `pip install -e .`, which resolved
# pyproject's open ranges at build time and silently pulled mcp 2.x, where
# mcp.server.fastmcp no longer exists.
RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir --no-deps -e .

# Bind to all interfaces when running in HTTP mode (sse/streamable-http)
ENV FASTMCP_HOST=0.0.0.0
EXPOSE 8000

# credentials.json is NOT baked into the image — mount it at runtime
# MCP_TRANSPORT defaults to "stdio"; set to "streamable-http" or "sse" for network mode

CMD ["python", "-m", "scryfallmcp.server"]
