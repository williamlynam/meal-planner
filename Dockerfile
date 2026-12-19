# The planner as a home server: Claude for the model, Google Chrome on a virtual
# screen for HEB, one web port. See "On a home server" in README.md.
# Google publishes Chrome for Linux on x86-64 only, so this image is x86-64 only.
FROM python:3.12-slim-bookworm

# tigervnc: the virtual screen. openbox: gives Chrome's windows focus and size on it.
# novnc: shows that screen in the planner's page while you sign in to HEB.
# libatomic1: Playwright's bundled Node needs it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git procps tzdata \
         tigervnc-standalone-server openbox novnc fonts-liberation libatomic1 \
    && curl -fsSLo /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb \
    && apt-get install -y --no-install-recommends /tmp/chrome.deb \
    && rm -rf /tmp/chrome.deb /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY mealagent ./mealagent
RUN pip install --no-cache-dir ".[live]"
COPY docker/entrypoint.sh /entrypoint.sh

# Everything worth keeping (database, HEB and NYT sign-ins, browser profile) is under
# HOME, so one volume holds it all. Chrome's own sandbox needs privileges a container
# shouldn't have; the container, running as an ordinary user, is the sandbox instead.
RUN useradd --uid 1000 --no-create-home --home-dir /data mealagent \
    && mkdir -p /data && chown 1000:1000 /data \
    && mkdir -p -m 1777 /tmp/.X11-unix && chmod +x /entrypoint.sh
ENV HOME=/data DISPLAY=:99 PYTHONUNBUFFERED=1 TZ=America/Chicago \
    MEALAGENT_LLM=anthropic MEALAGENT_VNC_PORT=5900 \
    HEB_BROWSER_ARGS="--no-sandbox --password-store=basic"
USER 1000
VOLUME /data
EXPOSE 8765
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s \
    CMD curl -fsS http://127.0.0.1:8765/api/version || exit 1
ENTRYPOINT ["/entrypoint.sh"]
CMD ["mealagent", "serve"]
