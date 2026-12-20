#!/usr/bin/with-contenv bashio
# Persistent config dir shared by the CLI and the bridge (addon config folder).
mkdir -p /config/xdg/@smartthings/cli
chmod 700 /config/xdg /config/xdg/@smartthings /config/xdg/@smartthings/cli
echo 'XDG_DATA_HOME=/config/xdg' > /etc/profile.d/smartthings.sh
echo 'export XDG_DATA_HOME' >> /etc/profile.d/smartthings.sh
chmod 644 /etc/profile.d/smartthings.sh
bashio::log.info "SmartThings credentials: /config/xdg/@smartthings/cli/credentials.json"

# Token required in the X-Bridge-Token header by /token. Use the one from the
# app options if set, otherwise reuse (or generate once) a random token kept in
# the persistent config folder, so the user never has to invent or copy one.
BRIDGE_TOKEN="$(bashio::config 'bridge_token' '')"
if [ -z "${BRIDGE_TOKEN}" ]; then
    if [ -s /config/bridge_token ]; then
        BRIDGE_TOKEN="$(cat /config/bridge_token)"
    else
        BRIDGE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
        printf '%s' "${BRIDGE_TOKEN}" > /config/bridge_token
        chmod 600 /config/bridge_token
        bashio::log.info "Generated bridge token: /config/bridge_token"
    fi
fi

# Announce the bridge to Home Assistant so the smartthings_app integration can
# pick URL and token automatically (Supervisor discovery, no manual config).
# The real internal hostname is the container hostname: Supervisor builds it
# from the installed slug. For apps from a custom Git repository the slug is
# prefixed with the repository hash (e.g. 4e96c00e_smartthings_bridge ->
# 4e96c00e-smartthings-bridge), so a fixed name does not resolve.
BRIDGE_HOST="$(hostname 2>/dev/null || true)"
if [ -z "${BRIDGE_HOST}" ] || [ "${BRIDGE_HOST}" = "localhost" ]; then
    BRIDGE_HOST="smartthings-bridge"
fi
bashio::log.info "Bridge discovery URL: http://${BRIDGE_HOST}:8765"
if bashio::discovery smartthings_app "$(bashio::var.json \
        bridge_url "http://${BRIDGE_HOST}:8765" \
        bridge_token "${BRIDGE_TOKEN}")" >/dev/null 2>&1; then
    bashio::log.info "Discovery sent to Home Assistant (service smartthings_app)"
else
    bashio::log.warning "Could not send discovery to Home Assistant (service smartthings_app)"
fi
