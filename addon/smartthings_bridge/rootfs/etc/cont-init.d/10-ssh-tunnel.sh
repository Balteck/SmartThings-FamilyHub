#!/usr/bin/with-contenv bashio
# Optional forward-only SSH server (port 2222) used only as a port-forwarding
# endpoint for the OAuth loopback callback (http://localhost:61973/finish).
# The user runs:  ssh -N -p 2222 -L 61973:127.0.0.1:61973 tunnel@<ha-ip>
# and enters the password configured in the addon options (same approach as the
# Terminal & SSH app). The SSH server lives in this addon, so no other addon is
# needed. The login user is unprivileged (nologin shell, no TTY, port
# forwarding limited to 127.0.0.1:61973).

SSH_USER=tunnel
SSH_PASSWORD="$(bashio::config 'ssh_password' '')"

rm -f /run/ssh-enabled

if [ -z "${SSH_PASSWORD}" ]; then
    bashio::log.info "SSH tunnel server not started (set ssh_password in the app options to enable it)"
    exit 0
fi

if [ "${#SSH_PASSWORD}" -lt 8 ]; then
    bashio::log.warning "ssh_password is shorter than 8 characters"
fi

# Unprivileged user with no shell.
if ! id "${SSH_USER}" >/dev/null 2>&1; then
    adduser -D -H -s /sbin/nologin "${SSH_USER}"
fi
printf '%s:%s\n' "${SSH_USER}" "${SSH_PASSWORD}" | chpasswd

mkdir -p /run/sshd
if [ ! -f /etc/ssh/ssh_host_ed25519_key ]; then
    ssh-keygen -A
fi

cat > /etc/ssh/sshd_config <<EOF
Port 2222
ListenAddress 0.0.0.0
HostKey /etc/ssh/ssh_host_ed25519_key
HostKey /etc/ssh/ssh_host_rsa_key
AllowUsers ${SSH_USER}
PermitRootLogin no
PasswordAuthentication yes
KbdInteractiveAuthentication no
PubkeyAuthentication no
PermitEmptyPasswords no
UsePAM no
PermitTTY no
ForceCommand /bin/false
AllowTcpForwarding local
PermitOpen 127.0.0.1:61973
AllowAgentForwarding no
AllowStreamLocalForwarding no
GatewayPorts no
X11Forwarding no
PrintMotd no
MaxAuthTries 5
LoginGraceTime 60
PidFile /run/sshd.pid
EOF

touch /run/ssh-enabled
bashio::log.info "SSH tunnel server enabled on port 2222 (user ${SSH_USER}, forward-only)"
