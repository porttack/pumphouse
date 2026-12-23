#!/bin/bash
# Install host hardening: key-only SSH drop-ins + LAN-only VNC firewall.
# Safe to re-run. SSH config is validated with sshd -t and rolled back if it
# fails. Keep a second SSH session open when running this on a remote Pi.

set -e

PROJECT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )/.." && pwd )"
SRC="$PROJECT_DIR/terraform/system"
DEST=/etc/ssh/sshd_config.d

# ── SSH ───────────────────────────────────────────────────────────────────────
BACKUP=$(mktemp -d)
for f in "$SRC"/ssh/*.conf; do
    name=$(basename "$f")
    [ -f "$DEST/$name" ] && sudo cp "$DEST/$name" "$BACKUP/$name"
    sudo install -m 644 -o root -g root "$f" "$DEST/$name"
done

if sudo sshd -t; then
    sudo systemctl reload ssh
    echo "SSH hardening installed and sshd reloaded."
else
    echo "sshd -t FAILED — rolling back." >&2
    for f in "$SRC"/ssh/*.conf; do
        name=$(basename "$f")
        if [ -f "$BACKUP/$name" ]; then sudo cp "$BACKUP/$name" "$DEST/$name"
        else sudo rm -f "$DEST/$name"; fi
    done
    exit 1
fi

# ── Firewall (VNC LAN-only, rpcbind blocked) ──────────────────────────────────
sudo install -m 644 -o root -g root "$SRC/pumphouse-firewall.nft" /etc/pumphouse-firewall.nft
sudo cp "$PROJECT_DIR/terraform/services/pumphouse-firewall.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pumphouse-firewall
sudo systemctl restart pumphouse-firewall
echo "Firewall installed."
echo ""
echo "Verify: open a NEW ssh session before closing this one."
