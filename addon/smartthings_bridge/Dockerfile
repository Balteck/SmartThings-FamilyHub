ARG BUILD_FROM=ghcr.io/home-assistant/base:3.24-2026.11.1
FROM $BUILD_FROM

# python3: bridge + web login UI; nodejs/npm: SmartThings CLI (requires Node >= 24.22.1).
RUN apk add --no-cache \
        bash \
        curl \
        nodejs \
        npm \
        openssh-keygen \
        openssh-server \
        python3 \
    && npm install -g @smartthings/cli@3.0.1 \
    && npm cache clean --force

COPY rootfs /
RUN chmod +x /etc/services.d/bridge/run /etc/services.d/webui/run /etc/services.d/sshd/run /etc/cont-init.d/00-smartthings.sh /etc/cont-init.d/10-ssh-tunnel.sh /opt/smartthings_bridge/login_web.py

LABEL \
  org.opencontainers.image.title="SmartThings Bridge (CLI)" \
  org.opencontainers.image.description="SmartThings CLI + OAuth token bridge for Home Assistant" \
  org.opencontainers.image.source="https://github.com/SmartThingsCommunity/smartthings-cli"
