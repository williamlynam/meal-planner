FROM python:3.12-slim

# Node is here in case your NYT Cooking MCP server is installed via npm/npx.
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY mealagent ./mealagent
RUN pip install --no-cache-dir . "texas-grocery-mcp[browser]" \
    && playwright install --with-deps chromium

# NYT Cooking MCP: install per that project's README, then point NYT_MCP_COMMAND at it.
# e.g.  RUN pip install git+https://github.com/bramboe/nyt-cooking-mcp
ARG NYT_MCP_INSTALL=""
RUN if [ -n "$NYT_MCP_INSTALL" ]; then sh -c "$NYT_MCP_INSTALL"; fi

ENV MEALAGENT_DB=/data/mealagent.db
VOLUME ["/data"]
ENTRYPOINT ["mealagent"]
CMD ["--help"]
