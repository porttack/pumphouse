# Pi-side cloudflared units

systemd units installed on the Pi for the Cloudflare Tunnel (`cloudflared`
itself is installed from Cloudflare's apt package, not from this repo).

| File | Installed at | Purpose |
|------|--------------|---------|
| `cloudflared.service` | `/etc/systemd/system/` | Runs the tunnel |
| `cloudflared-update.service` / `.timer` | `/etc/systemd/system/` | Daily `cloudflared update`, restarts the tunnel if updated |

**The tunnel token is NOT in this repo.** `cloudflared.service` here has
`--token <TUNNEL_TOKEN>` as a placeholder. To (re)install, substitute the real
token — from `terraform output -raw tunnel_token` (see `../README.md`) — or
simply run `sudo cloudflared service install <token>`, which writes the unit
for you. The live unit (with the token) is also in the nightly restic backup.

`bin/check_config_drift.py` compares these against the installed units with the
token masked.
