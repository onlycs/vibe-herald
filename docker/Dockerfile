# vibe-herald in a container: ghcr.io/onlycs/vibe-herald.
#
# Unlike upstream's image, this one holds the program: the checkout at
# /opt/herald with its virtualenv, plus signal-cli's native build. Everything
# about the person (HERALD_HOME: config, secrets, the ledger, extensions) and
# signal-cli's account data live in ONE volume mounted at /home/herald, so a
# new image replaces the program and keeps the person.
#
# No model CLI is installed: turns run through the OpenCode server
# (HERALD_OPENCODE_URL), and sessions reach this container through
# bin/herald-mcp on port 8790. deploy/README.md lists every variable, secret,
# port and path.
#
#   docker build -f docker/Dockerfile -t vibe-herald .
FROM debian:trixie-slim

ARG HERALD_COMMIT=unknown
ARG SIGNAL_CLI_VERSION=0.14.10
ARG SIGNAL_CLI_SHA256=db9297789c5bbc6131df505d2f37abe43efa0b54200585f5e56b478e1cd93916
# Bitwarden's CLI (the OSS build; Vaultwarden needs nothing more), for the
# bitwarden extension. Digests from the GitHub release's asset list.
ARG BW_VERSION=2026.11.1
ARG BW_SHA256_AMD64=242d77fa741230cbc2f4972eecfc709c73e431cb46adfbd6dade1f367e5a5262
ARG BW_SHA256_ARM64=02682ca2198ebe10072e33e27964bf33a964c53910657a568ebcf419c3800f3f
ARG TARGETARCH=amd64

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash bubblewrap ca-certificates curl git jq less openssh-client \
      poppler-utils python3 python3-venv ripgrep sqlite3 tini tmux tzdata unzip \
      xvfb x11vnc novnc websockify \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /tmp/.X11-unix && chmod 1777 /tmp/.X11-unix \
 && test -f /usr/share/novnc/vnc.html && command -v x11vnc websockify Xvfb

# The live screen for `herald browse login` (bin/herald-browser): the profile
# browser runs headed in Xvfb, x11vnc serves that display and websockify
# serves noVNC, both on 127.0.0.1; the view page proxies /vnc/ to websockify.
# Xvfb running as the herald user cannot create /tmp/.X11-unix itself, and
# without it the display has no socket at all (-nolisten tcp).

# bw, pinned by digest. Run only by the bitwarden extension; the guard keeps
# sessions from running it themselves.
RUN case "${TARGETARCH}" in \
      amd64) asset="bw-oss-linux-${BW_VERSION}.zip"; sum="${BW_SHA256_AMD64}" ;; \
      arm64) asset="bw-oss-linux-arm64-${BW_VERSION}.zip"; sum="${BW_SHA256_ARM64}" ;; \
      *) echo "no bw build for ${TARGETARCH}"; exit 1 ;; \
    esac \
 && curl -fsSL -o /tmp/bw.zip "https://github.com/bitwarden/clients/releases/download/cli-v${BW_VERSION}/${asset}" \
 && echo "${sum}  /tmp/bw.zip" | sha256sum -c - \
 && unzip -o /tmp/bw.zip bw -d /usr/local/bin \
 && chmod 0755 /usr/local/bin/bw \
 && rm /tmp/bw.zip \
 && /usr/local/bin/bw --version

# signal-cli, the GraalVM native build: no JRE needed. Its data directory is
# set per account at run time to $HERALD_HOME/signal-cli, on the volume.
RUN curl -fsSL -o /tmp/signal-cli.tgz \
      "https://github.com/AsamK/signal-cli/releases/download/v${SIGNAL_CLI_VERSION}/signal-cli-${SIGNAL_CLI_VERSION}-Linux-native.tar.gz" \
 && echo "${SIGNAL_CLI_SHA256}  /tmp/signal-cli.tgz" | sha256sum -c - \
 && tar -xzf /tmp/signal-cli.tgz -C /usr/local/bin signal-cli \
 && chmod 0755 /usr/local/bin/signal-cli \
 && rm /tmp/signal-cli.tgz \
 && signal-cli --version

# One unprivileged user and no sudo.
RUN useradd --create-home --uid 1000 --shell /bin/bash herald

# Dependencies first, so a code change does not reinstall them.
COPY requirements.txt /opt/herald/requirements.txt
RUN python3 -m venv /opt/herald/venv \
 && /opt/herald/venv/bin/pip install --no-cache-dir --upgrade pip \
 && /opt/herald/venv/bin/pip install --no-cache-dir -r /opt/herald/requirements.txt

# The browser for `herald browse` (lib/herald/browse_daemon.py imports
# playwright). Installed as root, with Chromium's system libraries, into a
# fixed path the herald user can read: without it the browse daemon dies on
# "No module named 'playwright'". Kept out of requirements.txt because only the
# image needs it (requirements-optional.txt says why). Headless until
# surfaces.browser_view.url is set; then bin/herald-browser runs it in Xvfb.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
# libatomic1 first: Playwright's bundled Node driver links against it and
# trixie-slim lacks it, and that driver is what runs `install --with-deps`,
# so --with-deps cannot install it for itself.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 \
 && /opt/herald/venv/bin/pip install --no-cache-dir "playwright>=1.62" \
 && /opt/herald/venv/bin/playwright install --with-deps chromium \
 && chmod -R a+rX /opt/playwright \
 && rm -rf /var/lib/apt/lists/*

COPY --chown=herald:herald . /opt/herald
# Herald writes into its checkout at run time: the `ledger` symlink into
# HERALD_HOME, generated CLAUDE.md, skill links. The program is the herald
# user's to change ("fork" mode); a new image puts it back.
RUN chown herald:herald /opt/herald \
 && chmod 0755 /opt/herald/docker/entrypoint.sh \
 && ln -s /opt/herald/bin/herald /usr/local/bin/herald

USER herald
WORKDIR /opt/herald
ENV HOME=/home/herald \
    HERALD_HOME=/home/herald/.herald \
    HERALD_ROOT=/opt/herald \
    HERALD_CONTAINER=1 \
    PATH=/home/herald/.local/bin:/opt/herald/bin:/opt/herald/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    LANG=C.UTF-8 \
    TERM=xterm-256color \
    PYTHONUNBUFFERED=1 \
    HERALD_COMMIT=${HERALD_COMMIT}

VOLUME /home/herald
# 8790 Herald's MCP server, which the OpenCode server calls: cluster-internal
# only, it is a shell. 8791 the browser bridge (lib/herald/browserbridge.py):
# meant to be published through an ingress. 8792 the secret paste page and
# 8793 the browser view (with the live screen under /vnc/): token-guarded,
# loopback unless surfaces.*.bind says otherwise, for a private ingress only.
# 8799 the setup page (`herald setup --web`), reach it with a port-forward only.
EXPOSE 8790 8791 8792 8793 8799

HEALTHCHECK --interval=60s --timeout=30s --start-period=5m --retries=3 \
  CMD /opt/herald/venv/bin/python /opt/herald/bin/herald-supervisor --healthy

ENTRYPOINT ["/usr/bin/tini", "--", "/opt/herald/docker/entrypoint.sh"]
